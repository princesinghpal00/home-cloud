"""U11: the chat (hub\\chat.py): post/since/answer/open_questions, persistence, notifications, routes."""
from __future__ import annotations

import json
import time
import unittest
from pathlib import Path
from unittest import mock

import u11_support as S

from hub import chat as C
from hub.testkit import FakeST, TestHub, http_json


class ChatUnit(unittest.TestCase):
    def setUp(self):
        S.quiet()
        self.home = S.fresh_dir("chat")
        self.ctx = S.make_ctx(self.home)
        self.clock = S.Clock(time.time())
        self.chat = C.Chat(self.ctx, self.clock)

    def tearDown(self):
        S.remove_dir(self.home)

    def test_post_validation(self):
        with self.assertRaises(ValueError):
            self.chat.post("mallory", "info", "x")
        with self.assertRaises(ValueError):
            self.chat.post("hub", "shout", "x")
        with self.assertRaises(ValueError):
            self.chat.post("hub", "info", "   \r\n ")
        with self.assertRaises(ValueError):
            self.chat.post("hub", "info", "x", choices=["a"])            # only questions have choices
        with self.assertRaises(ValueError):
            self.chat.post("hub", "info", "x", reply_to="../etc")
        m = self.chat.post("hub", "info", "line1\r\nline2\x00\x07 end\t")
        self.assertEqual(m["text"], "line1\nline2 end")
        self.assertEqual((m["from"], m["kind"], m["seq"], m["answered"], m["reply_to"], m["choices"]),
                         ("hub", "info", 1, False, None, []))
        self.assertRegex(m["id"], r"^m-[0-9a-f]{12}$")
        long = self.chat.post("owner", "info", "y" * 5000)
        self.assertEqual(len(long["text"]), C.TEXT_MAX)

    def test_secrets_masked_but_owner_text_kept(self):
        m = self.chat.post("claude", "info", "found apikey=abcdef1234567 and token: qwertyuiop99 in the log")
        self.assertNotIn("abcdef1234567", m["text"])
        self.assertNotIn("qwertyuiop99", m["text"])
        o = self.chat.post("owner", "info", "my password is in the box")
        self.assertEqual(o["text"], "my password is in the box")

    def test_since_open_questions_answer(self):
        a = self.chat.post("hub", "working", "Found a problem: x. Claude is looking into it.")
        q = self.chat.post("claude", "question", "Restart sync on home-pc?", choices=["Yes", "No", "Yes", ""])
        self.assertEqual(q["choices"], ["Yes", "No"])                     # de-duplicated, empties dropped
        q2 = self.chat.post("hub", "question", "Which copy should win?")    # free-text question
        self.assertEqual(self.chat.open_questions(), 2)
        self.assertEqual([m["seq"] for m in self.chat.since(0)], [1, 2, 3])
        self.assertEqual([m["id"] for m in self.chat.since(a["seq"])], [q["id"], q2["id"]])
        self.assertEqual(self.chat.since(3), [])
        self.assertEqual(self.chat.since("garbage")[0]["seq"], 1)
        with self.assertRaises(KeyError):
            self.chat.answer("m-000000000000", choice="Yes")
        with self.assertRaises(KeyError):
            self.chat.answer(a["id"], choice="Yes")                         # not a question
        with self.assertRaises(ValueError):
            self.chat.answer(q["id"], choice="Maybe")
        with self.assertRaises(ValueError):
            self.chat.answer(q["id"])
        res = self.chat.answer(q["id"], choice="Yes")
        self.assertTrue(res["question"]["answered"])
        self.assertEqual((res["answer"]["from"], res["answer"]["kind"], res["answer"]["text"],
                          res["answer"]["reply_to"]), ("owner", "answer", "Yes", q["id"]))
        with self.assertRaises(RuntimeError):
            self.chat.answer(q["id"], choice="No")
        self.assertEqual(self.chat.open_questions(), 1)
        res2 = self.chat.answer(q2["id"], text="  the laptop one  ")
        self.assertEqual(res2["answer"]["text"], "the laptop one")
        self.assertEqual(self.chat.open_questions(), 0)
        msgs = self.chat.since(0)
        self.assertEqual(msgs[-1]["seq"], 5)
        self.assertTrue([m for m in msgs if m["id"] == q["id"]][0]["answered"])

    def test_persistence_across_restart(self):
        q = self.chat.post("claude", "question", "OK?", choices=["Yes", "No"], issue="agent-x", run_id="r-1")
        self.chat.post("hub", "info", "hello")
        self.chat.answer(q["id"], choice="No")
        q2 = self.chat.post("claude", "question", "Still there?", choices=["Yes"])
        raw = Path(self.ctx.paths.state, "chat.jsonl").read_bytes()
        self.assertNotIn(b"\r\n", raw)
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        c2 = C.Chat(self.ctx, self.clock)
        self.assertEqual(c2.last_seq(), 4)                  # question, info, answer, question
        self.assertEqual(c2.open_questions(), 1)
        self.assertTrue(c2.get(q["id"])["answered"])
        self.assertEqual(c2.get(q["id"])["issue"], "agent-x")
        self.assertFalse(c2.get(q2["id"])["answered"])
        m = c2.post("hub", "info", "after restart")
        self.assertEqual(m["seq"], 5)
        # a garbled line is skipped, not fatal
        with open(Path(self.ctx.paths.state, "chat.jsonl"), "a", encoding="utf-8") as f:
            f.write("{not json\n")
        self.assertEqual(C.Chat(self.ctx, self.clock).last_seq(), 5)

    def test_compaction_keeps_open_questions(self):
        q = self.chat.post("claude", "question", "Keep me?", choices=["Yes"])
        with mock.patch.object(C, "KEEP", 20), mock.patch.object(C, "COMPACT_BYTES", 4000):
            for i in range(200):
                self.chat.post("hub", "info", f"message {i} " + "x" * 50)
            size = Path(self.ctx.paths.state, "chat.jsonl").stat().st_size
            self.assertLess(size, 8000)
            c2 = C.Chat(self.ctx, self.clock)
            self.assertEqual(c2.open_questions(), 1)
            self.assertIsNotNone(c2.get(q["id"]))
            self.assertEqual(c2.last_seq(), 201)

    def test_notifications(self):
        q = self.chat.post("hub", "question", "Allow RT auto-deploy?", choices=["Yes", "No"])
        old = self.chat.post("claude", "error", "Could not fix it: " + "z" * 400)
        n = self.chat.notifications()
        self.assertEqual([x["id"] for x in n], [q["id"], old["id"]])
        self.assertEqual(n[0]["title"], "Home Cloud needs you")
        self.assertEqual(n[1]["title"], "Home Cloud")
        self.assertLessEqual(len(n[1]["text"]), C.NOTIFY_TEXT_MAX)
        # review 2026-12-10 (security-2): asus's MagicDNS name unless hub.public_url is set
        self.assertEqual(n[0]["url"], "http://asus.taila43958.ts.net:8790/#chat")
        self.clock.advance(C.NOTIFY_RECENT_S + 1)
        self.assertEqual([x["id"] for x in self.chat.notifications()], [q["id"]])   # old fixed/error drop out
        self.assertTrue(self.chat.resolve_question(q["id"], "the item went away"))
        self.assertEqual(self.chat.notifications(), [])
        self.assertFalse(self.chat.resolve_question(q["id"]))


