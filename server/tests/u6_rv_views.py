"""Review fixes in hub.views (and the dashboard data it feeds):

ux-2  a folder whose only errors say "no connected device has the required version" while a PC that shares it is
      offline is WAITING for that PC (blue "Waiting for work-pc to come online"), not a red error, on the indicator
      and on the asus row;
ux-3  a PC the owner paused (Syncthing device paused / agent "paused") does not make the indicator "Syncing";
ux-7  the upload total says which offline PCs it waits for when every PC that still has to send is offline;
ux-8  the activity list names the PC ("home-pc"), not Syncthing's short device id.
"""
from __future__ import annotations

import unittest

import u6_support as S
from hub import views as V
from hub.testkit import FakeST

S.quiet_logging()

WAIT_ERR = "syncing: no connected device has the required version of this file"


def facts(**kw):
    base = {"open_questions": 0, "needs": [], "st_enabled": True, "st_up": True, "red_alarms": [], "folders": [],
            "devices": [], "doctor_running": False}
    base.update(kw)
    return base


def folder(**kw):
    f = {"id": "files", "label": "Files", "state": "idle", "need_files": 0, "need_bytes": 0, "pull_errors": 0,
         "error": "", "paused": False}
    f.update(kw)
    return f


def dev(**kw):
    d = {"name": "home-pc", "online": True, "completion_pct": 100.0, "need_items": 0, "need_bytes": 0,
         "agent_state": "idle", "agent_detail": "", "agent_error_for_s": 0}
    d.update(kw)
    return d


class IndicatorRules(unittest.TestCase):
    def test_waiting_for_an_offline_pc_is_not_an_error(self):
        ind = V.evaluate_indicator(facts(folders=[folder(pull_errors=2, waiting_for=["work-pc"])]))
        self.assertEqual(ind["state"], "syncing")
        self.assertIn("Waiting for work-pc to come online", ind["text"])

    def test_other_pull_errors_stay_errors(self):
        ind = V.evaluate_indicator(facts(folders=[folder(pull_errors=2)]))
        self.assertEqual(ind["state"], "error")

    def test_a_paused_pc_is_not_syncing(self):
        for d in (dev(paused=True, completion_pct=50.0, need_items=4),
                  dev(agent_state="paused", completion_pct=50.0, need_items=4)):
            ind = V.evaluate_indicator(facts(devices=[d]))
            self.assertEqual(ind["state"], "idle", d)
        ind = V.evaluate_indicator(facts(devices=[dev(completion_pct=50.0, need_items=4)]))
        self.assertEqual(ind["state"], "syncing")


class UploadTotalWaiting(unittest.TestCase):
    def server_dev(self, name, online, ub, ui):
        return {"name": name, "is_server": False, "online": online,
                "progress": {"source": "server", "upload_bytes": ub, "upload_items": ui, "upload_eta_s": None,
                             "upload_rate_bps": None},
                "folders": [{"id": "files-" + name, "upload": {"need_bytes": ub, "need_items": ui},
                             "_global_bytes": ub * 4}]}

    def test_all_senders_offline(self):
        t = V.upload_total([self.server_dev("work-pc", False, 3000, 3)])
        self.assertTrue(t["active"])
        self.assertEqual(t["waiting_for"], ["work-pc"])

    def test_one_sender_online(self):
        t = V.upload_total([self.server_dev("work-pc", False, 3000, 3), self.server_dev("home-pc", True, 100, 1)])
        self.assertEqual(t["waiting_for"], [])

    def test_idle(self):
        self.assertEqual(V.upload_total([self.server_dev("work-pc", False, 0, 0)])["waiting_for"], [])


class FakeEvents:
    def __init__(self, evs):
        self.evs = evs

    def recent(self, types=None, limit=100):
        return [e for e in self.evs if not types or e["type"] in types][-limit:]


