"""Home Cloud dashboard views (U6): /api/overview, /api/sync, /api/versions, /api/engine, /api/activity, ...

Spec 7 (portal overview) + addendum H2 (indicator, devices, storage, chat, doctor blocks) + H11 (progress bars).

Everything the page shows is aggregated here from ctx.st (Syncthing REST), ctx.alarms, ctx.stproc, ctx.apphealth,
ctx.marker, ctx.compress, U5's state files (state\\apps\\<id>.json, state\\deploys.jsonl, _server\\apps\\<id>.json),
U7's state\\devices.json and U11's ctx.agents / ctx.chat / ctx.doctor (looked up lazily, all optional).

The indicator rule (H2) is evaluated every 3 s by a background loop; requests answer from the latest snapshot.
Other modules may call ctx.views.indicator() / ctx.views.overview() and register extra "Needs you" cards with
ctx.views.add_needs_provider(fn) (fn() -> [card]); any started module object with a callable needs_you() is asked too.

Card shape: {"key","kind","title","text","level":"amber|red","actions":[{"label","url":"/api/...","body":{},
"confirm":"text or empty","style":"primary|danger|"}],"link":{"tab","label",...} or None}

H11 progress block (per device, "progress"):
  {"source":"agent|server", "upload_items","upload_bytes","upload_pct","upload_rate_bps","upload_eta_s",
   "download_items","download_bytes","download_pct","download_rate_bps","download_eta_s",
   "upload_batch_pct","download_batch_pct", ...agent extras kept}
  *_pct = byte-weighted over the folders: 100 * (1 - need_bytes / global_bytes), 100 when nothing is needed.
  *_batch_pct = progress of the current batch (since the last time nothing was pending); the page draws its bars
  with it, because a percentage of a whole 50 GB folder sits at 99 % for almost every upload.
Top level "upload_total": {"items","bytes","pct","eta_s","rate_bps","batch_pct","batch_bytes","batch_items",
"devices":[names],"active"}.
Rates (server view): bytes cleared per second over the last 60 s of the current batch (drops only, so files added
meanwhile do not hide progress); fallback = Syncthing connection byte counters; None while estimating.
"""
from __future__ import annotations

import collections
import datetime as _dt
import os
import re
import shutil
import threading
import time
from pathlib import Path

from . import NAME
from . import st as _stmod
from .web import HttpError, json_body

REFRESH_S = 3.0
STALE_S = 10.0
AGENT_ERROR_GRACE_S = 60.0
AGENT_FRESH_S = 45.0              # 3 report periods (H3 reports every 15 s)
CONFLICT_SCAN_S = 300.0
RETIRED_SCAN_S = 600.0
RATE_WINDOW_S = 60.0              # H11: rate over the last 60 s
RATE_MIN_SPAN_S = 2.5             # need at least this much history before giving a rate
SYNC_STATES = {"scanning", "scan-waiting", "sync-waiting", "sync-preparing", "syncing", "cleaning",
               "clean-waiting"}
GB = 1024 ** 3
OK_REASON = re.compile(r"(?i)needs your ok|your ok|approv")
# "Needs you" cards that also reach the PCs (tray amber + notification); see Views.urgent_needs()
URGENT_NEED_KINDS = frozenset({"mass-delete", "massdelete", "approval", "approve", "bootstrap", "unknown-device",
                               "unsure", "global-hold",
                               "receive-only-review"})     # review 2026-12-10 dataloss-3 (hub\agents.py needs_you)
CONFLICT_RE = re.compile(r"\.sync-conflict-\d{8}-\d{6}-[A-Z0-9]{7}", re.I)
PROGRESS_NUM_KEYS = ("upload_items", "upload_bytes", "upload_pct", "upload_rate_bps", "upload_eta_s",
                     "download_items", "download_bytes", "download_pct", "download_rate_bps", "download_eta_s")


# ---- small helpers -------------------------------------------------------------------------------------------------

def fmt_bytes(n) -> str:
    try:
        n = float(n or 0)
    except (TypeError, ValueError):
        return "0 B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(n)} B"
            return f"{n:.0f} {unit}" if n >= 10 else f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n:.1f} TB"


def plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


_FRAC = re.compile(r"(\.\d{6})\d+")


def parse_time(s) -> float:
    """Syncthing ISO time (nanoseconds, offset or Z) -> epoch seconds; 0 for empty/zero/garbled."""
    if not s or not isinstance(s, str):
        return 0.0
    try:
        t = _dt.datetime.fromisoformat(_FRAC.sub(r"\1", s.strip()).replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=_dt.timezone.utc)
        e = t.timestamp()
        return e if e > 86400 else 0.0
    except (ValueError, OverflowError, OSError):
        return 0.0


def short_id(dev: str) -> str:
    return (dev or "").split("-")[0]


def _num(v, default=0):
    try:
        if v is None or isinstance(v, bool):
            return default
        if isinstance(v, float):
            return v if v == v else default          # NaN -> default
        return int(v) if not isinstance(v, str) else (float(v) if "." in v else int(v))
    except (TypeError, ValueError, OverflowError):
        return default


def _opt_num(v):
    """A number or None (bools, strings that are not numbers, NaN -> None)."""
    n = _num(v, None)
    return n


def _call(fn, *args, default=None):
    try:
        return fn(*args)
    except Exception:
        return default


def pct_of(need_bytes, global_bytes, need_items=0) -> float:
    """H11 percentage: 100 * (1 - need_bytes / global_bytes), 100 when nothing is needed, never 100 while items are
    still needed."""
    nb, gb, ni = int(_num(need_bytes)), int(_num(global_bytes)), int(_num(need_items))
    if nb <= 0 and ni <= 0:
        return 100.0
    if gb > 0:
        p = round(max(0.0, min(100.0, 100.0 * (1.0 - nb / gb))), 1)
        return min(p, 99.9)
    return 0.0


def load_devices_json(path) -> dict:
    """U7's state\\devices.json -> {device_id: record}; accepts a list, {id: rec} or {"devices": [...]}."""
    from . import state as _state
    raw = _state.read_json(path, default=None)
    out: dict = {}
    if isinstance(raw, dict) and isinstance(raw.get("devices"), (list, dict)):
        raw = raw["devices"]
    if isinstance(raw, dict):
        for k, v in raw.items():
            if isinstance(v, dict):
                rec = dict(v)
                rec.setdefault("device_id", k)
                out[str(rec.get("device_id") or k)] = rec
    elif isinstance(raw, list):
        for v in raw:
            if isinstance(v, dict) and v.get("device_id"):
                out[str(v["device_id"])] = dict(v)
    return out


# ---- the indicator rule (pure; unit-tested with a table) ----------------------------------------------------------

