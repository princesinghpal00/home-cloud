"""U6 tests: hub.views - indicator rule table, device dots, H11 progress (percentages, rates, time left, batches,
server-view fallback, upload total), aggregation from a FakeST + H5 fakes, and the views routes."""
from __future__ import annotations

import json
import time
import unittest

import u6_support as S
from hub import views as V
from hub.testkit import FakeST, TestHub, http

S.quiet_logging()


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


class IndicatorRuleTable(unittest.TestCase):
    """Addendum H2: needs_you > error > syncing > idle."""

    TABLE = [
        ("all idle", facts(), "idle", "Everything is synced"),
        ("sync not set up", facts(st_enabled=False, st_up=False), "idle", "not set up"),
        ("open question", facts(open_questions=2), "needs_you", "Home Cloud needs you"),
        ("needs card", facts(needs=[{"title": "Unknown computer"}]), "needs_you", "Home Cloud needs you"),
        ("question beats error", facts(open_questions=1, st_up=False), "needs_you", ""),
        ("card beats syncing", facts(needs=[{"title": "x"}], folders=[folder(state="syncing")]), "needs_you", ""),
        ("syncthing down", facts(st_up=False), "error", "Syncthing"),
        ("red alarm", facts(red_alarms=[{"key": "massdelete-files", "text": "120 files deleted"}]), "error",
         "120 files deleted"),
        ("pull errors", facts(folders=[folder(pull_errors=3)]), "error", "3 files can't sync"),
        ("folder error state", facts(folders=[folder(state="error", error="path missing")]), "error", "path missing"),
        ("paused folder errors ignored", facts(folders=[folder(paused=True, pull_errors=3)]), "idle", ""),
        ("agent error > 60 s on a connected PC", facts(devices=[dev(agent_state="error", agent_detail="disk full",
                                                                    agent_error_for_s=61)]), "error", "disk full"),
        ("agent error < 60 s", facts(devices=[dev(agent_state="error", agent_error_for_s=30)]), "idle", ""),
        ("agent error on an offline PC", facts(devices=[dev(online=False, agent_state="error",
                                                            agent_error_for_s=999)]), "idle", ""),
        ("error beats syncing", facts(st_up=True, red_alarms=[{"key": "k", "text": "boom"}],
                                      folders=[folder(state="syncing", need_files=2)]), "error", "boom"),
        ("asus folder syncing", facts(folders=[folder(state="syncing", need_files=3, need_bytes=1048576)]),
         "syncing", "Syncing - 3 files, 1.0 MB left (asus)"),
        ("asus folder needs bytes while idle", facts(folders=[folder(need_bytes=10)]), "syncing", "(asus)"),
        ("PC behind", facts(devices=[dev(completion_pct=80.0, need_items=2, need_bytes=2048)]), "syncing",
         "home-pc"),
        ("offline PC behind does not count", facts(devices=[dev(online=False, completion_pct=50.0)]), "idle", ""),
        ("agent says syncing", facts(devices=[dev(agent_state="syncing")]), "syncing", "home-pc"),
        ("paused folder syncing ignored", facts(folders=[folder(paused=True, state="syncing")]), "idle", ""),
    ]

    def test_table(self):
        for name, f, state, text in self.TABLE:
            with self.subTest(name):
                r = V.evaluate_indicator(f)
                self.assertEqual(r["state"], state, r)
                self.assertIn(text, r["text"] + " " + r["detail"])

    def test_doctor_running_mark(self):
        r = V.evaluate_indicator(facts(st_up=False, doctor_running=True))
        self.assertEqual(r["state"], "error")
        self.assertTrue(r["text"].endswith("- Claude is looking into it"), r["text"])
        r = V.evaluate_indicator(facts(doctor_running=True))
        self.assertEqual(r["state"], "idle")
        self.assertNotIn("Claude", r["text"])

    def test_needs_detail(self):
        r = V.evaluate_indicator(facts(open_questions=1, needs=[{"title": "A"}, {"title": "B"}, {"title": "C"}]))
        self.assertEqual(r["detail"], "1 question in the chat; A; 2 more")

    def test_combined_syncing_text(self):
        r = V.evaluate_indicator(facts(folders=[folder(state="syncing", need_files=1, need_bytes=1024)],
                                       devices=[dev(completion_pct=90.0, need_items=2, need_bytes=1024)]))
        self.assertEqual(r["text"], "Syncing - 3 files, 2.0 KB left (asus, home-pc)")


