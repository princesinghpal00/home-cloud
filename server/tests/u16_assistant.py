"""U16: the owner's Claude inside Home Cloud (hub\\assistant.py, v2 H16.2).

Parser tests use the real stream of the one smoke call (tests\\u16_fakes\\real_smoke_stream.jsonl); the hub tests run
an in-process test hub on 127.0.0.1:19360 with the fake claude (tests\\u16_fakes\\fake_claude.py).
"""
from __future__ import annotations

import json
import os
import sys
import time
import unittest
from pathlib import Path

import u16_support as S

from hub import assistant as A
from hub import testkit
from hub.web import HttpError

S.quiet()


# ---- the stream parser --------------------------------------------------------------------------------------------

class ParserTest(unittest.TestCase):
    def feed_all(self, lines, clock=None):
        p = A.StreamParser(clock=clock or time.monotonic)
        evs = []
        for ln in lines:
            evs += p.feed_line(ln)
        evs += p.flush()
        return p, evs

    def test_real_smoke_stream(self):
        lines = S.REAL_STREAM.read_text(encoding="utf-8").splitlines()
        p, evs = self.feed_all(lines)
        kinds = [e["type"] for e in evs]
        self.assertEqual(kinds, ["status", "text", "status", "result"])
        self.assertEqual(evs[0]["text"], "started")
        self.assertTrue(evs[0]["model"].startswith("claude-haiku"))
        self.assertEqual(evs[1]["text"], "pong")                      # once: the assistant event is not repeated
        self.assertEqual(evs[2]["limit"], "allowed_warning")          # the real rate_limit_event of that call
        self.assertIn("usage limit is close", evs[2]["text"])
        r = evs[3]
        self.assertTrue(r["ok"])
        self.assertEqual(r["text"], "pong")
        self.assertEqual(r["turns"], 1)
        self.assertGreater(r["cost_usd"], 0)
        self.assertIn("output_tokens", r["usage"])
        self.assertEqual(r["denials"], 0)
        fin = p.final()
        self.assertTrue(fin["saw_result"])
        self.assertEqual(fin["session_id"], "70be1fbf-9132-4414-bda2-756ea8c0582d")

    def _fake_lines(self, prompt, extra_args=()):
        import subprocess
        d = S.fresh_dir("parser")
        try:
            env = dict(os.environ, U16_FAKE_DIR=str(d))
            r = subprocess.run([sys.executable, str(S.FAKE_CLAUDE),
                                "-p", "--session-id", "11111111-2222-4333-8444-555555555555", *extra_args],
                               input=prompt.encode("utf-8"), capture_output=True, cwd=str(d), timeout=60,
                               creationflags=0x08000000)
            return r.stdout.decode("utf-8").splitlines(), r.returncode
        finally:
            S.remove_dir(d)

    def test_tool_use_and_result(self):
        lines, rc = self._fake_lines("please TOOL now")
        self.assertEqual(rc, 0)
        p, evs = self.feed_all(lines)
        tools = [e for e in evs if e["type"] == "tool"]
        self.assertEqual(len(tools), 1)
        self.assertEqual(tools[0]["name"], "Read")
        self.assertEqual(tools[0]["summary"], r"Read C:\Users\princ\Cloud\files\notes.md")
        res = [e for e in evs if e["type"] == "tool_result"]
        self.assertEqual(len(res), 1)
        self.assertTrue(res[0]["ok"])
        self.assertEqual(res[0]["id"], tools[0]["id"])
        self.assertIn("line one", res[0]["text"])
        self.assertIn("(7 lines)", res[0]["text"])                  # shortened to 6 lines + a count
        self.assertNotIn("line seven", res[0]["text"])
        text = "".join(e["text"] for e in evs if e["type"] == "text")
        self.assertTrue(text.startswith("Let me look."))
        self.assertEqual(text.count("Let me look."), 1)
        self.assertEqual(evs[-1]["type"], "result")
        self.assertEqual(evs[-1]["turns"], 2)

    def test_helper_events_left_out_and_thinking_status(self):
        lines, _ = self._fake_lines("HELPER and THINK")
        p, evs = self.feed_all(lines)
        text = "".join(e["text"] for e in evs if e["type"] == "text")
        self.assertNotIn("HELPER TEXT MUST NOT SHOW", text)
        self.assertIn({"type": "status", "text": "thinking"}, evs)
        tool = [e for e in evs if e["type"] == "tool"][0]
        self.assertEqual(tool["summary"], "Started a helper: look around")

    def test_garbage_lines_ignored_and_secrets_masked(self):
        lines, _ = self._fake_lines("GARBAGE SECRET")
        p, evs = self.feed_all(lines)
        self.assertTrue(p.noise and "not json" in p.noise[-1])
        alltext = json.dumps(evs)
        self.assertNotIn("0123456789abcdef0123456789abcdef-0123456789abcdef0123456789abcdef", alltext)
        self.assertNotIn("sk-ant-api03-AAAA", alltext)
        self.assertIn("[hidden]", "".join(e.get("text", "") for e in evs if e["type"] == "text"))
        self.assertIn("[hidden]", evs[-1]["text"])

    def test_deltas_are_joined(self):
        lines, _ = self._fake_lines("LONGTEXT")
        clock = [0.0]
        p, evs = self.feed_all(lines, clock=lambda: clock[0])            # time stands still: size decides
        texts = [e["text"] for e in evs if e["type"] == "text"]
        joined = "".join(texts)
        self.assertIn("word399", joined)
        self.assertLess(len(texts), len(joined) // 3 // 10)            # far fewer events than 3-char deltas
        self.assertTrue(all(len(t) <= A.FLUSH_CHARS + 3 for t in texts))

    def test_limit_failure(self):
        lines, rc = self._fake_lines("LIMIT")
        self.assertEqual(rc, 1)
        p, evs = self.feed_all(lines)
        st = [e for e in evs if e["type"] == "status" and "limit" in e]
        self.assertEqual(len(st), 1)
        self.assertIn("5-hour usage limit is reached", st[0]["text"])
        self.assertFalse(evs[-1]["ok"])
        self.assertIn("usage limit", evs[-1]["text"])

    def test_no_result_final_uses_written_text(self):
        p = A.StreamParser()
        p.feed_line('{"type":"assistant","message":{"id":"m1","content":[{"type":"text","text":"half an answer"}]}}')
        p.feed_line(b"\xff\xfe not json")
        fin = p.final()
        self.assertFalse(fin["saw_result"])
        self.assertFalse(fin["ok"])
        self.assertEqual(fin["text"], "half an answer")

    def test_error_tool_result(self):
        p = A.StreamParser()
        evs = p.feed({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t1", "is_error": True,
             "content": [{"type": "text", "text": "Permission denied"}]}]}})
        self.assertEqual(evs, [{"type": "tool_result", "id": "t1", "ok": False, "text": "Permission denied"}])


