"""The deployer (spec 4.4): workspace -> gates -> tests -> promote -> health -> crash-loop watch -> rollback.

One deploy at a time (FIFO). Apps that changed are evaluated every tick (5 s): gates 1-4 (hold, quiet, sync
complete, no conflicts) plus cheap pre-checks (fixer, disk, blackout) decide "waiting (reason)"; an app whose gates
pass is queued. The worker then runs gates 5-17 for one app: snapshot, mass-change guard, fixer + back-port, static
checks, engine pre-check, tests (with data\\deploying.lock), disk, blackout, journaled promote, health, records.
A deploy that ends blocked or rolled_back posts a hub chat note (ctx.chat) and triggers the doctor (ctx.doctor).

ctx.deploy = Deployer. Routes: spec 7 "U5" (+ a few extras listed in the unit's UNIT-REPORT.md). CLI: cli(argv, ctx).
While gate 3 waits for files, app_view()["upload"] and overview()["upload_total"] carry the H11 upload progress.
"""
from __future__ import annotations

import collections
import fnmatch
import json
import os
import random
import re
import shutil
import subprocess
import threading
import time
import traceback
from pathlib import Path

from . import bootstrap as _bootstrap
from . import housekeeping, launcherio, nytime, promote, registry, statusout
from . import manifest as _manifest
from . import venv as _venv
from .config import LIVE_PORTS
from .log import mask
from .ports import Ports
from .st import STDown, STError
from .web import HttpError, json_body, pid_listening

DEFAULTS = {
    "autorun": True, "tick_s": 5.0, "rescan_s": 300.0, "status_every_s": 30.0, "housekeeping_s": 3600.0,
    "keep_releases": 5, "min_free_gb": 3.0, "lock_touch_s": 30.0, "missing_grace_s": 600.0, "retire_wait_s": 30.0,
    "crashloop_s": 600.0, "crashloop_down_s": 120.0, "crashloop_restarts": 3, "take_alert_s": 900.0,
    "take_timeout_s": 3600.0, "health_window_s": None, "disconnect_grace_s": 600.0, "stale_hold_h": 12.0,
    "gw_offset": 1000, "gateway_port": 9770, "poll_s": 2.0, "pip_find_links": None, "pip_no_index": False,
    "bootstrap": "auto", "test_path": None, "mass_delete_files": 50, "mass_delete_pct": 25.0,
    "health_timeout_s": 15.0,
}
STATES = ("live", "waiting", "testing", "blocked", "held", "rolled_back", "needs_manifest", "needs_choice", "missing",
          "retired")
BELOW_NORMAL, NO_WINDOW = 0x4000, 0x08000000
OUTPUT_MAX = 2 * 1024 * 1024
NEVER_KILL = {8770, 8771, 8784}
DEFAULT_WATCH = ["server.py", "app/*.py"]
DOCTOR_APP_CMDS = ("hold",)       # the only app command a request from a doctor run (X-HomeCloud-Run) may send
# What the launcher sets for the process it starts (the hub's own port/host). Never handed on to app tests, the
# engine pre-check or pip: an app that reads PORT would otherwise bind (or probe) the hub's / a live app's port.
LAUNCHER_ENV = ("PORT", "APP_PORT", "HOST")


# ---- small helpers ------------------------------------------------------------------------------------------------

def new_deploy_id(now: float) -> str:
    return time.strftime("%Y%m%d-%H%M%S", time.localtime(now)) + "-" + "%04x" % random.randrange(0x10000)


def http_get(port: int, path: str, timeout: float = 5.0) -> tuple:
    """(status, parsed JSON or None, error). GET only, Host 127.0.0.1:<port>, at most 4 MB."""
    import http.client
    c = http.client.HTTPConnection("127.0.0.1", int(port), timeout=timeout)
    try:
        c.request("GET", path, headers={"Host": f"127.0.0.1:{port}", "Accept": "application/json"})
        r = c.getresponse()
        raw = r.read(4 * 1024 * 1024)
        try:
            data = json.loads(raw.decode("utf-8")) if raw else None
        except (ValueError, UnicodeDecodeError):
            data = None
        return r.status, data, ""
    except (OSError, http.client.HTTPException) as e:
        return 0, None, f"{type(e).__name__}: {e}"
    finally:
        c.close()


def kill_tree(pid: int) -> None:
    subprocess.run(["taskkill", "/T", "/F", "/PID", str(int(pid))], capture_output=True, stdin=subprocess.DEVNULL,
                   creationflags=NO_WINDOW, timeout=30)


def run_cmd(cmd: list, cwd, env: dict | None, timeout: float, low_priority: bool = True) -> tuple:
    """(returncode, output, timed_out). No window; BELOW_NORMAL priority; the whole tree is killed on timeout."""
    flags = NO_WINDOW | (BELOW_NORMAL if low_priority else 0)
    try:
        p = subprocess.Popen(cmd, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, creationflags=flags)
    except OSError as e:
        return -1, f"could not start {cmd[0]}: {e}", False
    try:
        out, _ = p.communicate(timeout=timeout)
        timed = False
    except subprocess.TimeoutExpired:
        kill_tree(p.pid)
        try:
            out, _ = p.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            out = b""
        timed = True
    text = (out or b"")[-OUTPUT_MAX:].decode("utf-8", "replace").replace("\r\n", "\n")
    return (p.returncode if p.returncode is not None else -1), text, timed


def test_summary(output: str) -> str:
    m = re.findall(r"Ran (\d+) tests? in", output or "")
    if not m:
        return ""
    n = int(m[-1])
    tail = (output or "")[-4000:]
    f = re.search(r"FAILED \(([^)]*)\)", tail)
    if f:
        return f"{n} run, FAILED ({f.group(1)})"
    sk = re.search(r"OK \(skipped=(\d+)\)", tail)
    if sk:
        return f"{n - int(sk.group(1))} passed, {sk.group(1)} skipped"
    return f"{n} passed"


def _glob_rx(pattern: str) -> re.Pattern:
    out = []
    for ch in pattern:
        out.append("[^/]*" if ch == "*" else "[^/]" if ch == "?" else re.escape(ch))
    return re.compile("^" + "".join(out) + "$", re.IGNORECASE)


def fmt_bytes(n: float) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


class LockToucher:
    """Keeps data\\deploying.lock fresh (touched every lock_touch_s) while gates 10-13 run."""

    def __init__(self, path: Path, every: float):
        self.path = path
        self.every = max(1.0, float(every))
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._run, name="hub-deploy-lock", daemon=True)

    def _run(self):
        while not self._stop.wait(self.every):
            try:
                os.utime(self.path, None)
            except OSError:
                pass

    def start(self):
        self._t.start()
        return self

    def stop(self):
        self._stop.set()


class Run:
    """One deploy's steps and log text."""

    def __init__(self, d, app_id: str, did: str, trigger: str):
        self.d = d
        self.app_id = app_id
        self.id = did
        self.trigger = trigger
        self.steps: list = []
        self.lines: list = []
        self.app_tail = ""
        self.started = d.now()
        self.rec = {"id": did, "app": app_id, "trigger": trigger, "at": self.started, "changed": [], "deleted": [],
                    "steps": self.steps, "result": "", "error": "", "release": "", "tests": ""}

    def say(self, text: str) -> None:
        line = f"{time.strftime('%H:%M:%S')} {text}"
        self.lines.append(mask(line))

    def step(self, name: str, ok: bool, t0: float, detail: str = "") -> None:
        s = {"name": name, "ok": bool(ok), "s": round(time.time() - t0, 1)}
        if detail:
            s["detail"] = detail[:300]
        self.steps.append(s)
        self.say(f"[{'ok' if ok else 'FAIL'}] {name} ({s['s']} s){': ' + detail if detail else ''}")

    def output(self, title: str, text: str) -> None:
        self.lines.append(f"----- {title} -----")
        self.lines.extend(mask(text).splitlines()[-4000:])
        self.lines.append(f"----- end of {title} -----")

    def text(self) -> str:
        head = [f"Home Cloud deploy {self.id} of {self.app_id} (trigger {self.trigger})",
                time.strftime("started %Y-%m-%d %H:%M:%S", time.localtime(self.started)), ""]
        return "\n".join(head + self.lines) + "\n"


class Stop(Exception):
    """Ends a deploy run early. kind: waiting | blocked | held | nothing | rolled_back."""

    def __init__(self, kind: str, reason: str, state: str | None = None):
        super().__init__(reason)
        self.kind = kind
        self.reason = reason
        self.state = state


# ---- the deployer -------------------------------------------------------------------------------------------------

