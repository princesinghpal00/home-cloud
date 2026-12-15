"""The Claude "doctor" (addendum H5): watches for problems, runs `claude -p` in ServerHub\\doctor with a tight tool
whitelist, and talks to the owner through the chat.

ctx.doctor (class Doctor):
  trigger(issue_key, summary, context) -> bool      automatic run; False when capped / cooling / queue full
  owner_message(msg) -> (started, why)              owner wrote in the chat (POST /api/chat/send)
  follow_up(question, answer) -> (started, why)     owner answered a question (POST /api/chat/answer)
  status() -> dict                                  {"running","issue","since","run_id","kind","queued",...}
  check(now=None) -> [keys triggered]               one pass of the trigger rules (the hub calls it every 30 s)

Tool routes for hubtool.py (local only, refused when the request came through the gateway):
  GET /api/tool/status, GET /api/tool/logs, POST /api/tool/agent, POST /api/tool/st, POST /api/tool/say,
  POST /api/tool/ask, POST /api/tool/resolve.

Caps (persisted in state\\doctor.json, so they survive a hub restart): one run at a time; at most `max_queued` (3)
waiting, de-duplicated by issue key; per issue key at most 1 automatic run per `per_issue_min` (60) minutes; at most
`auto_per_day` (8) automatic and `owner_per_day` (20) owner-initiated runs per rolling 24 h; every run is killed with
its whole process tree after `timeout_s` (600). When a cap blocks an automatic run, ONE hub message says when checks
resume.
"""
from __future__ import annotations

import ctypes
import json
import os
import re
import secrets as _secrets
import shutil
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path

from . import st as _st
from . import state as _state
from .web import HttpError, json_body

DAY = 86400.0
CLAUDE_WINGET = (r"C:\Users\princ\AppData\Local\Microsoft\WinGet\Packages"
                 r"\Anthropic.ClaudeCode_Microsoft.Winget.Source_8wekyb3d8bbwe\claude.exe")

# The doctor's claude command line, verified for real on asus with claude 2.1.334 and --model haiku on 2026-12-09
# (UNIT-REPORT.md has the commands and outputs): `python hubtool.py ping` runs; `Get-ChildItem C:\` is denied; the
# chained `python hubtool.py ping; Get-ChildItem C:\` is denied as a whole; Read of a file outside the cwd is denied;
# a quoted argument containing ';' still runs; a "$(...)" subexpression inside the argument is denied.
# CLAUDE.md in the cwd IS loaded under --restricted (OAuth sign-in works too, so the H5 fallback is not needed).
# --restricted: no user/project/local settings, file tools confined to the cwd, code-running tools only when --tools
# names them. --allowedTools lets exactly `python hubtool.py ...` run; dontAsk + --permission-prompts none deny
# everything else without asking anybody (both forms were verified; the extra flag is belt and braces).
CLAUDE_FLAGS = ["-p", "--restricted", "--tools", "PowerShell,Read,Grep,Glob",
                "--allowedTools", "PowerShell(python hubtool.py *)",
                "--permission-mode", "dontAsk", "--permission-prompts", "none",
                "--strict-mcp-config", "--no-session-persistence", "--output-format", "json"]
# Environment variables of a surrounding Claude Code session that must not leak into the doctor's claude.
_SESSION_ENV_RE = re.compile(r"^(CLAUDE.*|AI_AGENT)$", re.I)

DEFAULTS = {
    "enabled": True,              # automatic checks; owner messages always run (subject to caps)
    "model": "sonnet",
    "claude": "",                 # path of claude.exe ("" = PATH / the winget install; test instances: no claude)
    "timeout_s": 600,
    "check_every_s": 30,
    "per_issue_min": 60,
    "auto_per_day": 8,
    "owner_per_day": 20,
    "max_queued": 3,
    "repeat_h": 6,                # a problem that just stays is looked at again after this many hours (0 = never
                                  #   again until it clears); never while a question about it is still open
    "syncthing_down_s": 180,
    "folder_error_s": 300,
    "agent_error_s": 300,
    "unreachable_s": 300,
    "red_alarm_s": 120,
    "tool_wait_s": 60,
}
# Alarms that have their own trigger rule (or are not problems Claude can look into).
SKIP_ALARMS = {"syncthing-down"}
MODEL_RE = re.compile(r"^[A-Za-z0-9._\[\]-]{1,64}$")
KEY_RE = re.compile(r"^[A-Za-z0-9:._@-]{1,120}$")
APP_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
FOLDER_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
RUN_ID_RE = re.compile(r"^r-[0-9]{8}-[0-9]{6}-[0-9a-f]{4,8}$")
PROMPT_MAX = 20 * 1024            # stored in runs\<id>.json
PROMPT_SEND_MAX = 60 * 1024       # sent to claude
OUT_MAX = 4 * 1024 * 1024
RUNS_KEEP = 200
LOG_LINES_MAX = 1000


def _scrub(text) -> str:
    from .agents import scrub_text
    return scrub_text("" if text is None else str(text))


def _scrub_obj(obj, depth=0):
    """Mask secret-looking values in every string of a JSON-like object."""
    if depth > 8:
        return None
    if isinstance(obj, str):
        return _scrub(obj)[:2000]
    if isinstance(obj, dict):
        out = {}
        for k, v in list(obj.items())[:200]:
            ks = str(k)
            if re.search(r"(?i)api[-_]?key|password|passwd|token|secret|authorization", ks):
                out[ks] = "***"
            else:
                out[ks] = _scrub_obj(v, depth + 1)
        return out
    if isinstance(obj, (list, tuple)):
        return [_scrub_obj(v, depth + 1) for v in list(obj)[:200]]
    if isinstance(obj, (int, float, bool)) or obj is None:
        return obj
    return _scrub(str(obj))[:2000]


def clean_env(base=None) -> dict:
    """A copy of the environment without the variables of a surrounding Claude Code session (CLAUDECODE,
    CLAUDE_CODE_*, ...; CLAUDE_CONFIG_DIR is kept because it says where the sign-in lives)."""
    base = os.environ if base is None else base
    return {k: v for k, v in base.items() if not _SESSION_ENV_RE.match(k) or k.upper() == "CLAUDE_CONFIG_DIR"}


def hhmm(ts: float, now: float | None = None) -> str:
    lt = time.localtime(ts)
    if now is not None and time.localtime(now)[:3] != lt[:3]:
        return time.strftime("%a %H:%M", lt)
    return time.strftime("%H:%M", lt)


# ---- process tree control (Job object + taskkill fallback) -------------------------------------------------------

