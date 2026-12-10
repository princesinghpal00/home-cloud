"""The hub process: ctx, core services, module loading (addendum H7), U4 routes, reload watcher, shutdown.

build_ctx(home, config_file) -> ctx (no threads, no server; used by the CLI and by Hub)
Hub(ctx, port).run() -> exit code (serve)
"""
from __future__ import annotations

import importlib
import inspect
import logging
import os
import signal
import threading
import time
import traceback
from pathlib import Path
from types import SimpleNamespace

from . import CORE_SERVICES, MODULE_ORDER, NAME, __version__
from . import alarms as _alarms
from . import config as _config
from . import log as _hublog
from . import state as _state
from .apphealth import AppHealth
from .engine_marker import Marker
from .events import Events
from .fence import Fence
from .st import ST
from .stproc import Keeper
from .tsserve import TsServe
from .web import File, HttpError, Web


class HubContext(SimpleNamespace):
    """ctx: see docs/INTERFACES.md section 2."""

    def logger(self, name: str) -> logging.Logger:
        return logging.getLogger(f"hub.{name}")

    def sleep(self, seconds: float) -> bool:
        """Wait; True when the hub is stopping."""
        return self.stopping.wait(max(0.0, float(seconds)))

    def spawn(self, name: str, fn, *args, **kw) -> threading.Thread:
        log = self.log

        def runner():
            try:
                fn(*args, **kw)
            except Exception:
                log.error("thread %s crashed:\n%s", name, traceback.format_exc())

        t = threading.Thread(target=runner, name=f"hub-{name}", daemon=True)
        self._threads.append(t)
        t.start()
        return t

    def every(self, name: str, interval_s: float, fn, first_delay_s: float = 0.0) -> threading.Thread:
        log = self.log

        def loop():
            delay = first_delay_s
            while not self.stopping.wait(max(0.0, delay)):
                delay = interval_s
                try:
                    r = fn()
                    if isinstance(r, (int, float)) and not isinstance(r, bool) and r >= 0:
                        delay = float(r)
                except Exception:
                    log.error("periodic task %s failed:\n%s", name, traceback.format_exc())

        return self.spawn(name, loop)

    def on_stop(self, fn) -> None:
        self._on_stop.append(fn)

    def hub_status(self) -> dict:
        def safe(obj, meth="status"):
            try:
                return getattr(obj, meth)() if obj is not None else None
            except Exception as e:
                return {"error": str(e)}
        return {"ok": True, "name": NAME, "version": self.version, "test": self.test, "pid": os.getpid(),
                "started": self.started, "uptime_s": round(time.time() - self.started, 1),
                "port": getattr(self.web, "port", None),
                "modules": {k: {"loaded": v.get("loaded", False), "error": v.get("error", "")}
                            for k, v in self.modules.items()},
                "syncthing": safe(self.stproc), "events": safe(self.events), "tsserve": safe(self.tsserve),
                "apphealth": safe(self.apphealth), "fence": safe(self.fence),
                "compress": {"running": getattr(self.compress, "running", "")} if self.compress else None,
                "alarms": {"red": self.alarms.count("red"), "amber": self.alarms.count("amber")}}


class _ApiKey:
    """Reads secrets\\syncthing.json apikey, re-reading only when the file changes."""

    def __init__(self, path: Path):
        self.path = path
        self._m = None
        self._key = ""

    def __call__(self) -> str:
        try:
            m = self.path.stat().st_mtime_ns
        except OSError:
            return self._key
        if m != self._m:
            d = _state.read_json(self.path, default={}) or {}
            self._key = str(d.get("apikey") or "")
            self._m = m
            _hublog.add_secret(self._key)
            _hublog.add_secret(str(d.get("gui_password") or ""))
        return self._key


def resolve_home(home=None) -> tuple:
    """(home Path, explicit?) - default = the folder holding hub.py."""
    if home:
        return Path(home).resolve(), True
    return Path(__file__).resolve().parent.parent, False


def build_ctx(home, config_file=None, *, test: bool | None = None, overrides: dict | None = None, st=None,
              log_stderr: bool | None = None, offline: bool = False) -> HubContext:
    home = Path(home).resolve()
    conf = _config.load(home, config_file, test, overrides)
    paths = _config.Paths(home, conf, conf.file)
    test = conf.test
    paths.logs.mkdir(parents=True, exist_ok=True)
    log = _hublog.setup(paths.hub_log, to_stderr=test if log_stderr is None else log_stderr)
    alarms = _alarms.Alarms(paths.state / "alarms.json")
    if offline:
        alarms.file = None                          # the CLI never overwrites a running hub's alarms
    if st is None:
        sc = conf["syncthing"]
        st = ST(sc["gui"], apikey_fn=_ApiKey(paths.st_secrets), listen=sc["listen"], max_kbps=int(sc["max_kbps"]))
    ctx = HubContext(conf=conf, paths=paths, log=log, state=_state.State(paths.state), alarms=alarms,
                     marker=Marker(paths.marker, allow_live_write=not test), st=st, test=test, home=home,
                     version=__version__, started=time.time(), stopping=threading.Event(), modules={},
                     web=None, events=None, stproc=None, tsserve=None, apphealth=None, fence=None, compress=None,
                     offline=offline, _threads=[], _on_stop=[])
    ctx.stproc = Keeper(ctx)
    ctx.events = Events(ctx)
    ctx.tsserve = TsServe(ctx)
    ctx.apphealth = AppHealth(ctx)
    ctx.fence = Fence(ctx)
    return ctx


