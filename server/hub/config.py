"""hub.json: defaults, loading, validation, and the paths object (spec 2.3/2.4, addendum H0/H1/H6).

A TEST instance is any instance whose home is not C:\\Users\\princ\\ServerHub. Test instances get defaults that live
entirely inside their home, and are refused if their config points at any live location (see check_test_isolation).
"""
from __future__ import annotations

import copy
import json
import os
import re
import threading
from pathlib import Path

from . import LIVE_HOME, state

USERPROFILE = Path(os.environ.get("USERPROFILE") or Path.home())
PYTHON = r"C:\Users\princ\AppData\Local\Programs\Python\Python312\python.exe"
BUILD_SYNCTHING = Path(r"C:\Users\princ\ServerBuild\_bin\syncthing.exe")

# Spec 4.2 legacy table: used for hub.json["legacy"] only when hub.legacy (U5) is not importable on a live install.
LEGACY_FALLBACK_JSON = r'''
{"reverse-trading":{"name":"Reverse Trading","fingerprint":["app/oanda.py","app/account.py","app/supervisor.py"],"not":["app/hanko.py"],
  "live":"C:\\Users\\princ\\OneDrive\\Desktop\\Reverse Trading APp\\Reverse Trading","port":8770,"health":"/api/status",
  "restart":"self","trades":true,"protected":true,"deploy":"ask","quiet_s":120,"import_check":"server",
  "test":["{python}","-m","unittest","discover","-s","tests"],"test_timeout_s":900,
  "guard":{"files":["app/engine.py","app/clientmode.py","tests/test_engine_guard.py"],
           "regex":{"app/oanda.py":"engine\\.try_begin_send\\([\\s\\S]*?urlopen\\([\\s\\S]*?engine\\.end_send\\(\\)"}},
  "fixer_lock":{"file":"data/crash-reports/fixing.lock","fresh_s":2100},"blackout_ny":[["16:50","17:50"]],
  "env_test":{"RT_DATA_DIR":"{stage_data}","RT_PORT":"18870"}},
 "hankotrade":{"name":"Hankotrade App","fingerprint":["app/hanko.py"],
  "live":"C:\\Users\\princ\\OneDrive\\Desktop\\APPLICATIONS\\Hankotrade App","port":8784,"health":"/api/status",
  "restart":"self","trades":true,"protected":true,"deploy":"auto","quiet_s":60,"import_check":"server",
  "test":["{python}","-m","unittest","discover","-s","tests"],"test_timeout_s":900,
  "guard":{"files":["app/engine.py","app/clientmode.py","tests/test_engine_guard.py"],
           "regex":{"app/hanko.py":"def confirm\\([\\s\\S]*?engine\\.try_begin_send\\(\\)[\\s\\S]*?_tickets\\.pop"}},
  "fixer_lock":{"file":"data/crash-reports/fixing.lock","fresh_s":2100},
  "env_test":{"RT_DATA_DIR":"{stage_data}","RT_PORT":"18884"}},
 "trading-view-copy":{"name":"Trading View Copy","fingerprint":["app/runner.py","app/layouts.py"],
  "live":"C:\\Users\\princ\\OneDrive\\Desktop\\APPLICATIONS\\Trading View Copy","port":8771,"health":"/api/status",
  "restart":"self","trades":false,"protected":true,"deploy":"auto","quiet_s":30,"import_check":"server",
  "test":["{python}","-m","unittest","discover","-s","tests"],"test_timeout_s":900,
  "fixer_lock":{"status_json":"data/autofix/status.json","key":"fixing"},
  "env_test":{"TVC_DATA_DIR":"{stage_data}","TVC_PORT":"18871","TVC_NO_THREADS":"1"}}}
'''

SKIP_EXT = ["zip", "7z", "rar", "gz", "bz2", "xz", "zst", "lz4", "lzma", "cab", "jpg", "jpeg", "png", "gif", "webp",
            "heic", "heif", "avif", "mp3", "mp4", "m4a", "m4v", "aac", "ogg", "opus", "flac", "mkv", "mov", "avi",
            "webm", "wmv", "pdf", "docx", "xlsx", "pptx", "odt", "ods", "odp", "epub", "jar", "apk", "msi", "whl",
            "iso", "dmg", "vhdx"]

