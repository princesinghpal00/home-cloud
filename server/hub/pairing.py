"""Add a computer to Home Cloud (spec 6, 3.1-3.3, 3.6; addendum H1, H8, H11).

Join codes (state\\joins.json): 8 characters "K7Q2-M9XD" from an alphabet without 0/O/1/I, valid 30 minutes, single use:
the first device that pairs with a code owns it; only that same device may use it again (a re-paste that repairs a
half-finished run) until it expires. Any other device is refused.

Routes (POSTs need X-HUB: 1, spec 7 web security applies):
  GET  /join                          the "Add a computer" page (templates\\join.html)
  GET  /join/<CODE>.ps1               join.ps1 rendered for that code (or a short script that only prints why not)
  GET  /join/leave.ps1                templates\\leave.ps1 (join.ps1 installs it next to the agent)
  GET  /ignore/<apps|single|files>/<local|shared>.txt   exact template bytes (UTF-8, no BOM, LF)
  POST /api/join/new-code             {"files":true,"apps":false,"apps_path":""} -> {"ok","code","line","url","expires_at"}
  GET  /api/join/code-status?code=    {"code","state":"waiting|used|expired|unknown","expires_at","device_id","name"}
  POST /api/pair                      spec 6.2 step 6 body -> {"ok","server_device_id","server_name","addresses",...}
  POST /api/pair/review               {"device_id","folder","result":"clean|server-wins|mine-win|pending","files":n}
  GET  /api/pair/status?device=<id>   connection, folders, per-folder upload/download, "progress" (H11)
  GET  /api/pair/devices              every joined computer with the same progress block
  POST /api/devices/<id>/remove       unshare + remove from Syncthing + forget (files stay)
CLI: hub.py join-code [--files|--no-files] [--apps|--no-apps] [--apps-path P] [--json]

state\\devices.json = {"schema":1,"devices":{<device_id>: {"name","computer","device_id","folders","seed","paired_at",
  "folder_types","review","detect","code","rejoined_at","keep","keep_requests"}}} (H8). Removed devices are deleted
from it and appended to state\\devices-removed.jsonl. ctx.pairing is the Pairing object.

Home Cloud v2 (U12, addendum v2 H12):
- "keep" = {"apps": [top-level names] | null, "files": [...] | null, "at", "source": "agent|api"}: what that PC keeps
  (downloads and uploads) at the top level of each linked folder. null = unknown: a v1 agent (no keep section, the
  PC syncs everything). Written from the agent's report (hub.clouddrive copies report["keep"] here) and kept on a
  re-join. "keep_requests" = the owner's pending "Keep on this PC" / "Free up space" requests (hub.clouddrive).
- GET /ignore/<kind>/<server|pc|local|shared>.txt: "pc" is the PC variant with the keep section (H12.2), "server"
  (== "local", the v1 name) the mandatory rules only.
- Join defaults: the "files" folder of a new PC is %USERPROFILE%\\Home Cloud (FILES_DIR_NAME; rendered into join.ps1
  as __HC_FILES_DIR__ when the template has it, and returned by POST /api/pair as "files_default").
"""
from __future__ import annotations

import base64
import json
import os
import re
import secrets as _secrets
import threading
import time
import urllib.parse
from pathlib import Path

from . import __version__
from . import state as _state
from .ignore import read_template, valid_keep_name, write_folder_ignores
from .st import STError, versioning_simple
from .stproc import server_versioning
from .web import HttpError, json_body

DEVICE_ID_RE = re.compile(r"^[A-Z2-7]{7}(-[A-Z2-7]{7}){7}$")
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CODE_RE = re.compile(r"^[%s]{4}-[%s]{4}$" % (CODE_ALPHABET, CODE_ALPHABET))
CODE_TTL_S = 30 * 60
KEEP_CODES_S = 7 * 86400
NAME_RE = re.compile(r"^[A-Za-z0-9._ -]{1,64}$")
EXTRA_ID_RE = re.compile(r"^app-[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?$")
WIN_PATH_RE = re.compile(r"^[A-Za-z]:\\")
ADDRESS_RE = re.compile(r"^tcp4?://[A-Za-z0-9.\-]{1,253}:\d{1,5}$")
SHA_RE = re.compile(r"^[0-9A-F]{64}$")
VERSION_RE = re.compile(r"^v?\d+\.\d+\.\d+[0-9A-Za-z.\-]*$")
FOLDER_LABELS = {"apps": "Apps", "files": "Files", "rt": "Reverse Trading"}
FOLDER_KINDS = {"apps": "apps", "files": "files", "rt": "single"}        # ignore template per folder id
KEEP_VERSIONS = {"apps": 10, "files": 5, "rt": 10}
DEFAULT_ADDRESSES = ("tcp://asus.taila43958.ts.net:22000", "tcp://100.85.250.28:22000")
DEFAULT_FQDN = "asus.taila43958.ts.net"
PUBLIC_PORT = 8790                       # the dashboard's tailnet port (the gateway forwards it to the hub)
FQDN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62})(?:\.[a-z0-9](?:[a-z0-9-]{0,62}))+$")
REVIEW_RESULTS = ("clean", "server-wins", "mine-win", "pending")
AGENT_FRESH_S = 45
MAX_EXTRA = 10
# top-level names the hub itself puts into a workspace folder (not the owner's content) - see _has_user_content
HUB_OWNED = {"apps": {"_server", "server-apps.md", "claude.md", "readme - live copies.txt"},
             "files": {".server"}, "rt": set()}
ST_INTERNAL = {".stfolder", ".stignore", ".stglobalignore", ".stversions"}
TEMPLATE_PLACEHOLDERS = ("__HC_CODE__", "__HC_SERVER__", "__HC_ST_SHA256__", "__HC_ST_VERSION__", "__HC_ST_SIZE__",
                         "__HC_WANT_FILES__", "__HC_WANT_APPS__", "__HC_APPS_PATH_B64__", "__HC_EXPIRES__",
                         "__HC_HUB_VERSION__")
# v2: rendered only when the join.ps1 template contains them (the v1 template does not)
OPTIONAL_PLACEHOLDERS = ("__HC_FILES_DIR__",)
# H12.6: the app's own folder on every PC, linked as "files": %USERPROFILE%\Home Cloud
FILES_DIR_NAME = "Home Cloud"
FILES_DEFAULT = "%USERPROFILE%\\" + FILES_DIR_NAME
IGNORE_PARTS = ("local", "shared", "server", "pc")
KEEP_FOLDERS = ("apps", "files")           # folders with a per-PC keep list (H12.2)
KEEP_NAMES_MAX = 20000                     # names per folder kept in devices.json
KEEP_REQUESTS_MAX = 200                    # pending/finished keep requests kept per device


# ---- small helpers ---------------------------------------------------------------------------------------------