class DeviceDotTable(unittest.TestCase):
    def test_table(self):
        table = [((True, None, 100.0), "idle"), ((True, None, None), "idle"), ((True, None, 99.0), "syncing"),
                 ((False, "error", 50.0), "offline"), ((True, "error", 100.0), "error"),
                 ((True, "needs_you", 100.0), "needs_you"), ((True, "syncing", 100.0), "syncing"),
                 ((True, "starting", 100.0), "syncing"), ((True, "paused", 100.0), "paused"),
                 ((True, "idle", 100.0), "idle")]
        for args, want in table:
            with self.subTest(args):
                self.assertEqual(V.device_dot(*args), want)
        self.assertEqual(V.device_dot(True, None, 100.0, paused=True), "paused")
        self.assertEqual(V.device_dot(False, None, 100.0, paused=True), "paused")


class ProgressMath(unittest.TestCase):
    def test_pct_of(self):
        self.assertEqual(V.pct_of(0, 0, 0), 100.0)
        self.assertEqual(V.pct_of(0, 5000, 0), 100.0)
        self.assertEqual(V.pct_of(50, 100, 1), 50.0)
        self.assertEqual(V.pct_of(1, 10 ** 12, 1), 99.9)          # never 100 while something is needed
        self.assertEqual(V.pct_of(0, 100, 2), 99.9)               # deletes only
        self.assertEqual(V.pct_of(10, 0, 1), 0.0)
        self.assertEqual(V.pct_of(200, 100, 1), 0.0)              # need > global (stale numbers) clamps
        self.assertEqual(V.pct_of(None, "x", None), 100.0)

    def test_rate_from_need_and_eta(self):
        rt = V.RateTracker()
        rt.add("k", 1000.0, up_need=1000, down_need=0)
        self.assertIsNone(rt.rate("k", "up"))
        rt.add("k", 1001.0, up_need=900, down_need=0)
        self.assertIsNone(rt.rate("k", "up"), "less than 2.5 s of history is 'estimating'")
        rt.add("k", 1005.0, up_need=500, down_need=0)
        self.assertAlmostEqual(rt.rate("k", "up"), 100.0)
        self.assertEqual(V.eta_of(500, rt.rate("k", "up")), 5)
        self.assertEqual(rt.rate("k", "down"), 0.0)
        self.assertIsNone(V.eta_of(500, 0.0))
        self.assertIsNone(V.eta_of(500, None))
        self.assertEqual(V.eta_of(0, 50.0), 0)

    def test_rate_ignores_files_added_meanwhile(self):
        rt = V.RateTracker()
        for t, need in ((0.0, 1000), (2.0, 800), (4.0, 5800), (6.0, 5600), (8.0, 5400)):
            rt.add("k", t, up_need=need)                         # 5000 new bytes queued at t=4
        self.assertAlmostEqual(rt.rate("k", "up"), 600 / 8)      # three drops of 200 in 8 s; the jump is ignored

    def test_rate_counts_only_the_current_batch(self):
        rt = V.RateTracker()
        for t, need in ((0.0, 0), (10.0, 0), (20.0, 0), (21.0, 9000), (24.0, 6000), (27.0, 3000)):
            rt.add("k", t, up_need=need)                         # idle for 20 s, then 1000 B/s
        self.assertAlmostEqual(rt.rate("k", "up"), 1000.0)
        rt2 = V.RateTracker()
        for t, need in ((0.0, 0), (1.0, 500)):
            rt2.add("k", t, up_need=need)
        self.assertIsNone(rt2.rate("k", "up"), "a batch that just started is 'estimating'")

    def test_rate_counter_fallback(self):
        rt = V.RateTracker()
        rt.add("k", 0.0, up_need=1000, up_ctr=0)
        rt.add("k", 10.0, up_need=1000, up_ctr=5000)            # need unchanged (new files queued), bytes moved
        self.assertAlmostEqual(rt.rate("k", "up"), 500.0)

    def test_rate_window(self):
        rt = V.RateTracker(window=60)
        rt.add("k", 0.0, up_need=100_000)
        for t in range(10, 200, 10):
            rt.add("k", float(t), up_need=100_000 - t * 100)
        # only the last ~60 s are used: 100 B/s
        self.assertAlmostEqual(rt.rate("k", "up"), 100.0)
        rt.add("k", 5.0, up_need=1)                                # clock went backwards: start over
        self.assertIsNone(rt.rate("k", "up"))
        rt.forget(set())
        self.assertIsNone(rt.rate("k", "up"))

    def test_batch_tracker(self):
        b = V.BatchTracker()
        self.assertEqual(b.update("k", 1000, 10)["pct"], 0.0)
        self.assertEqual(b.update("k", 500, 5)["pct"], 50.0)
        r = b.update("k", 1500, 8)                                  # 1000 more bytes were added to the batch
        self.assertEqual(r["bytes"], 2000)
        self.assertEqual(r["pct"], 25.0)
        self.assertEqual(b.update("k", 1, 1)["pct"], 99.9)
        self.assertEqual(b.update("k", 0, 0), {"pct": 100.0, "bytes": 0, "items": 0})
        self.assertEqual(b.update("k", 100, 1)["pct"], 0.0, "a new batch starts after everything was done")
        self.assertEqual(b.update("i", 0, 4)["pct"], 0.0)          # deletes only: by items
        self.assertEqual(b.update("i", 0, 1)["pct"], 75.0)

    def test_clean_agent_progress(self):
        p = V.clean_agent_progress({"upload_bytes": "12", "upload_pct": True, "upload_eta_s": float("nan"),
                                    "x": {"nested": 1}, "note": "ok"})
        self.assertEqual(p["upload_bytes"], 12)
        self.assertIsNone(p["upload_pct"])
        self.assertIsNone(p["upload_eta_s"])
        self.assertNotIn("x", p)
        self.assertEqual(p["note"], "ok")
        self.assertIsNone(p["download_items"])
        self.assertIsNone(V.clean_agent_progress(None))

    def test_agent_folder_progress_old_agent(self):
        up, down = V.agent_folder_progress({"id": "files", "server_completion": 97.5, "need_files": 2,
                                            "need_bytes": 300})
        self.assertEqual(up, {"need_items": None, "need_bytes": None, "need_deletes": None, "pct": 97.5})
        self.assertEqual(down, {"need_items": 2, "need_bytes": 300, "pct": None})


