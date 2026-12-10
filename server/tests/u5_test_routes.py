"""U5 routes (spec 7 "U5" + extras) through a real in-process TestHub, and the CLI (running hub / offline / hub.py)."""
from __future__ import annotations

import json
import time
import unittest

from u5_support import (ErrorLog, FakeChat, FakeDoctor, Health, age, base_conf, copy_dummy, fresh_dir, port_free,
                        quiet_logging, remove_dir, set_version)

from hub import deploy as hdeploy
from hub import launcherio
from hub.testkit import FakeST, TestHub, http_json, run_cli

PORT = 18851


class Routes(unittest.TestCase):
    def setUp(self):
        quiet_logging()
        self.assertTrue(port_free(PORT))
        self.home = fresh_dir("routes")
        self.h = TestHub(self.home, PORT, st=FakeST(), modules=["hub.deploy", "hub.backport", "hub.massdelete"],
                         conf=base_conf())
        self.h.start()
        self.errors = ErrorLog()
        self.ctx = self.h.ctx
        self.ctx.chat, self.ctx.doctor = FakeChat(), FakeDoctor()
        self.d = self.ctx.deploy
        self.d.http_get = Health()
        self.d.pid_on = lambda port: None
        self.d._listening = lambda port: False
        self.d.disk_free = lambda p: 100.0
        self.app = copy_dummy(self.ctx.paths.apps_ws / "Weather Board")
        age(self.app, 3600)

    def tearDown(self):
        self.h.stop()
        self.errors.close()
        remove_dir(self.home)
        self.assertEqual(self.errors.records, [])

    def run_queue(self, rounds=3):
        for _ in range(rounds):
            self.d.tick()
            self.d.run_pending()

    def test_routes(self):
        self.run_queue()
        st, body = self.h.get("/api/apps")
        self.assertEqual(st, 200)
        app = next(a for a in body["apps"] if a["id"] == "weather-board")
        self.assertEqual((app["state"], app["url"], app["mode"]), ("live", "http://asus:18802/", "auto"))
        self.assertIn("upload", app)
        self.assertIsNone(body["upload_total"])
        st, one = self.h.get("/api/apps/weather-board")
        self.assertEqual(st, 200)
        self.assertEqual(one["deploys"][0]["result"], "deployed")
        self.assertEqual(len(one["releases"]), 1)
        status, _h, raw = __import__("hub.testkit", fromlist=["http"]).http(
            "GET", self.h.url + "/api/apps/weather-board/log?which=deploy")
        self.assertEqual(status, 200)
        self.assertIn(b"[ok] tests", raw)
        self.assertEqual(self.h.get("/api/apps/nope")[0], 404)
        self.assertEqual(self.h.get("/api/deploys?app=weather-board")[1]["deploys"][0]["app"], "weather-board")
        self.assertEqual(self.h.get("/api/conflicts")[1], {"conflicts": []})
        self.assertEqual(self.h.get("/api/retired")[1], {"retired": []})
        # POSTs
        self.assertEqual(http_json("POST", self.h.url + "/api/apps/weather-board/hold", {},
                                   headers={"X-HUB": None})[0], 403)
        st, r = self.h.post("/api/apps/weather-board/hold")
        self.assertEqual((st, r["held"]), (200, True))
        set_version(self.app, "2")
        self.run_queue()
        self.assertEqual(self.d.get_state("weather-board")["state"], "held")
        self.assertEqual(self.h.post("/api/apps/weather-board/resume")[0], 200)
        self.assertEqual(self.h.post("/api/apps/weather-board/mode", {"mode": "bogus"})[0], 400)
        self.assertEqual(self.h.post("/api/apps/weather-board/mode", {"mode": "ask"})[1]["mode"], "ask")
        self.run_queue()
        st_ = self.d.get_state("weather-board")
        self.assertEqual(st_["reason"], "needs your OK: press Deploy now")
        items = self.h.get("/api/deploy/needs-you")[1]["items"]
        self.assertTrue(any(i["kind"] == "approve" for i in items))
        self.assertTrue(any("new version waiting" in p["text"] for p in self.ctx.chat.posts))
        self.assertEqual(self.h.post("/api/apps/weather-board/deploy", {})[1]["queued"], True)
        self.run_queue()
        self.assertEqual(self.d.get_state("weather-board")["state"], "live")
        self.assertIn('VERSION = "2"', (self.ctx.paths.new_apps_live / "weather-board" / "server.py").read_text())
        self.assertEqual(self.h.post("/api/apps/nope/hold")[0], 404)
        self.assertEqual(self.h.post("/api/massdelete/accept", {"folder": "apps"})[0], 404)
        self.assertEqual(self.h.post("/api/retired/delete", {"folder": "x", "confirm": "y"})[0], 400)
        self.assertEqual(self.h.post("/api/conflicts/resolve", {"id": "apps:x.txt", "choice": "pc"})[0], 400)
        self.assertEqual(self.h.post("/api/apps/weather-board/bootstrap", {"choice": "pc"})[0], 404)
        self.assertEqual(self.h.post("/api/apps/weather-board/allow-trading", {})[0], 400)
        self.assertEqual(self.h.post("/api/apps/weather-board/rollback", {})[0], 200)
        self.run_queue(1)
        st_ = self.d.get_state("weather-board")
        self.assertEqual(st_["state"], "rolled_back")
        self.assertIn('VERSION = "1"', (self.ctx.paths.new_apps_live / "weather-board" / "server.py").read_text())
        self.assertEqual(self.ctx.doctor.triggers[-1][2]["result"], "rolled_back")
        self.assertEqual(self.h.post("/api/apps/weather-board/retire", {})[0], 200)
        self.assertIsNone(launcherio.get(self.ctx.paths.launcher_apps, "weather-board"))

    def test_cli_against_running_hub_offline_and_hub_py(self):
        self.run_queue()
        self.assertEqual(hdeploy.cli(["hold", "weather-board"], self.ctx), 0)        # POSTs to the running hub
        self.assertTrue(self.d.get_state("weather-board")["held"])
        self.assertEqual(hdeploy.cli(["mode", "weather-board"], self.ctx), 2)
        self.assertEqual(hdeploy.cli(["bootstrap", "weather-board", "x"], self.ctx), 2)
        self.h.stop()
        # hub stopped: hold/resume/mode act on the state files, deploy/rollback are queued for the next start
        rc, out = run_cli(self.home, ["resume", "weather-board"])
        self.assertEqual(rc, 0, out)
        self.assertFalse(self.d.get_state("weather-board")["held"])
        rc, out = run_cli(self.home, ["deploy", "weather-board"])
        self.assertEqual(rc, 0, out)
        self.assertIn("queued", out)
        reqs = list((self.ctx.paths.state / "requests").glob("*.json"))
        self.assertEqual(len(reqs), 1)
        rc, out = run_cli(self.home, ["apps"])
        self.assertEqual(rc, 0, out)
        self.assertIn("weather-board", out)
        rc, out = run_cli(self.home, ["hold", "no-such-app"])
        self.assertEqual(rc, 1, out)
        self.d.tick()                                                              # the next start runs it
        self.assertEqual(list((self.ctx.paths.state / "requests").glob("*.json")), [])
        self.assertEqual(self.d.get_state("weather-board")["request"]["trigger"], "manual")


if __name__ == "__main__":
    unittest.main()