class _Job:
    """A Windows Job object with KILL_ON_JOB_CLOSE: terminating it ends the whole process tree, including children
    that outlived their parent. Falls back to `taskkill /T /F` when the job cannot be created/assigned."""

    def __init__(self):
        self.handle = None
        if os.name != "nt":
            return
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateJobObjectW.restype = wintypes.HANDLE
            k32.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
            h = k32.CreateJobObjectW(None, None)
            if not h:
                return

            class IO_COUNTERS(ctypes.Structure):
                _fields_ = [(n, ctypes.c_ulonglong) for n in ("ReadOperationCount", "WriteOperationCount",
                                                              "OtherOperationCount", "ReadTransferCount",
                                                              "WriteTransferCount", "OtherTransferCount")]

            class BASIC(ctypes.Structure):
                _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                            ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                            ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                            ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                            ("SchedulingClass", wintypes.DWORD)]

            class EXTENDED(ctypes.Structure):
                _fields_ = [("BasicLimitInformation", BASIC), ("IoInfo", IO_COUNTERS),
                            ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                            ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

            info = EXTENDED()
            info.BasicLimitInformation.LimitFlags = 0x2000          # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            k32.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
            if not k32.SetInformationJobObject(h, 9, ctypes.byref(info), ctypes.sizeof(info)):
                k32.CloseHandle(h)
                return
            self.k32 = k32
            self.handle = h
        except Exception:
            self.handle = None

    def assign(self, popen) -> bool:
        if not self.handle:
            return False
        try:
            ph = getattr(popen, "_handle", None)
            if ph is None:
                return False
            self.k32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
            return bool(self.k32.AssignProcessToJobObject(self.handle, wintypes.HANDLE(int(ph))))
        except Exception:
            return False

    def kill(self) -> bool:
        if not self.handle:
            return False
        try:
            self.k32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
            return bool(self.k32.TerminateJobObject(self.handle, 1))
        except Exception:
            return False

    def close(self) -> None:
        if self.handle:
            try:
                self.k32.CloseHandle(self.handle)          # KILL_ON_JOB_CLOSE ends anything still in the job
            except Exception:
                pass
            self.handle = None


def kill_tree(popen, job: _Job | None = None) -> None:
    """End the process and every process it started."""
    if job is not None:
        job.kill()
    if popen.poll() is None:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(popen.pid)], capture_output=True,
                       creationflags=0x08000000)


# ---- the tool status snapshot (also put into the prompt) ---------------------------------------------------------

def tool_status(ctx) -> dict:
    """What `hubtool.py status` shows: Syncthing, folders, devices, agents, alarms, apps, recent deploys, chat, doctor.
    Every string is secret-masked."""
    now = time.time()
    out: dict = {"time": time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(now)), "at": round(now)}
    out["hub"] = {"version": getattr(ctx, "version", ""), "test": bool(getattr(ctx, "test", False)),
                  "uptime_s": round(now - float(getattr(ctx, "started", now))),
                  "modules_failed": {k: v.get("error") for k, v in (getattr(ctx, "modules", {}) or {}).items()
                                     if not v.get("loaded") and v.get("error") not in ("", "absent")}}
    st = getattr(ctx, "st", None)
    sp = getattr(ctx, "stproc", None)
    syn = {"enabled": bool(getattr(st, "enabled", False))}
    if sp is not None and syn["enabled"] and getattr(sp, "enabled", False):
        try:
            s = sp.status()
            syn.update({k: s.get(k) for k in ("running", "adopted", "since", "down_since", "starts", "last_error",
                                               "version", "foreign", "next_start")})
        except Exception as e:
            syn["error"] = str(e)
    out["syncthing"] = syn
    folders, devices = [], []
    if syn["enabled"] and st is not None:
        try:
            up = st.health()
        except Exception:
            up = False
        syn["rest_ok"] = bool(up)
        if up:
            try:
                for f in st.folders()[:20]:
                    fid = f.get("id")
                    rec = {"id": fid, "label": f.get("label"), "paused": bool(f.get("paused")),
                           "devices": len(f.get("devices") or [])}
                    try:
                        d = st.db_status(fid)
                        rec.update(state=d.get("state"), need_files=d.get("needFiles"), need_bytes=d.get("needBytes"),
                                   pull_errors=d.get("pullErrors"), error=d.get("error") or "")
                    except Exception as e:
                        rec["status_error"] = str(e)[:200]
                    try:
                        errs = (st.folder_errors(fid) or {}).get("errors") or []
                        rec["errors"] = [{"path": e.get("path"), "error": e.get("error")} for e in errs[:5]]
                        rec["errors_total"] = len(errs)
                    except Exception:
                        pass
                    folders.append(rec)
            except Exception as e:
                syn["folders_error"] = str(e)[:200]
            try:
                conns = (st.connections() or {}).get("connections") or {}
                my = ""
                try:
                    if sp is not None and getattr(sp, "enabled", False):
                        my = sp.device_id()
                    if not my:
                        my = st.my_id()
                except Exception:
                    pass
                for d in st.devices()[:50]:
                    dev = d.get("deviceID")
                    if dev == my:
                        continue
                    c = conns.get(dev) or {}
                    devices.append({"device": dev, "name": d.get("name"), "connected": bool(c.get("connected")),
                                    "paused": bool(c.get("paused"))})
            except Exception as e:
                syn["devices_error"] = str(e)[:200]
    out["folders"] = folders
    out["syncthing_devices"] = devices
    ag = getattr(ctx, "agents", None)
    agents = []
    if ag is not None:
        try:
            views = ag.list()
            for v in views:
                rep = v.get("report") or {}
                agents.append({"name": v.get("name"), "device": v.get("device_id"), "computer": v.get("computer"),
                               "state": v.get("state"), "detail": v.get("detail"), "stale": v.get("stale"),
                               "reported": v.get("reported"), "last_report_at": v.get("last_report_at"),
                               "report_age_s": v.get("report_age_s"), "agent_version": v.get("agent_version"),
                               "error_for_s": v.get("error_for_s"), "unreachable_since": v.get("unreachable_since"),
                               "syncthing": rep.get("syncthing"), "errors": (rep.get("errors") or [])[:5],
                               "folders": rep.get("folders"), "progress": v.get("progress"),
                               "disk_free_gb": rep.get("disk_free_gb"), "last_offline": v.get("last_offline")})
            from .agents import progress_total
            out["upload_total"] = progress_total(views)
        except Exception as e:
            out["agents_error"] = str(e)[:200]
    out["agents"] = agents
    try:
        out["alarms"] = ctx.alarms.list()
    except Exception:
        out["alarms"] = []
    apps = []
    try:
        for p in sorted(Path(ctx.paths.apps_state).glob("*.json"))[:60]:
            d = _state.read_json(p, default=None)
            if isinstance(d, dict):
                apps.append({k: d.get(k) for k in ("id", "name", "state", "reason", "mode", "held", "port",
                                                    "release")})
    except Exception:
        pass
    out["apps"] = apps
    deploys = []
    try:
        for r in _state.read_jsonl(ctx.paths.deploys_jsonl, limit=10):
            if isinstance(r, dict):
                deploys.append({k: r.get(k) for k in ("id", "app", "trigger", "at", "result", "error", "release")})
    except Exception:
        pass
    out["deploys"] = deploys
    ch = getattr(ctx, "chat", None)
    out["chat"] = {"open_questions": ch.open_questions() if ch is not None else 0}
    doc = getattr(ctx, "doctor", None)
    if doc is not None:
        s = doc.status()
        out["doctor"] = {k: s.get(k) for k in ("running", "issue", "since", "run_id", "queued", "counts")}
    return _scrub_obj(out)


# ---- the doctor --------------------------------------------------------------------------------------------------

