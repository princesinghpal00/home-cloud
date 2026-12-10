"""T5 rehearsal (spec 9 U5): the three legacy apps, as TEST COPIES, through the real deployer.

Only with U5_T5=1 (run_u5_tests.ps1 -T5): it copies the real apps (read only, with the H10 robocopy rule: no data\\,
.git, venvs, caches), runs the copies on 18910 (Reverse Trading), 18911 (Hankotrade), 18912 (Trading View Copy) with
HUB_STAGING=1, their own data folder and port (RT_DATA_DIR/RT_PORT, TVC_DATA_DIR/TVC_PORT/TVC_NO_THREADS) and
LOCALAPPDATA/APPDATA/TEMP/TMP inside the test folder, an HTTP(S) proxy that goes nowhere, a PATH without claude, and
their automatic fixers turned off (data\\autofix.json / TVC_FIXER_CMD). No copy has an account, a token or the
Hankotrade sign-in: nothing can reach a broker. Their tests run in the deployer's stage on 18913-18915.

Test-only settings (UNIT-REPORT deviations): health checks "status"+"started" and no engine pre-check (the current
code has no engine block yet), the RT trading guard is a stand-in pattern that exists in today's app/oanda.py, no
blackout. RT/Hankotrade run under testdata/u5/t5_runner.py instead of their own supervisor (that one re-launches
itself detached). The "deploying.lock holds the watcher" case is skipped until the apps honour the lock (U1/U2).
"""
from __future__ import annotations

import json
import os
import subprocess
import time
import unittest
import urllib.request
from pathlib import Path

from u5_support import (PYTHON, TESTDATA, ErrorLog, FakeChat, FakeDoctor, base_conf, fresh_dir, make_ctx, port_free,
                        quiet_logging, remove_dir)

from hub import legacy as hlegacy
from hub.deploy import Deployer
from hub.testkit import FakeST
from hub.web import pid_listening

REAL = {"reverse-trading": Path(r"C:\Users\princ\OneDrive\Desktop\Reverse Trading APp\Reverse Trading"),
        "hankotrade": Path(r"C:\Users\princ\OneDrive\Desktop\APPLICATIONS\Hankotrade App"),
        "trading-view-copy": Path(r"C:\Users\princ\OneDrive\Desktop\APPLICATIONS\Trading View Copy")}
PORTS = {"reverse-trading": 18910, "hankotrade": 18911, "trading-view-copy": 18912}
GATE_PORTS = {"reverse-trading": 18913, "hankotrade": 18914, "trading-view-copy": 18915}
RT_GUARD_FILE = "app/oanda.py"
RT_GUARD_TEXT = "urllib.request.urlopen(req, timeout=self.timeout)"
RT_GUARD = r"urllib\.request\.urlopen\(req, timeout=self\.timeout\)"
PC = "PCPCPCP-AAAAAAA-BBBBBBB-CCCCCCC-DDDDDDD-EEEEEEE-FFFFFFF-GGGGGGG"
TVC_CRASH = '    if PORT == 18912:\n        raise SystemExit("t5: this version crashes on the server only")\n'


def robocopy(src: Path, dst: Path) -> None:
    """The H10 copy rule, exactly."""
    r = subprocess.run(["robocopy", str(src), str(dst), "/E", "/XJ", "/XD", "data", ".git", "__pycache__", ".venv",
                        "venv", "node_modules", ".pytest_cache", "/XF", "*.pyc", "/NFL", "/NDL", "/NJH", "/NJS"],
                       capture_output=True, text=True)
    if r.returncode >= 8:
        raise RuntimeError(f"robocopy {src} -> {dst} failed ({r.returncode}): {r.stdout[-500:]}")


def status(port: int, timeout: float = 20, tries: int = 3) -> dict | None:
    """The copy's /api/status (RT/Hankotrade sometimes take several seconds to answer it)."""
    for i in range(tries):
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                    f"http://127.0.0.1:{port}/api/status", timeout=timeout) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
                return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            if i + 1 < tries:
                time.sleep(1)
    return None