def _call_flexible(fn, ctx, *args):
    """Call fn(*args, ctx) or fn(*args) depending on its signature."""
    try:
        params = inspect.signature(fn).parameters
        n = len([p for p in params.values() if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)])
        has_var = any(p.kind == p.VAR_POSITIONAL for p in params.values())
    except (TypeError, ValueError):
        n, has_var = len(args) + 1, False
    if has_var or n >= len(args) + 1:
        return fn(*args, ctx)
    return fn(*args)


def import_module(name: str, log) -> tuple:
    """(module or None, error text). A module that does not exist -> (None, "absent")."""
    try:
        return importlib.import_module(name), ""
    except ModuleNotFoundError as e:
        if e.name == name:
            return None, "absent"
        log.error("module %s could not be imported:\n%s", name, traceback.format_exc())
        return None, f"import failed: {e}"
    except Exception as e:
        log.error("module %s could not be imported:\n%s", name, traceback.format_exc())
        return None, f"import failed: {type(e).__name__}: {e}"


class Hub:
    def __init__(self, ctx: HubContext, port: int, services=CORE_SERVICES, modules=MODULE_ORDER,
                 reload: bool | None = None):
        self.ctx = ctx
        self.port = int(port)
        self.services = tuple(services)
        self.module_names = tuple(modules)
        self.reload = (ctx.conf["hub"].get("reload", not ctx.test)) if reload is None else reload
        self.exit_code = 0
        self._done = threading.Event()
        self._stopped = False
        self._loaded: list = []

    # -- U4 routes --
    def _routes(self) -> None:
        ctx = self.ctx
        web = ctx.web

        @web.route("GET", "/api/ping")
        def ping(req):
            return 200, {"ok": True, "name": NAME, "version": ctx.version, "pid": os.getpid(),
                         "started": ctx.started, "test": ctx.test}

        @web.route("GET", "/api/alarms")
        def alarms(req):
            return 200, {"alarms": ctx.alarms.list()}

        @web.route("GET", "/api/hub/status")
        def hub_status(req):
            return 200, ctx.hub_status()

        def exe_checked() -> dict:
            exe = ctx.stproc.exe
            if not exe.is_file():
                raise HttpError(404, "syncthing.exe is not on this server")
            info = ctx.stproc.exe_info()
            want = (ctx.conf["syncthing"].get("sha256") or "").upper()
            if want and info["sha256"] != want:
                raise HttpError(500, "syncthing.exe changed since hub.py init recorded it; run hub.py init")
            return info

        @web.route("GET", "/api/syncthing/exe")
        def exe_meta(req):
            info = exe_checked()
            return 200, {"version": info["version"], "sha256": info["sha256"], "size": info["size"],
                         "url": "/download/syncthing.exe"}

        @web.route("GET", "/download/syncthing.exe")
        def exe_download(req):
            info = exe_checked()
            return 200, File(ctx.stproc.exe, "application/octet-stream", filename="syncthing.exe",
                             headers={"X-SHA256": info["sha256"]})

        if ctx.test:
            @web.route("POST", "/api/test/stop", max_body=1024)
            def test_stop(req):
                threading.Timer(0.2, self.request_stop, args=(0,)).start()
                return 200, {"ok": True, "stopping": True}

    # -- lifecycle --
    def start(self) -> None:
        ctx = self.ctx
        log = ctx.log
        _config.check_port_for_instance(self.port, ctx.home)
        ctx.web = Web(ctx, self.port, ctx.paths.web)
        ctx.web.bind()                                       # exclusive: a second hub fails here
        log.info("%s hub %s starting on 127.0.0.1:%s (home %s%s)", NAME, ctx.version, ctx.web.port, ctx.home,
                 ", TEST instance" if ctx.test else "")
        _state.write_json_atomic(ctx.paths.state / "hub-run.json",
                                 {"pid": os.getpid(), "port": ctx.web.port, "started": ctx.started,
                                  "version": ctx.version, "test": ctx.test})
        self._routes()
        svc = set(self.services)
        if "keeper" in svc and ctx.stproc.enabled:
            ctx.stproc.run_loop()
        if "events" in svc:
            ctx.events.start()
        if "tsserve" in svc:
            ctx.tsserve.run_loop()
        if "apphealth" in svc:
            ctx.apphealth.run_loop()
        if "fence" in svc:
            ctx.fence.run_loop()
        self.load_modules()
        ctx.web.start()
        if self.reload:
            ctx.every("reload-watch", 5, self._reload_tick, first_delay_s=5)

    def load_modules(self) -> None:
        ctx = self.ctx
        for name in self.module_names:
            mod, err = import_module(name, ctx.log)
            if mod is None:
                if err == "absent":
                    ctx.log.info("module %s not present; skipped", name)
                ctx.modules[name] = {"loaded": False, "error": err}
                continue
            start = getattr(mod, "start", None)
            if not callable(start):
                ctx.log.warning("module %s has no start(ctx); skipped", name)
                ctx.modules[name] = {"loaded": False, "error": "no start(ctx)"}
                continue
            try:
                obj = start(ctx)
                ctx.modules[name] = {"loaded": True, "error": "", "obj": obj, "module": mod}
                self._loaded.append((name, mod))
                ctx.log.info("module %s started", name)
            except Exception as e:
                ctx.log.error("module %s failed to start:\n%s", name, traceback.format_exc())
                ctx.modules[name] = {"loaded": False, "error": f"start failed: {type(e).__name__}: {e}"}

    def request_stop(self, code: int = 0) -> None:
        self.exit_code = code
        self.ctx.stopping.set()
        self._done.set()

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        ctx = self.ctx
        ctx.stopping.set()
        for name, mod in reversed(self._loaded):
            fn = getattr(mod, "stop", None)
            if callable(fn):
                try:
                    fn(ctx)
                except Exception:
                    ctx.log.error("module %s stop failed:\n%s", name, traceback.format_exc())
        for fn in reversed(ctx._on_stop):
            try:
                fn()
            except Exception:
                ctx.log.error("on_stop callback failed:\n%s", traceback.format_exc())
        if ctx.web is not None:
            ctx.web.stop()
        end = time.time() + 5
        for t in list(ctx._threads):
            t.join(max(0.0, end - time.time()))
        if ctx.test and ctx.stproc.enabled and ctx.stproc.stop_on_exit:
            try:
                ctx.stproc.stop()
            except Exception:
                ctx.log.error("stopping the test Syncthing failed:\n%s", traceback.format_exc())
        try:
            run = _state.read_json(ctx.paths.state / "hub-run.json", default={}) or {}
            if run.get("pid") == os.getpid():
                run.update(stopped=time.time(), exit_code=self.exit_code)
                _state.write_json_atomic(ctx.paths.state / "hub-run.json", run)
        except OSError:
            pass
        ctx.log.info("hub stopped (exit %s)", self.exit_code)

    def wait(self) -> None:
        while not self._done.wait(0.5):
            pass

    def run(self) -> int:
        def on_signal(signum, frame):
            self.request_stop(0)
        for sig in ("SIGINT", "SIGTERM", "SIGBREAK"):
            if hasattr(signal, sig):
                try:
                    signal.signal(getattr(signal, sig), on_signal)
                except (ValueError, OSError):
                    pass
        try:
            self.start()
        except OSError as e:
            self.ctx.log.error("cannot listen on 127.0.0.1:%s (%s); another hub is probably running", self.port, e)
            return 4
        try:
            self.wait()
        except KeyboardInterrupt:
            self.request_stop(0)
        finally:
            self.stop()
        return self.exit_code

    # -- reload on own code change (spec 9/U4: exit 0; the launcher restarts the hub) --
    def _code_files(self) -> list:
        root = self.ctx.paths.code_root
        return [root / "hub.py"] + sorted((root / "hub").glob("*.py"))

    def _snapshot(self) -> dict:
        snap = {}
        for p in self._code_files():
            try:
                st = p.stat()
                snap[str(p)] = (st.st_mtime_ns, st.st_size)
            except OSError:
                snap[str(p)] = None
        return snap

    def _reload_tick(self):
        if not hasattr(self, "_base"):
            self._base = self._snapshot()
            self._changed_at = None
            self._last_seen = self._base
            self._bad_reported = None
            return
        cur = self._snapshot()
        if cur == self._base:
            self._changed_at = None
            return
        if cur != self._last_seen:
            self._last_seen = cur
            self._changed_at = time.time()
            return
        if self._changed_at is None or time.time() - self._changed_at < 5:
            return
        bad = []
        for p in self._code_files():
            try:
                compile(p.read_bytes(), str(p), "exec")
            except FileNotFoundError:
                continue
            except (SyntaxError, ValueError, OSError) as e:
                bad.append(f"{p.name}: {e}")
        if bad:
            if self._bad_reported != cur:
                self._bad_reported = cur
                self.ctx.log.error("hub code changed but does not compile; keeping the running version: %s",
                                   "; ".join(bad))
            return
        self.ctx.log.info("hub code changed and compiles; exiting so the launcher starts the new version")
        self.request_stop(0)


def module_cli(ctx: HubContext, cmd: str):
    """The handler for `hub.py <cmd>` from a module's CLI dict, in load order, or None."""
    for name in MODULE_ORDER + ("hub.legacy",):
        mod, err = import_module(name, ctx.log)
        if mod is None:
            continue
        table = getattr(mod, "CLI", None)
        if isinstance(table, dict) and callable(table.get(cmd)):
            return table[cmd]
    return None


def call_cli(fn, argv: list, ctx: HubContext):
    return _call_flexible(fn, ctx, argv)
