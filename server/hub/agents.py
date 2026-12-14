"""Agent registry (addendum H5, with the H3 report/action shapes and the H8 devices.json).

Every joined PC runs the Home Cloud agent (U10). Every 15 s it POSTs /api/agent/report; the reply carries the number of
open chat questions, pop-up notifications (each one once per device), queued safe actions and the current agent
version. Action results come back on /api/agent/result.

ctx.agents (class Agents):
  list() -> [dict]                      one entry per joined device: every field of the latest report (unknown extra
                                        fields included, e.g. H11 per-folder "upload"/"download" and the top-level
                                        "progress" block) + report_age_s + hub-side fields (see _view)
  get(device_id) -> dict | None
  resolve(name_or_id) -> device_id | None
  queue(device_id, action, args=None) -> action_id      (whitelisted H3 actions only; ValueError otherwise)
  wait_result(action_id, timeout_s) -> dict | None      ({"ok","output","at","device_id","action"})
  last_result(device_id, action="diag") -> dict | None
  upload_total() -> dict                {"items","bytes","pct","eta_s","rate_bps","devices"} over fresh reports (H11)

Routes: POST /api/agent/report (<= 64 KB; unknown device -> 403 "unknown device"), POST /api/agent/result,
GET /api/agents, GET /agent/agent.ps1, GET /agent/agent.vbs, GET /agent/version.

State: state\\agents.json (latest report per device, timers, delivered notification ids),
state\\agent-results\\<device_id>.json (last diag result per device). Reports are accepted only from devices listed in
state\\devices.json (U7, H8).

Reports are stored as sent (addendum H11): the H3/H11 fields are type-checked and capped (numbers clamped, texts
secret-masked), and every other field is kept unchanged. Nothing is rejected for having extra fields.
"""
from __future__ import annotations

import base64
import copy
import json
import re
import secrets as _secrets
import threading
import time
from pathlib import Path

from . import log as _hublog
from . import state as _state
from .web import File, HttpError, json_body

DEVICE_ID_RE = re.compile(r"^[A-Z2-7]{7}(-[A-Z2-7]{7}){7}$")
FOLDER_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
NAME_RE = re.compile(r"^[A-Za-z0-9._ -]{1,64}$")
ACTIONS = ("ping", "diag", "rescan", "restart-sync", "pause-all", "resume-all", "start-sync",
           "send-rt-book",   # 2026-12-10 agent 1.0.2: copy the PC's Reverse Trading book (no tokens) to the server
           "keep",           # v2 H12.2-H12.4 (hub\clouddrive.py): keep an entry on a PC / free up space (agent 2.0.0)
           "review",         # 2026-12-14 agent 2.0.12: answer "Review changes on this PC" (server-wins / keep-mine)
           "fs-list", "fs-read", "fs-write", "fs-delete", "run")    # 2026-12-14 agent 2.0.12: remote access (below)
# Remote access (owner request 2026-12-14): Claude in the app works on a PC from asus. Only through this queue (the
# agent's own authenticated report channel, no new port); every one is logged (state\remote-actions.jsonl, the app's
# Settings); a switch turns it off for all PCs or per PC (state\remote-access.json), and the agent refuses these too
# when the hub's reply says off or when the PC has its own off-file. The agent refuses secrets, trading apps and
# Syncthing's own files itself (agent.ps1 Test-HcRemotePath / Test-HcRemoteCommand).
REMOTE_ACTIONS = ("fs-list", "fs-read", "fs-write", "fs-delete", "run")
REMOTE_PATH_MAX = 1024
REMOTE_READ_MAX = 180 * 1024           # raw bytes (base64 of binary content must fit the 256 KB result)
REMOTE_WRITE_MAX = 1024 * 1024         # raw bytes of one fs-write
REMOTE_RUN_MAX = 8000                  # characters of one command
REMOTE_RUN_TIMEOUT_MAX = 600
REMOTE_LOG_KEEP = 2000
REVIEW_CHOICES = ("server-wins", "keep-mine")
WIN_PATH_RE = re.compile(r"^[A-Za-z]:\\")
STATES = ("idle", "syncing", "error", "paused", "needs_you", "starting")
REPORT_MAX = 64 * 1024
RESULT_BODY_MAX = 1024 * 1024
RESULT_OUTPUT_MAX = 256 * 1024
STALE_S = 60                       # a report older than this: the device shows as stale/offline (4 missed reports)
ACTION_TTL_S = 600                 # an action not picked up by the device within 10 min expires
RESULT_KEEP_S = 3600
DELIVERED_KEEP = 200
OFFLINE_GAP_S = 300                # a gap between reports longer than this is recorded as "offline from..to"

# Lines that may carry secrets are dropped entirely (H3/H5 filter); the rest is masked (hub.log.mask + shapes below).
SECRET_LINE_RE = re.compile(r"(?i)api[-_]?key|password|passwd|token|secret|authorization|bearer|private key")
_EXTRA_SECRET_RES = (
    re.compile(r"\b[0-9a-f]{32}-[0-9a-f]{32}\b", re.I),                  # OANDA-style token
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),                                  # API keys (sk-..., sk-ant-...)
    # long opaque blobs (base64/hex keys). '-' is not part of the class, so Syncthing device ids
    # (8 groups of 7 joined by '-') stay readable for the doctor.
    re.compile(r"(?<![A-Za-z0-9_+/=])(?=[A-Za-z0-9_+/=]*[0-9])(?=[A-Za-z0-9_+/=]*[A-Za-z])[A-Za-z0-9_+/=]{40,}"),
)


def scrub_text(text: str) -> str:
    """Mask secret-looking values in one piece of text (no lines dropped)."""
    text = _hublog.mask(str(text))
    for rx in _EXTRA_SECRET_RES:
        text = rx.sub("[hidden]", text)
    return text


def scrub_lines(lines) -> list:
    """The H5 log filter: drop every line matching apikey|password|token|secret (and friends), mask the rest."""
    out = []
    for ln in lines:
        ln = str(ln)
        if SECRET_LINE_RE.search(ln):
            continue
        out.append(scrub_text(ln))
    return out