def rec_folders(rec) -> dict:
    """A devices.json record's "folders" as a dict. This module writes {"apps","files","rt","extra"} (PC paths or
    None); a list of folder ids (another writer, or a hand-edited file) counts as {id: True}; anything else as {}.
    Integration fix: a list here used to make GET /api/pair/devices and POST /api/join/new-code answer 500."""
    f = rec.get("folders") if isinstance(rec, dict) else None
    if isinstance(f, dict):
        return f
    if isinstance(f, list):
        return {str(x): True for x in f if isinstance(x, str)}
    return {}


def new_code(existing=()) -> str:
    while True:
        raw = "".join(_secrets.choice(CODE_ALPHABET) for _ in range(8))
        code = raw[:4] + "-" + raw[4:]
        if code not in existing:
            return code


def norm_code(code) -> str:
    c = str(code or "").strip().upper()
    return c if CODE_RE.match(c) else ""


def ps_single_quoted_ok(text: str) -> bool:
    return isinstance(text, str) and all(32 <= ord(ch) < 127 and ch != "'" for ch in text)


def slug(text: str, limit: int = 40) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")
    return s[:limit].strip("-")


def safe_dir_name(text: str, limit: int = 60) -> str:
    s = "".join(ch for ch in str(text or "") if ch >= " " and ch not in '<>:"/\\|?*')
    s = s.strip().rstrip(". ")[:limit].rstrip(". ")
    if s.upper() in ("CON", "PRN", "AUX", "NUL") or re.match(r"^(COM|LPT)\d$", s.upper()):
        s = "_" + s
    return s


def clean_name(name, computer) -> str:
    n = str(name or "").strip()
    if NAME_RE.match(n):
        return n
    base = re.sub(r"[^A-Za-z0-9._ -]+", "-", str(computer or "").strip().lower()).strip("- ")[:64]
    return base or "pc"


def human_bytes(n) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" or n >= 10 else f"{n:.1f} {unit}"
        n /= 1000.0
    return f"{n:.1f} TB"


def pct_of(need_bytes, global_bytes, need_items=0) -> float:
    """Byte-weighted percent done (H11): 100 only when nothing at all is left, capped at 99.9 otherwise."""
    nb, gb, ni = int(need_bytes or 0), int(global_bytes or 0), int(need_items or 0)
    if nb <= 0 and ni <= 0:
        return 100.0
    if gb <= 0:
        return 0.0
    p = 100.0 * (1.0 - nb / gb)
    p = int(max(0.0, min(100.0, p)) * 10) / 10.0
    return min(p, 99.9)


def parse_tailscale_status(text: str, port: int) -> dict:
    """`tailscale status --json` -> {"fqdn","name","addresses":[tcp://fqdn:port, tcp://100.x:port]} (or {})."""
    try:
        data = json.loads(text) if text and text.strip() else {}
    except ValueError:
        return {}
    me = data.get("Self") if isinstance(data, dict) else None
    if not isinstance(me, dict):
        return {}
    fqdn = str(me.get("DNSName") or "").rstrip(".").lower()
    name = str(me.get("HostName") or "").strip()
    ips = [str(x) for x in (me.get("TailscaleIPs") or []) if re.match(r"^100\.\d{1,3}\.\d{1,3}\.\d{1,3}$", str(x))]
    addrs = []
    if fqdn and re.match(r"^[a-z0-9.\-]+$", fqdn):
        addrs.append(f"tcp://{fqdn}:{port}")
    for ip in ips[:1]:
        addrs.append(f"tcp://{ip}:{port}")
    if not addrs:
        return {}
    return {"fqdn": fqdn, "name": (fqdn.split(".")[0] if fqdn else name.lower()) or "asus", "addresses": addrs}


def server_fqdn(ctx) -> str:
    """asus's MagicDNS name: hub.json pairing.server_fqdn, else the last `tailscale status` answer the hub saved
    (state\\pairing.json), else DEFAULT_FQDN. Never runs tailscale itself (it is called for every link the hub sends)."""
    names = [str((ctx.conf.get_path("pairing", {}) or {}).get("server_fqdn") or "")]
    try:
        old = (ctx.state.read_json("pairing.json", default={}) or {}).get("last_addresses") or {}
        names.append(str(old.get("fqdn") or "") if isinstance(old, dict) else "")
    except Exception:                         # a garbled pairing.json: fall back to the default name
        pass
    for n in names:
        n = n.strip().rstrip(".").lower()
        if FQDN_RE.match(n):
            return n
    return DEFAULT_FQDN


def public_url(ctx) -> str:
    """The dashboard address the hub hands out (join line, chat links, agent pop-ups): hub.json hub.public_url when
    set, else http://<asus's MagicDNS name>:8790/ (review 2026-12-10, security-2: the single-label "asus" can be
    answered by a LAN DNS suffix with a non-Tailscale address, which the join and the agent now refuse)."""
    u = str(ctx.conf.get_path("hub.public_url", "") or "").strip()
    if not u:
        u = f"http://{server_fqdn(ctx)}:{PUBLIC_PORT}/"
    return u if u.endswith("/") else u + "/"


# ---- the pairing service -------------------------------------------------------------------------------------------