# Ports a test instance may never use (live apps, hub, new-app range, gateways, launcher lock).
LIVE_PORTS = {8770, 8771, 8784} | set(range(8790, 8900)) | set(range(9700, 10000))


class ConfigError(Exception):
    pass


def is_live_home(home) -> bool:
    return _norm(home) == _norm(LIVE_HOME)


def _norm(p) -> str:
    try:
        return os.path.normcase(os.path.realpath(str(p)))
    except (OSError, ValueError):
        return os.path.normcase(os.path.abspath(str(p)))


def legacy_defaults(live: bool) -> dict:
    """Live install: hub.legacy.DEFAULTS / defaults() when U5's module exists, else the spec 4.2 table.
    Test instance: always {} (a test lists its own legacy entries, pointing at temp copies, in its hub.json)."""
    if not live:
        return {}
    try:
        from . import legacy  # type: ignore
        d = getattr(legacy, "DEFAULTS", None)
        if d is None and callable(getattr(legacy, "defaults", None)):
            d = legacy.defaults()
        if isinstance(d, dict):
            return copy.deepcopy(d)
    except ImportError:
        pass
    return json.loads(LEGACY_FALLBACK_JSON)


def defaults(home, test: bool) -> dict:
    home = Path(home)
    if test:
        cloud = home / "Cloud"
        exe = home / "syncthing" / "syncthing.exe"
        if not exe.exists() and BUILD_SYNCTHING.exists():
            exe = BUILD_SYNCTHING
        paths = {"apps_ws": str(cloud / "Apps"), "files_ws": str(cloud / "Files"),
                 "rt_ws": str(cloud / "Reverse Trading"), "extra_ws": str(cloud / "Extra"),
                 "cloud_root": str(cloud), "live_apps_root": str(home / "APPLICATIONS"),
                 "new_apps_live": str(home / "ServerApps"), "launcher_apps": str(home / "launcher" / "apps.json"),
                 "server_downloads": str(home / "Downloads"), "python": PYTHON}
        st = {"exe": str(exe), "home": str(home / "syncthing-home"), "gui": "", "listen": "",
              "max_kbps": 4000, "version": "", "sha256": "", "manage": True, "stop_on_exit": True}
        apphealth_apps: dict = {}
        hub_port = 0
    else:
        cloud = USERPROFILE / "Cloud"
        paths = {"apps_ws": str(cloud / "Apps"), "files_ws": str(cloud / "Files"),
                 "rt_ws": str(cloud / "Reverse Trading"), "extra_ws": str(cloud / "Extra"),
                 "cloud_root": str(cloud), "live_apps_root": str(USERPROFILE / "OneDrive" / "Desktop" / "APPLICATIONS"),
                 "new_apps_live": str(USERPROFILE / "ServerApps"),
                 "launcher_apps": str(USERPROFILE / "ReverseTradingGateway" / "apps.json"),
                 "server_downloads": str(USERPROFILE / "Downloads"), "python": PYTHON}
        st = {"exe": str(home / "syncthing" / "syncthing.exe"), "home": str(home / "syncthing-home"),
              "gui": "127.0.0.1:8384", "listen": "tcp://127.0.0.1:22000", "max_kbps": 4000, "version": "",
              "sha256": "", "manage": True, "stop_on_exit": False}
        apphealth_apps = {"reverse-trading": 8770, "hankotrade": 8784, "trading-view-copy": 8771}
        hub_port = 8790
    return {
        "schema": 1,
        "paths": paths,
        "syncthing": st,
        "tailnet": {"tcp_port": 22000, "tcp_approved": False, "enabled": not test,
                    "legacy_http": {"80": "http://127.0.0.1:9770", "8771": "http://127.0.0.1:9771",
                                    "8784": "http://127.0.0.1:9784"}},
        "ports": {"hub": hub_port, "new_min": 8800, "new_max": 8899, "reserved": list(range(8791, 8800))},
        "legacy": {},
        "rt_auto_approved": False,
        "deps_auto_install": True,
        "alerts": {"push": False},
        "apphealth": {"interval_s": 30, "apps": apphealth_apps, "down_alarm_s": 600, "disk_low_gb": 3},
        "compress": {"enabled": True, "dirs": [paths["cloud_root"], str(home / "releases"), str(home / "retired")],
                     "lzx_nightly": not test, "window": ["03:30", "06:00"], "min_kb": 8, "lzx_min_age_h": 24,
                     "lzx_batch": 200, "pass_every_h": 24, "measure_every_h": 6, "skip_ext": list(SKIP_EXT)},
        "doctor": {"model": "sonnet"},
        "hub": {"name": "Home Cloud", "reload": not test},
        # engine fence lease (hub\fence.py): after a hub start, Reverse Trading on asus waits (view-only) until every PC
        # that shares the Files folder has connected once, or at most this many seconds (also when asus's Syncthing does
        # not answer). 300 = 5 minutes (chosen 2026-12-10: a PC that is simply switched off must not stop the real-money
        # engine and its protections for hours; a claimed PC also steps down by itself once asus answers as the engine).
        # null = wait forever.
        "fence": {"wait_for_pcs_max_s": 300},
    }