def scrub_output(text: str) -> str:
    return "\n".join(scrub_lines(str(text).splitlines()))


def scrub_file_text(text: str) -> str:
    """fs-read results: a file's text must come back unchanged so it can be edited and written back, so no line is
    dropped; only exact secret shapes (registered hub secrets, OANDA-style tokens, sk- keys) are masked. The agent
    already refuses secret files (data\\, .env, keys, ...)."""
    text = _hublog.mask(str(text))
    for rx in _EXTRA_SECRET_RES[:2]:
        text = rx.sub("[hidden]", text)
    return text


def clean_win_path(v) -> str:
    """An absolute local Windows path (C:\\...), at most REMOTE_PATH_MAX characters, no control characters, no
    device or UNC form, no alternate data streams. The agent checks it again (and what it is) on the PC."""
    p = str(v or "").strip().replace("/", "\\")
    if not p or len(p) > REMOTE_PATH_MAX or any(ord(c) < 32 for c in p):
        raise ValueError("path must be an absolute path on the PC, like C:\\Users\\me\\file.txt")
    if not WIN_PATH_RE.match(p) or ":" in p[2:] or any(c in p for c in '<>"|?*'):
        raise ValueError("path must be an absolute path on the PC, like C:\\Users\\me\\file.txt")
    if any(seg == ".." for seg in p.split("\\")):
        raise ValueError("path must not contain ..")
    return p


def remote_summary(action: str, args: dict) -> str:
    """What one remote action does, for the log the owner sees (never file contents)."""
    a = args or {}
    if action == "run":
        return "run: " + str(a.get("command") or "")[:300]
    if action == "fs-write":
        n = len(a.get("content") or "")
        return f"write {a.get('path')} ({n} characters, {a.get('encoding') or 'text'})"
    if action == "review":
        return f"review {a.get('folder')}: {a.get('choice')}"
    verb = {"fs-list": "list", "fs-read": "read", "fs-delete": "move to the Recycle Bin"}.get(action, action)
    return f"{verb} {a.get('path') or ''}".strip()


def _s(v, n: int) -> str:
    return scrub_text("" if v is None else str(v))[:n]


def _num(v, default=0, lo=None, hi=None):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return default
    if x != x:                                      # NaN
        return default
    if lo is not None and x < lo:
        x = lo
    if hi is not None and x > hi:
        x = hi
    return x


def _int(v, default=0, lo=None, hi=None) -> int:
    return int(_num(v, default, lo, hi))


def _bool_or_none(v):
    return v if isinstance(v, bool) else None


def load_devices(path) -> dict:
    """{device_id: record} from state\\devices.json. Accepts the shapes U7 might write: {"devices": {id: rec}},
    {"devices": [rec]}, {id: rec} or [rec] (rec has "device_id"). Removed devices (removed/removed_at) are left out."""
    data = _state.read_json(path, default=None)
    items = []
    if isinstance(data, dict) and "devices" in data:
        data = data["devices"]
    if isinstance(data, dict):
        for k, v in data.items():
            if isinstance(v, dict):
                items.append((v.get("device_id") or v.get("deviceID") or k, v))
    elif isinstance(data, list):
        for v in data:
            if isinstance(v, dict):
                items.append((v.get("device_id") or v.get("deviceID"), v))
    out = {}
    for dev, rec in items:
        dev = str(dev or "").strip().upper()
        if not DEVICE_ID_RE.match(dev):
            continue
        if rec.get("removed") or rec.get("removed_at"):
            continue
        out[dev] = rec
    return out


def _pct_or_none(v):
    if v is None or isinstance(v, bool):
        return None
    x = _num(v, None, 0.0, 100.0)
    return None if x is None else round(x, 2)


def _opt_num(v, lo=0.0, as_int=False):
    """A number >= lo, or None (null / missing / not a number)."""
    if v is None or isinstance(v, bool):
        return None
    x = _num(v, None, lo)
    if x is None:
        return None
    return int(x) if as_int else round(x, 1)


def _block(src, ints=(), pcts=(), opt_nums=(), opt_ints=()) -> dict:
    """Normalise the known keys of an H11 block; every other key is kept unchanged."""
    out = dict(src)
    for k in ints:
        out[k] = _int(src.get(k), 0, 0)
    for k in pcts:
        out[k] = _pct_or_none(src.get(k))
    for k in opt_nums:
        out[k] = _opt_num(src.get(k))
    for k in opt_ints:
        out[k] = _opt_num(src.get(k), as_int=True)
    return out


UPLOAD_INTS = ("need_items", "need_bytes", "need_deletes")
DOWNLOAD_INTS = ("need_items", "need_bytes")
PROGRESS_INTS = ("upload_items", "upload_bytes", "download_items", "download_bytes")
PROGRESS_PCTS = ("upload_pct", "download_pct")
PROGRESS_RATES = ("upload_rate_bps", "download_rate_bps")
PROGRESS_ETAS = ("upload_eta_s", "download_eta_s")