class Pairing:
    def __init__(self, ctx, clock=time.time):
        self.ctx = ctx
        self.clock = clock
        self.log = ctx.logger("pairing")
        self._lock = threading.RLock()
        self._addr_cache: dict = {}

    ts_runner = None                         # tests may set a fake `tailscale` runner here

    def _ts_runner(self):
        """Only the read-only `tailscale status --json` is ever run. A test instance never runs the real exe."""
        if self.ts_runner is not None:
            return self.ts_runner
        if self.ctx.test:
            return None
        runner = getattr(getattr(self.ctx, "tsserve", None), "runner", None)
        if runner is not None:
            return runner
        from .tsserve import RealRunner, TAILSCALE
        return RealRunner(TAILSCALE) if os.path.exists(TAILSCALE) else None

    # -- config --
    def public_url(self) -> str:
        return public_url(self.ctx)

    def server_hostport(self) -> str:
        return urllib.parse.urlsplit(self.public_url()).netloc or f"{DEFAULT_FQDN}:{PUBLIC_PORT}"

    def server_addresses(self) -> dict:
        """{"addresses","fqdn","name","source"} - hub.json pairing.addresses, else live `tailscale status --json`
        (read-only; never in a test instance), else the last good answer, else the spec 3.1 defaults."""
        conf = self.ctx.conf.get_path("pairing", {}) or {}
        port = int(self.ctx.conf.get_path("tailnet.tcp_port", 22000) or 22000)
        fixed = [a for a in (conf.get("addresses") or []) if isinstance(a, str) and ADDRESS_RE.match(a)]
        if fixed:
            return {"addresses": fixed, "fqdn": str(conf.get("server_fqdn") or DEFAULT_FQDN),
                    "name": str(conf.get("server_name") or "asus"), "source": "config"}
        runner = self._ts_runner()
        if runner is not None:
            rc, out, _err = runner(["status", "--json"], timeout=20)
            got = parse_tailscale_status(out, port) if rc == 0 else {}
            if got:
                got["source"] = "tailscale"
                self._addr_cache = dict(got)
                _state.write_json_atomic(self.ctx.paths.state / "pairing.json", {"last_addresses": got,
                                                                                "at": self.clock()})
                return got
            self.log.warning("tailscale status --json gave no usable answer (rc %s)", rc)
        if not self._addr_cache:
            old = (self.ctx.state.read_json("pairing.json", default={}) or {}).get("last_addresses")
            if isinstance(old, dict) and old.get("addresses"):
                self._addr_cache = dict(old)
        if self._addr_cache.get("addresses"):
            return {**self._addr_cache, "source": "cached"}
        return {"addresses": [a.replace(":22000", f":{port}") for a in DEFAULT_ADDRESSES], "fqdn": DEFAULT_FQDN,
                "name": "asus", "source": "default"}

    # -- joins.json --
    def _joins(self) -> dict:
        d = self.ctx.state.read_json("joins.json", default=None)
        if not isinstance(d, dict) or not isinstance(d.get("codes"), dict):
            d = {"schema": 1, "codes": {}}
        return d

    def _update_joins(self, fn) -> dict:
        def wrap(d):
            if not isinstance(d, dict) or not isinstance(d.get("codes"), dict):
                d = {"schema": 1, "codes": {}}
            now = self.clock()
            for c in [c for c, r in d["codes"].items()
                      if not isinstance(r, dict) or now - float(r.get("created") or 0) > KEEP_CODES_S]:
                d["codes"].pop(c, None)
            fn(d)
            return d
        return self.ctx.state.update_json("joins.json", wrap, default={"schema": 1, "codes": {}})

    def create_code(self, files=True, apps=None, apps_path="", by="dashboard") -> dict:
        if apps is None:
            apps = not any(rec_folders(rec).get("apps") for rec in self.devices().values())
        files, apps = bool(files), bool(apps)
        if not files and not apps:
            raise HttpError(400, "tick at least one folder (Files or Apps)")
        apps_path = str(apps_path or "").strip().strip('"')
        if apps_path:
            if not apps:
                apps_path = ""
            elif (len(apps_path) > 400 or not WIN_PATH_RE.match(apps_path)
                  or any(ord(ch) < 32 for ch in apps_path) or ".." in apps_path.replace("\\", "/").split("/")):
                raise HttpError(400, "the apps folder must be a full Windows path like C:\\Users\\me\\Desktop\\APPLICATIONS")
        now = self.clock()
        holder = {}

        def add(d):
            code = new_code(d["codes"].keys())
            d["codes"][code] = {"created": now, "expires_at": now + CODE_TTL_S, "files": files, "apps": apps,
                                "apps_path": apps_path, "by": by, "used_at": None, "used_by": None, "uses": 0,
                                "fetched": 0}
            holder["code"] = code
        self._update_joins(add)
        code = holder["code"]
        url = self.public_url() + f"join/{code}.ps1"
        self.log.info("join code %s created (files=%s apps=%s%s) by %s", code, files, apps,
                      ", apps folder given" if apps_path else "", by)
        return {"ok": True, "code": code, "line": f"irm {url} | iex", "url": url, "expires_at": int(now + CODE_TTL_S),
                "valid_s": CODE_TTL_S, "files": files, "apps": apps, "apps_path": apps_path}

    def code_state(self, code: str, rec: dict | None = None) -> str:
        rec = rec if rec is not None else self._joins()["codes"].get(code)
        if not isinstance(rec, dict):
            return "unknown"
        if self.clock() >= float(rec.get("expires_at") or 0):
            return "expired" if not rec.get("used_by") else "used"
        return "used" if rec.get("used_by") else "waiting"

    def code_status(self, code) -> dict:
        c = norm_code(code)
        rec = self._joins()["codes"].get(c) if c else None
        st = self.code_state(c, rec) if c else "unknown"
        out = {"code": c or str(code or "")[:20], "state": st, "expires_at": None, "device_id": None, "name": None,
               "files": None, "apps": None}
        if isinstance(rec, dict):
            out.update(expires_at=int(rec.get("expires_at") or 0), device_id=rec.get("used_by"),
                       files=rec.get("files"), apps=rec.get("apps"))
            if rec.get("used_by"):
                out["name"] = (self.devices().get(rec["used_by"]) or {}).get("name")
        return out

    def check_code(self, code: str, device_id: str) -> dict:
        """The code record if `device_id` may pair with it now; else HttpError."""
        c = norm_code(code)
        if not c:
            raise HttpError(400, "bad join code")
        rec = self._joins()["codes"].get(c)
        if not isinstance(rec, dict):
            raise HttpError(403, "unknown join code; create a new one on the Home Cloud dashboard")
        if self.clock() >= float(rec.get("expires_at") or 0):
            raise HttpError(403, "this join code has expired (codes last 30 minutes); create a new one")
        used_by = rec.get("used_by")
        if used_by and used_by != device_id:
            raise HttpError(403, "this join code was already used by another computer; create a new one")
        return rec

    def note_fetch(self, code: str) -> None:
        def f(d):
            r = d["codes"].get(code)
            if isinstance(r, dict):
                r["fetched"] = int(r.get("fetched") or 0) + 1
                r["last_fetch"] = self.clock()
        self._update_joins(f)

    # -- devices.json --
    def devices(self) -> dict:
        d = self.ctx.state.read_json(self.ctx.paths.devices_json, default=None)
        if isinstance(d, dict) and isinstance(d.get("devices"), dict):
            return {k: v for k, v in d["devices"].items() if isinstance(v, dict) and DEVICE_ID_RE.match(str(k))}
        return {}

    def _update_devices(self, fn) -> dict:
        def wrap(d):
            if not isinstance(d, dict) or not isinstance(d.get("devices"), dict):
                d = {"schema": 1, "devices": {}}
            fn(d["devices"])
            return d
        return self.ctx.state.update_json(self.ctx.paths.devices_json, wrap, default={"schema": 1, "devices": {}})

    def was_paired_before(self, dev: str) -> bool:
        if dev in self.devices():
            return True
        for rec in self.ctx.state.read_jsonl("devices-removed.jsonl"):
            if isinstance(rec, dict) and rec.get("device_id") == dev:
                return True
        return False

    # -- keep lists (v2 H12.2) --
    @staticmethod
    def clean_keep_names(names) -> list | None:
        """A keep list as stored: valid top-level names (ignore.valid_keep_name), de-duplicated case-insensitively,
        order kept, at most KEEP_NAMES_MAX. None stays None (unknown / v1 agent: the PC syncs everything)."""
        if names is None:
            return None
        if not isinstance(names, (list, tuple)):
            return []
        out, seen = [], set()
        for n in names:
            if not valid_keep_name(n):
                continue
            k = n.lower()
            if k in seen:
                continue
            seen.add(k)
            out.append(n)
            if len(out) >= KEEP_NAMES_MAX:
                break
        return out

    def keep_lists(self, dev: str) -> dict:
        """{"apps": [...]|None, "files": [...]|None, "at", "source"} for a joined device (KeyError if unknown)."""
        rec = self.devices().get(str(dev or "").upper())
        if rec is None:
            raise KeyError(f"unknown device {dev}")
        k = rec.get("keep") if isinstance(rec.get("keep"), dict) else {}
        out = {f: self.clean_keep_names(k.get(f)) if f in k else None for f in KEEP_FOLDERS}
        out["at"] = k.get("at")
        out["source"] = k.get("source")
        return out

    def set_keep_lists(self, dev: str, lists: dict, source: str = "agent") -> bool:
        """Store the keep lists a PC reported (only the folders given; a folder given as None means "unknown"). Returns
        True when devices.json changed. KeyError for an unknown device."""
        dev = str(dev or "").upper()
        if dev not in self.devices():
            raise KeyError(f"unknown device {dev}")
        clean = {f: self.clean_keep_names(lists.get(f)) for f in KEEP_FOLDERS if isinstance(lists, dict) and f in lists}
        changed = {"v": False}

        def f(devs):
            r = devs.get(dev)
            if not isinstance(r, dict):
                return
            k = dict(r.get("keep")) if isinstance(r.get("keep"), dict) else {}
            before = {x: k.get(x) for x in KEEP_FOLDERS}
            k.update(clean)
            if {x: k.get(x) for x in KEEP_FOLDERS} != before or "source" not in k:
                k["at"] = self.clock()
                k["source"] = str(source)[:16]
                r["keep"] = k
                changed["v"] = True
        if clean:
            self._update_devices(f)
        return changed["v"]

    def keep_requests(self, dev: str) -> list:
        rec = self.devices().get(str(dev or "").upper()) or {}
        return [dict(x) for x in (rec.get("keep_requests") or []) if isinstance(x, dict)]

    def update_keep_requests(self, dev: str, fn) -> list:
        """Read-modify-write the device's keep_requests list under the devices.json lock: fn(list) mutates or returns a
        new list. Finished requests beyond KEEP_REQUESTS_MAX (oldest first) are dropped. Returns the new list."""
        dev = str(dev or "").upper()
        holder = {"out": []}

        def f(devs):
            r = devs.get(dev)
            if not isinstance(r, dict):
                raise KeyError(f"unknown device {dev}")
            reqs = [x for x in (r.get("keep_requests") or []) if isinstance(x, dict)]
            res = fn(reqs)
            reqs = res if isinstance(res, list) else reqs
            if len(reqs) > KEEP_REQUESTS_MAX:
                open_ = [x for x in reqs if x.get("state") in ("queued", "sent")]
                closed = [x for x in reqs if x.get("state") not in ("queued", "sent")]
                room = max(0, KEEP_REQUESTS_MAX - len(open_))
                reqs = open_ + (closed[-room:] if room else [])
            r["keep_requests"] = reqs
            holder["out"] = [dict(x) for x in reqs]
        self._update_devices(f)
        return holder["out"]

    # -- rendering --
    def exe_meta(self) -> dict:
        kp = self.ctx.stproc
        if not kp.exe.is_file():
            raise HttpError(503, "syncthing.exe is not on this server yet (run hub.py init)")
        info = kp.exe_info()
        want = str(self.ctx.conf.get_path("syncthing.sha256", "") or "").upper()
        if want and info["sha256"] != want:
            raise HttpError(503, "syncthing.exe on the server changed since hub.py init recorded it; run hub.py init")
        if not SHA_RE.match(info["sha256"] or "") or not VERSION_RE.match(info["version"] or "v0.0.0"):
            raise HttpError(503, "could not read the server's syncthing.exe")
        return info

    def render_join(self, code: str, rec: dict) -> str:
        tpl = (self.ctx.paths.templates / "join.ps1").read_text(encoding="ascii")
        info = self.exe_meta()
        server = self.server_hostport()
        if not re.match(r"^[A-Za-z0-9.\-]{1,253}:\d{1,5}$", server):
            raise HttpError(500, "hub.public_url is not a plain http://host:port/ address")
        apps_path = str(rec.get("apps_path") or "")
        values = {
            "__HC_CODE__": code,
            "__HC_SERVER__": server,
            "__HC_ST_SHA256__": info["sha256"],
            "__HC_ST_VERSION__": info["version"] or "",
            "__HC_ST_SIZE__": str(int(info["size"])),
            "__HC_WANT_FILES__": "1" if rec.get("files", True) else "0",
            "__HC_WANT_APPS__": "1" if rec.get("apps") else "0",
            "__HC_APPS_PATH_B64__": base64.b64encode(apps_path.encode("utf-8")).decode("ascii"),
            "__HC_EXPIRES__": str(int(float(rec.get("expires_at") or 0))),
            "__HC_HUB_VERSION__": __version__,
            "__HC_FILES_DIR__": FILES_DIR_NAME,
        }
        for k, v in values.items():
            if not ps_single_quoted_ok(v):
                raise HttpError(500, f"cannot render {k}")
            tpl = tpl.replace(k, v)
        if "__HC_" in tpl:
            raise HttpError(500, "join.ps1 template has an unknown placeholder")
        tpl.encode("ascii")
        return tpl

    @staticmethod
    def refusal_script(text: str) -> str:
        safe = "".join(ch for ch in text if 32 <= ord(ch) < 127).replace("'", "''")
        return ("# Home Cloud: this join line cannot be used.\r\n"
                f"Write-Host ''\r\nWrite-Host 'Home Cloud: {safe}' -ForegroundColor Red\r\n"
                "Write-Host 'Nothing was changed on this computer.' -ForegroundColor Red\r\nWrite-Host ''\r\n")

    # -- Syncthing side --
    def _st_up(self):
        st = self.ctx.st
        if not getattr(st, "enabled", True) or not st.health():
            raise HttpError(503, "Syncthing on the server is not running right now; try again in a minute")
        return st

    def _folder_cfgs(self, st) -> dict:
        return {f.get("id"): f for f in (st.folders() or []) if isinstance(f, dict) and f.get("id")}

    def _has_user_content(self, fid: str, path: str) -> bool:
        """True when the server copy of a folder holds anything besides Syncthing/hub files (spec 3.6 safety)."""
        kind = "apps" if fid == "apps" else ("files" if fid == "files" else "rt")
        skip = ST_INTERNAL | HUB_OWNED.get(kind, set())
        try:
            with os.scandir(path) as it:
                for e in it:
                    n = e.name.lower()
                    if n in skip or n.startswith("~syncthing~") or n.startswith(".syncthing."):
                        continue
                    return True
        except OSError:
            return False
        return False

    def _ensure_folder(self, st, cfgs: dict, fid: str, label: str) -> str:
        """Make sure the asus side of a folder exists (ignore files first, spec 3.3). Returns its asus path."""
        if fid in cfgs:
            return str(cfgs[fid].get("path") or "")
        p = self.ctx.paths
        if fid in ("apps", "files"):
            added = self.ctx.stproc.ensure_base_folders()
            cfgs.update(self._folder_cfgs(st))
            if fid in cfgs:
                self.log.info("asus folders created: %s", ", ".join(added) or "-")
                return str(cfgs[fid].get("path") or "")
            path = p.apps_ws if fid == "apps" else p.files_ws
            kind, keep = FOLDER_KINDS[fid], KEEP_VERSIONS[fid]
        elif fid == "rt":
            path, kind, keep = p.rt_ws, "single", KEEP_VERSIONS["rt"]
        else:
            path, kind, keep = p.extra_ws / label, "single", 10
        write_folder_ignores(path, kind)
        # v2 H12.5: the server's apps/files folders use the trashcan versioner (30 days); rt/app-* stay as v1
        versioning = server_versioning() if fid in ("apps", "files") else versioning_simple(keep, 30)
        st.add_folder(fid, path, label, "sendreceive", versioning)
        cfgs.update(self._folder_cfgs(st))
        self.log.info("asus folder %s created at %s", fid, path)
        return str(path)

    # -- pair --
    def pair(self, body: dict) -> dict:
        dev = str(body.get("device_id") or "").strip().upper()
        if not DEVICE_ID_RE.match(dev):
            raise HttpError(400, "device_id must look like XXXXXXX-XXXXXXX-... (8 groups of 7)")
        code = norm_code(body.get("code"))
        computer = re.sub(r"[^A-Za-z0-9._ -]+", "", str(body.get("computer") or ""))[:64]
        name = clean_name(body.get("name"), computer)
        folders_in = body.get("folders")
        if not isinstance(folders_in, dict):
            raise HttpError(400, "folders must be an object")
        detect = body.get("detect") if isinstance(body.get("detect"), dict) else {}
        want: dict = {}                      # fid -> (pc path, label)
        for fid in ("apps", "files", "rt"):
            v = folders_in.get(fid)
            if v in (None, ""):
                continue
            if not isinstance(v, str) or len(v) > 400 or not WIN_PATH_RE.match(v) or any(ord(c) < 32 for c in v):
                raise HttpError(400, f"folders.{fid} must be a full Windows path or null")
            want[fid] = (v, FOLDER_LABELS[fid])
        extra = folders_in.get("extra") or {}
        if not isinstance(extra, dict) or len(extra) > MAX_EXTRA:
            raise HttpError(400, f"folders.extra must be an object with at most {MAX_EXTRA} entries")
        for fid, v in extra.items():
            if not EXTRA_ID_RE.match(str(fid)):
                raise HttpError(400, f"bad extra folder id {fid!r} (app-<letters, digits, dashes>)")
            if not isinstance(v, str) or len(v) > 400 or not WIN_PATH_RE.match(v) or any(ord(c) < 32 for c in v):
                raise HttpError(400, f"folders.extra.{fid} must be a full Windows path")
            label = safe_dir_name(Path(v.replace("\\", "/")).name) or fid[4:]
            want[str(fid)] = (v, label)
        if not want:
            raise HttpError(400, "no folders to sync were sent")
        with self._lock:
            rec_code = self.check_code(code, dev)
            if "apps" in want and not rec_code.get("apps"):
                raise HttpError(403, "this join code was made without the Apps folder")
            if "files" in want and not rec_code.get("files", True):
                raise HttpError(403, "this join code was made without the Files folder")
            st = self._st_up()
            me = st.my_id()
            if dev == me:
                raise HttpError(400, "that is the server's own device id")
            known = self.devices()
            first = not any(k != dev for k in known) and not self.was_paired_before(dev)
            cfgs = self._folder_cfgs(st)
            # the device first (so a quick connection is not "unknown device"), then folders
            try:
                st.add_device(dev, name, ("dynamic",))
            except STError as e:
                raise HttpError(502, f"Syncthing on the server refused the new device: {e}") from None
            self._unignore(st, dev)
            try:
                st.dismiss_pending_device(dev)
            except STError:
                pass
            out_folders = []
            types = {}
            for fid, (pc_path, label) in want.items():
                asus_path = self._ensure_folder(st, cfgs, fid, label)
                content = self._has_user_content(fid, asus_path) if asus_path else True
                pc_type = "sendreceive" if (first and not content) else "receiveonly"
                st.share(fid, dev)
                types[fid] = pc_type
                out_folders.append({"id": fid, "label": label if fid.startswith("app-") else FOLDER_LABELS[fid],
                                    "pc_type": pc_type})
            # a re-join with fewer folders: stop sharing the ones it no longer has
            managed = re.compile(r"^(apps|files|rt|app-[a-z0-9-]+)$")
            for fid, f in self._folder_cfgs(st).items():
                if fid in want or not managed.match(str(fid)):
                    continue
                if any(d.get("deviceID") == dev for d in (f.get("devices") or [])):
                    st.unshare(fid, dev)
                    self.log.info("folder %s no longer shared with %s (not in this join)", fid, name)
            now = self.clock()
            prev = known.get(dev) or {}
            seed = bool(first and any(t == "sendreceive" for t in types.values()))
            rec = {"name": name, "computer": computer, "device_id": dev,
                   "folders": {"apps": want.get("apps", (None,))[0], "files": want.get("files", (None,))[0],
                               "rt": want.get("rt", (None,))[0],
                               "extra": {k: v[0] for k, v in want.items() if k.startswith("app-")}},
                   "folder_types": types,
                   "review": {fid: ("pending" if t == "receiveonly" else "not-needed") for fid, t in types.items()},
                   "seed": seed, "paired_at": prev.get("paired_at") or now, "code": code,
                   "detect": _clip_detect(detect)}
            if prev:
                rec["rejoined_at"] = now
                # v2: what this PC keeps survives a re-join (a repair must not turn kept folders cloud-only)
                for k in ("keep", "keep_requests"):
                    if k in prev:
                        rec[k] = prev[k]
            self._update_devices(lambda devs: devs.__setitem__(dev, rec))

            def mark(d):
                r = d["codes"].get(code)
                if isinstance(r, dict):
                    r["used_at"] = r.get("used_at") or now
                    r["used_by"] = dev
                    r["uses"] = int(r.get("uses") or 0) + 1
            self._update_joins(mark)
        addr = self.server_addresses()
        warnings = []
        if not self.ctx.test and not self.ctx.conf.get_path("tailnet.tcp_approved", False) \
                and addr.get("source") != "config":
            warnings.append("asus does not publish its sync port on the tailnet yet; files start moving once the "
                            "owner runs 'hub.py serve-tcp on' on asus.")
        self.log.info("paired %s (%s, %s): %s%s", name, computer or "?", dev[:7],
                      ", ".join(f"{f['id']}={f['pc_type']}" for f in out_folders), " (re-join)" if prev else "")
        self._chat(f"{name} joined Home Cloud ({', '.join(f['label'] for f in out_folders)})."
                   if not prev else f"{name} ran the join line again (repair); its folders start receive-only "
                                    f"until it has caught up.")
        prev_keep = prev.get("keep") if isinstance(prev.get("keep"), dict) else {}
        return {"ok": True, "server_device_id": me, "server_name": addr.get("name") or "asus",
                "server_fqdn": addr.get("fqdn") or DEFAULT_FQDN, "addresses": list(addr["addresses"]),
                "folders": out_folders, "seed": seed, "rejoin": bool(prev), "name": name,
                "hub_version": __version__, "warnings": warnings,
                # v2 (H12.2 / H12.6): the PC writes the "pc" ignore variant (keep section) and links its own
                # %USERPROFILE%\Home Cloud as "files"; a re-join gets back the keep lists the hub knew
                "ignore_variant": "pc", "files_default": FILES_DEFAULT, "files_dir_name": FILES_DIR_NAME,
                "keep": {f: self.clean_keep_names(prev_keep.get(f)) for f in KEEP_FOLDERS if f in prev_keep}}

    def _unignore(self, st, dev: str) -> None:
        try:
            cfg = st.config()
        except STError:
            return
        ign = cfg.get("remoteIgnoredDevices") or []
        if any(d.get("deviceID") == dev for d in ign):
            cfg["remoteIgnoredDevices"] = [d for d in ign if d.get("deviceID") != dev]
            st.put_config(cfg)
            self.log.info("device %s was on the ignore list; removed from it because it joined", dev[:7])

    def _chat(self, text: str) -> None:
        chat = getattr(self.ctx, "chat", None)
        if chat is None:
            return
        try:
            chat.post("hub", "info", text)
        except Exception as e:                       # chat is another unit's module: never fail pairing for it
            self.log.warning("could not post to chat: %s", e)

    # -- review (spec 3.6) --
    def review(self, body: dict) -> dict:
        dev = str(body.get("device_id") or "").strip().upper()
        fid = str(body.get("folder") or "")
        result = str(body.get("result") or "")
        if not DEVICE_ID_RE.match(dev):
            raise HttpError(400, "bad device_id")
        if result not in REVIEW_RESULTS:
            raise HttpError(400, f"result must be one of {', '.join(REVIEW_RESULTS)}")
        try:
            files = max(0, min(10_000_000, int(body.get("files") or 0)))
        except (TypeError, ValueError):
            files = 0
        with self._lock:
            known = self.devices()
            rec = known.get(dev)
            if rec is None:
                raise HttpError(404, "unknown device")
            if fid not in (rec.get("folder_types") or {}):
                raise HttpError(404, "that folder is not shared with this computer")

            def f(devs):
                r = devs.get(dev)
                if not isinstance(r, dict):
                    return
                r.setdefault("review", {})[fid] = result
                r.setdefault("review_files", {})[fid] = files
                r.setdefault("review_at", {})[fid] = self.clock()
                if result in ("clean", "server-wins", "mine-win"):
                    r.setdefault("folder_types", {})[fid] = "sendreceive"
            self._update_devices(f)
        self.log.info("review of %s on %s: %s (%d files)", fid, rec.get("name"), result, files)
        if result == "mine-win" and files:
            self._chat(f"{rec.get('name')}: kept its own copy of {files} file(s) in {fid}; they are being sent "
                       f"to the server.")
        return {"ok": True, "device_id": dev, "folder": fid, "result": result}

    # -- remove --
    def remove(self, dev: str) -> dict:
        dev = str(dev or "").strip().upper()
        if not DEVICE_ID_RE.match(dev):
            raise HttpError(400, "bad device id")
        with self._lock:
            known = self.devices()
            rec = known.get(dev)
            st = self.ctx.st
            in_st = False
            unshared = []
            st_error = ""
            try:
                if st.health():
                    for fid, f in self._folder_cfgs(st).items():
                        if any(d.get("deviceID") == dev for d in (f.get("devices") or [])):
                            st.unshare(fid, dev)
                            unshared.append(fid)
                    if any(d.get("deviceID") == dev for d in st.devices()):
                        in_st = True
                        st.remove_device(dev)
                else:
                    st_error = "Syncthing on the server is not running; the device stays in its config until "\
                               "the next removal"
            except STError as e:
                st_error = str(e)
            if rec is None and not in_st and not unshared:
                raise HttpError(404, "unknown device")
            if rec is not None:
                self._update_devices(lambda devs: devs.pop(dev, None))
            now = self.clock()
            self.ctx.state.append_jsonl("devices-removed.jsonl",
                                        {"device_id": dev, "name": (rec or {}).get("name"),
                                         "computer": (rec or {}).get("computer"), "removed_at": now,
                                         "unshared": unshared, "record": rec})
        name = (rec or {}).get("name") or dev[:7]
        self.log.info("removed %s (%s); unshared %s%s", name, dev[:7], ", ".join(unshared) or "-",
                      f"; {st_error}" if st_error else "")
        self._chat(f"{name} was removed from Home Cloud. Its files stay where they are.")
        return {"ok": True, "removed": dev, "name": name, "unshared": unshared, "syncthing_error": st_error}

    # -- status / progress (H11 server view) --
    def _connections(self, st) -> dict:
        try:
            return (st.connections() or {}).get("connections") or {}
        except STError:
            return {}

    def device_view(self, dev: str, rec: dict | None = None, st=None, conns=None, cfgs=None) -> dict:
        rec = rec if rec is not None else self.devices().get(dev)
        st = st if st is not None else self.ctx.st
        up = bool(st.health()) if getattr(st, "enabled", True) else False
        conns = conns if conns is not None else (self._connections(st) if up else {})
        cfgs = cfgs if cfgs is not None else (self._folder_cfgs(st) if up else {})
        conn = conns.get(dev) or {}
        out = {"device_id": dev, "name": (rec or {}).get("name") or dev[:7], "computer": (rec or {}).get("computer"),
               "known": rec is not None, "paired_at": (rec or {}).get("paired_at"), "seed": (rec or {}).get("seed"),
               "syncthing_up": up, "connected": bool(conn.get("connected")), "address": conn.get("address") or "",
               "paused": bool(conn.get("paused")), "folders": [], "review": (rec or {}).get("review") or {}}
        up_tot = {"items": 0, "bytes": 0, "global": 0, "known": False}
        dn_tot = {"items": 0, "bytes": 0, "global": 0, "known": False}
        types = (rec or {}).get("folder_types") or {}
        for fid, f in cfgs.items():
            if not any(d.get("deviceID") == dev for d in (f.get("devices") or [])):
                continue
            fo = {"id": fid, "label": f.get("label") or fid, "pc_type": types.get(fid), "state": "",
                  "upload": None, "download": None}
            try:
                s = st.db_status(fid) or {}
                fo["state"] = str(s.get("state") or "")
                ni = int(s.get("needFiles") or 0) + int(s.get("needDeletes") or 0)
                nb = int(s.get("needBytes") or 0)
                gb = int(s.get("globalBytes") or 0)
                fo["server"] = {"state": fo["state"], "local_files": int(s.get("localFiles") or 0),
                                "local_bytes": int(s.get("localBytes") or 0),
                                "global_files": int(s.get("globalFiles") or 0), "global_bytes": gb,
                                "need_files": int(s.get("needFiles") or 0), "need_bytes": nb,
                                "pull_errors": int(s.get("pullErrors") or 0)}
                fo["upload"] = {"need_items": ni, "need_bytes": nb, "need_deletes": int(s.get("needDeletes") or 0),
                                "pct": pct_of(nb, gb, ni)}
                up_tot["items"] += ni
                up_tot["bytes"] += nb
                up_tot["global"] += gb
                up_tot["known"] = True
            except STError:
                pass
            try:
                c = st.completion(fid, dev) or {}
                ni = int(c.get("needItems") or 0) + int(c.get("needDeletes") or 0)
                nb = int(c.get("needBytes") or 0)
                gb = int(c.get("globalBytes") or 0)
                rs = str(c.get("remoteState") or "")
                pct = pct_of(nb, gb, ni) if rs != "unknown" or out["connected"] else None
                fo["download"] = {"need_items": ni, "need_bytes": nb, "pct": pct, "remote_state": rs,
                                  "completion": c.get("completion")}
                dn_tot["items"] += ni
                dn_tot["bytes"] += nb
                dn_tot["global"] += gb
                dn_tot["known"] = True
            except STError:
                pass
            out["folders"].append(fo)
        server_prog = {"upload_items": up_tot["items"], "upload_bytes": up_tot["bytes"],
                       "upload_pct": pct_of(up_tot["bytes"], up_tot["global"], up_tot["items"]) if up_tot["known"]
                       else None, "upload_rate_bps": None, "upload_eta_s": None,
                       "upload_global_bytes": up_tot["global"],
                       "download_items": dn_tot["items"], "download_bytes": dn_tot["bytes"],
                       "download_pct": pct_of(dn_tot["bytes"], dn_tot["global"], dn_tot["items"]) if dn_tot["known"]
                       else None, "download_rate_bps": None, "download_eta_s": None, "source": "server"}
        prog = server_prog
        agents = getattr(self.ctx, "agents", None)
        if agents is not None:
            try:
                a = agents.get(dev)
            except Exception:
                a = None
            if isinstance(a, dict) and isinstance(a.get("progress"), dict):
                age = a.get("report_age_s")
                if age is None and a.get("at"):
                    age = self.clock() - float(a["at"])
                if age is not None and float(age) <= AGENT_FRESH_S:
                    prog = dict(a["progress"])
                    prog["source"] = "agent"
                    prog["report_age_s"] = round(float(age), 1)
                    out["agent"] = {"state": a.get("state"), "detail": a.get("detail"),
                                    "version": a.get("agent_version")}
        out["progress"] = prog
        out["server_view"] = server_prog
        out["text"] = progress_text(prog, out["connected"])
        return out

    def status(self, dev: str) -> dict:
        dev = str(dev or "").strip().upper()
        if not DEVICE_ID_RE.match(dev):
            raise HttpError(400, "device must be a Syncthing device id")
        rec = self.devices().get(dev)
        if rec is None:
            raise HttpError(404, "unknown device (not joined)")
        v = self.device_view(dev, rec)
        v["ok"] = True
        return v

    def devices_view(self) -> dict:
        st = self.ctx.st
        up = bool(st.health()) if getattr(st, "enabled", True) else False
        conns = self._connections(st) if up else {}
        cfgs = self._folder_cfgs(st) if up else {}
        devs = self.devices()
        rows = [self.device_view(d, r, st, conns, cfgs) for d, r in sorted(devs.items(),
                                                                            key=lambda kv: kv[1].get("paired_at") or 0)]
        return {"ok": True, "syncthing_up": up, "devices": rows,
                "apps_taken": any(rec_folders(r).get("apps") for r in devs.values()),
                "upload_total": upload_total(rows)}