# ---- helpers ------------------------------------------------------------------------------------------------------

class HelpersTest(unittest.TestCase):
    def test_build_command_first_turn(self):
        cmd = A.build_command(["claude.exe"], session_id="s1", resume=False, model="opus", effort="high",
                              permission_mode="auto", add_dirs=[r"C:\Users\princ\Cloud"], deny=["Read(//**/.env)"])
        self.assertEqual(cmd[:9], ["claude.exe", "-p", "--input-format", "text", "--output-format", "stream-json",
                                   "--verbose", "--include-partial-messages", "--model"])
        self.assertEqual(S.argval(cmd, "--model"), "opus")
        self.assertEqual(S.argval(cmd, "--effort"), "high")
        self.assertEqual(S.argval(cmd, "--permission-mode"), "auto")
        self.assertEqual(S.argval(cmd, "--permission-prompts"), "none")
        self.assertEqual(S.argval(cmd, "--session-id"), "s1")
        self.assertNotIn("--resume", cmd)
        self.assertIn("--strict-mcp-config", cmd)
        self.assertEqual(cmd[-2:], ["--add-dir", r"C:\Users\princ\Cloud"])      # variadic option last
        self.assertLess(cmd.index("--disallowedTools"), cmd.index("--add-dir"))
        self.assertNotIn("bypassPermissions", cmd)
        self.assertNotIn("--tools", cmd)                                         # all of Claude Code's tools

    def test_build_command_resume(self):
        cmd = A.build_command(["python", "fake.py"], session_id="s2", resume=True, model="opus", effort=None,
                              permission_mode="auto", strict_mcp=False, permission_prompts=None)
        self.assertEqual(S.argval(cmd, "--resume"), "s2")
        self.assertNotIn("--session-id", cmd)
        self.assertNotIn("--effort", cmd)
        self.assertNotIn("--permission-prompts", cmd)
        self.assertNotIn("--strict-mcp-config", cmd)

    def test_clean_env(self):
        env = A.clean_env({"CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "cli", "AI_AGENT": "x", "PATH": "p",
                           "CLAUDE_CONFIG_DIR": "c", "USERPROFILE": "u"})
        self.assertEqual(env, {"PATH": "p", "CLAUDE_CONFIG_DIR": "c", "USERPROFILE": "u"})

    def test_summaries(self):
        self.assertEqual(A.summarize_tool("Grep", {"pattern": "def x", "path": "C:\\a"}), "Searched for 'def x' in C:\\a")
        self.assertEqual(A.summarize_tool("Edit", {"file_path": "C:\\a\\b.py"}), "Edited C:\\a\\b.py")
        self.assertEqual(A.summarize_tool("Write", {"file_path": "C:\\a\\b.py"}), "Wrote C:\\a\\b.py")
        line = A.summarize_tool("PowerShell", {"command": "Get-ChildItem\n  C:\\x", "description": "list files"})
        self.assertEqual(line, "PowerShell: Get-ChildItem C:\\x (list files)")
        self.assertEqual(A.summarize_tool("mcp__github__create_issue", {}), "github: create_issue")
        self.assertEqual(A.summarize_tool("TodoWrite", {"todos": [1, 2]}), "Updated its to-do list (2 items)")
        long = A.summarize_tool("Bash", {"command": "x" * 500})
        self.assertLessEqual(len(long), A.TOOL_LINE_MAX)
        masked = A.summarize_tool("Bash", {"command": "curl -H 'Authorization: Bearer "
                                                       "0123456789abcdef0123456789abcdef-0123456789abcdef0123456789abcdef'"})
        self.assertNotIn("0123456789abcdef0123456789abcdef-", masked)

    def test_mask_keeps_whitespace(self):
        self.assertEqual(A.mask("  hello\n"), "  hello\n")
        self.assertEqual(A.mask(None), "")


