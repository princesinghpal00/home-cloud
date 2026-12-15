"""Test helpers for every unit: FakeST, in-process TestHub, subprocess test instances, an HTTP helper.

Nothing here touches anything live: TestHub and subprocess_instance always use a test home, and hub.config refuses
test configs that point at live folders or ports.
"""
from __future__ import annotations

import copy
import http.client as _httpclient
import json
import os
import subprocess
import threading
import time
import urllib.parse
from pathlib import Path

from . import MODULE_ORDER
from .st import STDown, STError, options_31, FOLDER_32, FOLDER_ORDER

ALL_MODULES = MODULE_ORDER
PYTHON = r"C:\Users\princ\AppData\Local\Programs\Python\Python312\python.exe"
HUB_PY = Path(__file__).resolve().parent.parent / "hub.py"


# ---- HTTP --------------------------------------------------------------------------------------------------------

def http(method: str, url: str, body=None, headers: dict | None = None, timeout: float = 10.0) -> tuple:
    """(status, headers dict (lower-case), body bytes). POSTs get X-HUB: 1 unless headers say otherwise. A dict/list
    body is sent as JSON."""
    u = urllib.parse.urlsplit(url)
    h = {"Host": u.netloc}
    if method.upper() == "POST":
        h["X-HUB"] = "1"
    data = None
    if body is not None:
        if isinstance(body, (dict, list)):
            data = json.dumps(body).encode("utf-8")
            h["Content-Type"] = "application/json"
        elif isinstance(body, str):
            data = body.encode("utf-8")
        else:
            data = bytes(body)
    if method.upper() == "POST":
        h["Content-Length"] = str(len(data or b""))
    h.update(headers or {})
    h = {k: v for k, v in h.items() if v is not None}
    c = _httpclient.HTTPConnection(u.hostname, u.port, timeout=timeout)
    try:
        path = u.path or "/"
        if u.query:
            path += "?" + u.query
        c.putrequest(method.upper(), path, skip_host=True, skip_accept_encoding=True)
        for k, v in h.items():
            c.putheader(k, v)
        c.endheaders(data)
        r = c.getresponse()
        return r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()
    finally:
        c.close()


def http_json(method: str, url: str, body=None, headers: dict | None = None, timeout: float = 10.0) -> tuple:
    status, _h, raw = http(method, url, body, headers, timeout)
    try:
        return status, json.loads(raw.decode("utf-8")) if raw else None
    except (ValueError, UnicodeDecodeError):
        return status, raw


# ---- FakeST ------------------------------------------------------------------------------------------------------