def upload_total(rows: list) -> dict:
    """H11 total "files left to upload" to asus over all computers. The server view of a folder (asus's own need) is
    the same for every computer sharing it, so each folder counts once; when fresh agent reports add up to more
    (asus has not seen a computer's index yet) their sum is used instead. Never double counts a folder."""
    per_folder: dict = {}
    for r in rows:
        for fo in r.get("folders") or []:
            upl, srv = fo.get("upload"), fo.get("server") or {}
            if upl and fo["id"] not in per_folder:
                per_folder[fo["id"]] = (int(upl.get("need_items") or 0), int(upl.get("need_bytes") or 0),
                                        int(srv.get("global_bytes") or 0))
    s_items = sum(v[0] for v in per_folder.values())
    s_bytes = sum(v[1] for v in per_folder.values())
    glob = sum(v[2] for v in per_folder.values())
    agent_rows = [r["progress"] for r in rows if (r.get("progress") or {}).get("source") == "agent"]
    a_items = sum(int(p.get("upload_items") or 0) for p in agent_rows)
    a_bytes = sum(int(p.get("upload_bytes") or 0) for p in agent_rows)
    items, nbytes, source = s_items, s_bytes, "server"
    if (a_bytes, a_items) > (s_bytes, s_items):
        items, nbytes, source = a_items, a_bytes, "agent"
    etas = [int(p["upload_eta_s"]) for p in agent_rows if p.get("upload_eta_s")]
    return {"items": items, "bytes": nbytes, "pct": pct_of(nbytes, max(glob, nbytes), items),
            "eta_s": max(etas) if etas and (items or nbytes) else None, "source": source}