class ServerViewProgress(unittest.TestCase):
    """H11 fallback: no fresh agent report -> numbers from asus's own view."""

    def setUp(self):
        self.shared = [
            {"id": "files", "state": "syncing", "need_files": 3, "need_bytes": 3000, "need_deletes": 1,
             "global_bytes": 10000},
            {"id": "apps", "state": "idle", "need_files": 0, "need_bytes": 0, "need_deletes": 0, "global_bytes": 500},
            {"id": "extra", "state": "unknown", "need_files": 9, "need_bytes": 9, "need_deletes": 0, "global_bytes": 9}]
        self.comps = {"files": S.completion(80.0, 2000, 2, 10000, need_deletes=1),
                      "apps": S.completion(global_bytes=500), "extra": {"remoteState": "notSharing"}}

    def test_attributed(self):
        prog, per = V.server_view_progress(S.HOME_PC, True, self.shared, self.comps, {"files", "apps", "extra"})
        self.assertEqual(prog["source"], "server")
        self.assertEqual(prog["upload_items"], 4)                 # 3 files + 1 delete
        self.assertEqual(prog["upload_bytes"], 3000)
        self.assertEqual(prog["upload_pct"], V.pct_of(3000, 10500, 4))
        self.assertEqual(prog["download_items"], 3)
        self.assertEqual(prog["download_bytes"], 2000)
        self.assertEqual(prog["download_pct"], V.pct_of(2000, 10500, 3))   # byte-weighted over both folders
        self.assertEqual(prog["download_pct"], 81.0)
        self.assertEqual(per["files"][0]["need_bytes"], 3000)
        self.assertEqual(per["files"][1]["pct"], 80.0)
        self.assertIsNone(per["extra"][0]["need_bytes"], "a folder with unknown asus status gives no numbers")
        self.assertIsNone(per["extra"][1]["need_bytes"], "notSharing completions are ignored")

    def test_not_attributed(self):
        prog, per = V.server_view_progress(S.WORK_PC, False, self.shared, self.comps, set())
        self.assertIsNone(prog["upload_bytes"])
        self.assertIsNone(prog["upload_items"])
        self.assertIsNone(prog["upload_pct"])
        self.assertEqual(prog["download_bytes"], 2000)
        self.assertIsNone(per["files"][0]["need_bytes"])


