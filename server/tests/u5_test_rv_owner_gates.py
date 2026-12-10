"""Review fixes security-1 / money-10 / security-3 (owner-only deploy decisions):
- POST /api/apps/<id>/deploy without an explicit {"approve": true} never approves a held mass change;
- "hold" drops a queued manual deploy request (it must not fire on the next resume and skip the ask gate);
- a broken trading guard is BLOCKED, never "needs your OK" (Deploy now cannot approve it);
- a request from a doctor run (X-HomeCloud-Run) may only hold an app (deploy/resume/rollback/... -> 403);
- hubtool (Claude's only tool) offers app status|hold only;
- a failed deploy reaches the doctor under the doctor's own key deploy-<id> (one run per failed deploy).
"""
from __future__ import annotations

import subprocess
import unittest

from u5_support import (FakeChat, FakeDoctor, Health, PYTHON, age, base_conf, copy_dummy, port_free, quiet_logging,
                        remove_dir, settle)
from u5_test_pipeline import Base

from hub.testkit import FakeST, TestHub, http_json

PORT = 19171
RUN = "r-20261210-101010-abcd"


class OwnerGates(Base):
    def test_deploy_without_explicit_approve_does_not_approve(self):
        app = copy_dummy(self.ws / "Weather Board")
        for i in range(60):
            (app / "web" / f"p{i}.html").write_text(f"<p>{i}</p>")
        settle(self.d)
        self.assertEqual(self.state()["state"], "live")
        for i in range(55):
            (app / "web" / f"p{i}.html").unlink()
        settle(self.d, 3)
        self.assertEqual(self.state()["state"], "held")
        self.d.apply_command("deploy", "weather-board", {})                 # e.g. an old client / a doctor run
        settle(self.d, 3)
        self.assertEqual(self.state()["state"], "held")
        self.assertTrue((self.live() / "web" / "p0.html").exists(), "the 55 deletes must not be promoted")
        self.d.apply_command("deploy", "weather-board", {"approve": "yes"})  # only the JSON value true approves
        settle(self.d, 3)
        self.assertTrue((self.live() / "web" / "p0.html").exists())
        self.d.apply_command("deploy", "weather-board", {"approve": True})   # the owner's Deploy now
        settle(self.d, 3)
        self.assertEqual(self.state()["state"], "live")
        self.assertFalse((self.live() / "web" / "p0.html").exists())

    def test_hold_drops_a_queued_manual_request(self):
        self.first_deploy()
        self.d.mark_dirty("weather-board", trigger="manual", manual=True, approve=True)
        self.assertTrue(self.state().get("request"))
        self.d.apply_command("hold", "weather-board", {})
        self.assertIsNone(self.state().get("request"))
        self.assertTrue(self.state()["held"])

    def test_broken_trading_guard_is_blocked_not_approvable(self):
        app = copy_dummy(self.ws / "Trader", manifest={"id": "trader", "trades": True,
                                                       "guard": {"files": ["server.py"],
                                                                 "regex": {"server.py": "GUARD-OK"}}})
        (app / "tests" / "test_engine_guard.py").write_text("import unittest\n", encoding="utf-8")
        age(app, 3600)
        settle(self.d, 2)
        self.d.set_app("trader", allow_trading=True)
        self.d.apply_command("deploy", "trader", {})                        # trading apps are in "ask" mode
        settle(self.d, 3)
        st = self.state("trader")
        self.assertEqual(st["state"], "blocked", st)
        self.assertIn("the trading guard in server.py no longer matches", st["reason"])
        self.assertIn("cannot be approved", st["reason"])
        self.assertFalse(any(i["kind"] == "approve" and i["app"] == "trader" for i in self.d.needs_you()))
        n = len(self.deploys("trader"))
        self.d.apply_command("deploy", "trader", {"approve": True})
        settle(self.d, 3)
        rec = self.deploys("trader")[-1]
        self.assertGreater(len(self.deploys("trader")), n)
        self.assertEqual(rec["result"], "blocked")
        self.assertTrue(any(s["name"] == "trading guard" and not s["ok"] for s in rec["steps"]))
        self.assertFalse(any(s["name"] == "mass-change guard" and s["ok"] for s in rec["steps"]))
        self.assertFalse(self.live("trader").exists())

    def test_failed_deploy_uses_the_doctor_key(self):
        copy_dummy(self.ws / "Weather Board", broken=True)
        settle(self.d)
        rec = self.deploys()[-1]
        self.assertEqual(rec["result"], "blocked")
        self.assertEqual(self.ctx.doctor.triggers[-1][0], f"deploy-{rec['id']}")


class DoctorRunRefused(unittest.TestCase):
    def setUp(self):
        quiet_logging()
        self.assertTrue(port_free(PORT))
        from u5_support import fresh_dir
        self.home = fresh_dir("rv-gates")
        self.h = TestHub(self.home, PORT, st=FakeST(), modules=["hub.deploy", "hub.backport", "hub.massdelete"],
                         conf=base_conf())
        self.h.start()
        self.ctx = self.h.ctx
        self.ctx.chat, self.ctx.doctor = FakeChat(), FakeDoctor()
        self.d = self.ctx.deploy
        self.d.http_get = Health()
        self.d.pid_on = lambda port: None
        self.d._listening = lambda port: False
        self.d.disk_free = lambda p: 100.0
        app = copy_dummy(self.ctx.paths.apps_ws / "Weather Board")
        age(app, 3600)
        for _ in range(3):
            self.d.tick()
            self.d.run_pending()

    def tearDown(self):
        self.h.stop()
        remove_dir(self.home)

    def test_doctor_run_may_only_hold(self):
        hdr = {"X-HomeCloud-Run": RUN}
        for cmd, body in (("deploy", {"approve": True}), ("resume", {}), ("rollback", {}), ("mode", {"mode": "auto"}),
                          ("retire", {}), ("allow-trading", {}), ("bootstrap", {"choice": "pc"})):
            st, r = http_json("POST", self.h.url + f"/api/apps/weather-board/{cmd}", body, headers=hdr)
            self.assertEqual(st, 403, (cmd, r))
        self.assertFalse(self.d.get_state("weather-board").get("request"))
        st, r = http_json("POST", self.h.url + "/api/apps/weather-board/hold", {}, headers=hdr)
        self.assertEqual((st, r["held"]), (200, True))
        st, r = self.h.post("/api/apps/weather-board/resume")                    # the owner (dashboard): fine
        self.assertEqual(st, 200)


class HubtoolAppOps(unittest.TestCase):
    def test_hubtool_offers_status_and_hold_only(self):
        from u5_support import CODE_ROOT
        for op in ("deploy", "resume", "rollback"):
            p = subprocess.run([PYTHON, str(CODE_ROOT / "hubtool.py"), "app", "reverse-trading", op],
                               capture_output=True, cwd=str(CODE_ROOT), timeout=60, creationflags=0x08000000)
            self.assertEqual((p.returncode, p.stdout.decode().strip()), (1, "not allowed"), op)
        p = subprocess.run([PYTHON, str(CODE_ROOT / "hubtool.py"), "help"], capture_output=True, cwd=str(CODE_ROOT),
                           timeout=60, creationflags=0x08000000)
        self.assertIn("app <id> status|hold", p.stdout.decode())
        self.assertNotIn("status|deploy", p.stdout.decode())
        doc = (CODE_ROOT / "doctor" / "CLAUDE.md").read_text(encoding="utf-8")
        self.assertNotIn("status|deploy|hold|resume", doc)


if __name__ == "__main__":
    unittest.main()
