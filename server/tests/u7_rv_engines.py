"""Review regression tests for the join's old-engine step (money-1 / windows-1 / install-1 / money-6), the Tailscale
address check (security-2), the OneDrive pin (windows-5) and the tray wording (ux-5).

Real Reverse Trading is started "module-style": `python -m app.supervisor run` with only a working folder, and the
supervisor starts `python server.py --no-browser` with cwd = the app folder. No command line names the folder, so the
old join (which looked for python processes whose command line contains the folder) never found it. Here a fake RT
with that exact process shape is started through Start-Process -WorkingDirectory, and the join's engine step must find
it by its PORT and stop it - with the app folder known (Apps join), found by a search (Files-only join), or unknown
(pid chain). If it cannot be stopped the step returns 8 (the join stops before anything is installed).

Ports 19184-19185 (fix-client range 19180-19189), 127.0.0.1 only. Every process started here is ended in tearDown.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
import unittest
import urllib.request
from pathlib import Path

import u7_support as s

PORT_A = 19184
PORT_B = 19185
T7_RV = s.TESTS_DIR / "t7_rv_engines.ps1"

SUPERVISOR_PY = r'''"""fake app.supervisor (review test): the shape of Reverse Trading's supervisor"""
import json, os, subprocess, sys, time, urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUN = os.path.join(ROOT, "run")
FLAG = os.path.join(RUN, "stop-requested")


def cfg():
    with open(os.path.join(ROOT, "rv_engine.json"), encoding="utf-8") as f:
        return json.load(f)


def note_pid(kind):
    os.makedirs(RUN, exist_ok=True)
    with open(os.path.join(RUN, "pids.txt"), "a", encoding="ascii") as f:
        f.write("%s %d\n" % (kind, os.getpid()))


def run():
    note_pid("supervisor")
    if os.path.exists(FLAG):
        os.remove(FLAG)
    while True:
        p = subprocess.Popen([sys.executable, "server.py", "--no-browser"], cwd=ROOT, creationflags=0x08000000)
        p.wait()
        if os.path.exists(FLAG):
            break
        time.sleep(2)          # restarts its server (RT: 5 s backoff)


def stop():
    os.makedirs(RUN, exist_ok=True)
    with open(FLAG, "w") as f:
        f.write("1")
    req = urllib.request.Request("http://127.0.0.1:%d/api/shutdown" % cfg()["port"], data=b"{}", method="POST",
                                 headers={"X-RT": "1", "Content-Type": "application/json"})
    try:
        urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=5).read()
    except Exception:
        pass
    end = time.time() + 5
    while time.time() < end:
        try:
            urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                "http://127.0.0.1:%d/api/status" % cfg()["port"], timeout=1).read()
        except Exception:
            return
        time.sleep(0.3)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    if cmd == "run":
        run()
    elif cmd == "stop":
        stop()
'''

SERVER_PY = r'''"""fake engine server (review test): answers /api/status like a standalone engine"""
import json, os, sys, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(ROOT, "rv_engine.json"), encoding="utf-8") as f:
    CFG = json.load(f)
os.makedirs(os.path.join(ROOT, "run"), exist_ok=True)
with open(os.path.join(ROOT, "run", "pids.txt"), "a", encoding="ascii") as f:
    f.write("server %d\n" % os.getpid())


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if self.path.startswith("/api/status"):
            return self._send(200, {"ok": True, "mirror": {"on": True}, "rv_fake": True})
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            self.rfile.read(n)
        if self.path == "/api/shutdown":
            if CFG.get("mode") == "stubborn":
                return self._send(403, {"error": "refused"})
            self._send(200, {"ok": True})
            threading.Thread(target=srv.shutdown, daemon=True).start()
            return
        return self._send(404, {"error": "not found"})