def deep_merge(base: dict, over: dict) -> dict:
    """Values from `over` win; dicts merge recursively; lists and scalars are replaced."""
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


_GUI_RE = re.compile(r"^(127\.0\.0\.1|localhost):(\d{1,5})$")
_LISTEN_RE = re.compile(r"^tcp4?://(127\.0\.0\.1|100\.(\d{1,3})\.\d{1,3}\.\d{1,3}):(\d{1,5})$")
_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def gui_port(gui: str) -> int:
    m = _GUI_RE.match(gui or "")
    return int(m.group(2)) if m else 0


def listen_port(listen: str) -> int:
    m = _LISTEN_RE.match(listen or "")
    return int(m.group(3)) if m else 0


def validate(conf: dict) -> None:
    def need(cond, msg):
        if not cond:
            raise ConfigError(msg)

    need(conf.get("schema") == 1, "hub.json: schema must be 1")
    p = conf.get("paths")
    need(isinstance(p, dict), "hub.json: paths must be an object")
    for k in ("apps_ws", "files_ws", "rt_ws", "extra_ws", "cloud_root", "live_apps_root", "new_apps_live",
              "launcher_apps", "server_downloads", "python"):
        v = p.get(k)
        need(isinstance(v, str) and v and Path(v).is_absolute(), f"hub.json: paths.{k} must be an absolute path")
    st = conf.get("syncthing")
    need(isinstance(st, dict), "hub.json: syncthing must be an object")
    need(isinstance(st.get("exe"), str) and Path(st["exe"]).is_absolute(), "hub.json: syncthing.exe must be absolute")
    need(isinstance(st.get("home"), str) and Path(st["home"]).is_absolute(), "hub.json: syncthing.home must be absolute")
    gui = st.get("gui", "")
    need(isinstance(gui, str) and (gui == "" or (_GUI_RE.match(gui) and 0 < gui_port(gui) < 65536)),
         "hub.json: syncthing.gui must be 127.0.0.1:<port>, localhost:<port> or empty (disabled)")
    listen = st.get("listen", "")
    m = _LISTEN_RE.match(listen) if isinstance(listen, str) else None
    need(isinstance(listen, str) and (listen == "" or (m and (m.group(2) is None or 64 <= int(m.group(2)) <= 127))),
         "hub.json: syncthing.listen must be tcp://127.0.0.1:<port> or a tailnet tcp://100.x.y.z:<port>")
    need(bool(gui) == bool(listen), "hub.json: syncthing.gui and syncthing.listen must both be set or both be empty")
    need(isinstance(st.get("max_kbps"), int) and st["max_kbps"] >= 0, "hub.json: syncthing.max_kbps must be an int >= 0")
    for b in ("manage", "stop_on_exit"):
        need(isinstance(st.get(b), bool), f"hub.json: syncthing.{b} must be true/false")
    tn = conf.get("tailnet")
    need(isinstance(tn, dict) and isinstance(tn.get("tcp_port"), int), "hub.json: tailnet.tcp_port must be an int")
    need(isinstance(tn.get("tcp_approved"), bool), "hub.json: tailnet.tcp_approved must be true/false")
    need(isinstance(tn.get("legacy_http"), dict), "hub.json: tailnet.legacy_http must be an object")
    for port, target in tn["legacy_http"].items():
        need(str(port).isdigit() and isinstance(target, str) and re.match(r"^http://127\.0\.0\.1:\d+$", target),
             f"hub.json: tailnet.legacy_http entry {port!r} must map a port to http://127.0.0.1:<port>")
    ports = conf.get("ports")
    need(isinstance(ports, dict), "hub.json: ports must be an object")
    for k in ("hub", "new_min", "new_max"):
        need(isinstance(ports.get(k), int) and 0 <= ports[k] < 65536, f"hub.json: ports.{k} must be a port number")
    need(isinstance(ports.get("reserved"), list) and all(isinstance(x, int) for x in ports["reserved"]),
         "hub.json: ports.reserved must be a list of ints")
    need(isinstance(conf.get("legacy"), dict), "hub.json: legacy must be an object")
    ah = conf.get("apphealth")
    need(isinstance(ah, dict) and isinstance(ah.get("apps"), dict), "hub.json: apphealth.apps must be an object")
    for k, v in ah["apps"].items():
        need(isinstance(v, int) and 0 < v < 65536, f"hub.json: apphealth.apps.{k} must be a port")
    need(isinstance(ah.get("interval_s"), (int, float)) and ah["interval_s"] >= 1, "hub.json: apphealth.interval_s")
    c = conf.get("compress")
    need(isinstance(c, dict), "hub.json: compress must be an object")
    need(isinstance(c.get("enabled"), bool) and isinstance(c.get("lzx_nightly"), bool),
         "hub.json: compress.enabled / lzx_nightly must be true/false")
    need(isinstance(c.get("dirs"), list) and all(isinstance(d, str) and Path(d).is_absolute() for d in c["dirs"]),
         "hub.json: compress.dirs must be a list of absolute paths")
    w = c.get("window")
    need(isinstance(w, list) and len(w) == 2 and all(isinstance(x, str) and _HHMM.match(x) for x in w),
         'hub.json: compress.window must be ["HH:MM","HH:MM"]')
    for k in ("min_kb", "lzx_min_age_h", "lzx_batch", "pass_every_h", "measure_every_h"):
        need(isinstance(c.get(k), (int, float)) and c[k] > 0, f"hub.json: compress.{k} must be a positive number")
    need(isinstance(c.get("skip_ext"), list), "hub.json: compress.skip_ext must be a list")
    fc = conf.get("fence", {})
    need(isinstance(fc, dict), "hub.json: fence must be an object")
    mx = fc.get("wait_for_pcs_max_s")
    need(mx is None or (isinstance(mx, (int, float)) and not isinstance(mx, bool) and mx >= 0),
         "hub.json: fence.wait_for_pcs_max_s must be null or a number of seconds >= 0")


