"""Review fixes (U11 side):
security-3  a failed deploy starts ONE Claude run (the deployer's trigger and the doctor's own deploy / red-alarm rules
            used to start up to three for the same deploy);
ux-2        "no connected device has the required version" while the PC with the file is offline is waiting, not a
            folder problem for the doctor;
ux-3        a PC whose sync the owner paused is not "can't reach asus";
ux-1 / security-4  a "Needs you" decision (mass delete, OK to deploy, ...) turns the PC tray amber and pops up once;
            the hub's own error posts (mass delete, blocked update) pop up on the PCs.
"""
from __future__ import annotations

import json
import time
import unittest
from pathlib import Path

import u11_support as S

from hub import agents as A
from hub import chat as C
from hub import doctor as D
from hub.testkit import FakeST


class _Base(unittest.TestCase):
    def setUp(self):
        S.quiet()
        self.home = S.fresh_dir(self.__class__.__name__.lower())
        self.fake = FakeST()
        self.ctx = S.make_ctx(self.home, st=self.fake)
        self.clock = S.Clock(time.time())
        self.chat = C.Chat(self.ctx, self.clock)
        self.ctx.chat = self.chat
        self.ag = A.Agents(self.ctx, self.clock)
        self.ctx.agents = self.ag
        S.write_devices(self.ctx, {S.DEV1: "home-pc", S.DEV2: "laptop"})
        self.doc = D.Doctor(self.ctx, self.clock)
        self.ctx.doctor = self.doc

    def tearDown(self):
        S.remove_dir(self.home)

    def rep(self, r):
        r = json.loads(json.dumps(r))
        r["at"] = r["since"] = self.clock()
        return self.ag.ingest(r)

    def run_for(self, seconds, reports=(), step=15):
        fired = []
        end = self.clock() + seconds
        while self.clock() < end - 1e-6:
            self.clock.advance(step)
            for r in reports:
                self.rep(r)
            fired += self.doc.check()
        return fired


class OneRunPerFailedDeploy(_Base):
    def test_deployer_trigger_alarm_and_record_start_one_run(self):
        self.assertEqual(self.doc.check(), [])                  # first start: history
        rid = "20261210-100100-cccc"
        # what the deployer does for a blocked deploy: record, red alarm, doctor.trigger("deploy-<id>")
        dj = Path(self.ctx.paths.deploys_jsonl)
        with open(dj, "a", encoding="utf-8") as f:
            f.write(json.dumps({"id": rid, "app": "weather-board", "at": 3, "result": "blocked",
                                "error": "the tests failed"}) + "\n")
        self.ctx.alarms.raise_("deploy-weather-board", "red", "Weather Board: update blocked: the tests failed")
        self.assertTrue(self.doc.trigger(f"deploy-{rid}", "Weather Board: the update was blocked", {"deploy": rid}))
        fired = self.run_for(600)
        self.assertEqual(fired, [], "a second/third run for the same failed deploy")
        self.assertEqual([q["key"] for q in self.doc.status()["queued"]], [f"deploy-{rid}"])
        self.assertEqual(len(self.doc.data["auto_runs"]), 1)
        self.assertNotIn("alarm-deploy-weather-board", self.doc.data["conditions"])
        # the hold-all alarm still is a problem of its own
        self.ctx.alarms.raise_("deploy-hold-all", "red", "x is unhealthy even after a rollback")
        self.assertIn("alarm-deploy-hold-all", self.doc.observe(self.clock()))


class WaitingIsNotBroken(_Base):
    def setUp(self):
        super().setUp()
        self.fake.cfg_folders["files"] = {"id": "files", "label": "Files", "path": "x", "type": "sendreceive",
                                          "paused": False, "devices": [{"deviceID": self.fake.my_id()},
                                                                       {"deviceID": S.DEV1}]}
        self.fake.db["files"] = {"state": "idle", "needFiles": 2, "needBytes": 10, "needDeletes": 0, "pullErrors": 2,
                                 "error": ""}
        self.fake.errors["files"] = [
            {"path": "Docs/a.txt", "error": "no connected device has the required version of this file"},
            {"path": "Docs/b.txt", "error": "pull: peers who had this file went away, or the file has changed while "
                                           "syncing. will retry later"}]

    def test_waiting_for_an_offline_pc_is_not_a_folder_problem(self):
        self.fake.conns = {S.DEV1: {"connected": False}}
        self.assertNotIn("folder-files", self.doc.observe(self.clock()))
        self.assertEqual(self.run_for(900), [])

    def test_real_errors_still_count(self):
        self.fake.conns = {S.DEV1: {"connected": True}}                   # the PC is there: then it IS a problem
        self.assertIn("folder-files", self.doc.observe(self.clock()))
        self.fake.conns = {S.DEV1: {"connected": False}}
        self.fake.errors["files"].append({"path": "Docs/c.txt", "error": "permission denied"})
        self.assertIn("folder-files", self.doc.observe(self.clock()))