def sanitize_report(body: dict) -> dict:
    """The H3 report (+ the H11 progress fields) with every known field type-checked, capped and secret-masked.
    Unknown fields (top level, per folder, inside the blocks) are kept exactly as sent (addendum H11)."""
    rep = {k: v for k, v in body.items()}                       # unknown extra fields stay
    stc = body.get("syncthing") if isinstance(body.get("syncthing"), dict) else {}
    folders = []
    for f in (body.get("folders") if isinstance(body.get("folders"), list) else [])[:50]:
        if not isinstance(f, dict):
            continue
        sc = f.get("server_completion")
        nf = dict(f)
        nf.update({"id": _s(f.get("id"), 64), "state": _s(f.get("state"), 32),
                   "need_files": _int(f.get("need_files"), 0, 0), "need_bytes": _int(f.get("need_bytes"), 0, 0),
                   "server_completion": None if sc is None else round(_num(sc, 0.0, 0.0, 100.0), 2),
                   "pull_errors": _int(f.get("pull_errors"), 0, 0), "error": _s(f.get("error"), 300)})
        if isinstance(f.get("upload"), dict):
            nf["upload"] = _block(f["upload"], ints=UPLOAD_INTS, pcts=("pct",))
        if isinstance(f.get("download"), dict):
            nf["download"] = _block(f["download"], ints=DOWNLOAD_INTS, pcts=("pct",))
        # review 2026-12-10 (dataloss-3): a receive-only folder during/after the join window and its local changes
        if "receive_only" in f:
            if isinstance(f.get("receive_only"), bool):
                nf["receive_only"] = f["receive_only"]
            else:
                nf.pop("receive_only", None)
        if "receive_only_changes" in f:
            nf["receive_only_changes"] = _int(f.get("receive_only_changes"), 0, 0, 10 ** 9)
        folders.append(nf)
    errors = [_s(e, 300) for e in (body.get("errors") if isinstance(body.get("errors"), list) else [])[:10]
              if e not in (None, "")]
    disk = {}
    if isinstance(body.get("disk_free_gb"), dict):
        for k, v in list(body["disk_free_gb"].items())[:26]:
            disk[_s(k, 8)] = round(_num(v, 0.0, 0.0), 1)
    state = str(body.get("state") or "")
    syn = dict(stc)
    syn.update({"running": bool(stc.get("running")), "version": _s(stc.get("version"), 32),
                "uptime_s": _int(stc.get("uptime_s"), 0, 0),
                "server_connected": _bool_or_none(stc.get("server_connected"))})
    rep.update({"device_id": str(body.get("device_id") or "").strip().upper(),
                "name": _s(body.get("name"), 64), "computer": _s(body.get("computer"), 64),
                "agent_version": _s(body.get("agent_version"), 32), "at": _num(body.get("at"), 0.0),
                "state": state if state in STATES else "unknown", "detail": _s(body.get("detail"), 300),
                "since": _num(body.get("since"), 0.0),
                "syncthing": syn, "folders": folders, "errors": errors, "disk_free_gb": disk})
    if isinstance(body.get("progress"), dict):
        rep["progress"] = _block(body["progress"], ints=PROGRESS_INTS, pcts=PROGRESS_PCTS,
                                 opt_nums=PROGRESS_RATES, opt_ints=PROGRESS_ETAS)
    elif "progress" in body:
        rep["progress"] = None
    # review 2026-12-10 (money-6): the kinds of full trading engines answering on that PC (e.g. ["rt"]); sent only
    # while one answers. Kept as a list of short strings (one string alone counts as a list of one), else dropped.
    if "local_engines" in body:
        le = body.get("local_engines")
        le = [le] if isinstance(le, str) else le
        kinds = [k for k in (_s(v, 32).strip() for v in (le if isinstance(le, list) else [])[:5]
                             if isinstance(v, str)) if k]
        if kinds:
            rep["local_engines"] = list(dict.fromkeys(kinds))
        else:
            rep.pop("local_engines", None)
    return rep


ENGINE_NAMES = {"rt": "Reverse Trading", "hanko": "Hankotrade App"}


def engine_names(kinds) -> list:
    return [ENGINE_NAMES.get(str(k), str(k)) for k in (kinds or [])]


def local_engine_text(pc: str, kinds) -> str:
    names = engine_names(kinds)
    verb = "runs" if len(names) == 1 else "run"
    return f"{pc}: {' and '.join(names)} {verb} as a full trading engine - only asus may trade"


def progress_total(views) -> dict:
    """H11 total "files left to upload" over every fresh agent report:
    {"items","bytes","pct","eta_s","rate_bps","devices"}. pct is byte-weighted (100 when nothing is pending);
    eta_s is bytes / summed upload rate, None when no rate is known."""
    items = need = 0
    glob = 0.0
    rate = 0.0
    rate_known = True
    devices = 0
    for v in views:
        if v.get("stale") or not v.get("reported"):
            continue
        p = v.get("progress") if isinstance(v.get("progress"), dict) else None
        if p is None:
            continue
        ub = int(p.get("upload_bytes") or 0)
        ui = int(p.get("upload_items") or 0)
        if ub <= 0 and ui <= 0:
            continue
        devices += 1
        items += ui
        need += ub
        pct = p.get("upload_pct")
        if pct is not None and float(pct) < 100.0 and ub > 0:
            glob += ub / max(1e-9, 1.0 - float(pct) / 100.0)
        else:
            glob += ub
        r = p.get("upload_rate_bps")
        if r is None or float(r) <= 0:
            rate_known = False
        else:
            rate += float(r)
    if need <= 0 and items <= 0:
        return {"items": 0, "bytes": 0, "pct": 100.0, "eta_s": None, "rate_bps": None, "devices": 0}
    pct = 100.0 if glob <= 0 else max(0.0, min(100.0, 100.0 * (1.0 - need / glob)))
    eta = int(round(need / rate)) if rate_known and rate > 0 and need > 0 else None
    return {"items": items, "bytes": need, "pct": round(pct, 1), "eta_s": eta,
            "rate_bps": round(rate, 1) if rate > 0 else None, "devices": devices}