class Deployer:
    def __init__(self, ctx, *, now=None, http_get_fn=None, runner=None, disk_free=None, pid_on=None,
                 listening_fn=None):
        self.ctx = ctx
        self.log = ctx.logger("deploy")
        self.now = now or time.time
        self.http_get = http_get_fn or http_get
        self.runner = runner or run_cmd
        self.disk_free = disk_free or housekeeping.disk_free_gb
        self.pid_on = pid_on or pid_listening
        self._listening = listening_fn
        self.releases = promote.Releases(ctx)
        self.statusout = statusout.StatusOut(ctx)
        self.bootstrap = _bootstrap.Bootstrap(self)
        self.promoter_hooks: dict = {}                 # tests: {"crash_after": n, "before_touch": fn}
        self.apps: dict = {}
        self.scan = None
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._app_locks: dict = {}
        self.queue: collections.deque = collections.deque()
        self.current: dict | None = None
        self.changes: dict = {}                        # (folder_id, rel.casefold()) -> {"at", "device"}
        self.sigs: dict = {}                           # app id -> (quick signature, manifest hash, newest mtime)
        self.last_change: dict = {}                    # app id -> time of the last observed change
        self.watches: dict = {}                        # app id -> crash-loop watch
        self.upload: dict = {}                         # app id -> files-left-to-arrive progress (H11 style)
        self._upload_samples: dict = {}
        self.dev_down_since: dict = {}
        self._dev_names: tuple = (0.0, {})
        self.activity: collections.deque = collections.deque(maxlen=300)
        self.last_rescan = 0.0
        self.last_status = 0.0
        self.last_hk = 0.0
        self.started = self.now()

    # ---- config / state ---------------------------------------------------------------------------------------------
    def conf(self, key: str, default=None):
        d = self.ctx.conf.get("deploy") or {}
        if key in d:
            return d[key]
        return DEFAULTS.get(key, default) if default is None else default

    def ports(self) -> Ports:
        kw = {}
        if self._listening is not None:
            kw["listening_fn"] = self._listening
        return Ports(self.ctx.conf, pid_fn=self.pid_on, **kw)

    def state_path(self, app_id: str) -> Path:
        if not _manifest.ID_RE.match(app_id or ""):
            raise KeyError(f"bad app id {app_id!r}")
        return Path(self.ctx.paths.apps_state) / f"{app_id}.json"

    def get_state(self, app_id: str) -> dict | None:
        try:
            p = self.state_path(app_id)
        except KeyError:
            return None
        s = self.ctx.state.read_json(p)
        return s if isinstance(s, dict) else None

    def all_state_ids(self) -> list:
        d = Path(self.ctx.paths.apps_state)
        return sorted(p.stem for p in d.glob("*.json")) if d.is_dir() else []

    def set_app(self, app_id: str, **fields) -> dict:
        now = self.now()

        def upd(obj):
            obj = obj or {}
            obj.setdefault("id", app_id)
            if "state" in fields and fields["state"] != obj.get("state"):
                obj["state_at"] = now
            if "reason" in fields and fields.get("reason") != obj.get("reason") and "state" not in fields:
                obj["state_at"] = obj.get("state_at") or now
            obj.update(fields)
            obj["updated"] = now
            return obj
        return self.ctx.state.update_json(self.state_path(app_id), upd, default={})

    def dstate(self) -> dict:
        s = self.ctx.state.read_json("deploy.json", default={})
        return s if isinstance(s, dict) else {}

    def update_dstate(self, fn) -> dict:
        """fn(obj) mutates the deployer's own state dict (its return value is ignored)."""
        def upd(obj):
            obj = obj if isinstance(obj, dict) else {}
            fn(obj)
            return obj
        return self.ctx.state.update_json("deploy.json", upd, default={})

    def app_lock(self, app_id: str) -> threading.RLock:
        with self._lock:
            lk = self._app_locks.get(app_id)
            if lk is None:
                lk = self._app_locks[app_id] = threading.RLock()
            return lk

    def set_release(self, app_id: str, rel: str, kind: str = "deploy") -> dict:
        """Make `rel` the current release (used by the back-port pseudo-releases)."""
        st = self.get_state(app_id) or {}
        hist = [h for h in (st.get("history") or []) if h != rel] + [rel]
        venvs = dict(st.get("venvs") or {})
        venvs[rel] = st.get("venv")
        return self.set_app(app_id, release=rel, history=hist, venvs=venvs, release_kind=kind)

    def busy_deploy_ids(self) -> set:
        with self._lock:
            return {self.current["id"]} if self.current and self.current.get("id") else set()

    def record_event(self, app_id: str, kind: str, text: str) -> None:
        self.activity.append({"at": self.now(), "app": app_id, "kind": kind, "text": text[:500]})
        self.log.info("%s %s: %s", app_id, kind, text[:500])

    def wake(self) -> None:
        with self._cond:
            self._cond.notify_all()

    def mode_of(self, info, st: dict) -> str:
        m = st.get("mode_override")
        if m in ("auto", "ask", "off"):
            if info.kind == "new" and info.conf.get("trades") and m == "auto":
                return "ask"
            return m
        return info.conf.get("deploy", "auto")

    def data_dir(self, info) -> Path:
        entry = (self.ctx.conf.get("legacy") or {}).get(info.id) or {}
        if info.kind == "legacy" and entry.get("data_dir"):
            return Path(entry["data_dir"])
        return Path(info.live) / "data"

    def data_path(self, info, rel: str) -> Path:
        rel = rel.replace("\\", "/")
        if rel.lower().startswith("data/"):
            return self.data_dir(info) / rel[5:]
        return Path(info.live) / rel

    def fixer_fresh(self, info) -> bool:
        fl = info.conf.get("fixer_lock") or {}
        try:
            if fl.get("file"):
                p = self.data_path(info, fl["file"])
                return self.now() - p.stat().st_mtime < float(fl.get("fresh_s", 2100))
            if fl.get("status_json"):
                p = self.data_path(info, fl["status_json"])
                if p.stat().st_size > 1024 * 1024:
                    return False
                data = json.loads(p.read_text(encoding="utf-8-sig"))
                return bool(isinstance(data, dict) and data.get(fl.get("key", "fixing")))
        except (OSError, ValueError):
            return False
        return False

    # ---- events -----------------------------------------------------------------------------------------------------
    def _dir_key(self, folder: str, path: str):
        path = str(path or "").replace("\\", "/").lstrip("/")
        if folder == "apps":
            top = path.split("/", 1)[0]
            if not top or top.startswith(("_", ".")):
                return None
            return ("apps", top.casefold())
        if folder == "rt" or folder.startswith("app-"):
            return (folder, "")
        return None

    def mark_changed_path(self, folder: str, path: str, device: str = "") -> None:
        key = self._dir_key(folder, path)
        if key is None:
            return
        with self._lock:
            prev = self.changes.get(key) or {}
            self.changes[key] = {"at": self.now(), "device": device or prev.get("device", "")}

    def on_item(self, folder, path, action, device, t) -> None:
        self.mark_changed_path(folder, path, device if device != "local" else "local")

    def on_item_finished(self, ev: dict) -> None:
        d = ev.get("data") or {}
        self.mark_changed_path(d.get("folder") or "", d.get("item") or "")

    def on_local_index(self, ev: dict) -> None:
        d = ev.get("data") or {}
        for f in (d.get("filenames") or [])[:5000]:
            self.mark_changed_path(d.get("folder") or "", f, "local")

    def on_device(self, ev: dict) -> None:
        d = ev.get("data") or {}
        dev = d.get("id") or d.get("device") or ""
        if not dev:
            return
        if ev.get("type") == "DeviceDisconnected":
            self.dev_down_since.setdefault(dev, self.now())
        else:
            self.dev_down_since.pop(dev, None)

    # ---- registry ---------------------------------------------------------------------------------------------------
    def refresh_registry(self) -> None:
        known = {i: (self.get_state(i) or {}) for i in self.all_state_ids()}
        res = registry.scan(self.ctx, known)
        now = self.now()
        with self._lock:
            self.scan = res
            self.apps = dict(res.apps)
        for app_id, info in res.apps.items():
            st = known.get(app_id) or {}
            fields = {}
            base = {"name": info.name, "kind": info.kind, "workspace": str(info.workspace), "live": str(info.live),
                    "folder": info.folder_id, "protected": bool(info.conf.get("protected"))}
            for k, v in base.items():
                if st.get(k) != v:
                    fields[k] = v
            if info.kind == "legacy" and st.get("port") != info.conf.get("port"):
                fields["port"] = info.conf.get("port")
            if st.get("workspace") and st.get("workspace") != str(info.workspace):
                self.record_event(app_id, "rename", f"now at {info.workspace} (was {st.get('workspace')})")
                if info.kind == "new" and st.get("port"):
                    self._rename_entry(info, st)
            if st.get("state") in ("missing", "retired", None) or not st:
                fields["missing_since"] = None
                if st.get("state") == "retired":
                    fields.update(state="waiting", reason="the app folder is back", release=None, history=[],
                                  retired_to=st.get("retired_to"))
                elif st.get("state") == "missing" or not st:
                    fields.update(state="waiting" if st else "waiting", reason="")
            if "mode" not in st:
                fields["mode"] = info.conf.get("deploy", "auto")
            if info.kind == "legacy" and "bootstrap" not in st:
                fields["bootstrap"] = "pending" if (self.conf("bootstrap") != "skip") else "done"
            if fields:
                self.set_app(app_id, **fields)
        for app_id, st in known.items():
            if app_id in res.apps or not st or st.get("state") in ("retired",):
                continue
            if st.get("state") != "missing":
                if st.get("kind") == "legacy" or st.get("protected"):
                    reason = "missing on the PC, still running on the server"
                else:
                    reason = "the app folder is gone; it is retired after a grace period"
                self.set_app(app_id, state="missing", reason=reason, missing_since=st.get("missing_since") or now)
                self.record_event(app_id, "missing", reason)
        # suggested manifests for app-like folders without one
        for slug, s in res.suggested.items():
            p = Path(self.ctx.paths.server_dir) / "suggested" / slug / "server-app.json"
            text = json.dumps(s["manifest"], indent=2) + "\n"
            try:
                cur = p.read_text(encoding="utf-8")
            except OSError:
                cur = None
            if cur != text:
                self.ctx.state.write_text_atomic(p, text)

    def _rename_entry(self, info, st: dict) -> None:
        try:
            cur = launcherio.get(self.ctx.paths.launcher_apps, info.id)
            if cur and cur.get("name") != info.name:
                cur["name"] = info.name
                launcherio.upsert(self.ctx.paths.launcher_apps, cur)
        except launcherio.LauncherIOError as e:
            self.log.error("apps.json rename of %s failed: %s", info.id, e)

    # ---- the tick ---------------------------------------------------------------------------------------------------
    def tick(self):
        now = self.now()
        try:
            self.refresh_registry()
        except Exception:
            self.log.error("registry scan failed:\n%s", traceback.format_exc())
        try:
            self.bootstrap.check()
        except Exception:
            self.log.error("bootstrap check failed:\n%s", traceback.format_exc())
        self.process_requests()
        if now - self.last_rescan >= float(self.conf("rescan_s")):
            self.last_rescan = now
            self.sigs = {k: (None,) + tuple(v[1:]) for k, v in self.sigs.items()}
            promote._default_cache._c.clear()
        for app_id in list(self.apps):
            try:
                self.evaluate(app_id)
            except Exception:
                self.log.error("evaluating %s failed:\n%s", app_id, traceback.format_exc())
        self.check_watches()
        self.retire_check()
        if now - self.last_status >= float(self.conf("status_every_s")):
            self.last_status = now
            self.write_status()
        if now - self.last_hk >= float(self.conf("housekeeping_s")):
            self.last_hk = now
            try:
                housekeeping.run(self)
            except Exception:
                self.log.error("housekeeping failed:\n%s", traceback.format_exc())
        return None

    def queued_ids(self) -> set:
        with self._lock:
            ids = {j["app"] for j in self.queue}
            if self.current:
                ids.add(self.current["app"])
            return ids

    def enqueue(self, job: dict) -> bool:
        with self._cond:
            if any(j["app"] == job["app"] and j["trigger"] == job["trigger"] for j in self.queue):
                return False
            if self.current and self.current.get("app") == job["app"] and job["trigger"] not in ("rollback",):
                return False
            job.setdefault("queued_at", self.now())
            self.queue.append(job)
            self._cond.notify_all()
        return True

    def mark_dirty(self, app_id: str, trigger: str = "sync", manual: bool = False, approve: bool = False) -> None:
        """Ask for a deploy check now (manual = the dashboard/CLI "Deploy now": skips the quiet gate)."""
        info = self.apps.get(app_id)
        if info is not None:
            with self._lock:
                key = (info.folder_id, info.rel.casefold())
                self.changes[key] = {"at": self.now(), "device": (self.changes.get(key) or {}).get("device", "")}
        fields = {"request": {"trigger": trigger, "manual": manual, "approve": approve, "at": self.now()}}
        if manual:
            fields["blocked_hash"] = None
        self.set_app(app_id, **fields)
        self.wake()

    # ---- workspace signature / candidate ----------------------------------------------------------------------------
    def tree(self, info) -> promote.AppTree:
        return promote.AppTree(registry.matcher_for(info), info.prefix)

    def ws_state(self, info) -> tuple:
        """(manifest hash of the workspace, newest file mtime, have_bytes). Cheap when nothing changed."""
        tree = self.tree(info)
        sig = promote.quick_signature(info.workspace, tree)
        prev = self.sigs.get(info.id)
        if prev and prev[0] == sig:
            return prev[1], prev[2], prev[3]
        files = promote.build_manifest(info.workspace, tree)
        h = promote.manifest_hash(files)
        newest = max((m["mtime"] for m in files.values()), default=0.0)
        have = sum(m["size"] for m in files.values())
        if prev is not None and prev[0] is not None and prev[1] != h:
            self.last_change[info.id] = self.now()
        elif prev is None:
            self.last_change.setdefault(info.id, 0.0)
        self.sigs[info.id] = (sig, h, newest, have)
        return h, newest, have

    def release_hash(self, app_id: str, st: dict) -> str | None:
        m = self.releases.manifest(app_id, st.get("release"))
        if not m:
            return None
        return m.get("hash") or promote.manifest_hash(m.get("files") or {})

    def change_info(self, info) -> dict:
        with self._lock:
            return dict(self.changes.get((info.folder_id, info.rel.casefold())) or {})

    def last_change_at(self, info, newest_mtime: float) -> float:
        ch = self.change_info(info)
        return max(float(ch.get("at") or 0.0), float(self.last_change.get(info.id) or 0.0), float(newest_mtime or 0.0)
                   if newest_mtime <= self.now() + 5 else 0.0)

    # ---- gates 1-4 + pre-checks -------------------------------------------------------------------------------------
    def evaluate(self, app_id: str) -> None:
        info = self.apps.get(app_id)
        if info is None or app_id in self.queued_ids():
            return
        st = self.get_state(app_id) or {}
        if st.get("state") == "retired":
            return
        req = st.get("request") or {}
        manual = bool(req.get("manual"))
        ws_hash, newest, have = self.ws_state(info)
        cur = self.release_hash(app_id, st)
        if not req:
            if cur is not None and ws_hash == cur:
                if st.get("held"):
                    if st.get("state") != "held":
                        self.set_app(app_id, state="held", reason="held from the dashboard")
                elif st.get("state") in ("waiting", "blocked", "held", "testing", "rolled_back", None):
                    self.set_app(app_id, state="live", reason="", blocked_hash=None, held_hash=None,
                                 rollback_hold_hash=None)
                self.upload.pop(app_id, None)
                self.clear_needs_you(f"ask-{app_id}")
                return
            if st.get("blocked_hash") and st["blocked_hash"] == ws_hash:
                return
            if st.get("held_hash") and st["held_hash"] == ws_hash and st.get("approved_hash") != ws_hash:
                return
            if st.get("rollback_hold_hash") and st["rollback_hold_hash"] == ws_hash:
                if st.get("state") != "rolled_back":
                    self.set_app(app_id, state="rolled_back",
                                 reason="the update was rolled back; it waits until the app changes again")
                return
        ok, state, reason = self.pre_gates(info, st, manual=manual, newest=newest, have=have)
        if not ok:
            if st.get("state") != state or st.get("reason") != reason:
                self.set_app(app_id, state=state, reason=reason)
            return
        self.upload.pop(app_id, None)
        trigger = req.get("trigger") or ("sync" if cur is not None or info.kind == "new" else "sync")
        self.set_app(app_id, state="waiting", reason="queued for deploy")
        self.enqueue({"app": app_id, "trigger": trigger, "manual": manual, "approve": bool(req.get("approve"))})

    def pre_gates(self, info, st: dict, manual: bool = False, newest: float = 0.0, have: int = 0,
                  recheck: bool = False) -> tuple:
        """(ok, state, reason) for gates 1-4 and the cheap pre-checks (fixer, disk, blackout)."""
        ok, state, reason = self.gate_hold(info, st, manual)
        if not ok:
            return ok, state, reason
        if not manual:
            ok, reason = self.gate_quiet(info, newest)
            if not ok:
                return False, "waiting", reason
        ok, reason = self.gate_sync(info, have)
        if not ok:
            return False, "waiting", reason
        conflicts = promote.scan_names(info.workspace, promote.is_conflict)
        if conflicts:
            self.note_needs_you(f"conflict-{info.id}", f"{info.name}: a sync conflict copy ({conflicts[0]}) holds "
                                                       "updates. Resolve it on the dashboard (Apps).")
            return False, "held", f"a sync conflict copy holds updates: {conflicts[0]}"
        self.clear_needs_you(f"conflict-{info.id}")
        if self.fixer_fresh(info):
            return False, "waiting", "the automatic fixer is working on this app"
        ok, reason = self.gate_disk(info)
        if not ok:
            return False, "waiting", reason
        ok, reason = self.gate_blackout(info)
        if not ok:
            return False, "waiting", reason
        return True, "waiting", ""

    def global_hold(self) -> dict | None:
        return self.dstate().get("global_hold") or None

    def gate_hold(self, info, st: dict, manual: bool) -> tuple:
        if (Path(info.workspace) / ".deploy-hold").exists():
            return False, "held", "a .deploy-hold file is in the app folder"
        if st.get("held"):
            return False, "held", "held from the dashboard"
        md = getattr(self.ctx, "massdelete", None)
        if md is not None and md.holding():
            return False, "held", "many files were deleted at once: all updates are held"
        gh = self.global_hold()
        if gh:
            return False, "held", f"all updates are held: {gh.get('reason', '')}"
        if st.get("bootstrap") == "pending":
            return False, "waiting", "waiting for the first full sync (observe only)"
        if st.get("bootstrap") == "needs_choice":
            return False, "needs_choice", "the PC and the server differ: choose which copy is newer"
        if info.errors:
            return False, "blocked", "server-app.json: " + "; ".join(info.errors)[:400]
        mode = self.mode_of(info, st)
        if mode == "off":
            return False, "held", "automatic updates are off for this app"
        if info.kind == "new" and info.conf.get("trades") and not st.get("allow_trading"):
            self.note_needs_you(f"trade-{info.id}", f"{info.name} wants to trade: press \"Allow this app to trade\" "
                                                    "on the Apps page if that is intended.")
            return False, "held", "needs your OK: Allow this app to trade"
        if mode == "ask" and not manual:
            self.note_needs_you(f"ask-{info.id}", f"{info.name} has a new version waiting for your OK "
                                                  "(Deploy now on the Apps page).")
            return False, "waiting", "needs your OK: press Deploy now"
        return True, "waiting", ""

    def gate_quiet(self, info, newest: float) -> tuple:
        quiet = float(info.conf.get("quiet_s", 20))
        req = Path(info.workspace) / ".deploy-request.json"
        try:
            rq = req.stat().st_mtime
            others = max((m for m in [self._newest_except(info, req)] if m is not None), default=0.0)
            if rq > others:
                return True, ""
        except OSError:
            pass
        last = self.last_change_at(info, newest)
        left = quiet - (self.now() - last)
        if left > 0:
            return False, "waiting for edits to stop (quiet period)"
        return True, ""

    def _newest_except(self, info, skip: Path) -> float:
        newest = 0.0
        for rel, p, st in self.tree(info).walk(info.workspace):
            if p.name == skip.name and p.parent == skip.parent:
                continue
            newest = max(newest, st.st_mtime)
        return newest

    def gate_sync(self, info, have: int = 0) -> tuple:
        st = self.ctx.st
        if not getattr(st, "enabled", True):
            return True, ""
        fid = info.folder_id
        try:
            s = st.db_status(fid)
        except STDown:
            return False, "sync (Syncthing) is not running"
        except STError as e:
            if getattr(e, "status", 0) == 404:
                return True, ""                          # the folder is not shared (yet): local edits only
            return False, f"cannot read the sync state ({e})"
        need = int(s.get("needFiles") or 0) + int(s.get("needDeletes") or 0)
        state = s.get("state") or ""
        if state not in ("idle", "") or need:
            up = self._track_upload(info, s, have)
            if need or state in ("syncing", "sync-preparing", "sync-waiting"):
                frm = f" from {up['from']}" if up.get("from") else ""
                if up["need_items"]:
                    return False, (f"files are still arriving{frm}: {up['need_items']} file"
                                   f"{'s' if up['need_items'] != 1 else ''}, {fmt_bytes(up['need_bytes'])} left, "
                                   f"{up['pct']:g}%")
                return False, f"files are still arriving{frm}"
            return False, f"sync is busy ({state})"
        if int(s.get("pullErrors") or 0):
            return False, "sync reports errors for this folder"
        tmp = promote.scan_names(info.workspace, promote.is_st_tmp)
        if tmp:
            self._track_upload(info, s, have)
            return False, "a file is still being transferred"
        self.upload.pop(info.id, None)
        dev = self.change_info(info).get("device") or ""
        if dev and dev != "local":
            ok, why = self._device_ok(dev)
            if not ok:
                return False, why
        return True, ""

    def _device_ok(self, short: str) -> tuple:
        try:
            conns = (self.ctx.st.connections() or {}).get("connections") or {}
        except STError:
            return True, ""
        full = next((k for k in conns if k.replace("-", "").upper().startswith(short.replace("-", "").upper())
                     or k.upper().startswith(short.upper())), None)
        if full is None:
            return True, ""
        if conns[full].get("connected"):
            self.dev_down_since.pop(full, None)
            return True, ""
        since = self.dev_down_since.setdefault(full, self.now())
        grace = float(self.conf("disconnect_grace_s"))
        if self.now() - since > grace:
            return True, ""
        return False, f"waiting for {self._device_name(full) or full[:7]} to reconnect (it sent the last change)"

    def _device_name(self, dev: str) -> str:
        if not dev or dev == "local":
            return ""
        t, names = self._dev_names
        if self.now() - t > 60:
            names = {}
            try:
                for d in self.ctx.st.devices() or []:
                    names[d.get("deviceID", "")] = d.get("name") or ""
            except STError:
                pass
            self._dev_names = (self.now(), names)
        for k, v in names.items():
            if k == dev or k.replace("-", "").upper().startswith(dev.replace("-", "").upper()):
                return v or k[:7]
        return ""

    def _track_upload(self, info, s: dict, have: int) -> dict:
        """Files still to arrive for this app (what the PC has not finished uploading): items, bytes, %, rate, eta.
        addendum H11 server-side view ("source": "server"); U6 draws the per-app bar from it."""
        items = byts = 0
        exact = False
        try:
            prefix = info.prefix.casefold()
            page = 1
            while page <= 20:
                r = self.ctx.st.need(info.folder_id, page=page, perpage=500) or {}
                lst = (r.get("progress") or []) + (r.get("queued") or []) + (r.get("rest") or [])
                for it in lst:
                    name = str(it.get("name") or "").replace("\\", "/")
                    if not prefix or name.casefold().startswith(prefix):
                        items += 1
                        byts += int(it.get("size") or 0)
                exact = True
                if len(lst) < 500:
                    break
                page += 1
        except (STError, AttributeError, TypeError, ValueError):
            exact = False
        if not exact:
            items = int(s.get("needFiles") or 0)
            byts = int(s.get("needBytes") or 0)
        now = self.now()
        samples = self._upload_samples.setdefault(info.id, collections.deque())
        samples.append((now, byts))
        while samples and now - samples[0][0] > 60:
            samples.popleft()
        rate = None
        if len(samples) >= 2 and samples[-1][0] > samples[0][0]:
            cleared = samples[0][1] - samples[-1][1]
            if cleared > 0:
                rate = cleared / (samples[-1][0] - samples[0][0])
        total = have + byts
        pct = round(100.0 * (1 - byts / total), 1) if total and byts else 100.0
        eta = int(byts / rate) if rate else None
        frm = self._device_name(self.change_info(info).get("device", ""))
        text = (f"{items} file{'s' if items != 1 else ''}, {fmt_bytes(byts)} left, {pct:g}%"
                + (f", ~{eta} s" if eta is not None else ", estimating..."))
        up = {"need_items": items, "need_bytes": byts, "pct": pct, "rate_bps": int(rate) if rate else 0,
              "eta_s": eta, "from": frm, "source": "server", "text": text, "at": now, "have_bytes": int(have or 0)}
        self.upload[info.id] = up
        return up

    def gate_disk(self, info, size: int = 0) -> tuple:
        try:
            free = float(self.disk_free(self.ctx.paths.home))
        except OSError:
            return True, ""
        need = float(self.conf("min_free_gb"))
        if free < need:
            return False, f"less than {need:g} GB free on the server disk ({free:.1f} GB)"
        if size and free * 1024 ** 3 <= 3 * size:
            return False, f"not enough disk space for this app ({free:.1f} GB free, it needs 3x its size)"
        return True, ""

    def gate_blackout(self, info) -> tuple:
        win = info.conf.get("blackout_ny") or []
        if not win:
            return True, ""
        now = self.now()
        if nytime.in_windows(now, win):
            end = nytime.window_end(now, win)
            until = nytime.ny_datetime(end).strftime("%H:%M") if end else "later"
            return False, f"no updates between {win[0][0]} and {win[0][1]} New York time (until {until} NY)"
        return True, ""

    # ---- worker -----------------------------------------------------------------------------------------------------
    def next_job(self, timeout: float = 1.0):
        with self._cond:
            if not self.queue:
                self._cond.wait(timeout)
            if not self.queue:
                return None
            job = self.queue.popleft()
            self.current = dict(job)
            return job

    def worker_loop(self):
        while not self.ctx.stopping.is_set():
            job = self.next_job(1.0)
            if job is None:
                continue
            self.run_job(job)

    def run_pending(self, limit: int = 50) -> int:
        """Run queued jobs in this thread (tests and the CLI ctx). Returns how many ran."""
        n = 0
        while n < limit:
            job = self.next_job(0)
            if job is None:
                break
            self.run_job(job)
            n += 1
        return n

    def run_job(self, job: dict) -> dict | None:
        app_id = job["app"]
        try:
            with self.app_lock(app_id):
                if job["trigger"] == "rollback":
                    return self.rollback_job(job)
                if job["trigger"] == "resume":
                    return self.resume_job(job)
                info = self.apps.get(app_id)
                if info is None:
                    return None
                return self.deploy(info, job)
        except Exception:
            self.log.error("deploy job %s failed:\n%s", job, traceback.format_exc())
            try:
                self.set_app(app_id, state="blocked", reason="the deployer hit an internal error (see hub.log)")
            except Exception:
                pass
            return None
        finally:
            with self._lock:
                self.current = None

    # ---- environment ------------------------------------------------------------------------------------------------
    def python_for(self, st: dict) -> str:
        v = st.get("venv")
        live = st.get("live")
        if v and live:
            p = _venv.venv_python(Path(live) / v)
            if p.is_file():
                return str(p)
        return str(self.ctx.paths.python)

    def safe_path(self, extra_first=()) -> str:
        if self.conf("test_path"):
            return str(self.conf("test_path"))
        py = Path(self.ctx.paths.python).parent
        win = os.environ.get("SystemRoot") or r"C:\Windows"
        parts = list(extra_first) + [str(py), str(py / "Scripts"), os.path.join(win, "System32"), win,
                                     os.path.join(win, "System32", "Wbem"),
                                     os.path.join(win, "System32", "WindowsPowerShell", "v1.0")]
        return os.pathsep.join(parts)

    def test_env(self, info, stage_root: Path, python: str) -> dict:
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("RT_", "TVC_", "HANKO_", "HUB_ST_"))
               and k.upper() not in LAUNCHER_ENV}
        dirs = {"LOCALAPPDATA": stage_root / "_localappdata", "APPDATA": stage_root / "_appdata",
                "TEMP": stage_root / "_tmp", "TMP": stage_root / "_tmp"}
        for k, d in dirs.items():
            d.mkdir(parents=True, exist_ok=True)
            env[k] = str(d)
        sdata = stage_root / "_data"
        sdata.mkdir(parents=True, exist_ok=True)
        env.update(HUB_STAGING="1", HTTP_PROXY="http://127.0.0.1:9", HTTPS_PROXY="http://127.0.0.1:9",
                   http_proxy="http://127.0.0.1:9", https_proxy="http://127.0.0.1:9",
                   NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost", PYTHONIOENCODING="utf-8",
                   PYTHONDONTWRITEBYTECODE="1", HUB_TEST_DATA=str(sdata))
        scripts = [str(Path(python).parent)] if Path(python).parent != Path(self.ctx.paths.python).parent else []
        env["PATH"] = self.safe_path(scripts)
        for k, v in (info.conf.get("env_test") or {}).items():
            env[str(k)] = str(v).replace("{stage_data}", str(sdata)).replace("{stage}", str(stage_root))
        return env

    def clean_env(self) -> dict:
        return {k: v for k, v in os.environ.items()
                if not k.upper().startswith(("RT_", "TVC_", "HANKO_")) and k.upper() != "HUB_STAGING"
                and k.upper() not in LAUNCHER_ENV}

    def _fence_pass(self) -> dict:
        """Gate 9 (money-3): one engine-fence pass right before `app.engine check`, so Reverse Trading's fence lease
        (engine.json fence_ok_at) is fresh when the fence allows it. Returns the fence's lease status ({} if none)."""
        fence = getattr(self.ctx, "fence", None)
        if fence is None:
            return {}
        try:
            fence.check()
            return fence.lease_status() if hasattr(fence, "lease_status") else {}
        except Exception as e:                       # the check below then fails closed on its own
            self.log.warning("engine fence pass before the engine check failed: %s", e)
            return {"ok": False, "why": f"the fence pass failed: {e}"}

    def sequence(self, fid: str):
        st = self.ctx.st
        if not getattr(st, "enabled", True):
            return None
        try:
            return (st.db_status(fid) or {}).get("sequence")
        except STError:
            return None

    # ---- gates 5-17 -------------------------------------------------------------------------------------------------
    def deploy(self, info, job: dict) -> dict | None:
        app_id = info.id
        st = self.get_state(app_id) or {}
        manual = bool(job.get("manual"))
        ok, state, reason = self.pre_gates(info, st, manual=manual, newest=self.sigs.get(app_id, (0, 0, 0, 0))[2],
                                           have=self.sigs.get(app_id, (0, 0, 0, 0))[3], recheck=True)
        if not ok:
            self.set_app(app_id, state=state, reason=reason)
            return None
        did = new_deploy_id(self.now())
        run = Run(self, app_id, did, job.get("trigger") or "sync")
        with self._lock:
            self.current = {"app": app_id, "id": did, "trigger": run.trigger, "at": run.started}
        self.set_app(app_id, state="testing", reason="checking the new version", request=None)
        stage_root = Path(self.ctx.paths.stage) / did
        lock_path, toucher = None, None
        try:
            # gate 5: snapshot
            t0 = time.time()
            seq1 = self.sequence(info.folder_id)
            stage_app = stage_root / (info.rel or Path(info.workspace).name)
            rels = [r for r, _p, _s in self.tree(info).walk(info.workspace)]
            try:
                promote.copy_files(info.workspace, stage_app, rels)
            except OSError as e:
                raise Stop("waiting", f"a file changed while it was copied ({type(e).__name__})")
            seq2 = self.sequence(info.folder_id)
            if seq1 != seq2:
                self.last_change[app_id] = self.now()
                raise Stop("waiting", "more changes arrived during the snapshot")
            cand = promote.build_manifest(stage_app, promote.AppTree(None, ""), cache=promote.HashCache())
            cand_hash = promote.manifest_hash(cand)
            cur_rel = st.get("release")
            cur_files = self.releases.files(app_id, cur_rel)
            run.step("snapshot", True, t0, f"{len(cand)} files")
            if cur_files is not None and promote.manifest_hash(cur_files) == cand_hash:
                raise Stop("nothing", "")
            changed, deleted = promote.diff(cur_files, cand)
            run.rec["changed"], run.rec["deleted"] = changed[:500], deleted[:500]
            run.say(f"changed: {len(changed)}, deleted: {len(deleted)}")
            # gate 6: mass-change guard. A broken trading guard (the double-order protection) can never be approved:
            # it blocks until the guard is back (or the owner changes the guard itself in the app's configuration).
            t0 = time.time()
            guard = self.guard_problems(info, stage_app, cand)
            if guard:
                run.step("trading guard", False, t0, "; ".join(guard))
                raise Stop("blocked", "; ".join(guard) + " - this cannot be approved: put the trading guard back")
            problems = self.mass_change_problems(info, stage_app, cand, cur_files, deleted)
            approved = bool(job.get("approve")) or st.get("approved_hash") == cand_hash
            if problems and not approved:
                run.step("mass-change guard", False, t0, "; ".join(problems))
                self.set_app(app_id, held_hash=cand_hash)
                self.note_needs_you(f"approve-{app_id}", f"{info.name}: the new version needs your OK: "
                                    f"{'; '.join(problems)}. Press Deploy now to accept it.")
                raise Stop("held", "needs your OK: " + "; ".join(problems))
            run.step("mass-change guard", True, t0, "approved by the owner" if problems else "")
            self.clear_needs_you(f"approve-{app_id}")
            # gate 7: fixer + back-port
            t0 = time.time()
            if self.fixer_fresh(info):
                raise Stop("waiting", "the automatic fixer is working on this app")
            bp = getattr(self.ctx, "backport", None)
            if bp is not None and cur_rel and Path(info.live).is_dir():
                r = bp.run_app(app_id, for_deploy=True)
                if r.get("pending"):
                    raise Stop("waiting", "a change made on the server is settling (back-port)")
                if r.get("changed"):
                    run.step("back-port", True, t0, "server edits handled first; starting again")
                    self.last_change[app_id] = self.now()
                    raise Stop("waiting", "server edits were copied back first")
            run.step("fixer/back-port", True, t0)
            # dependencies (built before the static checks and the tests; spec 4.5)
            python = str(self.ctx.paths.python)
            venv_name = None
            if info.kind == "new":
                if _venv.node_missing(info.conf.get("run") or []):
                    raise Stop("blocked", "needs Node.js on the server (one-time install, your OK)")
                req = info.conf.get("requirements")
                if req and (stage_app / req).is_file():
                    t0 = time.time()
                    if not self.ctx.conf.get("deps_auto_install", True):
                        raise Stop("held", "needs your OK to install its packages (deps_auto_install is off)")
                    try:
                        v = _venv.ensure(info.live, stage_app / req, python, bool(info.conf.get("allow_source_build")),
                                         self.ctx.conf.get("deploy") or {}, self._venv_runner, timeout=900)
                    except _venv.VenvError as e:
                        run.step("dependencies", False, t0, str(e))
                        raise Stop("blocked", str(e))
                    if v.get("output"):
                        run.output("pip", v["output"])
                    venv_name, python = v["venv"], v["python"]
                    run.step("dependencies", True, t0, venv_name + (" (built)" if v["created"] else " (reused)"))
            env = self.test_env(info, stage_root, python)
            # gate 8: static checks
            t0 = time.time()
            rc, out, timed = self.runner([python, "-m", "compileall", "-q", "-j", "0", "."], stage_app, env, 600)
            if rc != 0 or timed:
                run.output("compileall", out)
                run.step("compile", False, t0, _last_line(out) or "does not compile")
                raise Stop("blocked", "the code does not compile: " + (_last_line(out) or "")[:200])
            run.step("compile", True, t0)
            mod = info.conf.get("import_check")
            if mod:
                t0 = time.time()
                if not _manifest.MODULE_RE.match(str(mod)):
                    raise Stop("blocked", f"bad import_check {mod!r}")
                rc, out, timed = self.runner([python, "-c", f"import {mod}"], stage_app, env, 300)
                if rc != 0 or timed:
                    run.output("import check", out)
                    run.step("import", False, t0, _last_line(out))
                    raise Stop("blocked", f"'import {mod}' fails: " + (_last_line(out) or "")[:200])
                run.step("import", True, t0)
            # gate 9: engine pre-check (trades:true)
            if info.conf.get("trades") and info.conf.get("engine_check", True):
                t0 = time.time()
                lease = self._fence_pass()
                rc, out, timed = self.runner([python, "-m", "app.engine", "check", "--root", str(info.live)],
                                             stage_app, self.clean_env(), 120)
                mode = ""
                try:
                    js = json.loads(out.strip().splitlines()[-1]) if out.strip() else {}
                    mode = js.get("mode", "") if isinstance(js, dict) else ""
                except (ValueError, IndexError):
                    js = {}
                if rc != 0 or mode != "engine" or timed:
                    run.output("engine check", out)
                    why = str(js.get("why") or "") if isinstance(js, dict) else ""
                    if mode == "unknown" and "fence_ok_at" in why:
                        # money-3: Reverse Trading needs the hub's fence lease. Blocked (not waiting): no retry
                        # churn, the reason stays on the card, and Deploy now (or the next change) tries again.
                        fw = str((lease or {}).get("why") or "") or "no fence pass has confirmed yet"
                        run.step("engine pre-check", False, t0, "the hub's engine fence has not confirmed yet")
                        raise Stop("blocked", f"the hub's engine fence has not confirmed yet ({fw}); the live app "
                                              "is view-only until it does. Press Deploy now again once the "
                                              "engine-lease alarm is gone.")
                    run.step("engine pre-check", False, t0, f"mode {mode or '?'}")
                    raise Stop("blocked", f"the engine pre-check says mode {mode or 'unknown'}, not engine")
                run.step("engine pre-check", True, t0)
            # gate 10: tests (deploying.lock held from here to the end of the promote)
            lock_path = self.write_lock(info, did)
            if lock_path is not None:
                toucher = LockToucher(lock_path, float(self.conf("lock_touch_s"))).start()
            test = info.conf.get("test")
            if test:
                t0 = time.time()
                cmd = _manifest.substitute(list(test), python)
                ok_t, out = self._run_tests(info, cmd, stage_app, env, run)
                run.rec["tests"] = test_summary(out)
                if not ok_t:
                    run.output("tests", out)
                    run.step("tests", False, t0, run.rec["tests"] or _last_line(out))
                    raise Stop("blocked", "the tests failed" + (f" ({run.rec['tests']})" if run.rec["tests"] else ""))
                run.output("tests", out)
                run.step("tests", True, t0, run.rec["tests"])
            else:
                run.say("no tests configured")
            # gate 11: disk
            ok_d, why = self.gate_disk(info, promote.tree_size(stage_app))
            if not ok_d:
                raise Stop("waiting", why)
            # gate 12: blackout
            ok_b, why = self.gate_blackout(info)
            if not ok_b:
                raise Stop("waiting", why)
            # gate 13: promote
            return self.promote_and_check(info, st, run, stage_app, cand, cur_rel, cur_files, venv_name, lock_path,
                                          toucher)
        except Stop as s:
            return self._stopped(info, run, s, stage_root, lock_path, toucher, did)
        finally:
            if toucher is not None:
                toucher.stop()
            promote.rmtree(stage_root)

    def _stopped(self, info, run: Run, s: Stop, stage_root, lock_path, toucher, did) -> dict | None:
        app_id = info.id
        if toucher is not None:
            toucher.stop()
        self.remove_lock(lock_path, did)
        if s.kind == "nothing":
            self.set_app(app_id, state="live", reason="", blocked_hash=None, held_hash=None)
            return None
        if s.kind == "waiting":
            self.set_app(app_id, state="waiting", reason=s.reason)
            run.say(f"back to waiting: {s.reason}")
            return None
        h = self.sigs.get(app_id, (None, None))[1]
        run.rec["result"] = "held" if s.kind == "held" else "blocked"
        run.rec["error"] = s.reason
        fields = {"state": "held" if s.kind == "held" else "blocked", "reason": s.reason}
        if s.kind == "blocked":
            fields["blocked_hash"] = h
        self.set_app(app_id, **fields)
        self.finish_record(info, run)
        return run.rec

    def _venv_runner(self, cmd, cwd, env_extra, timeout):
        env = self.clean_env()
        env.update(env_extra or {})
        return self.runner(cmd, cwd, env, timeout)

    def _run_tests(self, info, cmd: list, cwd: Path, env: dict, run: Run) -> tuple:
        timeout = float(info.conf.get("test_timeout_s", 900))
        for attempt in (1, 2):
            fixer_before = self.fixer_fresh(info) or self._ramwatch_busy()
            rc, out, timed = self.runner(cmd, cwd, env, timeout)
            if timed:
                out += f"\n(the tests did not finish within {int(timeout)} s and were stopped)\n"
            if rc == 0 and not timed:
                return True, out
            overlapped = fixer_before or self.fixer_fresh(info) or self._ramwatch_busy()
            if attempt == 1 and overlapped:
                run.say("the tests failed while a fixer/RAM-watcher run overlapped: trying once more")
                continue
            return False, out
        return False, ""

    def _ramwatch_busy(self) -> bool:
        return any(self.pid_on(p) for p in (8793, 8798, 8799))

    def mass_change_problems(self, info, stage_app: Path, cand: dict, cur_files: dict | None, deleted: list) -> list:
        problems = []
        if cur_files:
            n = len(cur_files)
            if len(deleted) > int(self.conf("mass_delete_files")) or (n and 100.0 * len(deleted) / n >
                                                                       float(self.conf("mass_delete_pct"))):
                problems.append(f"it would delete {len(deleted)} of the {n} files")
        names = {k.casefold() for k in cand}
        if info.kind == "legacy":
            entry = info.conf.get("entry") or "server.py"
            if entry.casefold() not in names:
                problems.append(f"the entry point {entry} is missing")
        else:
            if not _manifest.entry_exists(stage_app, info.conf.get("run") or [], files=names):
                problems.append(f"the entry point {_manifest.entry_point(info.conf.get('run') or [])} is missing")
        return problems

    def guard_problems(self, info, stage_app: Path, cand: dict) -> list:
        """The trading guard of a trades:true app (files that must exist, patterns that must match). Never approvable."""
        problems = []
        names = {k.casefold() for k in cand}
        if info.conf.get("trades"):
            g = info.conf.get("guard") or {}
            for f in g.get("files") or []:
                if f.casefold() not in names:
                    problems.append(f"the trading guard file {f} is missing")
            for f, pat in (g.get("regex") or {}).items():
                p = stage_app / f
                try:
                    text = p.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    problems.append(f"the trading guard in {f} is missing")
                    continue
                try:
                    if not re.search(pat, text):
                        problems.append(f"the trading guard in {f} no longer matches")
                except re.error:
                    problems.append(f"the guard pattern for {f} is invalid")
        return problems

    # ---- deploying.lock -------------------------------------------------------------------------------------------
    def write_lock(self, info, did: str) -> Path | None:
        if not Path(info.live).is_dir():
            return None
        ddir = self.data_dir(info)
        ddir.mkdir(parents=True, exist_ok=True)
        p = ddir / "deploying.lock"
        self.ctx.state.write_json_atomic(p, {"by": "server-hub", "deploy": did, "pid": os.getpid(),
                                             "at": int(self.now())}, indent=None)
        return p

    def remove_lock(self, path: Path | None, did: str) -> None:
        if path is None:
            return
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("deploy") not in (did, None):
                return                                     # someone else's lock: leave it
        except (OSError, ValueError):
            pass
        try:
            Path(path).unlink()
        except OSError:
            pass

    # ---- promote, restart, health -----------------------------------------------------------------------------------
    def kill_port(self, port: int) -> int | None:
        hub_port = getattr(self.ctx.web, "port", None)
        if port in NEVER_KILL or 9700 <= port <= 9999 or port == hub_port or port == 8790:
            self.log.error("refusing to kill the process on port %s", port)
            return None
        if self.ctx.test and port in LIVE_PORTS:
            self.log.error("test instance: refusing to kill the process on live port %s", port)
            return None
        pid = self.pid_on(port)
        if not pid or pid == os.getpid():
            return None
        kill_tree(pid)
        return pid

    def app_cmd(self, info, venv_name: str | None) -> list:
        run = list(info.conf.get("run") or [])
        if venv_name:
            py = str(_venv.venv_python(Path(info.live) / venv_name))
            pyw = py.replace("python.exe", "pythonw.exe")
            run = [c.replace("{python}", py).replace("{pythonw}", pyw) for c in run]
        return run

    def promote_and_check(self, info, st: dict, run: Run, stage_app: Path, cand: dict, cur_rel, cur_files,
                          venv_name, lock_path, toucher) -> dict:
        app_id = info.id
        t0 = time.time()
        port = st.get("port")
        if info.kind == "new" and not isinstance(port, int):
            used = [s.get("port") for i in self.all_state_ids() if i != app_id
                    for s in [self.get_state(i) or {}] if isinstance(s.get("port"), int)]
            port, why = self.ports().allocate(info.conf.get("port", "auto"), used)
            if port is None:
                raise Stop("blocked", why)
            self.set_app(app_id, port=port)
            st["port"] = port
        if self.fixer_fresh(info):
            # the app's own fixer started while the tests ran (gate 7 was clear then): never write over its edits
            raise Stop("waiting", "the automatic fixer started working on this app; the deploy waits for it")
        new_rel = "r-" + run.id
        rdir = self.releases.create_from(app_id, new_rel, stage_app, cand, kind="deploy", deploy=run.id)
        first = not Path(info.live).is_dir() or cur_rel is None
        promoter = promote.Promoter(self.ctx, crash_after=self.promoter_hooks.get("crash_after"),
                                    before_touch=self.promoter_hooks.get("before_touch"))
        status_before = self._status(info, port) if info.kind == "legacy" else None
        promoter.begin(run.id, app_id=app_id, live=info.live, release=new_rel, release_dir=rdir, files=cand,
                       prev_files=cur_files, kind="deploy", prev_release=cur_rel)
        self.ctx.state.journal_update(run.id, port=port, venv=venv_name, prev_venv=st.get("venv"),
                                      restart=info.conf.get("restart"),
                                      web_version_before=(status_before or {}).get("web_version"))
        try:
            res = promoter.apply(run.id)
        except promote.PromoteError as e:
            if "could not keep a copy" not in str(e):
                raise
            self.ctx.state.journal_done(run.id)              # nothing was written: live is untouched
            run.step("promote", False, t0, str(e))
            raise Stop("blocked", str(e)) from None
        except OSError as e:
            # a file stayed locked past the 10 s retry: go back to the previous release (same procedure)
            run.step("promote", False, t0, f"{type(e).__name__}: {e}")
            if toucher is not None:
                toucher.stop()
            self.ctx.state.journal_done(run.id)
            return self.after_unhealthy(info, run, f"the new files could not be written ({e})", cur_rel, st,
                                        prev_files={**(cur_files or {}), **cand})
        if first and info.kind == "new":
            self._seed_data(info)
        hist = [h for h in (st.get("history") or []) if h != new_rel] + [new_rel]
        venvs = dict(st.get("venvs") or {})
        venvs[new_rel] = venv_name
        self.set_app(app_id, release=new_rel, history=hist, venv=venv_name, venvs=venvs, prev_release=cur_rel)
        run.rec["release"] = new_rel
        run.step("promote", True, t0, f"{len(res['written'])} written, {len(res['deleted'])} deleted"
                 + (", page files swapped" if res["web_touched"] else ""))
        self.note_saved(info, res)
        if toucher is not None:
            toucher.stop()
        restart_info = self.restart(info, st, venv_name, first, run)
        if info.conf.get("restart") == "self":
            self.remove_lock(lock_path, run.id)            # their watchers wait on it
            lock_removed = self.now()
        else:
            lock_removed = None
        ref = lock_removed or self.now()
        kind = self.change_kind(info, run.rec["changed"], run.rec["deleted"])
        t0 = time.time()
        self.set_app(app_id, state="testing", reason="waiting for the app to answer with the new version")
        ok, why = self.health(info, port, kind, ref, restart_info, (status_before or {}).get("web_version"))
        self.remove_lock(lock_path, run.id)
        run.step("health", ok, t0, why)
        if ok:
            self.ctx.state.journal_done(run.id)
            run.rec["result"] = "deployed"
            self.set_app(app_id, state="live", reason="", blocked_hash=None, held_hash=None, approved_hash=None,
                         rollback_hold_hash=None, start_fails=0, deployed_at=self.now())
            self.start_watch(info, port, run.id, restart_info)
            self._after_success(info, venv_name, st)
            self.finish_record(info, run)
            return run.rec
        # gate 16: rollback (or disable a new app that never started)
        return self.after_unhealthy(info, run, why, cur_rel, st)

    def note_saved(self, info, res: dict) -> None:
        """Tell the owner (event + chat) where the server's own edits went that a promote/rollback replaced."""
        saved = res.get("saved") or []
        if not saved:
            return
        text = (f"{info.name}: {len(saved)} file(s) that were changed on the server (not copied back to your PC yet) "
                f"were replaced by the update; the server's versions are kept in {res.get('saved_dir')}: "
                + ", ".join(sorted(saved)[:5]) + (" ..." if len(saved) > 5 else ""))
        self.record_event(info.id, "saved", text[:300])
        chat = getattr(self.ctx, "chat", None)
        if chat is not None:
            try:
                chat.post("hub", "info", text[:1000])
            except Exception:
                self.log.error("chat note failed:\n%s", traceback.format_exc())

    def _seed_data(self, info) -> None:
        seed = Path(info.workspace) / "data-seed"
        data = Path(info.live) / "data"
        if data.exists():
            return
        # an app whose folder came back after it was retired gets its OLD data\ back (a copy: the retired folder stays
        # as it is), not an empty seed; Restore would refuse later because the live folder exists by then
        rt = (self.get_state(info.id) or {}).get("retired_to")
        old = Path(rt) / "data" if rt else None
        if old is not None and old.is_dir():
            shutil.copytree(old, data)
            self.record_event(info.id, "data", f"data copied back from the retired copy {rt}")
            return
        if seed.is_dir():
            shutil.copytree(seed, data)

    def _after_success(self, info, venv_name, st) -> None:
        if info.kind == "new":
            prev_venv = st.get("venv")
            _venv.prune(info.live, [venv_name, prev_venv])
        self.ctx.alarms.clear(f"deploy-{info.id}")
        self.ctx.alarms.clear(f"deploy-slow-{info.id}")

    def change_kind(self, info, changed: list, deleted: list) -> str:
        allp = list(changed) + list(deleted)
        if info.conf.get("restart") != "self":
            return "code" if allp else "none"
        pats = [_glob_rx(p) for p in (info.conf.get("watch") or DEFAULT_WATCH)]
        if any(rx.match(p) for p in allp for rx in pats):
            return "code"
        if any(p.lower().startswith("web/") for p in allp):
            return "web"
        return "docs"

    def restart(self, info, st: dict, venv_name, first: bool, run: Run) -> dict:
        """spec 4.4 gate 13.5. Returns {"old_pid", "entry_changed"}."""
        out = {"old_pid": None, "entry_changed": False}
        if info.kind != "new":
            return out                                     # restart:self apps restart through their own watcher
        port = st["port"]
        entry = launcherio.entry(info.id, info.name, info.live, port, self.app_cmd(info, venv_name),
                                 info.conf.get("headers") or [], enabled=True)
        out["old_pid"] = self.pid_on(port)
        try:
            old = launcherio.get(self.ctx.paths.launcher_apps, info.id)
            changed = launcherio.upsert(self.ctx.paths.launcher_apps, entry)
        except launcherio.LauncherIOError as e:
            raise Stop("blocked", f"apps.json: {e}")
        # the launcher restarts an app when name/port/folder/cmd change or it is (re-)enabled; headers alone do not
        relaunch = old is None or old.get("enabled", True) is False or any(
            str(old.get(k)) != str(entry[k]) for k in ("name", "port", "folder", "cmd"))
        out["entry_changed"] = bool(changed and relaunch)
        if changed and relaunch:
            run.say("apps.json entry " + ("added" if old is None else "changed (the launcher restarts the app)"))
        elif info.conf.get("restart") == "kill" and out["old_pid"]:
            killed = self.kill_port(port)
            run.say(f"restart: killed pid {killed} on port {port}; the launcher starts it again")
        return out

    def _status(self, info, port) -> dict | None:
        if not isinstance(port, int):
            return None
        code, data, _err = self.http_get(port, info.conf.get("health") or "/",
                                         timeout=float(self.conf("health_timeout_s")))
        return data if code == 200 and isinstance(data, dict) else None

    def health(self, info, port, kind: str, ref: float, restart_info: dict, web_before) -> tuple:
        """spec 4.4 gate 14 / 4.3 classes. (ok, why)."""
        window = float(self.conf("health_window_s") or info.conf.get("health_window_s") or 90)
        poll = float(self.conf("poll_s"))
        checks = list(info.conf.get("health_checks") or ["status"])
        path = info.conf.get("health") or "/"
        start = self.now()
        deadline = start + window
        take_since = None
        alerted = False
        why = "no answer"
        old_pid = (restart_info or {}).get("old_pid")
        while True:
            now = self.now()
            if info.kind == "new" and old_pid and ((restart_info or {}).get("entry_changed")
                                                   or info.conf.get("restart") == "kill"):
                pid = self.pid_on(port)
                if pid == old_pid:
                    if now >= deadline:
                        return False, f"the old process (pid {old_pid}) did not stop within {int(window)} s"
                    why = "the old process still answers"
                    if self.ctx.sleep(poll):
                        return False, "the hub is stopping"
                    continue
            # the trading apps' /api/status can take several seconds (simulated or slow broker reads)
            code, data, err = self.http_get(port, path, timeout=float(self.conf("health_timeout_s")))
            data = data if isinstance(data, dict) else {}
            fails = []
            waiting_take = False
            for c in checks:
                if c == "status" and code != 200:
                    fails.append(f"HTTP {code or err}")
                elif c == "status_lt_500" and not (0 < code < 500):
                    fails.append(f"HTTP {code or err}")
                elif c == "started" and kind == "code" and code == 200:
                    try:
                        started = float(data["started"])
                    except (KeyError, TypeError, ValueError):
                        fails.append("no 'started' in the status")
                        continue
                    if started <= ref - 1:
                        waiting_take = True
                        fails.append("still running the old version")
                elif c == "loop_age":
                    try:
                        if float((data.get("health") or {}).get("loop_age", 1e9)) >= 60:
                            fails.append("its live-watching loop is not running")
                    except (TypeError, ValueError):
                        fails.append("no loop_age in the status")
                elif c == "prices" and ((data.get("health") or {}).get("jobs") or {}).get("prices") is not True:
                    fails.append("its price job is not running")
                elif c == "not_stale" and data.get("stale") is not False:
                    fails.append("it reports old code (stale)")
                elif c == "is_engine" and (data.get("engine") or {}).get("is_engine") is not True:
                    fails.append("it is not the trading engine (is_engine is not true)")
            if kind == "web" and web_before is not None and code == 200:
                try:
                    if float(data.get("web_version") or 0) <= float(web_before):
                        fails.append("the page files did not move to the new version")
                except (TypeError, ValueError):
                    pass
            if not fails:
                self.ctx.alarms.clear(f"deploy-slow-{info.id}")
                return True, "healthy" + (" (new version running)" if kind == "code" else "")
            why = "; ".join(fails)
            if waiting_take and len(fails) == 1:
                take_since = take_since or now
                deadline = now + window                     # the window starts when the app takes the new code
                if now - take_since >= float(self.conf("take_alert_s")) and not alerted:
                    alerted = True
                    self.ctx.alarms.raise_(f"deploy-slow-{info.id}", "amber",
                                           f"{info.name} has not restarted into its new version for "
                                           f"{int((now - take_since) // 60)} minutes (it is busy or an order is in "
                                           "flight). This is not a failure; it keeps waiting.")
                if now - take_since >= float(self.conf("take_timeout_s")):
                    return False, f"the app did not take the new code within {int((now - take_since) // 60)} minutes"
            elif now >= deadline:
                return False, f"not healthy after {int(window)} s: {why}"
            if self.ctx.sleep(poll):
                return False, "the hub is stopping"

    def after_unhealthy(self, info, run: Run, why: str, prev_rel, st_before: dict, prev_files: dict | None = None) -> dict:
        app_id = info.id
        st = self.get_state(app_id) or {}
        run.rec["error"] = f"unhealthy after the update: {why}"
        try:
            run.app_tail = self.app_log(app_id, "app", 80)       # local deploy log only (never _server)
        except Exception:
            run.app_tail = ""
        if prev_rel and self.releases.exists(app_id, prev_rel):
            ok, rwhy = self.do_rollback(info, prev_rel, run, reason=why, prev_files=prev_files)
            run.rec["result"] = "rolled_back"
            if not ok:
                run.rec["error"] += f"; the rollback is unhealthy too: {rwhy}"
            self.ctx.state.journal_done(run.id)
            self.finish_record(info, run)
            return run.rec
        # a new app with no previous release: disable it (the launcher already tried several starts)
        try:
            launcherio.set_enabled(self.ctx.paths.launcher_apps, app_id, False)
        except launcherio.LauncherIOError as e:
            self.log.error("could not disable %s in apps.json: %s", app_id, e)
        fails = int(st.get("start_fails") or 0) + 1
        self.ctx.state.journal_done(run.id)
        run.rec["result"] = "blocked"
        self.set_app(app_id, state="blocked", reason=f"it did not start: {why}", start_fails=fails,
                     blocked_hash=self.sigs.get(app_id, (None, None))[1], release=None,
                     history=[h for h in (st.get("history") or []) if h != run.rec.get("release")])
        self.finish_record(info, run)
        return run.rec

    def do_rollback(self, info, target: str, run: Run, reason: str = "", prev_files: dict | None = None) -> tuple:
        """Promote release `target` by the same procedure (journaled), then check its health. (ok, why).
        prev_files: what live may hold now (default: the current release's files)."""
        app_id = info.id
        st = self.get_state(app_id) or {}
        cur = st.get("release")
        t0 = time.time()
        jid = run.id + "-rb"
        promoter = promote.Promoter(self.ctx)
        promoter.begin(jid, app_id=app_id, live=info.live, release=target, release_dir=self.releases.dir(app_id, target),
                       files=self.releases.files(app_id, target) or {},
                       prev_files=prev_files if prev_files is not None else self.releases.files(app_id, cur),
                       kind="rollback", prev_release=cur)
        lock = self.write_lock(info, jid)
        try:
            res = promoter.apply(jid)
        except promote.PromoteError as e:
            if "could not keep a copy" not in str(e):
                raise
            # nothing written (the server's own edits could not be saved first): hold everything, the owner looks
            self.remove_lock(lock, jid)
            self.ctx.state.journal_done(jid)
            why = f"the rollback did not start: {e}"
            run.step("rollback", False, t0, why)
            self.update_dstate(lambda s: s.update(global_hold={"reason": f"{info.name}: {why}", "at": self.now(),
                                                               "app": app_id}))
            self.ctx.alarms.raise_("deploy-hold-all", "red", f"{info.name}: {why[:200]}. All updates are held.")
            return False, why
        hist = [h for h in (st.get("history") or []) if h != cur]
        if target not in hist:
            hist.append(target)
        venv_name = (st.get("venvs") or {}).get(target) if info.kind == "new" else None
        self.set_app(app_id, release=target, history=hist, venv=venv_name)
        run.step("rollback", True, t0, f"back to {target}: {len(res['written'])} written, {len(res['deleted'])} deleted")
        self.note_saved(info, res)
        cur_files = self.releases.files(app_id, cur) or {}
        tgt_files = self.releases.files(app_id, target) or {}
        changed, deleted = promote.diff(cur_files, tgt_files)
        restart_info = self.restart(info, dict(st, port=st.get("port")), venv_name, False, run)
        self.remove_lock(lock, jid)
        kind = self.change_kind(info, changed, deleted)
        ok, why = self.health(info, st.get("port"), kind, self.now(), restart_info, None)
        run.step("health after rollback", ok, time.time(), why)
        self.ctx.state.journal_done(jid)
        ws_hash = self.sigs.get(app_id, (None, None))[1]
        if ok:
            self.set_app(app_id, state="rolled_back",
                         reason=f"the update was rolled back ({reason[:200]}); it waits until the app changes again",
                         rollback_hold_hash=ws_hash)
            self.ctx.alarms.raise_(f"deploy-{app_id}", "red", f"{info.name}: the update was rolled back: {reason[:200]}")
            return True, why
        self.update_dstate(lambda s: s.update(global_hold={"reason": f"{info.name} is unhealthy even after a rollback",
                                                           "at": self.now(), "app": app_id}))
        self.set_app(app_id, state="rolled_back", reason=f"rolled back, but still unhealthy: {why}",
                     rollback_hold_hash=ws_hash)
        self.ctx.alarms.raise_("deploy-hold-all", "red", f"{info.name} is unhealthy even after a rollback "
                                                         f"({why[:150]}). All updates are held.")
        return False, why

    # ---- crash-loop watch (gate 15) ---------------------------------------------------------------------------------
    def _restarts(self, info) -> int | None:
        p = self.data_dir(info) / "supervisor.json"
        try:
            if p.stat().st_size > 1024 * 1024:
                return None
            data = json.loads(p.read_text(encoding="utf-8-sig"))
            return int(data.get("restarts") or 0) if isinstance(data, dict) else None
        except (OSError, ValueError, TypeError):
            return None

    def start_watch(self, info, port, did: str, restart_info: dict) -> None:
        if not isinstance(port, int):
            return
        self.watches[info.id] = {"app": info.id, "deploy": did, "port": port, "until": self.now()
                                 + float(self.conf("crashloop_s")), "base": self._restarts(info),
                                 "pid": self.pid_on(port), "pid_changes": 0, "down_since": None}

    def check_watches(self) -> None:
        now = self.now()
        for app_id, w in list(self.watches.items()):
            info = self.apps.get(app_id)
            if info is None or now > w["until"]:
                self.watches.pop(app_id, None)
                continue
            if app_id in self.queued_ids():
                continue
            if self.fixer_fresh(info):
                # the app's own fixer is working on it (it restarts the app, edits live code): no crash-loop verdict
                # and no automatic rollback over its edits until it is done; the watch starts again after it
                w["down_since"] = None
                w["until"] = now + float(self.conf("crashloop_s"))
                w["pid"], w["pid_changes"], w["base"] = self.pid_on(w["port"]), 0, self._restarts(info)
                continue
            code, _d, _e = self.http_get(w["port"], info.conf.get("health") or "/",
                                         timeout=float(self.conf("health_timeout_s")))
            up = 0 < code < 500
            reason = None
            if up:
                w["down_since"] = None
            else:
                w["down_since"] = w["down_since"] or now
                if now - w["down_since"] > float(self.conf("crashloop_down_s")):
                    reason = f"the app stopped answering for more than {int(self.conf('crashloop_down_s'))} s"
            limit = int(self.conf("crashloop_restarts"))
            if reason is None and info.kind == "legacy" and w["base"] is not None:
                r = self._restarts(info)
                if r is not None and r - w["base"] >= limit:
                    reason = f"it crashed and restarted {r - w['base']} times after the update"
            if reason is None and info.kind == "new":
                pid = self.pid_on(w["port"])
                if pid and w["pid"] and pid != w["pid"]:
                    w["pid_changes"] += 1
                if pid:
                    w["pid"] = pid
                if w["pid_changes"] >= limit:
                    reason = f"it crashed and restarted {w['pid_changes']} times after the update"
            if reason:
                self.watches.pop(app_id, None)
                self.record_event(app_id, "crash-loop", reason)
                self.enqueue({"app": app_id, "trigger": "rollback", "reason": reason, "deploy": w["deploy"]})

    def rollback_job(self, job: dict) -> dict | None:
        app_id = job["app"]
        info = self.apps.get(app_id)
        st = self.get_state(app_id) or {}
        if info is None:
            return None
        hist = st.get("history") or []
        cur = st.get("release")
        prev = None
        if cur in hist and hist.index(cur) >= 1:
            prev = hist[hist.index(cur) - 1]
        elif len(hist) >= 2:
            prev = hist[-2]
        if job.get("deploy") and self.fixer_fresh(info):
            # an automatic (crash-loop) rollback while the app's own fixer works on it: watch again instead
            self.record_event(app_id, "crash-loop", "rollback postponed: the automatic fixer is working on the app")
            self.start_watch(info, st.get("port"), job["deploy"], {})
            return None
        did = new_deploy_id(self.now())
        run = Run(self, app_id, did, "rollback")
        with self._lock:
            self.current = {"app": app_id, "id": did, "trigger": "rollback", "at": run.started}
        reason = job.get("reason") or "rollback asked for from the dashboard"
        run.rec["error"] = reason
        if not prev or not self.releases.exists(app_id, prev):
            run.rec["result"] = "blocked"
            run.rec["error"] = f"{reason}; there is no earlier release to go back to"
            if info.kind == "new":
                try:
                    launcherio.set_enabled(self.ctx.paths.launcher_apps, app_id, False)
                except launcherio.LauncherIOError:
                    pass
                self.set_app(app_id, state="blocked", reason=run.rec["error"])
            self.finish_record(info, run)
            return run.rec
        self.set_app(app_id, state="testing", reason="rolling back")
        ok, why = self.do_rollback(info, prev, run, reason=reason)
        run.rec["result"] = "rolled_back"
        run.rec["release"] = prev
        if not ok:
            run.rec["error"] += f"; still unhealthy after the rollback: {why}"
        self.finish_record(info, run)
        return run.rec

    # ---- resume after a hub restart -------------------------------------------------------------------------------
    def resume_journals(self) -> list:
        """spec 4.4 gate 13: unfinished promote journals are completed (or discarded when nothing was written)."""
        out = []
        for j in self.ctx.state.journal_pending():
            jid = j.get("id")
            phase = j.get("phase") or j.get("state")
            app_id = j.get("app")
            if phase == "garbled" or not app_id:
                self.log.error("garbled promote journal %s; left for a human", jid)
                out.append((jid, "garbled"))
                continue
            if phase == "begun":
                self.ctx.state.journal_done(jid)
                self._remove_lock_for(app_id, jid)
                self.set_app(app_id, state="waiting", reason="the hub restarted before the update was written")
                out.append((jid, "discarded"))
                continue
            try:
                if phase != "promoted":
                    promote.Promoter(self.ctx).apply(jid)
                fields = {"release": j.get("release")}
                st = self.get_state(app_id) or {}
                hist = [h for h in (st.get("history") or []) if h != j.get("release")] + [j.get("release")]
                if j.get("kind") == "rollback":
                    hist = [h for h in hist if h != j.get("prev_release")]
                fields["history"] = hist
                if j.get("venv") is not None:
                    fields["venv"] = j.get("venv")
                self.set_app(app_id, state="testing", reason="finishing an update after a hub restart", **fields)
                self.enqueue({"app": app_id, "trigger": "resume", "journal": jid})
                out.append((jid, "completed"))
            except Exception as e:
                self.log.error("could not finish journal %s: %s", jid, traceback.format_exc())
                out.append((jid, f"failed: {e}"))
        return out

    def _remove_lock_for(self, app_id: str, jid: str) -> None:
        info = self.apps.get(app_id)
        if info is not None:
            self.remove_lock(self.data_dir(info) / "deploying.lock", jid)

    def resume_job(self, job: dict) -> dict | None:
        app_id = job["app"]
        info = self.apps.get(app_id)
        jid = job.get("journal")
        j = self.ctx.state.journal_get(jid) if jid else None
        if info is None or not isinstance(j, dict):
            if jid:
                self.ctx.state.journal_done(jid)
            return None
        run = Run(self, app_id, jid, "resume")
        run.say(f"the hub restarted during this update; the promote was completed from the journal ({j.get('kind')})")
        st = self.get_state(app_id) or {}
        self._remove_lock_for(app_id, jid)
        changed, deleted = promote.diff(j.get("prev_files") or {}, j.get("files") or {})
        run.rec["changed"], run.rec["deleted"] = changed[:500], deleted[:500]
        run.rec["release"] = j.get("release")
        kind = self.change_kind(info, changed, deleted)
        restart_info = {"old_pid": None, "entry_changed": None}
        if info.kind == "new":
            restart_info = self.restart(info, st, j.get("venv"), False, run)
        ref = float(j.get("promoted_at") or j.get("at") or self.now())
        ok, why = self.health(info, st.get("port"), kind, ref, restart_info, j.get("web_version_before"))
        run.step("health", ok, time.time(), why)
        self.ctx.state.journal_done(jid)
        if ok:
            run.rec["result"] = "deployed"
            self.set_app(app_id, state="live", reason="")
            self.start_watch(info, st.get("port"), jid, restart_info)
            self.finish_record(info, run)
            return run.rec
        return self.after_unhealthy(info, run, why, j.get("prev_release"), st)

    # ---- records (gate 17) ------------------------------------------------------------------------------------------
    def finish_record(self, info, run: Run) -> None:
        rec = run.rec
        rec["s"] = round(self.now() - run.started, 1)
        log_dir = Path(self.ctx.paths.deploy_logs) / info.id
        log_dir.mkdir(parents=True, exist_ok=True)
        text = run.text() + f"\nresult: {rec['result']}" + (f" - {rec['error']}" if rec.get("error") else "") + "\n"
        log_file = log_dir / f"{rec['id']}.txt"
        local = text
        if getattr(run, "app_tail", ""):
            local += "\n----- app log (last lines) -----\n" + run.app_tail
        self.ctx.state.write_text_atomic(log_file, local)
        rec["log"] = str(log_file)
        self.ctx.state.append_jsonl(self.ctx.paths.deploys_jsonl, rec)
        self.set_app(info.id, last_deploy={k: rec.get(k) for k in ("id", "result", "error", "trigger", "at",
                                                                  "release", "tests")}
                     | {"changed": rec.get("changed", [])[:50]})
        try:
            self.statusout.write_last_log(info.id, text)
        except OSError as e:
            self.log.error("could not write _server log for %s: %s", info.id, e)
        self.record_event(info.id, "deploy", f"{rec['result']}" + (f": {rec['error']}" if rec.get("error") else ""))
        if rec["result"] in ("blocked", "rolled_back"):
            self.ctx.alarms.raise_(f"deploy-{info.id}", "red", f"{info.name}: update {rec['result'].replace('_', ' ')}"
                                                               f": {rec.get('error', '')[:200]}")
            self.notify_failure(info, rec)
        elif rec["result"] == "held":
            chat = getattr(self.ctx, "chat", None)
            if chat is not None:
                try:
                    chat.post("hub", "info", f"{info.name}: the new version is held - {rec.get('error', '')}")
                except Exception:
                    self.log.error("chat note failed:\n%s", traceback.format_exc())
        self.write_status()

    def notify_failure(self, info, rec: dict) -> None:
        word = "was rolled back" if rec["result"] == "rolled_back" else "was blocked"
        summary = f"{info.name}: the update {word}: {rec.get('error', '')}"[:600]
        chat = getattr(self.ctx, "chat", None)
        if chat is not None:
            try:
                chat.post("hub", "error", summary)
            except Exception:
                self.log.error("chat note failed:\n%s", traceback.format_exc())
        doctor = getattr(self.ctx, "doctor", None)
        if doctor is not None:
            context = {"app": info.id, "name": info.name, "deploy": rec["id"], "result": rec["result"],
                       "error": rec.get("error", "")[:1000], "trigger": rec.get("trigger"),
                       "changed": (rec.get("changed") or [])[:50], "deleted": (rec.get("deleted") or [])[:50],
                       "steps": rec.get("steps"), "tests": rec.get("tests", ""), "log": rec.get("log", ""),
                       "hint": f"python hubtool.py logs deploy {info.id}"}
            try:
                # the same key the doctor's own deploy rule uses: one Claude run per failed deploy, not two
                doctor.trigger(f"deploy-{rec['id']}", summary, context)
            except Exception:
                self.log.error("doctor trigger failed:\n%s", traceback.format_exc())

    def deploys(self, app: str | None = None, limit: int = 100) -> list:
        recs = self.ctx.state.read_jsonl(self.ctx.paths.deploys_jsonl, limit=2000)
        if app:
            recs = [r for r in recs if r.get("app") == app]
        return recs[-limit:]

    def write_status(self) -> None:
        try:
            states = [self.get_state(i) or {} for i in self.all_state_ids()]
            self.statusout.write_all([s for s in states if s.get("id")], self.deploys(limit=30))
        except Exception:
            self.log.error("status files failed:\n%s", traceback.format_exc())

    # ---- needs you --------------------------------------------------------------------------------------------------
    def note_needs_you(self, key: str, text: str) -> None:
        noted = self.dstate().get("noted") or {}
        if key in noted:
            return
        self.update_dstate(lambda s: s.setdefault("noted", {}).update({key: self.now()}))
        chat = getattr(self.ctx, "chat", None)
        if chat is not None:
            try:
                chat.post("hub", "info", text)
            except Exception:
                self.log.error("chat note failed:\n%s", traceback.format_exc())

    def clear_needs_you(self, key: str) -> None:
        if key in (self.dstate().get("noted") or {}):
            self.update_dstate(lambda s: (s.get("noted") or {}).pop(key, None))

    def needs_you(self) -> list:
        items = []
        for app_id in self.all_state_ids():
            st = self.get_state(app_id) or {}
            name = st.get("name") or app_id
            reason = st.get("reason") or ""
            base = f"/api/apps/{app_id}"
            if st.get("state") == "needs_choice":
                items.append({"key": f"bootstrap-{app_id}", "kind": "bootstrap", "app": app_id,
                              "text": f"{name}: the PC and the server have different versions. Which is newer?",
                              "actions": [{"label": "PC copy is newer", "url": base + "/bootstrap",
                                           "body": {"choice": "pc"}},
                                          {"label": "Server copy is newer", "url": base + "/bootstrap",
                                           "body": {"choice": "server"}}]})
            elif "needs your OK" in reason:
                act = [{"label": "Deploy now", "url": base + "/deploy", "body": {"approve": True}}]
                if "Allow this app to trade" in reason:
                    act = [{"label": "Allow this app to trade", "url": base + "/allow-trading", "body": {}}]
                items.append({"key": f"approve-{app_id}", "kind": "approve", "app": app_id,
                              "text": f"{name}: {reason}", "actions": act})
        rt = (self.ctx.conf.get("legacy") or {}).get("reverse-trading")
        if rt and not self.ctx.conf.get("rt_auto_approved"):
            items.append({"key": "rt-auto", "kind": "rt-auto", "app": "reverse-trading",
                          "text": "Reverse Trading updates wait for your OK each time. Allow automatic updates?",
                          "actions": [{"label": "Allow automatic updates", "url": "/api/apps/reverse-trading/mode",
                                       "body": {"mode": "auto"}}]})
        md = getattr(self.ctx, "massdelete", None)
        if md is not None:
            for fid, a in md.active().items():
                items.append({"key": f"massdelete-{fid}", "kind": "massdelete", "app": None,
                              "text": f"{a.get('count')} files were deleted at once in the {fid} folder.",
                              "actions": [{"label": "Restore all", "url": "/api/massdelete/restore",
                                           "body": {"folder": fid}},
                                          {"label": "That was intended", "url": "/api/massdelete/accept",
                                           "body": {"folder": fid}}]})
        bp = getattr(self.ctx, "backport", None)
        if bp is not None:
            for app_id, holds in (bp.holds() or {}).items():
                if holds:
                    items.append({"key": f"secret-{app_id}", "kind": "secret", "app": app_id,
                                  "text": f"{app_id}: {len(holds)} server edit(s) look like secrets and were not "
                                          "copied back: " + ", ".join(sorted(holds)[:5]), "actions": []})
        for c in self.conflicts():
            items.append({"key": f"conflict-{c['id']}", "kind": "conflict", "app": c.get("app"),
                          "text": f"Conflict: {c.get('path')}", "actions": []})
        if self.scan is not None:
            for slug, s in self.scan.suggested.items():
                items.append({"key": f"manifest-{slug}", "kind": "needs_manifest", "app": slug,
                              "text": f"{s['rel'] or s['path']} looks like an app but has no server-app.json.",
                              "actions": [{"label": "Use suggested manifest", "url": f"/api/apps/{slug}/use-suggested",
                                           "body": {}}]})
        gh = self.global_hold()
        if gh:
            items.append({"key": "global-hold", "kind": "global-hold", "app": gh.get("app"),
                          "text": f"All updates are held: {gh.get('reason')}",
                          "actions": [{"label": "Release the hold", "url": "/api/deploys/release-hold", "body": {}}]})
        return items

    # ---- retire / restore -------------------------------------------------------------------------------------------
    def retire_check(self) -> None:
        now = self.now()
        md = getattr(self.ctx, "massdelete", None)
        for app_id in self.all_state_ids():
            st = self.get_state(app_id) or {}
            if st.get("state") != "missing" or st.get("kind") != "new" or st.get("protected"):
                continue
            if md is not None and md.holding():
                continue
            if st.get("retire_at"):
                if now >= float(st["retire_at"]):
                    self._move_to_retired(app_id, st)
                continue
            since = float(st.get("missing_since") or now)
            if now - since >= float(self.conf("missing_grace_s")):
                self.retire(app_id, why="its folder was deleted")

    def retire(self, app_id: str, why: str = "retired from the dashboard") -> dict:
        st = self.get_state(app_id) or {}
        if not st:
            raise KeyError(app_id)
        if st.get("kind") == "legacy" or st.get("protected"):
            raise PermissionError(f"{app_id} is protected and is never retired")
        md = getattr(self.ctx, "massdelete", None)
        if md is not None and md.holding():
            raise RuntimeError("a mass delete is being held; retiring waits")
        try:
            launcherio.remove(self.ctx.paths.launcher_apps, app_id)
        except launcherio.LauncherIOError as e:
            raise RuntimeError(f"apps.json: {e}") from None
        self.set_app(app_id, state="missing", reason=f"retiring ({why}); the app is stopped",
                     retire_at=self.now() + float(self.conf("retire_wait_s")))
        self.record_event(app_id, "retire", why)
        return {"ok": True, "app": app_id, "retire_at": self.get_state(app_id).get("retire_at")}

    def _move_to_retired(self, app_id: str, st: dict) -> None:
        live = Path(st.get("live") or "")
        dest = Path(self.ctx.paths.retired) / f"{app_id}-{time.strftime('%Y%m%d-%H%M%S')}"
        if live.is_dir():
            dest.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.replace(live, dest)
            except OSError as e:
                self.log.warning("retire of %s: cannot move %s yet (%s); trying again", app_id, live, e)
                return
        self.set_app(app_id, state="retired", reason=f"retired; kept in {dest}", retired_to=str(dest),
                     retire_at=None, retired_at=self.now(), release=None, history=[], port=st.get("port"))
        self.statusout.remove_app(app_id)
        self.record_event(app_id, "retired", str(dest))

    def retired_list(self) -> list:
        root = Path(self.ctx.paths.retired)
        out = []
        for p in sorted(root.iterdir()) if root.is_dir() else []:
            if p.is_dir():
                out.append({"folder": p.name, "path": str(p), "size": promote.tree_size(p),
                            "at": p.stat().st_mtime})
        return out

    def retired_view(self) -> list:
        """GET /api/retired (integration): this module's items {folder, path, size, at} plus the dashboard's display
        fields {name, id, stamp, size_gb, files, mtime} (U6 hub.views shape, read lazily from ctx.views)."""
        items = self.retired_list()
        shown: dict = {}
        v = getattr(self.ctx, "views", None)
        if v is not None and items:
            try:
                shown = {r.get("name"): r for r in (v.retired() or []) if isinstance(r, dict)}
                if any(it["folder"] not in shown for it in items) and isinstance(getattr(v, "_retired", None), dict):
                    v._retired["at"] = 0                 # its scan cache predates this retire: scan again once
                    shown = {r.get("name"): r for r in (v.retired() or []) if isinstance(r, dict)}
            except Exception:
                self.log.warning("retired view from the dashboard module failed:\n%s", traceback.format_exc())
                shown = {}
        for it in items:
            extra = shown.get(it["folder"]) or {}
            m = re.match(r"^(.*?)-(\d{8}-\d{6}|\d{8}T?\d{4,6}|\d{10,})$", it["folder"])
            it["name"] = it["folder"]
            it["id"] = extra.get("id") or (m.group(1) if m else it["folder"])
            it["stamp"] = extra.get("stamp") if extra.get("stamp") is not None else (m.group(2) if m else "")
            it["size_gb"] = extra.get("size_gb") if extra.get("size_gb") is not None else round(it["size"] / 1024 ** 3, 3)
            it["files"] = extra.get("files")
            it["mtime"] = extra.get("mtime") if extra.get("mtime") is not None else int(it["at"])
        return items

    def restore(self, app_id: str, folder: str | None = None) -> dict:
        st = self.get_state(app_id) or {}
        cands = [r for r in self.retired_list() if r["folder"].startswith(app_id + "-")]
        if folder:
            cands = [r for r in cands if r["folder"] == folder]
        if not cands:
            raise KeyError(f"no retired copy of {app_id}")
        src = Path(cands[-1]["path"])
        live = Path(st.get("live") or Path(self.ctx.paths.new_apps_live) / app_id)
        if live.exists():
            raise RuntimeError(f"{live} exists already")
        os.replace(src, live)
        ws = Path(st.get("workspace") or "")
        info = self.apps.get(app_id)
        if info is None:
            # the workspace has no copy any more: put the code back there so it is not retired again
            ws = Path(self.ctx.paths.apps_ws) / (st.get("name") or app_id)
            tree = promote.AppTree(registry.folder_matcher(self.ctx.paths.apps_ws, "apps"), ws.name + "/")
            for rel, p, _s in tree.walk(live):
                promote.write_via_tmp(p, ws / rel, Path(self.ctx.paths.tmp) / "restore")
        self.set_app(app_id, state="waiting", reason="restored from retired", retired_to=None, missing_since=None,
                     retire_at=None, release=None, history=[])
        self.record_event(app_id, "restore", f"{src} -> {live}")
        self.mark_dirty(app_id, trigger="restore", manual=True)
        return {"ok": True, "app": app_id, "live": str(live), "workspace": str(ws)}

    def delete_retired(self, folder: str, confirm: str) -> dict:
        if not folder or folder != confirm or "/" in folder or "\\" in folder or folder in (".", ".."):
            raise ValueError("confirm must repeat the retired folder's name")
        p = Path(self.ctx.paths.retired) / folder
        if not p.is_dir() or p.resolve().parent != Path(self.ctx.paths.retired).resolve():
            raise KeyError(folder)
        promote.rmtree(p)
        self.record_event(folder, "retired-deleted", str(p))
        return {"ok": True, "deleted": folder}

    # ---- conflicts (spec 3.4) ---------------------------------------------------------------------------------------
    def _conflict_roots(self) -> list:
        return [("apps", Path(self.ctx.paths.apps_ws)), ("files", Path(self.ctx.paths.files_ws))]

    def conflicts(self, with_diff: bool = False) -> list:
        out = []
        for fid, root in self._conflict_roots():
            if not root.is_dir():
                continue
            for rel in promote.scan_names(root, promote.is_conflict):
                if rel.startswith("_server/"):
                    continue
                orig = re.sub(r"\.sync-conflict-[^.]*", "", rel, count=1)
                item = {"id": f"{fid}:{rel}", "kind": "sync", "folder": fid, "path": rel, "original": orig,
                        "app": rel.split("/", 1)[0] if fid == "apps" else None}
                if with_diff:
                    item["diff"] = _bootstrap.text_diff(root / orig, root / rel, f"current/{orig}", f"other/{rel}")
                out.append(item)
        bp = getattr(self.ctx, "backport", None)
        if bp is not None:
            for c in bp.conflicts():
                out.append(dict(c))
        return out

    def resolve_conflict(self, body: dict) -> dict:
        cid = str(body.get("id") or "")
        choice = str(body.get("choice") or "")
        if cid.startswith("bp-"):
            bp = getattr(self.ctx, "backport", None)
            if bp is None or not bp.resolve_conflict(cid):
                raise KeyError(cid)
            return {"ok": True, "id": cid, "choice": "done"}
        fid, _, rel = cid.partition(":")
        roots = dict(self._conflict_roots())
        if fid not in roots or not promote.is_conflict(Path(rel).name) or ".." in rel.split("/"):
            raise ValueError("unknown conflict id")
        root = roots[fid].resolve()
        copy = (root / rel).resolve()
        if root not in copy.parents or not copy.is_file():
            raise KeyError(cid)
        orig = (root / re.sub(r"\.sync-conflict-[^.]*", "", rel, count=1)).resolve()
        tmp = Path(self.ctx.paths.tmp) / "conflicts"
        if choice == "pc":                                   # keep the PC's (current) file: drop the conflict copy
            promote.remove_retry(copy)
        elif choice == "server":                             # keep the server's: replace the file with the copy
            promote.write_via_tmp(copy, orig, tmp)
            promote.remove_retry(copy)
        elif choice == "both":
            stamp = re.search(r"\.sync-conflict-([0-9]{8}-[0-9]{6})", copy.name)
            new = orig.with_name(f"{orig.stem} (other copy {stamp.group(1) if stamp else 'kept'}){orig.suffix}")
            os.replace(copy, new)
        else:
            raise ValueError("choice must be pc, server or both")
        self.wake()
        return {"ok": True, "id": cid, "choice": choice}

    # ---- requests from the offline CLI ------------------------------------------------------------------------------
    def process_requests(self) -> None:
        d = Path(self.ctx.paths.state) / "requests"
        if not d.is_dir():
            return
        for p in sorted(d.glob("*.json")):
            req = self.ctx.state.read_json(p) or {}
            try:
                p.unlink()
            except OSError:
                continue
            try:
                self.apply_command(req.get("cmd", ""), req.get("app", ""), req.get("body") or {})
            except Exception as e:
                self.log.error("queued request %s failed: %s", req, e)

    # ---- commands (routes + CLI) ------------------------------------------------------------------------------------
    def apply_command(self, cmd: str, app_id: str, body: dict) -> dict:
        if cmd == "deploy":
            if app_id not in self.apps:
                raise KeyError(f"no app {app_id!r} in the workspace")
            approve = body.get("approve", False) is True     # only an explicit owner OK approves (fail safe)
            st = self.get_state(app_id) or {}
            fields = {}
            if approve and st.get("held_hash"):
                fields["approved_hash"] = st["held_hash"]
            if fields:
                self.set_app(app_id, **fields)
            self.clear_needs_you(f"ask-{app_id}")
            self.mark_dirty(app_id, trigger="manual", manual=True, approve=approve)
            return {"ok": True, "app": app_id, "queued": True}
        if cmd == "hold":
            self._need_state(app_id)
            # a queued manual "Deploy now" must not fire on the next resume (it would skip the ask gate)
            self.set_app(app_id, held=True, state="held", reason="held from the dashboard", request=None)
            return {"ok": True, "app": app_id, "held": True}
        if cmd == "resume":
            self._need_state(app_id)
            self.set_app(app_id, held=False, rollback_hold_hash=None, blocked_hash=None, held_hash=None,
                         reason="", state="waiting")
            self.ctx.alarms.clear(f"deploy-{app_id}")
            self.wake()
            return {"ok": True, "app": app_id, "held": False}
        if cmd == "rollback":
            self._need_state(app_id)
            self.enqueue({"app": app_id, "trigger": "rollback", "reason": "rollback asked for by the owner"})
            return {"ok": True, "app": app_id, "queued": True}
        if cmd == "mode":
            mode = str(body.get("mode") or "")
            if mode not in ("auto", "ask", "off"):
                raise ValueError("mode must be auto, ask or off")
            self._need_state(app_id)
            info = self.apps.get(app_id)
            if mode == "auto" and info is not None and info.kind == "new" and info.conf.get("trades"):
                raise ValueError("an app that trades always asks first (trades:true)")
            if app_id == "reverse-trading" and mode == "auto" and not self.ctx.conf.get("rt_auto_approved"):
                self.ctx.conf.update_and_save(lambda c: c.update(rt_auto_approved=True))
            self.set_app(app_id, mode_override=mode, mode=mode)
            self.wake()
            return {"ok": True, "app": app_id, "mode": mode}
        if cmd == "bootstrap":
            return self.bootstrap.choose(app_id, str(body.get("choice") or ""))
        if cmd == "retire":
            return self.retire(app_id)
        if cmd == "restore":
            return self.restore(app_id, body.get("folder"))
        if cmd == "use-suggested":
            return self.use_suggested(app_id)
        if cmd == "allow-trading":
            return self.allow_trading(app_id)
        raise ValueError(f"unknown command {cmd!r}")

    def _need_state(self, app_id: str) -> dict:
        st = self.get_state(app_id)
        if not st:
            raise KeyError(f"no app {app_id!r}")
        return st

    def use_suggested(self, slug: str) -> dict:
        if self.scan is None or slug not in self.scan.suggested:
            raise KeyError(f"no suggested manifest {slug!r}")
        s = self.scan.suggested[slug]
        src = Path(self.ctx.paths.server_dir) / "suggested" / slug / "server-app.json"
        dst = Path(s["path"]) / "server-app.json"
        if dst.exists():
            raise RuntimeError(f"{dst} exists already")
        data = src.read_bytes() if src.is_file() else (json.dumps(s["manifest"], indent=2) + "\n").encode("utf-8")
        self.ctx.state.write_bytes_atomic(dst, data)
        self.record_event(slug, "manifest", f"suggested manifest copied to {dst}")
        return {"ok": True, "app": slug, "manifest": str(dst)}

    def allow_trading(self, app_id: str) -> dict:
        info = self.apps.get(app_id)
        if info is None or info.kind != "new" or not info.conf.get("trades"):
            raise ValueError("only a new app with trades:true can be allowed to trade")
        m = self.ctx.marker.read()
        if not isinstance(m, dict):
            raise RuntimeError("the engine marker (engine.json) is missing; run hub.py doctor")
        apps = dict(m.get("apps") or {})
        apps[app_id] = str(info.live)
        try:
            self.ctx.marker.set(apps=apps)
        except Exception as e:                       # MarkerError: foreign / garbled / live marker from a test run
            raise RuntimeError(str(e)) from None
        self.set_app(app_id, allow_trading=True)
        self.clear_needs_you(f"trade-{app_id}")
        self.wake()
        return {"ok": True, "app": app_id, "live": str(info.live)}

    def release_global_hold(self) -> dict:
        self.update_dstate(lambda s: s.update(global_hold=None))
        self.ctx.alarms.clear("deploy-hold-all")
        self.wake()
        return {"ok": True}

    # ---- views ------------------------------------------------------------------------------------------------------
    def app_view(self, app_id: str) -> dict:
        st = dict(self.get_state(app_id) or {})
        if not st:
            raise KeyError(app_id)
        info = self.apps.get(app_id)
        st.pop("request", None)
        rec = statusout.app_record(st)
        st["url"] = rec["url"]
        st["mode"] = self.mode_of(info, st) if info is not None else st.get("mode")
        st["upload"] = self.upload.get(app_id)
        st["queued"] = app_id in self.queued_ids()
        st["errors"] = list(info.errors) if info is not None else []
        st["class"] = info.conf.get("class") if info is not None else None
        st["watch"] = {k: v for k, v in (self.watches.get(app_id) or {}).items() if k in ("until", "deploy")} or None
        return st

    def overview(self) -> dict:
        apps = []
        for i in self.all_state_ids():
            try:
                apps.append(self.app_view(i))
            except KeyError:
                continue
        with self._lock:
            queue = [{"app": j["app"], "trigger": j["trigger"]} for j in self.queue]
            cur = dict(self.current) if self.current else None
        sc = self.scan
        return {"apps": apps, "queue": queue, "current": cur, "global_hold": self.global_hold(),
                "files_only": [{"folder": f, "rel": r} for f, r, _p in (sc.files_only if sc else [])],
                "suggested": [{"slug": k, "rel": v["rel"], "manifest": v["manifest"]}
                              for k, v in (sc.suggested.items() if sc else [])],
                "problems": list(sc.problems) if sc else [],
                "upload_total": self.upload_total(),
                "activity": list(self.activity)[-50:]}

    def upload_total(self) -> dict | None:
        """H11 "Files left to upload" (all apps that are still receiving files): None when nothing is arriving."""
        ups = [u for u in self.upload.values() if u]
        if not ups:
            return None
        items = sum(u["need_items"] for u in ups)
        byts = sum(u["need_bytes"] for u in ups)
        have = sum(u.get("have_bytes") or 0 for u in ups)
        rate = sum(u.get("rate_bps") or 0 for u in ups)
        pct = round(100.0 * (1 - byts / (have + byts)), 1) if byts and (have + byts) else 100.0
        eta = int(byts / rate) if rate else None
        text = (f"{items} file{'s' if items != 1 else ''}, {fmt_bytes(byts)} left, {pct:g}%"
                + (f", ~{eta} s" if eta is not None else ", estimating..."))
        return {"items": items, "bytes": byts, "pct": pct, "eta_s": eta, "rate_bps": rate, "apps": len(ups),
                "source": "server", "text": text}

    def app_log(self, app_id: str, which: str, lines: int = 200) -> str:
        st = self._need_state(app_id)
        if which == "deploy":
            last = (st.get("last_deploy") or {}).get("id")
            d = Path(self.ctx.paths.deploy_logs) / app_id
            p = d / f"{last}.txt" if last else None
            if p is None or not p.is_file():
                files = sorted(d.glob("*.txt"), key=lambda f: f.stat().st_mtime) if d.is_dir() else []
                p = files[-1] if files else None
            if p is None:
                return "(no deploy yet)\n"
            return p.read_bytes()[-400_000:].decode("utf-8", "replace")
        if which == "app":
            info = self.apps.get(app_id)
            if st.get("kind") == "legacy" and info is not None:
                p = self.data_dir(info) / "server.log"           # spec 3.3: the tail of data/server.log may be read
            else:
                safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(st.get("name") or app_id))
                p = Path(self.ctx.paths.launcher_apps).parent / "apps" / f"{safe}.log"
            from .log import tail
            return "\n".join(mask(x) for x in tail(p, max(1, min(int(lines), 2000)))) + "\n"
        raise ValueError("which must be deploy or app")

    # ---- routes -----------------------------------------------------------------------------------------------------
    def register_routes(self) -> None:
        web = self.ctx.web
        if web is None:
            return

        @web.route("GET", "/api/apps")
        def r_apps(req):
            return 200, self.overview()

        @web.route("GET", "/api/apps/<id>")
        def r_app(req):
            app_id = req["params"]["id"]
            v = self.app_view(app_id)
            v["deploys"] = list(reversed(self.deploys(app_id, 20)))
            v["releases"] = self.releases.list(app_id)
            if v.get("state") == "needs_choice":
                v["bootstrap_compare"] = self.bootstrap.compare(app_id, with_diffs=req["query"].get("diff") == "1")
            return 200, v

        @web.route("GET", "/api/apps/<id>/log")
        def r_log(req):
            which = req["query"].get("which", "deploy")
            try:
                lines = int(req["query"].get("lines", "200"))
            except ValueError:
                lines = 200
            return 200, self.app_log(req["params"]["id"], which, lines), "text/plain; charset=utf-8"

        @web.route("GET", "/api/deploys")
        def r_deploys(req):
            try:
                limit = max(1, min(500, int(req["query"].get("limit", "100"))))
            except ValueError:
                limit = 100
            return 200, {"deploys": list(reversed(self.deploys(req["query"].get("app") or None, limit)))}

        @web.route("GET", "/api/conflicts")
        def r_conflicts(req):
            return 200, {"conflicts": self.conflicts(with_diff=req["query"].get("diff") == "1")}

        @web.route("POST", "/api/conflicts/resolve", max_body=8192)
        def r_resolve(req):
            return 200, self.resolve_conflict(json_body(req))

        for cmd in ("deploy", "hold", "resume", "rollback", "mode", "retire", "restore", "bootstrap", "use-suggested",
                    "allow-trading"):
            def handler(req, cmd=cmd):
                body = req.get("json") if isinstance(req.get("json"), dict) else {}
                if req.get("json_error"):
                    raise HttpError(400, f"bad JSON body: {req['json_error']}")
                if cmd not in DOCTOR_APP_CMDS and (req.get("headers") or {}).get("x-homecloud-run"):
                    # a doctor (Claude) run: deploying, resuming, rolling back, ... stay the owner's decisions
                    raise HttpError(403, f"'{cmd}' is the owner's decision; a doctor run may only hold an app")
                return 200, self.apply_command(cmd, req["params"]["id"], body)
            web.add_route("POST", f"/api/apps/<id>/{cmd}", handler, max_body=16384)

        @web.route("GET", "/api/retired")
        def r_retired(req):
            return 200, {"retired": self.retired_view()}

        @web.route("POST", "/api/retired/delete", max_body=4096)
        def r_retired_delete(req):
            b = json_body(req)
            return 200, self.delete_retired(str(b.get("folder") or ""), str(b.get("confirm") or ""))

        @web.route("POST", "/api/deploys/release-hold", max_body=1024)
        def r_release(req):
            return 200, self.release_global_hold()

        @web.route("GET", "/api/deploy/needs-you")
        def r_needs(req):
            return 200, {"items": self.needs_you()}

    # ---- start ------------------------------------------------------------------------------------------------------
    def startup(self) -> None:
        try:
            self.refresh_registry()
        except Exception:
            self.log.error("first registry scan failed:\n%s", traceback.format_exc())
        for p in Path(self.ctx.paths.stage).iterdir() if Path(self.ctx.paths.stage).is_dir() else []:
            if p.is_dir():
                promote.rmtree(p)
        self.resume_journals()
        for app_id in self.all_state_ids():           # re-queue apps that were dirty or mid-deploy
            st = self.get_state(app_id) or {}
            if st.get("state") == "testing" and not any(j["app"] == app_id for j in self.queue):
                self.set_app(app_id, state="waiting", reason="the hub restarted; checking again")