class AttachmentsTest(unittest.TestCase):
    def setUp(self):
        self.home = S.fresh_dir("attach")
        self.ctx = S.make_ctx(self.home)
        files = Path(self.ctx.paths.files_ws)
        apps = Path(self.ctx.paths.apps_ws)
        (files / "Reports").mkdir(parents=True, exist_ok=True)
        (files / "Reports" / "q4.txt").write_text("hello", encoding="utf-8")
        (files / "data").mkdir(parents=True, exist_ok=True)
        (files / "data" / "mine.csv").write_text("1,2", encoding="utf-8")
        (apps / "My App" / "data").mkdir(parents=True, exist_ok=True)
        (apps / "My App" / "app.py").write_text("print(1)", encoding="utf-8")
        (apps / "My App" / ".env.example").write_text("X=", encoding="utf-8")

    def tearDown(self):
        S.remove_dir(self.home)

    def test_valid_paths(self):
        a = A.resolve_attachment(self.ctx, "files/Reports/q4.txt")
        self.assertTrue(a["exists"])
        self.assertEqual(a["size"], 5)
        self.assertEqual(a["cloud"], "files/Reports/q4.txt")
        self.assertEqual(Path(a["path"]), (Path(self.ctx.paths.files_ws) / "Reports" / "q4.txt").resolve())
        b = A.resolve_attachment(self.ctx, {"folder": "apps", "path": "My App\\app.py"})
        self.assertEqual(b["cloud"], "apps/My App/app.py")
        self.assertTrue(A.resolve_attachment(self.ctx, "apps/My App/.env.example")["exists"])
        self.assertTrue(A.resolve_attachment(self.ctx, "files/data/mine.csv")["exists"])   # the owner's own folder
        m = A.resolve_attachment(self.ctx, "files/Later/upload.pdf")
        self.assertFalse(m["exists"])
        block = A.attachments_block([a, m])
        self.assertIn("(5 bytes)", block)
        self.assertIn("not on asus yet", block)

    def test_refused(self):
        for bad in ("apps/My App/data/config.json", "apps/My App/.env", "files/keys/server.pem", "files/x/hanko.json",
                    "files/../secrets/x", "files/C:/x", "files/a/con.txt", "other/x.txt", "files/", "files/x/.stignore",
                    "apps/My App/secrets/a.txt", 5, "files/a/b. "):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    A.resolve_attachment(self.ctx, bad)


class ClaudeMdTest(unittest.TestCase):
    def setUp(self):
        self.home = S.fresh_dir("claudemd")
        self.ctx = S.make_ctx(self.home)
        files = Path(self.ctx.paths.files_ws)
        apps = Path(self.ctx.paths.apps_ws)
        (files / "My Notes" / ".obsidian").mkdir(parents=True)
        (files / "Plain Folder").mkdir(parents=True)
        (apps / "Dev Vault" / ".obsidian").mkdir(parents=True)
        self.ctx.state.write_json_atomic(Path(self.ctx.paths.apps_state) / "todo.json",
                                         {"name": "Todo App", "kind": "new", "live": str(self.home / "ServerApps" / "todo"),
                                          "workspace": str(apps / "Todo App"), "port": 8805, "state": "live"})

    def tearDown(self):
        S.remove_dir(self.home)

    def test_init_writes_claude_md_with_vaults_and_apps(self):
        A.init(self.ctx)
        md = (self.home / "assistant" / "CLAUDE.md").read_text(encoding="utf-8")
        self.assertNotIn("{{", md)
        self.assertIn(str(Path(self.ctx.paths.files_ws) / "My Notes"), md)
        self.assertIn("cloud path `files/My Notes`", md)
        self.assertIn("cloud path `apps/Dev Vault`", md)
        self.assertNotIn("Plain Folder", md)
        self.assertIn("| Todo App | `todo` |", md)
        self.assertIn("never place", md.lower())
        self.assertIn(str(self.ctx.paths.cloud_root), md)
        self.assertTrue((self.home / "assistant" / "hubtool.py").is_file())
        md.encode("ascii")                                          # the template is ASCII; paths here are too

    def test_rewrites_only_on_change(self):
        self.assertTrue(A.ensure_workdir(self.ctx))
        self.assertEqual(A.ensure_workdir(self.ctx), [])
        (Path(self.ctx.paths.files_ws) / "New Vault" / ".obsidian").mkdir(parents=True)
        written = A.ensure_workdir(self.ctx)
        self.assertEqual([Path(w).name for w in written], ["CLAUDE.md"])
        self.assertIn("New Vault", (self.home / "assistant" / "CLAUDE.md").read_text(encoding="utf-8"))

    def test_no_vaults(self):
        for p in Path(self.ctx.paths.files_ws).iterdir():
            if (p / ".obsidian").is_dir():
                (p / ".obsidian").rmdir()
        (Path(self.ctx.paths.apps_ws) / "Dev Vault" / ".obsidian").rmdir()
        md = A.render_claude_md(self.ctx)
        self.assertIn("none found yet", md)


# ---- the hub: turns, sessions, routes -----------------------------------------------------------------------------