def _forbidden_roots() -> list:
    u = USERPROFILE
    return [LIVE_HOME, u / "Cloud", u / "ServerApps", u / "ReverseTradingGateway", u / "Downloads", u / "OneDrive",
            u / "Desktop"]


def _inside(child, parent) -> bool:
    c, p = _norm(child), _norm(parent)
    return c == p or c.startswith(p.rstrip("\\/") + os.sep)


def check_test_isolation(conf: dict, home, conf_file=None) -> None:
    """A test instance may not point at anything live (spec 9, addendum H10). Raises ConfigError."""
    if is_live_home(home):
        return
    checks = [(f"paths.{k}", v) for k, v in conf["paths"].items() if k != "python"]
    checks.append(("syncthing.home", conf["syncthing"]["home"]))
    checks.append(("syncthing.exe", conf["syncthing"]["exe"]))
    checks.append(("home", str(home)))
    if conf_file:
        checks.append(("config file", str(conf_file)))
    checks += [(f"compress.dirs[{i}]", d) for i, d in enumerate(conf["compress"]["dirs"])]
    for app_id, entry in (conf.get("legacy") or {}).items():
        if isinstance(entry, dict) and entry.get("live"):
            checks.append((f"legacy.{app_id}.live", entry["live"]))
    for name, value in checks:
        for root in _forbidden_roots():
            if _inside(value, root):
                raise ConfigError(f"test instance may not use {root} ({name} = {value})")
    if _inside(home, LIVE_HOME) or _inside(LIVE_HOME, home):
        raise ConfigError(f"test instance home may not be or contain {LIVE_HOME}")
    gp = gui_port(conf["syncthing"]["gui"])
    if gp and 8384 <= gp <= 8399:
        raise ConfigError(f"test instance may not use the live Syncthing GUI port range 8384-8399 (gui {gp})")
    lp = listen_port(conf["syncthing"]["listen"])
    if lp == 22000:
        raise ConfigError("test instance may not listen on 22000 (the live Syncthing port)")
    hp = conf["ports"]["hub"]
    if hp and hp in LIVE_PORTS:
        raise ConfigError(f"test instance may not use port {hp}")
    for app, port in conf["apphealth"]["apps"].items():
        if port in LIVE_PORTS:
            raise ConfigError(f"test instance may not poll live port {port} ({app})")
    if conf["tailnet"].get("enabled"):
        conf["tailnet"]["enabled"] = False          # never real tailscale from a test instance


