"""U4: hub.py command line as a subprocess against temp homes (test instances). Port 18805."""
from __future__ import annotations

import json
import time
import unittest

from u4_support import CODE_ROOT, PYTHON, SYNCTHING, fresh_dir, port_free, remove_dir

from hub import config as hubconfig
from hub.ignore import read_template
from hub.testkit import http_json, run_cli, staging_env, subprocess_instance

PORT = 18805


class Cli(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.home = fresh_dir("cli")
        cls.cloud_existed = (hubconfig.USERPROFILE / "Cloud").exists()
        cls.live_home_existed = hubconfig.LIVE_HOME.exists()
        cls.rc, cls.out = run_cli(cls.home, ["init", "--no-compress"])

    @classmethod
    def tearDownClass(cls):
        remove_dir(cls.home)

    def test_init(self):
        self.assertEqual(self.rc, 0, self.out)
        self.assertIn("TEST instance", self.out)
        h = self.home
        conf = json.loads((h / "hub.json").read_text(encoding="utf-8"))
        self.assertEqual(conf["schema"], 1)
        if SYNCTHING.is_file():
            self.assertRegex(conf["syncthing"]["version"], r"^v2\.")
            self.assertRegex(conf["syncthing"]["sha256"], r"^[0-9A-F]{64}$")
        for d in ("secrets", "state", "state/apps", "state/manifests", "state/journal", "releases", "stage", "tmp",
                  "retired", "trash", "logs", "logs/deploys", "downloads", "doctor/runs", "agent", "syncthing"):
            self.assertTrue((h / d).is_dir(), d)
        marker = json.loads((h / "engine.json").read_text(encoding="utf-8"))
        self.assertEqual(marker["schema"], 1)
        self.assertEqual(marker["machine"], "asus")
        self.assertEqual((h / "Cloud" / "Apps" / ".stignore").read_bytes(), read_template("apps", "local"))
        self.assertEqual((h / "Cloud" / "Files" / ".stignore").read_bytes(), read_template("files", "local"))
        self.assertEqual((h / "Cloud" / "Apps" / ".stglobalignore").read_bytes(), read_template("apps", "shared"))
        for sub in ("apps", "logs", "suggested", "conflicts", "bootstrap"):
            self.assertTrue((h / "Cloud" / "Apps" / "_server" / sub).is_dir(), sub)
        readme = (h / "APPLICATIONS" / "README - LIVE COPIES.txt").read_bytes()
        self.assertIn(b"LIVE copies", readme)
        self.assertIn(b"\r\n", readme)
        self.assertIn("Syncthing home not set up", self.out)          # gui "" in a default test config
        self.assertEqual((hubconfig.USERPROFILE / "Cloud").exists(), self.cloud_existed)
        self.assertEqual(hubconfig.LIVE_HOME.exists(), self.live_home_existed)

    def test_init_is_idempotent(self):
        (self.home / "Cloud" / "Files" / ".stglobalignore").write_bytes(b"*.iso\n")
        rc, out = run_cli(self.home, ["init", "--no-compress"])
        self.assertEqual(rc, 0, out)
        self.assertIn(".stignore unchanged", out)
        self.assertEqual((self.home / "Cloud" / "Files" / ".stglobalignore").read_bytes(), b"*.iso\n")

    def test_needs_home(self):
        import subprocess
        r = subprocess.run([PYTHON, str(CODE_ROOT / "hub.py"), "status"], capture_output=True, text=True,
                           env=staging_env(self.home), timeout=60)
        self.assertEqual(r.returncode, 2)
        self.assertIn("--home", r.stdout)
        rc, out = run_cli(self.home, [])
        self.assertEqual(rc, 2)
        rc, out = run_cli(self.home, ["--help"])
        self.assertEqual(rc, 0)
        self.assertIn("usage", out)
        rc, out = run_cli(self.home, ["bogus"])
        self.assertEqual(rc, 2)

    def test_engine_commands(self):
        rc, out = run_cli(self.home, ["engine", "off"])
        self.assertEqual(rc, 0, out)
        self.assertIs(json.loads((self.home / "engine.json").read_text(encoding="utf-8"))["enabled"], False)
        rc, out = run_cli(self.home, ["engine", "on"])
        self.assertEqual(rc, 0, out)
        self.assertIs(json.loads((self.home / "engine.json").read_text(encoding="utf-8"))["enabled"], True)
        rc, out = run_cli(self.home, ["engine", "status"])
        self.assertIn("no apps in the marker", out)                 # a test instance has no legacy apps
        self.assertEqual(rc, 1)
        rc, out = run_cli(self.home, ["engine", "nope"])
        self.assertEqual(rc, 2)

    def test_serve_tcp_is_faked(self):
        rc, out = run_cli(self.home, ["serve-tcp", "on"])
        self.assertEqual(rc, 0, out)
        self.assertIn("would run: tailscale serve --bg --yes --tcp=22000 tcp://127.0.0.1:22000", out)
        self.assertTrue(json.loads((self.home / "hub.json").read_text(encoding="utf-8"))["tailnet"]["tcp_approved"])
        rc, out = run_cli(self.home, ["serve-tcp", "status"])
        self.assertEqual(rc, 0, out)
        self.assertIn("TCP: {}", out)
        rc, out = run_cli(self.home, ["serve-tcp", "off"])
        self.assertEqual(rc, 0, out)
        self.assertIn("off", out)

    def test_status_doctor_compress_st(self):
        rc, out = run_cli(self.home, ["status"])
        self.assertEqual(rc, 0, out)
        self.assertIn("hub: not answering", out)
        self.assertIn("Syncthing: disabled for this instance", out)
        rc, out = run_cli(self.home, ["doctor"])
        self.assertIn("doctor", out)
        self.assertIn(".stignore matches the template", out)
        rc, out = run_cli(self.home, ["compress", "status"])
        self.assertEqual(rc, 0, out)
        self.assertIn('"saved_pct"', out)
        rc, out = run_cli(self.home, ["st-status"])
        self.assertEqual(rc, 1)
        self.assertIn("disabled", out)

    def test_config_option_and_isolation(self):
        h2 = fresh_dir("cli-conf")
        try:
            cf = h2 / "conf" / "alt-hub.json"
            cf.parent.mkdir()
            cf.write_text(json.dumps({"ports": {"hub": 18806}}), encoding="utf-8")
            rc, out = run_cli(h2, ["init", "--no-compress"], conf_file=cf)
            self.assertEqual(rc, 0, out)
            self.assertFalse((h2 / "hub.json").exists())
            self.assertEqual(json.loads(cf.read_text(encoding="utf-8"))["ports"]["hub"], 18806)
            self.assertIn("schema", json.loads(cf.read_text(encoding="utf-8")))
            bad = h2 / "bad.json"
            bad.write_text(json.dumps({"paths": {"apps_ws": str(hubconfig.USERPROFILE / "Cloud" / "Apps")}}),
                           encoding="utf-8")
            rc, out = run_cli(h2, ["init"], conf_file=bad)
            self.assertEqual(rc, 2)
            self.assertIn("config error", out)
            self.assertIn("test instance may not use", out)
            rc, out = run_cli(h2, ["serve", "--port", "8790"], conf_file=cf)
            self.assertEqual(rc, 2, out)
        finally:
            remove_dir(h2)


class Serve(unittest.TestCase):
    def setUp(self):
        self.assertTrue(port_free(PORT), f"port {PORT} is busy")
        self.home = fresh_dir("cli-serve")
        self.home2 = fresh_dir("cli-serve2")

    def tearDown(self):
        remove_dir(self.home)
        remove_dir(self.home2)

    def test_serve_ping_second_instance_and_stop(self):
        p = subprocess_instance(self.home, PORT)
        try:
            st, body = http_json("GET", p.url + "/api/ping")
            self.assertEqual(st, 200)
            self.assertTrue(body["test"])
            self.assertEqual(body["pid"], p.popen.pid)
            st, body = http_json("GET", p.url + "/api/hub/status")
            self.assertEqual(st, 200)
            self.assertFalse(body["syncthing"]["enabled"])
            self.assertIn("hub.compress", body["modules"])
            self.assertTrue(body["modules"]["hub.compress"]["loaded"])
            st, body = http_json("GET", p.url + "/api/storage")
            self.assertEqual(st, 200)
            st, _b = http_json("GET", p.url + "/")
            self.assertEqual(st, 200)
            run = json.loads((self.home / "state" / "hub-run.json").read_text(encoding="utf-8"))
            self.assertEqual((run["pid"], run["port"], run["test"]), (p.popen.pid, PORT, True))
            rc, out = run_cli(self.home2, ["serve", "--port", str(PORT), "--no-reload"], timeout=60)
            self.assertEqual(rc, 4, out)                                  # the port is held exclusively
            rc, out = run_cli(self.home, ["status"])
            self.assertIn(f"running, pid {p.popen.pid}", out)
        finally:
            code = p.stop()
        self.assertEqual(code, 0)
        run = json.loads((self.home / "state" / "hub-run.json").read_text(encoding="utf-8"))
        self.assertEqual(run["exit_code"], 0)
        self.assertIn("stopped", run)
        self.assertTrue(port_free(PORT))


if __name__ == "__main__":
    unittest.main()
