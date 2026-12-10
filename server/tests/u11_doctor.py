"""U11: the doctor (hub\\doctor.py): trigger rules (injected clock), caps/cooldowns (persisted), queue de-dup,
runs with fake "claude" scripts (result posting, timeout kill of the process tree), tool routes (gateway refusal,
agent actions, say/ask/resolve, st, log filtering) and the owner-message -> run -> question -> answer -> follow-up flow.
"""
from __future__ import annotations

import json
import os
import socket
import threading
import time
import unittest
from pathlib import Path

import u11_support as S

from hub import agents as A
from hub import chat as C
from hub import doctor as D
from hub import web as hubweb
from hub.testkit import FakeST, TestHub, http_json

DAY = 86400


def _folder(fake: FakeST, fid="files", label="Files", **db):
    fake.cfg_folders[fid] = {"id": fid, "label": label, "path": "x", "type": "sendreceive", "paused": False,
                             "devices": [{"deviceID": fake.my_id()}]}
    rec = {"state": "idle", "needFiles": 0, "needBytes": 0, "needDeletes": 0, "pullErrors": 0, "error": ""}
    rec.update(db)
    fake.db[fid] = rec


class _Base(unittest.TestCase):
    conf: dict = {}

    def setUp(self):
        S.quiet()
        self.home = S.fresh_dir(self.__class__.__name__.lower())
        self.fake = FakeST()
        self.ctx = S.make_ctx(self.home, conf=self.conf or None, st=self.fake)
        self.clock = S.Clock(time.time())
        self.chat = C.Chat(self.ctx, self.clock)
        self.ctx.chat = self.chat
        self.ag = A.Agents(self.ctx, self.clock)
        self.ctx.agents = self.ag
        S.write_devices(self.ctx, {S.DEV1: "home-pc", S.DEV2: "laptop"})
        self.doc = self.new_doctor()

    def tearDown(self):
        S.remove_dir(self.home)

    def new_doctor(self):
        doc = D.Doctor(self.ctx, self.clock)
        self.ctx.doctor = doc
        self.chat._listeners = [doc._on_chat]
        return doc

    def rep(self, r, ag=None):
        """Ingest a report stamped with the injected clock (its own "at"/"since" = now)."""
        r = json.loads(json.dumps(r))
        r["at"] = r["since"] = self.clock()
        return (ag or self.ag).ingest(r)

    def run_for(self, seconds, reports=(), step=15):
        """Advance the clock in steps; each step every device in `reports` reports, then the rules are checked."""
        fired = []
        end = self.clock() + seconds
        while self.clock() < end - 1e-6:
            self.clock.advance(step)
            for r in reports:
                self.rep(r)
            fired += self.doc.check()
        return fired

    def hub_msgs(self, contains=""):
        return [m for m in self.chat.since(0) if m["from"] == "hub" and contains in m["text"]]


