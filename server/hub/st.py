"""Syncthing REST client (spec 9/U4 "ST") and offline config.xml edits (spec 3.1).

All calls go straight to http://<gui> (never through a proxy) with the X-API-Key header. Results are parsed JSON.
"""
from __future__ import annotations

import json
import re
import secrets as _secrets
import string
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class STError(Exception):
    def __init__(self, status: int, text: str):
        super().__init__(f"Syncthing {status}: {text}" if status else f"Syncthing: {text}")
        self.status = status
        self.text = text


class STDown(STError, ConnectionError):
    def __init__(self, text: str = "not reachable"):
        STError.__init__(self, 0, text)


class STAuthError(STError):
    pass


# ---- "waiting", not broken ---------------------------------------------------------------------------------------
# Pull errors Syncthing reports while the only PC that has a file is offline (or went away mid-transfer). They clear by
# themselves when that PC comes back, so they are "waiting for <PC>", not a problem for the owner or the doctor.
WAITING_ERROR_RE = re.compile(r"(?i)no connected device has the required version|peers who had this file went away"
                              r"|connection closed|device disconnected")


def only_waiting_errors(errors) -> bool:
    """True when there is at least one folder error and every one of them is a "the source PC is offline" error."""
    errs = [e for e in (errors or []) if isinstance(e, dict)]
    return bool(errs) and all(WAITING_ERROR_RE.search(str(e.get("error") or "")) for e in errs)


def offline_sharers(folder_cfg: dict, connections: dict, my_id: str = "") -> list:
    """Device ids that share this folder and are not connected now (connections = /rest/system/connections)."""
    conns = (connections or {}).get("connections") or {}
    out = []
    for d in folder_cfg.get("devices") or []:
        dev = d.get("deviceID") if isinstance(d, dict) else None
        if dev and dev != my_id and not (conns.get(dev) or {}).get("connected"):
            out.append(dev)
    return out


# ---- spec 3.1 options ----------------------------------------------------------------------------------------

def options_31(listen: str, max_kbps: int = 4000, pc: bool = False) -> dict:
    """The exact spec 3.1 option values, with REST (JSON) names."""
    o = {"globalAnnounceEnabled": False, "localAnnounceEnabled": False, "relaysEnabled": False, "natEnabled": False,
         "crashReportingEnabled": False, "startBrowser": False, "announceLANAddresses": False,
         "urAccepted": -1, "autoUpgradeIntervalH": 0, "stunKeepaliveStartS": 0, "setLowPriority": True,
         "minHomeDiskFree": {"value": 5, "unit": "%"},
         "maxSendKbps": int(max_kbps), "maxRecvKbps": int(max_kbps), "limitBandwidthInLan": True,
         "listenAddresses": [listen]}
    if pc:
        o["reconnectionIntervalS"] = 10
    return o


FOLDER_32 = {"fsWatcherEnabled": True, "fsWatcherDelayS": 2, "rescanIntervalS": 3600, "maxConflicts": 10,
             "minDiskFree": {"value": 5, "unit": "%"}, "caseSensitiveFS": False, "junctionsAsDirs": False}

# Pull order per folder (the owner, 2026-12-14: "updates to Reverse Trading are synced first"). Syncthing cannot rank
# one path above another inside a folder, but it can take the smallest waiting files first: app code (Reverse
# Trading's .py/.js files, a few KB each) then goes ahead of the music, books and pictures in the same Apps folder,
# so a code change reaches asus (and its tested deploy) even while a big file is still on its way.
FOLDER_ORDER = {"apps": "smallestFirst", "rt": "smallestFirst"}


def versioning_simple(keep: int, days: int) -> dict:
    return {"type": "simple", "params": {"keep": str(int(keep)), "cleanoutDays": str(int(days))},
            "cleanupIntervalS": 3600}


def versioning_trashcan(days: int) -> dict:
    return {"type": "trashcan", "params": {"cleanoutDays": str(int(days))}, "cleanupIntervalS": 3600}


def new_apikey(n: int = 32) -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(_secrets.choice(alphabet) for _ in range(n))


def new_password(n: int = 24) -> str:
    return new_apikey(n)


def _xml_bool(v: bool) -> str:
    return "true" if v else "false"