class ChatRoutes(unittest.TestCase):
    """Chat routes without the doctor module (started=false, why says so)."""

    @classmethod
    def setUpClass(cls):
        S.quiet()
        cls.home = S.fresh_dir("chat-routes")
        cls.th = TestHub(cls.home, S.PORT_CHAT, st=FakeST(), modules=["hub.chat"]).start()

    @classmethod
    def tearDownClass(cls):
        cls.th.stop()
        S.remove_dir(cls.home)

    def test_get_send_answer(self):
        st, body = self.th.get("/api/chat?since=0")
        self.assertEqual(st, 200)
        self.assertEqual(set(body), {"messages", "open_questions", "last_seq", "doctor"})
        self.assertEqual(body["doctor"], {"running": False, "issue": "", "since": 0})
        base = body["last_seq"]
        st, body = self.th.post("/api/chat/send", {"text": "why is home-pc red?"})
        self.assertEqual(st, 200)
        self.assertEqual((body["ok"], body["seq"], body["started"]), (True, base + 1, False))
        self.assertIn("not installed", body["why"])
        st, body = self.th.get(f"/api/chat?since={base}")
        m = body["messages"][0]
        self.assertEqual((m["from"], m["kind"], m["text"]), ("owner", "info", "why is home-pc red?"))
        self.assertEqual(set(m), {"seq", "id", "at", "from", "kind", "text", "choices", "answered", "reply_to"})
        # validation
        self.assertEqual(self.th.post("/api/chat/send", {"text": "x" * 4001})[0], 413)
        self.assertEqual(self.th.post("/api/chat/send", {"text": ""})[0], 400)
        self.assertEqual(self.th.post("/api/chat/send", {"txt": "hi"})[0], 400)
        self.assertEqual(self.th.post("/api/chat/send", {"text": 5})[0], 400)
        # questions and answers
        q = self.th.ctx.chat.post("hub", "question", "Ignore the unknown device?", choices=["Ignore", "Keep"])
        st, body = self.th.get(f"/api/chat?since={base}")
        self.assertEqual(body["open_questions"], 1)
        self.assertEqual(self.th.post("/api/chat/answer", {"id": "m-123456789abc", "choice": "Ignore"})[0], 404)
        self.assertEqual(self.th.post("/api/chat/answer", {"id": q["id"], "choice": "Nope"})[0], 400)
        self.assertEqual(self.th.post("/api/chat/answer", {"choice": "Ignore"})[0], 400)
        seen = []
        self.th.ctx.chat.subscribe(seen.append)
        st, body = self.th.post("/api/chat/answer", {"id": q["id"], "choice": "Ignore"})
        self.assertEqual((st, body["ok"], body["started"], body["why"]), (200, True, False, "the hub acts on this answer"))
        # the module that asked sees the answer through subscribe()
        self.assertEqual([(m["kind"], m["text"], m["reply_to"]) for m in seen], [("answer", "Ignore", q["id"])])
        self.assertEqual(self.th.post("/api/chat/answer", {"id": q["id"], "choice": "Keep"})[0], 409)
        st, body = self.th.get("/api/chat?since=0")
        self.assertEqual(body["open_questions"], 0)
        # POST without X-HUB is refused by the web layer
        st, _b = http_json("POST", self.th.url + "/api/chat/send", {"text": "hi"}, headers={"X-HUB": None})
        self.assertEqual(st, 403)


if __name__ == "__main__":
    unittest.main()