class DoctorRules(_Base):
    def test_syncthing_down_rule(self):
        self.fake.up = False
        self.assertEqual(self.doc.check(), [])
        self.assertEqual(self.run_for(165), [])
        fired = self.run_for(30)
        self.assertEqual(fired, ["syncthing-down"])
        self.assertEqual(len(self.hub_msgs("Found a problem: Syncthing on asus is down")), 1)
        self.assertEqual(self.hub_msgs("Found a problem")[0]["kind"], "working")
        self.assertEqual([q["key"] for q in self.doc.status()["queued"]], ["syncthing-down"])
        self.assertEqual(self.run_for(120), [])                    # not again while it stays the same episode
        self.fake.up = True
        self.assertEqual(self.run_for(30), [])
        self.assertNotIn("syncthing-down", self.doc.data["conditions"])

    def test_folder_errors_rule(self):
        _folder(self.fake, pullErrors=3)
        self.fake.errors["files"] = [{"path": "Docs/a.txt", "error": "permission denied"}]
        self.assertEqual(self.run_for(285), [])
        self.assertEqual(self.run_for(30), ["folder-files"])
        item = self.doc._queue[0]
        self.assertEqual(item["context"]["pull_errors"], 3)
        self.assertEqual(item["context"]["errors"][0]["path"], "Docs/a.txt")

    def test_agent_error_rules(self):
        err = S.report(S.DEV1, state="error", detail="Sync problem: folder files has 2 errors")
        wont = S.report(S.DEV2, "laptop", state="error", detail="Syncthing won't start")
        wont["syncthing"]["running"] = False
        fired = self.run_for(15, [err, wont])
        self.assertEqual(fired, [f"agent-{S.DEV2}"])               # Syncthing won't start: at once
        self.assertIn("Syncthing won't start on laptop", self.hub_msgs("Found a problem")[0]["text"])
        self.assertEqual(self.run_for(270, [err, wont]), [])
        self.assertEqual(self.run_for(30, [err, wont]), [f"agent-{S.DEV1}"])   # 5 min in error

    def test_not_triggers(self):
        busy = S.uploading(S.DEV1)
        needs = S.report(S.DEV2, "laptop", state="needs_you", detail="Home Cloud needs you")
        self.assertEqual(self.run_for(900, [busy, needs]), [])
        # a PC that reported an error once and was then switched off (stale) is not a problem
        self.rep(S.report(S.DEV1, state="error", detail="x"))
        self.assertEqual(self.run_for(900), [])
        self.assertEqual(self.doc.data["conditions"], {})
        self.assertEqual(self.hub_msgs("Found a problem"), [])

    def test_unreachable_rule_only_while_asus_is_up(self):
        r = S.report(S.DEV1, state="error", detail="Can't reach the server (asus).")
        r["syncthing"]["server_connected"] = False
        self.assertEqual(self.run_for(285, [r]), [])
        self.assertEqual(self.run_for(30, [r]), [f"unreachable-{S.DEV1}"])
        self.assertIn("home-pc can't reach asus", self.hub_msgs("Found a problem")[0]["text"])
        # asus's Syncthing down: only the syncthing-down rule, not one per PC
        doc_home = S.fresh_dir("unreach2")
        try:
            fake = FakeST()
            ctx = S.make_ctx(doc_home, st=fake)
            ctx.chat = C.Chat(ctx, self.clock)
            ctx.agents = A.Agents(ctx, self.clock)
            S.write_devices(ctx, {S.DEV1: "home-pc"})
            doc = D.Doctor(ctx, self.clock)
            fake.up = False
            fired = []
            for _ in range(30):
                self.clock.advance(15)
                self.rep(r, ctx.agents)
                fired += doc.check()
            self.assertEqual(fired, ["syncthing-down"])
        finally:
            S.remove_dir(doc_home)

    def test_deploy_rule(self):
        dj = Path(self.ctx.paths.deploys_jsonl)
        dj.parent.mkdir(parents=True, exist_ok=True)
        old = {"id": "20261201-100000-aaaa", "app": "weather-board", "at": 1, "result": "blocked", "error": "old"}
        dj.write_text(json.dumps(old) + "\n", encoding="utf-8")
        self.assertEqual(self.doc.check(), [])                     # first start ever: history is not a problem
        with open(dj, "a", encoding="utf-8") as f:
            f.write(json.dumps({"id": "20261209-100000-bbbb", "app": "weather-board", "at": 2,
                                "result": "deployed"}) + "\n")
            f.write(json.dumps({"id": "20261209-100100-cccc", "app": "weather-board", "at": 3,
                                "result": "blocked", "error": "tests failed: 2 failed",
                                "changed": ["app/core.py"]}) + "\n")
        self.assertEqual(self.doc.check(), ["deploy-20261209-100100-cccc"])      # immediately
        self.assertIn("the deploy of weather-board was blocked: tests failed", self.hub_msgs("Found")[0]["text"])
        self.assertEqual(self.doc.check(), [])                                   # once per deploy id
        with open(dj, "a", encoding="utf-8") as f:
            f.write(json.dumps({"id": "20261209-100200-dddd", "app": "todo", "at": 4,
                                "result": "rolled_back"}) + "\n")
        self.assertEqual(self.doc.check(), ["deploy-20261209-100200-dddd"])
        doc2 = self.new_doctor()                                                 # restart: seen ids persist
        self.assertEqual(doc2.check(), [])

    def test_red_alarm_rule(self):
        self.ctx.alarms.raise_("disk-low", "red", "Disk under 3 GB on C:")
        self.ctx.alarms.raise_("tailnet-8771", "amber", "tailnet entry points elsewhere")
        self.ctx.alarms.raise_("syncthing-down", "red", "Syncthing down for 10 min")   # its own rule covers it
        self.assertEqual(self.run_for(105), [])
        self.assertEqual(self.run_for(30), ["alarm-disk-low"])
        self.assertEqual(self.run_for(600), [])

    def test_episode_cooldown_and_repeat(self):
        err = S.report(S.DEV1, state="error", detail="stuck")
        ok = S.report(S.DEV1)
        key = f"agent-{S.DEV1}"
        self.assertEqual(self.run_for(315, [err]), [key])
        self.doc._next_item()                                      # "run" it
        self.run_for(30, [ok])                                     # the problem goes away
        self.assertNotIn(key, self.doc.data["conditions"])
        # it comes back within the hour: the per-issue cooldown blocks a 2nd automatic run, with ONE note
        self.assertEqual(self.run_for(330, [err]), [])
        self.assertEqual(len(self.hub_msgs("Claude already looked into")), 1)
        self.run_for(300, [err])
        self.assertEqual(len(self.hub_msgs("Claude already looked into")), 1)
        # an hour after the first run (t0+315) it may run again: the clock is at t0+975 here
        fired = self.run_for(2955, [err])
        self.assertEqual(fired, [key])
        self.doc._next_item()
        # still broken: looked at again only after repeat_h (6 h) ...
        self.assertEqual(self.run_for(5 * 3600, [err], step=60), [])
        # ... and not while Claude's question about it is still open
        self.chat.post("claude", "question", "Restart home-pc?", choices=["Yes", "No"], issue=key)
        self.assertEqual(self.run_for(2 * 3600, [err], step=60), [])
        q = [m for m in self.chat.since(0) if m["kind"] == "question"][0]
        self.chat.answer(q["id"], choice="No")
        self.assertEqual(self.run_for(120, [err], step=60), [key])