def evaluate_indicator(facts: dict) -> dict:
    """Addendum H2 rule. facts = {
      "open_questions": int, "needs": [card], "st_enabled": bool, "st_up": bool, "red_alarms": [alarm],
      "folders": [{"id","label","state","need_files","need_bytes","pull_errors","error","paused"}],   (asus folders)
      "devices": [{"name","online": bool, "completion_pct", "need_items", "need_bytes",
                   "agent_state": str|None, "agent_detail": str, "agent_error_for_s": float}],
      "doctor_running": bool}
    -> {"state": "idle|syncing|error|needs_you", "text": str, "detail": str}"""
    oq = int(_num(facts.get("open_questions")))
    needs = list(facts.get("needs") or [])
    if oq > 0 or needs:
        parts = []
        if oq:
            parts.append(plural(oq, "question") + " in the chat")
        if needs:
            parts.append(needs[0].get("title") or "an item needs your choice")
            if len(needs) > 1:
                parts.append(f"{len(needs) - 1} more")
        return {"state": "needs_you", "text": "Home Cloud needs you", "detail": "; ".join(parts)}

    problems = []
    if facts.get("st_enabled", True) and not facts.get("st_up", False):
        problems.append("sync (Syncthing) is not running on the server")
    for a in facts.get("red_alarms") or []:
        problems.append(str(a.get("text") or a.get("key") or "alarm"))
    for f in facts.get("folders") or []:
        if f.get("paused") or f.get("waiting_for"):
            continue                    # waiting_for: the errors only say "the PC with this file is offline"
        name = f.get("label") or f.get("id")
        if _num(f.get("pull_errors")) > 0:
            problems.append(f"folder {name}: {plural(int(_num(f.get('pull_errors'))), 'file')} can't sync")
        elif f.get("error") or f.get("state") == "error":
            problems.append(f"folder {name}: {f.get('error') or 'error'}")
    for d in facts.get("devices") or []:
        if d.get("online") and d.get("agent_state") == "error" \
                and float(_num(d.get("agent_error_for_s"), 0)) > AGENT_ERROR_GRACE_S:
            det = (d.get("agent_detail") or "has a problem").strip()
            problems.append(f"{d.get('name')}: {det}")
    if problems:
        text = "Problem: " + problems[0]
        if facts.get("doctor_running"):
            text += " - Claude is looking into it"
        return {"state": "error", "text": text, "detail": "; ".join(problems[1:4])}

    files = 0
    nbytes = 0
    who: list = []
    for f in facts.get("folders") or []:
        if f.get("paused"):
            continue
        nf, nb = int(_num(f.get("need_files"))), int(_num(f.get("need_bytes")))
        if f.get("state") in SYNC_STATES or nb > 0 or nf > 0:
            files += nf
            nbytes += nb
            if "asus" not in who:
                who.append("asus")
    for d in facts.get("devices") or []:
        if not d.get("online") or d.get("paused") or d.get("agent_state") == "paused":
            continue                    # a PC the owner paused is not "syncing"
        comp = float(_num(d.get("completion_pct"), 100.0))
        if comp < 100 or d.get("agent_state") in ("syncing", "starting"):
            files += int(_num(d.get("need_items")))
            nbytes += int(_num(d.get("need_bytes")))
            if d.get("name") not in who:
                who.append(d.get("name"))
    if who:
        bits = []
        if files:
            bits.append(plural(files, "file"))
        if nbytes:
            bits.append(f"{fmt_bytes(nbytes)} left")
        text = "Syncing" + (" - " + ", ".join(bits) if bits else "") + f" ({', '.join(str(w) for w in who)})"
        return {"state": "syncing", "text": text, "detail": ""}
    waiting: list = []
    for f in facts.get("folders") or []:
        if not f.get("paused"):
            for n in f.get("waiting_for") or []:
                if n not in waiting:
                    waiting.append(n)
    if waiting:
        return {"state": "syncing", "text": f"Waiting for {', '.join(str(w) for w in waiting)} to come online",
                "detail": "some files can only come from that PC"}
    if not facts.get("st_enabled", True):
        return {"state": "idle", "text": "Everything is synced (sync is not set up on this hub)", "detail": ""}
    return {"state": "idle", "text": "Everything is synced", "detail": ""}


def device_dot(online: bool, agent_state, completion_pct, paused: bool = False) -> str:
    """Row dot for a PC: idle (green) / syncing (blue) / error (red) / offline (grey) / needs_you (amber) / paused."""
    if paused:
        return "paused"
    if not online:
        return "offline"
    if agent_state == "error":
        return "error"
    if agent_state == "needs_you":
        return "needs_you"
    if agent_state == "paused":
        return "paused"
    if agent_state in ("syncing", "starting"):
        return "syncing"
    if completion_pct is not None and float(completion_pct) < 100:
        return "syncing"
    return "idle"


# ---- H11: rates, time left and batch progress ---------------------------------------------------------------------

class RateTracker:
    """Per key: the last RATE_WINDOW_S of samples (t, upload need, download need, upload counter, download counter).
    rate = need bytes cleared per second over the window; fallback = connection byte counters (H11)."""

    def __init__(self, window: float = RATE_WINDOW_S, min_span: float = RATE_MIN_SPAN_S):
        self.window = float(window)
        self.min_span = float(min_span)
        self._s: dict = {}

    def add(self, key, t: float, up_need=None, down_need=None, up_ctr=None, down_ctr=None) -> None:
        q = self._s.setdefault(key, collections.deque())
        if q and t < q[-1][0]:
            q.clear()                                   # clock went backwards: start over
        q.append((float(t), up_need, down_need, up_ctr, down_ctr))
        while len(q) > 2 and q[1][0] <= t - self.window:
            q.popleft()
        while len(q) > 400:
            q.popleft()

    def forget(self, keep) -> None:
        for k in [k for k in self._s if k not in keep]:
            self._s.pop(k, None)

    def rate(self, key, direction: str):
        """Bytes per second for "up" or "down"; None while estimating (less than RATE_MIN_SPAN_S of history)."""
        q = self._s.get(key)
        if not q:
            return None
        ni, ci = (1, 3) if direction == "up" else (2, 4)
        pts = [p for p in q if p[ni] is not None]
        if pts and float(pts[-1][ni]) <= 0:
            return 0.0                                  # nothing pending
        # only the current batch: time while nothing was pending is not transfer time
        for i in range(len(pts) - 1, -1, -1):
            if float(pts[i][ni]) <= 0 and i < len(pts) - 1:
                pts = pts[i + 1:]
                break
        if len(pts) < 2:
            return None
        first, last = pts[0], pts[-1]
        span = last[0] - first[0]
        if span < self.min_span:
            return None
        # bytes cleared = the sum of the drops only: files added meanwhile (need going up) do not hide the progress
        cleared = 0.0
        for a, b in zip(pts, pts[1:]):
            drop = float(a[ni]) - float(b[ni])
            if drop > 0:
                cleared += drop
        if cleared > 0:
            return cleared / span
        if float(last[ni] or 0) > 0 and first[ci] is not None and last[ci] is not None:
            moved = float(last[ci]) - float(first[ci])
            if moved > 0:
                return moved / span
        return 0.0


def eta_of(need_bytes, rate):
    """Seconds left, or None when the rate is 0 or unknown ("estimating...")."""
    if rate is None or rate <= 0:
        return None
    nb = float(_num(need_bytes))
    return int(round(nb / rate)) if nb > 0 else 0


class BatchTracker:
    """Progress of the current batch: total = what was pending when it started + everything added since; reset when
    nothing is pending any more."""

    def __init__(self):
        self._d: dict = {}

    def update(self, key, need_bytes, need_items) -> dict:
        nb, ni = max(0, int(_num(need_bytes))), max(0, int(_num(need_items)))
        if nb <= 0 and ni <= 0:
            self._d.pop(key, None)
            return {"pct": 100.0, "bytes": 0, "items": 0}
        rec = self._d.get(key)
        if rec is None:
            rec = {"bytes": nb, "items": ni, "pb": nb, "pi": ni}
        else:
            if nb > rec["pb"]:
                rec["bytes"] += nb - rec["pb"]
            if ni > rec["pi"]:
                rec["items"] += ni - rec["pi"]
            rec["pb"], rec["pi"] = nb, ni
        self._d[key] = rec
        tb, ti = max(rec["bytes"], nb), max(rec["items"], ni)
        if tb > 0:
            pct = 100.0 * (1.0 - nb / tb)
        else:
            pct = 100.0 * (1.0 - ni / ti) if ti else 100.0
        return {"pct": round(max(0.0, min(99.9, pct)), 1), "bytes": tb, "items": ti}

    def forget(self, keep) -> None:
        for k in [k for k in self._d if k not in keep]:
            self._d.pop(k, None)


def clean_agent_progress(p) -> dict | None:
    """The agent's H11 "progress" block, kept as-is except: only scalar values; the known numeric fields become a
    number or None."""
    if not isinstance(p, dict):
        return None
    out = {}
    for k, v in list(p.items())[:60]:
        if not isinstance(k, str) or len(k) > 60:
            continue
        if isinstance(v, str):
            out[k] = v[:200]
        elif v is None or isinstance(v, (bool, int, float)):
            out[k] = v
    for k in PROGRESS_NUM_KEYS:
        out[k] = _opt_num(out.get(k))
    return out


def agent_folder_progress(af: dict) -> tuple:
    """(upload, download) blocks of one folder of an agent report (H11); older agents without them get blocks
    derived from server_completion / need_files / need_bytes."""
    up = af.get("upload") if isinstance(af.get("upload"), dict) else None
    down = af.get("download") if isinstance(af.get("download"), dict) else None
    if up is not None:
        up = {"need_items": _opt_num(up.get("need_items")), "need_bytes": _opt_num(up.get("need_bytes")),
              "need_deletes": _opt_num(up.get("need_deletes")), "pct": _opt_num(up.get("pct"))}
    else:
        sc = _opt_num(af.get("server_completion"))
        up = {"need_items": None, "need_bytes": None, "need_deletes": None, "pct": sc}
    if down is not None:
        down = {"need_items": _opt_num(down.get("need_items")), "need_bytes": _opt_num(down.get("need_bytes")),
                "pct": _opt_num(down.get("pct"))}
    else:
        down = {"need_items": _opt_num(af.get("need_files")), "need_bytes": _opt_num(af.get("need_bytes")),
                "pct": None}
    return up, down


