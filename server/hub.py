"""Home Cloud hub (internal name Server Hub). Usage: python hub.py [--home DIR] [--config FILE] <command> ...

The launcher runs it as an extra app: pythonw hub.py serve --port 8790. See docs/INTERFACES.md.

THIS FILE IS THE STABLE BOOTSTRAPPER (v2 H17.3, docs/INTERFACES-v2-U17.md). The self-update never copies, changes or
restores it; keep it small and standard-library only, and never import the hub package before the guard below ran.

For `serve` it first looks at <home>\\state\\selfupdate\\pending.json (written by hub\\selfupdate.py when it put new
hub code live and exited with code 3):
  * the copy was interrupted ("applying"), or the new code crashed 3 times within 5 minutes, or a run of it lasted
    120 s without becoming healthy  ->  the previous code (stage\\selfupdate\\prev-<stamp>\\) is put back BEFORE the
    hub package is imported; the (old) hub then posts a red chat card about it (hub\\selfupdate.py finish());
  * otherwise this start is recorded and a watchdog thread asks GET /api/hub/status of this very process. Healthy =
    it answers, every module that was loaded before the update is loaded and none failed, Syncthing is adopted (when it
    was before), the engine fence has run and renews the lease (when it did before). Healthy within 120 s ->
    pending.json says "healthy" (hub\\selfupdate.py then commits to the repository and tells the owner). A module that
    failed to load is final at once (modules load only at start): the previous code is put back immediately. Not
    healthy after 120 s -> the same. After a rollback the hub exits with code 3 so the launcher starts the old code.
  * a crash (exit code other than 0, 3 or 4) is recorded; the third crash within 5 minutes puts the previous code back
    before this process ends, so the next start (whenever the launcher makes it) runs the old code.
Exit codes: those of hub.cli, plus 3 = "start me again" (a self-update was applied or rolled back).
"""
import _thread
import json
import os
import shutil
import signal
import sys
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

EXIT_RESTART = 3
HEALTH_S = 120                     # the new code must be healthy within this many seconds of a start
CRASH_LIMIT = 3                    # ... and must not crash this many times
CRASH_WINDOW_S = 300               # ... within this many seconds
NOT_CRASH = (0, 3, 4)              # clean stop, "start me again", another hub already holds the port
POLL_S = 2.0
HARD_EXIT_S = 60                   # request_exit(): leave anyway when the hub has not stopped by then
# Never written by a restore, whatever a pending.json says (the self-update never writes them either).
NEVER_RESTORE = {"hub.py", "hub.json", "engine.json", "state", "secrets", "logs", "syncthing-home", "syncthing",
                 "releases", "retired", "stage", "tmp", "trash", "downloads", "doctor", "agent", "assistant", ".git"}
_EXIT = [None]                     # exit code forced by request_exit()
_LOCK = threading.Lock()


# ---- small helpers (standard library only) -----------------------------------------------------------------------

def _args(argv):
    """(home or None, command or None) from the command line (same rules as hub.cli.parse_globals)."""
    home, rest, i = None, [], 0
    while i < len(argv):
        a = argv[i]
        if a in ("--home", "--config") and i + 1 < len(argv):
            if a == "--home":
                home = argv[i + 1]
            i += 2
            continue
        if a.startswith("--home="):
            home = a[len("--home="):]
        elif not a.startswith("--config="):
            rest.append(a)
        i += 1
    return home, (rest[0] if rest else None)


def _norm(p):
    return os.path.normcase(os.path.abspath(str(p)))


def _live_home():
    return os.path.join(os.environ.get("USERPROFILE") or os.path.expanduser("~"), "ServerHub")


def health_seconds(home):
    """120 s; a staged test instance (HUB_STAGING=1, not the live home) may change it with HUB_SELFUPDATE_HEALTH_S."""
    v = os.environ.get("HUB_SELFUPDATE_HEALTH_S", "")
    if v and os.environ.get("HUB_STAGING") == "1" and _norm(home) != _norm(_live_home()):
        try:
            return max(5.0, min(600.0, float(v)))
        except ValueError:
            pass
    return float(HEALTH_S)


