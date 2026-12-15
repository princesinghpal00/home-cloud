"""Integration tests for hub\\simpleui.py (the owner's simple app, live since 2026-12-10), written by the v2
integration because the module had none.

Every route over real HTTP against an in-process test hub on 127.0.0.1:19440, with a FAKE Reverse Trading on
127.0.0.1:19441 (hub.json simpleui.rt_port). Nothing here talks to a real trading app, OANDA or any broker: the fake
answers only /api/settings and /api/oanda/accounts and records every request it gets, and the tests check that the
hub never sent it anything else. Port 19443 is a port where nothing listens ("Reverse Trading is down").

Routes covered: GET /app/, GET /api/simple/version, GET /api/simple/home, POST /api/simple/pause,
GET/POST /api/simple/settings, GET /api/simple/accounts, POST /api/agent/rtbook (unknown device 403, bad names,
secret-looking names refused, bad base64, nothing written when refused, stores only).
"""
from __future__ import annotations

import base64
import http.server
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from hub import testkit                      # noqa: E402
from hub.st import STError                   # noqa: E402

PORT_HUB = 19440
PORT_RT = 19441
PORT_HUB2 = 19442
PORT_CLOSED = 19443
DEV1 = "ABCDEF2-ABCDEF3-ABCDEF4-ABCDEF5-ABCDEF6-ABCDEF7-ABCDEF2-ABCDEF3"     # joined (in devices.json)
DEV2 = "ZYXWVU2-ZYXWVU3-ZYXWVU4-ZYXWVU5-ZYXWVU6-ZYXWVU7-ZYXWVU2-ZYXWVU3"     # well formed, never joined
SERVER_ID = "AAAAAAA-BBBBBBB-CCCCCCC-DDDDDDD-EEEEEEE-FFFFFFF-GGGGGGG-HHHHHHH"
SECRET_TOKEN = "u18-fake-token-0123456789abcdef0123456789abcdef"
CODE_ROOT = HERE.parent


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


# ---- a fake Reverse Trading (records everything; answers only the three routes the hub may use) ------------------

class FakeRT:
    def __init__(self, port: int):
        self.port = port
        self.requests = []            # (method, path, headers, body)
        self.mode = "ok"              # ok | fail500 | fail400
        self.settings = {"live_token_set": True, "live_token": SECRET_TOKEN, "live_account": "001-001-1234567-001",
                         "practice_token_set": False, "practice_account": "", "data_source": "oanda",
                         "simulated": False, "feed_error": "", "practice_token": SECRET_TOKEN + "-p"}
        fake = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, status, obj):
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                fake.requests.append(("GET", self.path, dict(self.headers), b""))
                u = urllib.parse.urlsplit(self.path)
                if fake.mode == "fail500":
                    return self._send(500, {"error": "boom"})
                if u.path == "/api/settings":
                    return self._send(200, fake.settings)
                if u.path == "/api/oanda/accounts":
                    env = urllib.parse.parse_qs(u.query).get("env", [""])[0]
                    if fake.mode == "fail400":
                        return self._send(400, {"error": "the saved token was refused"})
                    return self._send(200, {"accounts": [
                        {"id": f"001-001-1234567-00{1 if env == 'live' else 2}", "alias": "Main " + "x" * 200,
                         "currency": "USDOLLARSXX"},
                        {"id": "bad id; rm -rf", "alias": "evil"}, "not-a-dict", {"alias": "no id"}]})
                return self._send(404, {"error": "no such route"})

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                fake.requests.append(("POST", self.path, dict(self.headers), body))
                if self.path != "/api/settings":
                    return self._send(404, {"error": "no such route"})
                if fake.mode == "fail400":
                    return self._send(400, {"error": "that token is not valid"})
                if fake.mode == "fail500":
                    return self._send(500, {"error": "boom"})
                return self._send(200, {"ok": True})

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", port), H)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    def paths(self):
        return [(m, urllib.parse.urlsplit(p).path) for m, p, _h, _b in self.requests]


# ---- a Syncthing stand-in that knows /rest/config/devices/<id> ----------------------------------------------------