class PausedIsNotUnreachable(_Base):
    def test_paused_pc_is_not_cant_reach_asus(self):
        r = S.report(S.DEV1, state="paused", detail="Syncing is paused")
        r["syncthing"]["server_connected"] = False
        self.assertEqual(self.run_for(1200, [r]), [])
        self.assertFalse(self.ag.get(S.DEV1).get("unreachable_since"))
        r2 = S.report(S.DEV1, state="error", detail="Can't reach the server (asus).")
        r2["syncthing"]["server_connected"] = False
        self.assertEqual(self.run_for(330, [r2]), [f"unreachable-{S.DEV1}"])


class FakeViews:
    def __init__(self):
        self.items = []

    def urgent_needs(self):
        return list(self.items)


class NeedsReachThePcs(_Base):
    def test_needs_turn_the_tray_amber_and_pop_up_once(self):
        views = FakeViews()
        self.ctx.views = views
        r = self.rep(S.report(S.DEV1))
        self.assertEqual((r["open_questions"], r["notify"]), (0, []))
        views.items = [{"key": "massdelete-files", "title": "Many files were deleted on a PC",
                        "text": "60 files were deleted in the files folder within 5 minutes."}]
        r = self.rep(S.report(S.DEV1))
        self.assertEqual(r["open_questions"], 1)
        self.assertEqual([n["id"] for n in r["notify"]], ["need-massdelete-files"])
        self.assertEqual(r["notify"][0]["title"], "Home Cloud needs you")
        self.assertTrue(r["notify"][0]["url"].endswith("#home"))
        r = self.rep(S.report(S.DEV1))
        self.assertEqual((r["open_questions"], r["notify"]), (1, []))       # amber stays, pop-up once
        self.assertEqual([n["id"] for n in self.rep(S.report(S.DEV2, "laptop"))["notify"]], ["need-massdelete-files"])
        views.items = []                                                     # the owner chose
        self.assertEqual(self.rep(S.report(S.DEV1))["open_questions"], 0)
        views.items = [{"key": "massdelete-files", "title": "Many files were deleted on a PC", "text": ""}]
        self.assertEqual([n["id"] for n in self.rep(S.report(S.DEV1))["notify"]], ["need-massdelete-files"])

    def test_hub_error_posts_pop_up(self):
        m = self.chat.post("hub", "error", "60 files were deleted in the files folder within 5 minutes.")
        r = self.rep(S.report(S.DEV1))
        self.assertIn(m["id"], [n["id"] for n in r["notify"]])
        self.assertEqual(self.rep(S.report(S.DEV1))["notify"], [])

    def test_views_urgent_needs_filter(self):
        from hub import views as V
        v = V.Views.__new__(V.Views)
        v._snap = {"needs_you": [
            {"key": "alarm-massdelete-files", "kind": "mass-delete", "title": "Many files were deleted on a PC"},
            {"key": "massdelete-files", "kind": "massdelete", "text": "60 files were deleted"},
            {"key": "ok-weather-board", "kind": "approval", "title": "Weather Board needs your OK"},
            {"key": "approve-weather-board", "kind": "approve", "text": "Weather Board: needs your OK"},
            {"key": "rt-auto", "kind": "rt-auto", "text": "Allow automatic updates?"},
            {"key": "manifest-x", "kind": "needs_manifest", "text": "x has no server-app.json"},
            {"key": "conflicts-files", "kind": "conflicts", "title": "1 conflict copy in Files"}]}
        self.assertEqual([n["key"] for n in v.urgent_needs()], ["massdelete-files", "approve-weather-board"])


if __name__ == "__main__":
    unittest.main()