def _last_line(text: str) -> str:
    lines = [x for x in (text or "").strip().splitlines() if x.strip()]
    return lines[-1][:300] if lines else ""


# ---- module contract ----------------------------------------------------------------------------------------------

def start(ctx):
    d = Deployer(ctx)
    ctx.deploy = d
    ev = ctx.events
    if ev is not None:
        ev.on_item(d.on_item)
        ev.on("ItemFinished", d.on_item_finished)
        ev.on("LocalIndexUpdated", d.on_local_index)
        ev.on("DeviceConnected", d.on_device)
        ev.on("DeviceDisconnected", d.on_device)
    d.register_routes()
    d.startup()
    if d.conf("autorun"):
        ctx.every("deploy-tick", float(d.conf("tick_s")), d.tick, first_delay_s=1)
        ctx.spawn("deploy-worker", d.worker_loop)
    return d


def stop(ctx):
    d = getattr(ctx, "deploy", None)
    if d is not None:
        d.wake()


def init(ctx):
    (Path(ctx.paths.state) / "requests").mkdir(parents=True, exist_ok=True)
    (Path(ctx.paths.apps_state)).mkdir(parents=True, exist_ok=True)


# ---- CLI ----------------------------------------------------------------------------------------------------------

USAGE = """hub.py deploy <id> [--no-approve] | hold <id> | resume <id> | rollback <id> | mode <id> auto|ask|off
       | bootstrap <id> pc|server | apps"""