class FakeST:
    """In-memory stand-in for hub.st.ST with the same public methods."""

    def __init__(self, my_id: str = "AAAAAAA-BBBBBBB-CCCCCCC-DDDDDDD-EEEEEEE-FFFFFFF-GGGGGGG-HHHHHHH",
                 listen: str = "tcp://127.0.0.1:18001", max_kbps: int = 4000):
        self.gui = "fake"
        self.enabled = True
        self.blocked = ""
        self.up = True
        self.listen = listen
        self.max_kbps = max_kbps
        self._my_id = my_id
        self.calls: list = []
        self.opts = options_31(listen, max_kbps)
        self.cfg_folders: dict = {}
        self.cfg_devices: dict = {my_id: {"deviceID": my_id, "name": "asus", "addresses": ["dynamic"]}}
        self.db: dict = {}
        self.completions: dict = {}
        self.conns: dict = {}
        self.pending: dict = {}
        self.ignored: list = []
        self.folder_versions: dict = {}
        self.ignore_lines: dict = {}
        self.errors: dict = {}
        self.sys_errors: list = []
        self._events: list = []
        self._eid = 0
        self._ev_cond = threading.Condition()
        self.started = time.time()

    def _rec(self, name, *args):
        self.calls.append((name,) + args)
        if not self.up:
            raise STDown("fake Syncthing is down")

    # events
    def emit(self, etype: str, data: dict, t: float | None = None) -> dict:
        with self._ev_cond:
            self._eid += 1
            ev = {"id": self._eid, "globalID": self._eid, "type": etype, "data": data,
                  "time": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() if t is None else t)) + "Z"}
            self._events.append(ev)
            self._ev_cond.notify_all()
            return ev

    def events(self, since: int = 0, types=None, timeout: int = 60, limit: int | None = None) -> list:
        self._rec("events", since)
        end = time.time() + min(float(timeout), 2.0)
        with self._ev_cond:
            while True:
                evs = [e for e in self._events if e["id"] > since and (not types or e["type"] in types)]
                if evs or timeout == 0 or time.time() >= end or not self.up:
                    break
                self._ev_cond.wait(0.1)
        if not self.up:
            raise STDown("fake Syncthing is down")
        return evs[-limit:] if limit else evs

    # raw
    def get(self, path, params=None, timeout=None):
        self._rec("get", path, params)
        raise STError(404, f"FakeST has no {path}")

    post = put = patch = delete = get

    # system
    def health(self) -> bool:
        return self.up and self.enabled

    def ping(self) -> bool:
        return self.health()

    def status(self) -> dict:
        self._rec("status")
        return {"myID": self._my_id, "uptime": int(time.time() - self.started), "startTime": ""}

    def version(self) -> dict:
        self._rec("version")
        return {"version": "v2.1.7", "os": "windows", "arch": "amd64"}

    def my_id(self) -> str:
        return self.status()["myID"]

    def connections(self) -> dict:
        self._rec("connections")
        return {"connections": copy.deepcopy(self.conns), "total": {}}

    def system_error(self) -> dict:
        self._rec("system_error")
        return {"errors": list(self.sys_errors)}

    def restart(self):
        self._rec("restart")

    def shutdown(self):
        self._rec("shutdown")
        self.up = False

    # config
    def config(self) -> dict:
        self._rec("config")
        return {"folders": list(self.cfg_folders.values()), "devices": list(self.cfg_devices.values()),
                "options": dict(self.opts), "remoteIgnoredDevices": list(self.ignored)}

    def put_config(self, cfg):
        self._rec("put_config")
        self.ignored = list(cfg.get("remoteIgnoredDevices") or [])

    def options(self) -> dict:
        self._rec("options")
        return dict(self.opts)

    def patch_options(self, d):
        self._rec("patch_options", d)
        self.opts.update(d)

    def gui_config(self) -> dict:
        return {"address": "127.0.0.1:0", "enabled": True}

    def apply_options(self, pc: bool = False, listen=None) -> list:
        from .st import check_options_dict
        bad = check_options_dict(self.options(), listen or self.listen, self.max_kbps, pc)
        if bad:
            self.patch_options(options_31(listen or self.listen, self.max_kbps, pc))
        return bad

    def check_options(self, pc: bool = False, listen=None) -> list:
        from .st import check_options_dict
        return check_options_dict(self.options(), listen or self.listen, self.max_kbps, pc)

    def restart_required(self) -> bool:
        return False

    def folders(self) -> list:
        self._rec("folders")
        return copy.deepcopy(list(self.cfg_folders.values()))

    def folder(self, fid):
        self._rec("folder", fid)
        if fid not in self.cfg_folders:
            raise STError(404, "no such folder")
        return copy.deepcopy(self.cfg_folders[fid])

    def devices(self) -> list:
        self._rec("devices")
        return copy.deepcopy(list(self.cfg_devices.values()))

    def device(self, dev):
        self._rec("device", dev)
        if dev not in self.cfg_devices:
            raise STError(404, "no such device")
        return copy.deepcopy(self.cfg_devices[dev])

    def add_device(self, dev, name, addresses=("dynamic",), **extra):
        self._rec("add_device", dev, name)
        self.cfg_devices[dev] = {"deviceID": dev, "name": name, "addresses": list(addresses),
                                 "autoAcceptFolders": False, "introducer": False, **extra}

    def remove_device(self, dev):
        self._rec("remove_device", dev)
        self.cfg_devices.pop(dev, None)

    def add_folder(self, fid, path, label, ftype="sendreceive", versioning=None, devices=(), require_ignores=True,
                   **extra):
        self._rec("add_folder", fid, str(path))
        p = Path(path)
        if require_ignores and not ((p / ".stignore").is_file() and (p / ".stglobalignore").is_file()):
            raise STError(0, f"folder {fid}: ignore files must exist first")
        f = {"id": fid, "label": label, "path": str(p), "type": ftype, "paused": False,
             "devices": [{"deviceID": self._my_id}] + [{"deviceID": d} for d in devices if d != self._my_id],
             "versioning": dict(versioning or {"type": ""})}
        f.update(FOLDER_32)
        f["order"] = FOLDER_ORDER.get(fid, "random")
        f.update(extra)
        self.cfg_folders[fid] = f
        self.db.setdefault(fid, {"state": "idle", "needFiles": 0, "needBytes": 0, "needDeletes": 0,
                                 "pullErrors": 0, "globalFiles": 0, "localFiles": 0, "sequence": 0})

    def remove_folder(self, fid):
        self._rec("remove_folder", fid)
        self.cfg_folders.pop(fid, None)

    def share(self, fid, dev):
        self._rec("share", fid, dev)
        devs = self.cfg_folders[fid]["devices"]
        if not any(d["deviceID"] == dev for d in devs):
            devs.append({"deviceID": dev})

    def unshare(self, fid, dev):
        self._rec("unshare", fid, dev)
        self.cfg_folders[fid]["devices"] = [d for d in self.cfg_folders[fid]["devices"] if d["deviceID"] != dev]

    def set_folder_type(self, fid, ftype):
        self._rec("set_folder_type", fid, ftype)
        self.cfg_folders[fid]["type"] = ftype

    def pause_folder(self, fid, paused=True):
        self._rec("pause_folder", fid, paused)
        self.cfg_folders[fid]["paused"] = bool(paused)

    def set_folder_order(self, fid, order):
        self._rec("set_folder_order", fid, order)
        self.cfg_folders[fid]["order"] = order

    # db
    def db_status(self, fid):
        self._rec("db_status", fid)
        if fid not in self.db:
            raise STError(404, "no such folder")
        return copy.deepcopy(self.db[fid])

    def completion(self, fid=None, dev=None):
        self._rec("completion", fid, dev)
        return copy.deepcopy(self.completions.get((fid, dev), {"completion": 100.0, "needBytes": 0, "needItems": 0,
                                                               "needDeletes": 0, "globalBytes": 0,
                                                               "remoteState": "valid"}))

    def need(self, fid, page=None, perpage=None):
        self._rec("need", fid)
        return {"progress": [], "queued": [], "rest": [], "page": 1, "perpage": 100}

    def localchanged(self, fid, page=None, perpage=None):
        self._rec("localchanged", fid)
        return {"files": [], "page": 1, "perpage": 100}

    def revert(self, fid):
        self._rec("revert", fid)

    def override(self, fid):
        self._rec("override", fid)

    def scan(self, fid=None, sub=None):
        self._rec("scan", fid, sub)

    def ignores(self, fid):
        self._rec("ignores", fid)
        return {"ignore": list(self.ignore_lines.get(fid, [])), "expanded": []}

    def set_ignores(self, fid, lines):
        self._rec("set_ignores", fid)
        self.ignore_lines[fid] = list(lines)

    def folder_errors(self, fid):
        self._rec("folder_errors", fid)
        return {"folder": fid, "errors": list(self.errors.get(fid, [])), "page": 1, "perpage": 100}

    def _not_paused(self, fid):
        # real Syncthing (v2.1.7) answers the versions endpoints of a paused folder with HTTP 500 "folder is paused"
        if (self.cfg_folders.get(fid) or {}).get("paused"):
            raise STError(500, "folder is paused")

    def versions(self, fid):
        self._rec("versions", fid)
        self._not_paused(fid)
        return copy.deepcopy(self.folder_versions.get(fid, {}))

    def restore_versions(self, fid, mapping):
        self._rec("restore_versions", fid, dict(mapping))
        self._not_paused(fid)
        return {}

    # cluster
    def pending_devices(self):
        self._rec("pending_devices")
        return copy.deepcopy(self.pending)

    def pending_folders(self):
        self._rec("pending_folders")
        return {}

    def dismiss_pending_device(self, dev):
        self._rec("dismiss_pending_device", dev)
        self.pending.pop(dev, None)

    def ignore_device(self, dev, name="", address=""):
        self._rec("ignore_device", dev)
        if not any(d["deviceID"] == dev for d in self.ignored):
            self.ignored.append({"deviceID": dev, "name": name, "address": address})
        self.pending.pop(dev, None)


