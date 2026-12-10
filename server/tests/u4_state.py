"""U4: atomic state files, JSON lines, the promote journal, alarms and log masking."""
from __future__ import annotations

import json
import logging
import threading
import time
import unittest

from u4_support import fresh_dir, remove_dir

from hub import alarms as hubalarms
from hub import log as hublog
from hub import state


class Atomic(unittest.TestCase):
    def setUp(self):
        self.d = fresh_dir("state")

    def tearDown(self):
        remove_dir(self.d)

    def test_write_json(self):
        p = self.d / "sub" / "a.json"
        state.write_json_atomic(p, {"x": "é", "n": [1, 2]})
        data = p.read_bytes()
        self.assertFalse(data.startswith(b"\xef\xbb\xbf"))
        self.assertTrue(data.endswith(b"\n"))
        self.assertNotIn(b"\r", data)
        self.assertEqual(json.loads(data.decode("utf-8")), {"x": "é", "n": [1, 2]})
        self.assertEqual(list(p.parent.glob("*.hubtmp")), [])
        state.write_text_atomic(self.d / "t.txt", "a\r\nb\n")
        self.assertEqual((self.d / "t.txt").read_bytes(), b"a\nb\n")

    def test_replace_retries_while_target_is_open(self):
        p = self.d / "held.json"
        state.write_json_atomic(p, {"v": 1})
        f = open(p, "rb")                                       # no FILE_SHARE_DELETE: replace fails meanwhile
        threading.Timer(0.6, f.close).start()
        t0 = time.monotonic()
        state.write_json_atomic(p, {"v": 2}, retry_s=10)
        self.assertGreaterEqual(time.monotonic() - t0, 0.4)
        self.assertEqual(state.read_json(p), {"v": 2})
        self.assertEqual(list(self.d.glob("*.hubtmp")), [])

    def test_replace_gives_up(self):
        p = self.d / "held2.json"
        state.write_json_atomic(p, {"v": 1})
        with open(p, "rb"):
            with self.assertRaises(PermissionError):
                state.write_json_atomic(p, {"v": 2}, retry_s=0.3)
        self.assertEqual(state.read_json(p), {"v": 1})
        self.assertEqual(list(self.d.glob("*.hubtmp")), [])

    def test_read_json(self):
        self.assertEqual(state.read_json(self.d / "missing.json", default={"d": 1}), {"d": 1})
        (self.d / "empty.json").write_bytes(b"  \n")
        self.assertIsNone(state.read_json(self.d / "empty.json"))
        (self.d / "bad.json").write_bytes(b"{oops")
        self.assertEqual(state.read_json(self.d / "bad.json", default=[]), [])
        (self.d / "bom.json").write_bytes(b"\xef\xbb\xbf{\"a\": 1}")
        self.assertEqual(state.read_json(self.d / "bom.json"), {"a": 1})

    def test_update_json_threads(self):
        p = self.d / "counter.json"

        def inc():
            for _ in range(40):
                state.update_json(p, lambda o: {"n": o["n"] + 1}, default={"n": 0})
        ts = [threading.Thread(target=inc) for _ in range(6)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(state.read_json(p), {"n": 240})

        def mutate(o):
            o["m"] = 1
        self.assertEqual(state.update_json(p, mutate), {"n": 240, "m": 1})

    def test_jsonl_and_tail(self):
        p = self.d / "log.jsonl"
        for i in range(5):
            state.append_jsonl(p, {"i": i})
        with open(p, "ab") as f:
            f.write(b"garbage\n")
        state.append_jsonl(p, {"i": 5})
        self.assertEqual([r["i"] for r in state.read_jsonl(p)], [0, 1, 2, 3, 4, 5])
        self.assertEqual([r["i"] for r in state.read_jsonl(p, limit=2)], [4, 5])
        self.assertEqual(state.read_jsonl(self.d / "none.jsonl"), [])
        big = self.d / "big.txt"
        big.write_bytes(b"".join(b"line %d\n" % i for i in range(20000)))
        self.assertEqual(state.tail_lines(big, 3), ["line 19997", "line 19998", "line 19999"])
        self.assertEqual(state.tail_lines(big, 2, max_bytes=100)[-1], "line 19999")

    def test_journal(self):
        root = self.d / "st"
        state.journal_begin(root, "dep-1", {"app": "x"})
        time.sleep(0.01)
        state.journal_begin(root, "dep-2")
        rec = state.journal_update(root, "dep-1", state="swapped", step=3)
        self.assertEqual((rec["state"], rec["step"], rec["app"]), ("swapped", 3, "x"))
        self.assertEqual(state.journal_get(root, "dep-1")["state"], "swapped")
        self.assertEqual([r["id"] for r in state.journal_pending(root)], ["dep-1", "dep-2"])
        (root / "journal" / "dep-3.json").write_bytes(b"{garbled")
        self.assertEqual(state.journal_pending(root)[-1]["state"], "garbled")
        state.journal_done(root, "dep-1")
        state.journal_done(root, "dep-1")
        self.assertIsNone(state.journal_get(root, "dep-1"))
        with self.assertRaises(FileNotFoundError):
            state.journal_update(root, "dep-1", state="x")
        for bad in ("", "..", "a/b", "a\\b", "c:x"):
            with self.assertRaises(ValueError):
                state.journal_begin(root, bad)

    def test_state_object(self):
        s = state.State(self.d / "st")
        s.write_json_atomic("apps/x.json", {"a": 1})
        self.assertEqual(s.read_json("apps/x.json"), {"a": 1})
        self.assertEqual(s.path("apps/x.json"), self.d / "st" / "apps" / "x.json")
        abs_p = self.d / "elsewhere.json"
        s.write_json_atomic(abs_p, [1])
        self.assertEqual(state.read_json(abs_p), [1])
        s.append_jsonl("d.jsonl", {"k": 1})
        self.assertEqual(s.read_jsonl("d.jsonl"), [{"k": 1}])
        s.journal_begin("j1")
        self.assertEqual(len(s.journal_pending()), 1)


class AlarmTests(unittest.TestCase):
    def setUp(self):
        self.d = fresh_dir("alarms")

    def tearDown(self):
        remove_dir(self.d)

    def test_lifecycle_and_persistence(self):
        f = self.d / "alarms.json"
        a = hubalarms.Alarms(f)
        events = []
        a.subscribe(lambda ev, al: events.append((ev, al["key"])))
        a.raise_("b-amber", "amber", "one")
        time.sleep(0.01)
        a.raise_("a-red", "red", "two")
        first = a.get("b-amber")["since"]
        a.raise_("b-amber", "amber", "one")                 # unchanged: no event
        a.raise_("b-amber", "red", "worse")                 # changed: keeps since
        self.assertEqual(a.get("b-amber")["since"], first)
        self.assertEqual([x["key"] for x in a.list()], ["b-amber", "a-red"])       # both red, oldest first
        self.assertEqual(a.count("red"), 2)
        self.assertEqual(events, [("raised", "b-amber"), ("raised", "a-red"), ("changed", "b-amber")])
        b = hubalarms.Alarms(f)
        self.assertEqual([x["key"] for x in b.list()], ["b-amber", "a-red"])
        self.assertEqual(hubalarms.read_file(f), b.list())
        self.assertTrue(a.clear("a-red"))
        self.assertFalse(a.clear("a-red"))
        self.assertEqual(events[-1], ("cleared", "a-red"))
        a.raise_("app-down-x", "amber", "x")
        a.raise_("app-down-y", "amber", "y")
        self.assertEqual(a.clear_prefix("app-down-"), 2)
        with self.assertRaises(ValueError):
            a.raise_("k", "green", "no")
        self.assertEqual(hubalarms.Alarms(None).list(), [])

    def test_subscriber_errors_are_contained(self):
        a = hubalarms.Alarms(None)
        a.subscribe(lambda ev, al: 1 / 0)
        a.raise_("k", "red", "t")
        self.assertEqual(a.count(), 1)


class LogTests(unittest.TestCase):
    def setUp(self):
        self.d = fresh_dir("log")

    def tearDown(self):
        remove_dir(self.d)

    def test_mask(self):
        hublog.add_secret("SuperSecretKey123")
        self.assertEqual(hublog.mask("key SuperSecretKey123 here"), "key *** here")
        self.assertEqual(hublog.mask("apikey=abc123"), "apikey=***")
        self.assertEqual(hublog.mask('{"password": "hunter22"}'), '{"password": "***"}')
        self.assertEqual(hublog.mask("X-API-Key: abcdef"), "X-API-Key: ***")
        self.assertEqual(hublog.mask("Authorization: Bearer abc.def.ghi"), "Authorization: ***")
        self.assertIn("Bearer ***", hublog.mask("sent Bearer abcdefghijkl to x"))
        self.assertEqual(hublog.mask("the secret santa list"), "the secret santa list")
        self.assertEqual(hublog.mask("tokens are rebuilt"), "tokens are rebuilt")
        hublog.add_secret("abc")                              # too short to be a secret: ignored
        self.assertEqual(hublog.mask("abc"), "abc")

    def test_file_logging_masks(self):
        lf = self.d / "logs" / "hub.log"
        logger = hublog.setup(lf)
        hublog.add_secret("ZZtopSecretValue")
        logging.getLogger("hub.test").info("calling with %s and token=%s", "ZZtopSecretValue", "t0k3n")
        try:
            raise ValueError("password=oops")
        except ValueError:
            logging.getLogger("hub.test").exception("failed")
        for h in logger.handlers:
            h.flush()
        text = lf.read_text(encoding="utf-8")
        self.assertIn("calling with *** and token=***", text)
        self.assertNotIn("ZZtopSecretValue", text)
        self.assertNotIn("oops", text)
        self.assertEqual(hublog.tail(lf, 1)[0][-20:], text.splitlines()[-1][-20:])


if __name__ == "__main__":
    unittest.main()
