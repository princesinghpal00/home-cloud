"""U4: hub web server - Host/X-HUB/Origin checks, body limits, routing, exception mapping, static files, local_only,
exclusive bind. Ports 18801-18803."""
from __future__ import annotations

import os
import socket
import unittest

from u4_support import SYNCTHING, fresh_dir, remove_dir

from hub import config as hubconfig
from hub import web as hubweb
from hub.testkit import FakeST, TestHub, http, http_json
from hub.web import HttpError, json_body

PORT = 18801
GW_PORT = 18802


class WebServer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.home = fresh_dir("web")
        cls.th = TestHub(cls.home, PORT, st=FakeST()).start()
        w = cls.th.ctx.web
        cls.url = cls.th.url

        @w.route("POST", "/t/echo", max_body=100)
        def echo(req):
            return 200, {"json": req["json"], "json_error": req["json_error"], "len": len(req["body"])}

        @w.route("POST", "/t/strict")
        def strict(req):
            return 200, json_body(req)

        def raiser(req):
            kind = req["params"]["kind"]
            exc = {"value": ValueError("bad value"), "perm": PermissionError("no"), "fnf": FileNotFoundError("gone"),
                   "key": KeyError("k"), "rt": RuntimeError("busy"), "timeout": TimeoutError("slow"),
                   "zero": ZeroDivisionError("x"), "http": HttpError(418, "teapot", hint="tea")}[kind]
            raise exc
        w.add_route("GET", "/t/err/<kind>", raiser)
        w.add_route("GET", "/t/none", lambda req: None)
        w.add_route("GET", "/t/dict", lambda req: {"a": 1, "q": req["query"], "qa": req["query_all"]})
        w.add_route("GET", "/t/tuple", lambda req: (201, "made", "text/plain; charset=utf-8", {"X-A": "1"}))
        w.add_route("GET", "/t/items/<item>", lambda req: (200, dict(req["params"])))
        w.add_route("GET", "/t/files/<rest:path>", lambda req: (200, dict(req["params"])))
        w.add_route("GET", "/t/local", lambda req: (200, {"ok": True}), local_only=True)
        w.add_route("GET", "/t/attr", lambda req: (200, {"method": req.method, "path": req.path}))

    @classmethod
    def tearDownClass(cls):
        cls.th.stop()
        remove_dir(cls.home)

    def get(self, path, headers=None):
        return http("GET", self.url + path, headers=headers)

    # ---- basics ----
    def test_ping_and_status(self):
        st, body = http_json("GET", self.url + "/api/ping")
        self.assertEqual(st, 200)
        self.assertTrue(body["ok"] and body["test"])
        self.assertEqual(body["pid"], os.getpid())
        st, body = http_json("GET", self.url + "/api/hub/status")
        self.assertEqual(st, 200)
        self.assertEqual(body["port"], PORT)
        self.assertIn("syncthing", body)
        self.assertEqual(body["modules"], {})
        st, body = http_json("GET", self.url + "/api/alarms")
        self.assertEqual((st, body), (200, {"alarms": []}))

    def test_security_headers(self):
        st, h, _ = self.get("/api/ping")
        self.assertEqual(h["x-content-type-options"], "nosniff")
        self.assertEqual(h["cache-control"], "no-store")
        self.assertEqual(h["x-frame-options"], "DENY")
        self.assertTrue(h["content-type"].startswith("application/json"))

    # ---- host / X-HUB / origin ----
    def test_host_checks(self):
        for host in ("evil.example", "127.0.0.1", f"127.0.0.1:{PORT + 1}", f"asus.tailnet.ts.net:{PORT}",
                     f"100.101.102.103:{PORT}"):
            st, _h, _b = self.get("/api/ping", headers={"Host": host})
            self.assertEqual(st, 403, host)
        st, _h, _b = self.get("/api/ping", headers={"Host": None})
        self.assertEqual(st, 403)
        st, _h, _b = self.get("/api/ping", headers={"Host": f"localhost:{PORT}"})
        self.assertEqual(st, 200)
        st, _h, _b = self.get("/", headers={"Host": "evil.example"})
        self.assertEqual(st, 403)

    def test_post_needs_x_hub(self):
        st, _h, _b = http("POST", self.url + "/t/echo", {"a": 1}, headers={"X-HUB": None})
        self.assertEqual(st, 403)
        st, _h, _b = http("POST", self.url + "/t/echo", {"a": 1}, headers={"X-HUB": "yes"})
        self.assertEqual(st, 403)
        st, body = http_json("POST", self.url + "/t/echo", {"a": 1})
        self.assertEqual(st, 200)
        self.assertEqual(body["json"], {"a": 1})

    def test_origin(self):
        for origin in ("http://evil.example", "null", f"https://127.0.0.1:{PORT}", "http://127.0.0.1.evil.com:1"):
            st, _h, _b = http("POST", self.url + "/t/echo", {}, headers={"Origin": origin})
            self.assertEqual(st, 403, origin)
        for origin in (f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}"):
            st, _h, _b = http("POST", self.url + "/t/echo", {}, headers={"Origin": origin})
            self.assertEqual(st, 200, origin)

    # ---- bodies ----
    def test_body_limits(self):
        st, _h, _b = http("POST", self.url + "/t/echo", b"x" * 101, headers={"Content-Type": "text/plain"})
        self.assertEqual(st, 413)
        st, _h, _b = http("POST", self.url + "/t/echo", b"x" * 100, headers={"Content-Type": "text/plain"})
        self.assertEqual(st, 200)
        st, _h, _b = http("POST", self.url + "/t/echo", b"", headers={"Content-Length": None})
        self.assertEqual(st, 411)
        st, _h, _b = http("POST", self.url + "/t/echo", b"", headers={"Content-Length": None,
                                                                      "Transfer-Encoding": "chunked"})
        self.assertEqual(st, 411)
        st, _h, _b = http("POST", self.url + "/t/echo", b"", headers={"Content-Length": "-5"})
        self.assertEqual(st, 400)

    def test_bad_json(self):
        st, body = http_json("POST", self.url + "/t/echo", b"{not json", headers={"Content-Type": "application/json"})
        self.assertEqual(st, 200)
        self.assertIsNone(body["json"])
        self.assertTrue(body["json_error"])
        st, body = http_json("POST", self.url + "/t/strict", b"{not json", headers={"Content-Type": "application/json"})
        self.assertEqual(st, 400)
        st, body = http_json("POST", self.url + "/t/strict", [1, 2])
        self.assertEqual(st, 400)
        st, body = http_json("POST", self.url + "/t/strict", {"k": "v"})
        self.assertEqual((st, body), (200, {"k": "v"}))
        st, body = http_json("POST", self.url + "/t/strict", "\ufeff{\"k\": 1}".encode("utf-8"),
                             headers={"Content-Type": "application/json"})
        self.assertEqual((st, body), (200, {"k": 1}))

    # ---- routing ----
    def test_methods(self):
        for m in ("PUT", "DELETE", "PATCH", "OPTIONS"):
            st, _h, _b = http(m, self.url + "/api/ping")
            self.assertEqual(st, 405, m)
        st, h, _b = http("POST", self.url + "/api/ping", {})
        self.assertEqual(st, 405)
        self.assertEqual(h["allow"], "GET")
        st, _h, _b = self.get("/nope")
        self.assertEqual(st, 404)
        st, h, body = http("HEAD", self.url + "/api/ping")
        self.assertEqual((st, body), (200, b""))
        self.assertGreater(int(h["content-length"]), 0)

    def test_params_and_returns(self):
        st, body = http_json("GET", self.url + "/t/items/abc%20d")
        self.assertEqual(body, {"item": "abc d"})
        st, _h, _b = self.get("/t/items/a/b")
        self.assertEqual(st, 404)
        st, body = http_json("GET", self.url + "/t/files/a/b/c.txt")
        self.assertEqual(body, {"rest": "a/b/c.txt"})
        st, h, b = self.get("/t/none")
        self.assertEqual((st, b), (204, b""))
        st, h, b = self.get("/t/tuple")
        self.assertEqual((st, b, h["x-a"]), (201, b"made", "1"))
        self.assertTrue(h["content-type"].startswith("text/plain"))
        st, body = http_json("GET", self.url + "/t/dict?x=1&x=2&y=")
        self.assertEqual(body, {"a": 1, "q": {"x": "1", "y": ""}, "qa": {"x": ["1", "2"], "y": [""]}})
        st, body = http_json("GET", self.url + "/t/attr")
        self.assertEqual(body, {"method": "GET", "path": "/t/attr"})

    def test_exception_mapping(self):
        want = {"value": 400, "perm": 403, "fnf": 404, "key": 404, "rt": 409, "timeout": 504, "zero": 500,
                "http": 418}
        for kind, code in want.items():
            st, body = http_json("GET", self.url + f"/t/err/{kind}")
            self.assertEqual(st, code, kind)
            self.assertFalse(body["ok"])
            self.assertTrue(body["error"])
        st, body = http_json("GET", self.url + "/t/err/http")
        self.assertEqual(body, {"ok": False, "error": "teapot", "hint": "tea"})
        st, body = http_json("GET", self.url + "/t/err/zero")
        self.assertEqual(body["error"], "internal error")            # no exception text leaks

    def test_duplicate_route(self):
        with self.assertRaises(ValueError):
            self.th.ctx.web.add_route("GET", "/api/ping", lambda r: None)
        with self.assertRaises(ValueError):
            self.th.ctx.web.add_route("PUT", "/t/x", lambda r: None)
        self.assertIn(("GET", "/api/ping"), self.th.ctx.web.routes())

    # ---- static ----
    def test_static(self):
        st, h, b = self.get("/")
        self.assertEqual(st, 200)
        self.assertTrue(h["content-type"].startswith("text/html"))
        self.assertIn(b"Home Cloud", b)
        self.assertEqual(h["cache-control"], "no-cache")
        st, h, b2 = self.get("/web/index.html")
        self.assertEqual((st, b2), (200, b))
        for bad in ("/web/../hub/web.py", "/web/%2e%2e/hub/web.py", "/web/..%5chub%5cweb.py", "/web/C:/Windows/win.ini",
                    "/web/sub/../../hub.py", "/web//etc", "/web/./index.html", "/web/nope.js", "/web/%00x",
                    "/web/..", "/web/index.html%00.js"):
            st, _h, _b = self.get(bad)
            self.assertIn(st, (400, 404), bad)

    # ---- local_only / gateway ----
    def test_local_only(self):
        w = self.th.ctx.web
        w.gateway_ports = (18809,)                                      # nothing listens there
        st, _h, _b = self.get("/t/local")
        self.assertEqual(st, 200)
        st, _h, _b = self.get("/t/local", headers={"X-Forwarded-For": "100.64.0.9"})
        self.assertEqual(st, 403)
        st, _h, _b = self.get("/t/local", headers={"Tailscale-User-Login": "x@y"})
        self.assertEqual(st, 403)
        # Simulate the gateway: this test process listens on GW_PORT, so every request it makes comes from "the
        # gateway process" (peer pid == pid listening on the gateway port).
        gw = socket.socket()
        gw.bind(("127.0.0.1", GW_PORT))
        gw.listen(1)
        try:
            w.gateway_ports = (GW_PORT,)
            self.assertEqual(hubweb.pid_listening(GW_PORT), os.getpid())
            st, _h, _b = self.get("/t/local")
            self.assertEqual(st, 403)
            st, _h, _b = self.get("/api/ping")                         # ordinary routes still answer
            self.assertEqual(st, 200)
        finally:
            gw.close()
            w.gateway_ports = (9770,)
            hubweb._gw_cache["at"] = 0.0

    def test_tcp_table(self):
        self.assertEqual(hubweb.pid_listening(PORT), os.getpid())
        rows = hubweb.tcp_table()
        self.assertTrue(any(r[2] == PORT and r[0] == hubweb.MIB_TCP_STATE_LISTEN for r in rows))

    # ---- exclusivity / ports ----
    def test_second_bind_fails(self):
        w2 = hubweb.Web(None, PORT)
        with self.assertRaises(OSError):
            w2.bind()

    def test_hub_run_returns_4_when_port_taken(self):
        import signal
        from hub import core
        home2 = fresh_dir("web-second")
        saved = {s: signal.getsignal(getattr(signal, s)) for s in ("SIGINT", "SIGTERM", "SIGBREAK")
                 if hasattr(signal, s)}
        try:
            ctx = core.build_ctx(home2, test=True, st=FakeST(), log_stderr=False)
            hub2 = core.Hub(ctx, PORT, services=(), modules=(), reload=False)
            self.assertEqual(hub2.run(), 4)
        finally:
            for s, h in saved.items():
                signal.signal(getattr(signal, s), h)
            remove_dir(home2)
            from hub import log as hublog
            hublog.setup(self.th.ctx.paths.hub_log)

    def test_live_ports_refused(self):
        home2 = fresh_dir("web-live-port")
        try:
            for port in (8790, 8770, 9770, 8850):
                th = TestHub(home2, port, st=FakeST())
                with self.assertRaises(hubconfig.ConfigError):
                    th.start()
        finally:
            remove_dir(home2)

    @unittest.skipUnless(SYNCTHING.is_file(), "no syncthing.exe")
    def test_syncthing_download(self):
        st, body = http_json("GET", self.url + "/api/syncthing/exe")
        self.assertEqual(st, 200)
        self.assertRegex(body["version"], r"^v2\.")
        self.assertEqual(body["size"], SYNCTHING.stat().st_size)
        st, h, data = self.get("/download/syncthing.exe")
        self.assertEqual(st, 200)
        self.assertEqual(len(data), SYNCTHING.stat().st_size)
        import hashlib
        self.assertEqual(h["x-sha256"], hashlib.sha256(data).hexdigest().upper())
        self.assertIn("attachment", h["content-disposition"])


if __name__ == "__main__":
    unittest.main()