def progress_text(p: dict, connected: bool) -> str:
    if not isinstance(p, dict):
        return ""
    ub, ui = int(p.get("upload_bytes") or 0), int(p.get("upload_items") or 0)
    db, di = int(p.get("download_bytes") or 0), int(p.get("download_items") or 0)
    parts = []
    if ub > 0 or ui > 0:
        s = f"Uploading {ui} file{'s' if ui != 1 else ''}, {human_bytes(ub)} left"
        if p.get("upload_pct") is not None:
            s += f", {p['upload_pct']:g}%"
        if p.get("upload_eta_s"):
            s += f", ~{_eta(p['upload_eta_s'])}"
        parts.append(s)
    if db > 0 or di > 0:
        s = f"downloading {di} file{'s' if di != 1 else ''}, {human_bytes(db)} left"
        if p.get("download_pct") is not None:
            s += f", {p['download_pct']:g}%"
        parts.append(s)
    if not parts:
        return "All synced" if connected else "Not connected"
    t = "; ".join(parts)
    return t[0].upper() + t[1:] + ("" if connected else " (waiting for the computer)")


def _eta(s) -> str:
    s = int(s or 0)
    if s < 90:
        return f"{s} s"
    if s < 5400:
        return f"{round(s / 60)} min"
    return f"{s / 3600:.1f} h"