# ---- environment for staged runs ---------------------------------------------------------------------------------

def staging_env(home, extra: dict | None = None) -> dict:
    """os.environ + HUB_STAGING=1 + LOCALAPPDATA/APPDATA/TEMP/TMP inside `home` (addendum H10 rules)."""
    home = Path(home)
    env = dict(os.environ)
    dirs = {"LOCALAPPDATA": home / "_localappdata", "APPDATA": home / "_appdata", "TEMP": home / "_tmp",
            "TMP": home / "_tmp"}
    for k, d in dirs.items():
        d.mkdir(parents=True, exist_ok=True)
        env[k] = str(d)
    env["HUB_STAGING"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env.update(extra or {})
    return env


# ---- in-process test hub -----------------------------------------------------------------------------------------

class TestHub:
    """with TestHub(home, port, st=FakeST(), modules=["hub.views"], services=("events",), conf={...}) as h: ..."""

    __test__ = False                      # not a unittest class

    def __init__(self, home, port: int, st=None, modules=(), services=(), conf: dict | None = None,
                 write_config: bool = True, log_stderr: bool = False):
        from . import config as _config
        from . import core
        self.home = Path(home).resolve()
        self.home.mkdir(parents=True, exist_ok=True)
        self.port = int(port)
        overrides = {"hub": {"reload": False}}
        if conf:
            overrides = _config.deep_merge(overrides, conf)
        if _config.is_live_home(self.home):
            raise RuntimeError("TestHub must not use the live home")
        self.ctx = core.build_ctx(self.home, None, test=True, overrides=overrides, st=st, log_stderr=log_stderr)
        if write_config:
            self.ctx.conf.save()
        for d in self.ctx.paths.tree():
            d.mkdir(parents=True, exist_ok=True)
        self.hub = core.Hub(self.ctx, self.port, services=tuple(services), modules=tuple(modules), reload=False)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self):
        self.hub.start()
        return self

    def __exit__(self, *exc):
        self.hub.stop()
        return False

    def start(self):
        return self.__enter__()

    def stop(self):
        self.hub.stop()

    def get(self, path: str, headers: dict | None = None):
        return http_json("GET", self.url + path, headers=headers)

    def post(self, path: str, body=None, headers: dict | None = None):
        return http_json("POST", self.url + path, body if body is not None else {}, headers=headers)