class Agents:
    def __init__(self, ctx, clock=time.time):
        self.ctx = ctx
        self.clock = clock
        self.log = ctx.logger("agents")
        self.file = Path(ctx.paths.state) / "agents.json"
        self.devices_file = Path(ctx.paths.devices_json)
        self.results_dir = Path(ctx.paths.state) / "agent-results"
        self.remote_file = Path(ctx.paths.state) / "remote-access.json"
        self.remote_log_file = Path(ctx.paths.state) / "remote-actions.jsonl"
        self._remote_log_n = len(_state.read_jsonl(self.remote_log_file))
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._recs: dict = {}
        self._actions: dict = {}
        self._pending: dict = {}
        self._dev_cache = (None, {})
        self._ver_cache = (None, {"version": "", "sha256": ""})
        self._load()

    # ---- config ----
    def stale_s(self) -> float:
        return float(self.ctx.conf.get_path("agents.stale_s", STALE_S) or STALE_S)

    def public_url(self) -> str:
        from .pairing import public_url             # hub.public_url, else http://<asus's MagicDNS name>:8790/
        return public_url(self.ctx)

    # ---- persistence ----
    def _load(self) -> None:
        data = _state.read_json(self.file, default=None)
        if isinstance(data, dict) and isinstance(data.get("devices"), dict):
            for dev, rec in data["devices"].items():
                if isinstance(rec, dict) and DEVICE_ID_RE.match(str(dev)):
                    rec.setdefault("delivered", [])
                    self._recs[str(dev)] = rec

    def _save(self) -> None:
        with self._lock:
            data = {"schema": 1, "saved_at": self.clock(), "devices": self._recs}
            try:
                _state.write_json_atomic(self.file, data)
            except OSError as e:
                self.log.warning("could not write %s: %s", self.file, e)

    # ---- devices ----
    def devices(self) -> dict:
        """Joined devices from state\\devices.json (cached by mtime)."""
        try:
            st = self.devices_file.stat()
            key = (st.st_mtime_ns, st.st_size)
        except OSError:
            return {}
        if self._dev_cache[0] != key:
            devs = load_devices(self.devices_file)
            # A non-empty file that reads as no devices was most likely caught mid-write (Windows sharing violation,
            # 2026-12-11): do not cache that, read it again next time. Caching it refused every agent until restart.
            self._dev_cache = (key if (devs or st.st_size <= 2) else None, devs)
        return dict(self._dev_cache[1])

    def resolve(self, name_or_id) -> str | None:
        """A device id from an id, a name or a computer name (case-insensitive)."""
        s = str(name_or_id or "").strip()
        if not s:
            return None
        devs = self.devices()
        if s.upper() in devs:
            return s.upper()
        low = s.lower()
        for dev, rec in devs.items():
            rep = (self._recs.get(dev) or {}).get("report") or {}
            names = {str(rec.get("name") or "").lower(), str(rec.get("computer") or "").lower(),
                     str(rep.get("name") or "").lower(), str(rep.get("computer") or "").lower()}
            if low in names - {""}:
                return dev
        for dev in devs:                            # a unique short id prefix (first group) is fine too
            if dev.startswith(s.upper()) and len(s) >= 7:
                return dev
        return None

    def _name(self, dev: str, drec: dict | None = None) -> str:
        drec = drec if drec is not None else self.devices().get(dev, {})
        rep = (self._recs.get(dev) or {}).get("report") or {}
        return str(drec.get("name") or rep.get("name") or dev[:7])

    # ---- views ----
    def _view(self, dev: str, drec: dict, now: float) -> dict:
        """Every field of the latest report at the top level (unknown extras included: H11 "progress" and the
        per-folder "upload"/"download" blocks come through unchanged), then the hub's own fields on top."""
        rec = self._recs.get(dev) or {}
        rep = rec.get("report") or {}
        last = rec.get("last_report_at")
        age = None if not last else max(0, int(now - float(last)))
        state = rep.get("state") or "unknown"
        view = copy.deepcopy(rep)
        view.setdefault("folders", [])
        view.setdefault("errors", [])
        view.setdefault("progress", None)
        view.update({"device_id": dev, "name": self._name(dev, drec),
                     "computer": str(drec.get("computer") or rep.get("computer") or ""),
                     "joined": True, "paired_at": drec.get("paired_at"), "folders_joined": drec.get("folders"),
                     "reported": bool(last), "last_report_at": last, "report_age_s": age,
                     "stale": age is None or age > self.stale_s(),
                     "state": state, "detail": rep.get("detail", ""), "since": rep.get("since"),
                     "agent_version": rep.get("agent_version", ""),
                     "state_since": rec.get("state_since"), "error_since": rec.get("error_since"),
                     "unreachable_since": rec.get("unreachable_since"),
                     "error_for_s": None if not rec.get("error_since") else max(0, int(now - rec["error_since"])),
                     "skew_s": rec.get("skew_s"), "last_offline": rec.get("last_offline"),
                     "caught_up_at": rec.get("caught_up_at"), "report": copy.deepcopy(rep)})
        return view

    def list(self) -> list:
        now = self.clock()
        with self._lock:
            out = [self._view(dev, drec, now) for dev, drec in self.devices().items()]
        out.sort(key=lambda v: (str(v["name"]).lower(), v["device_id"]))
        return out

    def upload_total(self) -> dict:
        """H11: the total of what the server still needs from every PC with a fresh report."""
        return progress_total(self.list())

    def get(self, device_id) -> dict | None:
        dev = str(device_id or "").strip().upper()
        drec = self.devices().get(dev)
        if drec is None:
            return None
        with self._lock:
            return self._view(dev, drec, self.clock())

    # ---- reports ----
    def ingest(self, body: dict) -> dict:
        """Handle one H3 report; returns the reply. PermissionError("unknown device") for devices not joined."""
        if not isinstance(body, dict):
            raise ValueError("a JSON object body is required")
        rep = sanitize_report(body)
        dev = rep["device_id"]
        devs = self.devices()
        if not DEVICE_ID_RE.match(dev) or dev not in devs:
            raise PermissionError("unknown device")
        now = self.clock()
        with self._lock:
            prev = self._recs.get(dev) or {}
            prev_rep = prev.get("report") or {}
            rec = dict(prev)
            rec.update(device_id=dev, name=str(devs[dev].get("name") or rep["name"] or dev[:7]),
                       computer=str(devs[dev].get("computer") or rep["computer"]))
            rec.setdefault("first_report_at", now)
            last = prev.get("last_report_at")
            if last and now - float(last) > OFFLINE_GAP_S:
                rec["last_offline"] = {"from": float(last), "to": now, "s": int(now - float(last))}
                rec["caught_up_at"] = None
            if rep["state"] == "idle" and rec.get("last_offline") and not rec.get("caught_up_at"):
                rec["caught_up_at"] = now
            # hub-observed timers (the agent's clock may differ from asus's)
            st = rep["state"]
            if not prev_rep or prev_rep.get("state") != st:
                since = now
                if not prev_rep and rep["since"] and now - 86400 <= rep["since"] <= now:
                    since = rep["since"]            # first report ever (or after a lost agents.json): trust "since"
                rec["state_since"] = since
            rec["error_since"] = rec.get("state_since") if st == "error" else None
            stc = rep["syncthing"]
            # a PC whose sync the owner paused is not connected on purpose: never "can't reach asus"
            unreachable = bool(stc["running"]) and stc["server_connected"] is False and st != "paused"
            if unreachable:
                rec["unreachable_since"] = prev.get("unreachable_since") or now
            else:
                rec["unreachable_since"] = None
            rec["skew_s"] = round(now - rep["at"], 1) if rep["at"] else None
            rec["last_report_at"] = now
            rec["report"] = rep
            rec.setdefault("delivered", [])
            self._recs[dev] = rec
            engines_before = list(prev_rep.get("local_engines") or [])
            engines_now = list(rep.get("local_engines") or [])
            pc_name = rec["name"]
            needs = self._urgent_needs()
            notify = self._notify_for(rec, now, needs)
            actions = self._take_actions(dev, now)
            self._save()
        if engines_now != engines_before:
            self._engine_chat(pc_name, engines_before, engines_now)
        chat = getattr(self.ctx, "chat", None)
        oq = 0
        if chat is not None:
            try:
                oq = int(chat.open_questions())
            except Exception:
                self.log.exception("chat.open_questions failed")
        # the tray turns amber on open_questions > 0: a mass delete / an OK / a choice waiting on the dashboard counts
        oq += len(needs)
        # remote access (2026-12-14): the agent refuses fs-*/run unless the hub's latest reply says it is on
        remote_on = self.remote_allowed(dev)[0]
        return {"ok": True, "open_questions": oq, "notify": notify, "actions": actions, "agent": self.agent_version(),
                "remote_access": remote_on}

    def _engine_chat(self, pc: str, before: list, now: list) -> None:
        """One hub chat post when a PC starts or stops reporting a full trading engine (money-6). An "error" post
        also pops up on every PC (chat.notifications)."""
        chat = getattr(self.ctx, "chat", None)
        if chat is None:
            return
        try:
            if now:
                chat.post("hub", "error", local_engine_text(pc, now) + f". Stop it on {pc} (stop.bat in the app's "
                          "folder) and do not start it there again; the Home Cloud card stays until it is stopped.")
                self.log.warning("%s reports a full trading engine: %s", pc, ", ".join(now))
            elif before:
                chat.post("hub", "info", f"{pc}: {' and '.join(engine_names(before))} no longer runs as a trading "
                          "engine there. Only asus trades.")
                self.log.info("%s no longer reports a full trading engine", pc)
        except Exception:
            self.log.exception("could not post the local engine message")

    def needs_you(self) -> list:
        """Dashboard "Needs you" cards from the agents (views.needs collects them from every module):
        - local-engine (red): the last report of a PC lists a full trading engine running there (money-6); gone with
          the key;
        - receive-only-review (urgent: tray amber + a pop-up on the PCs): devices.json review[folder] is still
          "pending" and the PC's last report shows that folder receive-only, settled, with local changes that are
          not being sent (dataloss-3). During the first sync a pending review is normal and shows nothing."""
        cards = []
        devs = self.devices()
        with self._lock:
            for dev, drec in devs.items():
                rep = (self._recs.get(dev) or {}).get("report") or {}
                name = self._name(dev, drec)
                eng = rep.get("local_engines") or []
                if eng:
                    cards.append({"key": f"local-engine-{dev}", "kind": "local-engine", "level": "red",
                                  "title": local_engine_text(name, eng),
                                  "text": f"Stop it on {name} (stop.bat in the app's folder). A copy started there by "
                                          "an old boot task or Startup entry must stay off: only asus may send orders.",
                                  "actions": [], "link": None})
                review = drec.get("review") if isinstance(drec.get("review"), dict) else {}
                by_id = {str(f.get("id")): f for f in (rep.get("folders") or []) if isinstance(f, dict)}
                for fid, val in sorted(review.items()):
                    f = by_id.get(str(fid))
                    if val != "pending" or not f or f.get("receive_only") is not True:
                        continue
                    n = _int(f.get("receive_only_changes"), 0, 0)
                    if n <= 0 or f.get("state") != "idle" or _int(f.get("need_files"), 0, 0) > 0:
                        continue
                    label = str(f.get("label") or {"apps": "Apps", "files": "Files",
                                                     "rt": "Reverse Trading"}.get(str(fid), fid))
                    # agent 2.0.12 reports the waiting file names (report "review": [{id, files: [{name, deleted}]}])
                    names = []
                    for rv in rep.get("review") or []:
                        if isinstance(rv, dict) and str(rv.get("id")) == str(fid):
                            for x in (rv.get("files") or [])[:15]:
                                if isinstance(x, dict) and x.get("name"):
                                    names.append(_s(x.get("name"), 200) + (" (deleted on this PC)" if x.get("deleted")
                                                                            else ""))
                    files_txt = (" Files: " + "; ".join(names) + ("; ..." if n > len(names) else "") + ".") if names \
                        else ""
                    body = {"device": dev, "folder": str(fid)}
                    cards.append({"key": f"review-{dev}-{fid}", "kind": "receive-only-review", "level": "amber",
                                  "title": f"{name}: changes on this PC in {label} wait for your review - use the "
                                           "tray menu Review changes",
                                  "text": f"{n} {'change' if n == 1 else 'changes'} on {name} in {label} differ from "
                                          "the server and are not being sent." + files_txt + " Choose here (or on "
                                          f"{name}: tray icon > Review changes on this PC).",
                                  "actions": [
                                      {"label": "Let the server's copy win", "url": "/api/remote/review",
                                       "body": dict(body, choice="server-wins"), "style": "",
                                       "confirm": f"Undo {n} {'change' if n == 1 else 'changes'} on {name} in {label} "
                                                  "and take the server's copy? Syncthing keeps the undone files in "
                                                  f"the .stversions folder on {name}."},
                                      {"label": "Keep this PC's files", "url": "/api/remote/review",
                                       "body": dict(body, choice="keep-mine"), "style": "primary",
                                       "confirm": f"Send {name}'s files in {label} to the server? Where the server "
                                                  "also changed a file, both copies are kept."}],
                                  "link": None})
        return cards

    def _urgent_needs(self) -> list:
        views = getattr(self.ctx, "views", None)
        if views is None or not callable(getattr(views, "urgent_needs", None)):
            return []
        try:
            return [n for n in (views.urgent_needs() or []) if isinstance(n, dict) and n.get("key")]
        except Exception:
            self.log.exception("views.urgent_needs failed")
            return []

    def _need_url(self) -> str:
        chat = getattr(self.ctx, "chat", None)
        try:
            u = str(chat.public_url()) if chat is not None and hasattr(chat, "public_url") else ""
        except Exception:
            u = ""
        u = u.split("#", 1)[0] or self.public_url()
        return u + "#home"

    def _notify_for(self, rec: dict, now: float, needs: list = ()) -> list:
        chat = getattr(self.ctx, "chat", None)
        items = []
        if chat is not None and hasattr(chat, "notifications"):
            try:
                items = list(chat.notifications(now) or [])
            except Exception:
                self.log.exception("chat.notifications failed")
                items = []
        need_ids = []
        if needs:
            url = self._need_url()
            for n in needs:
                nid = "need-" + str(n["key"])[:100]
                need_ids.append(nid)
                text = str(n.get("title") or "")
                if n.get("text") and n.get("text") != text:
                    text += " - " + str(n["text"])
                items.append({"id": nid, "title": "Home Cloud needs you", "text": text.replace("\n", " ")[:240],
                              "url": url})
        # a decision that was settled may come back later (a 2nd mass delete in the same folder): notify again then
        delivered = [i for i in (rec.get("delivered") or []) if not str(i).startswith("need-") or i in need_ids]
        seen = set(delivered)
        out = [n for n in items if n.get("id") and n["id"] not in seen]
        rec["delivered"] = (delivered + [n["id"] for n in out])[-DELIVERED_KEEP:]
        return out

    # ---- actions ----
    @staticmethod
    def clean_args(action: str, args) -> dict:
        args = args if isinstance(args, dict) else {}
        if action == "keep":
            from .clouddrive import clean_keep_args     # v2: {"folder","name","keep","request_id"?,"rename_from"?}
            return clean_keep_args(args)
        if action == "rescan":
            folder = str(args.get("folder") or "").strip()
            if folder:
                if not FOLDER_ID_RE.match(folder):
                    raise ValueError("bad folder id")
                return {"folder": folder}
        if action == "review":
            folder = str(args.get("folder") or "").strip()
            choice = str(args.get("choice") or "").strip()
            if not FOLDER_ID_RE.match(folder):
                raise ValueError("bad folder id")
            if choice not in REVIEW_CHOICES:
                raise ValueError("bad choice (server-wins or keep-mine)")
            if set(args) - {"folder", "choice"}:
                raise ValueError("unknown arguments")
            return {"folder": folder, "choice": choice}
        if action in ("fs-list", "fs-read", "fs-write", "fs-delete"):
            allowed = {"path"} | ({"max_bytes"} if action == "fs-read" else set()) | \
                ({"content", "encoding"} if action == "fs-write" else set())
            if set(args) - allowed:
                raise ValueError("unknown arguments")
            out = {"path": clean_win_path(args.get("path"))}
            if action == "fs-read":
                mb = args.get("max_bytes", REMOTE_READ_MAX)
                if isinstance(mb, bool) or not isinstance(mb, int) or not 1 <= mb <= REMOTE_READ_MAX:
                    raise ValueError(f"max_bytes must be 1..{REMOTE_READ_MAX}")
                out["max_bytes"] = mb
            if action == "fs-write":
                enc = str(args.get("encoding") or "text")
                content = args.get("content")
                if enc not in ("text", "base64") or not isinstance(content, str):
                    raise ValueError("content must be a string, encoding text or base64")
                if enc == "base64":
                    try:
                        raw = base64.b64decode(content, validate=True)
                    except (ValueError, TypeError):
                        raise ValueError("content is not valid base64")
                    size = len(raw)
                else:
                    size = len(content.encode("utf-8"))
                if size > REMOTE_WRITE_MAX:
                    raise ValueError(f"the file is too big (at most {REMOTE_WRITE_MAX // 1024} KB at a time)")
                out.update(content=content, encoding=enc)
            return out
        if action == "run":
            if set(args) - {"command", "timeout_s"}:
                raise ValueError("unknown arguments")
            cmd = args.get("command")
            if not isinstance(cmd, str) or not cmd.strip() or len(cmd) > REMOTE_RUN_MAX or "\x00" in cmd:
                raise ValueError(f"command must be 1..{REMOTE_RUN_MAX} characters")
            t = args.get("timeout_s", 60)
            if isinstance(t, bool) or not isinstance(t, int) or not 1 <= t <= REMOTE_RUN_TIMEOUT_MAX:
                raise ValueError(f"timeout_s must be 1..{REMOTE_RUN_TIMEOUT_MAX}")
            return {"command": cmd, "timeout_s": t}
        return {}

    # ---- remote access (2026-12-14) ----
    def remote_settings(self) -> dict:
        d = _state.read_json(self.remote_file, default=None)
        d = d if isinstance(d, dict) else {}
        pcs = d.get("pcs") if isinstance(d.get("pcs"), dict) else {}
        return {"enabled": d.get("enabled", True) is not False,
                "pcs": {str(k).upper(): bool(v) for k, v in pcs.items() if DEVICE_ID_RE.match(str(k).upper())}}

    def set_remote(self, enabled=None, device=None, pc_enabled=None, by: str = "") -> dict:
        with self._lock:
            s = self.remote_settings()
            if enabled is not None:
                s["enabled"] = bool(enabled)
            if device is not None:
                dev = self.resolve(device)
                if dev is None:
                    raise KeyError(f"unknown device {device}")
                s["pcs"][dev] = bool(pc_enabled)
            _state.write_json_atomic(self.remote_file, {"schema": 1, "enabled": s["enabled"], "pcs": s["pcs"]})
        what = (f"all PCs {'on' if enabled else 'off'}" if enabled is not None else
                f"{self._name(self.resolve(device))} {'on' if pc_enabled else 'off'}")
        self.remote_log_add({"event": "setting", "what": f"remote access: {what}", "by": by or "owner"})
        self.log.info("remote access setting changed: %s (by %s)", what, by or "owner")
        return s

    def remote_allowed(self, dev: str) -> tuple:
        s = self.remote_settings()
        if not s["enabled"]:
            return False, "remote access is switched off for all computers (Home Cloud app: Settings)"
        if s["pcs"].get(str(dev).upper(), True) is False:
            return False, f"remote access is switched off for {self._name(dev)} (Home Cloud app: Settings)"
        return True, ""

    def remote_log_add(self, entry: dict) -> None:
        e = dict(entry, at=self.clock())
        try:
            _state.append_jsonl(self.remote_log_file, e)
            with self._lock:
                self._remote_log_n += 1
                if self._remote_log_n > REMOTE_LOG_KEEP * 2:      # keep the file small: the newest REMOTE_LOG_KEEP
                    rows = _state.read_jsonl(self.remote_log_file, limit=REMOTE_LOG_KEEP)
                    _state.write_text_atomic(self.remote_log_file, "".join(
                        json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
                    self._remote_log_n = len(rows)
        except OSError as ex:
            self.log.warning("could not write the remote access log: %s", ex)

    def remote_log(self, limit: int = 100) -> list:
        return list(reversed(_state.read_jsonl(self.remote_log_file, limit=max(1, min(int(limit), 500)))))

    def queue(self, device_id, action, args=None, by: str = "") -> str:
        action = str(action or "").strip()
        if action not in ACTIONS:
            raise ValueError(f"action not allowed: {action}")
        dev = self.resolve(device_id)
        if dev is None:
            raise KeyError(f"unknown device {device_id}")
        clean = self.clean_args(action, args)
        if action in REMOTE_ACTIONS:
            ok, why = self.remote_allowed(dev)
            if not ok:
                self.remote_log_add({"event": "refused", "device_id": dev, "pc": self._name(dev), "action": action,
                                     "summary": remote_summary(action, clean), "by": by or "?", "why": why})
                raise PermissionError(why)
        aid = "a-" + _secrets.token_hex(6)
        now = self.clock()
        with self._cond:
            self._expire(now)
            self._actions[aid] = {"id": aid, "device_id": dev, "action": action, "args": clean,
                                  "queued_at": now, "sent_at": None, "result": None, "by": by or ""}
            self._pending.setdefault(dev, []).append(aid)
        self.log.info("queued %s for %s (%s)%s", action, self._name(dev), aid, f" by {by}" if by else "")
        if action in REMOTE_ACTIONS or action == "review":
            self.remote_log_add({"event": "queued", "id": aid, "device_id": dev, "pc": self._name(dev),
                                 "action": action, "summary": remote_summary(action, clean), "by": by or "?"})
        return aid

    def _expire(self, now: float) -> None:
        for aid, a in list(self._actions.items()):
            if a["result"] is None and a["sent_at"] is None and now - a["queued_at"] > ACTION_TTL_S:
                a["result"] = {"ok": False, "output": "the computer did not pick up the action in time",
                               "at": now, "device_id": a["device_id"], "action": a["action"], "expired": True}
            if a["result"] is not None and now - float(a["result"].get("at") or now) > RESULT_KEEP_S:
                self._actions.pop(aid, None)
        for dev in list(self._pending):
            self._pending[dev] = [x for x in self._pending[dev]
                                  if x in self._actions and self._actions[x]["result"] is None
                                  and self._actions[x]["sent_at"] is None]
            if not self._pending[dev]:
                del self._pending[dev]
        self._cond.notify_all()

    def _take_actions(self, dev: str, now: float) -> list:
        self._expire(now)
        out = []
        for aid in self._pending.pop(dev, []):
            a = self._actions.get(aid)
            if a is None or a["result"] is not None:
                continue
            a["sent_at"] = now
            out.append({"id": aid, "action": a["action"], "args": dict(a["args"])})
        return out

    def record_result(self, body: dict) -> dict:
        if not isinstance(body, dict):
            raise ValueError("a JSON object body is required")
        dev = str(body.get("device_id") or "").strip().upper()
        if not DEVICE_ID_RE.match(dev) or dev not in self.devices():
            raise PermissionError("unknown device")
        aid = str(body.get("id") or "")
        output = body.get("output")
        output = "" if output is None else str(output)
        if len(output) > RESULT_OUTPUT_MAX:
            output = output[:RESULT_OUTPUT_MAX] + "\n[output cut at 256 KB]"
        now = self.clock()
        with self._cond:
            a = self._actions.get(aid)
            if a is None or a["device_id"] != dev:
                self.log.info("result for unknown action %s from %s ignored", aid[:40], self._name(dev))
                return {"ok": True, "known": False}
            # a file read comes back whole (only exact secret shapes masked); everything else gets the line filter
            output = scrub_file_text(output) if a["action"] == "fs-read" else scrub_output(output)
            res = {"ok": bool(body.get("ok")), "output": output, "at": now, "device_id": dev, "action": a["action"]}
            a["result"] = res
            self._cond.notify_all()
        if a["action"] in REMOTE_ACTIONS or a["action"] == "review":
            first = output.strip().splitlines()[0][:300] if output.strip() else ""
            self.remote_log_add({"event": "result", "id": aid, "device_id": dev, "pc": self._name(dev),
                                 "action": a["action"], "summary": remote_summary(a["action"], a.get("args") or {}),
                                 "by": a.get("by") or "?", "ok": res["ok"],
                                 "result": first if a["action"] != "fs-read" else f"{len(output)} characters"})
        if a["action"] == "diag":
            try:
                _state.write_json_atomic(self.results_dir / f"{dev}.json", dict(res, id=aid))
            except OSError as e:
                self.log.warning("could not save the diag result: %s", e)
        return {"ok": True, "known": True}

    def wait_result(self, action_id, timeout_s) -> dict | None:
        end = time.monotonic() + max(0.0, float(timeout_s))
        with self._cond:
            while True:
                a = self._actions.get(str(action_id))
                if a is None:
                    return None
                if a["result"] is not None:
                    return dict(a["result"])
                left = end - time.monotonic()
                if left <= 0:
                    return None
                self._cond.wait(min(left, 1.0))

    def action(self, action_id) -> dict | None:
        with self._lock:
            a = self._actions.get(str(action_id))
            return None if a is None else {k: (dict(v) if isinstance(v, dict) else v) for k, v in a.items()}

    def last_result(self, device_id, action: str = "diag") -> dict | None:
        dev = str(device_id or "").upper()
        with self._lock:
            best = None
            for a in self._actions.values():
                if a["device_id"] == dev and a["action"] == action and a["result"] is not None:
                    if best is None or a["result"]["at"] > best["at"]:
                        best = dict(a["result"])
        if best is None and action == "diag":
            best = _state.read_json(self.results_dir / f"{dev}.json", default=None)
        return best

    # ---- agent files ----
    def agent_version(self) -> dict:
        p = Path(self.ctx.paths.agent) / "version.json"
        try:
            st = p.stat()
            key = (st.st_mtime_ns, st.st_size)
        except OSError:
            return {"version": "", "sha256": ""}
        if self._ver_cache[0] != key:
            d = _state.read_json(p, default={}) or {}
            self._ver_cache = (key, {"version": str(d.get("version") or ""), "sha256": str(d.get("sha256") or "")})
        return dict(self._ver_cache[1])

    # ---- routes ----
    def register(self, web) -> None:
        @web.route("POST", "/api/agent/report", max_body=REPORT_MAX)
        def report(req):
            return 200, self.ingest(json_body(req))

        @web.route("POST", "/api/agent/result", max_body=RESULT_BODY_MAX)
        def result(req):
            return 200, self.record_result(json_body(req))

        # ---- remote access (2026-12-14): the app's review buttons and its Settings switch ----
        @web.route("POST", "/api/remote/review", max_body=4096)
        def remote_review(req):
            body = json_body(req)
            try:
                aid = self.queue(body.get("device"), "review",
                                 {"folder": body.get("folder"), "choice": body.get("choice")}, by="owner (app)")
            except ValueError as e:
                raise HttpError(400, str(e))
            except KeyError:
                raise HttpError(404, "unknown computer")
            res = self.wait_result(aid, 25)
            if res is None:
                return 200, {"ok": True, "id": aid, "pending": True,
                             "text": "Sent. The computer does it the next time it checks in (every 15 s)."}
            if not res.get("ok"):
                raise HttpError(409, "the computer answered: " + str(res.get("output") or "failed")[:300])
            return 200, {"ok": True, "id": aid, "text": str(res.get("output") or "done")[:300]}

        @web.route("GET", "/api/remote")
        def remote_get(req):
            s = self.remote_settings()
            pcs = [{"device_id": v["device_id"], "name": v["name"], "computer": v.get("computer"),
                    "enabled": s["pcs"].get(v["device_id"], True)} for v in self.list()]
            try:
                limit = int((req.get("query") or {}).get("limit") or 100)
            except (TypeError, ValueError):
                limit = 100
            return 200, {"ok": True, "enabled": s["enabled"], "pcs": pcs, "log": self.remote_log(limit)}

        @web.route("POST", "/api/remote/settings", max_body=4096)
        def remote_set(req):
            body = json_body(req)
            try:
                if "device" in body:
                    self.set_remote(device=body.get("device"), pc_enabled=bool(body.get("enabled")),
                                    by="owner (app)")
                elif isinstance(body.get("enabled"), bool):
                    self.set_remote(enabled=body["enabled"], by="owner (app)")
                else:
                    raise HttpError(400, "enabled (true/false) is required")
            except KeyError:
                raise HttpError(404, "unknown computer")
            return remote_get(req)

        @web.route("GET", "/api/agents")
        def agents(req):
            views = self.list()
            return 200, {"agents": views, "stale_s": self.stale_s(), "upload_total": progress_total(views)}

        def agent_file(name: str, ctype: str):
            def handler(req):
                p = Path(self.ctx.paths.agent) / name
                if not p.is_file():
                    raise HttpError(404, f"{name} is not on this server")
                ver = self.agent_version()
                headers = {"X-SHA256": ver["sha256"]} if name == "agent.ps1" and ver["sha256"] else None
                return 200, File(p, ctype, headers=headers)
            return handler

        web.add_route("GET", "/agent/agent.ps1", agent_file("agent.ps1", "text/plain; charset=utf-8"))
        web.add_route("GET", "/agent/agent.vbs", agent_file("agent.vbs", "text/plain; charset=utf-8"))

        @web.route("GET", "/agent/version")
        def version(req):
            v = self.agent_version()
            if not v["version"]:
                raise HttpError(404, "no agent version on this server")
            return 200, v


def start(ctx):
    ag = Agents(ctx)
    ctx.agents = ag
    if getattr(ctx, "web", None) is not None:
        ag.register(ctx.web)
    return ag