def _running_hub(ctx) -> int | None:
    run = ctx.state.read_json(Path(ctx.paths.state) / "hub-run.json", default={}) or {}
    port = run.get("port")
    if not port or run.get("stopped"):
        return None
    status, data, _err = http_get(int(port), "/api/ping", timeout=3)
    if status == 200 and isinstance(data, dict) and data.get("pid") == run.get("pid"):
        return int(port)
    return None


def _post(port: int, path: str, body: dict) -> tuple:
    import http.client
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    try:
        data = json.dumps(body).encode("utf-8")
        c.request("POST", path, body=data, headers={"Host": f"127.0.0.1:{port}", "X-HUB": "1",
                                                    "Content-Type": "application/json",
                                                    "Content-Length": str(len(data))})
        r = c.getresponse()
        raw = r.read()
        try:
            return r.status, json.loads(raw.decode("utf-8"))
        except ValueError:
            return r.status, raw.decode("utf-8", "replace")
    finally:
        c.close()


def cli(argv: list, ctx) -> int:
    def say(s):
        print(s, flush=True)
    if not argv:
        say(USAGE)
        return 2
    cmd, args = argv[0], [a for a in argv[1:]]
    if cmd not in ("deploy", "hold", "resume", "rollback", "mode", "bootstrap"):
        say(USAGE)
        return 2
    if not args:
        say(USAGE)
        return 2
    app_id = args[0]
    body: dict = {}
    if cmd == "deploy":
        body["approve"] = "--no-approve" not in args
    elif cmd == "mode":
        if len(args) < 2:
            say(USAGE)
            return 2
        body["mode"] = args[1]
    elif cmd == "bootstrap":
        if len(args) < 2 or args[1] not in ("pc", "server"):
            say(USAGE)
            return 2
        body["choice"] = args[1]
    port = _running_hub(ctx)
    if port:
        status, res = _post(port, f"/api/apps/{app_id}/{cmd}", body)
        say(json.dumps(res, indent=1) if not isinstance(res, str) else res)
        return 0 if status == 200 else 1
    # no hub running: settle what can be settled in the state files, queue the rest for the next start
    d = Deployer(ctx)
    try:
        if cmd in ("hold", "resume", "mode"):
            d.refresh_registry()
            res = d.apply_command(cmd, app_id, body)
            say(json.dumps(res))
            return 0
        reqd = Path(ctx.paths.state) / "requests"
        reqd.mkdir(parents=True, exist_ok=True)
        ctx.state.write_json_atomic(reqd / f"{int(time.time() * 1000)}-{cmd}-{app_id}.json",
                                    {"cmd": cmd, "app": app_id, "body": body, "at": time.time()})
        say(f"the hub is not running: '{cmd} {app_id}' is queued and runs when the hub starts")
        return 0
    except (KeyError, ValueError, RuntimeError, PermissionError) as e:
        say(f"error: {e}")
        return 1


def _cli_apps(argv, ctx) -> int:
    d = Deployer(ctx)
    for app_id in d.all_state_ids():
        st = d.get_state(app_id) or {}
        print(f"{app_id:28} {st.get('state', '?'):12} {st.get('release') or '-':32} {st.get('reason') or ''}")
    return 0


CLI = {"apps": _cli_apps}