class UploadTotal(unittest.TestCase):
    def agent_dev(self, name, ub, ui, pct, eta, rate, fid="files"):
        return {"name": name, "is_server": False,
                "progress": {"source": "agent", "upload_bytes": ub, "upload_items": ui, "upload_pct": pct,
                             "upload_eta_s": eta, "upload_rate_bps": rate},
                "folders": [{"id": fid, "upload": {"need_bytes": ub, "need_items": ui}, "_global_bytes": 0}]}

    def server_dev(self, name, folders, eta=None, rate=None):
        ub = sum(f[1] for f in folders)
        return {"name": name, "is_server": False,
                "progress": {"source": "server", "upload_bytes": ub, "upload_items": sum(f[2] for f in folders),
                             "upload_eta_s": eta, "upload_rate_bps": rate},
                "folders": [{"id": f[0], "upload": {"need_bytes": f[1], "need_items": f[2]}, "_global_bytes": f[3]}
                            for f in folders]}

    def test_agent_and_server_views_are_not_double_counted(self):
        devices = [{"name": "asus", "is_server": True, "progress": {"upload_bytes": 999, "upload_items": 9}},
                   self.agent_dev("home-pc", 1000, 2, 50.0, 10, 100),
                   self.server_dev("laptop", [("files", 800, 1, 10000), ("apps", 300, 3, 1000)], eta=20, rate=15),
                   self.server_dev("work-pc", [("apps", 300, 3, 1000)], eta=30, rate=15)]
        t = V.upload_total(devices)
        self.assertEqual(t["items"], 5)                           # home-pc 2 + apps 3 (once)
        self.assertEqual(t["bytes"], 1300)
        self.assertTrue(t["active"])
        self.assertEqual(t["devices"], ["home-pc", "laptop", "work-pc"])
        self.assertEqual(t["eta_s"], 20)                          # the slowest PC that is counted
        self.assertEqual(t["rate_bps"], 115)
        self.assertEqual(t["pct"], V.pct_of(1300, 2000 + 1000, 5))

    def test_estimating_and_idle(self):
        t = V.upload_total([self.agent_dev("home-pc", 1000, 2, 50.0, 10, 100),
                            self.server_dev("laptop", [("apps", 300, 3, 1000)], eta=None, rate=None)])
        self.assertIsNone(t["eta_s"], "one PC still estimating -> no total time left yet")
        t = V.upload_total([self.agent_dev("home-pc", 0, 0, 100.0, None, 0),
                            self.server_dev("laptop", [("apps", 0, 0, 1000)])])
        self.assertFalse(t["active"])
        self.assertEqual((t["items"], t["bytes"], t["pct"]), (0, 0, 100.0))
        self.assertIsNone(t["eta_s"])
        self.assertEqual(t["devices"], [])

    def test_unknown_upload_is_skipped(self):
        d = {"name": "old-pc", "is_server": False, "progress": {"source": "server", "upload_bytes": None,
                                                                "upload_items": None}, "folders": []}
        self.assertFalse(V.upload_total([d])["active"])