srv = ThreadingHTTPServer(("127.0.0.1", CFG["port"]), H)
srv.serve_forever()
'''


def make_fake_rt(root: Path, name: str, port: int, mode: str = "engine") -> Path:
    """A folder with the RT fingerprint whose app\\supervisor.py / server.py really run (no data\\ folder)."""
    d = Path(root) / name
    (d / "app").mkdir(parents=True, exist_ok=True)
    (d / "app" / "__init__.py").write_text("", encoding="ascii")
    (d / "app" / "oanda.py").write_text("# fake\n", encoding="ascii")
    (d / "app" / "account.py").write_text("# fake\n", encoding="ascii")
    (d / "app" / "supervisor.py").write_text(SUPERVISOR_PY, encoding="ascii")
    (d / "server.py").write_text(SERVER_PY, encoding="ascii")
    (d / "rv_engine.json").write_text(json.dumps({"port": port, "mode": mode}), encoding="ascii")
    return d


def status_ok(port: int) -> bool:
    assert port not in s.LIVE_PORTS
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                "http://127.0.0.1:%d/api/status" % port, timeout=2) as r:
            return r.status == 200 and b"mirror" in r.read()
    except Exception:
        return False


class EngineCase(unittest.TestCase):
    def setUp(self):
        for p in (PORT_A, PORT_B):
            if not s.port_free(p):
                self.skipTest("port %d is in use" % p)
        self.base = s.fresh_dir("rv-engines")
        self.profile = self.base / "profile"
        (self.profile / "Desktop").mkdir(parents=True)
        self.apps_root = self.base / "Apps Root"
        self.apps_root.mkdir()
        self.started = []           # fake app folders whose run\pids.txt lists what to end

    def tearDown(self):
        for d in self.started:
            pids = set()
            try:
                for line in (d / "run" / "pids.txt").read_text(encoding="ascii").splitlines():
                    parts = line.split()
                    if len(parts) == 2 and parts[1].isdigit():
                        pids.add(int(parts[1]))
            except OSError:
                pass
            for pid in pids:
                s.kill_tree(pid)
        for p in (PORT_A, PORT_B):
            s.wait_until(lambda: not status_ok(p), 10)
        s.remove_dir(self.base)

    def env(self, ports: str, answers: str = "") -> dict:
        extra = {"HOMECLOUD_TEST_ENGINE_PORTS": ports}
        if answers:
            extra["HOMECLOUD_TEST_ANSWERS"] = answers
        return s.staging_env(self.base, profile=self.profile, extra=extra)

    def start_engine(self, folder: Path, port: int) -> None:
        """`python -m app.supervisor run` with only a working folder (how start.bat / the boot task start RT)."""
        self.started.append(folder)
        env = self.env("")
        env["RV_PY"] = s.PYTHON
        env["RV_DIR"] = str(folder)
        rc, out = s.run_ps(["-Command",
                            "$p = Start-Process -FilePath $env:RV_PY -ArgumentList '-m app.supervisor run' "
                            "-WorkingDirectory $env:RV_DIR -WindowStyle Hidden -PassThru; $p.Id"], env=env, timeout=60)
        self.assertEqual(rc, 0, out)
        self.assertTrue(s.wait_until(lambda: status_ok(port), 20), "the fake engine did not start")
        # the process shape that defeated the old command-line check: no command line names the folder
        rows = s.processes_matching(str(folder))
        self.assertEqual([r for r in rows if "python" in r[1].lower()], [],
                         "a fake engine command line names its folder; the test would not reproduce money-1")

    def run_step(self, scenario: str, ports: str, answers: str = "", timeout: float = 240) -> dict:
        rc, out = s.run_ps(["-File", str(T7_RV), "-Scenario", scenario, "-Work", str(self.base / "work"),
                            "-AppsRoot", str(self.apps_root)], env=self.env(ports, answers), timeout=timeout)
        m = re.search(r"^RESULT (\{.*\})\s*$", out, re.M)
        self.assertIsNotNone(m, out[-4000:])
        self.assertEqual(rc, 0, out[-4000:])
        res = json.loads(m.group(1))
        res["_out"] = out
        return res


class TestEngineStep(EngineCase):
    def test_apps_join_stops_a_module_style_engine_found_by_its_port(self):
        rt = make_fake_rt(self.apps_root, "Reverse Trading", PORT_A)
        self.start_engine(rt, PORT_A)
        res = self.run_step("apps", "rt=%d" % PORT_A, "engines=Y")
        self.assertEqual(res["rc"], 0, res["_out"][-3000:])
        self.assertEqual(res["stopped"], ["Reverse Trading"], res["_out"][-3000:])
        self.assertEqual(res["running"], [])
        self.assertFalse(res["engine_after"]["rt"])
        self.assertTrue((rt / "run" / "stop-requested").exists(), "the app's own stop command was used")
        time.sleep(4)       # longer than the fake supervisor's restart backoff
        self.assertFalse(status_ok(PORT_A), "the engine came back")

    def test_files_only_join_searches_the_app_folder_and_stops_it(self):
        rt = make_fake_rt(self.apps_root, "Reverse Trading", PORT_A)
        self.start_engine(rt, PORT_A)
        res = self.run_step("search", "rt=%d" % PORT_A)      # no answer given: the default is Y
        self.assertEqual(res["rc"], 0, res["_out"][-3000:])
        self.assertEqual(res["stopped"], ["Reverse Trading"], res["_out"][-3000:])
        self.assertFalse(res["engine_after"]["rt"])
        self.assertTrue((rt / "run" / "stop-requested").exists(), "found by the search and stopped by its stop command")

    def test_unknown_folder_ends_the_supervisor_chain_by_pid(self):
        rt = make_fake_rt(self.base / "elsewhere", "Reverse Trading", PORT_A)
        self.start_engine(rt, PORT_A)
        res = self.run_step("nofolder", "rt=%d" % PORT_A, "engines=Y")
        self.assertEqual(res["rc"], 0, res["_out"][-3000:])
        self.assertEqual(res["stopped"], ["Reverse Trading"], res["_out"][-3000:])
        self.assertFalse((rt / "run" / "stop-requested").exists(), "no folder was known: no stop command")
        time.sleep(4)       # a surviving supervisor would have restarted the server by now
        self.assertFalse(status_ok(PORT_A), "the supervisor restarted the engine: it was not ended first")

    def test_declined_keeps_running_and_is_reported(self):
        rt = make_fake_rt(self.apps_root, "Reverse Trading", PORT_A)
        self.start_engine(rt, PORT_A)
        res = self.run_step("apps", "rt=%d" % PORT_A, "engines=N")
        self.assertEqual(res["rc"], 0)
        self.assertEqual(res["stopped"], [])
        self.assertEqual(res["running"], ["Reverse Trading"], "detect.local_engines_running tells the hub")
        self.assertTrue(res["engine_after"]["rt"])
        self.assertIn("keeps running on this PC", res["_out"])

    def test_an_engine_that_cannot_be_stopped_aborts_the_join(self):
        rt = make_fake_rt(self.apps_root, "Reverse Trading", PORT_A, mode="stubborn")
        self.start_engine(rt, PORT_A)
        res = self.run_step("stubborn", "rt=%d" % PORT_A, "engines=Y")
        self.assertEqual(res["rc"], 8, res["_out"][-3000:])
        self.assertEqual(res["stopped"], [])
        self.assertEqual(res["running"], ["Reverse Trading"])
        self.assertTrue(res["engine_after"]["rt"])
        self.assertIn("could not be stopped", res["_out"])
        self.assertIn("Nothing was installed", res["_out"])
        self.assertIn("Access is denied", res["_out"])

    def test_two_engines_and_a_quiet_port(self):
        rt = make_fake_rt(self.apps_root, "Reverse Trading", PORT_A)
        self.start_engine(rt, PORT_A)
        # PORT_B (hanko) answers nothing: no question, nothing stopped for it
        res = self.run_step("apps", "rt=%d;hanko=%d" % (PORT_A, PORT_B), "engines=Y")
        self.assertEqual(res["rc"], 0, res["_out"][-3000:])
        self.assertEqual(res["stopped"], ["Reverse Trading"])
        self.assertEqual(res["engine_after"], {"rt": False, "hanko": False})


class TestOffline(unittest.TestCase):
    def test_offline_checks(self):
        base = s.fresh_dir("rv-offline")
        try:
            env = s.staging_env(base, profile=base / "profile")
            rc, out = s.run_ps(["-File", str(T7_RV), "-Scenario", "unit", "-Work", str(base / "work")], env=env,
                               timeout=300)
            passes = re.findall(r"^PASS (.+)$", out, re.M)
            fails = re.findall(r"^FAIL (.+)$", out, re.M)
            self.assertEqual(fails, [], out[-4000:])
            self.assertGreaterEqual(len(passes), 9, out[-4000:])
            self.assertIn("SUMMARY pass=%d fail=0" % len(passes), out)
            self.assertEqual(rc, 0, out[-4000:])
        finally:
            s.remove_dir(base)

    def test_scripts_parse_and_stay_ascii(self):
        for p in (s.JOIN_PS1, s.LEAVE_PS1, T7_RV):
            data = Path(p).read_bytes()
            self.assertTrue(all(b < 128 for b in data), "%s is not pure ASCII" % p)
        rc, out = s.run_ps(["-Command",
                            "$n = 0; foreach ($f in @($env:RV_A, $env:RV_B, $env:RV_C)) { $e = $null; "
                            "[void][System.Management.Automation.Language.Parser]::ParseFile($f, [ref]$null, [ref]$e); "
                            "$n += @($e).Count }; $n"],
                           env=dict(os.environ, RV_A=str(s.JOIN_PS1), RV_B=str(s.LEAVE_PS1), RV_C=str(T7_RV)), timeout=60)
        self.assertEqual(out.strip(), "0", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