class PauseST(testkit.FakeST):
    def __init__(self):
        super().__init__(my_id=SERVER_ID)
        self.dev_paused = {DEV1: False}
        self.patches = []

    def get(self, path, params=None, timeout=None):
        self._rec("get", path, params)
        pre = "/rest/config/devices/"
        if path.startswith(pre):
            dev = urllib.parse.unquote(path[len(pre):])
            if dev in self.dev_paused:
                return {"deviceID": dev, "paused": self.dev_paused[dev]}
        raise STError(404, f"no {path}")

    def patch(self, path, body=None, timeout=None):
        self._rec("patch", path, body)
        self.patches.append((path, body))
        pre = "/rest/config/devices/"
        dev = urllib.parse.unquote(path[len(pre):]) if path.startswith(pre) else ""
        if dev not in self.dev_paused:
            raise STError(404, "no such device")
        self.dev_paused[dev] = bool((body or {}).get("paused"))
        return {}


class FakeViews:
    def __init__(self):
        self.fail = False
        self.ov = {
            "name": "asus",
            "needs_you": [
                {"key": "k1", "title": "Reverse Trading wants an update", "text": "Approve it?", "level": "amber",
                 "actions": [{"label": "Approve", "url": "/api/deploy/approve", "body": {"id": "reverse-trading"},
                              "style": "primary", "confirm": "Sure?"},
                             {"label": "Phish", "url": "https://example.invalid/steal"},
                             {"label": "No url"}, "not-a-dict"]},
                "not-a-dict",
                {"title": "A PC is offline", "text": "home-pc has not been seen for 2 days"},
            ],
            "devices": [
                {"device_id": SERVER_ID, "is_server": True, "computer": "ASUS",
                 "progress": {"upload_bytes": 999}},
                {"device_id": DEV1, "is_server": False, "computer": "DESKTOP-NS1CCUH", "online": True,
                 "progress": {"upload_bytes": 1234, "upload_items": 3, "upload_pct": 42.5, "upload_rate_bps": 100,
                              "upload_eta_s": 12}},
                {"device_id": "not-a-device-id", "is_server": False, "progress": {"upload_bytes": 5}},
            ],
        }

    def overview(self):
        if self.fail:
            raise RuntimeError("views broke")
        return self.ov


def write_devices(home: Path, devs: dict) -> None:
    st = home / "state"
    st.mkdir(parents=True, exist_ok=True)
    (st / "devices.json").write_text(json.dumps({"devices": devs}), encoding="utf-8")


class Base(unittest.TestCase):
    MODULES = ["hub.agents", "hub.simpleui"]
    RT_PORT = PORT_RT

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="u18-"))
        cls.home = cls.tmp / "home"
        cls.code_state_before = (CODE_ROOT / "state").exists()
        cls.rt = FakeRT(PORT_RT).start()
        cls.st = PauseST()
        write_devices(cls.home, {DEV1: {"device_id": DEV1, "name": "desktop-ns1ccuh", "computer": "DESKTOP-NS1CCUH"}})
        cls.th = testkit.TestHub(cls.home, PORT_HUB, st=cls.st, modules=cls.MODULES,
                                 conf={"simpleui": {"rt_port": cls.RT_PORT}})
        cls.th.start()
        cls.views = FakeViews()
        cls.th.ctx.views = cls.views

    @classmethod
    def tearDownClass(cls):
        cls.th.stop()
        cls.rt.stop()
        shutil.rmtree(cls.tmp, ignore_errors=True)
        if not cls.code_state_before:
            assert not (CODE_ROOT / "state").exists(), "a test wrote into the code folder's state\\"

    def setUp(self):
        self.rt.requests.clear()
        self.rt.mode = "ok"
        self.views.fail = False

    def get(self, path):
        return testkit.http_json("GET", self.th.url + path)

    def post(self, path, body, headers=None):
        return testkit.http_json("POST", self.th.url + path, body, headers=headers)

    def hub_log(self) -> str:
        p = self.th.ctx.paths.hub_log
        try:
            return Path(p).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""


# ---- page and version ---------------------------------------------------------------------------------------------

