"""U4: tailscale serve reconcile - parse a real-shaped status, plan add-only commands, FakeRunner only."""
from __future__ import annotations

import json
import unittest

from u4_support import fresh_dir, make_ctx, remove_dir

from hub import tsserve
from hub.tsserve import FakeRunner, RealRunner, TsServe, parse_status

HOST = "asus.taila43958.ts.net"
FULL = {
    "TCP": {"80": {"HTTP": True}, "8771": {"HTTP": True}, "8784": {"HTTP": True},
            "22000": {"TCPForward": "127.0.0.1:22000"}},
    "Web": {f"{HOST}:80": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:9770"}}},
            f"{HOST}:8771": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:9771"}}},
            f"{HOST}:8784": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:9784"}}}},
}


class Parse(unittest.TestCase):
    def test_full(self):
        s = parse_status(json.dumps(FULL))
        self.assertEqual(s["tcp"], {80: "http", 8771: "http", 8784: "http", 22000: "127.0.0.1:22000"})
        self.assertEqual(s["http"], {80: "http://127.0.0.1:9770", 8771: "http://127.0.0.1:9771",
                                     8784: "http://127.0.0.1:9784"})

    def test_empty_and_bad(self):
        self.assertEqual(parse_status(""), {"tcp": {}, "http": {}})
        self.assertEqual(parse_status("{}"), {"tcp": {}, "http": {}})
        for bad in ("not json", "[]", "null"):
            with self.assertRaises(ValueError):
                parse_status(bad)

    def test_https_and_odd_entries(self):
        s = parse_status(json.dumps({"TCP": {"443": {"HTTPS": True}, "x": {}, "5000": None},
                                     "Web": {"nohost": {}, f"{HOST}:443": {"Handlers": {"/": {"Path": "C:\\www"}}}}}))
        self.assertEqual(s["tcp"], {443: "https", 5000: ""})
        self.assertEqual(s["http"], {443: "C:\\www"})


class Reconcile(unittest.TestCase):
    def setUp(self):
        self.home = fresh_dir("tsserve")

    def tearDown(self):
        remove_dir(self.home)

    def ts(self, status: dict, approved: bool = False):
        ctx = make_ctx(self.home, conf={"tailnet": {"tcp_approved": approved, "enabled": True}})
        self.assertFalse(ctx.conf["tailnet"]["enabled"])          # forced off for a test instance
        return ctx, TsServe(ctx, FakeRunner(json.dumps(status)))

    def assert_add_only(self, runner):
        for call in runner.calls:
            self.assertEqual(call[0], "serve")
            self.assertNotIn("reset", call)
            self.assertNotIn("off", call)

    def test_nothing_to_do(self):
        ctx, ts = self.ts(FULL, approved=True)
        self.assertEqual(ts.reconcile(), [])
        self.assertEqual(ts.runner.calls, [["serve", "status", "--json"]])
        self.assertEqual(ctx.alarms.list(), [])

    def test_missing_entries_are_added(self):
        status = json.loads(json.dumps(FULL))
        del status["TCP"]["22000"]
        del status["TCP"]["8771"]
        del status["Web"][f"{HOST}:8771"]
        ctx, ts = self.ts(status, approved=True)
        actions = ts.reconcile()
        self.assertEqual(sorted((a["port"], a["action"]) for a in actions), [(8771, "add-http"), (22000, "add-tcp")])
        self.assertIn(["serve", "--bg", "--yes", "--tcp=22000", "tcp://127.0.0.1:22000"], ts.runner.calls)
        self.assertIn(["serve", "--bg", "--yes", "--http=8771", "http://127.0.0.1:9771"], ts.runner.calls)
        self.assert_add_only(ts.runner)

    def test_tcp_not_added_until_approved(self):
        status = json.loads(json.dumps(FULL))
        del status["TCP"]["22000"]
        ctx, ts = self.ts(status, approved=False)
        self.assertEqual(ts.reconcile(), [])

    def test_conflicts_are_left_alone(self):
        status = json.loads(json.dumps(FULL))
        status["TCP"]["22000"] = {"TCPForward": "127.0.0.1:22001"}
        status["Web"][f"{HOST}:8784"]["Handlers"]["/"]["Proxy"] = "http://127.0.0.1:5000"
        ctx, ts = self.ts(status, approved=True)
        actions = ts.reconcile()
        self.assertEqual(sorted((a["port"], a["action"]) for a in actions), [(8784, "conflict"), (22000, "conflict")])
        self.assertEqual(ts.runner.calls, [["serve", "status", "--json"]])
        self.assertEqual({a["key"] for a in ctx.alarms.list()}, {"tailnet-22000", "tailnet-8784"})
        self.assertTrue(all(a["level"] == "amber" for a in ctx.alarms.list()))
        ts.runner.status_json = json.dumps(FULL)
        ts.reconcile()
        self.assertEqual(ctx.alarms.list(), [])

    def test_port_used_as_raw_tcp_is_not_overwritten(self):
        status = {"TCP": {"80": {"TCPForward": "127.0.0.1:9999"}}, "Web": {}}
        ctx, ts = self.ts(status)
        actions = ts.reconcile()
        self.assertNotIn(80, [a["port"] for a in actions if a["action"] == "add-http"])

    def test_status_failure(self):
        ctx, ts = self.ts(FULL)

        def broken(args, timeout=30):
            return 1, "", "tailscaled not running"
        ts.runner = broken
        self.assertEqual(ts.reconcile(), [])
        self.assertFalse(ts.last["ok"])
        self.assertIn("tailscaled", ts.last["error"])

    def test_serve_tcp_on_off(self):
        ctx, ts = self.ts(FULL)
        rc, _out = ts.serve_tcp(True)
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(ctx.conf.file.read_text(encoding="utf-8"))["tailnet"]["tcp_approved"])
        self.assertEqual(ts.runner.calls[-1], ["serve", "--bg", "--yes", "--tcp=22000", "tcp://127.0.0.1:22000"])
        ts.serve_tcp(False)
        self.assertFalse(ctx.conf["tailnet"]["tcp_approved"])
        self.assertEqual(ts.runner.calls[-1], ["serve", "--tcp=22000", "off"])

    def test_test_instance_never_runs_real_tailscale(self):
        ctx = make_ctx(self.home)
        self.assertIsInstance(ctx.tsserve.runner, FakeRunner)
        self.assertFalse(ctx.tsserve.enabled)
        with self.assertRaises(RuntimeError):
            TsServe(ctx, RealRunner())
        self.assertTrue(ctx.tsserve.status()["fake"])
        self.assertEqual(tsserve.TAILSCALE, r"C:\Program Files\Tailscale\tailscale.exe")


if __name__ == "__main__":
    unittest.main()
