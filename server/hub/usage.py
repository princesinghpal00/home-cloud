"""Claude's plan usage, read by the hub itself: ctx.usage (the owner, 2026-12-15: "add a feature in the cloud app so
you are able to see the usage amounts ... you should be able to monitor them yourself").

Every Claude Code run prints one stream-json line with the plan's limits:

    {"type":"rate_limit_event","rate_limit_info":{"status":"allowed","rateLimitType":"five_hour","resetsAt":<s>,
     "unifiedWindows":{"five_hour":{"utilization":0.23,"resetsAt":<s>,"status":"allowed"},"seven_day":{...}}}}

(utilization 0..1, resetsAt in seconds since 1970; other windows can appear, e.g. seven_day_overage_included, and
some events have no unifiedWindows at all). The hub keeps the latest of them in state\\claude-usage.json:

    {"schema": 1, "read_at": <when percentages were last read>, "source": "probe"|"assistant"|"upgrades",
     "seen_at": <the last event of any kind>, "status", "limit_type", "overage": {...},
     "windows": {"five_hour": {"pct": 23.0, "resets_at": <s>, "status": "allowed", "read_at": <s>}, ...},
     "probe": {"at", "ok", "error", "seconds", "cost_usd"}}

Where readings come from:
  - note(info, source): the hub's own Claude runs (hub\\assistant.py, hub\\upgrades.py) hand over every
    rate_limit_info they see, for free;
  - the probe: one tiny headless call (`claude -p --restricted --tools "" ... --model haiku`, the prompt "Reply with
    the single word OK."; about 2 s and $0.0005, verified on asus 2026-12-15) in an empty temp folder, with the claude
    program's own sign-in and nothing else. One at a time, never more often than once a minute, killed after
    usage.probe_timeout_s (60). A failed probe keeps the old reading and records the error text;
  - the scheduler probes when the percentages are older than hub.json usage.probe_every_min (15; 0 = never by
    itself). A test instance never runs the real claude (only a fake named in usage.claude).
A window whose reset time has passed loses its percentage (it is no longer true) until the next reading.

ctx.usage (class Usage): note(info, source), probe(), tick(), view().
Route: GET /api/usage (the reading; ?fresh=1 probes first when the percentages are older than 60 s). Read-only.
`python hubtool.py usage [--fresh] [--json]` prints it; /api/tool/status carries it for `hubtool.py status`.
"""
from __future__ import annotations

import json
import math
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from . import log as _hublog
from . import state as _state

FILE = "claude-usage.json"
DEFAULTS = {
    "probe_every_min": 15,        # the automatic probe: when the percentages are older than this (0 = off)
    "probe_timeout_s": 60,
    "claude": "",                 # path of claude.exe or a .py fake ("" = the winget install / PATH; test: none)
    "model": "haiku",
}
MIN_GAP_S = 60.0                  # never two probes within a minute, whoever asks
FRESH_S = 60.0                    # ?fresh=1 probes only when the percentages are older than this
STALE_S = 3600.0
PROBE_PROMPT = "Reply with the single word OK."
PROBE_FLAGS = ["-p", "--restricted", "--tools", "", "--strict-mcp-config", "--no-session-persistence",
               "--output-format", "stream-json", "--verbose"]
OUT_MAX = 1024 * 1024
NO_WINDOW = 0x08000000
WINDOW_RE = re.compile(r"^[A-Za-z0-9_]{1,40}$")
MODEL_RE = re.compile(r"^[A-Za-z0-9._\[\]-]{1,64}$")
MAX_WINDOWS = 12
LABELS = {"five_hour": "5-hour", "seven_day": "weekly"}
ORDER = ("five_hour", "seven_day")


# ---- the reading (pure functions) ----------------------------------------------------------------------------------

def label(key: str) -> str:
    """five_hour -> "5-hour", seven_day -> "weekly", seven_day_opus -> "weekly (opus)"."""
    if key in LABELS:
        return LABELS[key]
    for base, name in LABELS.items():
        if key.startswith(base + "_"):
            return f"{name} ({key[len(base) + 1:].replace('_', ' ')})"
    return key.replace("_", " ")