class DoctorCaps(_Base):
    def test_per_issue_cooldown(self):
        now = self.clock()
        self.assertTrue(self.doc.trigger("alarm-x", "something", {"a": 1}))
        self.doc._next_item()
        ok, why = self.doc.trigger_ex("alarm-x", "something", {}, now=now + 60)
        self.assertFalse(ok)
        self.assertIn("next check after", why)
        self.assertFalse(self.doc.trigger_ex("alarm-x", "something", {}, now=now + 120)[0])
        self.assertEqual(len(self.hub_msgs("Claude already looked into")), 1)     # ONE message per block
        self.assertTrue(self.doc.trigger_ex("alarm-x", "something", {}, now=now + 3600)[0])

    def test_daily_auto_cap_one_notice_and_rolling_window(self):
        t0 = self.clock()
        for i in range(8):
            ok, why = self.doc.trigger_ex(f"issue-{i}", f"problem {i}", {}, now=t0 + i * 60)
            self.assertTrue(ok, why)
            self.doc._next_item()
        ok, why = self.doc.trigger_ex("issue-8", "problem 8", {}, now=t0 + 600)
        self.assertFalse(ok)
        self.assertIn("8 automatic checks in 24 h", why)
        for i in range(9, 14):
            self.assertFalse(self.doc.trigger_ex(f"issue-{i}", "p", {}, now=t0 + 700 + i)[0])
        notes = self.hub_msgs("automatic checks are paused until")
        self.assertEqual(len(notes), 1)
        self.assertEqual(self.doc.counts(now=t0 + 700)["auto_24h"], 8)
        # the window rolls: 24 h after the first run, one slot is free again
        self.assertTrue(self.doc.trigger_ex("issue-20", "p", {}, now=t0 + DAY + 1)[0])

    def test_owner_cap(self):
        for i in range(20):
            ok, why = self.doc.owner_message({"id": f"m-{i:012x}", "text": f"question {i}"})
            self.assertTrue(ok, why)
            self.doc._next_item()
        ok, why = self.doc.owner_message({"id": "m-0000000000ff", "text": "one more"})
        self.assertFalse(ok)
        self.assertIn("20 messages", why)
        self.assertEqual(len(self.hub_msgs("Claude has answered 20 messages")), 1)
        self.assertEqual(self.doc.counts()["owner_24h"], 20)
        self.assertTrue(self.doc.trigger("issue-a", "automatic ones have their own cap", {}))

    def test_caps_and_cooldowns_persist_across_restart(self):
        t0 = self.clock()
        for i in range(8):
            self.doc.trigger_ex(f"issue-{i}", "p", {}, now=t0)
            if i < 6:
                self.doc._next_item()
        self.assertEqual(len(self.doc._queue), 2)
        self.doc.owner_message({"id": "m-00000000000a", "text": "hi"})
        self.doc.trigger_ex("issue-9", "p", {}, now=t0 + 5)                     # capped: one notice
        self.ctx.alarms.raise_("disk-low", "red", "Disk low")
        self.doc.check(now=t0 + 10)                                             # condition recorded
        notes = len(self.hub_msgs("automatic checks are paused"))
        self.assertEqual(notes, 1)
        doc2 = self.new_doctor()                                                # "hub restart"
        self.assertEqual(doc2.counts(), {"auto_24h": 8, "owner_24h": 1})
        self.assertEqual([q["key"] for q in doc2._queue], ["owner:m-00000000000a", "issue-6", "issue-7"])
        self.assertFalse(doc2.trigger_ex("issue-0", "p", {}, now=t0 + 60)[0])    # cooldown remembered
        self.assertFalse(doc2.trigger_ex("issue-10", "p", {}, now=t0 + 60)[0])   # daily cap remembered
        self.assertEqual(len(self.hub_msgs("automatic checks are paused")), notes)   # no 2nd notice
        self.assertIn("alarm-disk-low", doc2.data["conditions"])
        raw = json.loads(Path(self.ctx.paths.state, "doctor.json").read_text(encoding="utf-8"))
        self.assertEqual(len(raw["auto_runs"]), 8)
        self.assertIn("issue-0", raw["issue_last"])

    def test_queue_dedup_limit_and_owner_first(self):
        self.assertTrue(self.doc.trigger("k1", "first summary", {"v": 1}))
        ok, why = self.doc.trigger_ex("k1", "newer summary", {"v": 2})
        self.assertTrue(ok)
        self.assertEqual(why, "already queued")
        self.assertEqual(len(self.doc._queue), 1)
        self.assertEqual(self.doc._queue[0]["summary"], "newer summary")
        self.assertEqual(self.doc._queue[0]["context"], {"v": 2})
        self.assertEqual(len(self.hub_msgs("Found a problem")), 1)
        self.assertTrue(self.doc.trigger("k2", "second", {}))
        ok, _ = self.doc.owner_message({"id": "m-0000000000a1", "text": "what's up?"})
        self.assertTrue(ok)
        self.assertEqual([q["kind"] for q in self.doc._queue], ["owner", "auto", "auto"])
        ok, why = self.doc.trigger_ex("k3", "third", {})
        self.assertFalse(ok)
        self.assertIn("busy", why)
        self.assertEqual(len(self.doc._queue), 3)
        # a key that is being looked at right now is not queued again either
        item = self.doc._next_item()
        self.doc._current = {"key": item["key"], "run_id": "r-x", "kind": item["kind"], "summary": "",
                             "started": self.clock()}
        self.assertTrue(self.doc.trigger_ex(item["key"], "again", {})[0])
        self.assertEqual(len(self.doc._queue), 2)
        self.doc._current = None