class PageTest(Base):
    def test_app_page(self):
        st, h, raw = testkit.http("GET", self.th.url + "/app/")
        self.assertEqual(st, 200)
        self.assertTrue(h.get("content-type", "").startswith("text/html"))
        self.assertEqual(h.get("cache-control"), "no-cache")
        self.assertIn(b"<title>Home Cloud</title>", raw)
        self.assertIn(b"/web/simple/app.css", raw)
        # the page's own files are served by the hub's static route
        for f in ("app.css", "app.js"):
            st2, _h2, body = testkit.http("GET", self.th.url + "/web/simple/" + f)
            self.assertEqual(st2, 200, f)
            self.assertGreater(len(body), 100)

    def test_version_is_stable_and_follows_the_files(self):
        st, d = self.get("/api/simple/version")
        self.assertEqual(st, 200)
        self.assertRegex(d["version"], r"^[0-9a-f]{16}$")
        self.assertEqual(self.get("/api/simple/version")[1]["version"], d["version"])
        # a copy of web\simple in a temp folder: a changed file gives a new version (the page swaps it in quietly)
        web = self.tmp / "web"
        shutil.copytree(CODE_ROOT / "web" / "simple", web / "simple")
        old = self.th.ctx.paths.web
        self.th.ctx.paths.web = web
        try:
            time.sleep(1.1)                                  # the version is cached for 1 s
            v1 = self.get("/api/simple/version")[1]["version"]
            p = web / "simple" / "app.css"
            p.write_text(p.read_text(encoding="utf-8") + "\n/* changed */\n", encoding="utf-8")
            time.sleep(1.1)
            v2 = self.get("/api/simple/version")[1]["version"]
            self.assertNotEqual(v1, v2)
            # the page is missing -> a plain 404, never a crash
            (web / "simple" / "index.html").unlink()
            st, _d = self.get("/app/")
            self.assertEqual(st, 404)
        finally:
            self.th.ctx.paths.web = old


# ---- home -----------------------------------------------------------------------------------------------------------