# ---- subprocess test instance ------------------------------------------------------------------------------------

class Proc:
    def __init__(self, popen: subprocess.Popen, port: int, home: Path):
        self.popen = popen
        self.port = port
        self.home = home
        self.url = f"http://127.0.0.1:{port}"

    def alive(self) -> bool:
        return self.popen.poll() is None

    def stop(self, timeout: float = 30) -> int:
        if self.alive():
            try:
                http("POST", self.url + "/api/test/stop", {}, timeout=5)
            except OSError:
                pass
            try:
                return self.popen.wait(timeout)
            except subprocess.TimeoutExpired:
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.popen.pid)], capture_output=True)
                return self.popen.wait(10)
        return self.popen.returncode


def write_test_config(home, conf: dict | None = None) -> Path:
    home = Path(home)
    home.mkdir(parents=True, exist_ok=True)
    p = home / "hub.json"
    p.write_text(json.dumps(conf or {}, indent=1), encoding="utf-8")
    return p


def run_cli(home, args: list, conf_file=None, env_extra: dict | None = None, timeout: float = 600) -> tuple:
    """(returncode, output) of `hub.py --home <home> [--config f] <args>` with the staging environment."""
    cmd = [PYTHON, str(HUB_PY), "--home", str(home)]
    if conf_file:
        cmd += ["--config", str(conf_file)]
    cmd += list(args)
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
                       env=staging_env(home, env_extra), stdin=subprocess.DEVNULL)
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def subprocess_instance(home, port: int, conf: dict | None = None, env_extra: dict | None = None,
                        args: tuple = (), wait_s: float = 30, init: bool = True) -> Proc:
    """Write `conf` to <home>\\hub.json, run `hub.py init` (optional), start `hub.py serve --port N` and wait until
    /api/ping answers. Stop it with Proc.stop()."""
    home = Path(home).resolve()
    cfile = write_test_config(home, conf)
    if init:
        rc, out = run_cli(home, ["init", "--no-compress"], cfile, env_extra)
        if rc != 0:
            raise RuntimeError(f"hub.py init failed ({rc}):\n{out}")
    logf = open(home / "serve-stdout.txt", "ab")
    p = subprocess.Popen([PYTHON, str(HUB_PY), "--home", str(home), "--config", str(cfile), "serve", "--port",
                          str(port), "--no-reload"] + list(args), env=staging_env(home, env_extra),
                         stdin=subprocess.DEVNULL, stdout=logf, stderr=logf, creationflags=0x08000000)
    logf.close()
    proc = Proc(p, port, home)
    end = time.time() + wait_s
    while time.time() < end:
        if not proc.alive():
            raise RuntimeError(f"hub exited with {p.returncode}; see {home / 'serve-stdout.txt'}")
        try:
            st, _h, _b = http("GET", proc.url + "/api/ping", timeout=2)
            if st == 200:
                return proc
        except OSError:
            pass
        time.sleep(0.3)
    proc.stop()
    raise RuntimeError("hub did not answer /api/ping in time")
