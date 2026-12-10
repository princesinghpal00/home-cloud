"""U11: the agent registry (hub\\agents.py): report ingestion, H11 progress blocks, actions, notifications, routes."""
from __future__ import annotations

import json
import threading
import time
import unittest
from pathlib import Path

import u11_support as S

from hub import agents as A
from hub import chat as C
from hub.testkit import FakeST, TestHub, http_json, http


class AgentsUnit(unittest.TestCase):
    def setUp(self):
        S.quiet()
        self.home = S.fresh_dir("agents")
        self.ctx = S.make_ctx(self.home)
        self.clock = S.Clock(time.time())
        self.ctx.chat = C.Chat(self.ctx, self.clock)
        self.ag = A.Agents(self.ctx, self.clock)
        self.ctx.agents = self.ag
        S.write_devices(self.ctx, {S.DEV1: "home-pc", S.DEV2: "laptop"})

    def tearDown(self):
        S.remove_dir(self.home)

    # ---- ingestion ----
    def test_known_device_report_accepted(self):
        reply = self.ag.ingest(S.report(S.DEV1))
        self.assertEqual(reply["ok"], True)
        self.assertEqual(reply["open_questions"], 0)
        self.assertEqual(reply["notify"], [])
        self.assertEqual(reply["actions"], [])
        self.assertEqual(reply["agent"], {"version": "", "sha256": ""})
        v = self.ag.get(S.DEV1)
        self.assertEqual(v["name"], "home-pc")
        self.assertEqual(v["state"], "idle")
        self.assertEqual(v["report_age_s"], 0)
        self.assertFalse(v["stale"])
        self.assertTrue(v["reported"])
        # lower-case id in the body is accepted (normalised)
        self.ag.ingest(S.report(S.DEV2.lower(), "laptop"))
        self.assertTrue(self.ag.get(S.DEV2)["reported"])

    def test_unknown_or_bad_device_refused(self):
        for dev in (S.UNKNOWN, S.DEV3, "", None):
            with self.assertRaises(PermissionError):
                self.ag.ingest(S.report(dev))
        with self.assertRaises(ValueError):
            self.ag.ingest(["not", "a", "dict"])
        self.assertIsNone(self.ag.get(S.UNKNOWN))
        self.assertEqual({v["device_id"] for v in self.ag.list()}, {S.DEV1, S.DEV2})

    def test_devices_json_shapes_and_removed(self):
        S.write_devices(self.ctx, {S.DEV1: "home-pc"}, shape="list")
        self.assertEqual([v["device_id"] for v in self.ag.list()], [S.DEV1])
        S.write_devices(self.ctx, {S.DEV1: "home-pc", S.DEV2: "laptop"}, shape="flat")
        self.assertEqual(len(self.ag.list()), 2)
        p = Path(self.ctx.paths.devices_json)
        d = json.loads(p.read_text(encoding="utf-8"))
        d[S.DEV2]["removed_at"] = 1765000000
        p.write_text(json.dumps(d), encoding="utf-8")
        import os
        os.utime(p, ns=(time.time_ns(), time.time_ns() + 7))
        self.assertEqual([v["device_id"] for v in self.ag.list()], [S.DEV1])
        with self.assertRaises(PermissionError):
            self.ag.ingest(S.report(S.DEV2, "laptop"))
        p.unlink()
        self.assertEqual(self.ag.list(), [])                    # no devices.json: nobody is joined

    def test_stale_age(self):
        self.ag.ingest(S.report(S.DEV1))
        self.clock.advance(45)
        v = self.ag.get(S.DEV1)
        self.assertEqual(v["report_age_s"], 45)
        self.assertFalse(v["stale"])
        self.clock.advance(16)
        v = self.ag.get(S.DEV1)
        self.assertEqual(v["report_age_s"], 61)
        self.assertTrue(v["stale"])
        never = self.ag.get(S.DEV2)
        self.assertFalse(never["reported"])
        self.assertIsNone(never["report_age_s"])
        self.assertTrue(never["stale"])
        self.assertEqual(never["state"], "unknown")
        self.assertIsNone(never["progress"])

    def test_fields_capped_and_masked(self):
        r = S.report(S.DEV1, detail="x" * 5000, state="exploding",
                     errors=["e%d apikey=supersecretvalue123" % i for i in range(20)])
        r["folders"][0]["need_bytes"] = -5
        r["folders"][0]["server_completion"] = 250
        self.ag.ingest(r)
        v = self.ag.get(S.DEV1)
        self.assertEqual(len(v["detail"]), 300)
        self.assertEqual(v["state"], "unknown")
        self.assertEqual(len(v["errors"]), 10)
        self.assertNotIn("supersecretvalue123", json.dumps(v))
        self.assertEqual(v["folders"][0]["need_bytes"], 0)
        self.assertEqual(v["folders"][0]["server_completion"], 100.0)

    # ---- H11: reports stored as-is, progress exposed ----
    def test_unknown_fields_kept_and_progress_exposed(self):
        r = S.uploading(S.DEV1)
        r["future_field"] = {"nested": [1, 2, {"x": "y"}]}
        r["folders"][0]["upload"]["eta_s"] = 15                 # unknown inside a known block
        r["folders"][0]["download"]["global_bytes"] = 123456
        r["folders"][0]["label"] = "Files"                      # unknown on a folder
        r["progress"]["upload_pct"] = "72.4"                    # a string number is normalised
        r["progress"]["window_s"] = 60                          # unknown inside progress
        r["syncthing"]["listen"] = "tcp://0.0.0.0:22000"
        self.ag.ingest(r)
        v = self.ag.list()[0]
        self.assertEqual(v["device_id"], S.DEV1)
        self.assertEqual(v["future_field"], {"nested": [1, 2, {"x": "y"}]})
        f = v["folders"][0]
        self.assertEqual(f["label"], "Files")
        self.assertEqual(f["upload"], {"need_items": 12, "need_bytes": 38000000, "need_deletes": 0, "pct": 72.4,
                                       "eta_s": 15})
        self.assertEqual(f["download"]["global_bytes"], 123456)
        p = v["progress"]
        self.assertEqual(p["upload_items"], 12)
        self.assertEqual(p["upload_bytes"], 38000000)
        self.assertEqual(p["upload_pct"], 72.4)
        self.assertEqual(p["upload_rate_bps"], 2500000)
        self.assertEqual(p["upload_eta_s"], 15)
        self.assertIsNone(p["download_eta_s"])
        self.assertEqual(p["window_s"], 60)
        self.assertEqual(v["syncthing"]["listen"], "tcp://0.0.0.0:22000")
        self.assertEqual(v["report"]["progress"]["upload_items"], 12)   # the nested copy is there too
        # persisted as-is: a new registry (hub restart) shows the same
        ag2 = A.Agents(self.ctx, self.clock)
        self.assertEqual(ag2.get(S.DEV1)["future_field"], {"nested": [1, 2, {"x": "y"}]})
        self.assertEqual(ag2.get(S.DEV1)["progress"]["upload_items"], 12)

    def test_progress_values_clamped(self):
        r = S.uploading(S.DEV1)
        r["progress"].update(upload_pct=180, upload_bytes=-1, upload_rate_bps="fast", upload_eta_s=-3,
                             download_pct=None)
        r["folders"][0]["upload"]["pct"] = -20
        self.ag.ingest(r)
        p = self.ag.get(S.DEV1)["progress"]
        self.assertEqual(p["upload_pct"], 100.0)
        self.assertEqual(p["upload_bytes"], 0)
        self.assertIsNone(p["upload_rate_bps"])
        self.assertEqual(p["upload_eta_s"], 0)
        self.assertIsNone(p["download_pct"])
        self.assertEqual(self.ag.get(S.DEV1)["folders"][0]["upload"]["pct"], 0.0)
        # an old agent without the H11 fields
        r = S.report(S.DEV2, "laptop")
        del r["progress"]
        for f in r["folders"]:
            f.pop("upload")
            f.pop("download")
        self.ag.ingest(r)
        v = self.ag.get(S.DEV2)
        self.assertIsNone(v["progress"])
        self.assertNotIn("upload", v["folders"][0])

    def test_upload_total(self):
        self.assertEqual(self.ag.upload_total(), {"items": 0, "bytes": 0, "pct": 100.0, "eta_s": None,
                                                  "rate_bps": None, "devices": 0})
        self.ag.ingest(S.uploading(S.DEV1, items=12, need=30_000_000, pct=70.0, rate=1_000_000))
        self.ag.ingest(S.uploading(S.DEV2, "laptop", items=8, need=10_000_000, pct=90.0, rate=1_000_000))
        t = self.ag.upload_total()
        self.assertEqual(t["items"], 20)
        self.assertEqual(t["bytes"], 40_000_000)
        self.assertEqual(t["devices"], 2)
        # global = 30M/0.3 + 10M/0.1 = 100M + 100M -> 1 - 40/200 = 80 %
        self.assertAlmostEqual(t["pct"], 80.0, places=1)
        self.assertEqual(t["eta_s"], 20)                       # 40 MB at 2 MB/s
        # one device without a known rate: time left is unknown ("estimating...")
        self.ag.ingest(S.uploading(S.DEV2, "laptop", items=8, need=10_000_000, pct=90.0, rate=0))
        self.assertIsNone(self.ag.upload_total()["eta_s"])
        # a stale device no longer counts
        self.clock.advance(61)
        self.ag.ingest(S.uploading(S.DEV1, items=12, need=30_000_000, pct=70.0, rate=1_000_000))
        t = self.ag.upload_total()
        self.assertEqual((t["items"], t["devices"]), (12, 1))

    # ---- hub-side timers ----
    def test_offline_gap_error_and_unreachable_timers(self):
        self.ag.ingest(S.report(S.DEV1))
        self.clock.advance(400)
        r = S.report(S.DEV1, state="syncing")
        self.ag.ingest(r)
        v = self.ag.get(S.DEV1)
        self.assertEqual(v["last_offline"]["s"], 400)
        self.assertIsNone(v["caught_up_at"])
        self.clock.advance(30)
        self.ag.ingest(S.report(S.DEV1))
        self.assertEqual(self.ag.get(S.DEV1)["caught_up_at"], self.clock())
        err = S.report(S.DEV1, state="error", detail="Can't reach the server (asus).")
        err["syncthing"]["server_connected"] = False
        t0 = self.clock.advance(15)
        self.ag.ingest(err)
        self.clock.advance(15)
        self.ag.ingest(err)
        v = self.ag.get(S.DEV1)
        self.assertEqual(v["error_since"], t0)
        self.assertEqual(v["error_for_s"], 15)
        self.assertEqual(v["unreachable_since"], t0)
        self.clock.advance(15)
        self.ag.ingest(S.report(S.DEV1))
        v = self.ag.get(S.DEV1)
        self.assertIsNone(v["error_since"])
        self.assertIsNone(v["unreachable_since"])

    # ---- actions ----
    def test_action_queue_wait_result_and_whitelist(self):
        for bad in ("format-c", "exec", "", "DIAG", "run"):
            with self.assertRaises(ValueError):
                self.ag.queue(S.DEV1, bad)
        with self.assertRaises(KeyError):
            self.ag.queue(S.UNKNOWN, "diag")
        with self.assertRaises(ValueError):
            self.ag.queue(S.DEV1, "rescan", {"folder": "..\\x"})
        aid = self.ag.queue("home-pc", "rescan", {"folder": "files", "evil": "rm -rf"})   # by name; extra args dropped
        self.assertTrue(aid.startswith("a-"))
        self.assertIsNone(self.ag.wait_result(aid, 0.2))                         # not picked up yet
        reply = self.ag.ingest(S.report(S.DEV1))
        self.assertEqual(reply["actions"], [{"id": aid, "action": "rescan", "args": {"folder": "files"}}])
        self.assertEqual(self.ag.ingest(S.report(S.DEV1))["actions"], [])        # handed out once
        # a result from another device is ignored
        self.assertEqual(self.ag.record_result({"device_id": S.DEV2, "id": aid, "ok": True, "output": "x"}),
                         {"ok": True, "known": False})
        with self.assertRaises(PermissionError):
            self.ag.record_result({"device_id": S.UNKNOWN, "id": aid, "ok": True, "output": "x"})
        out = "scan started\nX-API-Key: abcdef123456\npassword=hunter2hunter2\nall done"
        self.assertEqual(self.ag.record_result({"device_id": S.DEV1, "id": aid, "ok": True, "output": out}),
                         {"ok": True, "known": True})
        res = self.ag.wait_result(aid, 1)
        self.assertTrue(res["ok"])
        self.assertEqual(res["output"], "scan started\nall done")
        self.assertEqual(res["action"], "rescan")
        self.assertIsNone(self.ag.wait_result("a-nonexistent", 0.1))

    def test_wait_result_wakes_up_and_diag_saved(self):
        aid = self.ag.queue(S.DEV1, "diag")
        self.ag.ingest(S.report(S.DEV1))

        def answer():
            time.sleep(0.3)
            self.ag.record_result({"device_id": S.DEV1, "id": aid, "ok": True, "output": "health OK\n" + "z" * 300000})
        threading.Thread(target=answer, daemon=True).start()
        t0 = time.monotonic()
        res = self.ag.wait_result(aid, 10)
        self.assertLess(time.monotonic() - t0, 5)
        self.assertTrue(res["ok"])
        self.assertLessEqual(len(res["output"]), A.RESULT_OUTPUT_MAX + 100)
        diag_file = Path(self.ctx.paths.state) / "agent-results" / f"{S.DEV1}.json"
        self.assertTrue(S.wait_until(diag_file.is_file, 5))
        ag2 = A.Agents(self.ctx, self.clock)                                   # after a restart: from the file
        self.assertTrue(ag2.last_result(S.DEV1, "diag")["output"].startswith("health OK"))

    def test_action_expires_when_never_picked_up(self):
        aid = self.ag.queue(S.DEV2, "ping")
        self.clock.advance(A.ACTION_TTL_S + 1)
        self.ag.ingest(S.report(S.DEV1))                                       # any report runs the expiry
        res = self.ag.wait_result(aid, 0.1)
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("expired"))
        self.assertEqual(self.ag.ingest(S.report(S.DEV2, "laptop"))["actions"], [])

    # ---- notifications ----
    def test_notify_once_per_device(self):
        q = self.ctx.chat.post("claude", "question", "Restart sync on home-pc?", choices=["Yes", "No"])
        r1 = self.ag.ingest(S.report(S.DEV1))
        self.assertEqual(r1["open_questions"], 1)
        self.assertEqual([n["id"] for n in r1["notify"]], [q["id"]])
        self.assertEqual(r1["notify"][0]["title"], "Home Cloud needs you")
        self.assertTrue(r1["notify"][0]["url"].endswith("#chat"))
        self.assertEqual(self.ag.ingest(S.report(S.DEV1))["notify"], [])               # once per device
        self.assertEqual([n["id"] for n in self.ag.ingest(S.report(S.DEV2, "laptop"))["notify"]], [q["id"]])
        # after a hub restart the delivered ids are remembered
        ag2 = A.Agents(self.ctx, self.clock)
        self.assertEqual(ag2.ingest(S.report(S.DEV1))["notify"], [])
        # claude "fixed"/"error" messages pop up too (title "Home Cloud"); info messages do not
        self.ctx.chat.post("claude", "info", "just chatting")
        fx = self.ctx.chat.post("claude", "fixed", "Restarted sync on home-pc; it works again.")
        n = ag2.ingest(S.report(S.DEV1))["notify"]
        self.assertEqual([(x["id"], x["title"]) for x in n], [(fx["id"], "Home Cloud")])
        # an answered question is no longer open (and was delivered already anyway)
        self.ctx.chat.answer(q["id"], choice="Yes")
        self.assertEqual(ag2.ingest(S.report(S.DEV2, "laptop"))["open_questions"], 0)


