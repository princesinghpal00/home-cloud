"""U4: apphealth against a fake app status server on 127.0.0.1:18890, and the engine-claim fence."""
from __future__ import annotations

import http.server
import json
import threading
import unittest

from u4_support import fresh_dir, make_ctx, remove_dir

from hub.apphealth import AppHealth, fetch_status
from hub.fence import Fence, claim_key

STATUS_PORT = 18890


class _FakeApp:
    """Answers GET /api/status with whatever .status holds; records every request."""

    def __init__(self, port):
        fake = self
        self.status = {"ok": True}
        self.code = 200
        self.requests = []

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                fake.requests.append((self.command, self.path, self.headers.get("Host")))
                body = json.dumps(fake.status).encode()
                self.send_response(fake.code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                fake.requests.append((self.command, self.path, self.headers.get("Host")))
                self.send_response(500)
                self.end_headers()

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), H)
        self.t = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.t.start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class AppHealthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _FakeApp(STATUS_PORT)

    @classmethod
    def tearDownClass(cls):
        cls.app.close()

    def setUp(self):
        self.home = fresh_dir("apphealth")
        live = self.home / "live" / "RT"
        live.mkdir(parents=True)
        self.ctx = make_ctx(self.home, conf={
            "apphealth": {"apps": {"rt": STATUS_PORT}, "down_alarm_s": 600},
            "legacy": {"rt": {"name": "RT Test", "live": str(live), "port": STATUS_PORT}}})
        self.disk_free = 100 * 1024 ** 3
        self.ah = AppHealth(self.ctx, disk_usage=lambda p: type("U", (), {"free": self.disk_free})())
        self.app.status = {"ok": True}
        self.app.code = 200
        self.app.requests.clear()

    def tearDown(self):
        remove_dir(self.home)

    def keys(self):
        return {a["key"]: a for a in self.ctx.alarms.list()}

    def test_fetch(self):
        code, data, err = fetch_status(STATUS_PORT)
        self.assertEqual((code, data, err), (200, {"ok": True}, ""))
        self.assertEqual(self.app.requests[-1], ("GET", "/api/status", f"127.0.0.1:{STATUS_PORT}"))
        code, data, err = fetch_status(18899, timeout=2)               # nothing listens there
        self.assertEqual((code, data), (0, None))
        self.assertTrue(err)

    def test_engine_alarms(self):
        self.app.status = {"engine": {"is_engine": False, "mode": "view-only", "why": "marker missing",
                                      "unsure": 0}}
        self.ah.check_app("rt", STATUS_PORT)
        k = self.keys()
        self.assertEqual(k["engine-rt"]["level"], "red")
        self.assertIn("RT Test", k["engine-rt"]["text"])
        self.assertNotIn("unsure-rt", k)
        self.app.status = {"engine": {"is_engine": True, "unsure": 2}}
        self.ah.check_app("rt", STATUS_PORT)
        k = self.keys()
        self.assertNotIn("engine-rt", k)
        self.assertEqual(k["unsure-rt"]["level"], "red")
        self.app.status = {"engine": {"is_engine": True, "unsure": 0}}
        self.ah.check_app("rt", STATUS_PORT)
        self.assertEqual(self.keys(), {})
        self.app.status = {"ok": True}                                 # not guarded yet: no engine alarm
        self.ah.check_app("rt", STATUS_PORT)
        self.assertEqual(self.keys(), {})
        self.assertTrue(all(r[0] == "GET" and r[1] == "/api/status" for r in self.app.requests))

    def test_down(self):
        self.ah.check_app("down", 18899)
        self.assertEqual(self.keys(), {})                              # not yet: down_alarm_s = 600
        self.ctx.conf["apphealth"]["down_alarm_s"] = 0
        rec = self.ah.check_app("down", 18899)
        self.assertFalse(rec["ok"])
        self.assertEqual(self.keys()["app-down-down"]["level"], "amber")
        self.app.code = 503
        self.ah.check_app("rt", STATUS_PORT)
        self.assertIn("app-down-rt", self.keys())
        self.app.code = 200
        self.ah.check_app("rt", STATUS_PORT)
        self.assertNotIn("app-down-rt", self.keys())

    def test_marker_and_disk(self):
        self.ah.check_now()
        k = self.keys()
        self.assertEqual(k["engine-marker"]["level"], "red")          # no marker yet
        self.ctx.marker.write({"rt": str(self.home / "live" / "RT")})
        self.ah.check_now()
        self.assertNotIn("engine-marker", self.keys())
        self.disk_free = 1 * 1024 ** 3
        self.ah.check_disk()
        self.assertEqual(self.keys()["disk-low"]["level"], "red")
        self.disk_free = 50 * 1024 ** 3
        self.ah.check_disk()
        self.assertNotIn("disk-low", self.keys())
        st = self.ah.status()
        self.assertTrue(st["apps"]["rt"]["ok"])
        self.assertTrue(st["marker"]["ok"])
        self.assertEqual(st["disk"]["free_gb"], 50.0)

    def test_test_instance_without_apps_skips_marker(self):
        home = fresh_dir("apphealth-noapps")
        try:
            ctx = make_ctx(home)
            AppHealth(ctx, disk_usage=lambda p: type("U", (), {"free": 10 ** 12})()).check_now()
            self.assertEqual(ctx.alarms.list(), [])
        finally:
            remove_dir(home)