def check_port_for_instance(port: int, home) -> None:
    if not is_live_home(home) and port in LIVE_PORTS:
        raise ConfigError(f"test instance may not serve on port {port}")


class Config(dict):
    """The merged, validated hub.json (a dict). `file` is where it is saved."""

    def __init__(self, data: dict, file: Path, home: Path, test: bool):
        super().__init__(data)
        self.file = Path(file)
        self.home = Path(home)
        self.test = test
        self._lock = threading.Lock()
        self._mtime = self._file_mtime()

    def _file_mtime(self):
        try:
            return os.stat(self.file).st_mtime_ns
        except OSError:
            return None

    def _merged_with_disk(self) -> dict:
        """This config with what is in hub.json now laid over it: another process (hub.py serve-tcp, hub.py init, an
        edit by the owner) may have saved since this one was loaded, and saving must not undo that."""
        cur = copy.deepcopy(dict(self))
        if not self.file.exists():
            return cur
        raw = state.read_json(self.file, default=None)
        return deep_merge(cur, raw) if isinstance(raw, dict) else cur

    def reload_if_changed(self) -> bool:
        """Pick up a hub.json another process saved (e.g. `hub.py serve-tcp off` while the hub runs). True if reloaded."""
        with self._lock:
            m = self._file_mtime()
            if m is None or m == self._mtime:
                return False
            if not isinstance(state.read_json(self.file, default=None), dict):
                self._mtime = m                       # unreadable or not an object: keep the last good config
                return False
            new = self._merged_with_disk()
            try:
                validate(new)
                if self.test:
                    check_test_isolation(new, self.home, self.file)
            except ConfigError:
                self._mtime = m                   # a broken edit: keep running with the last good config
                return False
            self.clear()
            self.update(new)
            self._mtime = m
            return True

    def get_path(self, dotted: str, default=None):
        cur = self
        for part in dotted.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur[part]
        return cur

    def save(self) -> None:
        with self._lock:
            state.write_json_atomic(self.file, dict(self))
            self._mtime = self._file_mtime()

    def update_and_save(self, fn) -> "Config":
        """Read-modify-write against hub.json AS IT IS ON DISK NOW (not this process's possibly stale copy)."""
        with self._lock:
            new = self._merged_with_disk()
            fn(new)
            validate(new)
            if self.test:
                check_test_isolation(new, self.home, self.file)
            self.clear()
            self.update(new)
            state.write_json_atomic(self.file, new)
            self._mtime = self._file_mtime()
        return self