class Aggregation(unittest.TestCase):
    def setUp(self):
        self.home = S.fresh_dir("rv-views")
        self.st = FakeST(my_id=S.ASUS)
        self.ctx = S.make_ctx(self.home, st=self.st)
        self.fakes = S.install_fakes(self.ctx, routes=False)
        S.cluster(self.st, self.ctx)
        # nothing in flight except the files only work-pc (offline) has
        self.st.db["files"] = S.db_status("idle", 10_000_000, 0, 0, pull_errors=2)
        self.st.completions[("files", S.LAPTOP)] = S.completion()
        self.now = 1_800_000_000.0
        self.v = V.Views(self.ctx, clock=lambda: self.now)

    def tearDown(self):
        S.remove_dir(self.home)

    def test_errors_that_only_wait_for_an_offline_pc(self):
        self.st.errors["files"] = [{"path": "a.txt", "error": WAIT_ERR}, {"path": "b.txt", "error": WAIT_ERR}]
        snap = self.v.refresh()
        self.assertEqual(snap["indicator"]["state"], "syncing", snap["indicator"])
        self.assertIn("Waiting for work-pc", snap["indicator"]["text"])
        f = {x["id"]: x for x in snap["folders"]}
        self.assertEqual(f["files"]["waiting_for"], ["work-pc"])
        asus = snap["devices"][0]
        self.assertTrue(asus["is_server"])
        self.assertNotEqual(asus["state"], "error")

    def test_real_errors_stay_red(self):
        self.st.errors["files"] = [{"path": "a.txt", "error": WAIT_ERR},
                                   {"path": "b.txt", "error": "opening temp file: Access is denied."}]
        snap = self.v.refresh()
        self.assertEqual(snap["indicator"]["state"], "error")
        self.assertEqual({x["id"]: x for x in snap["folders"]}["files"]["waiting_for"], [])

    def test_waiting_ends_when_the_pc_is_back(self):
        self.st.errors["files"] = [{"path": "a.txt", "error": WAIT_ERR}]
        self.st.conns[S.WORK_PC] = S.conn(True)
        snap = self.v.refresh()
        self.assertEqual({x["id"]: x for x in snap["folders"]}["files"]["waiting_for"], [])
        self.assertEqual(snap["indicator"]["state"], "error", "connected and still failing: a real problem")

    def test_activity_names_the_pc(self):
        short = S.HOME_PC.split("-")[0]
        self.ctx.events = FakeEvents([
            {"type": "RemoteChangeDetected", "time": "2026-12-10T10:00:00Z",
             "data": {"folder": "files", "path": "a.txt", "action": "modified", "modifiedBy": short}},
            {"type": "DeviceDisconnected", "time": "2026-12-10T10:01:00Z", "data": {"id": S.WORK_PC}},
            {"type": "RemoteChangeDetected", "time": "2026-12-10T10:02:00Z",
             "data": {"folder": "files", "path": "b.txt", "action": "modified", "modifiedBy": "QQQQQQQ"}}])
        evs = self.v.activity()["events"]
        by_path = {e["path"]: e for e in evs if e["path"]}
        self.assertEqual(by_path["a.txt"]["device"], "home-pc")
        self.assertEqual(by_path["b.txt"]["device"], "QQQQQQQ")       # unknown: the short id stays
        self.assertIn("work-pc", [e["device"] for e in evs if e["type"] == "DeviceDisconnected"])


class DashboardScript(unittest.TestCase):
    """Static checks of web/hub.js for the parts with no Python side (no browser in these tests)."""

    @classmethod
    def setUpClass(cls):
        from pathlib import Path
        cls.js = (Path(__file__).resolve().parents[1] / "web" / "hub.js").read_text(encoding="utf-8")

    def body(self, name):
        i = self.js.index("function " + name + "(")
        j = self.js.index("\n  }\n", i)
        return self.js[i:j]

    def test_ux6_a_new_question_shows_the_popup_without_leaving_the_page(self):
        b = self.body("newQuestion")
        self.assertNotIn("goTab(", b, "switching tabs hid the pop-up at once")
        self.assertIn("$('popup').hidden = false", b)

    def test_ux7_the_total_says_who_it_waits_for(self):
        self.assertIn("waiting_for", self.body("renderTotal"))

    def test_ux8_event_types_are_plain_words(self):
        self.assertIn("DeviceDisconnected:", self.js)
        self.assertIn("'sync event'", self.js)


if __name__ == "__main__":
    unittest.main()