class Doctor:
    def __init__(self, ctx, clock=time.time):
        self.ctx = ctx
        self.clock = clock
        self.log = ctx.logger("doctor")
        self.file = Path(ctx.paths.state) / "doctor.json"
        self.runs_dir = Path(ctx.paths.doctor_runs)
        self.workdir = Path(ctx.paths.doctor)
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._queue: list = []
        self._current: dict | None = None
        self._posted: set = set()
        self._popen = None
        self._job = None
        self._kill_reason = ""
        self._result_posting = False
        self.started_at = self.clock()
        self.data = self._load()
        self._recover()

    # ---- config ----
    def cfg(self, key):
        v = self.ctx.conf.get_path(f"doctor.{key}", None)
        d = DEFAULTS[key]
        if v is None:
            return d
        if isinstance(d, bool):
            return bool(v)
        if isinstance(d, (int, float)) and not isinstance(d, bool):
            try:
                return type(d)(v)
            except (TypeError, ValueError):
                return d
        return v

    def model(self) -> str:
        m = str(self.cfg("model") or "sonnet")
        return m if MODEL_RE.match(m) else "sonnet"

    def claude_command(self) -> list | None:
        """The program part of the command line (a .py fake claude runs under the hub's python), or None."""
        c = str(self.cfg("claude") or "").strip()
        if not c:
            if self.ctx.test:
                return None                      # test instances never run the real claude unless told to
            # the winget exe first (a PATH hit could be a .cmd wrapper, which CreateProcess cannot run directly)
            found = (CLAUDE_WINGET if Path(CLAUDE_WINGET).is_file() else None) or shutil.which("claude.exe")
            return [found] if found else None
        p = Path(c)
        if not p.is_file():
            return None
        if p.suffix.lower() == ".py":
            return [str(self.ctx.paths.python), str(p)]
        return [str(p)]

    def command(self) -> list | None:
        prog = self.claude_command()
        if prog is None:
            return None
        return prog + CLAUDE_FLAGS + ["--model", self.model()]

    # ---- persistence ----
    def _load(self) -> dict:
        d = _state.read_json(self.file, default=None)
        fresh = not isinstance(d, dict)
        if fresh:
            d = {}
        d.setdefault("schema", 1)
        for k in ("auto_runs", "owner_runs", "deploys_seen", "runs", "queue"):
            if not isinstance(d.get(k), list):
                d[k] = []
        for k in ("issue_last", "cap_notices", "conditions"):
            if not isinstance(d.get(k), dict):
                d[k] = {}
        d["fresh"] = fresh
        return d

    def _save(self) -> None:
        with self._lock:
            d = dict(self.data)
            d.pop("fresh", None)
            d["queue"] = [self._q_persist(q) for q in self._queue]
            d["current"] = None if self._current is None else {
                k: self._current.get(k) for k in ("run_id", "key", "kind", "summary", "started", "pid")}
            try:
                _state.write_json_atomic(self.file, d)
            except OSError as e:
                self.log.warning("could not write %s: %s", self.file, e)

    @staticmethod
    def _q_persist(q: dict) -> dict:
        return {k: q.get(k) for k in ("key", "kind", "summary", "context", "queued_at", "question", "answer",
                                      "owner_text", "msg_id")}

    def _recover(self) -> None:
        """After a restart: note an interrupted run, put the persisted queue back."""
        cur = self.data.get("current")
        if isinstance(cur, dict) and cur.get("run_id"):
            self.log.warning("doctor run %s (%s) was interrupted by a hub restart", cur.get("run_id"), cur.get("key"))
            self._record_run({"run_id": cur.get("run_id"), "key": cur.get("key"), "kind": cur.get("kind"),
                              "summary": cur.get("summary"), "started": cur.get("started"),
                              "ended": self.clock(), "exit": None, "interrupted": True})
        self.data["current"] = None
        for q in self.data.get("queue") or []:
            if isinstance(q, dict) and q.get("key") and KEY_RE.match(str(q["key"])):
                self._queue.append(q)
        self._queue = self._queue[: max(1, int(self.cfg("max_queued")))]
        self.data["queue"] = []

    # ---- rolling counters ----
    def _window(self, name: str, now: float) -> list:
        lst = [float(t) for t in self.data.get(name) or [] if now - float(t) < DAY]
        self.data[name] = lst
        return lst

    def counts(self, now=None) -> dict:
        now = self.clock() if now is None else now
        with self._lock:
            return {"auto_24h": len(self._window("auto_runs", now)), "owner_24h": len(self._window("owner_runs", now))}

    def _notice(self, name: str, until: float, text: str, now: float) -> bool:
        """Post ONE hub message per cap block (until `until`)."""
        with self._lock:
            prev = float(self.data["cap_notices"].get(name) or 0)
            if now < prev:
                return False
            self.data["cap_notices"][name] = until
            for k in list(self.data["cap_notices"]):
                if float(self.data["cap_notices"][k] or 0) < now - DAY:
                    del self.data["cap_notices"][k]
            self._save()
        self._chat("hub", "info", text)
        return True

    def _chat(self, sender, kind, text, **meta):
        ch = getattr(self.ctx, "chat", None)
        if ch is None:
            self.log.info("(no chat) %s/%s: %s", sender, kind, text)
            return None
        try:
            return ch.post(sender, kind, text, **meta)
        except Exception:
            self.log.exception("chat.post failed")
            return None

    def _queued_keys(self) -> list:
        keys = [q["key"] for q in self._queue]
        if self._current is not None:
            keys.append(self._current["key"])
        return keys

    # ---- accepting work ----
    def trigger(self, issue_key, summary, context=None) -> bool:
        ok, _why = self.trigger_ex(issue_key, summary, context)
        return ok

    def trigger_ex(self, issue_key, summary, context=None, now=None) -> tuple:
        """Automatic run for a problem. (accepted, why)."""
        now = self.clock() if now is None else now
        key = str(issue_key or "").strip()
        if not KEY_RE.match(key):
            raise ValueError("bad issue key")
        summary = _scrub(summary or key).strip()[:300] or key
        context = _scrub_obj(context if isinstance(context, dict) else {})
        def mark_deploy_seen():
            # the deployer triggers "deploy-<deploy id>" itself; the deploy rule in check() must not start a second
            # run for the same deploy record (only once accepted: a run refused by a cap is retried by check())
            if key.startswith("deploy-"):
                seen = list(self.data.get("deploys_seen") or [])
                if key[7:] not in seen:
                    self.data["deploys_seen"] = (seen + [key[7:]])[-500:]

        with self._lock:
            if key in self._queued_keys():
                mark_deploy_seen()
                for q in self._queue:                        # de-duplicate: keep one, with the newest details
                    if q["key"] == key:
                        q.update(summary=summary, context=context)
                self._save()
                return True, "already queued"
            last = float(self.data["issue_last"].get(key) or 0)
            cool = float(self.cfg("per_issue_min")) * 60
            if last and now - last < cool:
                resume = last + cool
                why = f"Claude looked into this at {hhmm(last, now)}; next check after {hhmm(resume, now)}"
                note = (f"Claude already looked into \"{summary}\" at {hhmm(last, now)}. If it is still a problem, "
                        f"it looks again after {hhmm(resume, now)}.")
                blocked = ("issue:" + key, resume, note)
            else:
                runs = self._window("auto_runs", now)
                cap = int(self.cfg("auto_per_day"))
                if len(runs) >= cap:
                    resume = min(runs) + DAY
                    why = f"{cap} automatic checks in 24 h; checks resume at {hhmm(resume, now)}"
                    note = (f"Claude has already looked into {cap} problems in the last 24 hours, so automatic checks "
                            f"are paused until {hhmm(resume, now)}. You can still ask in the chat.")
                    blocked = ("auto-day", resume, note)
                elif len(self._queue) >= int(self.cfg("max_queued")):
                    resume = now + 600
                    why = "Claude is busy with other problems"
                    note = (f"Claude is busy with other problems; \"{summary}\" will be looked at when they are done.")
                    blocked = ("queue:" + key, resume, note)
                else:
                    blocked = None
            if blocked is None:
                mark_deploy_seen()
                runs.append(now)
                self.data["issue_last"][key] = now
                for k in list(self.data["issue_last"]):
                    if now - float(self.data["issue_last"][k] or 0) > 7 * DAY:
                        del self.data["issue_last"][k]
                self._queue.append({"key": key, "kind": "auto", "summary": summary, "context": context,
                                    "queued_at": now})
                self._save()
        if blocked is not None:
            self._notice(blocked[0], blocked[1], blocked[2], now)
            self.log.info("doctor run for %s not started: %s", key, why)
            return False, why
        self._chat("hub", "working", f"Found a problem: {summary}. Claude is looking into it.", issue=key)
        self.log.info("doctor run queued for %s: %s", key, summary)
        self._wake.set()
        return True, ""

    def _owner_accept(self, item: dict, now: float) -> tuple:
        with self._lock:
            runs = self._window("owner_runs", now)
            cap = int(self.cfg("owner_per_day"))
            if len(runs) >= cap:
                resume = min(runs) + DAY
                why = f"Claude has answered {cap} messages in the last 24 hours; it can answer again at {hhmm(resume, now)}"
                blocked = why + "."
            elif len(self._queue) >= int(self.cfg("max_queued")):
                why = "Claude is busy; please ask again in a few minutes"
                blocked = "Claude is busy with other problems right now. Please ask again in a few minutes."
            else:
                blocked = None
                runs.append(now)
                # owner items go before automatic ones (after other owner items)
                idx = next((i for i, q in enumerate(self._queue) if q["kind"] == "auto"), len(self._queue))
                self._queue.insert(idx, item)
                self._save()
        if blocked is not None:
            self._chat("hub", "info", blocked)
            return False, why
        self._wake.set()
        return True, ""

    def owner_message(self, msg: dict) -> tuple:
        now = self.clock()
        item = {"key": f"owner:{msg.get('id')}", "kind": "owner", "summary": "the owner asked: " +
                str(msg.get("text") or "")[:200], "context": {}, "queued_at": now,
                "owner_text": str(msg.get("text") or ""), "msg_id": msg.get("id")}
        return self._owner_accept(item, now)

    def follow_up(self, question: dict, answer: dict) -> tuple:
        now = self.clock()
        ch = getattr(self.ctx, "chat", None)
        full = ch.get(question.get("id")) if ch is not None else None
        issue = (full or {}).get("issue") or ""
        item = {"key": f"followup:{question.get('id')}", "kind": "followup",
                "summary": "follow-up: " + str(question.get("text") or "")[:200],
                "context": {"issue": issue}, "queued_at": now,
                "question": {"id": question.get("id"), "text": question.get("text"),
                             "choices": question.get("choices") or []},
                "answer": {"id": answer.get("id"), "text": answer.get("text")}, "msg_id": answer.get("id")}
        return self._owner_accept(item, now)

    # ---- status ----
    def status(self) -> dict:
        with self._lock:
            cur = self._current
            out = {"running": cur is not None, "issue": (cur or {}).get("summary", "") or "",
                   "issue_key": (cur or {}).get("key", ""), "since": (cur or {}).get("started", 0) or 0,
                   "run_id": (cur or {}).get("run_id", ""), "kind": (cur or {}).get("kind", ""),
                   "queued": [{"key": q["key"], "kind": q["kind"], "summary": q["summary"],
                               "queued_at": q["queued_at"]} for q in self._queue],
                   "counts": self.counts(), "enabled": bool(self.cfg("enabled")),
                   "claude": bool(self.claude_command()),
                   "caps": {k: self.cfg(k) for k in ("per_issue_min", "auto_per_day", "owner_per_day", "max_queued",
                                                     "timeout_s")},
                   "last_run": (self.data.get("runs") or [None])[-1]}
        return out

    # ---- trigger rules ----
    def observe(self, now: float) -> dict:
        """{key: {"summary", "context", "after_s", "since"(optional)}} for every problem visible right now."""
        ctx = self.ctx
        obs: dict = {}
        st, sp = getattr(ctx, "st", None), getattr(ctx, "stproc", None)
        st_up = None
        if st is not None and getattr(st, "enabled", False):
            s: dict = {}
            try:
                if sp is not None and getattr(sp, "enabled", False):
                    s = sp.status() or {}
                    st_up = bool(s.get("running"))
                else:                                   # no keeper for this Syncthing: ask it directly
                    st_up = bool(st.health())
                    s = {"running": st_up}
            except Exception as e:
                s, st_up = {"error": str(e)}, False
            if not st_up:
                o = {"summary": "Syncthing on asus is down and the hub could not bring it back",
                     "context": {k: s.get(k) for k in ("running", "starts", "last_error", "down_since", "foreign",
                                                      "next_start", "error")},
                     "after_s": self.cfg("syncthing_down_s")}
                ds = s.get("down_since")
                if isinstance(ds, (int, float)) and not isinstance(ds, bool) and 0 < ds <= now:
                    o["since"] = float(ds)
                obs["syncthing-down"] = o
            else:
                try:
                    conns, my_id = None, ""
                    for f in st.folders():
                        fid = f.get("id")
                        if not fid or f.get("paused"):
                            continue
                        try:
                            d = st.db_status(fid)
                        except Exception:
                            continue
                        try:
                            errs = (st.folder_errors(fid) or {}).get("errors") or []
                        except Exception:
                            errs = []
                        if not d.get("error") and _st.only_waiting_errors(errs):
                            # "no connected device has the required version": waiting for an offline PC, not broken
                            if conns is None:
                                try:
                                    conns, my_id = st.connections() or {}, str(st.my_id() or "")
                                except Exception:
                                    conns = {}
                            if _st.offline_sharers(f, conns, my_id):
                                continue
                        if int(d.get("pullErrors") or 0) > 0 or d.get("error") or errs:
                            obs[f"folder-{fid}"] = {
                                "summary": f"the {f.get('label') or fid} folder on asus has sync errors",
                                "context": {"folder": fid, "label": f.get("label"), "state": d.get("state"),
                                            "pull_errors": d.get("pullErrors"), "error": d.get("error") or "",
                                            "errors": [{"path": e.get("path"), "error": e.get("error")}
                                                       for e in errs[:10]], "errors_total": len(errs)},
                                "after_s": self.cfg("folder_error_s")}
                except Exception as e:
                    self.log.debug("folder check failed: %s", e)
        ag = getattr(ctx, "agents", None)
        if ag is not None:
            try:
                views = ag.list()
            except Exception:
                self.log.exception("agents.list failed")
                views = []
            for v in views:
                if v.get("stale") or not v.get("reported"):
                    continue                                   # a PC that is simply off is not a problem
                dev = v.get("device_id") or ""
                name = v.get("name") or dev[:7]
                rep = v.get("report") or {}
                stc = rep.get("syncthing") or {}
                cx = {"device": dev, "name": name, "state": v.get("state"), "detail": v.get("detail"),
                      "errors": (rep.get("errors") or [])[:10], "syncthing": stc, "folders": rep.get("folders"),
                      "report_age_s": v.get("report_age_s")}
                if v.get("unreachable_since"):
                    # "can't reach the server" counts only while asus's own Syncthing is up; when it is down the
                    # syncthing-down rule covers every PC at once
                    if st_up is not False:
                        obs[f"unreachable-{dev}"] = {"summary": f"{name} can't reach asus", "context": cx,
                                                     "after_s": self.cfg("unreachable_s"),
                                                     "since": float(v["unreachable_since"])}
                elif v.get("state") == "error":
                    wont = stc.get("running") is False
                    obs[f"agent-{dev}"] = {
                        "summary": (f"Syncthing won't start on {name}" if wont else
                                    f"{name} reports a sync problem: {str(v.get('detail') or '')[:120]}"),
                        "context": cx, "after_s": 0 if wont else self.cfg("agent_error_s"),
                        "since": float(v.get("error_since") or now)}
        try:
            alarms = ctx.alarms.list()
        except Exception:
            alarms = []
        for a in alarms:
            if a.get("level") != "red" or a.get("key") in SKIP_ALARMS:
                continue
            if str(a.get("key") or "").startswith("deploy-") and a.get("key") != "deploy-hold-all":
                continue            # a blocked / rolled-back deploy: the deploy rule already runs once per deploy id
            obs[f"alarm-{a['key']}"] = {"summary": f"red alarm: {str(a.get('text') or a['key'])[:200]}",
                                        "context": {"alarm": a}, "after_s": self.cfg("red_alarm_s"),
                                        "since": float(a.get("since") or now)}
        return obs

    def _deploy_problems(self, now: float) -> list:
        """New blocked / rolled_back deploy records (each deploy id once)."""
        recs = [r for r in _state.read_jsonl(self.ctx.paths.deploys_jsonl, limit=200) if isinstance(r, dict)]
        with self._lock:
            seen = set(self.data.get("deploys_seen") or [])
            if self.data.get("fresh"):
                # first start ever: everything already in the file is history
                self.data["deploys_seen"] = [str(r.get("id")) for r in recs if r.get("id")][-500:]
                self.data["fresh"] = False
                self._save()
                return []
        out = []
        for r in recs:
            rid = str(r.get("id") or "")
            if not rid or rid in seen or r.get("result") not in ("blocked", "rolled_back"):
                continue
            out.append(r)
        return out

    def check(self, now=None) -> list:
        """One pass of the H5 trigger rules. Returns the issue keys that were accepted for a run."""
        now = self.clock() if now is None else now
        if not self.cfg("enabled"):
            return []
        started = []
        # deploys: immediately, once per deploy id
        for r in self._deploy_problems(now):
            rid = str(r.get("id"))
            app = str(r.get("app") or "?")
            res = "was rolled back" if r.get("result") == "rolled_back" else "was blocked"
            summary = f"the deploy of {app} {res}" + (f": {str(r.get('error'))[:150]}" if r.get("error") else "")
            ctxd = {k: r.get(k) for k in ("id", "app", "trigger", "at", "result", "error", "release", "steps")}
            ctxd["changed"] = (r.get("changed") or [])[:20]
            ok, _why = self.trigger_ex(f"deploy-{rid}"[:120], summary, ctxd, now=now)
            with self._lock:
                if ok or "already" in _why or "looked into" in _why:
                    self.data["deploys_seen"] = (list(self.data.get("deploys_seen") or []) + [rid])[-500:]
                    self._save()
            if ok:
                started.append(f"deploy-{rid}")
        with self._lock:
            if self.data.get("fresh"):
                self.data["fresh"] = False
        obs = self.observe(now)                                  # no lock held: it asks other modules
        open_issues = self._open_question_issues()
        repeat = float(self.cfg("repeat_h")) * 3600
        due = []
        with self._lock:
            conds = self.data["conditions"]
            for key in list(conds):
                if key not in obs:
                    del conds[key]                              # the problem went away: the episode is over
            for key, o in obs.items():
                c = conds.get(key)
                if c is None:
                    c = conds[key] = {"since": o.get("since", now), "fired_at": None}
                if o.get("since"):
                    c["since"] = min(float(c["since"]), float(o["since"])) if c.get("since") else float(o["since"])
                c["last_seen"] = now
                if c.get("fired_at"):
                    if not repeat or now - float(c["fired_at"]) < repeat:
                        continue
                    if key in open_issues:                      # Claude already asked the owner about it
                        continue
                if now - float(c["since"]) < float(o["after_s"]):
                    continue
                due.append((key, o))
            self._save()
        for key, o in due:
            ok, _why = self.trigger_ex(key, o["summary"], o["context"], now=now)
            if ok:
                with self._lock:
                    c = self.data["conditions"].get(key)
                    if c is not None:
                        c["fired_at"] = now
                    self._save()
                started.append(key)
        return started

    def _open_question_issues(self) -> set:
        """Issue keys that have an unanswered question in the chat."""
        ch = getattr(self.ctx, "chat", None)
        out = set()
        if ch is None or not hasattr(ch, "open_question_list"):
            return out
        try:
            for q in ch.open_question_list():
                full = ch.get(q.get("id")) or {}
                if full.get("issue"):
                    out.add(str(full["issue"]))
        except Exception:
            self.log.exception("chat.open_question_list failed")
        return out

    # ---- running ----
    def _on_chat(self, msg: dict) -> None:
        """Chat listener (lock-free): a claude message while a run is going counts as "the run posted" (except the
        hub posting the run's own JSON result)."""
        cur = self._current
        if cur is not None and msg.get("from") == "claude" and not self._result_posting:
            self._posted.add(cur["run_id"])

    def child_env(self, run_id: str, issue: str) -> dict:
        env = clean_env()
        pydir = str(Path(str(self.ctx.paths.python)).parent)
        env["PATH"] = pydir + os.pathsep + env.get("PATH", "")
        env["HOMECLOUD_RUN_ID"] = run_id
        env["HOMECLOUD_ISSUE"] = re.sub(r"[^\w:.@ -]", "", str(issue))[:200]
        web = getattr(self.ctx, "web", None)
        port = getattr(web, "port", None) or self.ctx.conf.get_path("ports.hub", 8790)
        env["HOMECLOUD_HUB_PORT"] = str(port)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        return env

    def build_prompt(self, item: dict, run_id: str) -> str:
        tpl_file = Path(self.ctx.paths.templates) / "doctor-prompt.md"
        try:
            tpl = tpl_file.read_text(encoding="utf-8-sig")
        except OSError:
            tpl = ("Home Cloud doctor run {{RUN_ID}} ({{KIND}}).\n\nIssue: {{SUMMARY}}\n{{CONTEXT}}\n\n"
                   "{{OWNER}}{{FOLLOWUP}}Status:\n{{STATUS}}\n\nRecent chat:\n{{CHAT}}\n")
        try:
            status = json.dumps(tool_status(self.ctx), ensure_ascii=False, indent=1, default=str)
        except Exception as e:
            status = json.dumps({"error": f"status unavailable: {e}"})
        if len(status) > 30000:
            status = status[:30000] + "\n... (cut; run `python hubtool.py status` for the rest)"
        context = json.dumps(_scrub_obj(item.get("context") or {}), ensure_ascii=False, indent=1, default=str)
        if len(context) > 10000:
            context = context[:10000] + "\n... (cut)"
        chat_lines = []
        ch = getattr(self.ctx, "chat", None)
        if ch is not None:
            for m in ch.recent(20):
                extra = ""
                if m["kind"] == "question":
                    extra = f" [choices: {', '.join(m['choices'])}; {'answered' if m['answered'] else 'open'}]"
                chat_lines.append(f"- {hhmm(m['at'])} {m['from']}/{m['kind']}: {_scrub(m['text'][:600])}{extra}")
        owner = ""
        if item["kind"] == "owner":
            owner = ("The owner wrote in the chat (answer them; this is the main task of this run):\n"
                     + "> " + _scrub(str(item.get("owner_text") or "")).replace("\n", "\n> ") + "\n\n")
        follow = ""
        if item["kind"] == "followup":
            q, a = item.get("question") or {}, item.get("answer") or {}
            follow = ("This run follows up on a question asked in the chat earlier.\n"
                      f"Question: {_scrub(q.get('text'))}\n"
                      f"Choices offered: {', '.join(q.get('choices') or []) or '(free text)'}\n"
                      f"The owner's answer: {_scrub(a.get('text'))}\n"
                      "Act on that answer now (within the doctor rules) and report what you did.\n\n")
        kind_text = {"auto": "automatic check of a problem the hub found",
                     "owner": "the owner asked something in the chat",
                     "followup": "follow-up on the owner's answer"}.get(item["kind"], item["kind"])
        rep = {"{{RUN_ID}}": run_id, "{{NOW}}": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.clock())),
               "{{KIND}}": kind_text, "{{ISSUE}}": item["key"], "{{SUMMARY}}": item.get("summary") or "",
               "{{CONTEXT}}": context, "{{STATUS}}": status, "{{CHAT}}": "\n".join(chat_lines) or "(no messages)",
               "{{OWNER}}": owner, "{{FOLLOWUP}}": follow}
        text = tpl
        for k, v in rep.items():
            text = text.replace(k, v)
        if len(text) > PROMPT_SEND_MAX:
            text = text[:PROMPT_SEND_MAX] + "\n... (prompt cut)\n"
        return text

    def _next_item(self) -> dict | None:
        with self._lock:
            if self._current is not None or not self._queue:
                return None
            return self._queue.pop(0)

    def run_pending_once(self) -> dict | None:
        """Run the next queued item (synchronously). Returns the run record or None."""
        item = self._next_item()
        if item is None:
            return None
        return self._run(item)

    def worker(self) -> None:
        while not self.ctx.stopping.is_set():
            self._wake.wait(5)
            self._wake.clear()
            if self.ctx.stopping.is_set():
                return
            while not self.ctx.stopping.is_set():
                if self.run_pending_once() is None:
                    break

    def _run(self, item: dict) -> dict:
        now = self.clock()
        run_id = time.strftime("r-%Y%m%d-%H%M%S-", time.localtime(now)) + _secrets.token_hex(2)
        rec = {"run_id": run_id, "key": item["key"], "kind": item["kind"], "summary": item.get("summary"),
               "started": now, "exit": None, "timed_out": False, "posted": False}
        with self._lock:
            self._current = dict(rec)
            self._kill_reason = ""
            self._save()
        t0 = time.monotonic()
        prompt = ""
        stdout = stderr = ""
        try:
            cmd = self.command()
            prompt = self.build_prompt(item, run_id)
            if cmd is None:
                rec["error"] = "claude is not set up on this server"
                self._chat("hub", "error", "Claude is not set up on this server, so nobody could look into this "
                                           "(the claude program was not found).")
            else:
                rec["command"] = [Path(cmd[0]).name] + cmd[1:]
                self.workdir.mkdir(parents=True, exist_ok=True)
                ensure_workdir(self.ctx)
                rc, stdout, stderr, timed_out = self._spawn(cmd, prompt, run_id, item["key"])
                rec["exit"], rec["timed_out"] = rc, timed_out
                if not timed_out and self._kill_reason:
                    rec["killed"] = self._kill_reason
                    rec["interrupted"] = self._kill_reason == "hub stopping" or self.ctx.stopping.is_set()
                elif not timed_out and self.ctx.stopping.is_set() and rc not in (0,):
                    rec["killed"] = "hub stopping"
                    rec["interrupted"] = True
                self._finish(rec, item, stdout, stderr)
        except Exception as e:
            self.log.exception("doctor run %s failed", run_id)
            rec["error"] = f"{type(e).__name__}: {e}"
            self._chat("hub", "error", f"Claude could not be started: {type(e).__name__}.")
        finally:
            rec["ended"] = self.clock()
            rec["seconds"] = round(time.monotonic() - t0, 1)
            rec["posted"] = run_id in self._posted
            self._posted.discard(run_id)
            self._write_run_file(rec, prompt, stdout, stderr)
            with self._lock:
                self._current = None
                self._popen = None
                self._record_run(rec)
                self._save()
        return rec

    def _spawn(self, cmd: list, prompt: str, run_id: str, issue: str) -> tuple:
        timeout = float(self.cfg("timeout_s"))
        job = _Job()
        p = subprocess.Popen(cmd, cwd=str(self.workdir), env=self.child_env(run_id, issue), stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=0x08000000)
        job.assign(p)
        with self._lock:
            self._popen, self._job = p, job
            if self._current is not None:
                self._current["pid"] = p.pid
            self._save()
        out_chunks, err_chunks = [], []

        def reader(stream, sink):
            total = 0
            try:
                while True:
                    b = stream.read(65536)
                    if not b:
                        break
                    if total < OUT_MAX:
                        sink.append(b)
                        total += len(b)
            except (OSError, ValueError):
                pass

        def writer():
            # in its own thread: a child that never reads stdin must not block the timeout below
            try:
                p.stdin.write(prompt.encode("utf-8"))
            except (OSError, ValueError):
                pass
            finally:
                try:
                    p.stdin.close()
                except (OSError, ValueError):
                    pass

        threads = [threading.Thread(target=reader, args=(p.stdout, out_chunks), daemon=True),
                   threading.Thread(target=reader, args=(p.stderr, err_chunks), daemon=True)]
        for t in threads:
            t.start()
        threading.Thread(target=writer, daemon=True, name="doctor-stdin").start()
        end = time.monotonic() + timeout
        timed_out = False
        while p.poll() is None:
            if time.monotonic() >= end:
                timed_out = True
                self._kill_reason = "timeout"
                break
            if self.ctx.stopping.is_set() or self._kill_reason:
                break
            time.sleep(0.25)
        if p.poll() is None:
            self.log.warning("doctor run %s: killing claude (%s)", run_id, self._kill_reason or "hub stopping")
            kill_tree(p, job)
        try:
            p.wait(15)
        except subprocess.TimeoutExpired:
            pass
        job.kill() if timed_out else None
        job.close()                                   # anything left in the job ends here
        for t in threads:
            t.join(5)
        for s in (p.stdout, p.stderr):
            try:
                s.close()
            except (OSError, ValueError):
                pass
        dec = lambda chunks: b"".join(chunks).decode("utf-8", "replace")
        return p.returncode, dec(out_chunks), dec(err_chunks), timed_out

    def kill_current(self, reason: str = "stopped") -> bool:
        with self._lock:
            if self._popen is None:
                return False
            self._kill_reason = reason
            return True

    def _finish(self, rec: dict, item: dict, stdout: str, stderr: str) -> None:
        parsed = None
        try:
            parsed = json.loads(stdout.strip().splitlines()[-1]) if stdout.strip() else None
        except (ValueError, IndexError):
            try:
                parsed = json.loads(stdout)
            except ValueError:
                parsed = None
        result = ""
        is_error = rec["exit"] not in (0,) or rec["timed_out"]
        if isinstance(parsed, dict):
            result = str(parsed.get("result") or "")
            is_error = is_error or bool(parsed.get("is_error"))
            rec["is_error"] = bool(parsed.get("is_error"))
            rec["num_turns"] = parsed.get("num_turns")
            rec["cost_usd"] = parsed.get("total_cost_usd")
            rec["permission_denials"] = len(parsed.get("permission_denials") or [])
            rec["api_error"] = parsed.get("api_error") or ""
        rec["result"] = _scrub(result)[:8000]
        posted = rec["run_id"] in self._posted
        if rec.get("interrupted"):
            return                                         # the hub is stopping: nothing to tell the owner
        if rec.get("killed"):
            self._chat("hub", "info", f"Claude's check was stopped ({_scrub(rec['killed'])[:100]}).",
                       issue=item["key"])
            return
        if rec["timed_out"]:
            mins = int(round(float(self.cfg("timeout_s")) / 60))
            self._chat("hub", "error", f"Claude did not finish within {mins} minutes and was stopped.",
                       issue=item["key"])
        elif is_error:
            why = result.strip() or (stderr.strip().splitlines() or ["no output"])[-1]
            self._chat("hub", "error", f"Claude could not finish: {_scrub(why)[:300]}", issue=item["key"])
        elif not posted and result.strip():
            self._result_posting = True
            try:
                self._chat("claude", "info", result.strip(), issue=item["key"], run_id=rec["run_id"])
            finally:
                self._result_posting = False

    def _record_run(self, rec: dict) -> None:
        keep = {k: rec.get(k) for k in ("run_id", "key", "kind", "summary", "started", "ended", "seconds", "exit",
                                        "timed_out", "killed", "posted", "is_error", "error", "interrupted",
                                        "cost_usd")}
        self.data["runs"] = (list(self.data.get("runs") or []) + [keep])[-50:]

    def _write_run_file(self, rec: dict, prompt: str, stdout: str, stderr: str) -> None:
        try:
            self.runs_dir.mkdir(parents=True, exist_ok=True)
            body = dict(rec)
            body["prompt"] = _scrub(prompt)[:PROMPT_MAX]
            body["stderr_tail"] = _scrub(stderr[-4000:])
            if not rec.get("result") and stdout:
                body["stdout_tail"] = _scrub(stdout[-4000:])
            _state.write_json_atomic(self.runs_dir / f"{rec['run_id']}.json", body)
            files = sorted(self.runs_dir.glob("r-*.json"))
            for old in files[:-RUNS_KEEP]:
                try:
                    old.unlink()
                except OSError:
                    pass
        except OSError as e:
            self.log.warning("could not write the run file: %s", e)

    # ---- tool routes ----
    def _run_meta(self, req) -> dict:
        rid = str((req.get("headers") or {}).get("x-homecloud-run") or "")
        cur = self._current
        meta = {}
        if cur is not None:
            meta["issue"] = cur["key"]
            meta["run_id"] = cur["run_id"]
        if RUN_ID_RE.match(rid):
            meta["run_id"] = rid
        return meta

    def register(self, web) -> None:
        ctx = self.ctx

        def tool(method, path, max_body=64 * 1024):
            return web.route(method, path, max_body=max_body, local_only=True)

        @tool("GET", "/api/tool/status")
        def t_status(req):
            out = dict(tool_status(ctx), ok=True)
            us = getattr(ctx, "usage", None)         # Claude's plan usage (hub\usage.py): one line in the status
            if us is not None:
                try:
                    out["usage"] = us.view()
                except Exception:
                    pass
            return 200, out

        @tool("GET", "/api/tool/logs")
        def t_logs(req):
            return 200, self.tool_logs(req["query"])

        @tool("POST", "/api/tool/agent")
        def t_agent(req):
            body = json_body(req)
            ag = getattr(ctx, "agents", None)
            if ag is None:
                raise HttpError(503, "the agent registry is not running")
            action = str(body.get("action") or "")
            by = "hubtool"
            from .agents import REMOTE_ACTIONS
            if action in REMOTE_ACTIONS or action == "review":
                # 2026-12-15 (owner: "seamless"): any Claude on asus the owner talks to may do this - Claude in the app
                # or the owner's remote Claude session. Only the unattended runs (automatic doctor, upgrade check) may not.
                hdr = req.get("headers") or {}
                sid = str(hdr.get("x-homecloud-assistant") or "")
                if hdr.get("x-homecloud-run") or hdr.get("x-homecloud-upgrade"):
                    raise HttpError(403, "not allowed for the automatic doctor or the upgrade check")
                asst = getattr(ctx, "assistant", None)
                running = getattr(asst, "is_running", None)
                by = "Claude in the app" if sid and callable(running) and running(sid) else "Claude on asus"
            try:
                aid = ag.queue(body.get("device"), action, body.get("args"), by=by)
            except PermissionError as e:
                raise HttpError(403, str(e))
            except ValueError as e:
                msg = str(e)
                raise HttpError(400, msg if action in REMOTE_ACTIONS or action == "review" or "bad folder" in msg
                                else "action not allowed")
            except KeyError:
                raise HttpError(404, "unknown device")
            wait = min(float(self.cfg("tool_wait_s")), 60.0)
            try:
                wait = min(wait, max(0.0, float(body.get("wait_s", wait))))
            except (TypeError, ValueError):
                pass
            res = ag.wait_result(aid, wait)
            if res is None:
                return 200, {"ok": False, "id": aid, "pending": True,
                             "output": f"no answer from the computer within {int(wait)} s (it may be off or asleep; "
                                       "its agent checks in every 15 s)"}
            from .agents import scrub_output
            out = res.get("output") or ""          # record_result already filtered it (fs-read: secret shapes only)
            return 200, {"ok": bool(res.get("ok")), "id": aid,
                         "output": out if action == "fs-read" else scrub_output(out)}

        @tool("GET", "/api/tool/agent/result")
        def t_agent_result(req):
            """the result of an action queued earlier (a long "run"): {"ok","id","pending"|"output"}"""
            ag = getattr(ctx, "agents", None)
            if ag is None:
                raise HttpError(503, "the agent registry is not running")
            aid = str((req.get("query") or {}).get("id") or "")
            a = ag.action(aid) if re.match(r"^a-[0-9a-f]{12}$", aid) else None
            if a is None:
                raise HttpError(404, "no such action (results are kept for an hour)")
            res = ag.wait_result(aid, 20)
            if res is None:
                return 200, {"ok": False, "id": aid, "pending": True,
                             "output": "still running on the computer (or it has not checked in yet)"}
            return 200, {"ok": bool(res.get("ok")), "id": aid, "output": res.get("output") or ""}

        @tool("POST", "/api/tool/st")
        def t_st(req):
            body = json_body(req)
            return 200, self.tool_st(str(body.get("op") or ""), body.get("folder"))

        @tool("POST", "/api/tool/say")
        def t_say(req):
            body = json_body(req)
            kind = str(body.get("kind") or "info")
            if kind not in ("info", "error", "working"):
                raise HttpError(400, "kind must be info, error or working")
            text = self._tool_text(body, 4000)
            m = self._post_tool("claude", kind, text, None, req)
            return 200, {"ok": True, "seq": m["seq"], "id": m["id"]}

        @tool("POST", "/api/tool/ask")
        def t_ask(req):
            body = json_body(req)
            text = self._tool_text(body, 1000)
            choices = body.get("choices") or []
            if not isinstance(choices, list) or not all(isinstance(c, str) for c in choices):
                raise HttpError(400, "choices must be a list of texts")
            choices = [c.strip() for c in choices if c.strip()]
            if len(choices) > 5:
                raise HttpError(400, "at most 5 choices")
            m = self._post_tool("claude", "question", text, choices, req)
            return 200, {"ok": True, "seq": m["seq"], "id": m["id"]}

        @tool("POST", "/api/tool/resolve")
        def t_resolve(req):
            body = json_body(req)
            text = self._tool_text(body, 4000)
            m = self._post_tool("claude", "fixed", text, None, req)
            return 200, {"ok": True, "seq": m["seq"], "id": m["id"]}

        @web.route("GET", "/api/doctor")
        def doctor_status(req):
            return 200, self.status()

    @staticmethod
    def _tool_text(body: dict, limit: int) -> str:
        text = body.get("text")
        if not isinstance(text, str) or not text.strip():
            raise HttpError(400, "text is required")
        if len(text) > limit:
            raise HttpError(413, f"at most {limit} characters")
        return text

    def _post_tool(self, sender, kind, text, choices, req) -> dict:
        ch = getattr(self.ctx, "chat", None)
        if ch is None:
            raise HttpError(503, "the chat is not running")
        meta = self._run_meta(req)
        m = ch.post(sender, kind, text, choices=choices, **meta)
        if meta.get("run_id"):
            self._posted.add(meta["run_id"])
        return m

    def tool_logs(self, q: dict) -> dict:
        from .agents import scrub_lines
        ctx = self.ctx
        which = str(q.get("which") or "")
        try:
            n = int(q.get("lines") or 200)
        except ValueError:
            raise HttpError(400, "lines must be a number")
        n = max(1, min(LOG_LINES_MAX, n))
        if which == "hub":
            path = Path(ctx.paths.hub_log)
        elif which == "syncthing":
            path = Path(ctx.paths.syncthing_log)
        elif which == "deploy":
            app = str(q.get("app") or "")
            if not APP_ID_RE.match(app):
                raise HttpError(400, "app is required (an app id)")
            base = Path(ctx.paths.deploy_logs).resolve()
            d = (base / app).resolve()
            if d.parent != base:
                raise HttpError(400, "bad app id")
            files = sorted((f for f in d.glob("*.txt") if f.is_file()), key=lambda f: f.stat().st_mtime) \
                if d.is_dir() else []
            if not files:
                return {"ok": True, "which": which, "app": app, "file": "", "lines": [],
                        "note": f"no deploy log for {app} yet"}
            path = files[-1]
        elif which == "agent":
            ag = getattr(ctx, "agents", None)
            if ag is None:
                raise HttpError(503, "the agent registry is not running")
            dev = ag.resolve(q.get("device"))
            if dev is None:
                raise HttpError(404, "unknown device")
            res = ag.last_result(dev, "diag")
            if not res:
                return {"ok": True, "which": which, "device": dev, "lines": [],
                        "note": f"no diag result yet; run: python hubtool.py agent {dev[:7]} diag"}
            lines = scrub_lines(str(res.get("output") or "").splitlines())[-n:]
            return {"ok": True, "which": which, "device": dev, "at": res.get("at"), "lines": lines}
        else:
            raise HttpError(400, "which must be hub, syncthing, deploy or agent")
        lines = _state.tail_lines(path, n) if path.is_file() else []
        return {"ok": True, "which": which, "file": path.name, "lines": scrub_lines(lines)}

    def tool_st(self, op: str, folder=None) -> dict:
        ctx = self.ctx
        st, sp = getattr(ctx, "st", None), getattr(ctx, "stproc", None)
        if st is None or not getattr(st, "enabled", False):
            raise HttpError(409, "this hub has no Syncthing")
        if op == "restart":
            if st.health():
                st.restart()
                return {"ok": True, "output": "Syncthing on asus is restarting (it is back in about 10-20 s)"}
            if sp is not None and getattr(sp, "enabled", False) and getattr(sp, "manage", False):
                ctx.spawn("doctor-st-ensure", sp.ensure)
                return {"ok": True, "output": "Syncthing on asus is down; the keeper was asked to start it now"}
            raise HttpError(409, "Syncthing is down and this hub does not manage it")
        if op == "rescan":
            if not st.health():
                raise HttpError(409, "Syncthing on asus is down")
            ids = [f.get("id") for f in st.folders()]
            if folder not in (None, ""):
                folder = str(folder)
                if not FOLDER_ID_RE.match(folder) or folder not in ids:
                    raise HttpError(404, f"no folder {folder}; folders: {', '.join(i for i in ids if i)}")
            else:
                folder = None

            def scan():
                try:
                    st.scan(folder)
                except Exception as e:
                    self.log.warning("rescan %s failed: %s", folder or "(all)", e)
            ctx.spawn("doctor-rescan", scan)
            return {"ok": True, "output": f"rescan of {folder or 'all folders'} started"}
        raise HttpError(400, "op must be restart or rescan")