def server_view_progress(dev: str, connected: bool, shared: list, completions: dict, attributed: set) -> dict:
    """H11 fallback for a PC without a fresh agent report, from asus's own view.
    shared = the asus folder records shared with this PC; completions = {fid: /rest/db/completion?device=<pc>};
    attributed = ids of the folders whose asus need is counted as this PC's upload.
    Upload = what asus still needs (asus /rest/db/status) in the attributed folders; download = what the PC still
    needs. Returns (progress block without rates, per-folder {fid: (upload, download)})."""
    up_items = up_bytes = up_del = up_global = 0
    dn_items = dn_bytes = dn_global = 0
    per = {}
    up_known = False
    for f in shared:
        fid = f["id"]
        if fid in attributed and f.get("state") != "unknown":
            ui, ub, ud = int(_num(f.get("need_files"))), int(_num(f.get("need_bytes"))), int(_num(f.get("need_deletes")))
            ug = int(_num(f.get("global_bytes")))
            up = {"need_items": ui + ud, "need_bytes": ub, "need_deletes": ud, "pct": pct_of(ub, ug, ui + ud)}
            up_items += ui + ud
            up_bytes += ub
            up_del += ud
            up_global += ug
            up_known = True
        else:
            up = {"need_items": None, "need_bytes": None, "need_deletes": None, "pct": None}
        c = completions.get(fid)
        if isinstance(c, dict) and str(c.get("remoteState") or "valid") not in ("notSharing",):
            di = int(_num(c.get("needItems"))) + int(_num(c.get("needDeletes")))
            db_ = int(_num(c.get("needBytes")))
            dg = int(_num(c.get("globalBytes")))
            cp = _opt_num(c.get("completion"))
            dpct = pct_of(db_, dg, di) if dg > 0 or (db_ == 0 and di == 0) else (round(float(cp), 1) if cp is not None
                                                                                 else None)
            down = {"need_items": di, "need_bytes": db_, "pct": dpct}
            dn_items += di
            dn_bytes += db_
            dn_global += dg
        else:
            down = {"need_items": None, "need_bytes": None, "pct": None}
        per[fid] = (up, down)
    prog = {"source": "server", "connected": bool(connected),
            "upload_items": up_items if up_known else None, "upload_bytes": up_bytes if up_known else None,
            "upload_deletes": up_del if up_known else None,
            "upload_pct": pct_of(up_bytes, up_global, up_items) if up_known else None,
            "download_items": dn_items, "download_bytes": dn_bytes,
            "download_pct": pct_of(dn_bytes, dn_global, dn_items),
            "_upload_global": up_global}
    return prog, per


def upload_total(devices: list) -> dict:
    """H11 top-level total over all PCs: items, bytes, byte-weighted pct, time left (the slowest PC; None while any
    uploading PC is still estimating), summed rate. A folder whose upload is already counted from an agent report is
    not counted again from the server view of another PC."""
    items = nbytes = glob = 0
    rate_sum = 0.0
    any_rate = False
    etas = []
    names = []
    offline = []
    agent_folders = set()
    for d in devices:
        p = d.get("progress") or {}
        if d.get("is_server") or p.get("source") != "agent":
            continue
        for f in d.get("folders") or []:
            u = f.get("upload") or {}
            if u.get("need_bytes") is not None or u.get("need_items") is not None:
                agent_folders.add(f.get("id"))
    seen_server_folders = set()
    for d in devices:
        if d.get("is_server"):
            continue
        p = d.get("progress") or {}
        ub, ui = p.get("upload_bytes"), p.get("upload_items")
        if ub is None and ui is None:
            continue
        shared_upload = False             # server view: this PC's need was already counted for another PC
        if p.get("source") == "server":
            ub = ui = 0
            g = 0
            for f in d.get("folders") or []:
                u = f.get("upload") or {}
                fid = f.get("id")
                if u.get("need_bytes") is None or fid in agent_folders:
                    continue
                fb, fi = int(_num(u.get("need_bytes"))), int(_num(u.get("need_items")))
                if fid in seen_server_folders:
                    shared_upload = shared_upload or fb > 0 or fi > 0
                    continue
                seen_server_folders.add(fid)
                ub += fb
                ui += fi
                g += int(_num(f.get("_global_bytes")))
        else:
            ub, ui = int(_num(ub)), int(_num(ui))
            pc = _opt_num(p.get("upload_pct"))
            if ub > 0 and pc is not None and pc < 100:
                g = int(ub * 100.0 / max(0.1, 100.0 - float(pc)))
            else:
                g = ub
        if ub <= 0 and ui <= 0:
            if shared_upload:
                names.append(d.get("name"))   # may be the one sending it: named, not counted twice
            continue
        items += ui
        nbytes += ub
        glob += max(g, ub)
        names.append(d.get("name"))
        if d.get("online") is False:
            offline.append(d.get("name"))
        r = _opt_num(p.get("upload_rate_bps"))
        if r is not None:
            any_rate = True
            rate_sum += float(r)
        e = _opt_num(p.get("upload_eta_s"))
        etas.append(e if (e is not None and ub > 0) else (0 if ub <= 0 else None))
    active = nbytes > 0 or items > 0
    eta = None
    if active and etas and all(e is not None for e in etas):
        eta = int(max(etas))
    # every PC that still has to send something is offline: the total waits for them (no "estimating" forever)
    waiting = offline if active and offline and len(offline) == len(names) else []
    return {"items": items, "bytes": nbytes, "pct": pct_of(nbytes, glob, items), "eta_s": eta,
            "rate_bps": int(rate_sum) if any_rate else None, "devices": names, "active": active,
            "waiting_for": waiting}


# ---- the views object ----------------------------------------------------------------------------------------------