class HomeTest(Base):
    def test_home_shape(self):
        st, d = self.get("/api/simple/home")
        self.assertEqual(st, 200)
        self.assertTrue(d["ok"])
        # the owner's rule: one launchable app, Reverse Trading, and nothing about its port or folders
        self.assertEqual(d["apps"], [{"id": "reverse-trading", "title": "Reverse Trading",
                                      "text": "Your live trading app: open positions, charts and orders."}])
        self.assertEqual(d["server"], "asus")
        self.assertRegex(d["version"], r"^[0-9a-f]{16}$")

    def test_needs_are_numbered_in_order_and_only_hub_actions_survive(self):
        d = self.get("/api/simple/home")[1]
        self.assertEqual([n["title"] for n in d["needs"]], ["Reverse Trading wants an update", "A PC is offline"])
        first = d["needs"][0]
        self.assertEqual(first["actions"], [{"label": "Approve", "url": "/api/deploy/approve",
                                             "body": {"id": "reverse-trading"}, "style": "primary",
                                             "confirm": "Sure?"}])
        self.assertEqual(d["needs"][1]["actions"], [])
        self.assertEqual(d["needs"][1]["level"], "amber")

    def test_uploads_list_only_pcs_with_work_or_paused(self):
        d = self.get("/api/simple/home")[1]
        self.assertEqual(len(d["uploads"]), 1)
        u = d["uploads"][0]
        self.assertEqual((u["device"], u["name"], u["bytes_left"], u["items_left"], u["paused"], u["online"]),
                         (DEV1, "DESKTOP-NS1CCUH", 1234, 3, False, True))
        # nothing left to send and not paused: the row goes away
        self.views.ov["devices"][1]["progress"] = {"upload_bytes": 0}
        try:
            self.assertEqual(self.get("/api/simple/home")[1]["uploads"], [])
            # paused with nothing left: it stays, so the owner can resume it
            self.st.dev_paused[DEV1] = True
            self.assertEqual([x["paused"] for x in self.get("/api/simple/home")[1]["uploads"]], [True])
        finally:
            self.st.dev_paused[DEV1] = False
            self.views.ov["devices"][1]["progress"] = {"upload_bytes": 1234, "upload_items": 3}

    def test_sync_icon(self):
        s = self.get("/api/simple/home")[1]["sync"]
        self.assertEqual((s["state"], s["text"]), ("syncing", "Syncing"))       # DEV1 has 3 files to upload
        self.assertIn({"name": self.views.ov["devices"][1].get("name") or "DESKTOP-NS1CCUH", "state": "syncing",
                       "text": "3 files to upload"}, s["pcs"])
        self.views.ov["devices"][1]["progress"] = {"upload_bytes": 0}
        try:
            self.assertEqual(self.get("/api/simple/home")[1]["sync"]["state"], "synced")
            self.st.dev_paused[DEV1] = True
            self.assertEqual(self.get("/api/simple/home")[1]["sync"]["state"], "paused")
        finally:
            self.st.dev_paused[DEV1] = False
            self.views.ov["devices"][1]["progress"] = {"upload_bytes": 1234, "upload_items": 3}
        self.views.fail = True
        try:
            self.assertEqual(self.get("/api/simple/home")[1]["sync"], {"state": "synced", "text": "All synced",
                                                                       "server_error": False, "pcs": []})
        finally:
            self.views.fail = False

    def test_sync_summary_rules(self):
        from hub import simpleui as SU
        on = {"online": True, "state": "idle", "progress": {}}
        self.assertEqual(SU.sync_line(dict(on, name="a"), False), {"name": "a", "state": "synced", "text": "up to date"})
        self.assertEqual(SU.sync_line(dict(on, name="a", online=False, progress={"upload_items": 9}), False)["state"],
                         "off")                                                  # an off PC is not "syncing"
        self.assertEqual(SU.sync_line(dict(on, name="a", progress={"download_items": 1}), False)["text"],
                         "1 file to download")
        self.assertEqual(SU.sync_line(dict(on, name="a", state="error", detail="pull errors"), False)["state"], "error")
        lines = [{"state": "synced"}, {"state": "paused"}, {"state": "syncing"}, {"state": "off"}]
        self.assertEqual(SU.sync_summary(lines)["state"], "syncing")
        self.assertEqual(SU.sync_summary(lines + [{"state": "error"}])["state"], "error")
        self.assertEqual(SU.sync_summary([{"state": "off"}])["state"], "synced")
        self.assertEqual(SU.sync_summary([], server_error=True)["state"], "error")

    def test_a_broken_part_never_breaks_the_page(self):
        self.views.fail = True
        st, d = self.get("/api/simple/home")
        self.assertEqual(st, 200)
        self.assertEqual((d["needs"], d["uploads"]), ([], []))
        self.assertEqual(len(d["apps"]), 1)


# ---- pause ----------------------------------------------------------------------------------------------------------

class PauseTest(Base):
    def test_pause_and_resume(self):
        self.st.patches.clear()
        st, d = self.post("/api/simple/pause", {"device": DEV1, "paused": True})
        self.assertEqual(st, 200, d)
        self.assertEqual((d["device"], d["paused"]), (DEV1, True))
        self.assertEqual(self.st.patches[-1], (f"/rest/config/devices/{DEV1}", {"paused": True}))
        st, d = self.post("/api/simple/pause", {"device": DEV1, "paused": False})
        self.assertEqual((st, d["paused"]), (200, False))
        self.assertEqual(len(self.st.patches), 2)

    def test_refusals(self):
        self.st.patches.clear()
        for body, code in (({"device": "nope", "paused": True}, 400),
                           ({"device": DEV1, "paused": "yes"}, 400),
                           ({"device": DEV1}, 400),
                           ({"device": DEV2, "paused": True}, 404),          # not part of Home Cloud
                           ({"device": SERVER_ID, "paused": True}, 404)):   # the server itself is never paused here
            st, _d = self.post("/api/simple/pause", body)
            self.assertEqual(st, code, body)
        st, _d = self.post("/api/simple/pause", ["not", "an", "object"])
        self.assertEqual(st, 400)
        self.assertEqual(self.st.patches, [])

    def test_post_needs_the_x_hub_header(self):
        st, _d = testkit.http_json("POST", self.th.url + "/api/simple/pause", {"device": DEV1, "paused": True},
                                   headers={"X-HUB": None})
        self.assertEqual(st, 403)