def pending_path(home):
    return os.path.join(str(home), "state", "selfupdate", "pending.json")


def read_json(path):
    try:
        with open(path, "rb") as f:
            raw = f.read()
        return json.loads(raw.decode("utf-8-sig")) if raw.strip() else None
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.%d.boot.hubtmp" % (path, os.getpid())
    with open(tmp, "wb") as f:
        f.write((json.dumps(obj, ensure_ascii=False, indent=1) + "\n").encode("utf-8"))
        f.flush()
        os.fsync(f.fileno())
    for n in range(40):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if n == 39:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            time.sleep(0.25)


def log(home, text):
    try:
        d = os.path.join(str(home), "logs")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "selfupdate.log"), "a", encoding="utf-8") as f:
            f.write("%s [pid %d] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), os.getpid(), text))
    except OSError:
        pass


def update_pending(home, stamp, fn):
    """Read-modify-write pending.json while it is still the record `stamp`; fn(rec) mutates it. Returns the record."""
    with _LOCK:
        path = pending_path(home)
        rec = read_json(path)
        if not isinstance(rec, dict) or rec.get("stamp") != stamp:
            return None
        fn(rec)
        write_json(path, rec)
        return rec


def safe_rel(rel):
    """True for a relative code path a restore may write ("hub/x.py"): no drive, no '..', not a protected item."""
    if not isinstance(rel, str) or not rel or ":" in rel or rel.startswith(("/", "\\")):
        return False
    parts = rel.replace("\\", "/").split("/")
    if any(p in ("", ".", "..") for p in parts):
        return False
    return parts[0].lower() not in NEVER_RESTORE


def crashes(runs, now):
    """The runs of the last CRASH_WINDOW_S that ended badly (or were killed: no exit code recorded)."""
    out = []
    for r in runs or []:
        if not isinstance(r, dict):
            continue
        try:
            start = float(r.get("start") or 0)
        except (TypeError, ValueError):
            continue
        if now - start <= CRASH_WINDOW_S and r.get("rc") not in NOT_CRASH and r.get("pid") != os.getpid():
            out.append(r)
    return out


# ---- restore -----------------------------------------------------------------------------------------------------

def restore(rec, code_root=HERE):
    """Put the previous code back: delete what the update added, copy back what it changed or removed (from
    prev_dir). Returns a list of problems ([] = fully restored)."""
    problems = []
    prev = str(rec.get("prev_dir") or "")
    if not prev or not os.path.isdir(prev):
        return ["the saved previous version %r is missing" % prev]
    for rel in rec.get("added") or []:
        if not safe_rel(rel):
            problems.append("refused to delete %r" % rel)
            continue
        p = os.path.join(code_root, *rel.replace("\\", "/").split("/"))
        for n in range(20):
            try:
                if os.path.isfile(p):
                    os.unlink(p)
                break
            except OSError as e:
                if n == 19:
                    problems.append("could not delete %s: %s" % (rel, e))
                time.sleep(0.25)
    for rel in list(rec.get("changed") or []) + list(rec.get("removed") or []):
        if not safe_rel(rel):
            problems.append("refused to restore %r" % rel)
            continue
        parts = rel.replace("\\", "/").split("/")
        src = os.path.join(prev, *parts)
        dst = os.path.join(code_root, *parts)
        if not os.path.isfile(src):
            problems.append("no saved copy of %s" % rel)
            continue
        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            tmp = dst + ".%d.restore.hubtmp" % os.getpid()
            shutil.copy2(src, tmp)
            for n in range(40):
                try:
                    os.replace(tmp, dst)
                    break
                except PermissionError:
                    if n == 39:
                        raise
                    time.sleep(0.25)
        except OSError as e:
            problems.append("could not restore %s: %s" % (rel, e))
    for sub in ("hub", ""):
        shutil.rmtree(os.path.join(code_root, sub, "__pycache__") if sub else os.path.join(code_root, "__pycache__"),
                      ignore_errors=True)
    return problems


def roll_back(home, stamp, why):
    """Restore the record `stamp` (still "applying"/"applied") and mark it. True when it was this call that did it."""
    with _LOCK:
        rec = read_json(pending_path(home))
        if not isinstance(rec, dict) or rec.get("stamp") != stamp or rec.get("state") not in ("applying", "applied"):
            return False
        log(home, "update %s: %s; restoring the previous version" % (stamp, why))
        problems = restore(rec)
        rec["state"] = "rolled_back" if not problems else "rollback_failed"
        rec["rolled_back_at"] = time.time()
        rec["rollback_reason"] = why
        rec["rollback_problems"] = problems[:20]
        write_json(pending_path(home), rec)
    if problems:
        log(home, "restore problems: %s" % "; ".join(problems))
    return True


# ---- health ------------------------------------------------------------------------------------------------------

def evaluate_status(status, baseline):
    """(healthy, why-not, final) for a GET /api/hub/status answer, against what was true before the update.
    final = True when waiting longer cannot help (a module failed to load; modules load only at start)."""
    if not isinstance(status, dict) or not status.get("ok"):
        return False, "/api/hub/status did not answer ok", False
    baseline = baseline or {}
    mods = status.get("modules") or {}
    for name, m in sorted(mods.items()):
        err = str((m or {}).get("error") or "")
        if not (m or {}).get("loaded") and err and err != "absent":
            return False, "module %s: %s" % (name, err[:200]), True
    for name in baseline.get("modules") or []:
        if not (mods.get(name) or {}).get("loaded"):
            return False, "module %s was loaded before the update and is not now" % name, True
    if baseline.get("syncthing") and not (status.get("syncthing") or {}).get("adopted"):
        return False, "Syncthing is not adopted yet", False
    if baseline.get("fence"):
        f = status.get("fence") or {}
        lease = f.get("lease") or {}
        why = str(lease.get("why") or "")
        if not f.get("checked_at"):
            return False, "the engine fence has not run yet", False
        if baseline.get("lease_ok") and not lease.get("ok"):
            return False, "the engine fence has not renewed the trading lease yet (%s)" % why[:200], False
        if not lease.get("ok") and (why == "not checked yet" or why.startswith("the lease could not be written")):
            return False, "the engine fence cannot renew the lease: %s" % why[:200], False
    return True, "", False


def fetch_status(home, timeout=5.0):
    """GET /api/hub/status of THIS process (its port from state\\hub-run.json), or None."""
    import http.client
    run = read_json(os.path.join(str(home), "state", "hub-run.json")) or {}
    if run.get("pid") != os.getpid() or not run.get("port"):
        return None
    port = int(run["port"])
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        c.request("GET", "/api/hub/status", headers={"Host": "127.0.0.1:%d" % port})
        r = c.getresponse()
        body = r.read()
        return json.loads(body.decode("utf-8")) if r.status == 200 else None
    except (OSError, ValueError, http.client.HTTPException):
        return None
    finally:
        c.close()


def request_exit(code=EXIT_RESTART):
    """Stop the running hub and leave with `code` (hub\\selfupdate.py calls this through __main__)."""
    _EXIT[0] = int(code)
    try:
        _thread.interrupt_main(signal.SIGINT)        # the hub's own SIGINT handler stops it cleanly
    except Exception:
        pass

    def hard():
        time.sleep(HARD_EXIT_S)
        os._exit(int(code))                          # it did not stop in time: leave anyway
    threading.Thread(target=hard, name="boot-hard-exit", daemon=True).start()


homecloud_request_exit = request_exit               # the name hub\selfupdate.py looks for


def watchdog(home, stamp, baseline, started, limit, poll_s=POLL_S, fetch=None):
    """Runs in this process while the new code starts: marks it healthy, or rolls it back and asks for a restart."""
    fetch = fetch or fetch_status
    why = "it did not answer"
    while time.time() - started < limit:
        time.sleep(poll_s)
        rec = read_json(pending_path(home))
        if not isinstance(rec, dict) or rec.get("stamp") != stamp or rec.get("state") != "applied":
            return "gone"                             # handled elsewhere
        status = fetch(home)
        if status is None:
            why = "it did not answer yet"
            continue
        ok, why, final = evaluate_status(status, baseline)
        if ok:
            def fn(r):
                r["state"] = "healthy"
                r["healthy_at"] = time.time()
                r["healthy_pid"] = os.getpid()
            if update_pending(home, stamp, fn) is not None:
                log(home, "update %s is healthy after %.0f s" % (stamp, time.time() - started))
            return "healthy"
        if final:
            break
    else:
        why = "the new version was not healthy within %d seconds (%s)" % (limit, why)
    if roll_back(home, stamp, why):
        request_exit(EXIT_RESTART)
        return "rolled_back"
    return "gone"


def guard_serve(home):
    """The self-update guard, run before the hub package is imported. Returns (stamp, run index) to watch, or None."""
    rec = read_json(pending_path(home))
    if not isinstance(rec, dict) or rec.get("state") not in ("applying", "applied"):
        return None
    stamp = rec.get("stamp")
    if _norm(rec.get("code_root") or "") != _norm(HERE):
        log(home, "pending.json %s is for %s, not this code (%s); ignored" % (stamp, rec.get("code_root"), HERE))
        return None
    now = time.time()
    limit = health_seconds(home)
    runs = [r for r in rec.get("runs") or [] if isinstance(r, dict)]
    reason = ""
    if rec.get("state") == "applying":
        reason = "the update was interrupted while it was being copied"
    else:
        bad = crashes(runs, now)
        long_unhealthy = [r for r in runs if r.get("end") and float(r["end"]) - float(r.get("start") or 0) >= limit]
        if len(bad) >= CRASH_LIMIT:
            reason = "the new version stopped %d times within %d minutes" % (len(bad), CRASH_WINDOW_S // 60)
        elif long_unhealthy:
            reason = "the new version ran %d seconds without becoming healthy" % limit
    if reason:
        roll_back(home, stamp, reason)
        return None
    idx = [None]

    def fn(r):
        r.setdefault("runs", []).append({"start": now, "pid": os.getpid(), "end": None, "rc": None})
        idx[0] = len(r["runs"]) - 1
    if update_pending(home, stamp, fn) is None:
        return None
    log(home, "update %s: start %d of the new version; watching for %d s" % (stamp, len(runs) + 1, limit))
    threading.Thread(target=watchdog, args=(home, stamp, rec.get("baseline") or {}, now, limit),
                     name="boot-health-watch", daemon=True).start()
    return stamp, idx[0]


def after_run(home, stamp, i, rc):
    """Record how this run of the new code ended; the third crash in the window restores the previous code now."""
    def fn(r):
        runs = r.get("runs") or []
        if i is not None and i < len(runs) and runs[i].get("pid") == os.getpid():
            runs[i]["end"] = time.time()
            runs[i]["rc"] = rc
    rec = update_pending(home, stamp, fn)
    if rec is None or rec.get("state") != "applied" or rc in NOT_CRASH:
        return
    now = time.time()
    bad = [r for r in rec.get("runs") or [] if isinstance(r, dict) and now - float(r.get("start") or 0) <= CRASH_WINDOW_S
           and r.get("rc") not in NOT_CRASH]
    if len(bad) >= CRASH_LIMIT:
        roll_back(home, stamp, "the new version stopped %d times within %d minutes" % (len(bad), CRASH_WINDOW_S // 60))


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    home_opt, cmd = _args(argv)
    home = os.path.abspath(home_opt) if home_opt else HERE
    watch = None
    if cmd == "serve":
        try:
            watch = guard_serve(home)
        except Exception:
            log(home, "self-update guard failed:\n" + traceback.format_exc())
    rc = 1
    try:
        from hub.cli import main as hub_main
        rc = hub_main(argv)
    except SystemExit as e:
        rc = e.code if isinstance(e.code, int) else 1
    except BaseException:
        log(home, "hub stopped with an error:\n" + traceback.format_exc())
        traceback.print_exc()
        rc = 1
    finally:
        if _EXIT[0] is not None:
            rc = _EXIT[0]
        if watch is not None:
            try:
                after_run(home, watch[0], watch[1], rc)
            except Exception:
                log(home, "recording the end of this run failed:\n" + traceback.format_exc())
    return rc


if __name__ == "__main__":
    sys.exit(main())