class FenceTests(unittest.TestCase):
    def setUp(self):
        self.home = fresh_dir("fence")
        self.ctx = make_ctx(self.home)
        self.ctx.marker.write({"rt": r"C:\stage\RT"})
        self.fence = Fence(self.ctx)
        self.claim = self.ctx.paths.claim_file

    def tearDown(self):
        remove_dir(self.home)

    def keys(self):
        return {a["key"] for a in self.ctx.alarms.list()}

    def write_claim(self, obj):
        self.claim.parent.mkdir(parents=True, exist_ok=True)
        data = json.dumps(obj).encode() if not isinstance(obj, bytes) else obj
        self.claim.write_bytes(data)
        return data

    def test_no_claim(self):
        self.fence.check()
        self.assertEqual(self.keys(), set())
        self.assertIs(self.ctx.marker.read()["enabled"], True)

    @staticmethod
    def valid(machine, app):
        # review 2026-12-10 (money-9 part 1): only a claim shaped like app.engine's is acted on (see u4_rv_lease.py)
        return {"schema": 1, "machine": machine, "machine_guid": "11111111-2222-3333-4444-555555555555",
                "apps": {app: {"root": rf"C:\pc\{app}", "claimed_at": 1.0}}, "at": "2026-12-06 10:00"}

    def test_claim_sets_standby_once(self):
        raw = self.write_claim(self.valid("home-pc", "reverse-trading"))
        self.fence.check()
        m = self.ctx.marker.read()
        self.assertIs(m["enabled"], False)
        self.assertIn("home-pc claimed the trading engine", m["standby_reason"])
        self.assertEqual(self.keys(), {"engine-claim", "engine-standby"})
        rec = self.ctx.state.read_json("fence.json")["claims"][claim_key(raw)]
        self.assertIn("acted_at", rec)
        disabled_at = m["disabled_at"]
        self.fence.check()
        self.assertEqual(self.ctx.marker.read()["disabled_at"], disabled_at)
        # "hub.py engine on": enable + mark the claim handled -> the same claim is not applied again
        self.ctx.marker.set(enabled=True)
        self.assertTrue(self.fence.resolve_current())
        self.fence.check()
        self.assertIs(self.ctx.marker.read()["enabled"], True)
        self.assertEqual(self.keys(), set())
        # a NEW claim acts again
        self.write_claim(self.valid("laptop", "hankotrade"))
        self.fence.check()
        self.assertIs(self.ctx.marker.read()["enabled"], False)
        self.assertIn("laptop", self.ctx.marker.read()["standby_reason"])
        # claim file removed: claim alarm clears, standby alarm stays while the marker is off
        self.claim.unlink()
        self.fence.check()
        self.assertEqual(self.keys(), {"engine-standby"})

    def test_garbled_and_huge_claims(self):
        # review 2026-12-10 (money-9 part 1): a claim file that app.engine never writes no longer switches asus to
        # standby; it raises the red engine-claim-invalid alarm and stops the engine lease instead
        self.write_claim(b"\x00\xffnot json")
        self.fence.check()
        self.assertIs(self.ctx.marker.read()["enabled"], True)
        self.assertEqual(self.keys(), {"engine-claim-invalid"})
        self.assertFalse(self.fence.lease_status()["ok"])
        self.write_claim(b"{" + b" " * (70 * 1024) + b"}")
        self.fence.check()
        self.assertIs(self.ctx.marker.read()["enabled"], True)
        self.assertEqual(self.keys(), {"engine-claim-invalid"})
        self.claim.unlink()
        self.fence.check()
        self.assertEqual(self.keys(), set())

    def test_missing_marker(self):
        self.ctx.marker.path.unlink()
        self.write_claim(self.valid("home-pc", "reverse-trading"))
        self.fence.check()
        self.assertIn("engine-claim", self.keys())
        self.assertFalse(self.ctx.marker.exists())
        self.assertFalse(self.fence.resolve_current() is False)

    def test_resolve_without_claim(self):
        self.assertFalse(self.fence.resolve_current())


if __name__ == "__main__":
    unittest.main()