class DoctorRuns(_Base):
    conf = {"doctor": {"claude": str(S.FAKES / "claude_ok.py"), "timeout_s": 60}}

    def setUp(self):
        super().setUp()
        self._pids = []

    def tearDown(self):
        S.kill_pids(self._pids)
        super().tearDown()

    def set_claude(self, name, timeout_s=60):
        self.ctx.conf["doctor"]["claude"] = str(S.FAKES / name) if name else str(self.home / "nope" / "claude.exe")
        self.ctx.conf["doctor"]["timeout_s"] = timeout_s

    def test_run_posts_result_and_logs(self):
        self.chat.post("owner", "info", "earlier: my token=abcdef1234567890 is set")
        self.assertTrue(self.doc.trigger(f"agent-{S.DEV1}", "home-pc reports a sync problem",
                                         {"device": S.DEV1, "apikey": "SECRETKEY123456", "note": "x" * 30000}))
        rec = self.doc.run_pending_once()
        self.assertEqual(rec["exit"], 0)
        self.assertFalse(rec["timed_out"])
        msgs = [m for m in self.chat.since(0) if m["from"] == "claude"]
        self.assertEqual([m["text"] for m in msgs], ["Checked everything: home-pc is fine again."])
        self.assertFalse(rec["posted"])                         # the run posted nothing itself -> result posted
        info = json.loads(Path(self.ctx.paths.doctor, "last-run.json").read_text(encoding="utf-8"))
        flags = info["argv"]
        for f in ("-p", "--restricted", "--strict-mcp-config", "--no-session-persistence"):
            self.assertIn(f, flags)
        pairs = {flags[i]: flags[i + 1] for i in range(len(flags) - 1)}
        self.assertEqual(pairs["--tools"], "PowerShell,Read,Grep,Glob")
        self.assertEqual(pairs["--allowedTools"], "PowerShell(python hubtool.py *)")
        self.assertEqual(pairs["--permission-mode"], "dontAsk")
        self.assertEqual(pairs["--permission-prompts"], "none")
        self.assertEqual(pairs["--output-format"], "json")
        self.assertEqual(pairs["--model"], "sonnet")
        self.assertEqual(Path(info["cwd"]).resolve(), Path(self.ctx.paths.doctor).resolve())
        self.assertRegex(info["run_id"], D.RUN_ID_RE.pattern)
        self.assertEqual(info["issue"], f"agent-{S.DEV1}")
        self.assertEqual(Path(info["path0"]).resolve(), Path(S.PYTHON).parent.resolve())
        self.assertEqual(info["session_vars"], [])              # CLAUDECODE / CLAUDE_CODE_* never leak in
        prompt = Path(self.ctx.paths.doctor, "last-prompt.txt").read_text(encoding="utf-8")
        self.assertIn("home-pc reports a sync problem", prompt)
        self.assertIn(S.DEV1, prompt)                           # device ids stay readable
        self.assertIn("\"agents\"", prompt)                     # the status snapshot
        self.assertIn("earlier: my token=***", prompt)          # the last chat messages, secrets masked
        self.assertNotIn("abcdef1234567890", prompt)
        self.assertNotIn("SECRETKEY123456", prompt)
        self.assertNotIn("{{", prompt)
        run_file = Path(self.ctx.paths.doctor_runs, rec["run_id"] + ".json")
        body = json.loads(run_file.read_text(encoding="utf-8"))
        self.assertLessEqual(len(body["prompt"]), D.PROMPT_MAX)
        self.assertEqual(body["exit"], 0)
        self.assertNotIn("SECRETKEY123456", run_file.read_text(encoding="utf-8"))
        self.assertEqual(self.doc.status()["last_run"]["run_id"], rec["run_id"])
        self.assertTrue(Path(self.ctx.paths.doctor, "CLAUDE.md").is_file())     # working folder prepared
        self.assertTrue(Path(self.ctx.paths.doctor, "hubtool.py").is_file())
        self.assertTrue(Path(self.ctx.paths.home, "hubtool.py").is_file())

    def test_timeout_kills_the_process_tree(self):
        self.set_claude("claude_hang.py", timeout_s=3)
        self.doc.trigger("alarm-x", "something hangs", {})
        t0 = time.monotonic()
        rec = self.doc.run_pending_once()
        took = time.monotonic() - t0
        pids = [int(x) for x in Path(self.ctx.paths.doctor, "hang-pids.txt").read_text().split()]
        self._pids = pids
        self.assertEqual(len(pids), 2)
        self.assertTrue(rec["timed_out"])
        self.assertLess(took, 30)
        self.assertTrue(S.wait_until(lambda: not any(S.pid_alive(p) for p in pids), 10),
                        f"still alive: {[p for p in pids if S.pid_alive(p)]}")
        self.assertEqual(len(self.hub_msgs("did not finish within")), 1)
        self.assertIsNone(self.doc.status()["running"] or None)

    def test_hub_stop_ends_a_run_quietly(self):
        self.set_claude("claude_hang.py", timeout_s=600)
        self.doc.trigger("alarm-y", "slow", {})
        out = {}
        th = threading.Thread(target=lambda: out.setdefault("rec", self.doc.run_pending_once()), daemon=True)
        th.start()
        pid_file = Path(self.ctx.paths.doctor, "hang-pids.txt")
        self.assertTrue(S.wait_until(pid_file.is_file, 20))
        self.assertTrue(S.wait_until(lambda: len(pid_file.read_text().split()) == 2, 5))
        self._pids = [int(x) for x in pid_file.read_text().split()]
        self.assertTrue(self.doc.status()["running"])
        before = len(self.chat.since(0))
        self.assertTrue(self.doc.kill_current("hub stopping"))
        th.join(30)
        self.assertFalse(th.is_alive())
        rec = out["rec"]
        self.assertTrue(rec["interrupted"])
        self.assertEqual(len(self.chat.since(0)), before)          # nothing posted
        self.assertTrue(S.wait_until(lambda: not any(S.pid_alive(p) for p in self._pids), 10))

    def test_failure_and_missing_claude(self):
        self.set_claude("claude_fail.py")
        self.doc.trigger("alarm-z", "x", {})
        rec = self.doc.run_pending_once()
        self.assertEqual(rec["exit"], 1)
        self.assertEqual(len(self.hub_msgs("Claude could not finish: You've hit your 5-hour limit")), 1)
        self.assertEqual([m for m in self.chat.since(0) if m["from"] == "claude"], [])
        self.set_claude(None)
        self.doc.trigger("alarm-w", "y", {})
        rec = self.doc.run_pending_once()
        self.assertEqual(rec["error"], "claude is not set up on this server")
        self.assertEqual(len(self.hub_msgs("Claude is not set up on this server")), 1)
        # a test instance without doctor.claude never looks for the real claude
        self.ctx.conf["doctor"]["claude"] = ""
        self.assertIsNone(self.doc.command())

    def test_prompt_template_and_followup(self):
        q = self.chat.post("claude", "question", "Restart sync on home-pc?", choices=["Yes", "No"], issue="agent-x")
        res = self.chat.answer(q["id"], choice="Yes")
        ok, _ = self.doc.follow_up(res["question"], res["answer"])
        self.assertTrue(ok)
        item = self.doc._queue[0]
        self.assertEqual(item["kind"], "followup")
        self.assertEqual(item["context"], {"issue": "agent-x"})
        text = self.doc.build_prompt(item, "r-20261209-120000-abcd")
        self.assertIn("Question: Restart sync on home-pc?", text)
        self.assertIn("The owner's answer: Yes", text)
        self.assertIn("Choices offered: Yes, No", text)
        self.assertIn("follow-up on the owner's answer", text)
        self.assertIn("Home Cloud doctor run r-20261209-120000-abcd", text)


