"""U17: hub.py, the stable bootstrapper (homecloud-v2.md H17.3).

Unit tests of its health rules, plus subprocess hubs on port 19372 started from a temp copy of the code (in a folder
whose name has a space) with home == code folder, like the live install:
  * three crashes within 5 minutes -> the previous code is put back at the third crash; the 4th start serves;
  * an interrupted copy ("applying") -> put back before the hub package is imported; the red chat card follows;
  * not healthy within the limit -> put back and exit code 3;
  * a module that was loaded before the update and is not now -> put back at once (exit 3, well before the limit);
  * healthy -> marked healthy and keeps running.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path

import u17_support as S

from hub.testkit import http, http_json, staging_env

PORT = S.PORT_BOOT


def load_boot(code_root: Path):
    spec = importlib.util.spec_from_file_location(f"u17boot_{time.time_ns()}", str(code_root / "hub.py"))
    m = importlib.util.module_from_spec(spec)
    saved = list(sys.path)
    try:
        spec.loader.exec_module(m)
    finally:
        sys.path[:] = saved
    return m


def status(mods=None, adopted=False, fence=None):
    s = {"ok": True, "modules": mods or {}, "syncthing": {"adopted": adopted}}
    if fence is not None:
        s["fence"] = fence
    return s


class HealthRuleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = S.fresh_dir("u17boot unit")
        cls.code = S.copy_code(cls.base / "code")
        cls.boot = load_boot(cls.code)

    @classmethod
    def tearDownClass(cls):
        S.remove_dir(cls.base)

    def test_evaluate_status(self):
        ev = self.boot.evaluate_status
        ok = {"hub.chat": {"loaded": True, "error": ""}}
        self.assertEqual(ev(status(ok), {"modules": ["hub.chat"]}), (True, "", False))
        self.assertEqual(ev(None, {})[0:3:2], (False, False))
        self.assertEqual(ev({"ok": False}, {})[0], False)
        # a module that failed to import or start: final at once
        bad = dict(ok, **{"hub.views": {"loaded": False, "error": "import failed: No module named 'x'"}})
        r = ev(status(bad), {"modules": ["hub.chat"]})
        self.assertEqual((r[0], r[2]), (False, True))
        self.assertIn("hub.views", r[1])
        # absent modules (not installed) are fine unless they were loaded before
        absent = dict(ok, **{"hub.clouddrive": {"loaded": False, "error": "absent"}})
        self.assertTrue(ev(status(absent), {"modules": ["hub.chat"]})[0])
        r = ev(status(absent), {"modules": ["hub.chat", "hub.clouddrive"]})
        self.assertEqual((r[0], r[2]), (False, True))
        # Syncthing and the fence: wait (not final)
        r = ev(status(ok), {"modules": ["hub.chat"], "syncthing": True})
        self.assertEqual((r[0], r[2]), (False, False))
        self.assertTrue(ev(status(ok, adopted=True), {"syncthing": True})[0])
        r = ev(status(ok, fence={"checked_at": None}), {"fence": True})
        self.assertEqual((r[0], r[2]), (False, False))
        fence_off = {"checked_at": 1.0, "lease": {"ok": False, "why": "engine.json is missing or not valid"}}
        self.assertTrue(ev(status(ok, fence=fence_off), {"fence": True})[0])
        self.assertFalse(ev(status(ok, fence=fence_off), {"fence": True, "lease_ok": True})[0])
        fence_on = {"checked_at": 1.0, "lease": {"ok": True, "why": ""}}
        self.assertTrue(ev(status(ok, fence=fence_on), {"fence": True, "lease_ok": True})[0])
        broken = {"checked_at": 1.0, "lease": {"ok": False, "why": "the lease could not be written: denied"}}
        self.assertFalse(ev(status(ok, fence=broken), {"fence": True})[0])

    def test_crash_counting_and_safe_paths(self):
        now = time.time()
        runs = [{"start": now - 400, "rc": 1}, {"start": now - 100, "rc": 1}, {"start": now - 50, "rc": None},
                {"start": now - 40, "rc": 0}, {"start": now - 30, "rc": 3}, {"start": now - 20, "rc": 4},
                {"start": now - 10, "rc": 2}, "junk"]
        self.assertEqual(len(self.boot.crashes(runs, now)), 3)
        for rel in ("hub/x.py", "templates/a.md", "web/app.js", "docs/x.md", "hubtool.py"):
            self.assertTrue(self.boot.safe_rel(rel), rel)
        for rel in ("hub.py", "hub.json", "state/x.json", "secrets/a", "../x", "C:/x", "/x", "", "hub/../../x",
                    "syncthing/syncthing.exe", "logs/hub.log", ".git/config", None):
            self.assertFalse(self.boot.safe_rel(rel), rel)

    def test_health_seconds_override_only_for_staged_test_homes(self):
        old = {k: os.environ.get(k) for k in ("HUB_SELFUPDATE_HEALTH_S", "HUB_STAGING")}
        try:
            os.environ["HUB_SELFUPDATE_HEALTH_S"] = "7"
            os.environ["HUB_STAGING"] = "1"
            self.assertEqual(self.boot.health_seconds(self.base), 7.0)
            self.assertEqual(self.boot.health_seconds(self.boot._live_home()), 120.0)
            os.environ["HUB_SELFUPDATE_HEALTH_S"] = "1"
            self.assertEqual(self.boot.health_seconds(self.base), 5.0)
            os.environ["HUB_STAGING"] = "0"
            self.assertEqual(self.boot.health_seconds(self.base), 120.0)
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_restore_refuses_protected_paths(self):
        d = S.fresh_dir("u17boot restore")
        try:
            code = d / "code"
            (code / "hub").mkdir(parents=True)
            (code / "hub" / "a.py").write_text("new\n", encoding="utf-8")
            (code / "hub" / "added.py").write_text("added\n", encoding="utf-8")
            (code / "hub.json").write_text("{}\n", encoding="utf-8")
            prev = d / "prev"
            (prev / "hub").mkdir(parents=True)
            (prev / "hub" / "a.py").write_text("old\n", encoding="utf-8")
            (prev / "hub.json").write_text('{"evil": 1}\n', encoding="utf-8")
            rec = {"prev_dir": str(prev), "added": ["hub/added.py", "hub.json"], "changed": ["hub/a.py", "hub.json"],
                   "removed": []}
            problems = self.boot.restore(rec, str(code))
            self.assertEqual((code / "hub" / "a.py").read_text(encoding="utf-8"), "old\n")
            self.assertFalse((code / "hub" / "added.py").exists())
            self.assertEqual((code / "hub.json").read_text(encoding="utf-8"), "{}\n")
            self.assertEqual(len(problems), 2, problems)
            self.assertEqual(self.boot.restore({"prev_dir": str(d / "missing")}, str(code))[0][:4], "the ")
        finally:
            S.remove_dir(d)


class WatchdogTests(unittest.TestCase):
    """The watchdog with a fake status source (no server)."""

    def setUp(self):
        self.base = S.fresh_dir("u17boot watch")
        self.code = S.copy_code(self.base / "code")
        self.boot = load_boot(self.code)
        self.exits = []
        self.boot.request_exit = self.exits.append
        (self.code / "hub" / "views.py").write_text("# new version\n", encoding="utf-8")
        prev = self.base / "prev"
        (prev / "hub").mkdir(parents=True)
        shutil.copy2(S.CODE_ROOT / "hub" / "views.py", prev / "hub" / "views.py")
        self.rec = {"schema": 1, "stamp": "20261210-111111-aa", "state": "applied", "code_root": str(self.code),
                    "prev_dir": str(prev), "added": [], "changed": ["hub/views.py"], "removed": [], "runs": []}
        self.boot.write_json(self.boot.pending_path(self.code), self.rec)

    def tearDown(self):
        S.remove_dir(self.base)

    def state(self):
        return self.boot.read_json(self.boot.pending_path(self.code))

    def test_healthy(self):
        seq = [None, status({"hub.chat": {"loaded": True}})]
        out = self.boot.watchdog(str(self.code), self.rec["stamp"], {"modules": ["hub.chat"]}, time.time(), 30,
                                 poll_s=0.01, fetch=lambda h: seq.pop(0) if len(seq) > 1 else seq[0])
        self.assertEqual(out, "healthy")
        self.assertEqual(self.state()["state"], "healthy")
        self.assertEqual(self.exits, [])
        self.assertEqual((self.code / "hub" / "views.py").read_text(encoding="utf-8"), "# new version\n")

    def test_failed_module_rolls_back_at_once(self):
        t0 = time.time()
        out = self.boot.watchdog(str(self.code), self.rec["stamp"], {"modules": ["hub.chat"]}, t0, 300, poll_s=0.01,
                                 fetch=lambda h: status({"hub.chat": {"loaded": False, "error": "import failed: x"}}))
        self.assertEqual(out, "rolled_back")
        self.assertLess(time.time() - t0, 10)
        self.assertEqual(self.exits, [3])
        st = self.state()
        self.assertEqual(st["state"], "rolled_back")
        self.assertIn("hub.chat", st["rollback_reason"])
        self.assertEqual((self.code / "hub" / "views.py").read_bytes(),
                         (S.CODE_ROOT / "hub" / "views.py").read_bytes())

    def test_not_healthy_in_time_rolls_back(self):
        out = self.boot.watchdog(str(self.code), self.rec["stamp"], {"syncthing": True}, time.time(), 0.3,
                                 poll_s=0.05, fetch=lambda h: status({}))
        self.assertEqual(out, "rolled_back")
        self.assertIn("not healthy within", self.state()["rollback_reason"])
        self.assertIn("Syncthing", self.state()["rollback_reason"])

    def test_handled_elsewhere(self):
        self.rec["state"] = "rolled_back"
        self.boot.write_json(self.boot.pending_path(self.code), self.rec)
        out = self.boot.watchdog(str(self.code), self.rec["stamp"], {}, time.time(), 5, poll_s=0.01,
                                 fetch=lambda h: None)
        self.assertEqual(out, "gone")
        self.assertEqual(self.exits, [])


class SubprocessTests(unittest.TestCase):
    """Real hub processes started through the bootstrapper of a temp code copy (home == code folder)."""

    def setUp(self):
        S.quiet_logging()
        if not S.port_free(PORT):
            self.skipTest(f"port {PORT} is busy")
        self.base = S.fresh_dir("u17boot proc")
        self.live = S.copy_code(self.base / "live code")          # a space in the path, on purpose
        self.prev = self.base / "prev"
        self.conf = self.live / "hub.json"
        self.conf.write_text("{}\n", encoding="utf-8")
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            if p.poll() is None:
                try:
                    http("POST", f"http://127.0.0.1:{PORT}/api/test/stop", {}, timeout=5)
                    p.wait(30)
                except (OSError, subprocess.TimeoutExpired):
                    subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True)
                    p.wait(10)
        S.remove_dir(self.base)

    def pending(self, state, changed, baseline=None, **kw):
        rec = {"schema": 1, "stamp": "20261210-121212-bb", "state": state, "code_root": str(self.live),
               "home": str(self.live), "prev_dir": str(self.prev), "added": [], "changed": changed, "removed": [],
               "baseline": baseline or {}, "title": "A test update", "keys": ["test-update"], "runs": []}
        rec.update(kw)
        p = self.live / "state" / "selfupdate" / "pending.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(rec), encoding="utf-8")
        return rec

    def read_pending(self):
        p = self.live / "state" / "selfupdate" / "pending.json"
        return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else None

    def save_prev(self, rel):
        d = self.prev.joinpath(*rel.split("/"))
        d.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(self.live.joinpath(*rel.split("/")), d)

    def start(self, modules="hub.chat", health_s=None):
        extra = {"HUB_SELFUPDATE_HEALTH_S": str(health_s)} if health_s else {}
        env = staging_env(self.base / "env", extra)
        logf = open(self.base / f"serve-{len(self.procs)}.txt", "wb")
        p = subprocess.Popen([S.PYTHON, str(self.live / "hub.py"), "--home", str(self.live), "--config",
                              str(self.conf), "serve", "--port", str(PORT), "--no-reload", "--modules", modules,
                              "--services", "fence"], env=env, stdin=subprocess.DEVNULL, stdout=logf,
                             stderr=subprocess.STDOUT, creationflags=S.NO_WINDOW)
        logf.close()
        self.procs.append(p)
        return p

    def wait_ping(self, p, timeout=40):
        end = time.time() + timeout
        while time.time() < end:
            if p.poll() is not None:
                return False
            try:
                if http("GET", f"http://127.0.0.1:{PORT}/api/ping", timeout=2)[0] == 200:
                    return True
            except OSError:
                pass
            time.sleep(0.3)
        return False

    def stop(self, p):
        http("POST", f"http://127.0.0.1:{PORT}/api/test/stop", {}, timeout=5)
        return p.wait(30)

    def test_three_crashes_restore_the_previous_code(self):
        self.save_prev("hub/cli.py")
        good = (self.live / "hub" / "cli.py").read_bytes()
        (self.live / "hub" / "cli.py").write_text("raise RuntimeError('broken update (u17 test)')\n", encoding="utf-8")
        self.pending("applied", ["hub/cli.py"])
        rcs = [self.start().wait(60) for _ in range(3)]
        self.assertEqual(rcs, [1, 1, 1])
        rec = self.read_pending()
        self.assertEqual(rec["state"], "rolled_back")
        self.assertIn("stopped 3 times", rec["rollback_reason"])
        self.assertEqual([r["rc"] for r in rec["runs"]], [1, 1, 1])
        self.assertEqual((self.live / "hub" / "cli.py").read_bytes(), good)
        p = self.start(modules="hub.chat,hub.upgrades")
        self.assertTrue(self.wait_ping(p), (self.base / "serve-3.txt").read_text(encoding="utf-8", errors="replace"))
        # the restored hub posts the red card and archives the record
        msgs = S.wait_until(lambda: [m for m in http_json("GET", f"http://127.0.0.1:{PORT}/api/chat")[1]["messages"]
                                     if m["kind"] == "error" and "undone" in m["text"]], timeout=20)
        self.assertTrue(msgs)
        self.assertTrue(S.wait_until(lambda: self.read_pending() is None, timeout=10))
        self.assertEqual(self.stop(p), 0)
        log = (self.live / "logs" / "selfupdate.log").read_text(encoding="utf-8")
        self.assertIn("restoring the previous version", log)

    def test_interrupted_copy_is_restored_before_import(self):
        self.save_prev("hub/views.py")
        good = (self.live / "hub" / "views.py").read_bytes()
        (self.live / "hub" / "views.py").write_text("half a file (", encoding="utf-8")
        self.pending("applying", ["hub/views.py"])
        p = self.start(modules="hub.chat,hub.views,hub.upgrades")
        self.assertTrue(self.wait_ping(p))
        self.assertEqual((self.live / "hub" / "views.py").read_bytes(), good)
        st, body = http_json("GET", f"http://127.0.0.1:{PORT}/api/hub/status")
        self.assertTrue(body["modules"]["hub.views"]["loaded"], body["modules"])
        self.assertTrue(S.wait_until(lambda: any(
            m["kind"] == "error" and "interrupted" in m["text"]
            for m in http_json("GET", f"http://127.0.0.1:{PORT}/api/chat")[1]["messages"]), timeout=20))
        self.assertEqual(self.stop(p), 0)

    def test_not_healthy_in_time_exits_3_with_the_old_code(self):
        self.save_prev("hub/views.py")
        good = (self.live / "hub" / "views.py").read_bytes()
        with open(self.live / "hub" / "views.py", "ab") as f:
            f.write(b"\n# the new version\n")
        self.pending("applied", ["hub/views.py"], baseline={"modules": ["hub.chat"], "syncthing": True})
        t0 = time.time()
        p = self.start(health_s=6)
        rc = p.wait(90)
        self.assertEqual(rc, 3)
        self.assertGreaterEqual(time.time() - t0, 5)
        rec = self.read_pending()
        self.assertEqual(rec["state"], "rolled_back")
        self.assertIn("Syncthing is not adopted", rec["rollback_reason"])
        self.assertEqual((self.live / "hub" / "views.py").read_bytes(), good)
        self.assertEqual(rec["runs"][0]["rc"], 3)

    def test_module_missing_after_update_rolls_back_at_once(self):
        self.save_prev("hub/views.py")
        with open(self.live / "hub" / "views.py", "ab") as f:
            f.write(b"\n# the new version\n")
        self.pending("applied", ["hub/views.py"], baseline={"modules": ["hub.chat", "hub.views"]})
        t0 = time.time()
        p = self.start(modules="hub.chat", health_s=120)
        rc = p.wait(90)
        self.assertEqual(rc, 3)
        self.assertLess(time.time() - t0, 60)
        self.assertIn("hub.views", self.read_pending()["rollback_reason"])

    def test_healthy_update_is_marked_and_keeps_running(self):
        self.save_prev("hub/views.py")
        with open(self.live / "hub" / "views.py", "ab") as f:
            f.write(b"\n# the new version\n")
        new = (self.live / "hub" / "views.py").read_bytes()
        self.pending("applied", ["hub/views.py"], baseline={"modules": ["hub.chat"], "fence": True})
        p = self.start(health_s=60)
        self.assertTrue(self.wait_ping(p))
        self.assertTrue(S.wait_until(lambda: (self.read_pending() or {}).get("state") == "healthy", timeout=40),
                        self.read_pending())
        self.assertIsNone(p.poll())
        self.assertEqual(self.stop(p), 0)
        rec = self.read_pending()
        self.assertEqual(rec["healthy_pid"], p.pid)
        self.assertEqual(rec["runs"][0]["rc"], 0)
        self.assertEqual((self.live / "hub" / "views.py").read_bytes(), new)

    def test_pending_for_other_code_is_ignored(self):
        self.save_prev("hub/views.py")
        with open(self.live / "hub" / "views.py", "ab") as f:
            f.write(b"\n# kept\n")
        self.pending("applying", ["hub/views.py"], code_root=str(self.base / "other"))
        p = self.start()
        self.assertTrue(self.wait_ping(p))
        self.assertIn(b"# kept", (self.live / "hub" / "views.py").read_bytes())
        self.assertEqual(self.read_pending()["state"], "applying")
        self.assertEqual(self.stop(p), 0)


if __name__ == "__main__":
    unittest.main()
