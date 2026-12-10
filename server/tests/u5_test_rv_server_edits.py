"""Review fix dataloss-2: a promote or rollback never silently destroys an edit made on the server (e.g. by the app's
own automatic fixer) that was not copied back yet:
- Promoter.apply keeps a copy of every live file it overwrites/deletes that is not the previous release's version
  (state\\overwritten\\<app>\\<journal>\\<rel>); if that copy cannot be made, nothing is written;
- the deployer checks the fixer lock again right before the promote (it may have started while the tests ran);
- while the fixer works, the crash-loop watch gives no verdict and an automatic rollback is postponed.
"""
from __future__ import annotations

import hashlib
import unittest

from u5_support import fresh_dir, make_ctx, quiet_logging, remove_dir, set_version, settle
from u5_test_pipeline import Base

from hub import promote


def meta(b: bytes) -> dict:
    return {"sha256": hashlib.sha256(b).hexdigest(), "size": len(b)}


class PromoterKeepsServerEdits(unittest.TestCase):
    def setUp(self):
        quiet_logging()
        self.home = fresh_dir("rv-promote")
        self.ctx = make_ctx(self.home)
        self.live = self.home / "live"
        self.rel = self.home / "rel"
        for d in (self.live, self.rel):
            d.mkdir()
        (self.live / "a.py").write_bytes(b"A = 'fixed on the server'\n")      # server edit, not copied back
        (self.live / "b.py").write_bytes(b"B = 1\n")                            # untouched release-1 file
        (self.live / "gone.py").write_bytes(b"G = 'edited on the server'\n")    # edited, then deleted by release 2
        (self.live / "old.py").write_bytes(b"O = 1\n")                          # release-1 file, deleted unchanged
        (self.rel / "a.py").write_bytes(b"A = 2\n")
        (self.rel / "b.py").write_bytes(b"B = 2\n")
        self.files = {"a.py": meta(b"A = 2\n"), "b.py": meta(b"B = 2\n")}
        self.prev = {"a.py": meta(b"A = 1\n"), "b.py": meta(b"B = 1\n"), "gone.py": meta(b"G = 1\n"),
                     "old.py": meta(b"O = 1\n")}

    def tearDown(self):
        remove_dir(self.home)

    def begin(self, p, jid):
        p.begin(jid, app_id="weather-board", live=self.live, release="r-2", release_dir=self.rel, files=self.files,
                prev_files=self.prev, kind="deploy", prev_release="r-1")

    def test_server_edits_are_kept_before_being_replaced(self):
        p = promote.Promoter(self.ctx)
        self.begin(p, "j1")
        res = p.apply("j1")
        self.assertEqual(sorted(res["saved"]), ["a.py", "gone.py"])
        saved = self.ctx.paths.state / "overwritten" / "weather-board" / "j1"
        self.assertEqual((saved / "a.py").read_bytes(), b"A = 'fixed on the server'\n")
        self.assertEqual((saved / "gone.py").read_bytes(), b"G = 'edited on the server'\n")
        self.assertFalse((saved / "b.py").exists())
        self.assertFalse((saved / "old.py").exists())
        self.assertEqual((self.live / "a.py").read_bytes(), b"A = 2\n")
        self.assertFalse((self.live / "gone.py").exists())
        self.assertEqual(res["saved_dir"], str(saved))

    def test_no_copy_no_write(self):
        blocker = self.ctx.paths.state / "overwritten" / "weather-board" / "j2"
        blocker.parent.mkdir(parents=True, exist_ok=True)
        blocker.write_text("a file where the folder must go")
        p = promote.Promoter(self.ctx)
        self.begin(p, "j2")
        with self.assertRaises(promote.PromoteError):
            p.apply("j2")
        self.assertEqual((self.live / "a.py").read_bytes(), b"A = 'fixed on the server'\n")
        self.assertTrue((self.live / "gone.py").exists())


class DeployerAndTheFixer(Base):
    def test_fixer_starting_during_the_tests_stops_the_promote(self):
        app = self.first_deploy()
        fixer = {"on": False}
        orig = self.d._run_tests

        def tests_then_fixer(*a, **kw):
            r = orig(*a, **kw)
            fixer["on"] = True                       # the fixer took its lock while the tests ran
            return r
        self.d._run_tests = tests_then_fixer
        self.d.fixer_fresh = lambda info: fixer["on"]
        set_version(app, "2")
        settle(self.d, 3)
        st = self.state()
        self.assertEqual(st["state"], "waiting", st)
        self.assertIn("fixer", st["reason"])
        self.assertIn('VERSION = "1"', (self.live() / "server.py").read_text())
        fixer["on"] = False
        self.d._run_tests = orig
        settle(self.d, 4)
        self.assertEqual(self.state()["state"], "live")
        self.assertIn('VERSION = "2"', (self.live() / "server.py").read_text())

    def test_no_automatic_rollback_while_the_fixer_works(self):
        app = self.first_deploy()
        set_version(app, "2")
        settle(self.d)
        self.assertIn('VERSION = "2"', (self.live() / "server.py").read_text())
        self.assertIn("weather-board", self.d.watches)
        did = self.d.watches["weather-board"]["deploy"]
        fixer = {"on": True}
        self.d.fixer_fresh = lambda info: fixer["on"]
        self.health.reply = (0, None, "ConnectionRefusedError")        # the fixer restarts the app
        for _ in range(4):
            self.d.check_watches()
            self.clock.offset += 2
        self.assertEqual([j for j in self.d.queue if j["trigger"] == "rollback"], [])
        # a rollback job that was already queued is postponed too
        self.assertIsNone(self.d.rollback_job({"app": "weather-board", "trigger": "rollback", "reason": "crash",
                                               "deploy": did}))
        self.assertIn('VERSION = "2"', (self.live() / "server.py").read_text())
        self.assertIn("weather-board", self.d.watches)
        fixer["on"] = False                                               # the fixer is done; still down
        for _ in range(3):
            self.d.check_watches()
            self.clock.offset += 2
        self.assertTrue([j for j in self.d.queue if j["trigger"] == "rollback"])


if __name__ == "__main__":
    unittest.main()