class DoctorInit(unittest.TestCase):
    """`hub.py init` (module init hooks) prepares doctor\\ in a test home: CLAUDE.md, the shim, and ..\\hubtool.py."""

    def setUp(self):
        S.quiet()
        self.home = S.fresh_dir("doctor-init")

    def tearDown(self):
        S.remove_dir(self.home)

    def test_init_hook_and_cli(self):
        from hub import testkit
        rc, out = testkit.run_cli(self.home, ["init", "--no-compress"], timeout=300)
        self.assertEqual(rc, 0, out)
        for rel, src in (("doctor/CLAUDE.md", "doctor/CLAUDE.md"), ("doctor/hubtool.py", "doctor/hubtool.py"),
                         ("hubtool.py", "hubtool.py")):
            self.assertEqual((self.home / rel).read_bytes(), (S.CODE_ROOT / src).read_bytes(), rel)
        self.assertTrue((self.home / "doctor" / "runs").is_dir())
        # idempotent; a changed copy is put back
        (self.home / "doctor" / "CLAUDE.md").write_text("tampered", encoding="utf-8")
        ctx = S.make_ctx(self.home)
        written = D.ensure_workdir(ctx)
        self.assertEqual([Path(w).name for w in written], ["CLAUDE.md"])
        self.assertEqual(D.ensure_workdir(ctx), [])
        self.assertEqual((self.home / "doctor" / "CLAUDE.md").read_bytes(),
                         (S.CODE_ROOT / "doctor" / "CLAUDE.md").read_bytes())