def load(home, config_file=None, test: bool | None = None, overrides: dict | None = None) -> Config:
    """Defaults + the file (if it exists) + overrides, validated. Does not write anything."""
    home = Path(home).resolve()
    if test is None:
        test = not is_live_home(home)
    elif test and is_live_home(home):
        raise ConfigError(f"a test instance cannot use the live home {LIVE_HOME}")
    file = Path(config_file).resolve() if config_file else home / "hub.json"
    data = defaults(home, test)
    if file.exists():
        raw = state.read_json(file, default=None)
        if not isinstance(raw, dict):
            raise ConfigError(f"{file} is not valid JSON")
        data = deep_merge(data, raw)
    if overrides:
        data = deep_merge(data, overrides)
    if not data.get("legacy"):
        data["legacy"] = legacy_defaults(live=not test)
    validate(data)
    if test:
        check_test_isolation(data, home, file)
    return Config(data, file, home, test)


class Paths:
    """Every path the hub uses (docs/INTERFACES.md section 11)."""

    def __init__(self, home, conf: dict, conf_file=None):
        h = Path(home)
        p = conf["paths"]
        st = conf["syncthing"]
        self.home = h
        self.pkg = Path(__file__).resolve().parent
        self.code_root = self.pkg.parent
        self.hub_py = self.code_root / "hub.py"
        self.web = self.code_root / "web"
        self.templates = self.code_root / "templates"
        self.docs = self.code_root / "docs"
        self.tests = self.code_root / "tests"
        self.conf_file = Path(conf_file) if conf_file else h / "hub.json"
        self.marker = h / "engine.json"
        self.secrets = h / "secrets"
        self.st_secrets = self.secrets / "syncthing.json"
        self.syncthing_dir = h / "syncthing"
        self.syncthing_exe = Path(st["exe"])
        self.syncthing_home = Path(st["home"])
        self.syncthing_config = self.syncthing_home / "config.xml"
        self.state = h / "state"
        self.apps_state = self.state / "apps"
        self.manifests = self.state / "manifests"
        self.journal = self.state / "journal"
        self.deploys_jsonl = self.state / "deploys.jsonl"
        self.devices_json = self.state / "devices.json"
        self.joins_json = self.state / "joins.json"
        self.releases = h / "releases"
        self.stage = h / "stage"
        self.tmp = h / "tmp"
        self.retired = h / "retired"
        self.trash = h / "trash"
        self.logs = h / "logs"
        self.hub_log = self.logs / "hub.log"
        self.syncthing_log = self.logs / "syncthing.log"
        self.deploy_logs = self.logs / "deploys"
        self.downloads = h / "downloads"
        self.doctor = h / "doctor"
        self.doctor_runs = self.doctor / "runs"
        self.agent = h / "agent"
        self.apps_ws = Path(p["apps_ws"])
        self.files_ws = Path(p["files_ws"])
        self.rt_ws = Path(p["rt_ws"])
        self.extra_ws = Path(p["extra_ws"])
        self.cloud_root = Path(p["cloud_root"])
        self.server_dir = self.apps_ws / "_server"
        self.live_apps_root = Path(p["live_apps_root"])
        self.new_apps_live = Path(p["new_apps_live"])
        self.launcher_apps = Path(p["launcher_apps"])
        self.server_downloads = Path(p["server_downloads"])
        self.python = Path(p["python"])
        w = self.python.with_name(self.python.name.replace("python", "pythonw", 1))
        self.pythonw = w if "pythonw" not in self.python.name else self.python
        self.claim_file = self.files_ws / ".server" / "engine-claim.json"

    def template(self, name: str) -> Path:
        return self.templates / name

    def as_dict(self) -> dict:
        return {k: str(v) for k, v in vars(self).items() if isinstance(v, Path)}

    def tree(self) -> list:
        """Folders "hub.py init" creates under the home (spec 2.3 + addendum H1)."""
        return [self.secrets, self.syncthing_dir, self.syncthing_home, self.state, self.apps_state, self.manifests,
                self.journal, self.releases, self.stage, self.tmp, self.retired, self.trash, self.logs,
                self.deploy_logs, self.downloads, self.doctor, self.doctor_runs, self.agent]
