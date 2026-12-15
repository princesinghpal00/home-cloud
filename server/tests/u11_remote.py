"""U11 remote access (2026-12-14): the hub side of the agent actions review / fs-list / fs-read / fs-write /
fs-delete / run - strict argument checks, the on/off switches (all PCs, one PC), the log the owner sees, the
/api/remote routes, the review card buttons, and /api/tool/agent letting only Claude in the app (a running assistant
session) use them. The agent's own refusals are tested by u10_test_remote.py."""
from __future__ import annotations

import base64
import threading
import time
import unittest

import u11_support as S

from hub import agents as A
from hub import chat as C
from hub.testkit import FakeST, TestHub, http_json

PORT_REMOTE = 18978


class RemoteArgs(unittest.TestCase):
    ca = staticmethod(A.Agents.clean_args)

    def test_review(self):
        self.assertEqual(self.ca("review", {"folder": "files", "choice": "server-wins"}),
                         {"folder": "files", "choice": "server-wins"})
        self.assertEqual(self.ca("review", {"folder": "apps", "choice": "keep-mine"})["choice"], "keep-mine")
        for bad in ({"folder": "files", "choice": "both"}, {"folder": "..\\x", "choice": "keep-mine"},
                    {"folder": "files"}, {"choice": "keep-mine"},
                    {"folder": "files", "choice": "keep-mine", "extra": 1}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.ca("review", bad)

    def test_paths(self):
        for act in ("fs-list", "fs-read", "fs-delete"):
            self.assertEqual(self.ca(act, {"path": "C:\\Users\\me\\x.txt"})["path"], "C:\\Users\\me\\x.txt")
        self.assertEqual(self.ca("fs-list", {"path": "c:/Users/me"})["path"], "c:\\Users\\me")    # / -> \
        for bad in ("", None, "relative\\x", "\\\\server\\share\\x", "\\\\?\\C:\\x", "C:\\a\\..\\b", "C:\\a:stream",
                    "C:\\a*", "C:\\a\x01b", "C:\\" + "a" * 2000, "C:\\a|b"):
            with self.subTest(path=bad), self.assertRaises(ValueError):
                self.ca("fs-read", {"path": bad})
        with self.assertRaises(ValueError):
            self.ca("fs-list", {"path": "C:\\x", "content": "y"})                  # unknown key for fs-list

    def test_read_limits(self):
        self.assertEqual(self.ca("fs-read", {"path": "C:\\x"})["max_bytes"], A.REMOTE_READ_MAX)
        self.assertEqual(self.ca("fs-read", {"path": "C:\\x", "max_bytes": 10})["max_bytes"], 10)
        for mb in (0, -1, A.REMOTE_READ_MAX + 1, "10", True, 1.5):
            with self.subTest(mb=mb), self.assertRaises(ValueError):
                self.ca("fs-read", {"path": "C:\\x", "max_bytes": mb})

    def test_write(self):
        self.assertEqual(self.ca("fs-write", {"path": "C:\\x.txt", "content": "hi"}),
                         {"path": "C:\\x.txt", "content": "hi", "encoding": "text"})
        b64 = base64.b64encode(b"\x00\x01").decode()
        self.assertEqual(self.ca("fs-write", {"path": "C:\\x.bin", "content": b64, "encoding": "base64"})["encoding"],
                         "base64")
        for bad in ({"path": "C:\\x", "content": 5}, {"path": "C:\\x", "content": "hi", "encoding": "utf-16"},
                    {"path": "C:\\x", "content": "not base64!!", "encoding": "base64"},
                    {"path": "C:\\x", "content": "a" * (A.REMOTE_WRITE_MAX + 1)},
                    {"path": "C:\\x", "content": "hi", "mode": "append"}):
            with self.subTest(bad=str(bad)[:60]), self.assertRaises(ValueError):
                self.ca("fs-write", bad)

    def test_run(self):
        self.assertEqual(self.ca("run", {"command": "Get-Date"}), {"command": "Get-Date", "timeout_s": 60})
        self.assertEqual(self.ca("run", {"command": "Get-Date", "timeout_s": 600})["timeout_s"], 600)
        for bad in ({}, {"command": ""}, {"command": "   "}, {"command": "x" * (A.REMOTE_RUN_MAX + 1)},
                    {"command": "a\x00b"}, {"command": "x", "timeout_s": 0}, {"command": "x", "timeout_s": 601},
                    {"command": "x", "timeout_s": "5"}, {"command": "x", "as_admin": True}, {"command": 5}):
            with self.subTest(bad=str(bad)[:60]), self.assertRaises(ValueError):
                self.ca("run", bad)

    def test_summary_never_has_content(self):
        s = A.remote_summary("fs-write", {"path": "C:\\x.txt", "content": "TOPSECRET", "encoding": "text"})
        self.assertNotIn("TOPSECRET", s)
        self.assertIn("C:\\x.txt", s)
        self.assertEqual(A.remote_summary("review", {"folder": "files", "choice": "keep-mine"}),
                         "review files: keep-mine")


class RemoteUnit(unittest.TestCase):
    def setUp(self):
        S.quiet()
        self.home = S.fresh_dir("remote")
        self.ctx = S.make_ctx(self.home)
        self.clock = S.Clock(time.time())
        self.ctx.chat = C.Chat(self.ctx, self.clock)
        self.ag = A.Agents(self.ctx, self.clock)
        self.ctx.agents = self.ag
        S.write_devices(self.ctx, {S.DEV1: "home-pc", S.DEV2: "laptop"})

    def tearDown(self):
        S.remove_dir(self.home)

    def test_default_on_and_handed_out(self):
        self.assertEqual(self.ag.remote_settings(), {"enabled": True, "pcs": {}})
        aid = self.ag.queue("home-pc", "fs-list", {"path": "C:\\Users"}, by="Claude in the app")
        reply = self.ag.ingest(S.report(S.DEV1))
        self.assertTrue(reply["remote_access"])
        self.assertEqual(reply["actions"], [{"id": aid, "action": "fs-list", "args": {"path": "C:\\Users"}}])
        log = self.ag.remote_log()
        self.assertEqual((log[0]["event"], log[0]["by"], log[0]["pc"]), ("queued", "Claude in the app", "home-pc"))

    def test_switch_all_off(self):
        self.ag.set_remote(enabled=False, by="owner (app)")
        for act, args in (("fs-read", {"path": "C:\\x"}), ("run", {"command": "Get-Date"}),
                          ("fs-delete", {"path": "C:\\x"})):
            with self.subTest(act=act), self.assertRaises(PermissionError):
                self.ag.queue(S.DEV1, act, args, by="Claude in the app")
        self.assertFalse(self.ag.ingest(S.report(S.DEV1))["remote_access"])        # the PC refuses by itself too
        self.ag.queue(S.DEV1, "ping")                                              # normal actions still work
        self.assertEqual(self.ag.remote_log()[0]["event"], "refused")
        self.assertEqual(self.ag.remote_log(500)[-1]["event"], "setting")
        self.ag.set_remote(enabled=True)
        self.ag.queue(S.DEV1, "fs-list", {"path": "C:\\x"})

    def test_switch_one_pc(self):
        self.ag.set_remote(device="laptop", pc_enabled=False)
        with self.assertRaises(PermissionError):
            self.ag.queue(S.DEV2, "run", {"command": "Get-Date"})
        self.ag.queue(S.DEV1, "run", {"command": "Get-Date"})
        self.assertFalse(self.ag.ingest(S.report(S.DEV2, "laptop"))["remote_access"])
        self.assertTrue(self.ag.ingest(S.report(S.DEV1))["remote_access"])
        ag2 = A.Agents(self.ctx, self.clock)                                       # survives a restart
        self.assertEqual(ag2.remote_settings()["pcs"], {S.DEV2: False})
        with self.assertRaises(KeyError):
            self.ag.set_remote(device="nobody", pc_enabled=False)

    def test_review_needs_no_remote_switch_but_is_logged(self):
        self.ag.set_remote(enabled=False)
        aid = self.ag.queue(S.DEV1, "review", {"folder": "files", "choice": "keep-mine"}, by="owner (app)")
        self.ag.ingest(S.report(S.DEV1))
        self.ag.record_result({"device_id": S.DEV1, "id": aid, "ok": True, "output": "sent this PC's changes"})
        ev = [(r["event"], r.get("action")) for r in self.ag.remote_log()]
        self.assertIn(("result", "review"), ev)

    def test_results_logged_and_read_kept_whole(self):
        text = "line1\npassword=hunter2hunter2\nline3"
        aid = self.ag.queue(S.DEV1, "fs-read", {"path": "C:\\notes.txt"})
        self.ag.ingest(S.report(S.DEV1))
        self.ag.record_result({"device_id": S.DEV1, "id": aid, "ok": True, "output": text})
        res = self.ag.wait_result(aid, 1)
        self.assertEqual(res["output"].count("\n"), 2)                              # no line dropped for a file
        r = self.ag.remote_log()[0]
        self.assertEqual((r["event"], r["ok"]), ("result", True))
        self.assertNotIn("hunter2", r["result"])                                    # the log has no file content
        aid = self.ag.queue(S.DEV1, "run", {"command": "Get-Date"})
        self.ag.ingest(S.report(S.DEV1))
        self.ag.record_result({"device_id": S.DEV1, "id": aid, "ok": False, "output": "refused: trading"})
        self.assertFalse(self.ag.remote_log()[0]["ok"])

    def test_review_card_has_buttons(self):
        import json
        p = S.write_devices(self.ctx, {S.DEV1: "home-pc", S.DEV2: "laptop"})
        d = json.loads(p.read_text(encoding="utf-8"))
        d["devices"][S.DEV1]["review"] = {"files": "pending"}
        p.write_text(json.dumps(d), encoding="utf-8")
        import os
        os.utime(p, ns=(time.time_ns(), time.time_ns() + 11))
        rep = S.report(S.DEV1)
        rep["folders"] = [{"id": "files", "label": "Files", "receive_only": True, "receive_only_changes": 1,
                           "state": "idle", "need_files": 0}]
        rep["review"] = [{"id": "files", "label": "Files", "changes": 1,
                          "files": [{"name": "notes/a.txt", "deleted": False}]}]
        self.ag.ingest(rep)
        cards = [c for c in self.ag.needs_you() if c["kind"] == "receive-only-review"]
        self.assertEqual(len(cards), 1)
        self.assertIn("notes/a.txt", cards[0]["text"])
        acts = cards[0]["actions"]
        self.assertEqual([a["label"] for a in acts], ["Let the server's copy win", "Keep this PC's files"])
        self.assertEqual([a["body"] for a in acts], [{"device": S.DEV1, "folder": "files", "choice": "server-wins"},
                                                     {"device": S.DEV1, "folder": "files", "choice": "keep-mine"}])
        self.assertTrue(all(a["url"] == "/api/remote/review" and a["confirm"] for a in acts))


class _FakeAssistant:
    def __init__(self):
        self.running = set()

    def is_running(self, sid):
        return sid in self.running


class RemoteRoutes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        S.quiet()
        cls.home = S.fresh_dir("remote-routes")
        cls.th = TestHub(cls.home, PORT_REMOTE, st=FakeST(), modules=["hub.agents", "hub.chat", "hub.doctor"],
                         conf={"doctor": {"check_every_s": 3600}}).start()
        S.write_devices(cls.th.ctx, {S.DEV1: "home-pc", S.DEV2: "laptop"})
        cls.asst = _FakeAssistant()
        cls.th.ctx.assistant = cls.asst

    @classmethod
    def tearDownClass(cls):
        cls.th.stop()
        S.remove_dir(cls.home)

    def setUp(self):
        self.th.ctx.agents.set_remote(enabled=True)
        for d in (S.DEV1, S.DEV2):
            self.th.ctx.agents.set_remote(device=d, pc_enabled=True)
        self.asst.running.clear()

    def _fake_agent(self, stop, answer):
        def loop():
            while not stop.is_set():
                _s, rep = http_json("POST", self.th.url + "/api/agent/report", S.report(S.DEV1))
                for a in (rep or {}).get("actions") or []:
                    ok, out = answer(a)
                    http_json("POST", self.th.url + "/api/agent/result",
                              {"device_id": S.DEV1, "id": a["id"], "ok": ok, "output": out})
                stop.wait(0.1)
        t = threading.Thread(target=loop, daemon=True)
        t.start()
        return t

    def test_tool_for_owner_claudes_not_unattended_runs(self):
        # 2026-12-15: any Claude on asus may (owner: "seamless"); the doctor and the upgrade check may not
        body = {"device": "home-pc", "action": "fs-list", "args": {"path": "C:\\Users"}, "wait_s": 0}
        st, b = self.th.post("/api/tool/agent", body)                               # no session header: allowed
        self.assertEqual(st, 200)
        st, b = self.th.post("/api/tool/agent", body, headers={"X-HomeCloud-Upgrade": "1"})
        self.assertEqual(st, 403)                                                   # the upgrade check, never
        self.asst.running.add("s-1")
        st, b = self.th.post("/api/tool/agent", body, headers={"X-HomeCloud-Assistant": "s-1",
                                                                "X-HomeCloud-Run": "r-20261214-120000-abcd"})
        self.assertEqual(st, 403)                                                   # the doctor, never
        st, b = self.th.post("/api/tool/agent", body, headers={"X-HomeCloud-Assistant": "s-1"})
        self.assertEqual(st, 200)
        self.assertTrue(b["pending"])
        st, b = self.th.post("/api/tool/agent", dict(body, args={"path": "relative"}),
                             headers={"X-HomeCloud-Assistant": "s-1"})
        self.assertEqual(st, 400)
        self.assertIn("absolute", b["error"])
        st, b = self.th.post("/api/tool/agent", {"device": "home-pc", "action": "ping", "wait_s": 0})
        self.assertEqual(st, 200)                                                   # normal actions unchanged

    def test_tool_refused_when_switched_off_and_round_trip(self):
        self.asst.running.add("s-2")
        h = {"X-HomeCloud-Assistant": "s-2"}
        self.th.post("/api/remote/settings", {"device": "home-pc", "enabled": False})
        st, b = self.th.post("/api/tool/agent", {"device": "home-pc", "action": "run",
                                                 "args": {"command": "Get-Date"}, "wait_s": 0}, headers=h)
        self.assertEqual(st, 403)
        self.assertIn("switched off", b["error"])
        self.th.post("/api/remote/settings", {"device": "home-pc", "enabled": True})
        stop = threading.Event()
        t = self._fake_agent(stop, lambda a: (True, "exit code 0\n--- output ---\nhello"))
        try:
            st, b = self.th.post("/api/tool/agent", {"device": "home-pc", "action": "run",
                                                     "args": {"command": "Get-Date"}, "wait_s": 10}, headers=h)
            self.assertEqual(st, 200)
            self.assertTrue(b["ok"])
            self.assertIn("hello", b["output"])
            st, r = self.th.get("/api/tool/agent/result?id=" + b["id"])
            self.assertEqual((st, r["ok"]), (200, True))
        finally:
            stop.set()
            t.join(5)
        st, r = self.th.get("/api/tool/agent/result?id=a-000000000000")
        self.assertEqual(st, 404)
        st, g = self.th.get("/api/remote")
        evs = [(x["event"], x.get("by")) for x in g["log"]]
        self.assertIn(("result", "Claude in the app"), evs)
        self.assertIn(("refused", "Claude in the app"), evs)

    def test_settings_routes(self):
        st, g = self.th.get("/api/remote")
        self.assertEqual(st, 200)
        self.assertTrue(g["enabled"])
        self.assertEqual({p["device_id"] for p in g["pcs"]}, {S.DEV1, S.DEV2})
        st, g = self.th.post("/api/remote/settings", {"enabled": False})
        self.assertEqual((st, g["enabled"]), (200, False))
        st, g = self.th.post("/api/remote/settings", {"device": "laptop", "enabled": False})
        self.assertEqual([p["enabled"] for p in g["pcs"] if p["device_id"] == S.DEV2], [False])
        st, g = self.th.post("/api/remote/settings", {"enabled": "yes"})
        self.assertEqual(st, 400)
        st, g = self.th.post("/api/remote/settings", {"device": "nobody", "enabled": True})
        self.assertEqual(st, 404)
        st, _g = http_json("POST", self.th.url + "/api/remote/settings", {"enabled": True}, headers={"X-HUB": None})
        self.assertEqual(st, 403)                                                   # POST needs X-HUB: 1

    def test_review_route(self):
        st, b = self.th.post("/api/remote/review", {"device": "home-pc", "folder": "files", "choice": "both"})
        self.assertEqual(st, 400)
        st, b = self.th.post("/api/remote/review", {"device": "nobody", "folder": "files", "choice": "keep-mine"})
        self.assertEqual(st, 404)
        stop = threading.Event()
        seen = []

        def answer(a):
            seen.append((a["action"], a["args"]))
            return True, "the server's copy won: 1 change undone"
        t = self._fake_agent(stop, answer)
        try:
            st, b = self.th.post("/api/remote/review", {"device": "home-pc", "folder": "files",
                                                        "choice": "server-wins"})
            self.assertEqual(st, 200)
            self.assertIn("server's copy", b["text"])
        finally:
            stop.set()
            t.join(5)
        self.assertEqual(seen, [("review", {"folder": "files", "choice": "server-wins"})])
        st, g = self.th.get("/api/remote")
        self.assertTrue(any(x.get("action") == "review" and x.get("by") == "owner (app)" for x in g["log"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