# ---- doctor\ folder ----------------------------------------------------------------------------------------------

def ensure_workdir(ctx) -> list:
    """doctor\\CLAUDE.md and doctor\\hubtool.py in the home (from the code root's doctor\\ when the home is elsewhere,
    e.g. a test instance). Returns the files written."""
    src = Path(ctx.paths.code_root) / "doctor"
    dst = Path(ctx.paths.doctor)
    written = []
    dst.mkdir(parents=True, exist_ok=True)
    Path(ctx.paths.doctor_runs).mkdir(parents=True, exist_ok=True)
    for name in ("CLAUDE.md", "hubtool.py"):
        s, d = src / name, dst / name
        if not s.is_file():
            continue
        try:
            if s.resolve() == d.resolve():
                continue
        except OSError:
            pass
        data = s.read_bytes()
        try:
            cur = d.read_bytes()
        except OSError:
            cur = None
        if cur != data:
            _state.write_bytes_atomic(d, data)
            written.append(str(d))
    # the shim runs ..\hubtool.py: in a test home that is <home>\hubtool.py, so put a copy there too
    root_tool = Path(ctx.paths.code_root) / "hubtool.py"
    home_tool = Path(ctx.paths.home) / "hubtool.py"
    if root_tool.is_file():
        try:
            same = root_tool.resolve() == home_tool.resolve()
        except OSError:
            same = False
        if not same:
            data = root_tool.read_bytes()
            try:
                cur = home_tool.read_bytes()
            except OSError:
                cur = None
            if cur != data:
                _state.write_bytes_atomic(home_tool, data)
                written.append(str(home_tool))
    return written


def init(ctx) -> None:
    ensure_workdir(ctx)


def start(ctx):
    doc = Doctor(ctx)
    ctx.doctor = doc
    try:
        ensure_workdir(ctx)
    except OSError as e:
        doc.log.warning("could not prepare %s: %s", ctx.paths.doctor, e)
    ch = getattr(ctx, "chat", None)
    if ch is not None and hasattr(ch, "subscribe"):
        ch.subscribe(doc._on_chat)
    if getattr(ctx, "web", None) is not None:
        doc.register(ctx.web)
    ctx.spawn("doctor-worker", doc.worker)
    ctx.every("doctor-check", float(doc.cfg("check_every_s")), doc.check, first_delay_s=float(doc.cfg("check_every_s")))
    if doc._queue:
        doc._wake.set()
    return doc


def stop(ctx):
    doc = getattr(ctx, "doctor", None)
    if doc is not None:
        doc.kill_current("hub stopping")
        doc._wake.set()