def apply_options_xml(config_xml, gui: str, listen: str, apikey: str, max_kbps: int = 4000, pc: bool = False) -> list:
    """Edit config.xml while Syncthing is stopped: the 3.1 options, the GUI address (127.0.0.1, no TLS) and our API
    key. Returns a list of what changed ("" list = already right). Writes atomically, keeps CRLF if the file had it."""
    from .state import write_bytes_atomic
    p = Path(config_xml)
    raw = p.read_bytes()
    crlf = b"\r\n" in raw
    tree = ET.ElementTree(ET.fromstring(raw))
    root = tree.getroot()
    changed = []

    def child(parent, tag):
        el = parent.find(tag)
        if el is None:
            el = ET.SubElement(parent, tag)
        return el

    def set_text(parent, tag, value, label=None):
        el = child(parent, tag)
        if (el.text or "") != value:
            changed.append(f"{label or tag}: {el.text!r} -> {value!r}" if tag not in ("apikey",) else "apikey")
            el.text = value

    opts = child(root, "options")
    for k, v in options_31(listen, max_kbps, pc).items():
        if k == "listenAddresses":
            cur = [e.text for e in opts.findall("listenAddress")]
            if cur != v:
                for e in opts.findall("listenAddress"):
                    opts.remove(e)
                for i, addr in enumerate(v):
                    e = ET.Element("listenAddress")
                    e.text = addr
                    opts.insert(i, e)
                changed.append(f"listenAddress: {cur} -> {v}")
        elif k == "minHomeDiskFree":
            el = child(opts, "minHomeDiskFree")
            if el.get("unit") != v["unit"] or (el.text or "").strip() != str(v["value"]):
                changed.append(f"minHomeDiskFree: {el.text}{el.get('unit')} -> {v['value']}{v['unit']}")
                el.set("unit", v["unit"])
                el.text = str(v["value"])
        elif isinstance(v, bool):
            set_text(opts, k, _xml_bool(v))
        else:
            set_text(opts, k, str(v))
    g = child(root, "gui")
    if g.get("enabled") != "true":
        g.set("enabled", "true")
        changed.append("gui.enabled")
    if g.get("tls") != "false":
        g.set("tls", "false")
        changed.append("gui.tls")
    set_text(g, "address", gui, "gui.address")
    set_text(g, "apikey", apikey)
    if changed:
        ET.indent(tree, space="    ")
        data = ET.tostring(root, encoding="unicode", short_empty_elements=False) + "\n"
        if crlf:
            data = data.replace("\r\n", "\n").replace("\n", "\r\n")
        write_bytes_atomic(p, data.encode("utf-8"))
    return changed


def read_xml_apikey(config_xml) -> str:
    try:
        root = ET.fromstring(Path(config_xml).read_bytes())
    except (OSError, ET.ParseError):
        return ""
    el = root.find("gui/apikey")
    return (el.text or "").strip() if el is not None else ""


def read_xml_gui(config_xml) -> str:
    try:
        root = ET.fromstring(Path(config_xml).read_bytes())
    except (OSError, ET.ParseError):
        return ""
    el = root.find("gui/address")
    return (el.text or "").strip() if el is not None else ""


def check_options_dict(opts: dict, listen: str, max_kbps: int = 4000, pc: bool = False) -> list:
    """Mismatches between a REST options dict and the 3.1 values."""
    bad = []
    for k, v in options_31(listen, max_kbps, pc).items():
        cur = opts.get(k)
        if k == "minHomeDiskFree":
            if not isinstance(cur, dict) or cur.get("unit") != "%" or float(cur.get("value", -1)) != 5:
                bad.append(f"{k}={cur!r}")
        elif cur != v:
            bad.append(f"{k}={cur!r} (want {v!r})")
    return bad


# ---- client -------------------------------------------------------------------------------------------------------

