"""U11: the three modules load in a real `hub.py serve` process (H7 order; absent modules are skipped) and answer."""
from __future__ import annotations

import json
import unittest

import u11_support as S

from hub import testkit


class ServeSmoke(unittest.TestCase):
    def setUp(self):
        S.quiet()
        self.home = S.fresh_dir("serve")
        self.proc = None

    def tearDown(self):
        if self.proc is not None and self.proc.alive():
            self.proc.stop()
        S.remove_dir(self.home)

    def test_modules_load_and_answer(self):
        self.assertTrue(S.port_free(S.PORT_SERVE))
        self.proc = testkit.subprocess_instance(self.home, S.PORT_SERVE, conf={"doctor": {"check_every_s": 3600}})
        url = self.proc.url
        st, body = testkit.http_json("GET", url + "/api/hub/status")
        self.assertEqual(st, 200)
        mods = body["modules"]
        for m in ("hub.agents", "hub.chat", "hub.doctor"):
            self.assertEqual(mods[m], {"loaded": True, "error": ""}, m)
        (self.home / "state" / "devices.json").write_text(json.dumps({"devices": {S.DEV1: {
            "name": "home-pc", "computer": "HOME-PC", "device_id": S.DEV1, "folders": ["files"], "seed": True,
            "paired_at": 1765000000}}}), encoding="utf-8")
        st, body = testkit.http_json("POST", url + "/api/agent/report", S.uploading(S.DEV1))
        self.assertEqual((st, body["ok"]), (200, True))
        st, body = testkit.http_json("GET", url + "/api/agents")
        self.assertEqual(body["agents"][0]["progress"]["upload_items"], 12)
        st, body = testkit.http_json("POST", url + "/api/chat/send", {"text": "hello"})
        self.assertEqual((st, body["started"]), (200, True))             # queued (no claude in a test instance)
        msgs = S.wait_until(lambda: [m for m in testkit.http_json("GET", url + "/api/chat?since=0")[1]["messages"]
                                     if "Claude is not set up" in m["text"]], 20)
        self.assertTrue(msgs)
        st, body = testkit.http_json("GET", url + "/api/tool/status")
        self.assertEqual(st, 200)
        st, _b = testkit.http_json("GET", url + "/api/tool/status", headers={"X-Forwarded-For": "100.64.0.2"})
        self.assertEqual(st, 403)
        self.assertTrue((self.home / "doctor" / "CLAUDE.md").is_file())
        self.assertEqual(self.proc.stop(), 0)
        self.assertTrue(S.wait_until(lambda: S.port_free(S.PORT_SERVE), 10))


if __name__ == "__main__":
    unittest.main()