class Aggregation(unittest.TestCase):
    """Views over a FakeST cluster + H5 fakes, with a controlled clock."""

    def setUp(self):
        self.home = S.fresh_dir("views")
        self.st = FakeST(my_id=S.ASUS)
        self.ctx = S.make_ctx(self.home, st=self.st)
        self.fakes = S.install_fakes(self.ctx, routes=False)
        S.cluster(self.st, self.ctx)
        self.now = 1_800_000_000.0
        self.v = V.Views(self.ctx, clock=lambda: self.now)

    def tearDown(self):
        S.remove_dir(self.home)

    def rows(self, snap):
        return {d["name"]: d for d in snap["devices"]}

    def test_agent_progress_when_fresh(self):
        S.home_pc_agent(self.fakes, age=5)
        snap = self.v.refresh()
        r = self.rows(snap)
        hp = r["home-pc"]
        self.assertEqual(hp["progress"]["source"], "agent")
        self.assertTrue(hp["progress"]["fresh_agent"])
        self.assertEqual(hp["progress"]["upload_bytes"], 2_000_000)
        self.assertEqual(hp["progress"]["upload_eta_s"], 4)
        self.assertEqual(hp["progress"]["upload_rate_bps"], 500_000)
        self.assertEqual(hp["state"], "syncing")
        self.assertEqual(hp["detail"], "Uploading 4 files")
        f = {x["id"]: x for x in hp["folders"]}
        self.assertEqual(f["files"]["upload"]["need_bytes"], 2_000_000)
        self.assertNotIn("_global_bytes", f["files"], "internal fields are not sent to the page")
        t = snap["upload_total"]
        self.assertTrue(t["active"])
        self.assertEqual(t["bytes"], 2_000_000, "laptop's server view of 'files' is not counted again")
        self.assertEqual(t["items"], 4)
        self.assertEqual(t["devices"], ["home-pc"])
        self.assertEqual(t["eta_s"], 4)
        self.assertEqual(t["batch_pct"], 0.0)
        self.assertEqual(r["laptop"]["progress"]["source"], "server")

    def test_server_view_fallback_when_agent_is_stale(self):
        S.home_pc_agent(self.fakes, age=120)
        snap = self.v.refresh()
        hp = self.rows(snap)["home-pc"]
        self.assertEqual(hp["progress"]["source"], "server")
        self.assertFalse(hp["progress"]["fresh_agent"])
        self.assertEqual(hp["progress"]["upload_bytes"], 3_000_000)
        self.assertEqual(hp["progress"]["upload_items"], 3)
        self.assertIsNone(hp["progress"]["upload_eta_s"], "estimating at first")
        self.assertEqual(hp["state"], "idle", "a stale agent state is not shown; completion 100 = idle")
        t = snap["upload_total"]
        self.assertEqual((t["bytes"], t["items"]), (3_000_000, 3), "folder 'files' counted once")
        self.assertEqual(t["devices"], ["home-pc", "laptop"])
        self.assertEqual(t["pct"], 75.0)                          # 3 MB of the 12 MB in home-pc's folders
        self.assertIsNone(t["eta_s"])
        # asus receives 600 kB every 3 s -> 200 kB/s; 1.8 MB left -> 9 s
        for need in (2_400_000, 1_800_000):
            self.now += 3
            self.st.db["files"]["needBytes"] = need
            snap = self.v.refresh()
        hp = self.rows(snap)["home-pc"]
        self.assertEqual(hp["progress"]["upload_rate_bps"], 200_000)
        self.assertEqual(hp["progress"]["upload_eta_s"], 9)
        self.assertEqual(hp["progress"]["upload_batch_pct"], 40.0)
        t = snap["upload_total"]
        self.assertEqual(t["eta_s"], 9)
        self.assertEqual(t["batch_pct"], 40.0)
        self.assertEqual(t["batch_bytes"], 3_000_000)
        self.assertEqual(t["rate_bps"], 200_000)
        # everything arrived: total inactive, bars at 100
        self.now += 3
        self.st.db["files"].update(needBytes=0, needFiles=0, state="idle")
        snap = self.v.refresh()
        self.assertFalse(snap["upload_total"]["active"])
        self.assertEqual(self.rows(snap)["home-pc"]["progress"]["upload_batch_pct"], 100.0)
        self.assertEqual(snap["indicator"]["state"], "syncing", "laptop still needs 1 MB")

    def test_attribution_without_connected_pcs(self):
        for d in (S.HOME_PC, S.LAPTOP):
            self.st.conns[d] = S.conn(False)
        snap = self.v.refresh()
        r = self.rows(snap)
        for name in ("home-pc", "laptop", "work-pc"):     # nobody connected: every sharing PC may be the sender
            self.assertEqual(r[name]["progress"]["upload_bytes"], 3_000_000, name)
        self.assertEqual(snap["upload_total"]["bytes"], 3_000_000)
        self.assertEqual(r["work-pc"]["state"], "offline")

    def test_offline_pc_download(self):
        snap = self.v.refresh()
        wp = self.rows(snap)["work-pc"]
        self.assertFalse(wp["online"])
        self.assertEqual(wp["state"], "offline")
        self.assertIsNone(wp["progress"]["upload_bytes"], "a PC that is not connected gets no upload attribution")
        self.assertEqual(wp["progress"]["download_bytes"], 5_000_000)
        self.assertEqual(wp["progress"]["download_items"], 10)
        self.assertTrue(wp["detail"].startswith("Offline"))

    def test_server_row(self):
        snap = self.v.refresh()
        asus = snap["devices"][0]
        self.assertTrue(asus["is_server"])
        self.assertEqual(asus["name"], "asus")
        self.assertEqual(asus["state"], "syncing")
        self.assertEqual(asus["progress"]["download_bytes"], 3_000_000, "receiving = asus's own need")
        self.assertEqual(asus["progress"]["upload_bytes"], 1_000_000, "sending = what connected PCs still need")
        self.assertEqual(asus["progress"]["download_pct"], 75.0)   # 3 MB of 12 MB

    def test_indicator_states(self):
        snap = self.v.refresh()
        self.assertEqual(snap["indicator"]["state"], "syncing")
        self.assertIn("asus", snap["indicator"]["text"])
        since = snap["indicator"]["since"]
        self.assertEqual(since, int(self.now))
        self.now += 3
        self.assertEqual(self.v.refresh()["indicator"]["since"], since, "since only changes with the state")
        self.fakes["chat"].post("hub", "question", "Which copy is newer?", ["PC", "Server"])
        snap = self.v.refresh()
        self.assertEqual(snap["indicator"]["state"], "needs_you")
        self.assertEqual(snap["chat"]["open_questions"], 1)
        self.fakes["chat"].answer("m-1", choice="PC")
        self.st.up = False
        self.fakes["doctor"].running = True
        snap = self.v.refresh()
        self.assertEqual(snap["indicator"]["state"], "error")
        self.assertIn("Claude is looking into it", snap["indicator"]["text"])
        self.assertTrue(snap["doctor"]["running"])
        self.assertEqual(snap["devices"][0]["state"], "error")

    def test_agent_error_needs_60_seconds(self):
        self.st.db["files"].update(needBytes=0, needFiles=0, state="idle")
        self.st.completions[("files", S.LAPTOP)] = S.completion()
        rep = S.agent_report("home-pc", "error", "Syncthing crashed", None, since=int(self.now))
        self.fakes["agents"].set(S.HOME_PC, rep, 3)
        self.assertEqual(self.v.refresh()["indicator"]["state"], "idle")
        self.now += 61
        self.assertEqual(self.v.refresh()["indicator"]["state"], "error")
        self.assertIn("home-pc: Syncthing crashed", self.v.refresh()["indicator"]["text"])

    def test_needs_cards(self):
        self.st.pending[S.UNKNOWN] = {"name": "stranger", "address": "100.64.0.99:22000",
                                      "time": "2026-12-10T10:00:00Z"}
        self.ctx.alarms.raise_("massdelete-files", "red", "212 files were deleted on laptop")
        self.ctx.paths.apps_state.mkdir(parents=True, exist_ok=True)
        (self.ctx.paths.apps_state / "notes.json").write_text(json.dumps(
            {"id": "notes", "name": "Notes", "state": "needs_choice", "reason": ""}), encoding="utf-8")
        (self.ctx.paths.files_ws / "doc.sync-conflict-20261201-101010-ABCDEFG.txt").write_text("x", encoding="utf-8")
        snap = self.v.refresh()
        kinds = {c["kind"]: c for c in snap["needs_you"]}
        self.assertIn("unknown-device", kinds)
        self.assertEqual(kinds["unknown-device"]["actions"][0]["url"], "/api/pending/ignore")
        self.assertIn("mass-delete", kinds)
        self.assertEqual(kinds["mass-delete"]["level"], "red")
        self.assertIn("bootstrap", kinds)
        self.assertEqual(kinds["bootstrap"]["actions"][0]["body"], {"choice": "pc"})
        self.assertIn("conflicts", kinds)
        self.assertEqual(kinds["conflicts"]["link"]["tab"], "files")
        self.assertEqual(snap["indicator"]["state"], "needs_you")
        self.assertEqual(snap["pending_devices"][0]["device_id"], S.UNKNOWN)

    def test_offline_note(self):
        self.v.refresh()                                           # work-pc offline from now
        self.now += 3 * 3600
        self.st.conns[S.WORK_PC] = S.conn(True)
        self.st.completions[("files", S.WORK_PC)] = S.completion()
        snap = self.v.refresh()
        notes = snap["notes"]
        self.assertEqual(len(notes), 1, notes)
        self.assertRegex(notes[0]["text"], r"^work-pc was offline 3 h; caught up at \d\d:\d\d$")
        self.assertEqual(len(self.v.refresh()["notes"]), 1, "noted once")

    def test_syncthing_down(self):
        self.st.up = False
        snap = self.v.refresh()
        self.assertFalse(snap["syncthing"]["up"])
        self.assertEqual(snap["folders"], [])
        self.assertEqual(snap["indicator"]["state"], "error")
        self.assertFalse(snap["upload_total"]["active"])

    def test_storage_block_from_compress(self):
        self.assertEqual(self.v.refresh()["storage"]["saved_pct"], 31)
        self.ctx.compress = None
        self.assertIsNotNone(self.v.refresh()["storage"]["disk_free_gb"])

    def test_apps_view(self):
        self.ctx.conf["legacy"] = {"reverse-trading": {"name": "Reverse Trading", "port": 8770, "deploy": "ask",
                                                       "trades": True, "live": ""}}
        self.ctx.conf["rt_auto_approved"] = True
        apps = {a["id"]: a for a in self.v.apps()}
        rt = apps["reverse-trading"]
        self.assertEqual(rt["mode"], "auto")
        self.assertEqual(rt["tailnet_port"], 80)
        self.assertTrue(rt["trades"])