class HubBase(unittest.TestCase):
    port = S.PORT_HUB
    extra_conf: dict = {}

    def setUp(self):
        self.home = S.fresh_dir("hub")
        self.fake = S.fresh_dir("fake")
        self._env_old = {k: os.environ.get(k) for k in ("U16_FAKE_DIR", "CLAUDECODE")}
        os.environ["U16_FAKE_DIR"] = str(self.fake)
        os.environ["CLAUDECODE"] = "1"                         # must not reach the child
        self.pids: list = []
        self.h = None
        self.start_hub()

    def conf(self) -> dict:
        c = {"assistant": {"claude": str(S.FAKE_CLAUDE), "turn_timeout_s": 60}}
        c["assistant"].update(self.extra_conf)
        return c

    def start_hub(self, conf: dict | None = None):
        self.h = testkit.TestHub(self.home, self.port, st=testkit.FakeST(), modules=["hub.assistant"],
                                 conf=conf or self.conf())
        self.h.start()
        self.a = self.h.ctx.assistant
        return self.h

    def stop_hub(self):
        if self.h is not None:
            self.h.stop()
            self.h = None

    def tearDown(self):
        self.stop_hub()
        hp = self.home / "assistant" / "hang-pids.txt"
        if hp.is_file():
            self.pids += [int(x) for x in hp.read_text(encoding="utf-8").split()]
        S.kill_pids(self.pids)
        for k, v in self._env_old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        S.remove_dir(self.home)
        S.remove_dir(self.fake)

    # http helpers
    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def post(self, path, body, headers=None):
        return testkit.http_json("POST", self.url + path, body, headers=headers, timeout=30)

    def get(self, path, timeout=30):
        return testkit.http_json("GET", self.url + path, timeout=timeout)

    def send(self, text, session=None, **kw):
        body = {"session": session, "text": text}
        body.update(kw)
        st, r = self.post("/api/assistant/send", body)
        self.assertEqual(st, 200, r)
        return r

    def wait_turn(self, sid, turn, timeout=30.0) -> list:
        """All events of the session once turn `turn` has ended."""
        end = time.time() + timeout
        after = 0
        evs: list = []
        while time.time() < end:
            st, r = self.get(f"/api/assistant/poll?session={sid}&after={after}&wait=2")
            self.assertEqual(st, 200, r)
            evs += r["events"]
            after = r["last_seq"] if not r["more"] else r["events"][-1]["seq"]
            if any(e["type"] == "turn_end" and e.get("turn") == turn for e in evs):
                return evs
        self.fail(f"turn {turn} of {sid} did not end; events: {[e['type'] for e in evs]}")

    @staticmethod
    def of(evs, kind, turn=None):
        return [e for e in evs if e["type"] == kind and (turn is None or e.get("turn") == turn)]

    def answer(self, evs, turn):
        return "".join(e["text"] for e in self.of(evs, "text", turn))