# ---- Reverse Trading settings (through the FAKE Reverse Trading only) -----------------------------------------------

class SettingsTest(Base):
    def test_settings_never_send_tokens_back(self):
        st, d = self.get("/api/simple/settings")
        self.assertEqual(st, 200)
        rt = d["apps"][0]
        self.assertEqual((rt["id"], rt["live_token_set"], rt["practice_token_set"], rt["live_account"], rt["error"]),
                         ("reverse-trading", True, False, "001-001-1234567-001", ""))
        raw = json.dumps(d)
        self.assertNotIn(SECRET_TOKEN, raw)
        self.assertNotIn("live_token\"", raw.replace("live_token_set", ""))
        self.assertEqual(self.rt.paths(), [("GET", "/api/settings")])

    def test_save_forwards_to_reverse_trading_only_and_hides_the_token(self):
        tok = "u18-new-token-" + "f" * 40
        st, d = self.post("/api/simple/settings", {"app": "reverse-trading", "live_token": "  " + tok + "  ",
                                                   "live_account": "001-001-7654321-001",
                                                   "clear_practice_token": True, "ignored": "x"})
        self.assertEqual(st, 200, d)
        posts = [(m, p, h, b) for m, p, h, b in self.rt.requests if m == "POST"]
        self.assertEqual(len(posts), 1)
        _m, path, headers, body = posts[0]
        self.assertEqual(path, "/api/settings")
        self.assertEqual(headers.get("X-RT"), "1")
        self.assertEqual(json.loads(body), {"live_token": tok, "live_account": "001-001-7654321-001",
                                            "clear_practice_token": True})
        self.assertNotIn(tok, json.dumps(d))             # the answer is the settings view again, without tokens
        self.assertNotIn(SECRET_TOKEN, json.dumps(d))
        time.sleep(0.3)
        self.assertNotIn(tok, self.hub_log())            # never in the hub's log either
        self.assertEqual({p for _m, p in self.rt.paths()}, {"/api/settings"})

    def test_save_refusals_send_nothing(self):
        for body in ({"app": "hankotrade", "live_token": "abc"},
                     {"app": "reverse-trading", "live_token": "has space inside"},
                     {"app": "reverse-trading", "live_token": "x" * 401},
                     {"app": "reverse-trading", "live_token": 12345},
                     {"app": "reverse-trading", "live_account": "bad account!"},
                     {"app": "reverse-trading", "practice_account": "x" * 65},
                     {"app": "reverse-trading"},
                     {"app": "reverse-trading", "live_token": "   "},
                     {"app": "reverse-trading", "clear_live_token": "yes"}):
            st, _d = self.post("/api/simple/settings", body)
            self.assertEqual(st, 400, body)
        self.assertEqual(self.rt.requests, [])

    def test_reverse_trading_errors_are_passed_on_plainly(self):
        self.rt.mode = "fail400"
        st, d = self.post("/api/simple/settings", {"app": "reverse-trading", "live_account": "001-001-1-001"})
        self.assertEqual((st, d["error"]), (400, "that token is not valid"))
        self.rt.mode = "fail500"
        st, d = self.post("/api/simple/settings", {"app": "reverse-trading", "live_account": "001-001-1-001"})
        self.assertEqual(st, 502)
        st, d = self.get("/api/simple/settings")                  # the settings tab still opens, with the reason
        self.assertEqual(st, 200)
        self.assertTrue(d["apps"][0]["error"])
        self.assertFalse(d["apps"][0]["live_token_set"])

    def test_accounts(self):
        st, d = self.get("/api/simple/accounts?app=reverse-trading&env=live")
        self.assertEqual(st, 200, d)
        self.assertEqual(d["accounts"], [{"id": "001-001-1234567-001", "alias": ("Main " + "x" * 200)[:80],
                                          "currency": "USDOLLAR"}])
        self.assertEqual(self.rt.paths(), [("GET", "/api/oanda/accounts")])
        self.assertIn("env=live", self.rt.requests[0][1])
        for q, code in (("app=hankotrade&env=live", 400), ("app=reverse-trading&env=demo", 400),
                        ("app=reverse-trading", 400)):
            self.assertEqual(self.get("/api/simple/accounts?" + q)[0], code, q)
        self.rt.mode = "fail400"
        st, d = self.get("/api/simple/accounts?app=reverse-trading&env=practice")
        self.assertEqual((st, d["error"]), (400, "the saved token was refused"))