class Routes(unittest.TestCase):
    """The views routes on a TestHub with the H5 fakes loaded as a module."""

    @classmethod
    def setUpClass(cls):
        cls.home = S.fresh_dir("views-http")
        cls.st = FakeST(my_id=S.ASUS)
        cls.port = S.pick_port([18982, 18985])
        cls.hub = TestHub(cls.home, cls.port, st=cls.st, modules=["u6_support", "hub.views", "hub.files"])
        S.cluster(cls.st, cls.hub.ctx)
        cls.hub.start()
        cls.fakes = cls.hub.ctx.u6

    @classmethod
    def tearDownClass(cls):
        cls.hub.stop()
        S.remove_dir(cls.home)

    def test_overview(self):
        st, d = self.hub.get("/api/overview")
        self.assertEqual(st, 200)
        for k in ("indicator", "devices", "upload_total", "needs_you", "apps", "storage", "chat", "doctor", "notes",
                  "alarms", "folders", "syncthing", "pending_devices"):
            self.assertIn(k, d)
        self.assertEqual(d["devices"][0]["name"], "asus")
        self.assertTrue(d["chat"]["available"])
        st, s = self.hub.get("/api/sync")
        self.assertEqual(st, 200)
        self.assertEqual(set(s), {"at", "syncthing", "folders", "devices", "pending_devices", "indicator",
                                  "upload_total"})

    def test_versions(self):
        self.st.folder_versions["files"] = {
            "docs/a.txt": [{"versionTime": "2026-12-01T10:00:00Z", "modTime": "2026-12-01T09:00:00Z", "size": 5}],
            "other/b.txt": [{"versionTime": "2026-12-02T10:00:00Z", "modTime": "2026-12-02T09:00:00Z", "size": 7}]}
        st, d = self.hub.get("/api/versions?folder=files&path=docs")
        self.assertEqual(st, 200)
        self.assertEqual([v["path"] for v in d["versions"]], ["docs/a.txt"])
        st, d = self.hub.get("/api/versions?folder=files")
        self.assertEqual(d["total"], 2)
        self.assertEqual(d["versions"][0]["path"], "other/b.txt", "newest first")
        self.assertEqual(self.hub.get("/api/versions?folder=files&path=../x")[0], 400)
        self.assertEqual(self.hub.get("/api/versions?folder=nope")[0], 404)
        self.assertEqual(self.hub.get("/api/versions")[0], 400)
        st, d = self.hub.post("/api/versions/restore", {"folder": "files", "path": "docs/a.txt",
                                                        "version_time": "2026-12-01T10:00:00Z"})
        self.assertEqual(st, 200, d)
        self.assertEqual(d["restored"], 1)
        self.assertIn(("restore_versions", "files", {"docs/a.txt": "2026-12-01T10:00:00Z"}), self.st.calls)
        st, d = self.hub.post("/api/versions/restore", {"folder": "files", "path": "a/../../x",
                                                        "version_time": "t"})
        self.assertEqual(st, 400)

    def test_pending_ignore(self):
        self.st.pending[S.UNKNOWN] = {"name": "stranger", "address": "100.64.0.99:22000"}
        st, d = self.hub.post("/api/pending/ignore", {"device_id": S.UNKNOWN})
        self.assertEqual(st, 200, d)
        self.assertEqual(self.st.ignored[0]["deviceID"], S.UNKNOWN)
        self.assertEqual(self.hub.post("/api/pending/ignore", {"device_id": "nope"})[0], 400)
        st, _h, _b = http("POST", self.hub.url + "/api/pending/ignore", {"device_id": S.UNKNOWN},
                          headers={"X-HUB": None})
        self.assertEqual(st, 403, "POST without X-HUB: 1 is refused")

    def test_engine_activity_retired_help(self):
        st, d = self.hub.get("/api/engine")
        self.assertEqual(st, 200)
        self.assertIn("marker", d)
        self.assertFalse(d["marker"]["enabled"])
        deploys = self.hub.ctx.paths.deploys_jsonl
        deploys.parent.mkdir(parents=True, exist_ok=True)
        deploys.write_text(json.dumps({"at": int(time.time()), "app": "notes", "result": "ok", "trigger": "auto",
                                       "changed": ["a.py"]}) + "\n", encoding="utf-8")
        st, d = self.hub.get("/api/activity")
        self.assertEqual(st, 200)
        self.assertEqual(d["deploys"][0]["app"], "notes")
        self.assertIn("versions", d)
        rdir = self.hub.ctx.paths.retired / "oldapp-20261201-101010"
        rdir.mkdir(parents=True, exist_ok=True)
        (rdir / "main.py").write_text("print(1)\n", encoding="utf-8")
        st, d = self.hub.get("/api/retired")
        self.assertEqual(st, 200)
        self.assertEqual(d["retired"][0]["id"], "oldapp")
        self.assertEqual(d["retired"][0]["files"], 1)
        st, d = self.hub.get("/api/help")
        self.assertEqual(st, 200)
        self.assertIn("text", d)

    def test_fake_contract_routes(self):
        """The page's H5/H8 calls answer in the shapes the dashboard reads (fakes per contract)."""
        st, d = self.hub.post("/api/chat/send", {"text": "why is home-pc red?"})
        self.assertEqual(st, 200)
        st, d = self.hub.get("/api/chat?since=0")
        self.assertEqual(st, 200)
        self.assertEqual([m["from"] for m in d["messages"]][:2], ["owner", "claude"])
        self.assertIn("doctor", d)
        st, d = self.hub.post("/api/join/new-code", {"files": True, "apps": False, "apps_path": ""})
        self.assertEqual(st, 200)
        self.assertTrue(d["line"].startswith("irm "))

    def test_static_page(self):
        st, h, body = http("GET", self.hub.url + "/")
        self.assertEqual(st, 200)
        self.assertIn("text/html", h["content-type"])
        self.assertEqual(h["x-content-type-options"], "nosniff")
        self.assertIn(b'id="upload-total"', body)
        self.assertIn(b"Home Cloud", body)                         # U4's u4_web.test_static expects this too
        self.assertEqual(http("GET", self.hub.url + "/web/index.html")[2], body)
        for path, ctype in (("/web/hub.js", "javascript"), ("/web/hub.css", "text/css")):
            st, h, _b = http("GET", self.hub.url + path)
            self.assertEqual(st, 200, path)
            self.assertIn(ctype, h["content-type"])


if __name__ == "__main__":
    unittest.main()