class Views:
    def __init__(self, ctx, clock=time.time):
        self.ctx = ctx
        self.clock = clock
        self.log = ctx.logger("views")
        self._lock = threading.Lock()          # one refresh at a time
        self._snap: dict | None = None
        self._snap_at = 0.0
        self._ind = {"state": None, "since": 0}
        self._agent_err: dict = {}
        self._providers: list = []
        self._conflicts: dict = {"at": 0.0, "counts": {}}
        self._retired: dict = {"at": 0.0, "items": []}
        self._st_version = ""
        self._offline_file = ctx.paths.state / "views.json"
        self.rates = RateTracker()
        self.batches = BatchTracker()

    # -- public --
    def add_needs_provider(self, fn) -> None:
        self._providers.append(fn)

    def overview(self, max_age: float = REFRESH_S) -> dict:
        snap, at = self._snap, self._snap_at
        if snap is None or self.clock() - at > max_age:
            if self._lock.acquire(timeout=0 if snap is not None and self.clock() - at < STALE_S else 30):
                try:
                    if self._snap is None or self.clock() - self._snap_at > max_age:
                        self._refresh_locked()
                finally:
                    self._lock.release()
            snap = self._snap
        return snap or {}

    def indicator(self) -> dict:
        return dict(self.overview().get("indicator") or {})

    def urgent_needs(self) -> list:
        """The "Needs you" decisions the PCs must hear about (tray amber + a notification): [{"key","title","text"}],
        one per decision (the dashboard may show a deploy card and a hub card for the same thing). From the last
        refresh (every 3 s): never blocks an agent report. Standing preferences (RT automatic updates, suggested
        manifests) and notes (conflict copies, secret holds) only show on the dashboard."""
        snap = self._snap or {}
        out, seen = [], set()
        for c in snap.get("needs_you") or []:
            if not isinstance(c, dict) or c.get("kind") not in URGENT_NEED_KINDS:
                continue
            key = str(c.get("key") or "")
            if key.startswith("alarm-"):
                key = key[6:]
            if key.startswith("ok-"):
                key = "approve-" + key[3:]
            if not key or key in seen:
                continue
            seen.add(key)
            out.append({"key": key, "title": str(c.get("title") or c.get("text") or "A decision is waiting")[:200],
                        "text": str(c.get("text") or "")[:300]})
        return out

    def refresh(self) -> dict:
        with self._lock:
            return self._refresh_locked()

    # -- collection --
    def _refresh_locked(self) -> dict:
        now = self.clock()
        snap = self._collect(now)
        self._snap = snap
        self._snap_at = now
        return snap

    def _syncthing(self, now: float) -> dict:
        ctx = self.ctx
        st = ctx.st
        enabled = bool(getattr(st, "enabled", True))
        up = bool(enabled and _call(st.health, default=False))
        kst = (_call(ctx.stproc.status, default={}) or {}) if getattr(ctx, "stproc", None) else {}
        if up and not self._st_version:
            v = _call(st.version, default={}) or {}
            self._st_version = str(v.get("version") or "")
        if not up:
            self._st_version = ""
        my_id = ""
        if up:
            my_id = (_call(st.status, default={}) or {}).get("myID") or ""
        return {"enabled": enabled, "up": up, "version": self._st_version,
                "device_id": my_id or kst.get("device_id") or "",
                "down_since": kst.get("down_since"), "starts": kst.get("starts"),
                "last_error": str(kst.get("last_error") or "")[:300], "foreign": str(kst.get("foreign") or "")[:300],
                "blocked": bool(getattr(st, "blocked", ""))}

    def _folders(self, up: bool) -> list:
        st = self.ctx.st
        out = []
        if not up:
            return out
        cfg = _call(st.folders, default=[]) or []
        for f in cfg:
            fid = f.get("id")
            if not fid:
                continue
            ds = _call(st.db_status, fid, default=None)
            errs = (_call(st.folder_errors, fid, default={}) or {}).get("errors") or []
            rec = {"id": fid, "label": f.get("label") or fid, "path": f.get("path") or "", "type": f.get("type") or "",
                   "paused": bool(f.get("paused")),
                   "devices": [d.get("deviceID") for d in (f.get("devices") or []) if d.get("deviceID")]}
            if not isinstance(ds, dict):
                rec.update(state="unknown", need_files=0, need_bytes=0, need_deletes=0, pull_errors=0,
                           error="status not available", global_files=0, global_bytes=0, completion_pct=None)
            else:
                gb, nb = int(_num(ds.get("globalBytes"))), int(_num(ds.get("needBytes")))
                nf, nd = int(_num(ds.get("needFiles"))), int(_num(ds.get("needDeletes")))
                state = "paused" if rec["paused"] else str(ds.get("state") or "unknown")
                rec.update(state=state, need_files=nf, need_bytes=nb, need_deletes=nd,
                           pull_errors=int(_num(ds.get("pullErrors"))),
                           error=str(ds.get("error") or "")[:300], global_files=int(_num(ds.get("globalFiles"))),
                           global_bytes=gb, completion_pct=pct_of(nb, gb, nf + nd))
            rec["errors"] = [{"path": str(e.get("path", ""))[:300], "error": str(e.get("error", ""))[:300]}
                             for e in errs[:5] if isinstance(e, dict)]
            rec["error_count"] = len(errs)
            if errs and not rec["pull_errors"]:
                rec["pull_errors"] = len(errs)
            # every error says "the PC with this file is offline": _devices() turns this into waiting_for
            rec["waiting_only"] = not rec.get("error") and _stmod.only_waiting_errors(errs)
            rec["waiting_for"] = []
            rec["conflicts"] = self._conflicts["counts"].get(fid, 0)
            out.append(rec)
        return out

    def _scan_conflicts(self, folders: list, now: float) -> None:
        if self._conflicts["at"] and now - self._conflicts["at"] < CONFLICT_SCAN_S:
            return
        self._conflicts["at"] = now
        counts = {}
        for f in folders:
            p = f.get("path")
            if not p:
                continue
            counts[f["id"]] = count_conflicts(p)
        self._conflicts["counts"] = counts
        for f in folders:
            f["conflicts"] = counts.get(f["id"], 0)

    def _agents(self) -> dict:
        agents = getattr(self.ctx, "agents", None)
        out = {}
        if agents is None:
            return out
        for a in _call(agents.list, default=[]) or []:
            if isinstance(a, dict) and a.get("device_id"):
                out[str(a["device_id"])] = a
        return out

    def _with_rates(self, key, prog: dict, now: float, up_ctr=None, down_ctr=None) -> dict:
        """Server-view progress: add rates / time left from the hub's own history, and batch progress."""
        self.rates.add(key, now, prog.get("upload_bytes"), prog.get("download_bytes"), up_ctr, down_ctr)
        ur, dr = self.rates.rate(key, "up"), self.rates.rate(key, "down")
        if prog.get("upload_bytes") is None:
            ur = None
        prog["upload_rate_bps"] = int(ur) if ur is not None else None
        prog["download_rate_bps"] = int(dr) if dr is not None else None
        prog["upload_eta_s"] = eta_of(prog.get("upload_bytes"), ur) if prog.get("upload_bytes") is not None else None
        prog["download_eta_s"] = eta_of(prog.get("download_bytes"), dr)
        return prog

    def _with_batches(self, key, prog: dict) -> dict:
        if prog.get("upload_bytes") is not None or prog.get("upload_items") is not None:
            b = self.batches.update((key, "up"), prog.get("upload_bytes"), prog.get("upload_items"))
            prog["upload_batch_pct"], prog["upload_batch_bytes"] = b["pct"], b["bytes"]
        else:
            prog["upload_batch_pct"], prog["upload_batch_bytes"] = None, None
        b = self.batches.update((key, "down"), prog.get("download_bytes"), prog.get("download_items"))
        prog["download_batch_pct"], prog["download_batch_bytes"] = b["pct"], b["bytes"]
        return prog

    def _devices(self, sy: dict, folders: list, now: float) -> list:
        ctx = self.ctx
        st = ctx.st
        up = sy["up"]
        my_id = sy["device_id"]
        known = load_devices_json(ctx.paths.devices_json)
        agents = self._agents()
        cfg_devs = (_call(st.devices, default=[]) or []) if up else []
        cdata = (_call(st.connections, default={}) or {}) if up else {}
        conns = cdata.get("connections") or {}
        ctotal = cdata.get("total") or {}
        stats = {}
        if up:
            s = _call(st.get, "/rest/stats/device", default=None)
            if isinstance(s, dict):
                stats = s
        names = {d.get("deviceID"): d for d in cfg_devs if d.get("deviceID")}
        ids = [i for i in names if i != my_id]
        for i in list(known) + list(agents):
            if i not in ids and i != my_id:
                ids.append(i)

        # a folder whose only errors are "no connected device has the required version" while a PC that shares it is
        # offline is WAITING for that PC (it clears when the PC comes back), not broken
        for f in folders:
            f["waiting_for"] = []
            if f.get("waiting_only") and not f.get("paused"):
                for dev in _stmod.offline_sharers({"devices": [{"deviceID": x} for x in f.get("devices") or []]},
                                                  {"connections": conns}, my_id):
                    f["waiting_for"].append((names.get(dev) or {}).get("name") or (known.get(dev) or {}).get("name")
                                            or (agents.get(dev) or {}).get("name") or short_id(dev))

        # which PCs share each asus folder, and which of them are connected (for the H11 upload attribution)
        def connected_of(dev):
            return bool((conns.get(dev) or {}).get("connected"))

        attributed: dict = {}
        for f in folders:
            sharers = [d for d in (f.get("devices") or []) if d != my_id]
            on = [d for d in sharers if connected_of(d)]
            for d in (on or sharers):
                attributed.setdefault(d, set()).add(f["id"])

        out = []
        pc_rows = []
        for dev in ids:
            cfg = names.get(dev) or {}
            rec = known.get(dev) or {}
            ag = agents.get(dev)
            conn = conns.get(dev) or {}
            connected = bool(conn.get("connected"))
            name = cfg.get("name") or rec.get("name") or (ag or {}).get("name") or short_id(dev)
            age = None
            if ag is not None:
                age = _opt_num(ag.get("report_age_s"))
                if age is None and _opt_num(ag.get("at")):
                    age = max(0, now - float(_num(ag.get("at"))))
            fresh = age is not None and age <= AGENT_FRESH_S
            online = connected or fresh
            if connected:
                last_seen = now
            else:
                last_seen = max(parse_time((stats.get(dev) or {}).get("lastSeen")),
                                float(_num((ag or {}).get("last_report_at"), 0) or 0),
                                (now - age) if age is not None else 0)
            shared = [f for f in folders if dev in (f.get("devices") or [])]
            completions = {}
            dfolders = []
            tot_need = tot_items = 0
            comps = []
            gbytes = 0
            for f in shared:
                c = (_call(st.completion, f["id"], dev, default=None) or {}) if up else {}
                completions[f["id"]] = c if c else None
                cp = _opt_num(c.get("completion")) if c else None
                nb = int(_num(c.get("needBytes"))) if c else 0
                ni = int(_num(c.get("needItems"))) + int(_num(c.get("needDeletes"))) if c else 0
                gbytes += int(_num(c.get("globalBytes"))) if c else 0
                tot_need += nb
                tot_items += ni
                if cp is not None:
                    comps.append(float(cp))
                dfolders.append({"id": f["id"], "label": f.get("label") or f["id"],
                                 "state": (f.get("state") if connected else "offline"),
                                 "completion_pct": round(float(cp), 1) if cp is not None else None,
                                 "need_bytes": nb, "_global_bytes": int(_num(f.get("global_bytes")))})
            if comps:
                if gbytes > 0 and tot_need:
                    completion = min(pct_of(tot_need, gbytes, tot_items), min(comps))
                else:
                    completion = round(min(comps), 1)
            else:
                completion = None

            # H11 progress: the agent's own block when fresh, else asus's view
            agent_prog = clean_agent_progress((ag or {}).get("progress")) if fresh else None
            if agent_prog is not None:
                prog = dict(agent_prog)
                prog["source"] = "agent"
                prog["connected"] = connected
                af = {x.get("id"): x for x in ((ag or {}).get("folders") or []) if isinstance(x, dict)}
                for df in dfolders:
                    a = af.get(df["id"])
                    if a:
                        df["upload"], df["download"] = agent_folder_progress(a)
                    else:
                        df["upload"] = {"need_items": None, "need_bytes": None, "need_deletes": None, "pct": None}
                        df["download"] = {"need_items": None, "need_bytes": None, "pct": None}
                for fid, a in af.items():          # folders the agent has but asus does not list as shared
                    if fid and fid not in {x["id"] for x in dfolders}:
                        u, dn = agent_folder_progress(a)
                        dfolders.append({"id": fid, "label": str(fid), "state": str(a.get("state") or ""),
                                         "completion_pct": None, "need_bytes": 0, "upload": u, "download": dn,
                                         "_global_bytes": 0})
            else:
                prog, per = server_view_progress(dev, connected, shared, completions, attributed.get(dev, set()))
                for df in dfolders:
                    df["upload"], df["download"] = per.get(df["id"], (None, None))
                prog = self._with_rates(dev, prog, now, _opt_num(conn.get("inBytesTotal")),
                                        _opt_num(conn.get("outBytesTotal")))
                prog.pop("_upload_global", None)
            prog = self._with_batches(dev, prog)
            prog["fresh_agent"] = bool(fresh)

            agent_block = None
            a_state = None
            err_for = 0.0
            if ag is not None:
                a_state = str(ag.get("state") or "") or None
                agent_block = {"state": a_state, "detail": str(ag.get("detail") or "")[:300],
                               "version": str(ag.get("agent_version") or ag.get("version") or ""),
                               "report_age_s": int(age) if age is not None else None,
                               "since": ag.get("since"),
                               "errors": [str(e)[:300] for e in (ag.get("errors") or [])[:10]],
                               "disk_free_gb": ag.get("disk_free_gb") if isinstance(ag.get("disk_free_gb"), dict) else {},
                               "syncthing": ag.get("syncthing") if isinstance(ag.get("syncthing"), dict) else {},
                               "computer": str(ag.get("computer") or "")}
                if a_state == "error":
                    first = self._agent_err.setdefault(dev, now)
                    since = float(_num(ag.get("since"), 0))
                    start = min(first, since) if 0 < since <= now else first
                    err_for = now - start
                else:
                    self._agent_err.pop(dev, None)
            else:
                self._agent_err.pop(dev, None)
            paused = bool(conn.get("paused")) or bool(cfg.get("paused"))
            dot = device_dot(online, a_state if fresh else None, completion, paused)
            if dot == "offline":
                detail = "Offline" + (f" - last seen {_ago(now, last_seen)}" if last_seen else "")
            elif agent_block and fresh and agent_block["detail"]:
                detail = agent_block["detail"]
            elif dot == "syncing":
                detail = f"Syncing - {plural(tot_items, 'file')}, {fmt_bytes(tot_need)} left"
            elif dot == "paused":
                detail = "Paused"
            else:
                detail = "All synced" if completion is not None else ("Connected" if connected else "Online")
            row = {"name": name, "computer": str(rec.get("computer") or (agent_block or {}).get("computer") or ""),
                   "device_id": dev, "is_server": False, "connected": connected, "online": online,
                   "last_seen": int(last_seen) if last_seen else None, "state": dot, "detail": detail,
                   "agent": agent_block, "completion_pct": completion, "need_bytes": tot_need,
                   "need_items": tot_items, "folders": dfolders, "progress": prog,
                   "paired_at": rec.get("paired_at"), "seed": rec.get("seed"),
                   "address": str(conn.get("address") or ""),
                   "in_bytes": int(_num(conn.get("inBytesTotal"))), "out_bytes": int(_num(conn.get("outBytesTotal"))),
                   "client_version": str(conn.get("clientVersion") or ""),
                   "agent_error_for_s": round(err_for, 1), "known": dev in known or dev in names}
            pc_rows.append(row)

        # asus itself (first row); its bars: receiving = asus's own need, sending = what connected PCs still need
        asus_name = (names.get(my_id) or {}).get("name") or "asus"
        live = [f for f in folders if not f.get("paused")]
        waiting_names = []
        for f in live:
            for n in f.get("waiting_for") or []:
                if n not in waiting_names:
                    waiting_names.append(n)
        asus_need = sum(int(_num(f.get("need_bytes"))) for f in live)
        asus_items = sum(int(_num(f.get("need_files"))) + int(_num(f.get("need_deletes"))) for f in live)
        asus_global = sum(int(_num(f.get("global_bytes"))) for f in live)
        asus_comp = min([f["completion_pct"] for f in folders if f.get("completion_pct") is not None] or [100.0])
        if not sy["enabled"]:
            a_state, a_detail = "idle", "Sync is not set up on this hub"
        elif not up:
            a_state, a_detail = "error", "Syncthing is not running"
        elif any((f.get("pull_errors") or f.get("error") or f.get("state") == "error") and not f.get("waiting_for")
                 for f in live):
            a_state, a_detail = "error", "A folder has errors"
        elif waiting_names:
            a_state, a_detail = "syncing", f"Waiting for {', '.join(waiting_names)} to come online"
        elif any(f.get("state") in SYNC_STATES or f.get("need_bytes") or f.get("need_files") for f in live):
            a_state = "syncing"
            a_detail = f"Syncing - {plural(asus_items, 'file')}, {fmt_bytes(asus_need)} left"
        else:
            a_state, a_detail = "idle", "All synced"
        send_bytes = sum(int(_num((r.get("progress") or {}).get("download_bytes"))) for r in pc_rows if r["connected"])
        send_items = sum(int(_num((r.get("progress") or {}).get("download_items"))) for r in pc_rows if r["connected"])
        aprog = {"source": "server", "connected": up,
                 "upload_items": send_items, "upload_bytes": send_bytes, "upload_pct": None,
                 "download_items": asus_items, "download_bytes": asus_need,
                 "download_pct": pct_of(asus_need, asus_global, asus_items)}
        aprog = self._with_rates("__asus__", aprog, now, _opt_num(ctotal.get("outBytesTotal")),
                                 _opt_num(ctotal.get("inBytesTotal")))
        aprog = self._with_batches("__asus__", aprog)
        out.append({"name": asus_name, "computer": os.environ.get("COMPUTERNAME", "") if not ctx.test else "",
                    "device_id": my_id, "is_server": True, "connected": up, "online": True, "last_seen": int(now),
                    "state": a_state, "detail": a_detail,
                    "agent": {"state": a_state, "detail": a_detail, "version": ctx.version, "report_age_s": 0},
                    "completion_pct": asus_comp, "need_bytes": asus_need, "need_items": asus_items,
                    "folders": [{"id": f["id"], "label": f.get("label") or f["id"], "state": f["state"],
                                 "completion_pct": f.get("completion_pct"), "need_bytes": f.get("need_bytes", 0),
                                 "upload": None,
                                 "download": {"need_items": int(_num(f.get("need_files"))) +
                                              int(_num(f.get("need_deletes"))),
                                              "need_bytes": int(_num(f.get("need_bytes"))),
                                              "pct": f.get("completion_pct")}} for f in folders],
                    "progress": aprog, "syncthing_version": sy["version"]})
        out.extend(pc_rows)
        keep = set(ids) | {"__asus__"}
        self.rates.forget(keep)
        self.batches.forget({(k, d) for k in keep for d in ("up", "down")} | {("__total__", "up")})
        return out

    def _pending(self, up: bool) -> list:
        if not up:
            return []
        raw = _call(self.ctx.st.pending_devices, default={}) or {}
        out = []
        if isinstance(raw, dict):
            for dev, v in raw.items():
                v = v if isinstance(v, dict) else {}
                out.append({"device_id": dev, "name": str(v.get("name") or "")[:100],
                            "address": str(v.get("address") or "")[:100], "time": parse_time(v.get("time"))})
        return out

    # -- apps (spec 4.2/4.8 records; U5 owns them, read-only here) --
    def apps(self) -> list:
        ctx = self.ctx
        legacy = ctx.conf.get("legacy") or {}
        health = ((_call(ctx.apphealth.status, default={}) or {}).get("apps", {})
                  if getattr(ctx, "apphealth", None) else {})
        out: dict = {}
        for aid, L in legacy.items():
            if isinstance(L, dict):
                out[aid] = {"id": aid, "name": L.get("name") or aid, "kind": "legacy", "port": L.get("port"),
                            "mode": L.get("deploy"), "trades": bool(L.get("trades")), "state": "", "reason": "",
                            "held": False, "release": "", "protected": bool(L.get("protected", True))}
        rt = out.get("reverse-trading")
        if rt is not None and rt.get("mode") == "ask" and ctx.conf.get("rt_auto_approved") is True:
            rt["mode"] = "auto"                   # spec 4.2: RT moves from ask to auto once the owner approved (L9)
        st_dir = ctx.paths.apps_state
        if st_dir.is_dir():
            for p in sorted(st_dir.glob("*.json")):
                rec = ctx.state.read_json(p, default=None)
                if not isinstance(rec, dict):
                    continue
                aid = str(rec.get("id") or p.stem)
                a = out.setdefault(aid, {"id": aid, "name": aid, "kind": "new", "trades": False})
                for k in ("name", "kind", "port", "mode", "state", "reason", "release", "held", "missing_since",
                          "bootstrap", "trades"):
                    if k in rec and rec[k] is not None:
                        a[k] = rec[k]
                if not isinstance(a.get("held"), bool):
                    a["held"] = bool(a.get("held"))
        srv = ctx.paths.server_dir / "apps"
        if srv.is_dir():
            for aid, a in out.items():
                rec = ctx.state.read_json(srv / f"{aid}.json", default=None)
                if isinstance(rec, dict):
                    if rec.get("last_deploy") and isinstance(rec["last_deploy"], dict):
                        a["last_deploy"] = rec["last_deploy"]
                    if not a.get("state") and rec.get("state"):
                        a["state"], a["reason"] = rec.get("state"), rec.get("reason") or ""
                    if rec.get("at"):
                        a["status_at"] = str(rec.get("at"))[:40]
        for aid, a in out.items():
            h = health.get(aid)
            if isinstance(h, dict):
                a["health"] = {"ok": h.get("ok"), "engine": h.get("engine"), "checked_at": h.get("checked_at"),
                               "down_since": h.get("down_since"), "error": str(h.get("error") or "")[:200]}
                if not a.get("state"):
                    a["state"] = "live" if h.get("ok") else ("down" if h.get("checked_at") else "")
            port = a.get("port") if isinstance(a.get("port"), int) else None
            a["port"] = port
            a["tailnet_port"] = 80 if port == 8770 else port
        return sorted(out.values(), key=lambda a: (a.get("kind") != "legacy", str(a.get("name")).lower()))

    # -- needs you (spec 7) --
    def needs(self, apps: list, pending: list, folders: list) -> list:
        ctx = self.ctx
        cards = []
        for a in apps:
            aid, name = a["id"], a.get("name") or a["id"]
            state, reason = str(a.get("state") or ""), str(a.get("reason") or "")
            base = f"/api/apps/{aid}"
            if state == "needs_choice":
                cards.append(card(f"bootstrap-{aid}", "bootstrap", f"{name}: which copy is newer?",
                                  reason or "The copy on your PC and the copy running on the server differ. "
                                            "Choose once which one is newer.",
                                  [action("PC copy is newer", base + "/bootstrap", {"choice": "pc"},
                                          f"Use the PC copy of {name}? It goes through all the deploy checks first."),
                                   action("Server copy is newer", base + "/bootstrap", {"choice": "server"},
                                          f"Keep the server copy of {name} and send it to your PCs?")]))
            elif state == "needs_manifest":
                cards.append(card(f"manifest-{aid}", "manifest", f"{name} has no server-app.json",
                                  reason or "A suggested manifest is ready.",
                                  [action("Use suggested manifest", base + "/use-suggested", {}, "")]))
            elif re.search(r"(?i)secret", reason):
                cards.append(card(f"secret-{aid}", "secret", f"{name}: a file was held by the secret scan", reason, []))
            elif re.search(r"(?i)stale hold|\.deploy-hold", reason):
                cards.append(card(f"hold-{aid}", "hold", f"{name}: deploys are held by .deploy-hold", reason, []))
            elif OK_REASON.search(reason):
                cards.append(card(f"ok-{aid}", "approval", f"{name} needs your OK", reason,
                                  [action("Deploy now", base + "/deploy", {"approve": True},
                                          f"Deploy the new version of {name} now?")]))
        for p in pending:
            label = p.get("name") or short_id(p["device_id"])
            cards.append(card(f"pending-{p['device_id']}", "unknown-device",
                              f"Unknown computer \"{label}\" tried to connect",
                              f"Device {p['device_id']} ({p.get('address') or 'unknown address'}). It is not accepted. "
                              "Add computers only with [Add a computer].",
                              [action("Ignore", "/api/pending/ignore", {"device_id": p["device_id"]}, "")]))
        for al in ctx.alarms.list():
            key = str(al.get("key") or "")
            if key.startswith("massdelete"):
                folder = key.split("-", 1)[1] if "-" in key else ""
                cards.append(card(f"alarm-{key}", "mass-delete", "Many files were deleted on a PC",
                                  str(al.get("text") or ""),
                                  [action("Restore all", "/api/massdelete/restore", {"folder": folder},
                                          "Restore every deleted file from the server's old versions?", "primary"),
                                   action("That was intended", "/api/massdelete/accept", {"folder": folder},
                                          "Keep the deletions and let them sync everywhere?", "danger")], level="red"))
            elif key.startswith("unsure-"):
                cards.append(card(f"alarm-{key}", "unsure", "Unsure order - please check the app",
                                  str(al.get("text") or ""), [], level="red"))
        for f in folders:
            if f.get("conflicts"):
                n = int(f["conflicts"])
                cards.append(card(f"conflicts-{f['id']}", "conflicts",
                                  f"{n} conflict {'copy' if n == 1 else 'copies'} in {f.get('label')}",
                                  "Two computers changed the same file. Open the folder, keep the right version and "
                                  "delete the .sync-conflict copy.",
                                  [], link={"tab": "files", "root": "apps" if f["id"] == "apps" else "files",
                                            "label": "Open in Files"}))
        cdir = ctx.paths.server_dir / "conflicts"
        if cdir.is_dir():
            for d in sorted(cdir.iterdir()):
                if d.is_dir() and not d.name.startswith(".") and any(d.iterdir()):
                    cards.append(card(f"backport-{d.name}", "backport-conflict",
                                      f"{d.name}: a server fix clashes with your edit",
                                      "The server version is in Apps/_server/conflicts. Your PC version wins at the "
                                      "next deploy; ask Claude to merge what is needed.", [],
                                      link={"tab": "files", "root": "apps", "path": f"_server/conflicts/{d.name}",
                                            "label": "Show files"}))
        for fn in list(self._providers):
            cards.extend(c for c in (_call(fn, default=[]) or []) if isinstance(c, dict))
        for name, m in list(ctx.modules.items()):
            obj = m.get("obj") if isinstance(m, dict) else None
            if obj is not None and obj is not self and callable(getattr(obj, "needs_you", None)):
                cards.extend(c for c in (_call(obj.needs_you, default=[]) or []) if isinstance(c, dict))
        seen, out = set(), []
        for c in cards:
            k = c.get("key")
            if k in seen:
                continue
            seen.add(k)
            c = dict(c)
            c["actions"] = [x for x in (c.get("actions") or []) if isinstance(x, dict)
                            and str(x.get("url", "")).startswith("/api/")]
            out.append(c)
        return out

    def _chat_doctor(self) -> tuple:
        chat = getattr(self.ctx, "chat", None)
        doctor = getattr(self.ctx, "doctor", None)
        cb = {"available": chat is not None, "open_questions": 0, "last_seq": 0}
        if chat is not None:
            cb["open_questions"] = int(_num(_call(chat.open_questions, default=0)))
            ls = getattr(chat, "last_seq", None)
            if callable(ls):
                ls = _call(ls, default=None)
            if not isinstance(ls, int) or isinstance(ls, bool):
                msgs = _call(chat.since, 0, default=[]) or []
                ls = max([int(_num(m.get("seq"))) for m in msgs if isinstance(m, dict)] or [0])
            cb["last_seq"] = ls
        db = {"available": doctor is not None, "running": False, "issue": "", "since": 0}
        if doctor is not None:
            s = _call(doctor.status, default={}) or {}
            db.update(running=bool(s.get("running")), issue=str(s.get("issue") or "")[:300],
                      since=int(_num(s.get("since"))))
        return cb, db

    def _storage(self) -> dict:
        comp = getattr(self.ctx, "compress", None)
        if comp is not None:
            b = _call(comp.overview_block, default=None)
            if isinstance(b, dict):
                return b
        root = self.ctx.paths.cloud_root
        probe = str(root) if root.exists() else str(self.ctx.paths.home)
        try:
            free = round(shutil.disk_usage(probe).free / GB, 1)
        except OSError:
            free = None
        return {"disk_free_gb": free, "cloud_logical_gb": None, "cloud_on_disk_gb": None, "saved_pct": None,
                "measured_at": None}

    def _collect(self, now: float) -> dict:
        ctx = self.ctx
        sy = self._syncthing(now)
        folders = self._folders(sy["up"])
        self._scan_conflicts(folders, now)
        devices = self._devices(sy, folders, now)
        total = upload_total(devices)
        b = self.batches.update(("__total__", "up"), total["bytes"], total["items"])
        total["batch_pct"], total["batch_bytes"], total["batch_items"] = b["pct"], b["bytes"], b["items"]
        for d in devices:
            for f in d.get("folders") or []:
                f.pop("_global_bytes", None)
        pending = self._pending(sy["up"])
        alarms = ctx.alarms.list()
        apps = self.apps()
        needs = self.needs(apps, pending, folders)
        chat, doctor = self._chat_doctor()
        facts = {"open_questions": chat["open_questions"], "needs": needs, "st_enabled": sy["enabled"],
                 "st_up": sy["up"], "red_alarms": [a for a in alarms if a.get("level") == "red"],
                 "folders": folders,
                 "devices": [{"name": d["name"], "online": d["online"], "completion_pct": d["completion_pct"],
                              "paused": d.get("state") == "paused",
                              "need_items": d["need_items"], "need_bytes": d["need_bytes"],
                              "agent_state": (d.get("agent") or {}).get("state")
                              if (d.get("agent") or {}).get("report_age_s") is not None
                              and d["agent"]["report_age_s"] <= AGENT_FRESH_S else None,
                              "agent_detail": (d.get("agent") or {}).get("detail") or "",
                              "agent_error_for_s": d.get("agent_error_for_s", 0)}
                             for d in devices if not d["is_server"]],
                 "doctor_running": doctor["running"]}
        ind = evaluate_indicator(facts)
        if ind["state"] != self._ind["state"]:
            self._ind = {"state": ind["state"], "since": int(now)}
        ind["since"] = self._ind["since"]
        notes = self._track_offline(devices, now)
        storage = self._storage()
        return {"ok": True, "name": NAME, "at": int(now), "version": ctx.version, "test": bool(ctx.test),
                "indicator": ind, "syncthing": sy, "folders": folders, "devices": devices,
                "upload_total": total,
                "pending_devices": pending, "alarms": alarms, "needs_you": needs, "apps": apps,
                "disk_free_gb": storage.get("disk_free_gb"), "storage": storage, "chat": chat, "doctor": doctor,
                "notes": notes,
                "modules": {k: bool(v.get("loaded")) for k, v in ctx.modules.items()}}

    # -- H4: "home-pc was offline 3 h; caught up at 14:02" --
    def _track_offline(self, devices: list, now: float) -> list:
        ctx = self.ctx
        data = ctx.state.read_json(self._offline_file, default=None)
        if not isinstance(data, dict):
            data = {"devices": {}, "notes": []}
        devs = data.setdefault("devices", {})
        notes = data.setdefault("notes", [])
        changed = False
        for d in devices:
            if d["is_server"] or not d["device_id"]:
                continue
            rec = devs.setdefault(d["device_id"], {"offline_since": None, "back_at": None})
            if not d["online"]:
                if not rec.get("offline_since"):
                    rec["offline_since"] = int(d.get("last_seen") or now)
                    rec["back_at"] = None
                    changed = True
            elif rec.get("offline_since"):
                if not rec.get("back_at"):
                    rec["back_at"] = int(now)
                    changed = True
                if d["state"] in ("idle", "needs_you") and (d.get("completion_pct") in (None, 100, 100.0)):
                    off = int(rec["back_at"]) - int(rec["offline_since"])
                    if off >= 600:
                        notes.append({"at": int(now), "device_id": d["device_id"],
                                      "text": f"{d['name']} was offline {_dur(off)}; caught up at "
                                              f"{time.strftime('%H:%M', time.localtime(now))}"})
                        del notes[:-50]
                    rec["offline_since"] = None
                    rec["back_at"] = None
                    changed = True
        if changed:
            try:
                ctx.state.write_json_atomic(self._offline_file, data)
            except OSError:
                pass
        return list(reversed(notes[-20:]))

    # -- other views --
    def retired(self) -> list:
        now = self.clock()
        if now - self._retired["at"] < RETIRED_SCAN_S and self._retired["at"]:
            return self._retired["items"]
        items = []
        root = self.ctx.paths.retired
        if root.is_dir():
            for d in sorted(root.iterdir()):
                if not d.is_dir() or _is_reparse(d):
                    continue
                m = re.match(r"^(.*?)-(\d{8}-\d{6}|\d{8}T?\d{4,6}|\d{10,})$", d.name)
                size, files = dir_size(d)
                items.append({"name": d.name, "id": m.group(1) if m else d.name, "stamp": m.group(2) if m else "",
                              "size_gb": round(size / GB, 3), "files": files, "mtime": int(d.stat().st_mtime)})
        self._retired = {"at": now, "items": items}
        return items

    def activity(self) -> dict:
        ctx = self.ctx
        deploys = ctx.state.read_jsonl(ctx.paths.deploys_jsonl, limit=50) if ctx.paths.deploys_jsonl.exists() else []
        deploys = [d for d in deploys if isinstance(d, dict)]
        deploys.reverse()
        evs = []
        snap = self.overview()
        # Syncthing names the device by its short id (modifiedBy "ABCDEFG"): show the PC's name instead
        dev_names = {}
        for d in snap.get("devices", []) or []:
            did = str(d.get("device_id") or "")
            if did and d.get("name"):
                dev_names[short_id(did)] = str(d["name"])
                dev_names[did] = str(d["name"])
        ev = getattr(ctx, "events", None)
        if ev is not None:
            raw = _call(ev.recent, ("LocalChangeDetected", "RemoteChangeDetected", "ItemFinished", "DeviceConnected",
                                    "DeviceDisconnected", "FolderErrors", "FolderPaused", "FolderResumed"), 150,
                        default=[]) or []
            for e in reversed(raw):
                d = e.get("data") or {}
                evs.append({"at": int(parse_time(e.get("time"))), "type": e.get("type"),
                            "folder": str(d.get("folder") or d.get("folderID") or d.get("id") or ""),
                            "path": str(d.get("path") or d.get("item") or "").replace("\\", "/")[:300],
                            "action": str(d.get("action") or ""),
                            "device": self._dev_name(str(d.get("modifiedBy") or d.get("id") or d.get("device") or ""),
                                                     dev_names),
                            "error": str(d.get("error") or "")[:300] if d.get("error") else ""})
        versions = [{"id": a["id"], "name": a.get("name"), "release": a.get("release") or "",
                     "state": a.get("state") or ""} for a in snap.get("apps", [])]
        agents = [{"name": d["name"], "version": (d.get("agent") or {}).get("version") or "",
                   "last_seen": d.get("last_seen")} for d in snap.get("devices", []) if not d["is_server"]]
        return {"deploys": deploys, "events": evs[:100], "versions": versions, "agents": agents,
                "notes": snap.get("notes", []), "hub": {"version": ctx.version, "started": int(ctx.started)}}

    @staticmethod
    def _dev_name(raw: str, names: dict) -> str:
        if not raw:
            return ""
        return names.get(raw) or names.get(short_id(raw)) or short_id(raw)

    def engine(self) -> dict:
        ctx = self.ctx
        ok, why = (False, "no marker")
        m = getattr(ctx, "marker", None)
        rec = None
        if m is not None:
            r = _call(m.validate, default=(False, "marker check failed"))
            if isinstance(r, tuple) and len(r) == 2:
                ok, why = r
            rec = _call(m.read, default=None)
        rec = rec if isinstance(rec, dict) else None
        marker = {"ok": bool(ok), "why": str(why), "enabled": bool((rec or {}).get("enabled")) if rec else False,
                  "machine": str((rec or {}).get("machine") or ""),
                  "apps": sorted((rec or {}).get("apps", {}).keys()) if isinstance((rec or {}).get("apps"), dict) else [],
                  "standby_reason": str((rec or {}).get("standby_reason") or ""),
                  "clientid_lookup_verified": bool((rec or {}).get("clientid_lookup_verified"))}
        apps = []
        st = (_call(ctx.apphealth.status, default={}) or {}) if getattr(ctx, "apphealth", None) else {}
        legacy = ctx.conf.get("legacy") or {}
        for aid, h in sorted((st.get("apps") or {}).items()):
            if not isinstance(h, dict):
                continue
            eng = h.get("engine") if isinstance(h.get("engine"), dict) else None
            apps.append({"id": aid, "name": (legacy.get(aid) or {}).get("name") or aid, "port": h.get("port"),
                         "ok": h.get("ok"), "checked_at": h.get("checked_at"), "down_since": h.get("down_since"),
                         "error": str(h.get("error") or "")[:200],
                         "engine": {k: eng.get(k) for k in ("is_engine", "mode", "why", "machine", "app_id",
                                                            "inflight", "draining", "unsure") if k in eng}
                         if eng else None})
        return {"marker": marker, "apps": apps, "fence": _call(ctx.fence.status, default=None)
                if getattr(ctx, "fence", None) else None}