class AgentsRoutes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        S.quiet()
        cls.home = S.fresh_dir("agents-routes")
        cls.th = TestHub(cls.home, S.PORT_AGENTS, st=FakeST(), modules=["hub.agents", "hub.chat"]).start()
        S.write_devices(cls.th.ctx, {S.DEV1: "home-pc", S.DEV2: "laptop"})

    @classmethod
    def tearDownClass(cls):
        cls.th.stop()
        S.remove_dir(cls.home)

    def test_report_route(self):
        st, body = self.th.post("/api/agent/report", S.uploading(S.DEV1))
        self.assertEqual(st, 200)
        self.assertTrue(body["ok"])
        for k in ("open_questions", "notify", "actions", "agent"):
            self.assertIn(k, body)
        st, body = self.th.post("/api/agent/report", S.report(S.UNKNOWN))
        self.assertEqual((st, body["error"]), (403, "unknown device"))
        st, body = self.th.post("/api/agent/report", "not json")
        self.assertEqual(st, 400)
        # POST needs X-HUB: 1 (U4 web security)
        st, _b = http_json("POST", self.th.url + "/api/agent/report", S.report(S.DEV1), headers={"X-HUB": None})
        self.assertEqual(st, 403)

    def test_size_cap(self):
        r = S.report(S.DEV1)
        r["padding"] = "x" * (64 * 1024)
        st, body = self.th.post("/api/agent/report", r)
        self.assertEqual(st, 413)
        r["padding"] = "x" * (60 * 1024)                        # just under the cap: accepted, extra kept
        st, body = self.th.post("/api/agent/report", r)
        self.assertEqual(st, 200)
        self.assertEqual(len(self.th.ctx.agents.get(S.DEV1)["padding"]), 60 * 1024)

    def test_agents_list_route_has_progress(self):
        self.th.post("/api/agent/report", S.uploading(S.DEV1))
        st, body = self.th.get("/api/agents")
        self.assertEqual(st, 200)
        a = [x for x in body["agents"] if x["device_id"] == S.DEV1][0]
        self.assertEqual(a["progress"]["upload_items"], 12)
        self.assertEqual(a["folders"][0]["upload"]["need_bytes"], 38000000)
        self.assertEqual(body["upload_total"]["items"], 12)
        self.assertEqual(body["stale_s"], 60)

    def test_result_route(self):
        aid = self.th.ctx.agents.queue(S.DEV2, "ping")
        st, body = self.th.post("/api/agent/report", S.report(S.DEV2, "laptop"))
        self.assertEqual(body["actions"][0]["id"], aid)
        st, body = self.th.post("/api/agent/result", {"device_id": S.DEV2, "id": aid, "ok": True, "output": "pong"})
        self.assertEqual((st, body["known"]), (200, True))
        self.assertEqual(self.th.ctx.agents.wait_result(aid, 1)["output"], "pong")
        st, body = self.th.post("/api/agent/result", {"device_id": S.UNKNOWN, "id": aid, "ok": True})
        self.assertEqual(st, 403)

    def test_agent_files(self):
        st, body = self.th.get("/agent/version")
        self.assertEqual(st, 404)
        st, _h, _b = http("GET", self.th.url + "/agent/agent.ps1")
        self.assertEqual(st, 404)
        agent_dir = Path(self.th.ctx.paths.agent)
        (agent_dir / "agent.ps1").write_bytes(b"# agent\r\nWrite-Output 'hi'\r\n")
        (agent_dir / "agent.vbs").write_bytes(b"' vbs\r\n")
        (agent_dir / "version.json").write_text('{"version":"1.0.1","sha256":"ABC123"}', encoding="utf-8")
        st, body = self.th.get("/agent/version")
        self.assertEqual((st, body), (200, {"version": "1.0.1", "sha256": "ABC123"}))
        st, h, b = http("GET", self.th.url + "/agent/agent.ps1")
        self.assertEqual((st, b, h.get("x-sha256")), (200, b"# agent\r\nWrite-Output 'hi'\r\n", "ABC123"))
        st, _h, b = http("GET", self.th.url + "/agent/agent.vbs")
        self.assertEqual((st, b), (200, b"' vbs\r\n"))
        st, body = self.th.post("/api/agent/report", S.report(S.DEV1))
        self.assertEqual(body["agent"], {"version": "1.0.1", "sha256": "ABC123"})


if __name__ == "__main__":
    unittest.main()