def _clip_detect(d: dict) -> dict:
    """Keep the detect block small and plain (it is informational only)."""
    out = {}
    for k, v in list((d or {}).items())[:20]:
        k = str(k)[:40]
        if isinstance(v, (bool, int, float)) or v is None:
            out[k] = v
        elif isinstance(v, str):
            out[k] = v[:300]
        elif isinstance(v, list):
            out[k] = [str(x)[:120] for x in v[:30]]
    return out


# ---- routes ----------------------------------------------------------------------------------------------------------

def register(ctx, pg: Pairing) -> None:
    web = ctx.web

    @web.route("GET", "/join")
    def join_page(req):
        p = ctx.paths.templates / "join.html"
        if not p.is_file():
            raise HttpError(404, "join.html is missing")
        return 200, p.read_bytes(), "text/html; charset=utf-8"

    @web.route("GET", "/join/leave.ps1")
    def leave_script(req):
        p = ctx.paths.templates / "leave.ps1"
        if not p.is_file():
            raise HttpError(404, "leave.ps1 is missing")
        return 200, p.read_bytes(), "text/plain; charset=utf-8"

    @web.route("GET", "/join/<name>")
    def join_script(req):
        name = req["params"]["name"]
        if not name.lower().endswith(".ps1"):
            raise HttpError(404, "not found")
        code = norm_code(name[:-4])
        hdr = {"X-HomeCloud-Join": ""}
        if not code:
            hdr["X-HomeCloud-Join"] = "bad-code"
            return 200, pg.refusal_script("that is not a join code. Create one on the Home Cloud dashboard "
                                          "(Computers > Add a computer)."), "text/plain; charset=utf-8", hdr
        rec = pg._joins()["codes"].get(code)
        state = pg.code_state(code, rec)
        if state == "unknown":
            hdr["X-HomeCloud-Join"] = "unknown"
            return 200, pg.refusal_script("this join code is not known. Create a new one on the Home Cloud "
                                          "dashboard."), "text/plain; charset=utf-8", hdr
        if pg.clock() >= float(rec.get("expires_at") or 0):
            hdr["X-HomeCloud-Join"] = "expired"
            return 200, pg.refusal_script("this join code has expired (codes last 30 minutes). Create a new one "
                                          "on the Home Cloud dashboard."), "text/plain; charset=utf-8", hdr
        hdr["X-HomeCloud-Join"] = state
        try:
            text = pg.render_join(code, rec)
        except HttpError as e:
            hdr["X-HomeCloud-Join"] = "server-not-ready"
            return 200, pg.refusal_script(e.message), "text/plain; charset=utf-8", hdr
        pg.note_fetch(code)
        return 200, text, "text/plain; charset=utf-8", hdr

    @web.route("GET", "/ignore/<kind>/<part>")
    def ignore_file(req):
        kind = req["params"]["kind"]
        part = req["params"]["part"]
        if kind not in ("apps", "single", "files") or not part.endswith(".txt") or part[:-4] not in IGNORE_PARTS:
            raise HttpError(404, "not found")
        return 200, read_template(kind, part[:-4]), "text/plain; charset=utf-8"

    @web.route("POST", "/api/join/new-code", max_body=8192)
    def new_code_route(req):
        b = json_body(req)
        files = b.get("files", True)
        apps = b.get("apps") if "apps" in b else None
        if not isinstance(files, bool) or (apps is not None and not isinstance(apps, bool)):
            raise HttpError(400, "files and apps must be true or false")
        ap = b.get("apps_path") or ""
        if not isinstance(ap, str):
            raise HttpError(400, "apps_path must be text")
        return 200, pg.create_code(files, apps, ap)

    @web.route("GET", "/api/join/code-status")
    def code_status_route(req):
        return 200, pg.code_status(req["query"].get("code"))

    @web.route("POST", "/api/pair", max_body=64 * 1024)
    def pair_route(req):
        return 200, pg.pair(json_body(req))

    @web.route("POST", "/api/pair/review", max_body=8192)
    def review_route(req):
        return 200, pg.review(json_body(req))

    @web.route("GET", "/api/pair/status")
    def pair_status_route(req):
        return 200, pg.status(req["query"].get("device") or "")

    @web.route("GET", "/api/pair/devices")
    def pair_devices_route(req):
        return 200, pg.devices_view()

    @web.route("POST", "/api/devices/<id>/remove", max_body=8192)
    def remove_route(req):
        return 200, pg.remove(req["params"]["id"])