class ST:
    def __init__(self, gui: str, apikey_fn=None, timeout: float = 15.0, listen: str = "", max_kbps: int = 4000):
        self.gui = gui or ""
        self.enabled = bool(gui)
        self._apikey_fn = apikey_fn or (lambda: "")
        self.timeout = timeout
        self.listen = listen
        self.max_kbps = max_kbps
        self.blocked = ""            # set by the keeper when something else answers on the port

    @property
    def base(self) -> str:
        return f"http://{self.gui}"

    # -- raw --
    def _call(self, method: str, path: str, body=None, params=None, timeout=None, auth: bool = True):
        if not self.enabled:
            raise STDown("Syncthing is disabled for this instance")
        if self.blocked and auth:
            raise STDown(self.blocked)
        url = self.base + path
        if params:
            q = {k: v for k, v in params.items() if v is not None}
            if q:
                url += "?" + urllib.parse.urlencode(q)
        data = None
        headers = {"Accept": "application/json"}
        if auth:
            headers["X-API-Key"] = self._apikey_fn() or ""
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with _OPENER.open(req, timeout=timeout or self.timeout) as r:
                raw = r.read()
                ctype = r.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            text = ""
            try:
                text = e.read().decode("utf-8", "replace").strip()[:500]
            except Exception:
                pass
            if e.code in (401, 403):
                raise STAuthError(e.code, text or "unauthorized") from None
            raise STError(e.code, text or e.reason) from None
        except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as e:
            raise STDown(f"{type(e).__name__}: {getattr(e, 'reason', e)}") from None
        if not raw:
            return None
        if "json" in ctype or raw[:1] in (b"{", b"["):
            try:
                return json.loads(raw.decode("utf-8"))
            except ValueError:
                pass
        return raw.decode("utf-8", "replace")

    def get(self, path, params=None, timeout=None):
        return self._call("GET", path, params=params, timeout=timeout)

    def post(self, path, body=None, params=None, timeout=None):
        return self._call("POST", path, body=body, params=params, timeout=timeout)

    def put(self, path, body=None, params=None, timeout=None):
        return self._call("PUT", path, body=body, params=params, timeout=timeout)

    def patch(self, path, body=None, params=None, timeout=None):
        return self._call("PATCH", path, body=body, params=params, timeout=timeout)

    def delete(self, path, params=None, timeout=None):
        return self._call("DELETE", path, params=params, timeout=timeout)

    # -- system --
    def health(self) -> bool:
        if not self.enabled:
            return False
        try:
            r = self._call("GET", "/rest/noauth/health", timeout=5, auth=False)
            return isinstance(r, dict) and r.get("status") == "OK"
        except STError:
            return False

    def ping(self) -> bool:
        try:
            r = self.get("/rest/system/ping", timeout=5)
            return isinstance(r, dict) and r.get("ping") == "pong"
        except STError:
            return False

    def status(self) -> dict:
        return self.get("/rest/system/status")

    def version(self) -> dict:
        return self.get("/rest/system/version")

    def my_id(self) -> str:
        return str(self.status().get("myID", ""))

    def connections(self) -> dict:
        return self.get("/rest/system/connections")

    def system_error(self) -> dict:
        return self.get("/rest/system/error")

    def restart(self):
        return self.post("/rest/system/restart")

    def shutdown(self):
        return self.post("/rest/system/shutdown")

    # -- config --
    def config(self) -> dict:
        return self.get("/rest/config")

    def put_config(self, cfg: dict):
        return self.put("/rest/config", cfg)

    def options(self) -> dict:
        return self.get("/rest/config/options")

    def patch_options(self, d: dict):
        return self.patch("/rest/config/options", d)

    def gui_config(self) -> dict:
        return self.get("/rest/config/gui")

    def apply_options(self, pc: bool = False, listen: str | None = None) -> list:
        """PATCH the 3.1 options if any differ. Returns the mismatches that were fixed."""
        listen = listen or self.listen
        bad = check_options_dict(self.options(), listen, self.max_kbps, pc)
        if bad:
            self.patch_options(options_31(listen, self.max_kbps, pc))
        return bad

    def check_options(self, pc: bool = False, listen: str | None = None) -> list:
        return check_options_dict(self.options(), listen or self.listen, self.max_kbps, pc)

    def restart_required(self) -> bool:
        r = self.get("/rest/config/restart-required")
        return bool(r.get("requiresRestart")) if isinstance(r, dict) else False

    def folders(self) -> list:
        return self.get("/rest/config/folders") or []

    def folder(self, fid: str) -> dict:
        return self.get(f"/rest/config/folders/{urllib.parse.quote(fid, safe='')}")

    def devices(self) -> list:
        return self.get("/rest/config/devices") or []

    def device(self, dev: str) -> dict:
        return self.get(f"/rest/config/devices/{urllib.parse.quote(dev, safe='')}")

    def add_device(self, dev: str, name: str, addresses=("dynamic",), **extra):
        d = self.get("/rest/config/defaults/device") or {}
        d.update({"deviceID": dev, "name": name, "addresses": list(addresses), "autoAcceptFolders": False,
                  "introducer": False})
        d.update(extra)
        return self.post("/rest/config/devices", d)

    def remove_device(self, dev: str):
        return self.delete(f"/rest/config/devices/{urllib.parse.quote(dev, safe='')}")

    def add_folder(self, fid: str, path, label: str, ftype: str = "sendreceive", versioning: dict | None = None,
                   devices=(), require_ignores: bool = True, **extra):
        p = Path(path)
        if require_ignores:
            missing = [n for n in (".stignore", ".stglobalignore") if not (p / n).is_file()]
            if missing:
                raise STError(0, f"folder {fid}: {', '.join(missing)} must exist in {p} before the folder is added")
        f = self.get("/rest/config/defaults/folder") or {}
        f.update({"id": fid, "label": label, "path": str(p), "type": ftype, "paused": False})
        f.update(FOLDER_32)
        if fid in FOLDER_ORDER:
            f["order"] = FOLDER_ORDER[fid]
        me = self.my_id()
        devs = [{"deviceID": me, "introducedBy": "", "encryptionPassword": ""}]
        for d in devices:
            if d and d != me:
                devs.append({"deviceID": d, "introducedBy": "", "encryptionPassword": ""})
        f["devices"] = devs
        if versioning:
            v = dict(f.get("versioning") or {})
            v.update(versioning)
            f["versioning"] = v
        f.update(extra)
        return self.post("/rest/config/folders", f)

    def remove_folder(self, fid: str):
        return self.delete(f"/rest/config/folders/{urllib.parse.quote(fid, safe='')}")

    def share(self, fid: str, dev: str):
        f = self.folder(fid)
        devs = f.get("devices") or []
        if any(d.get("deviceID") == dev for d in devs):
            return None
        devs.append({"deviceID": dev, "introducedBy": "", "encryptionPassword": ""})
        return self.patch(f"/rest/config/folders/{urllib.parse.quote(fid, safe='')}", {"devices": devs})

    def unshare(self, fid: str, dev: str):
        f = self.folder(fid)
        devs = [d for d in (f.get("devices") or []) if d.get("deviceID") != dev]
        return self.patch(f"/rest/config/folders/{urllib.parse.quote(fid, safe='')}", {"devices": devs})

    def set_folder_type(self, fid: str, ftype: str):
        if ftype not in ("sendreceive", "sendonly", "receiveonly", "receiveencrypted"):
            raise ValueError(f"bad folder type {ftype!r}")
        return self.patch(f"/rest/config/folders/{urllib.parse.quote(fid, safe='')}", {"type": ftype})

    def set_folder_order(self, fid: str, order: str):
        if order not in ("random", "alphabetic", "smallestFirst", "largestFirst", "oldestFirst", "newestFirst"):
            raise ValueError(f"bad pull order {order!r}")
        return self.patch(f"/rest/config/folders/{urllib.parse.quote(fid, safe='')}", {"order": order})

    def pause_folder(self, fid: str, paused: bool = True):
        return self.patch(f"/rest/config/folders/{urllib.parse.quote(fid, safe='')}", {"paused": bool(paused)})

    # -- database --
    def db_status(self, fid: str) -> dict:
        return self.get("/rest/db/status", {"folder": fid})

    def completion(self, fid: str | None = None, dev: str | None = None) -> dict:
        return self.get("/rest/db/completion", {"folder": fid, "device": dev})

    def need(self, fid: str, page: int | None = None, perpage: int | None = None) -> dict:
        return self.get("/rest/db/need", {"folder": fid, "page": page, "perpage": perpage})

    def localchanged(self, fid: str, page: int | None = None, perpage: int | None = None) -> dict:
        return self.get("/rest/db/localchanged", {"folder": fid, "page": page, "perpage": perpage})

    def revert(self, fid: str):
        return self.post("/rest/db/revert", params={"folder": fid})

    def override(self, fid: str):
        return self.post("/rest/db/override", params={"folder": fid})

    def scan(self, fid: str | None = None, sub: str | None = None):
        return self.post("/rest/db/scan", params={"folder": fid, "sub": sub}, timeout=120)

    def ignores(self, fid: str) -> dict:
        return self.get("/rest/db/ignores", {"folder": fid})

    def set_ignores(self, fid: str, lines: list):
        return self.post("/rest/db/ignores", {"ignore": list(lines)}, params={"folder": fid})

    def folder_errors(self, fid: str) -> dict:
        return self.get("/rest/folder/errors", {"folder": fid})

    def versions(self, fid: str) -> dict:
        return self.get("/rest/folder/versions", {"folder": fid}, timeout=60) or {}

    def restore_versions(self, fid: str, mapping: dict) -> dict:
        return self.post("/rest/folder/versions", dict(mapping), params={"folder": fid}, timeout=120) or {}

    # -- cluster --
    def pending_devices(self) -> dict:
        return self.get("/rest/cluster/pending/devices") or {}

    def pending_folders(self) -> dict:
        return self.get("/rest/cluster/pending/folders") or {}

    def dismiss_pending_device(self, dev: str):
        try:
            return self.delete("/rest/cluster/pending/devices", {"device": dev})
        except STError as e:
            if e.status == 404:
                return None
            raise

    def ignore_device(self, dev: str, name: str = "", address: str = ""):
        cfg = self.config()
        ign = cfg.get("remoteIgnoredDevices") or []
        if not any(d.get("deviceID") == dev for d in ign):
            ign.append({"deviceID": dev, "name": name, "address": address,
                        "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
            cfg["remoteIgnoredDevices"] = ign
            self.put_config(cfg)
        self.dismiss_pending_device(dev)

    # -- events --
    def events(self, since: int = 0, types=None, timeout: int = 60, limit: int | None = None) -> list:
        params = {"since": int(since), "timeout": int(timeout), "limit": limit}
        if types:
            params["events"] = ",".join(types)
        r = self.get("/rest/events", params, timeout=timeout + 15)
        return r if isinstance(r, list) else []