class TurnsTest(HubBase):
    def test_first_turn_events_and_command(self):
        r = self.send("Hello Claude")
        sid = r["session"]
        self.assertRegex(sid, A.SESSION_RE)
        self.assertEqual(r["turn"], 1)
        self.assertEqual(r["queued"], 0)
        evs = self.wait_turn(sid, 1)
        kinds = [e["type"] for e in evs]
        self.assertEqual(kinds[0], "user")
        self.assertEqual(kinds[1], "turn_start")
        self.assertIn("text", kinds)
        self.assertEqual(kinds[-2:], ["result", "turn_end"])
        self.assertEqual([e["seq"] for e in evs], list(range(1, len(evs) + 1)))
        self.assertEqual(self.answer(evs, 1), "You said: Hello Claude. This is message 1 of our conversation.")
        res = self.of(evs, "result")[0]
        self.assertTrue(res["ok"])
        self.assertEqual(res["cost_usd"], 0.0123)
        self.assertEqual(res["usage"]["output_tokens"], 42)
        end = self.of(evs, "turn_end")[0]
        self.assertEqual(end["state"], "done")
        self.assertFalse(end["asks"])
        # the command line, the folder, the environment
        calls = S.read_calls(self.fake)
        self.assertEqual(len(calls), 1)
        argv = calls[0]["argv"]
        self.assertEqual(S.argval(argv, "--session-id"), sid)
        self.assertEqual(S.argval(argv, "--model"), "opus")
        self.assertEqual(S.argval(argv, "--effort"), "high")
        self.assertEqual(S.argval(argv, "--permission-mode"), "auto")
        self.assertEqual(S.argval(argv, "--permission-prompts"), "none")
        self.assertEqual(S.argval(argv, "--output-format"), "stream-json")
        self.assertIn("--include-partial-messages", argv)
        self.assertEqual(S.argval(argv, "--add-dir"), str(self.h.ctx.paths.cloud_root))
        self.assertIn("Read(//**/hanko.json)", argv)
        self.assertEqual(Path(calls[0]["cwd"]).resolve(), (self.home / "assistant").resolve())
        self.assertEqual(calls[0]["prompt"], "Hello Claude")
        self.assertIsNone(calls[0]["env_claudecode"])
        self.assertEqual(calls[0]["env_port"], str(self.port))
        self.assertEqual(calls[0]["env_session"], sid)
        self.assertTrue((self.home / "assistant" / "CLAUDE.md").is_file())
        # the session list and the JSONL on disk
        st, lst = self.get("/api/assistant/sessions")
        self.assertEqual(st, 200)
        s = lst["sessions"][0]
        self.assertEqual((s["id"], s["title"], s["turns"], s["state"], s["last_status"]),
                         (sid, "Hello Claude", 1, "idle", "done"))
        self.assertEqual(s["cost_usd"], 0.0123)
        disk = [json.loads(x) for x in (self.home / "state" / "assistant" / f"{sid}.jsonl")
                .read_text(encoding="utf-8").splitlines()]
        self.assertEqual([e["seq"] for e in disk], [e["seq"] for e in evs])

    def test_second_turn_resumes_the_same_conversation(self):
        sid = self.send("first message")["session"]
        self.wait_turn(sid, 1)
        r = self.send("second message", session=sid)
        self.assertEqual(r["turn"], 2)
        evs = self.wait_turn(sid, 2)
        self.assertEqual(self.answer(evs, 2), "You said: second message. This is message 2 of our conversation.")
        calls = S.read_calls(self.fake)
        self.assertEqual(S.argval(calls[1]["argv"], "--resume"), sid)
        self.assertNotIn("--session-id", calls[1]["argv"])
        self.assertEqual(calls[1]["prompt"], "second message")             # no re-sent history: Claude remembers

    def test_lost_claude_copy_starts_new_with_summary(self):
        sid = self.send("remember the word banana")["session"]
        self.wait_turn(sid, 1)
        (self.fake / "sessions" / f"{sid}.json").unlink()                 # Claude's own copy is gone
        self.send("what was the word?", session=sid)
        evs = self.wait_turn(sid, 2)
        self.assertEqual(self.of(evs, "turn_end", 2)[0]["state"], "done")
        self.assertTrue(any("could not open its earlier copy" in e["text"] for e in self.of(evs, "status", 2)))
        calls = S.read_calls(self.fake)
        self.assertEqual(len(calls), 3)
        self.assertEqual(S.argval(calls[1]["argv"], "--resume"), sid)
        new = S.argval(calls[2]["argv"], "--session-id")
        self.assertTrue(new and new != sid)
        self.assertIn("Owner: remember the word banana", calls[2]["prompt"])
        self.assertIn("You: You said: remember the word banana", calls[2]["prompt"])
        self.assertTrue(calls[2]["prompt"].endswith("what was the word?"))
        # the next turn resumes the new copy
        self.send("thanks", session=sid)
        self.wait_turn(sid, 3)
        self.assertEqual(S.argval(S.read_calls(self.fake)[3]["argv"], "--resume"), new)

    def test_session_already_in_use_is_resumed(self):
        sid = self.send("one")["session"]
        self.wait_turn(sid, 1)
        self.a.index["sessions"][sid]["claude_started"] = False           # as if the hub missed it
        self.send("two", session=sid)
        evs = self.wait_turn(sid, 2)
        self.assertEqual(self.of(evs, "turn_end", 2)[0]["state"], "done")
        calls = S.read_calls(self.fake)
        self.assertEqual(S.argval(calls[1]["argv"], "--session-id"), sid)
        self.assertEqual(S.argval(calls[2]["argv"], "--resume"), sid)
        self.assertIn("message 2", self.answer(evs, 2))

    def test_tool_lines_and_question(self):
        sid = self.send("TOOL then ASK")["session"]
        evs = self.wait_turn(sid, 1)
        self.assertEqual(self.of(evs, "tool")[0]["summary"], r"Read C:\Users\princ\Cloud\files\notes.md")
        self.assertTrue(self.of(evs, "tool_result")[0]["ok"])
        self.assertTrue(self.of(evs, "turn_end")[0]["asks"])
        st, lst = self.get("/api/assistant/sessions")
        att = lst["attention"]
        self.assertEqual(len(att), 1)
        self.assertEqual(att[0]["title"], "Claude has a question")
        self.assertTrue(att[0]["text"].endswith("Shall I restart Reverse Trading now?"))
        self.assertTrue(att[0]["url"].endswith("#claude"))
        self.assertEqual(self.a.notifications()[0]["session"], sid)
        self.send("yes", session=sid)                                      # answering clears it
        self.assertEqual(self.a.notifications(), [])
        self.wait_turn(sid, 2)

    def test_secrets_never_stored(self):
        sid = self.send("SECRET please")["session"]
        evs = self.wait_turn(sid, 1)
        raw = (self.home / "state" / "assistant" / f"{sid}.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("0123456789abcdef0123456789abcdef-0123456789abcdef0123456789abcdef", raw)
        self.assertNotIn("sk-ant-api03-AAAA", raw)
        self.assertIn("[hidden]", self.answer(evs, 1))
        idx = (self.home / "state" / "assistant" / "sessions.json").read_text(encoding="utf-8")
        self.assertNotIn("0123456789abcdef0123456789abcdef-", idx)

    def test_usage_limit_and_crash_are_plain_errors(self):
        sid = self.send("LIMIT")["session"]
        evs = self.wait_turn(sid, 1)
        end = self.of(evs, "turn_end")[0]
        self.assertEqual(end["state"], "error")
        err = self.of(evs, "error")[0]["text"]
        self.assertIn("Claude could not finish", err)
        self.assertIn("usage limit", err)
        self.assertTrue(any("usage limit is reached" in e["text"] for e in self.of(evs, "status")))
        sid2 = self.send("CRASH")["session"]
        evs2 = self.wait_turn(sid2, 1)
        self.assertIn("RuntimeError: fake crash", self.of(evs2, "error")[0]["text"])
        sid3 = self.send("NOINIT_FAIL")["session"]
        evs3 = self.wait_turn(sid3, 1)
        self.assertIn("something broke", self.of(evs3, "error")[0]["text"])
        st, lst = self.get("/api/assistant/sessions")
        self.assertTrue(all(s["last_status"] == "error" for s in lst["sessions"]))

    def test_validation(self):
        st, r = self.post("/api/assistant/send", {"text": "  "})
        self.assertEqual(st, 400)
        st, r = self.post("/api/assistant/send", {"text": "x" * (A.TEXT_MAX + 1)})
        self.assertEqual(st, 413)
        st, r = self.post("/api/assistant/send", {"session": "nope", "text": "hi"})
        self.assertEqual(st, 400)
        st, r = self.post("/api/assistant/send", {"session": "11111111-2222-4333-8444-555555555555", "text": "hi"})
        self.assertEqual(st, 404)
        st, r = self.post("/api/assistant/send", {"text": "hi", "attachments": ["apps/X/data/config.json"]})
        self.assertEqual(st, 400)
        self.assertIn("never shared", json.dumps(r))
        st, r = self.post("/api/assistant/send", {"text": "hi", "app": "no-such-app"})
        self.assertEqual(st, 400)
        st, r = self.post("/api/assistant/send", {"text": "hi"}, headers={"X-HUB": ""})
        self.assertEqual(st, 403)
        st, r = self.get("/api/assistant/poll?session=11111111-2222-4333-8444-555555555555")
        self.assertEqual(st, 404)
        self.assertEqual(S.read_calls(self.fake), [])
        st, lst = self.get("/api/assistant/sessions")
        self.assertEqual(lst["sessions"], [])

    def test_rename_delete_and_poll_reset(self):
        sid = self.send("to be renamed")["session"]
        self.wait_turn(sid, 1)
        st, r = self.post("/api/assistant/rename", {"session": sid, "title": "  My   chat  "})
        self.assertEqual((st, r["title"]), (200, "My chat"))
        st, r = self.post("/api/assistant/rename", {"session": sid, "title": ""})
        self.assertEqual(st, 400)
        st, r = self.get(f"/api/assistant/poll?session={sid}&after=9999&wait=0")
        self.assertTrue(r["reset"])
        self.assertEqual(r["events"][0]["seq"], 1)
        t0 = time.time()
        st, r = self.get(f"/api/assistant/poll?session={sid}&after={r['last_seq']}&wait=1")
        self.assertEqual(r["events"], [])
        self.assertGreaterEqual(time.time() - t0, 0.9)                    # the long-poll waited
        st, r = self.post("/api/assistant/delete", {"session": sid})
        self.assertEqual(st, 200)
        self.assertFalse((self.home / "state" / "assistant" / f"{sid}.jsonl").exists())
        st, lst = self.get("/api/assistant/sessions")
        self.assertEqual(lst["sessions"], [])
        st, r = self.post("/api/assistant/stop", {"session": sid})
        self.assertEqual(st, 404)

    def test_long_poll_wakes_on_new_event(self):
        sid = self.send("SLOW 1.5 then answer")["session"]
        st, r = self.get(f"/api/assistant/poll?session={sid}&after=0&wait=0")
        after = r["last_seq"]
        got = []
        t0 = time.time()
        while not any(e["type"] == "turn_end" for e in got) and time.time() - t0 < 20:
            st, r = self.get(f"/api/assistant/poll?session={sid}&after={after}&wait=25")
            got += r["events"]
            after = r["last_seq"]
        self.assertLess(time.time() - t0, 15)                             # it did not wait the full 25 s each time
        self.assertTrue(any(e["type"] == "result" for e in got))

    def test_attachments_and_app_context(self):
        files = Path(self.h.ctx.paths.files_ws)
        (files / "Reports").mkdir(parents=True, exist_ok=True)
        (files / "Reports" / "a.txt").write_text("12345678", encoding="utf-8")
        ws = Path(self.h.ctx.paths.apps_ws) / "Todo App"
        ws.mkdir(parents=True)
        (ws / "CLAUDE.md").write_text("# Todo", encoding="utf-8")
        self.h.ctx.state.write_json_atomic(Path(self.h.ctx.paths.apps_state) / "todo.json",
                                           {"name": "Todo App", "kind": "new", "live": str(self.home / "ServerApps" / "todo"),
                                            "workspace": str(ws), "port": S.PORT_APP, "state": "live"})
        payload = {"ok": True, "version": "1.2", "api_token": "abcdefabcdefabcdefabcdefabcdef12",
                   "account": "0123456789abcdef0123456789abcdef-0123456789abcdef0123456789abcdef"}
        with S.StatusApp(S.PORT_APP, payload) as app:
            sid = self.send("why is it slow?", app="todo",
                            attachments=["files/Reports/a.txt", "files/Later/b.pdf"])["session"]
            self.wait_turn(sid, 1)
        prompt = S.read_calls(self.fake)[0]["prompt"]
        self.assertTrue(prompt.startswith('[Home Cloud context] The owner is looking at the app "Todo App" (id todo).'))
        self.assertIn(str(ws), prompt)
        self.assertIn(str(ws / "CLAUDE.md"), prompt)
        self.assertIn('"version":"1.2"', prompt)
        self.assertNotIn("0123456789abcdef0123456789abcdef-", prompt)
        self.assertNotIn("abcdefabcdefabcdefabcdefabcdef12", prompt)
        self.assertIn(str((files / "Reports" / "a.txt").resolve()), prompt)
        self.assertIn("(8 bytes)", prompt)
        self.assertIn("not on asus yet", prompt)
        self.assertTrue(prompt.endswith("why is it slow?"))
        self.assertEqual(app.hits, [("GET", "/api/status")])
        st, lst = self.get("/api/assistant/sessions")
        self.assertEqual(lst["sessions"][0]["app"], "todo")

    def test_live_ports_never_read_by_a_test_instance(self):
        self.h.ctx.state.write_json_atomic(Path(self.h.ctx.paths.apps_state) / "rt.json",
                                           {"name": "Reverse Trading", "live": "x", "workspace": "y", "port": 8770,
                                            "trades": True})
        info = A.app_info(self.h.ctx, "rt")
        block = A.app_context_block(self.h.ctx, info)
        self.assertIn("a test instance never reads a live app", block)
        self.assertIn("trades REAL money", block)

    def test_claude_missing(self):
        self.stop_hub()
        conf = self.conf()
        conf["assistant"]["claude"] = str(self.home / "no-such-claude.exe")
        self.start_hub(conf)
        sid = self.send("hello")["session"]
        evs = self.wait_turn(sid, 1)
        self.assertIn("not set up", self.of(evs, "error")[0]["text"])
        self.assertEqual(self.of(evs, "turn_end")[0]["state"], "error")
        st, lst = self.get("/api/assistant/sessions")
        self.assertFalse(lst["claude"])

    def test_doctor_questions_shown(self):
        class FakeChat:
            def open_question_list(self):
                return [{"id": "q1", "seq": 3, "at": 1.0, "from": "doctor", "text": "Restart Syncthing?",
                         "choices": ["Yes", "No"], "secret": "x"}]
        self.h.ctx.chat = FakeChat()
        st, lst = self.get("/api/assistant/sessions")
        self.assertEqual(lst["doctor"]["questions"],
                         [{"id": "q1", "seq": 3, "at": 1.0, "from": "doctor", "text": "Restart Syncthing?",
                           "choices": ["Yes", "No"]}])


class ProcessControlTest(HubBase):
    extra_conf = {"max_running": 2}

    def hang_pids(self):
        p = self.home / "assistant" / "hang-pids.txt"
        if not S.wait_until(lambda: p.is_file() and len(p.read_text(encoding="utf-8").split()) == 2, 20):
            self.fail("the fake did not start")
        pids = [int(x) for x in p.read_text(encoding="utf-8").split()]
        self.pids += pids
        p.unlink()
        return pids

    def test_stop_kills_the_whole_tree(self):
        sid = self.send("HANG")["session"]
        pids = self.hang_pids()
        self.assertTrue(all(S.pid_alive(x) for x in pids))
        st, r = self.post("/api/assistant/stop", {"session": sid})
        self.assertEqual(st, 200)
        self.assertTrue(r["stopped"])
        evs = self.wait_turn(sid, 1)
        self.assertEqual(self.of(evs, "turn_end")[0]["state"], "stopped")
        self.assertTrue(S.wait_until(lambda: not any(S.pid_alive(x) for x in pids), 10))
        # the conversation goes on afterwards
        self.send("are you there", session=sid)
        evs = self.wait_turn(sid, 2)
        self.assertEqual(self.of(evs, "turn_end", 2)[0]["state"], "done")

    def test_timeout_kills_the_whole_tree(self):
        self.stop_hub()
        conf = self.conf()
        conf["assistant"]["turn_timeout_s"] = 2
        self.start_hub(conf)
        sid = self.send("HANG")["session"]
        pids = self.hang_pids()
        evs = self.wait_turn(sid, 1)
        self.assertEqual(self.of(evs, "turn_end")[0]["state"], "timeout")
        self.assertIn("did not finish within 2 seconds", self.of(evs, "error")[0]["text"])
        self.assertTrue(S.wait_until(lambda: not any(S.pid_alive(x) for x in pids), 10))

    def test_two_at_a_time_then_queue(self):
        s1 = self.send("SLOW 2 a")["session"]
        s2 = self.send("SLOW 2 b")["session"]
        r3 = self.send("SLOW 0.2 c")
        self.assertEqual(r3["queued"], 1)
        self.assertEqual(r3["state"], "queued")
        st, lst = self.get("/api/assistant/sessions")
        self.assertEqual((lst["running"], lst["queued"]), (2, 1))
        evs3 = self.wait_turn(r3["session"], 1)
        self.assertEqual(self.of(evs3, "turn_queued")[0]["position"], 1)
        self.wait_turn(s1, 1)
        self.wait_turn(s2, 1)
        calls = S.read_calls(self.fake)
        self.assertEqual(len(calls), 3)
        third = [c for c in calls if "c" in c["prompt"].split()][0]
        first_two = [c for c in calls if c is not third]
        self.assertGreater(third["at"], min(c["at"] for c in first_two) + 1.5)   # it waited for a free place

    def test_one_turn_per_session(self):
        sid = self.send("SLOW 1.5 first")["session"]
        r = self.send("second", session=sid)
        self.assertEqual(r["queued"], 1)
        evs = self.wait_turn(sid, 2)
        self.assertEqual(self.of(evs, "turn_end", 1)[0]["state"], "done")
        self.assertIn("message 2", self.answer(evs, 2))
        calls = S.read_calls(self.fake)
        self.assertEqual(S.argval(calls[1]["argv"], "--resume"), sid)

    def test_stop_drops_queued_turns(self):
        sid = self.send("HANG")["session"]
        pids = self.hang_pids()
        r = self.send("later", session=sid)
        self.assertEqual(r["queued"], 1)
        st, r = self.post("/api/assistant/stop", {"session": sid})
        self.assertEqual((r["stopped"], r["dropped"]), (True, 1))
        evs = self.wait_turn(sid, 1)
        self.assertEqual(self.of(evs, "turn_end", 2)[0]["state"], "stopped")
        time.sleep(0.5)
        self.assertEqual(len(S.read_calls(self.fake)), 1)                    # the dropped turn never ran
        self.assertTrue(S.wait_until(lambda: not any(S.pid_alive(x) for x in pids), 10))

    def test_per_session_queue_limit(self):
        sid = self.send("HANG")["session"]
        self.hang_pids()
        for i in range(A.DEFAULTS["max_queued_per_session"]):
            self.send(f"m{i}", session=sid)
        st, r = self.post("/api/assistant/send", {"session": sid, "text": "one too many"})
        self.assertEqual(st, 429)
        self.post("/api/assistant/stop", {"session": sid})

    def test_hub_restart_interrupts_running_and_keeps_queued(self):
        self.stop_hub()
        conf = self.conf()
        conf["assistant"]["max_running"] = 1
        self.start_hub(conf)
        s1 = self.send("HANG")["session"]
        pids = self.hang_pids()
        r2 = self.send("queued message")
        self.assertEqual(r2["queued"], 1)
        self.stop_hub()                                                      # the hub restarts
        self.assertTrue(S.wait_until(lambda: not any(S.pid_alive(x) for x in pids), 10))
        q = json.loads((self.home / "state" / "assistant" / "queue.json").read_text(encoding="utf-8"))
        self.assertEqual([t["session"] for t in q["turns"]], [r2["session"]])
        self.start_hub(conf)
        evs2 = self.wait_turn(r2["session"], 1)                              # it runs by itself after the restart
        self.assertEqual(self.of(evs2, "turn_end")[0]["state"], "done")
        st, r = self.get(f"/api/assistant/poll?session={s1}&after=0&wait=0")
        ends = self.of(r["events"], "turn_end")
        self.assertEqual(ends[-1]["state"], "interrupted")
        st, lst = self.get("/api/assistant/sessions")
        self.assertTrue(all(s["state"] == "idle" for s in lst["sessions"]))

    def test_recover_running_after_a_crash(self):
        sid = self.send("hello")["session"]
        self.wait_turn(sid, 1)
        self.stop_hub()
        idx_file = self.home / "state" / "assistant" / "sessions.json"
        idx = json.loads(idx_file.read_text(encoding="utf-8"))
        idx["sessions"][sid]["state"] = "running"                          # the hub died mid-turn
        idx_file.write_text(json.dumps(idx), encoding="utf-8")
        self.start_hub()
        st, r = self.get(f"/api/assistant/poll?session={sid}&after=0&wait=0")
        self.assertEqual(self.of(r["events"], "turn_end")[-1]["state"], "interrupted")
        self.assertIn("Home Cloud restarted", self.of(r["events"], "error")[-1]["text"])


class ModuleContractTest(unittest.TestCase):
    def test_cli_and_status(self):
        home = S.fresh_dir("cli")
        try:
            ctx = S.make_ctx(home)
            import io
            import contextlib
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(A.CLI["assistant"](["assistant", "claude-md"], ctx), 0)
                self.assertEqual(A.CLI["assistant"](["assistant", "status"], ctx), 0)
                self.assertEqual(A.CLI["assistant"](["assistant", "bogus"], ctx), 2)
            self.assertIn("CLAUDE.md", buf.getvalue())
            a = A.Assistant(ctx)
            self.assertIsNone(a.claude_program())                          # a test instance never finds the real one
            st = a.status()
            self.assertEqual((st["model"], st["effort"], st["permission_mode"], st["max_running"],
                              st["turn_timeout_s"]), ("opus", "high", "auto", 2, 1800))
            with self.assertRaises(HttpError):
                a.send(None, "")
        finally:
            S.remove_dir(home)

    def test_hub_init_runs_the_module_init(self):
        """Integration step (hub\\__init__.py is not U16's): with "hub.assistant" in MODULE_ORDER, `hub.py init` (its
        own init function, in-process on a test home) writes assistant\\CLAUDE.md and the hubtool shim."""
        from unittest import mock
        from hub import cli
        import io
        import contextlib
        home = S.fresh_dir("init")
        try:
            ctx = S.make_ctx(home)
            buf = io.StringIO()
            with mock.patch.object(cli, "MODULE_ORDER", tuple(cli.MODULE_ORDER) + ("hub.assistant",)), \
                    mock.patch.object(ctx.stproc, "init_home", return_value={"skipped": "not needed here"}), \
                    contextlib.redirect_stdout(buf):
                cli.init(ctx, ["--no-compress"])
            out = buf.getvalue()
            self.assertIn("hub.assistant.init", out)
            self.assertNotIn("hub.assistant.init failed", out)
            md = (home / "assistant" / "CLAUDE.md").read_text(encoding="utf-8")
            self.assertIn("# Home Cloud - notes for Claude", md)
            self.assertNotIn("{{", md)
            self.assertTrue((home / "assistant" / "hubtool.py").is_file())
        finally:
            S.remove_dir(home)

    def test_bad_settings_fall_back(self):
        home = S.fresh_dir("conf")
        try:
            ctx = S.make_ctx(home, conf={"assistant": {"model": "opus; rm -rf", "effort": "ultra",
                                                       "permission_mode": "bypassPermissions",
                                                       "max_running": "x"}})
            a = A.Assistant(ctx)
            self.assertEqual(a.model(), "opus")
            self.assertIsNone(a.effort())
            self.assertEqual(a.permission_mode(), "auto")
            self.assertEqual(a.cfg("max_running"), 2)
        finally:
            S.remove_dir(home)


if __name__ == "__main__":
    unittest.main()