class DoctorRoutes(unittest.TestCase):
    """The tool routes on a real HTTP test hub (agents + chat + doctor)."""

    @classmethod
    def setUpClass(cls):
        S.quiet()
        cls.home = S.fresh_dir("doctor-routes")
        cls.fake = FakeST()
        _folder(cls.fake)
        _folder(cls.fake, "apps", "Apps")
        cls.th = TestHub(cls.home, S.PORT_DOCTOR, st=cls.fake, modules=["hub.agents", "hub.chat", "hub.doctor"],
                         conf={"doctor": {"check_every_s": 3600}}).start()
        S.write_devices(cls.th.ctx, {S.DEV1: "home-pc", S.DEV2: "laptop"})

    @classmethod
    def tearDownClass(cls):
        cls.th.stop()
        S.remove_dir(cls.home)

    def tool_routes(self):
        return [("GET", "/api/tool/status", None), ("GET", "/api/tool/logs?which=hub", None),
                ("POST", "/api/tool/agent", {"device": "home-pc", "action": "ping", "wait_s": 0}),
                ("POST", "/api/tool/st", {"op": "rescan"}), ("POST", "/api/tool/say", {"text": "hi"}),
                ("POST", "/api/tool/ask", {"text": "ok?", "choices": ["Yes"]}),
                ("POST", "/api/tool/resolve", {"text": "fixed"})]

    def test_tool_routes_refused_through_the_gateway(self):
        before = self.th.ctx.chat.last_seq()
        for hdrs in ({"X-Forwarded-For": "100.101.102.103"}, {"X-Forwarded-Host": "asus.taila43958.ts.net"},
                     {"Forwarded": "for=100.64.0.1"}, {"Tailscale-User-Login": "owner@example.com"},
                     {"Tailscale-User-Name": "Owner"}):
            for method, path, body in self.tool_routes():
                st, b = http_json(method, self.th.url + path, body, headers=hdrs)
                self.assertEqual(st, 403, f"{method} {path} {hdrs}")
        self.assertEqual(self.th.ctx.chat.last_seq(), before)            # nothing was posted
        # the request's TCP peer is the gateway process (simulated: this process listens on the gateway port)
        w = self.th.ctx.web
        gw = socket.socket()
        gw.bind(("127.0.0.1", S.PORT_GW))
        gw.listen(1)
        try:
            w.gateway_ports = (S.PORT_GW,)
            hubweb._gw_cache["at"] = 0.0
            st, _b = self.th.get("/api/tool/status")
            self.assertEqual(st, 403)
            st, _b = self.th.post("/api/tool/say", {"text": "through the gateway"})
            self.assertEqual(st, 403)
            st, _b = self.th.get("/api/chat?since=0")                       # dashboard routes still answer
            self.assertEqual(st, 200)
        finally:
            gw.close()
            w.gateway_ports = (9770,)
            hubweb._gw_cache["at"] = 0.0
        st, body = self.th.get("/api/tool/status")
        self.assertEqual(st, 200)
        self.assertTrue(body["ok"])

    def test_tool_status_content(self):
        self.th.post("/api/agent/report", S.uploading(S.DEV1))
        st, body = self.th.get("/api/tool/status")
        self.assertEqual(st, 200)
        for k in ("hub", "syncthing", "folders", "agents", "alarms", "apps", "deploys", "chat", "doctor",
                  "upload_total"):
            self.assertIn(k, body)
        a = [x for x in body["agents"] if x["device"] == S.DEV1][0]
        self.assertEqual(a["progress"]["upload_items"], 12)
        self.assertEqual(body["upload_total"]["items"], 12)
        self.assertEqual({f["id"] for f in body["folders"]}, {"files", "apps"})
        self.assertTrue(body["syncthing"]["rest_ok"])

    def test_tool_agent(self):
        st, body = self.th.post("/api/tool/agent", {"device": "home-pc", "action": "format-c"})
        self.assertEqual((st, body["error"]), (400, "action not allowed"))
        st, body = self.th.post("/api/tool/agent", {"device": "nobody", "action": "ping"})
        self.assertEqual((st, body["error"]), (404, "unknown device"))
        st, body = self.th.post("/api/tool/agent", {"device": "laptop", "action": "ping", "wait_s": 0.5})
        self.assertEqual(st, 200)
        self.assertEqual((body["ok"], body["pending"]), (False, True))
        # an agent that answers: it reports, gets the action, posts the result
        stop = threading.Event()

        def fake_agent():
            while not stop.is_set():
                s, rep = http_json("POST", self.th.url + "/api/agent/report", S.report(S.DEV1))
                for a in (rep or {}).get("actions") or []:
                    http_json("POST", self.th.url + "/api/agent/result",
                              {"device_id": S.DEV1, "id": a["id"], "ok": True,
                               "output": f"{a['action']} ok\nsecret=hunter2hunter2\nhealth OK"})
                stop.wait(0.2)
        t = threading.Thread(target=fake_agent, daemon=True)
        t.start()
        try:
            st, body = self.th.post("/api/tool/agent", {"device": S.DEV1[:7], "action": "diag"})
            self.assertEqual(st, 200)
            self.assertTrue(body["ok"])
            self.assertEqual(body["output"], "diag ok\nhealth OK")
            st, body = self.th.get(f"/api/tool/logs?which=agent&device=home-pc")
            self.assertEqual(body["lines"], ["diag ok", "health OK"])
        finally:
            stop.set()
            t.join(5)

    def test_say_ask_resolve(self):
        chat = self.th.ctx.chat
        st, body = self.th.post("/api/tool/say", {"text": "Looked at home-pc; all fine."},
                                headers={"X-HomeCloud-Run": "r-20261209-120000-abcd"})
        self.assertEqual(st, 200)
        m = chat.get(body["id"])
        self.assertEqual((m["from"], m["kind"], m.get("run_id")), ("claude", "info", "r-20261209-120000-abcd"))
        st, body = self.th.post("/api/tool/say", {"text": "Could not fix it.", "kind": "error"})
        self.assertEqual(chat.get(body["id"])["kind"], "error")
        self.assertEqual(self.th.post("/api/tool/say", {"text": "x", "kind": "fixed"})[0], 400)
        self.assertEqual(self.th.post("/api/tool/say", {"text": ""})[0], 400)
        self.assertEqual(self.th.post("/api/tool/say", {"text": "y" * 4001})[0], 413)
        st, body = self.th.post("/api/tool/ask", {"text": "Delete the old copy on laptop?",
                                                  "choices": ["Yes", "No", "Not now"]})
        q = chat.get(body["id"])
        self.assertEqual((q["kind"], q["choices"], q["answered"]), ("question", ["Yes", "No", "Not now"], False))
        self.assertEqual(self.th.post("/api/tool/ask", {"text": "?", "choices": list("abcdef")})[0], 400)
        self.assertEqual(self.th.post("/api/tool/ask", {"text": "?", "choices": "Yes"})[0], 400)
        st, body = self.th.post("/api/tool/resolve", {"text": "Restarted sync on home-pc."})
        self.assertEqual(chat.get(body["id"])["kind"], "fixed")
        st, body = self.th.get("/api/chat?since=0")
        self.assertGreaterEqual(body["open_questions"], 1)
        chat.answer(q["id"], choice="Not now")                     # keep other tests independent

    def test_tool_st(self):
        before = len(self.fake.calls)
        st, body = self.th.post("/api/tool/st", {"op": "restart"})
        self.assertEqual((st, body["ok"]), (200, True))
        self.assertIn(("restart",), self.fake.calls[before:])
        st, body = self.th.post("/api/tool/st", {"op": "rescan", "folder": "nope"})
        self.assertEqual(st, 404)
        st, body = self.th.post("/api/tool/st", {"op": "rescan", "folder": "files"})
        self.assertEqual((st, body["ok"]), (200, True))
        self.assertTrue(S.wait_until(lambda: ("scan", "files", None) in self.fake.calls, 5))
        self.assertEqual(self.th.post("/api/tool/st", {"op": "shutdown"})[0], 400)
        self.fake.up = False
        try:
            self.assertEqual(self.th.post("/api/tool/st", {"op": "restart"})[0], 409)
            self.assertEqual(self.th.post("/api/tool/st", {"op": "rescan"})[0], 409)
        finally:
            self.fake.up = True

    def test_log_filtering(self):
        ctx = self.th.ctx
        secret_lines = ["2026-12-09 10:00:00 INFO hub: apikey=AAAABBBBCCCC1111",
                        "2026-12-09 10:00:01 INFO hub: X-API-Key: zzzzzzzzzz99",
                        "2026-12-09 10:00:02 INFO hub: gui password: hunter2hunter2",
                        "2026-12-09 10:00:03 INFO hub: Authorization: Bearer abcdefghijklmnop",
                        "2026-12-09 10:00:04 INFO hub: the TOKEN is in the file",
                        "2026-12-09 10:00:05 INFO hub: client_secret here"]
        clean = ["2026-12-09 10:00:06 INFO hub: folder files idle",
                 "2026-12-09 10:00:07 INFO hub: blob " + "Ab1" * 20 + " end",
                 "2026-12-09 10:00:08 INFO hub: device " + S.DEV1]
        Path(ctx.paths.syncthing_log).write_text("\n".join(secret_lines + clean) + "\n", encoding="utf-8")
        st, body = self.th.get("/api/tool/logs?which=syncthing&lines=50")
        self.assertEqual(st, 200)
        self.assertEqual(body["lines"], [clean[0], "2026-12-09 10:00:07 INFO hub: blob [hidden] end", clean[2]])
        st, body = self.th.get("/api/tool/logs?which=syncthing&lines=1")
        self.assertEqual(len(body["lines"]), 1)
        # deploy logs: the newest file of that app
        d = Path(ctx.paths.deploy_logs) / "weather-board"
        d.mkdir(parents=True, exist_ok=True)
        (d / "20261209-090000-aaaa.txt").write_text("old run\n", encoding="utf-8")
        time.sleep(0.05)
        (d / "20261209-100000-bbbb.txt").write_text("compile ok\npassword=x\ntests 2 failed\n", encoding="utf-8")
        os.utime(d / "20261209-100000-bbbb.txt", (time.time() + 5, time.time() + 5))
        st, body = self.th.get("/api/tool/logs?which=deploy&app=weather-board")
        self.assertEqual((body["file"], body["lines"]), ("20261209-100000-bbbb.txt", ["compile ok", "tests 2 failed"]))
        st, body = self.th.get("/api/tool/logs?which=deploy&app=never-deployed")
        self.assertEqual(body["lines"], [])
        self.assertEqual(self.th.get("/api/tool/logs?which=deploy&app=..")[0], 400)
        self.assertEqual(self.th.get("/api/tool/logs?which=deploy&app=a%5Cb")[0], 400)
        self.assertEqual(self.th.get("/api/tool/logs?which=deploy")[0], 400)
        self.assertEqual(self.th.get("/api/tool/logs?which=secrets")[0], 400)
        self.assertEqual(self.th.get("/api/tool/logs?which=hub&lines=abc")[0], 400)
        self.assertEqual(self.th.get("/api/tool/logs?which=agent&device=nobody")[0], 404)
        # hub.log itself goes through the same filter
        import logging
        hub_logger = logging.getLogger("hub")
        level = hub_logger.level
        hub_logger.setLevel(logging.INFO)
        try:
            ctx.logger("u11test").warning("u11 marker line password=abc12345678")
            ctx.logger("u11test").warning("u11 visible marker line")
        finally:
            hub_logger.setLevel(level)
        st, body = self.th.get("/api/tool/logs?which=hub&lines=1000")
        self.assertFalse([ln for ln in body["lines"] if "abc12345678" in ln or "u11 marker" in ln])
        self.assertTrue([ln for ln in body["lines"] if "u11 visible marker line" in ln])

    def test_answer_to_hub_question_starts_no_run(self):
        q = self.th.ctx.chat.post("hub", "question", "Allow RT auto-deploy?", choices=["Yes", "No"])
        runs_before = self.th.ctx.doctor.counts()["owner_24h"]
        st, body = self.th.post("/api/chat/answer", {"id": q["id"], "choice": "No"})
        self.assertEqual((st, body["started"], body["why"]), (200, False, "the hub acts on this answer"))
        self.assertEqual(self.th.ctx.doctor.counts()["owner_24h"], runs_before)
        self.assertEqual(self.th.ctx.doctor.status()["queued"], [])

    def test_doctor_status_route(self):
        st, body = self.th.get("/api/doctor")
        self.assertEqual(st, 200)
        for k in ("running", "issue", "since", "queued", "counts", "caps"):
            self.assertIn(k, body)
        self.assertEqual(body["caps"]["auto_per_day"], 8)
        self.assertEqual(body["caps"]["owner_per_day"], 20)
        self.assertEqual(body["caps"]["timeout_s"], 600)