def card(key, kind, title, text, actions, level="amber", link=None) -> dict:
    return {"key": key, "kind": kind, "title": title, "text": text, "level": level, "actions": actions,
            "link": link}


def action(label, url, body=None, confirm="", style="") -> dict:
    return {"label": label, "url": url, "body": body or {}, "confirm": confirm, "style": style}


def _ago(now: float, t: float) -> str:
    return _dur(max(0, now - t)) + " ago"


def _dur(s: float) -> str:
    s = int(s)
    if s < 90:
        return f"{s} s"
    if s < 5400:
        return f"{round(s / 60)} min"
    if s < 172800:
        return f"{round(s / 3600)} h"
    return f"{round(s / 86400)} days"


def _is_reparse(p) -> bool:
    try:
        st = os.lstat(p)
    except OSError:
        return False
    return bool(getattr(st, "st_file_attributes", 0) & 0x400) or os.path.islink(p)


def dir_size(root, limit: int = 500_000) -> tuple:
    """(bytes, files) under root, never following reparse points."""
    total = files = 0
    stack = [str(root)]
    seen = 0
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    seen += 1
                    if seen > limit:
                        return total, files
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if getattr(st, "st_file_attributes", 0) & 0x400 and (
                            getattr(st, "st_reparse_tag", 0) & 0x20000000 or e.is_symlink()):
                        continue
                    if e.is_dir(follow_symlinks=False):
                        stack.append(e.path)
                    else:
                        total += st.st_size
                        files += 1
        except OSError:
            continue
    return total, files


