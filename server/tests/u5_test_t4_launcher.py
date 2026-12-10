"""T4 (spec 9 U5): new apps through a PRIVATE copy of the launcher.

The real C:\\Users\\princ\\ReverseTradingGateway\\launcher.py is only read: it is copied into the test home with its
constants line rewritten to `PORT_MIN, PORT_MAX, GW_OFFSET = 18800, 18899, 1000` and run with
`--no-serve --lock-port 9701` (never Tailscale) and its own apps.json. Dummy apps live on 18800-18809 (18800/18801
reserved in the test config). The deployer runs in-process with the real health check and the real port lookup.
Slow (several minutes): the launcher looks at apps.json every 5 s and backs off 5/10/20/40 s after failures.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import unittest
import urllib.request
from pathlib import Path

from u5_support import (PYTHON, ErrorLog, FakeChat, FakeDoctor, age, base_conf, copy_dummy, fresh_dir, make_ctx,
                        port_free, quiet_logging, remove_dir, set_version)

from hub import launcherio
from hub.deploy import Deployer
from hub.testkit import staging_env
from hub.web import pid_listening

REAL_LAUNCHER = Path(r"C:\Users\princ\ReverseTradingGateway\launcher.py")
CONST_LIVE = "PORT_MIN, PORT_MAX, GW_OFFSET = 8790, 8899, 1000"
CONST_TEST = "PORT_MIN, PORT_MAX, GW_OFFSET = 18800, 18899, 1000"
LOCK_PORT = 9701


def private_launcher(dst_dir: Path) -> Path:
    src = REAL_LAUNCHER.read_text(encoding="utf-8")
    lines = src.splitlines(keepends=True)
    hits = [i for i, line in enumerate(lines) if line.startswith(CONST_LIVE)]
    if len(hits) != 1 or "--no-serve" not in src or "if not args.no_serve" not in src:
        raise unittest.SkipTest("launcher.py changed: its constants line or --no-serve is not as expected")
    lines[hits[0]] = CONST_TEST + "\n"
    dst_dir.mkdir(parents=True, exist_ok=True)
    p = dst_dir / "launcher.py"
    p.write_text("".join(lines), encoding="utf-8")
    (dst_dir / "apps.json").write_text(json.dumps({"apps": []}, indent=2) + "\n", encoding="utf-8")
    return p


def get(port: int) -> dict | None:
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                f"http://127.0.0.1:{port}/", timeout=2) as r:
            return json.loads(r.read().decode())
    except (OSError, ValueError):
        return None


@unittest.skipUnless(REAL_LAUNCHER.is_file(), "the real launcher.py is not on this computer")
class T4Launcher(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        quiet_logging()
        for p in [LOCK_PORT] + list(range(18800, 18810)):
            if not port_free(p):
                raise unittest.SkipTest(f"port {p} is busy")
        cls.home = fresh_dir("t4")
        conf = base_conf(health_window_s=60, poll_s=1, crashloop_s=180, crashloop_down_s=12, missing_grace_s=2,
                         retire_wait_s=8)
        cls.ctx = make_ctx(cls.home, conf)
        cls.ctx.chat, cls.ctx.doctor = FakeChat(), FakeDoctor()
        cls.errors = ErrorLog()
        launcher = private_launcher(cls.ctx.paths.launcher_apps.parent)
        assert cls.ctx.paths.launcher_apps == launcher.parent / "apps.json"
        log = open(cls.home / "launcher-stdout.txt", "ab")
        cls.launcher = subprocess.Popen([PYTHON, str(launcher), "--no-serve", "--lock-port", str(LOCK_PORT)],
                                        cwd=str(launcher.parent), env=staging_env(cls.home / "launcher-env"),
                                        stdin=subprocess.DEVNULL, stdout=log, stderr=log, creationflags=0x08000000)
        log.close()
        end = time.time() + 20
        while port_free(LOCK_PORT) and time.time() < end:
            time.sleep(0.2)
        cls.d = Deployer(cls.ctx, disk_free=lambda p: 100.0)
        cls.ctx.deploy = cls.d
        cls.ws = cls.ctx.paths.apps_ws

    @classmethod
    def tearDownClass(cls):
        try:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(cls.launcher.pid)], capture_output=True)
            cls.launcher.wait(20)
        finally:
            for port in range(18800, 18810):                 # anything a dummy app left behind (ours only)
                pid = pid_listening(port)
                if pid:
                    subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True)
            cls.errors.close()
            time.sleep(1)
            remove_dir(cls.home)

    def drive(self, cond, timeout: float, what: str):
        end = time.time() + timeout
        while time.time() < end:
            self.d.tick()
            self.d.run_pending()
            if cond():
                return
            time.sleep(1)
        self.fail(f"timed out waiting for: {what}; state {self.d.get_state(self.app_id)}")

    def st(self, app_id=None) -> dict:
        return self.d.get_state(app_id or self.app_id) or {}

    def new_app(self, folder: str, app_id: str, **kw) -> Path:
        self.app_id = app_id
        app = copy_dummy(self.ws / folder, manifest={"id": app_id}, **kw)
        age(app, 3600)
        return app

    def test_1_live_edit_rename_retire(self):
        app = self.new_app("Weather Board", "weather-board")
        self.drive(lambda: self.st().get("state") == "live", 90, "first deploy live")
        port = self.st()["port"]
        self.assertEqual(port, 18802)
        self.assertEqual(get(port)["version"], "1")
        pid1 = pid_listening(port)
        set_version(app, "2")
        self.drive(lambda: (get(port) or {}).get("version") == "2" and self.st().get("state") == "live", 120,
                   "edit redeployed")
        self.assertNotEqual(pid_listening(port), pid1)                       # restart: kill + launcher start
        self.assertEqual(self.d.deploys("weather-board")[-1]["result"], "deployed")
        # rename by id: port and live folder kept
        new = self.ws / "Weather Station"
        os.rename(app, new)
        m = json.loads((new / "server-app.json").read_text())
        m["name"] = "Weather Station"
        (new / "server-app.json").write_text(json.dumps(m, indent=2))
        age(new, 3600)
        self.drive(lambda: self.st().get("name") == "Weather Station" and self.st().get("state") == "live"
                   and get(port) is not None, 120, "rename deployed")
        e = launcherio.get(self.ctx.paths.launcher_apps, "weather-board")
        self.assertEqual((e["name"], e["port"]), ("Weather Station", 18802))
        # folder deleted: missing, retired after the (short) grace, live moved to retired\ and never deleted
        live = Path(self.st()["live"])
        shutil.rmtree(new)
        self.drive(lambda: self.st().get("state") == "retired", 90, "retired")
        self.assertFalse(live.exists())
        self.assertTrue(Path(self.st()["retired_to"]).is_dir())
        self.assertIsNone(launcherio.get(self.ctx.paths.launcher_apps, "weather-board"))
        end = time.time() + 15
        while get(port) is not None and time.time() < end:
            time.sleep(0.5)
        self.assertIsNone(get(port))                                          # the launcher stopped it

    def test_2_unhealthy_first_start_is_blocked_and_disabled(self):
        self.new_app("Bad Start", "bad-start", mode="fail")
        self.drive(lambda: self.st().get("state") == "blocked", 150, "blocked")
        self.assertIn("did not start", self.st()["reason"])
        self.assertEqual(self.st()["port"], 18803)
        self.assertFalse(launcherio.get(self.ctx.paths.launcher_apps, "bad-start")["enabled"])
        self.assertEqual(self.ctx.doctor.triggers[-1][2]["app"], "bad-start")

    def test_3_unhealthy_update_rolls_back(self):
        app = self.new_app("Rollback App", "rollback-app")
        self.drive(lambda: self.st().get("state") == "live", 90, "v1 live")
        port = self.st()["port"]
        set_version(app, "2", mode="fail")
        self.drive(lambda: self.st().get("state") == "rolled_back", 240, "rolled back")
        self.drive(lambda: (get(port) or {}).get("version") == "1", 120, "v1 serves again")
        rec = self.d.deploys("rollback-app")[-1]
        self.assertEqual(rec["result"], "rolled_back")
        self.assertIn("rollback", [s["name"] for s in rec["steps"]])
        self.assertTrue(launcherio.get(self.ctx.paths.launcher_apps, "rollback-app")["enabled"])

    def test_4_crash_loop_rolls_back(self):
        app = self.new_app("Crashy", "crashy")
        self.drive(lambda: self.st().get("state") == "live", 90, "v1 live")
        port = self.st()["port"]
        set_version(app, "2", mode="crash")
        self.drive(lambda: self.d.deploys("crashy")[-1]["result"] == "deployed" and len(self.d.deploys("crashy")) == 2,
                   120, "v2 deployed (it answers for 3 s)")
        self.drive(lambda: self.st().get("state") == "rolled_back", 240, "crash loop rolled back")
        self.assertEqual(self.d.deploys("crashy")[-1]["trigger"], "rollback")
        self.drive(lambda: (get(port) or {}).get("version") == "1", 180, "v1 serves again")

    def test_9_no_errors_logged(self):
        self.assertEqual(self.errors.records, [])


if __name__ == "__main__":
    unittest.main()
