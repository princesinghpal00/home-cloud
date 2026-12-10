"""hub.py command line (spec 7 "CLI", 9/U4 "hub.py"; addendum H7). See docs/INTERFACES.md section 16."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import LIVE_HOME, MODULE_ORDER, NAME, __version__
from . import config as _config
from .core import Hub, build_ctx, call_cli, import_module, module_cli, resolve_home
from .engine_marker import MarkerError, apps_from_conf
from .ignore import read_template, write_folder_ignores
from .st import STError

USAGE = f"""{NAME} hub {__version__}
usage: python hub.py [--home DIR] [--config FILE] <command> [args]
  init [--syncthing-from EXE] [--no-compress]     set up (idempotent)
  serve [--port N] [--no-reload] [--no-syncthing] [--services a,b] [--modules m1,m2]
  status | doctor [--fix-marker]
  serve-tcp on|off|status                          tailnet TCP 22000 (never "reset")
  engine status|on [--force]|off|lookup-verified   (on refuses while a PC's engine claim is not released)
  st-start | st-stop | st-status                   this instance's Syncthing
  compress pass|lzx|measure|status
  deploy|hold|resume|rollback|mode|bootstrap ...   -> hub.deploy.cli
  join-code ...                                    -> hub.pairing.cli
"""
DEPLOY_CMDS = ("deploy", "hold", "resume", "rollback", "mode", "bootstrap")
README_NAME = "README - LIVE COPIES.txt"


def parse_globals(argv: list) -> tuple:
    """Pull --home/--config (anywhere) out of argv. Returns (home, config, rest)."""
    home = conf = None
    rest = []
    i = 0
    while i < len(argv):
        a = argv[i]
        for name in ("--home", "--config"):
            if a == name:
                if i + 1 >= len(argv):
                    raise SystemExit(f"{name} needs a value")
                val = argv[i + 1]
                i += 2
                break
            if a.startswith(name + "="):
                val = a[len(name) + 1:]
                i += 1
                break
        else:
            rest.append(a)
            i += 1
            continue
        if name == "--home":
            home = val
        else:
            conf = val
    return home, conf, rest


def _opt(args: list, name: str, default=None):
    for i, a in enumerate(args):
        if a == name and i + 1 < len(args):
            return args[i + 1]
        if a.startswith(name + "="):
            return a.split("=", 1)[1]
    return default


def _say(msg: str = "") -> None:
    try:
        print(msg, flush=True)
    except Exception:              # pythonw without a console: nowhere to print
        pass


# ---- init --------------------------------------------------------------------------------------------------------

def agent_version(text: str) -> str:
    m = re.search(r"(?im)^\s*\$(?:script:)?AgentVersion\s*=\s*['\"]([^'\"]+)['\"]", text)
    return m.group(1) if m else "0.0.0"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().upper()


def _copy_if_changed(src: Path, dst: Path, ctx) -> bool:
    data = src.read_bytes()
    try:
        if dst.read_bytes() == data:
            return False
    except OSError:
        pass
    ctx.state.write_bytes_atomic(dst, data)
    return True


def init(ctx, args: list) -> int:
    p = ctx.paths
    rc = 0
    report = []

    def ok(msg):
        report.append(f"  ok    {msg}")

    def warn(msg):
        report.append(f"  WARN  {msg}")

    def fail(msg):
        nonlocal rc
        rc = 1
        report.append(f"  FAIL  {msg}")

    # 1. folders (spec 2.3 + H1)
    for d in p.tree():
        d.mkdir(parents=True, exist_ok=True)
    ok(f"folders under {p.home}")
    # 2. Syncthing exe: optional copy, then version + sha256 into hub.json (H0)
    src = _opt(args, "--syncthing-from")
    if src:
        srcp = Path(src).resolve()
        if not srcp.is_file():
            fail(f"--syncthing-from {srcp} does not exist")
        elif _config._inside(p.syncthing_exe, p.home):
            p.syncthing_exe.parent.mkdir(parents=True, exist_ok=True)
            if not p.syncthing_exe.exists() or _sha(srcp.read_bytes()) != _sha(p.syncthing_exe.read_bytes()):
                shutil.copy2(srcp, p.syncthing_exe)
                ok(f"copied {srcp} -> {p.syncthing_exe}")
        else:
            warn(f"syncthing.exe is configured outside the home ({p.syncthing_exe}); --syncthing-from ignored")
    if p.syncthing_exe.is_file():
        info = ctx.stproc.exe_info()

        def upd(c):
            c["syncthing"]["version"] = info["version"]
            c["syncthing"]["sha256"] = info["sha256"]
        ctx.conf.update_and_save(upd)
        ok(f"syncthing.exe {info['version']} sha256 {info['sha256'][:12]}... ({info['size']} bytes)")
    else:
        ctx.conf.save()
        warn(f"{p.syncthing_exe} is missing: copy it there and run init again")
    ok(f"config written to {ctx.conf.file}")
    # 3. engine marker (spec 5.1)
    try:
        m = ctx.marker.write(apps_from_conf(ctx.conf, ctx.test))
        ok(f"engine marker {p.marker} ({len(m.get('apps') or {})} apps, enabled={m.get('enabled')})")
    except (MarkerError, OSError) as e:
        fail(f"engine marker: {e}")
    # 4. Syncthing home (generate + 3.1 options)
    try:
        r = ctx.stproc.init_home()
        if r.get("skipped"):
            warn(f"Syncthing home not set up: {r['skipped']}")
        else:
            ok(f"Syncthing home {ctx.stproc.home} (device {r.get('device_id', '')[:7]}, "
               f"{'generated, ' if r.get('generated') else ''}{len(r.get('changes') or [])} config changes)")
    except (STError, OSError) as e:
        fail(f"Syncthing home: {e}")
    # 5. Cloud folders with ignore files, _server, SERVER-APPS.md, CLAUDE.md (spec 2.3, 3.3)
    for d in (p.cloud_root, p.extra_ws):
        d.mkdir(parents=True, exist_ok=True)
    for folder, kind in ((p.apps_ws, "apps"), (p.files_ws, "files")):
        res = write_folder_ignores(folder, kind)
        ok(f"{folder}: .stignore {'written' if res['stignore'] else 'unchanged'}, .stglobalignore "
           f"{'created' if res['stglobalignore'] else 'kept'}")
    for sub in ("apps", "logs", "suggested", "conflicts", "bootstrap"):
        (p.server_dir / sub).mkdir(parents=True, exist_ok=True)
    t_sa = p.template("SERVER-APPS.md")
    if t_sa.is_file():
        if _copy_if_changed(t_sa, p.apps_ws / "SERVER-APPS.md", ctx):
            ok("SERVER-APPS.md written to the Apps folder")
    else:
        warn("templates\\SERVER-APPS.md missing (U8); not written")
    # CLAUDE.md belongs to the owner's PCs: asus never creates or edits it. A copy made here would meet the owner's own
    # APPLICATIONS\CLAUDE.md at the first sync as a CONFLICT (and could replace it on home-pc). The join script on each
    # PC adds the line @SERVER-APPS.md to the PC's CLAUDE.md (or creates one with just that line).
    claude_md = p.apps_ws / "CLAUDE.md"
    if not claude_md.exists():
        ok("CLAUDE.md for the Apps folder comes from the PCs (joining a PC adds @SERVER-APPS.md); not created here")
    elif "@SERVER-APPS.md" not in claude_md.read_text(encoding="utf-8-sig", errors="replace"):
        warn("CLAUDE.md in the Apps folder does not import @SERVER-APPS.md; running the join script again on home-pc "
             "adds the line (asus does not edit the owner's CLAUDE.md)")
    # 6. README in the live APPLICATIONS folder
    readme = (f"These are the LIVE copies of the apps that run on this server ({NAME}).\r\n"
              f"Do not edit them here: edit on home-pc (or any joined PC), or in {p.apps_ws} on this server.\r\n"
              "Changes are tested and put live automatically; edits made here are copied back or undone.\r\n")
    if p.live_apps_root.is_dir() or ctx.test:
        p.live_apps_root.mkdir(parents=True, exist_ok=True)
        rp = p.live_apps_root / README_NAME
        try:
            cur = rp.read_bytes()
        except OSError:
            cur = None
        if cur != readme.encode("utf-8"):
            ctx.state.write_bytes_atomic(rp, readme.encode("utf-8"))
            ok(f"{rp}")
    else:
        warn(f"{p.live_apps_root} does not exist; README not written")
    # 7. doctor\ and agent\ (H7)
    for d in (p.doctor, p.doctor_runs, p.agent):
        d.mkdir(parents=True, exist_ok=True)
    a_ps1, a_vbs = p.template("agent.ps1"), p.template("agent.vbs")
    if a_ps1.is_file():
        _copy_if_changed(a_ps1, p.agent / "agent.ps1", ctx)
        if a_vbs.is_file():
            _copy_if_changed(a_vbs, p.agent / "agent.vbs", ctx)
        data = (p.agent / "agent.ps1").read_bytes()
        ver = {"version": agent_version(data.decode("utf-8-sig", "replace")), "sha256": _sha(data)}
        ctx.state.write_json_atomic(p.agent / "version.json", ver)
        ok(f"agent {ver['version']} in {p.agent}")
    else:
        warn("templates\\agent.ps1 missing (U10); agent\\ left empty")
    # 8. legacy baseline (U5)
    mod, err = import_module("hub.legacy", ctx.log)
    if mod is not None and callable(getattr(mod, "baseline", None)):
        try:
            _call_baseline(mod.baseline, ctx)
            ok("legacy baseline recorded (hub.legacy.baseline)")
        except Exception as e:
            fail(f"hub.legacy.baseline failed: {type(e).__name__}: {e}")
    elif err == "absent":
        warn("hub.legacy not present (U5); no baseline")
    # 9. module init hooks (in load order)
    for name in MODULE_ORDER:
        mod, err = import_module(name, ctx.log)
        fn = getattr(mod, "init", None) if mod is not None else None
        if callable(fn):
            try:
                fn(ctx)
                ok(f"{name}.init")
            except Exception as e:
                fail(f"{name}.init failed: {type(e).__name__}: {e}")
    # 10. compression (H6)
    if "--no-compress" not in args and ctx.conf["compress"].get("enabled"):
        from .compress import Compressor
        comp = Compressor(ctx)
        st = comp.attribute_pass()
        comp.measure()
        ok(f"compression: {st['dirs']} folders, {st['files']} files marked compressed")
    _say(f"{NAME} hub init ({'TEST instance, ' if ctx.test else ''}home {p.home})")
    for line in report:
        _say(line)
    _say("done" if rc == 0 else "finished with problems")
    return rc


def _call_baseline(fn, ctx):
    import inspect
    try:
        n = len(inspect.signature(fn).parameters)
    except (TypeError, ValueError):
        n = 1
    return fn(ctx) if n >= 1 else fn()


# ---- status / doctor ---------------------------------------------------------------------------------------------

def _ping(port: int) -> dict | None:
    import http.client
    if not port:
        return None
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        c.request("GET", "/api/ping", headers={"Host": f"127.0.0.1:{port}"})
        r = c.getresponse()
        return json.loads(r.read().decode("utf-8")) if r.status == 200 else None
    except (OSError, ValueError, http.client.HTTPException):
        return None
    finally:
        c.close()


def _hub_port(ctx) -> int:
    run = ctx.state.read_json("hub-run.json", default={}) or {}
    return int(run.get("port") or ctx.conf["ports"]["hub"] or 0)


def status(ctx, args: list) -> int:
    from . import alarms as _alarms
    port = _hub_port(ctx)
    pong = _ping(port)
    _say(f"{NAME} hub {__version__} - home {ctx.home}{' (TEST instance)' if ctx.test else ''}")
    _say(f"hub: {'running, pid ' + str(pong.get('pid')) + ' on port ' + str(port) if pong else 'not answering'}")
    st = ctx.st
    if not st.enabled:
        _say("Syncthing: disabled for this instance")
    elif st.health():
        try:
            s = st.status()
            v = st.version()
            _say(f"Syncthing: up ({v.get('version')}), device {s.get('myID', '')[:7]}, uptime {s.get('uptime')} s")
            for f in st.folders():
                try:
                    d = st.db_status(f["id"])
                    _say(f"  folder {f['id']}: {d.get('state')}, need {d.get('needFiles', 0)} files / "
                         f"{d.get('needBytes', 0)} bytes, errors {d.get('pullErrors', 0)}")
                except STError as e:
                    _say(f"  folder {f['id']}: {e}")
        except STError as e:
            _say(f"Syncthing: answers but {e}")
    else:
        _say(f"Syncthing: down ({st.gui})")
    ok, why = ctx.marker.validate()
    _say(f"engine marker: {'valid' if ok else 'NOT valid'} ({why})")
    al = _alarms.read_file(ctx.paths.state / "alarms.json")
    _say(f"alarms: {len(al)}")
    for a in al:
        _say(f"  [{a.get('level')}] {a.get('key')}: {a.get('text')}")
    return 0


def _engine_check(live: Path, ctx) -> tuple:
    """Run `python -m app.engine check --root <live>` in the live folder with a clean environment."""
    if not (live / "app" / "engine.py").is_file():
        return None, "not guarded yet (no app\\engine.py)"
    if ctx.test:                      # a test instance checks its temp copies with the staging environment as is
        env = dict(os.environ)
    else:                             # the live check must not inherit test/staging overrides
        env = {k: v for k, v in os.environ.items()
               if not (k.startswith("RT_") or k.startswith("TVC_") or k == "HUB_STAGING")}
    try:
        r = subprocess.run([str(ctx.paths.python), "-m", "app.engine", "check", "--root", str(live)], cwd=str(live),
                           env=env, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
                           creationflags=0x08000000)
    except (OSError, subprocess.SubprocessError) as e:
        return None, f"could not run the check: {e}"
    try:
        out = json.loads(r.stdout.strip().splitlines()[-1]) if r.stdout.strip() else {}
    except (ValueError, IndexError):
        out = {}
    mode = out.get("mode") or "?"
    why = str(out.get("why", (r.stdout + r.stderr).strip()[-200:]))
    if mode == "unknown" and "fence_ok_at" in why:
        # Reverse Trading (money-3): the running hub's engine fence renews engine.json fence_ok_at; without it RT is
        # view-only. Say so in plain words (the hub must be running; its engine-lease alarm says what it waits for).
        why = ("the hub's engine fence has not confirmed yet (is the hub running? hub.py status shows the "
               f"engine-lease alarm) - {why}")
    return mode == "engine" and r.returncode == 0, f"mode {mode}: {why}"


def doctor(ctx, args: list) -> int:
    p = ctx.paths
    problems = 0

    def line(good, msg):
        nonlocal problems
        if good is False:
            problems += 1
        _say(f"  {'ok  ' if good else ('FAIL' if good is False else '--  ')}  {msg}")

    _say(f"{NAME} doctor - home {ctx.home}{' (TEST instance)' if ctx.test else ''}")
    line(True, f"hub.json valid ({ctx.conf.file})")
    # Syncthing exe and home
    if p.syncthing_exe.is_file():
        info = ctx.stproc.exe_info()
        want = (ctx.conf["syncthing"].get("sha256") or "").upper()
        line(not want or want == info["sha256"],
             f"syncthing.exe {info['version']} sha256 {'matches hub.json' if want == info['sha256'] else 'differs from hub.json (run init)' if want else 'not recorded yet'}")
    else:
        line(False if ctx.stproc.enabled else None, f"{p.syncthing_exe} missing")
    if ctx.stproc.enabled:
        cfgx = p.syncthing_config
        line(cfgx.is_file() and (p.syncthing_home / "cert.pem").is_file(), f"Syncthing home {p.syncthing_home}")
        if ctx.st.health():
            try:
                my = ctx.st.my_id()
                exp = ctx.stproc.device_id()
                line(my == exp, f"Syncthing up on {ctx.st.gui}, device {my[:7]} {'is ours' if my == exp else 'is NOT ours'}")
                bad = ctx.st.check_options()
                line(not bad, "3.1 options " + ("ok" if not bad else "differ: " + "; ".join(bad)))
            except STError as e:
                line(False, f"Syncthing REST: {e}")
        else:
            line(None, f"Syncthing not running on {ctx.st.gui} (the hub starts it)")
    # marker
    if "--fix-marker" in args:
        try:
            ctx.marker.fix(apps_from_conf(ctx.conf, ctx.test))
            line(True, f"engine marker rewritten ({p.marker})")
        except MarkerError as e:
            line(False, f"could not rewrite the marker: {e}")
    good, why = ctx.marker.validate()
    line(good, f"engine marker {p.marker}: {why}")
    m = ctx.marker.read() or {}
    for app_id, live in (m.get("apps") or {}).items():
        lp = Path(live)
        if not lp.is_dir():
            line(False, f"{app_id}: live folder {lp} missing")
            continue
        res, text = _engine_check(lp, ctx)
        line(res, f"{app_id}: {text}")
    # ignore files
    for folder, kind in ((p.apps_ws, "apps"), (p.files_ws, "files")):
        try:
            cur = (folder / ".stignore").read_bytes()
        except OSError:
            cur = None
        line(cur == read_template(kind, "local") or (cur is not None and cur.endswith(read_template(kind, "local"))),
             f"{folder}\\.stignore matches the template")
        line((folder / ".stglobalignore").is_file(), f"{folder}\\.stglobalignore present")
    # hub
    port = _hub_port(ctx)
    pong = _ping(port)
    line(bool(pong) if not ctx.test else (True if pong else None), f"hub on port {port}: "
         f"{'answers' if pong else 'not answering'}")
    # tailnet (live only)
    if ctx.tsserve.enabled:
        try:
            have = ctx.tsserve.read()
            tcp = ctx.tsserve.tcp_port()
            approved = ctx.conf["tailnet"].get("tcp_approved")
            line(tcp in have["tcp"] if approved else None,
                 f"tailnet TCP {tcp}: {'published' if tcp in have['tcp'] else 'not published'}"
                 f"{'' if approved else ' (not approved yet: hub.py serve-tcp on)'}")
            for port_s, target in ctx.conf["tailnet"]["legacy_http"].items():
                line(have["http"].get(int(port_s)) == target, f"tailnet HTTP {port_s} -> {target}")
        except (RuntimeError, ValueError) as e:
            line(False, f"tailscale serve status: {e}")
    _say("no problems found" if not problems else f"{problems} problem(s)")
    return 0 if not problems else 1


# ---- small commands -----------------------------------------------------------------------------------------------

def engine_cmd(ctx, args: list) -> int:
    sub = args[0] if args else "status"
    try:
        if sub == "status":
            good, why = ctx.marker.validate()
            m = ctx.marker.read()
            _say(json.dumps(m, indent=1) if m else "(no marker)")
            _say(f"valid: {good} ({why})")
            age = ctx.marker.lease_age()
            _say("engine fence lease (fence_ok_at): " + ("none (Reverse Trading on asus is view-only until the running "
                                                         "hub's fence confirms)" if age is None else f"{age:.0f} s old"
                                                         + (" (too old: Reverse Trading on asus is view-only)"
                                                            if age > 120 else "")))
            return 0 if good else 1
        if sub == "on":
            force = "--force" in args[1:]
            blk = ctx.fence.blocking_claim()
            if blk is not None and not force:
                _say(f"refused: {blk['text']}, and that claim is not released yet (still claimed: "
                     f"{', '.join(blk['open'])}). If asus traded now, two engines would trade the same account.")
                if blk.get("invalid"):
                    _say(f"The claim file {ctx.fence.file} is not one that 'python -m app.engine claim' writes "
                         f"({blk['invalid']}). If no PC took over the engine, delete that file and run this again.")
                _say(blk["how"])
                _say(f"Only if {blk['machine']} is gone for good and can never run the app again: "
                     "hub.py engine on --force")
                return 1
            if blk is not None:
                _say(f"WARNING: --force: {blk['text']} and was not released. If {blk['machine']} still runs the "
                     "app, TWO ENGINES now trade the same account. Step it down there at once "
                     "(python -m app.engine unclaim).")
            m = ctx.marker.set(enabled=True)
            had = ctx.fence.resolve_current()
            _say(f"engine enabled{' (the claim file was marked handled)' if had else ''}: enabled_at {m.get('enabled_at')}")
            _say("Reverse Trading on asus trades again once the running hub's engine fence confirms (its next pass, "
                 "within about 10 s; hub.py status shows the engine-lease alarm while it waits).")
            return 0
        if sub == "off":
            ctx.marker.set(enabled=False, standby_reason="switched off with hub.py engine off")
            _say("engine on standby (enabled:false); the apps on asus become view-only within 5 s")
            return 0
        if sub == "lookup-verified":
            ctx.marker.set(clientid_lookup_verified=True)
            _say("clientid_lookup_verified set")
            return 0
    except MarkerError as e:
        _say(f"error: {e}")
        return 1
    _say("usage: hub.py engine status|on [--force]|off|lookup-verified")
    return 2


def serve_tcp_cmd(ctx, args: list) -> int:
    sub = args[0] if args else "status"
    ts = ctx.tsserve
    fake = " (test instance: tailscale is not run)" if not ts.enabled else ""
    if sub in ("on", "off"):
        rc, out = ts.serve_tcp(sub == "on")
        _say(f"serve-tcp {sub}: {'ok' if rc == 0 else 'FAILED ' + out}{fake}")
        if fake:
            _say("  would run: tailscale " + " ".join(ts.runner.calls[-1]))
        return 0 if rc == 0 else 1
    if sub == "status":
        try:
            have = ts.read()
        except (RuntimeError, ValueError) as e:
            _say(f"error: {e}")
            return 1
        _say(f"tcp_approved: {ctx.conf['tailnet'].get('tcp_approved')}{fake}")
        _say(f"TCP: {json.dumps(have['tcp'])}")
        _say(f"HTTP: {json.dumps(have['http'])}")
        return 0
    _say("usage: hub.py serve-tcp on|off|status")
    return 2


def st_cmd(ctx, cmd: str, args: list) -> int:
    k = ctx.stproc
    if not k.enabled:
        _say("Syncthing is disabled for this instance (syncthing.gui is empty)")
        return 1
    if cmd == "st-start":
        if ctx.st.health():
            _say(f"already running; adopted: {k.adopt()}")
            return 0
        try:
            pid = k.start(wait_s=45)
        except STError as e:
            _say(f"error: {e}")
            return 1
        good = k.adopt()
        _say(f"started pid {pid}; adopted: {good}")
        return 0 if good else 1
    if cmd == "st-stop":
        good = k.stop()
        _say("stopped" if good else "could not stop it")
        return 0 if good else 1
    up = ctx.st.health()
    _say(f"Syncthing on {ctx.st.gui}: {'up' if up else 'down'}")
    if up:
        try:
            _say(f"device {ctx.st.my_id()}, version {ctx.st.version().get('version')}")
            for f in ctx.st.folders():
                _say(f"  folder {f['id']} {f['type']} {f['path']}")
        except STError as e:
            _say(f"error: {e}")
    return 0


def compress_cmd(ctx, args: list) -> int:
    from .compress import Compressor
    comp = Compressor(ctx)
    sub = args[0] if args else "status"
    if sub == "pass":
        _say(json.dumps(comp.attribute_pass()))
        comp.measure()
    elif sub == "lzx":
        _say(json.dumps(comp.lzx_pass(until=time.time() + 3 * 3600)))
        comp.measure()
    elif sub == "measure":
        comp.measure()
    elif sub != "status":
        _say("usage: hub.py compress pass|lzx|measure|status")
        return 2
    _say(json.dumps(comp.storage(), indent=1))
    return 0


def serve(ctx, args: list) -> int:
    port = int(_opt(args, "--port", 0) or ctx.conf["ports"]["hub"] or 0)
    if not port:
        _say("serve needs --port N for a test instance")
        return 2
    services = _opt(args, "--services")
    services = tuple(s.strip() for s in services.split(",") if s.strip()) if services else None
    modules = _opt(args, "--modules")
    modules = tuple(m.strip() for m in modules.split(",") if m.strip()) if modules is not None else None
    if "--no-syncthing" in args:
        services = tuple(s for s in (services or ("keeper", "events", "tsserve", "apphealth", "fence"))
                         if s not in ("keeper", "events"))
    kw = {}
    if services is not None:
        kw["services"] = services
    if modules is not None:
        kw["modules"] = modules
    hub = Hub(ctx, port, reload=False if "--no-reload" in args else None, **kw)
    return hub.run()


# ---- entry -------------------------------------------------------------------------------------------------------

def main(argv: list | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        home_opt, conf_opt, rest = parse_globals(argv)
    except SystemExit as e:
        _say(str(e))
        return 2
    if not rest or rest[0] in ("-h", "--help", "help"):
        _say(USAGE)
        return 0 if rest else 2
    cmd, args = rest[0], rest[1:]
    home, explicit = resolve_home(home_opt)
    if not explicit and not _config.is_live_home(home):
        _say(f"this copy of the hub is at {home}, not {LIVE_HOME}: pass --home <dir> to run a test instance")
        return 2
    try:
        ctx = build_ctx(home, conf_opt, offline=cmd != "serve", log_stderr=False if cmd != "serve" else None)
    except _config.ConfigError as e:
        _say(f"config error: {e}")
        return 2
    try:
        if cmd == "init":
            return init(ctx, args)
        if cmd == "serve":
            return serve(ctx, args)
        if cmd == "status":
            return status(ctx, args)
        if cmd == "doctor":
            return doctor(ctx, args)
        if cmd == "engine":
            return engine_cmd(ctx, args)
        if cmd == "serve-tcp":
            return serve_tcp_cmd(ctx, args)
        if cmd in ("st-start", "st-stop", "st-status"):
            return st_cmd(ctx, cmd, args)
        if cmd == "compress":
            return compress_cmd(ctx, args)
        if cmd in DEPLOY_CMDS or cmd == "join-code":
            modname = "hub.deploy" if cmd in DEPLOY_CMDS else "hub.pairing"
            mod, err = import_module(modname, ctx.log)
            fn = getattr(mod, "cli", None) if mod is not None else None
            if not callable(fn):
                _say(f"{modname} is not installed here ({err or 'no cli()'})")
                return 1
            return int(call_cli(fn, [cmd] + args, ctx) or 0)
        fn = module_cli(ctx, cmd)
        if fn is not None:
            return int(call_cli(fn, [cmd] + args, ctx) or 0)
        _say(f"unknown command {cmd!r}\n{USAGE}")
        return 2
    except _config.ConfigError as e:
        _say(f"config error: {e}")
        return 2