def count_conflicts(root, limit: int = 300_000) -> int:
    """Number of *.sync-conflict-* files under a folder (skips .stversions, data dirs and reparse points)."""
    n = 0
    seen = 0
    stack = [str(root)]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    seen += 1
                    if seen > limit:
                        return n
                    try:
                        if e.is_symlink() or (e.stat(follow_symlinks=False).st_file_attributes & 0x400 and
                                              e.stat(follow_symlinks=False).st_reparse_tag & 0x20000000):
                            continue
                    except (OSError, AttributeError):
                        pass
                    if e.is_dir(follow_symlinks=False):
                        if e.name.lower() in (".stversions", ".stfolder", "data", ".git", "node_modules",
                                              "__pycache__") or e.name.lower().startswith(".venv"):
                            continue
                        stack.append(e.path)
                    elif CONFLICT_RE.search(e.name):
                        n += 1
        except OSError:
            continue
    return n


# ---- routes --------------------------------------------------------------------------------------------------------

def _safe_rel(path: str) -> str:
    p = (path or "").replace("\\", "/").strip("/")
    if "\x00" in p or ":" in p or any(seg in ("..", ".") for seg in p.split("/")):
        raise HttpError(400, "bad path")
    return p


def start(ctx):
    v = Views(ctx)
    ctx.views = v
    web = ctx.web

    @web.route("GET", "/api/overview")
    def overview(req):
        return 200, v.overview()

    @web.route("GET", "/api/sync")
    def sync(req):
        s = v.overview()
        return 200, {k: s.get(k) for k in ("at", "syncthing", "folders", "devices", "pending_devices", "indicator",
                                           "upload_total")}

    @web.route("GET", "/api/versions")
    def versions(req):
        fid = (req.query.get("folder") or "").strip()
        if not fid:
            raise HttpError(400, "folder is required")
        prefix = _safe_rel(req.query.get("path") or "")
        if not ctx.st.health():
            raise HttpError(503, "sync (Syncthing) is not running")
        if fid not in {f.get("id") for f in (ctx.st.folders() or [])}:
            raise HttpError(404, "no such folder")
        raw = ctx.st.versions(fid) or {}
        out = []
        pl = prefix.lower()
        for path, vers in raw.items():
            rel = str(path).replace("\\", "/")
            if pl and not (rel.lower() == pl or rel.lower().startswith(pl + "/")):
                continue
            for x in vers or []:
                out.append({"path": rel, "version_time": x.get("versionTime"), "mod_time": x.get("modTime"),
                            "size": x.get("size")})
        out.sort(key=lambda r: str(r.get("version_time") or ""), reverse=True)
        return 200, {"folder": fid, "path": prefix, "versions": out[:500], "total": len(out)}

    @web.route("POST", "/api/versions/restore", max_body=256 * 1024)
    def versions_restore(req):
        b = json_body(req)
        fid = str(b.get("folder") or "")
        files = b.get("files")
        if not isinstance(files, dict):
            if not b.get("path") or not b.get("version_time"):
                raise HttpError(400, "folder, path and version_time are required")
            files = {b["path"]: b["version_time"]}
        if not fid or not files or len(files) > 1000:
            raise HttpError(400, "folder and 1-1000 files are required")
        if not ctx.st.health():
            raise HttpError(503, "sync (Syncthing) is not running")
        if fid not in {f.get("id") for f in (ctx.st.folders() or [])}:
            raise HttpError(404, "no such folder")
        clean = {}
        for p, t in files.items():
            rel = _safe_rel(str(p))
            if not rel or not isinstance(t, str) or not t:
                raise HttpError(400, "bad file entry")
            clean[rel] = t
        errors = ctx.st.restore_versions(fid, clean) or {}
        ctx.log.info("restored %d old version(s) in folder %s from the dashboard", len(clean) - len(errors), fid)
        return 200, {"ok": not errors, "restored": len(clean) - len(errors), "errors": errors}

    @web.route("GET", "/api/engine")
    def engine(req):
        return 200, v.engine()

    @web.route("GET", "/api/activity")
    def activity(req):
        return 200, v.activity()

    def retired(req):
        return 200, {"retired": v.retired()}

    # Integration: hub.deploy (U5, loaded earlier in H7 order) owns GET /api/retired and adds this module's fields
    # (name, id, stamp, size_gb, files, mtime) to its items. A second registration would raise and stop this module.
    if ("GET", "/api/retired") not in web.routes():
        web.add_route("GET", "/api/retired", retired)

    @web.route("GET", "/api/help")
    def help_(req):
        p = ctx.paths.docs / "owner-guide.md"
        if not p.is_file():
            return 200, {"ok": True, "text": "", "missing": True}
        return 200, {"ok": True, "text": p.read_text(encoding="utf-8-sig", errors="replace")[:400_000]}

    @web.route("POST", "/api/pending/ignore", max_body=4096)
    def pending_ignore(req):
        b = json_body(req)
        dev = str(b.get("device_id") or "")
        if not re.match(r"^[A-Z2-7]{7}(-[A-Z2-7]{7}){7}$", dev):
            raise HttpError(400, "bad device id")
        pend = ctx.st.pending_devices() or {}
        info = pend.get(dev) if isinstance(pend, dict) else None
        ctx.st.ignore_device(dev, name=str((info or {}).get("name") or ""),
                             address=str((info or {}).get("address") or ""))
        ctx.log.info("unknown device %s ignored from the dashboard", short_id(dev))
        v.overview(max_age=0)
        return 200, {"ok": True}

    ctx.every("views-refresh", REFRESH_S, lambda: (v.refresh(), None)[1], first_delay_s=0.5)
    return v


def stop(ctx):
    return None