class DoctorEndToEnd(unittest.TestCase):
    """Owner message -> doctor run (fake claude using the real hubtool through the doctor\\hubtool.py shim) ->
    say + question in the chat (+ pop-up for the PCs) -> owner answers -> follow-up run -> resolve."""

    @classmethod
    def setUpClass(cls):
        S.quiet()
        cls.home = S.fresh_dir("doctor-e2e")
        cls.th = TestHub(cls.home, S.PORT_E2E, st=FakeST(), modules=["hub.agents", "hub.chat", "hub.doctor"],
                         conf={"doctor": {"check_every_s": 3600, "claude": str(S.FAKES / "claude_tool.py"),
                                          "timeout_s": 120}}).start()
        S.write_devices(cls.th.ctx, {S.DEV1: "home-pc"})

    @classmethod
    def tearDownClass(cls):
        cls.th.stop()
        S.remove_dir(cls.home)

    def test_owner_question_answer_followup(self):
        ctx = self.th.ctx
        st, body = self.th.post("/api/chat/send", {"text": "why is home-pc red?"})
        self.assertEqual((st, body["started"], body["why"]), (200, True, ""))
        q = S.wait_until(lambda: [m for m in ctx.chat.since(0) if m["kind"] == "question"], 60)
        self.assertTrue(q, "no question from the doctor")
        q = q[0]
        self.assertEqual((q["from"], q["choices"]), ("claude", ["Yes", "No"]))
        self.assertTrue(S.wait_until(lambda: not ctx.doctor.status()["running"] and not ctx.doctor.status()["queued"],
                                     60))
        msgs = ctx.chat.since(0)
        texts = [(m["from"], m["kind"], m["text"]) for m in msgs]
        self.assertIn(("claude", "info", "Looked at home-pc; its sync was stuck."), texts)
        self.assertFalse([t for t in texts if "must not be posted" in t[2]])      # it posted itself
        last = ctx.doctor.status()["last_run"]
        self.assertTrue(last["posted"])
        self.assertEqual(last["exit"], 0)
        calls = [json.loads(x) for x in Path(ctx.paths.doctor, "tool-calls.txt").read_text(
            encoding="utf-8").splitlines()]
        self.assertEqual([c["rc"] for c in calls], [0, 0, 0, 0])
        self.assertIn("pong", calls[0]["out"])
        self.assertIn("Computers (agents):", calls[1]["out"])
        full = ctx.chat.get(q["id"])
        self.assertTrue(full.get("run_id", "").startswith("r-"))                  # linked to the run
        # the question pops up on the PC once
        st, rep = self.th.post("/api/agent/report", S.report(S.DEV1))
        self.assertEqual((rep["open_questions"], [n["id"] for n in rep["notify"]]), (1, [q["id"]]))
        st, rep = self.th.post("/api/agent/report", S.report(S.DEV1))
        self.assertEqual(rep["notify"], [])
        # the owner answers -> follow-up run gets question + answer and resolves
        st, body = self.th.post("/api/chat/answer", {"id": q["id"], "choice": "Yes"})
        self.assertEqual((st, body["started"]), (200, True))
        fixed = S.wait_until(lambda: [m for m in ctx.chat.since(0) if m["kind"] == "fixed"], 60)
        self.assertTrue(fixed)
        self.assertEqual(fixed[0]["text"], "Restarted sync on home-pc; it is syncing again.")
        prompt = Path(ctx.paths.doctor, "last-prompt.txt").read_text(encoding="utf-8")
        self.assertIn("The owner's answer: Yes", prompt)
        self.assertIn("Question: Restart sync on home-pc now?", prompt)
        self.assertTrue(S.wait_until(lambda: not ctx.doctor.status()["running"], 30))
        st, rep = self.th.post("/api/agent/report", S.report(S.DEV1))
        self.assertEqual(rep["open_questions"], 0)
        self.assertEqual([n["title"] for n in rep["notify"]], ["Home Cloud"])      # the "fixed" pop-up
        runs = sorted(Path(ctx.paths.doctor_runs).glob("r-*.json"))
        self.assertEqual(len(runs), 2)
        self.assertEqual(ctx.doctor.counts()["owner_24h"], 2)


if __name__ == "__main__":
    unittest.main()