class SettingsRtDownTest(Base):
    """Reverse Trading not running: plain answers, nothing hangs."""
    RT_PORT = PORT_CLOSED

    def test_down(self):
        st, d = self.get("/api/simple/settings")
        self.assertEqual(st, 200)
        self.assertIn("not answering", d["apps"][0]["error"])
        st, d = self.post("/api/simple/settings", {"app": "reverse-trading", "live_account": "001-001-1-001"})
        self.assertEqual(st, 503)
        self.assertEqual(self.get("/api/simple/accounts?app=reverse-trading&env=live")[0], 503)
        self.assertEqual(self.rt.requests, [])


# ---- the Reverse Trading book upload (stores only) ----------------------------------------------------------------

class RtBookTest(Base):
    def book_root(self) -> Path:
        return Path(self.th.ctx.paths.state) / "rt-book"

    def setUp(self):
        super().setUp()
        shutil.rmtree(self.book_root(), ignore_errors=True)

    def good_body(self, **extra):
        files = {"account.json": b64(b'{"balance": 1}'), "by-pair.json": b64(b"{}"),
                 "notes/EURUSD.md": b64(b"# notes\n"), "drawings/EUR_USD.json": b64(b"[]")}
        body = {"device_id": DEV1.lower(), "files": files, "folder": r"C:\Users\x\Desktop\RT\Reverse Trading",
                "found": ["a"], "running": [], "agent_version": "2.0.0", "account_json_time": "2026-12-10 11:00:00",
                "not_kept": "x"}
        body.update(extra)
        return body

    def assert_nothing_stored(self):
        root = self.book_root()
        self.assertFalse(root.exists() and any(root.rglob("*")), "a refused book left files behind")

    def test_good_book_is_stored_only(self):
        live_before = sorted(str(p) for p in Path(self.th.ctx.paths.rt_ws).rglob("*")) \
            if Path(self.th.ctx.paths.rt_ws).exists() else []
        st, d = self.post("/api/agent/rtbook", self.good_body())
        self.assertEqual(st, 200, d)
        self.assertEqual(d["stored"], 4)
        out = Path(d["dir"])
        self.assertTrue(str(out).startswith(str(self.book_root() / DEV1[:7])), out)
        self.assertEqual((out / "account.json").read_bytes(), b'{"balance": 1}')
        self.assertEqual((out / "notes" / "EURUSD.md").read_bytes(), b"# notes\n")
        self.assertEqual((out / "drawings" / "EUR_USD.json").read_bytes(), b"[]")
        meta = json.loads((out / "_from.json").read_text(encoding="utf-8"))
        self.assertEqual((meta["device_id"], meta["files"], meta["agent_version"], meta["account_json_time"]),
                         (DEV1, 4, "2.0.0", "2026-12-10 11:00:00"))
        self.assertNotIn("not_kept", meta)
        # stores only: Reverse Trading (the fake) was never asked anything and its workspace did not change
        self.assertEqual(self.rt.requests, [])
        live_after = sorted(str(p) for p in Path(self.th.ctx.paths.rt_ws).rglob("*")) \
            if Path(self.th.ctx.paths.rt_ws).exists() else []
        self.assertEqual(live_before, live_after)
        # a second book in the same second gets its own folder; nothing is overwritten
        st, d2 = self.post("/api/agent/rtbook", self.good_body())
        self.assertEqual(st, 200)
        self.assertNotEqual(d2["dir"], d["dir"])
        self.assertEqual((out / "account.json").read_bytes(), b'{"balance": 1}')

    def test_unknown_device_403(self):
        for dev in (DEV2, "", "not-a-device", DEV1 + "X", None):
            st, d = self.post("/api/agent/rtbook", self.good_body(device_id=dev))
            self.assertEqual(st, 403, dev)
            self.assertEqual(d["error"], "unknown device")
        self.assert_nothing_stored()

    def test_bad_names_refused_and_nothing_written(self):
        bad = ["../escape.json", "notes/../../escape.json", "..", "C:/Windows/x.json", "a/b/c/d.json",
               "notes\\..\\..\\x.json", "/abs.json", "", " lead.json", "trail.json.", "trail ", "con.json",
               "notes/NUL", "aux", "x" * 81 + ".json", "semi;colon.json", "uni\u00e9.json", "notes//x.json"]
        for name in bad:
            body = self.good_body()
            body["files"][name] = b64(b"x")                      # the bad one comes LAST: still nothing is written
            st, d = self.post("/api/agent/rtbook", body)
            self.assertEqual(st, 400, (name, d))
            self.assertIn("not allowed", d["error"])
        self.assert_nothing_stored()

    def test_secret_looking_names_refused(self):
        for name in ("config.json", "notes/config.json", "oanda-token.json", "TOKEN.json", "secret.txt",
                     "notes/password.md", "apikey.json", "api-key.json", "my_api_key.json", "server.log",
                     ".env", "id.pem", "client.key", "cert.pfx", "credentials.json", "passwd.txt"):
            body = self.good_body()
            body["files"][name] = b64(b"x")
            st, d = self.post("/api/agent/rtbook", body)
            self.assertEqual(st, 400, name)
        self.assert_nothing_stored()

    def test_bad_content_and_shape(self):
        cases = [{"files": {}}, {"files": None}, {"files": ["account.json"]},
                 {"files": {f"f{i}.json": b64(b"x") for i in range(401)}},
                 {"files": {"account.json": "!!!not base64!!!"}},
                 {"files": {"account.json": 12}},
                 {"files": {"Account.json": b64(b"1"), "account.JSON": b64(b"2")}}]
        for extra in cases:
            st, _d = self.post("/api/agent/rtbook", self.good_body(**extra))
            self.assertEqual(st, 400, str(extra)[:80])
        st, _d = self.post("/api/agent/rtbook", "not json at all")
        self.assertEqual(st, 400)
        self.assert_nothing_stored()

    def test_x_hub_and_size_limits(self):
        st, _d = testkit.http_json("POST", self.th.url + "/api/agent/rtbook", self.good_body(),
                                   headers={"X-HUB": None})
        self.assertEqual(st, 403)
        big = self.good_body()
        big["files"]["big.json"] = "A" * (5 * 1024 * 1024 + 10)
        try:
            st, _d = self.post("/api/agent/rtbook", big)
        except OSError:                                         # the hub may close the connection early
            st = 413
        self.assertEqual(st, 413)
        self.assert_nothing_stored()