# ---- module contract -----------------------------------------------------------------------------------------------

def start(ctx):
    pg = Pairing(ctx)
    ctx.pairing = pg
    if getattr(ctx, "web", None) is not None:
        register(ctx, pg)
    return pg


def cli(argv, ctx) -> int:
    """hub.py join-code [--files|--no-files] [--apps|--no-apps] [--apps-path P] [--json]"""
    args = list(argv[1:])
    files, apps, apps_path, as_json = True, None, "", False
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--files":
            files = True
        elif a == "--no-files":
            files = False
        elif a == "--apps":
            apps = True
        elif a == "--no-apps":
            apps = False
        elif a == "--apps-path" and i + 1 < len(args):
            i += 1
            apps_path = args[i]
            apps = True if apps is None else apps
        elif a.startswith("--apps-path="):
            apps_path = a.split("=", 1)[1]
            apps = True if apps is None else apps
        elif a == "--json":
            as_json = True
        else:
            print(f"join-code: unknown option {a!r}\nusage: hub.py join-code [--files|--no-files] "
                  f"[--apps|--no-apps] [--apps-path P] [--json]")
            return 2
        i += 1
    pg = Pairing(ctx)
    try:
        r = pg.create_code(files, apps, apps_path, by="cli")
    except HttpError as e:
        print(f"join-code: {e.message}")
        return 1
    if as_json:
        print(json.dumps(r))
        return 0
    folders = ", ".join(n for n, on in (("Files", r["files"]), ("Apps", r["apps"])) if on)
    print("On the new computer: install Tailscale and sign in with your account, open PowerShell (not as admin), "
          "paste this line:")
    print("")
    print("  " + r["line"])
    print("")
    print(f"Folders: {folders}. Valid 30 minutes, once (until "
          f"{time.strftime('%H:%M', time.localtime(r['expires_at']))}).")
    return 0


CLI = {"join-code": cli}