@unittest.skipUnless(os.environ.get("U5_T5") == "1", "T5 rehearsal: run with U5_T5=1 (run_u5_tests.ps1 -T5)")
class T5Rehearsal(unittest.TestCase):
    procs: dict = {}

    @classmethod
    def setUpClass(cls):
        quiet_logging()
        for app_id, src in REAL.items():
            if not (src / "server.py").is_file():
                raise unittest.SkipTest(f"{src} is not on this computer")
        for p in list(PORTS.values()) + list(GATE_PORTS.values()):
            if not port_free(p):
                raise unittest.SkipTest(f"port {p} is busy")
        cls.home = fresh_dir("t5")
        cls.live = {"reverse-trading": cls.home / "t5live" / "Reverse Trading",
                    "hankotrade": cls.home / "t5live" / "Hankotrade App",
                    # its own parent: TVC reads "..\\Reverse Trading\\data" next to itself (nothing there either)
                    "trading-view-copy": cls.home / "t5live-tvc" / "Trading View Copy"}
        cls.data = {k: cls.home / "t5data" / k for k in REAL}
        legacy = {}
        defaults = hlegacy.defaults()
        for app_id in REAL:
            e = dict(defaults[app_id])
            e.update(live=str(cls.live[app_id]), port=PORTS[app_id], deploy="auto", quiet_s=0, test_timeout_s=600,
                     blackout_ny=[], health_checks=["status", "started"], engine_check=False,
                     data_dir=str(cls.data[app_id]))
            env_test = {k: ("{stage_data}" if k.endswith("DATA_DIR") else v) for k, v in e["env_test"].items()}
            env_test[next(k for k in env_test if k.endswith("_PORT"))] = str(GATE_PORTS[app_id])
            e["env_test"] = env_test
            if app_id == "reverse-trading":
                e["guard"] = {"files": [], "regex": {RT_GUARD_FILE: RT_GUARD}}
            elif app_id == "hankotrade":
                e["guard"] = {}
            legacy[app_id] = e
        conf = base_conf(health_window_s=150, poll_s=1, crashloop_s=30, crashloop_down_s=20)
        conf["legacy"] = legacy
        cls.st = FakeST()
        cls.ctx = make_ctx(cls.home, conf, st=cls.st)
        cls.ctx.chat, cls.ctx.doctor = FakeChat(), FakeDoctor()
        cls.errors = ErrorLog()
        p = cls.ctx.paths
        cls.ws = {"reverse-trading": Path(p.rt_ws), "hankotrade": Path(p.apps_ws) / "Hankotrade App",
                  "trading-view-copy": Path(p.apps_ws) / "Trading View Copy"}
        for app_id, src in REAL.items():
            robocopy(src, cls.live[app_id])
            robocopy(cls.live[app_id], cls.ws[app_id])
            cls.data[app_id].mkdir(parents=True, exist_ok=True)
        for app_id in ("reverse-trading", "hankotrade"):                 # their automatic fixer is off in a copy
            (cls.data[app_id] / "autofix.json").write_text('{"enabled": false}', encoding="utf-8")
        cls.nofix = cls.home / "nofix.py"
        cls.nofix.write_text("import sys\nsys.stdin.read()\nprint('t5: no fixer in a test copy')\n", encoding="utf-8")
        cls.baseline = hlegacy.baseline(cls.ctx)
        cls.st.add_folder("apps", p.apps_ws, "Apps", require_ignores=False, devices=[PC])
        cls.st.add_folder("rt", p.rt_ws, "Reverse Trading", require_ignores=False, devices=[PC])
        cls.st.conns = {PC: {"connected": True}}
        try:
            for app_id in REAL:
                cls.start_app(app_id)
            for app_id, port in PORTS.items():
                end = time.time() + 180
                while status(port, timeout=5, tries=1) is None and time.time() < end:
                    time.sleep(1)
                if status(port) is None:
                    raise RuntimeError(f"the {app_id} test copy did not answer on {port}")
        except Exception:
            cls.stop_all()
            raise
        cls.d = Deployer(cls.ctx, disk_free=lambda path: 100.0)
        cls.ctx.deploy = cls.d

    @classmethod
    def app_env(cls, app_id: str, extra: dict) -> dict:
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("RT_", "TVC_", "HANKO_"))}
        base = cls.home / "t5env" / app_id
        for k, sub in (("LOCALAPPDATA", "localappdata"), ("APPDATA", "appdata"), ("TEMP", "temp"), ("TMP", "temp")):
            (base / sub).mkdir(parents=True, exist_ok=True)
            env[k] = str(base / sub)
        win = os.environ.get("SystemRoot") or r"C:\Windows"
        env.update(HUB_STAGING="1", PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1",
                   HTTP_PROXY="http://127.0.0.1:9", HTTPS_PROXY="http://127.0.0.1:9", http_proxy="http://127.0.0.1:9",
                   https_proxy="http://127.0.0.1:9", NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost",
                   PATH=os.pathsep.join([str(Path(PYTHON).parent), os.path.join(win, "System32"), win]))
        env.update(extra)
        return env

    @classmethod
    def start_app(cls, app_id: str) -> None:
        live, data, port = cls.live[app_id], cls.data[app_id], PORTS[app_id]
        if app_id == "trading-view-copy":
            env = cls.app_env(app_id, {"TVC_DATA_DIR": str(data), "TVC_PORT": str(port), "TVC_NO_THREADS": "1",
                                       "TVC_FIXER_CMD": str(cls.nofix), "TVC_CLAUDE_CMD": str(cls.nofix)})
            cmd = [PYTHON, "-m", "app.runner"]
        else:
            env = cls.app_env(app_id, {"RT_DATA_DIR": str(data), "RT_PORT": str(port)})
            cmd = [PYTHON, str(TESTDATA / "t5_runner.py"), str(live), str(data)]
        cls.procs[app_id] = subprocess.Popen(cmd, cwd=str(live), env=env, stdin=subprocess.DEVNULL,
                                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                             creationflags=0x08000000)

    @classmethod
    def stop_all(cls) -> None:
        for app_id, proc in list(cls.procs.items()):
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
            try:
                proc.wait(20)
            except subprocess.TimeoutExpired:
                pass
        cls.procs.clear()
        time.sleep(1)
        for port in list(PORTS.values()) + list(GATE_PORTS.values()):   # a copy left behind on our own test ports
            pid = pid_listening(port)
            if pid:
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True)

    @classmethod
    def tearDownClass(cls):
        try:
            cls.stop_all()
        finally:
            cls.errors.close()
            time.sleep(1)
            remove_dir(cls.home)

    # helpers
    def st_(self, app_id: str) -> dict:
        return self.d.get_state(app_id) or {}

    def drive(self, cond, timeout: float, what: str, app_id: str):
        end = time.time() + timeout
        while time.time() < end:
            self.d.tick()
            self.d.run_pending()
            if cond():
                return
            time.sleep(1)
        self.fail(f"timed out waiting for: {what}; state {self.st_(app_id)}")

    def new_record(self, app_id: str, n_before: int, timeout: float = 600) -> dict:
        self.drive(lambda: len(self.d.deploys(app_id)) > n_before and self.st_(app_id).get("state") != "testing",
                   timeout, f"a deploy record for {app_id}", app_id)
        return self.d.deploys(app_id)[-1]

    def edit(self, app_id: str, rel: str, fn) -> str:
        """Change one workspace file as an editor on the PC would (its line endings kept); returns the old text."""
        p = self.ws[app_id] / rel
        with open(p, encoding="utf-8", newline="") as f:
            old = f.read()
        self.put(app_id, rel, fn(old))
        return old

    def put(self, app_id: str, rel: str, text: str) -> None:
        with open(self.ws[app_id] / rel, "w", encoding="utf-8", newline="") as f:
            f.write(text)

    def step(self, rec: dict, name: str) -> dict:
        return next(s for s in rec["steps"] if s["name"] == name)

    # cases (in order)
    def test_0_bootstrap_equal_copies(self):
        for app_id in REAL:
            self.assertIn("release", self.baseline[app_id], self.baseline)
        self.drive(lambda: all(self.st_(a).get("bootstrap") == "done" and self.st_(a).get("state") == "live"
                               for a in REAL), 120, "bootstrap done", "reverse-trading")
        for app_id in REAL:
            self.assertFalse((self.live[app_id] / "data").exists() and any((self.live[app_id] / "data").iterdir()),
                             f"{app_id}: the copy has a data folder")

    def test_1_rt_web_only_change(self):
        n = len(self.d.deploys("reverse-trading"))
        pid = pid_listening(PORTS["reverse-trading"])
        before = status(PORTS["reverse-trading"])
        self.edit("reverse-trading", "web/css/app.css", lambda t: t + "\n/* t5 rehearsal: web-only change */\n")
        rec = self.new_record("reverse-trading", n)
        self.assertEqual(rec["result"], "deployed", rec)
        self.assertEqual(self.step(rec, "health")["detail"], "healthy")
        self.assertIn("passed", rec["tests"] or "OK")
        self.assertIn("t5 rehearsal", (self.live["reverse-trading"] / "web" / "css" / "app.css").read_text("utf-8"))
        after = status(PORTS["reverse-trading"])
        self.assertGreater(float(after["web_version"]), float(before["web_version"]))
        self.assertEqual(after["started"], before["started"])                      # no restart for page files
        self.assertEqual(pid_listening(PORTS["reverse-trading"]), pid)

    def test_2_rt_code_change_restarts_itself(self):
        n = len(self.d.deploys("reverse-trading"))
        before = status(PORTS["reverse-trading"])
        self.edit("reverse-trading", "app/store.py", lambda t: t + "\n# t5 rehearsal: a code change\n")
        rec = self.new_record("reverse-trading", n)
        self.assertEqual(rec["result"], "deployed", rec)
        self.assertEqual(self.step(rec, "health")["detail"], "healthy (new version running)")
        self.assertGreater(float(status(PORTS["reverse-trading"])["started"]), float(before["started"]))

    def test_3_rt_guard_gone_needs_ok(self):
        n = len(self.d.deploys("reverse-trading"))
        old = self.edit("reverse-trading", RT_GUARD_FILE,
                        lambda t: t.replace(RT_GUARD_TEXT, "urllib.request.urlopen(req, timeout=self.timeout * 1)"))
        self.assertNotEqual(old, (self.ws["reverse-trading"] / RT_GUARD_FILE).read_text("utf-8"))
        rec = self.new_record("reverse-trading", n, 120)
        self.assertEqual(rec["result"], "blocked", rec)              # review fix money-10: never approvable
        self.assertIn("the trading guard in app/oanda.py no longer matches", self.st_("reverse-trading")["reason"])
        self.assertIn(RT_GUARD_TEXT, (self.live["reverse-trading"] / RT_GUARD_FILE).read_text("utf-8"))
        self.assertFalse(any(i["kind"] == "approve" and i.get("app") == "reverse-trading" for i in self.d.needs_you()))
        self.put("reverse-trading", RT_GUARD_FILE, old)                                 # the owner puts it back
        self.drive(lambda: self.st_("reverse-trading").get("state") == "live", 120, "live again", "reverse-trading")
        self.assertEqual(len(self.d.deploys("reverse-trading")), n + 1)

    def test_4_hankotrade_code_change_then_failing_test(self):
        n = len(self.d.deploys("hankotrade"))
        before = status(PORTS["hankotrade"])
        self.edit("hankotrade", "app/store.py", lambda t: t + "\n# t5 rehearsal: a code change\n")
        rec = self.new_record("hankotrade", n)
        self.assertEqual(rec["result"], "deployed", rec)
        self.assertGreater(float(status(PORTS["hankotrade"])["started"]), float(before["started"]))
        live_store = (self.live["hankotrade"] / "app" / "store.py").read_text("utf-8")
        bad = self.ws["hankotrade"] / "tests" / "test_t5_fails.py"
        bad.write_text("import unittest\n\n\nclass T5(unittest.TestCase):\n    def test_fails(self):\n"
                       "        self.assertEqual(1, 2)\n", encoding="utf-8")
        self.edit("hankotrade", "app/store.py", lambda t: t + "# and a second one\n")
        rec = self.new_record("hankotrade", n + 1)
        self.assertEqual(rec["result"], "blocked", rec)
        self.assertIn("the tests failed", self.st_("hankotrade")["reason"])
        self.assertEqual((self.live["hankotrade"] / "app" / "store.py").read_text("utf-8"), live_store)
        self.assertFalse((self.live["hankotrade"] / "tests" / "test_t5_fails.py").exists())
        self.assertEqual(self.ctx.doctor.triggers[-1][0], f"deploy-{rec['id']}")
        self.assertIsNotNone(status(PORTS["hankotrade"]))

    def test_5_tvc_crash_on_the_server_rolls_back(self):
        n = len(self.d.deploys("trading-view-copy"))
        live_server = (self.live["trading-view-copy"] / "server.py").read_text("utf-8")
        def crash(t: str) -> str:
            nl = "\r\n" if "\r\n" in t else "\n"                                   # keep the file's line endings
            anchor = "    global APP, SRV" + nl
            self.assertIn(anchor, t)
            return t.replace(anchor, anchor + TVC_CRASH.replace("\n", nl), 1)
        old = self.edit("trading-view-copy", "server.py", crash)
        self.assertIn("t5: this version crashes", (self.ws["trading-view-copy"] / "server.py").read_text("utf-8"))
        rec = self.new_record("trading-view-copy", n, 900)
        self.assertEqual(rec["result"], "rolled_back", rec)
        self.assertEqual(self.step(rec, "tests")["ok"], True)                       # it passed its tests
        self.assertTrue(self.step(rec, "health after rollback")["ok"], rec)
        self.assertEqual((self.live["trading-view-copy"] / "server.py").read_text("utf-8"), live_server)
        self.assertIsNotNone(status(PORTS["trading-view-copy"]))
        st = self.st_("trading-view-copy")
        self.assertEqual(st["state"], "rolled_back")
        self.assertEqual(self.ctx.doctor.triggers[-1][2]["result"], "rolled_back")
        self.assertTrue(any(p["kind"] == "error" and "Trading View Copy" in p["text"] for p in self.ctx.chat.posts))
        self.put("trading-view-copy", "server.py", old)
        self.drive(lambda: self.st_("trading-view-copy").get("state") == "live", 120, "live again", "trading-view-copy")

    def test_6_deploying_lock_holds_the_watcher(self):
        self.skipTest("the current app code does not honour data\\deploying.lock yet (U1/U2 add it)")

    def test_9_no_errors_logged(self):
        self.assertEqual(self.errors.records, [])


if __name__ == "__main__":
    unittest.main()