def _num(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return None
    return float(v)


def _text(v, n: int = 40) -> str:
    return v[:n] if isinstance(v, str) else ""


def _clean(old) -> dict:
    """A stored reading with only the known fields (a garbled or missing file gives an empty reading)."""
    old = old if isinstance(old, dict) else {}
    wins = {}
    for k, w in (old.get("windows") if isinstance(old.get("windows"), dict) else {}).items():
        if isinstance(k, str) and WINDOW_RE.match(k) and isinstance(w, dict) and len(wins) < MAX_WINDOWS:
            wins[k] = {"pct": _num(w.get("pct")), "resets_at": _num(w.get("resets_at")),
                       "status": _text(w.get("status")), "read_at": _num(w.get("read_at"))}
    return {"schema": 1, "read_at": _num(old.get("read_at")), "source": _text(old.get("source")),
            "seen_at": _num(old.get("seen_at")), "status": _text(old.get("status")),
            "limit_type": _text(old.get("limit_type")),
            "overage": dict(old["overage"]) if isinstance(old.get("overage"), dict) else {},
            "windows": wins, "probe": dict(old["probe"]) if isinstance(old.get("probe"), dict) else {}}


def _expire(w: dict, now: float) -> bool:
    """A window whose reset time has passed: its percentage is not true any more."""
    if w.get("resets_at") is not None and w["resets_at"] <= now:
        w["pct"] = None
        return True
    return False


def _put(wins: dict, key: str, util, resets_at, status: str, now: float) -> bool:
    """One window of an event into the reading. True when it brought a percentage."""
    old = wins.get(key) or {}
    w = {"pct": old.get("pct"), "resets_at": old.get("resets_at"), "status": old.get("status") or "",
         "read_at": old.get("read_at")}
    if util is not None:
        w["pct"], w["read_at"] = round(max(0.0, util) * 100.0, 1), round(now, 3)
    elif resets_at is not None and w["resets_at"] is not None and resets_at > w["resets_at"] + 60:
        w["pct"] = None                 # a later reset time is a new window: the old percentage was the one before
    if resets_at is not None:
        w["resets_at"] = resets_at
    if status:
        w["status"] = status
    wins[key] = w
    return util is not None


def merge(old, info: dict, source: str, now: float) -> dict:
    """The stored reading with one rate_limit_info laid over it. Every window the event names is kept under its own
    key; a window it does not name keeps its percentage unless it has reset since; an event without unifiedWindows
    only updates the status and reset time of its own window (rateLimitType)."""
    r = _clean(old)
    wins = r["windows"]
    for w in wins.values():
        _expire(w, now)
    status, kind = _text(info.get("status")), info.get("rateLimitType")
    kind = kind if isinstance(kind, str) and WINDOW_RE.match(kind) else ""
    got = False
    uw = info.get("unifiedWindows")
    if isinstance(uw, dict):
        for k, v in uw.items():
            if not (isinstance(k, str) and WINDOW_RE.match(k) and isinstance(v, dict)):
                continue
            if k not in wins and len(wins) >= MAX_WINDOWS:
                continue
            got = _put(wins, k, _num(v.get("utilization")), _num(v.get("resetsAt")), _text(v.get("status")), now) or got
    if kind and not (isinstance(uw, dict) and kind in uw) and (kind in wins or len(wins) < MAX_WINDOWS):
        got = _put(wins, kind, _num(info.get("utilization")), _num(info.get("resetsAt")), status, now) or got
    r["seen_at"] = round(now, 3)
    if got:
        r["read_at"], r["source"] = round(now, 3), _text(source, 20)
    if status:
        r["status"] = status
    if kind:
        r["limit_type"] = kind
    if any(k in info for k in ("overageStatus", "isUsingOverage", "overageDisabledReason")):
        r["overage"] = {"status": _text(info.get("overageStatus")), "using": bool(info.get("isUsingOverage")),
                        "disabled_reason": _text(info.get("overageDisabledReason"), 80)}
    return r


def probe_command(prog: list, model: str) -> list:
    return list(prog) + PROBE_FLAGS + ["--model", model if MODEL_RE.match(model or "") else DEFAULTS["model"]]


def probe_env(base=None) -> dict:
    """The environment of the probe: nothing of a surrounding Claude Code session and no ANTHROPIC_* variable, so the
    claude program uses its own sign-in and nothing else."""
    from .doctor import clean_env
    return {k: v for k, v in clean_env(base).items() if not k.upper().startswith("ANTHROPIC")}


# ---- ctx.usage -----------------------------------------------------------------------------------------------------

class Usage:
    def __init__(self, ctx, clock=time.time, runner=None):
        self.ctx = ctx
        self.clock = clock
        self.log = ctx.logger("usage")
        self.file = Path(ctx.paths.state) / FILE
        self.runner = runner or self.run_probe       # () -> {"ok", "error", "seconds", "cost_usd"}
        self._lock = threading.RLock()               # the reading
        self._probe_lock = threading.Lock()          # one probe at a time
        self.data = _clean(_state.read_json(self.file, default=None))
        self._last_probe = float(_num(self.data["probe"].get("at")) or 0.0)

    def cfg(self, key):
        v = self.ctx.conf.get_path(f"usage.{key}", None)
        d = DEFAULTS[key]
        if v is None:
            return d
        if isinstance(d, (int, float)):
            n = _num(v)
            return d if n is None or n < 0 else n
        return v

    # ---- readings ----
    def note(self, info, source: str) -> bool:
        """Keep one rate_limit_info (from the probe or from one of the hub's own Claude runs). Never raises."""
        try:
            if not isinstance(info, dict) or not info:
                return False
            with self._lock:
                self.data = merge(self.data, info, str(source), self.clock())
                _state.write_json_atomic(self.file, self.data)
            return True
        except Exception:
            try:
                self.log.exception("could not keep a usage reading")
            except Exception:
                pass
            return False

    def view(self) -> dict:
        """The reading as the route gives it: the stored fields plus, per window, "label" and "expired", and
        "order", "now", "age_s", "stale", "probe_every_min"."""
        now = self.clock()
        with self._lock:
            d = json.loads(json.dumps(self.data))
        for k, w in d["windows"].items():
            w["expired"] = _expire(w, now)
            w["label"] = label(k)
        d["order"] = [k for k in ORDER if k in d["windows"]] + sorted(k for k in d["windows"] if k not in ORDER)
        d["now"] = round(now, 3)
        d["age_s"] = None if d["read_at"] is None else max(0, round(now - d["read_at"]))
        d["stale"] = d["age_s"] is None or d["age_s"] > STALE_S
        d["probe_every_min"] = self.cfg("probe_every_min")
        return d

    # ---- the probe ----
    def claude_program(self) -> list | None:
        from .doctor import CLAUDE_WINGET
        c = str(self.cfg("claude") or "").strip()
        if not c:
            if self.ctx.test:
                return None                       # test instances never run the real claude unless told to
            found = (CLAUDE_WINGET if Path(CLAUDE_WINGET).is_file() else None) or shutil.which("claude.exe")
            return [found] if found else None
        p = Path(c)
        if not p.is_file():
            return None
        if p.suffix.lower() == ".py":
            return [str(self.ctx.paths.python), str(p)]
        return [str(p)]

    def run_probe(self) -> dict:
        """The tiny call. Every rate_limit_event it prints goes to note(..., "probe")."""
        from .doctor import _Job, kill_tree
        prog = self.claude_program()
        if prog is None:
            return {"ok": False, "error": "Claude Code (claude.exe) was not found on this server"}
        timeout = max(5.0, float(self.cfg("probe_timeout_s")))
        t0 = time.monotonic()
        cwd = tempfile.mkdtemp(prefix="homecloud-usage-")
        job = _Job()
        out, err, timed_out, rc = b"", b"", False, None
        try:
            try:
                p = subprocess.Popen(probe_command(prog, str(self.cfg("model"))), cwd=cwd, env=probe_env(),
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     creationflags=NO_WINDOW)
            except OSError as e:
                return {"ok": False, "error": f"Claude could not be started: {e}"}
            job.assign(p)
            try:
                out, err = p.communicate(PROBE_PROMPT.encode("utf-8"), timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                kill_tree(p, job)
                try:
                    out, err = p.communicate(timeout=15)
                except (subprocess.TimeoutExpired, OSError, ValueError):
                    pass
            rc = p.returncode
        finally:
            job.close()
            shutil.rmtree(cwd, ignore_errors=True)
        res = {"ok": False, "error": "", "seconds": round(time.monotonic() - t0, 1), "cost_usd": None}
        said = ""
        for raw in (out or b"")[:OUT_MAX].splitlines():
            try:
                ev = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            if ev.get("type") == "rate_limit_event" and isinstance(ev.get("rate_limit_info"), dict):
                res["ok"] = self.note(ev["rate_limit_info"], "probe") or res["ok"]
            elif ev.get("type") == "result":
                res["cost_usd"] = _num(ev.get("total_cost_usd"))
                if ev.get("is_error"):
                    said = str(ev.get("result") or "")
        if not res["ok"]:
            if timed_out:
                why = f"the call took longer than {int(timeout)} s and was stopped"
            else:
                lines = [ln for ln in (err or b"").decode("utf-8", "replace").strip().splitlines() if ln.strip()]
                why = said or (lines[-1] if lines else "") or f"the call gave no usage reading (exit code {rc})"
            res["error"] = _hublog.mask(" ".join(why.split()))[:300]
        return res

    def probe(self) -> dict:
        """A fresh reading by one tiny call, unless a call was made in the last minute (then the reading as it is).
        One at a time: a second caller waits for the running call. Returns view()."""
        with self._probe_lock:
            now = self.clock()
            if 0 <= now - self._last_probe < MIN_GAP_S:
                return self.view()
            self._last_probe = now
            try:
                res = self.runner() or {}
            except Exception as e:
                self.log.exception("the usage probe failed")
                res = {"ok": False, "error": f"{type(e).__name__}: {e}"[:300]}
            rec = {"at": round(now, 3), "ok": bool(res.get("ok")), "error": str(res.get("error") or "")[:300],
                   "seconds": _num(res.get("seconds")), "cost_usd": _num(res.get("cost_usd"))}
            with self._lock:
                self.data["probe"] = rec
                try:
                    _state.write_json_atomic(self.file, self.data)
                except OSError as e:
                    self.log.warning("could not save %s: %s", self.file, e)
            if rec["ok"]:
                self.log.info("usage probe: %s", "; ".join(
                    f"{k} {w['pct']:g}%" for k, w in self.data["windows"].items() if w.get("pct") is not None))
            else:
                self.log.warning("usage probe failed: %s", rec["error"])
        return self.view()

    def tick(self) -> None:
        """Scheduler: probe when the percentages (and the last try) are older than usage.probe_every_min."""
        every = float(self.cfg("probe_every_min"))
        if every <= 0 or (self.ctx.test and not str(self.cfg("claude") or "").strip()):
            return
        with self._lock:
            last = max(float(self.data.get("read_at") or 0.0), self._last_probe)
        if self.clock() - last >= max(MIN_GAP_S, every * 60.0):
            self.probe()

    # ---- routes ----
    def register(self, web) -> None:
        @web.route("GET", "/api/usage")
        def get_usage(req):
            if str(req["query"].get("fresh") or "") == "1":
                age = self.view()["age_s"]
                if age is None or age > FRESH_S:
                    self.probe()
            return 200, dict(self.view(), ok=True)


# ---- module contract -----------------------------------------------------------------------------------------------

_current: Usage | None = None


def note(info, source: str) -> bool:
    """For the stream parsers of the hub's own Claude runs: hand a rate_limit_info to the running hub's reading.
    Never raises; does nothing when this module is not started."""
    try:
        u = _current
        return u.note(info, source) if u is not None else False
    except Exception:
        return False


def start(ctx):
    global _current
    u = Usage(ctx)
    ctx.usage = u
    _current = u
    if getattr(ctx, "web", None) is not None:
        u.register(ctx.web)
    ctx.every("claude-usage", 60.0, u.tick, first_delay_s=30.0)
    return u


def stop(ctx):
    global _current
    if _current is not None and _current is getattr(ctx, "usage", None):
        _current = None