class RtBookWithoutAgentsTest(Base):
    """Without the agents module nobody is a known device: always 403."""
    MODULES = ["hub.simpleui"]

    def test_403(self):
        st, d = self.post("/api/agent/rtbook", {"device_id": DEV1, "files": {"a.json": b64(b"1")}})
        self.assertEqual((st, d["error"]), (403, "unknown device"))


class RealViewsTest(unittest.TestCase):
    """With the real hub.views (as live): the home route answers with the real overview."""

    def test_home_with_real_views(self):
        tmp = Path(tempfile.mkdtemp(prefix="u18v-"))
        try:
            home = tmp / "home"
            write_devices(home, {DEV1: {"device_id": DEV1, "name": "desktop-ns1ccuh"}})
            with testkit.TestHub(home, PORT_HUB2, st=PauseST(), modules=["hub.agents", "hub.views", "hub.simpleui"],
                                 conf={"simpleui": {"rt_port": PORT_CLOSED}}) as th:
                st, d = testkit.http_json("GET", th.url + "/api/simple/home")
                self.assertEqual(st, 200, d)
                self.assertTrue(d["ok"])
                self.assertEqual([a["id"] for a in d["apps"]], ["reverse-trading"])
                self.assertIsInstance(d["needs"], list)
                self.assertIsInstance(d["uploads"], list)
                self.assertEqual(th.post("/api/simple/pause", {"device": DEV2, "paused": True})[0], 404)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
