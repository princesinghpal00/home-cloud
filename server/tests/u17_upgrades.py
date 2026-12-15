"""U17: the daily upgrade check (hub\\upgrades.py) with a fake Claude.

The fake (u17_support.FAKE_CLAUDE) is started exactly like claude.exe (prompt on stdin, stream-json out), edits files
in the workspace according to a plan file and writes _upgrade\\report.json. The self-update underneath works on temp
copies (live code, repository); a test "stopper" stands in for the hub restart. Port 19370 for the route tests.
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import u17_support as S

from hub import chat as chatmod
from hub import upgrades as upmod
from hub.selfupdate import code_files
from hub.testkit import TestHub, run_cli
from hub.upgrades import Upgrades

HARMLESS = "\n\ndef u17_harmless_helper(values):\n    \"\"\"Sum a list (added by a test).\"\"\"\n    return sum(values)\n"
VIEWS_EDIT = {"path": "server/hub/views.py", "replace": ["from __future__ import annotations\n",
                                                          "from __future__ import annotations\n" + HARMLESS + "\n"]}
GOOD_TEST = ("import unittest\n\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n"
             "        self.assertEqual(sum([1, 2]), 3)\n")
BAD_TEST = "import unittest\n\n\nclass T(unittest.TestCase):\n    def test_fails(self):\n        self.fail('no')\n"
# An existing test of the repository that fails once views.py has the helper (no import: it reads the file)
VIEWS_GUARD_TEST = ("import unittest\nfrom pathlib import Path\n\n\nclass T(unittest.TestCase):\n"
                    "    def test_views_has_no_helper(self):\n"
                    "        text = (Path(__file__).resolve().parent.parent / 'hub' / 'views.py').read_text("
                    "encoding='utf-8')\n"
                    "        self.assertNotIn('u17_harmless_helper', text)\n")


def cand(cid, cls="hub-code", implemented=True, **kw):
    c = {"id": cid, "class": cls, "title": kw.pop("title", cid.replace("-", " ").capitalize()),
         "plain": "Makes something faster.", "benefit": "about 10% less CPU", "risk": "low",
         "implemented": implemented, "files": ["server/hub/views.py"]}
    c.update(kw)
    return c


def repo_entry(name, stars=100):
    return {"full_name": name, "stars": stars, "topic": "sync", "why": "relevant"}


def run_hubtool(args, extra_env=None):
    """hubtool.py as a subprocess against the test hub on S.PORT_HUB (as the owner's Claude runs it)."""
    env = {k: v for k, v in os.environ.items() if k not in ("HOMECLOUD_RUN_ID", "HOMECLOUD_ASSISTANT_SESSION")}
    env["HOMECLOUD_HUB_PORT"] = str(S.PORT_HUB)
    env.update(extra_env or {})
    p = subprocess.run([sys.executable, str(S.CODE_ROOT / "hubtool.py"), *args], capture_output=True, env=env,
                       cwd=str(S.CODE_ROOT), timeout=120, creationflags=0x08000000)
    return p.returncode, p.stdout.decode("utf-8", "replace").replace("\r\n", "\n").strip()


class PureTests(unittest.TestCase):
    def test_validate_report(self):
        rep, probs = upmod.validate_report({
            "summary": "x" * 5000, "urgent": 1,
            "repos": [repo_entry("syncthing/syncthing"), {"full_name": "not a repo"}, "junk"],
            "candidates": [cand("ok-one"), cand("ok-one"), cand("Bad Id!"), cand("x", cls="magic"),
                           cand("third", cls="third-party", repo=""), cand("third-ok", cls="third-party", repo="a/b"),
                           cand("comp", cls="component", implemented=True), "junk"]})
        self.assertEqual(len(rep["summary"]), 1200)
        self.assertTrue(rep["urgent"])
        self.assertEqual([r["full_name"] for r in rep["repos"]], ["syncthing/syncthing"])
        self.assertEqual(rep["repos"][0]["url"], "https://github.com/syncthing/syncthing")
        self.assertEqual([c["id"] for c in rep["candidates"]], ["ok-one", "third-ok", "comp"])
        self.assertFalse(rep["candidates"][2]["implemented"])          # only hub-code/options can be implemented
        self.assertGreaterEqual(len(probs), 5)
        self.assertEqual(upmod.validate_report([])[0], None)

    def test_extract_report(self):
        rep = {"summary": "s", "candidates": []}
        self.assertEqual(upmod.extract_report("text\n```json\n" + json.dumps(rep) + "\n```\nmore"), rep)
        self.assertEqual(upmod.extract_report("before " + json.dumps(rep) + " after"), rep)
        self.assertIsNone(upmod.extract_report("no json {here"))
        self.assertIsNone(upmod.extract_report(""))

    def test_parse_sums(self):
        h = "ab" * 32
        text = ("-----BEGIN PGP SIGNED MESSAGE-----\nHash: SHA256\n\n"
                f"{h}  syncthing-windows-amd64-v2.1.8.zip\n{'cd' * 32} *syncthing-linux-amd64-v2.1.8.tar.gz\n"
                "-----BEGIN PGP SIGNATURE-----\nxyz\n")
        sums = upmod.parse_sums(text)
        self.assertEqual(sums["syncthing-windows-amd64-v2.1.8.zip"], h.upper())
        self.assertIn("syncthing-linux-amd64-v2.1.8.tar.gz", sums)

    def test_tags(self):
        self.assertEqual(upmod.parse_tag("v2.1.7"), (2, 1, 7))
        for bad in ("v2.1.7-rc.1", "2.1.7", "v2.1", "", None):
            self.assertIsNone(upmod.parse_tag(bad))


class UpgradesCase(unittest.TestCase):
    conf_extra: dict = {}

    def setUp(self):
        S.quiet_logging()
        self.base = S.fresh_dir("u17up")
        self.live = S.copy_code(self.base / "live")
        self.repo = S.make_repo(self.base / "repo")
        self.fake = S.write_fake_claude(self.base / "fake")
        self.plan = self.base / "plan.json"
        S.write_plan(self.plan, {"report": S.report()})
        self._old_plan = os.environ.get("U17_FAKE_CLAUDE_PLAN")
        os.environ["U17_FAKE_CLAUDE_PLAN"] = str(self.plan)
        conf = {"selfupdate": {"repo": str(self.repo), "test_patterns": ["u17_e2e_dummy*.py"]},
                "upgrades": {"claude": str(self.fake), "max_minutes": 5}}
        for k, v in self.conf_extra.items():
            conf.setdefault(k, {}).update(v)
        self.home = self.base / "home"
        self.ctx = S.make_ctx(self.home, conf)
        chatmod.start(self.ctx)
        self.stops = []
        self.up = Upgrades(self.ctx, stopper=self.stops.append)
        self.up.su.code_root = self.live
        self.up.subscribe()
        self.orig = code_files(self.live)

    def tearDown(self):
        if self._old_plan is None:
            os.environ.pop("U17_FAKE_CLAUDE_PLAN", None)
        else:
            os.environ["U17_FAKE_CLAUDE_PLAN"] = self._old_plan
        self.ctx.stopping.set()
        for t in list(getattr(self.ctx, "_threads", [])):
            t.join(30)
        S.remove_dir(self.base)

    def msgs(self, kind=None):
        return [m for m in self.ctx.chat.recent(100) if kind is None or m["kind"] == kind]

    def summary(self):
        return [m["text"] for m in self.msgs("info") if m["text"].startswith("Upgrade check:")][-1]


class ScheduleTests(UpgradesCase):
    conf_extra = {"upgrades": {"enabled": True}}

    def at(self, hh, mm, day_offset=0):
        lt = time.localtime()
        return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday + day_offset, hh, mm, 0, 0, 0, -1))

    def test_daily_slot_window_and_next_run(self):
        self.assertEqual(self.up.cfg("time"), "02:47")
        self.assertFalse(self.up.due(self.at(2, 46)))
        self.assertTrue(self.up.due(self.at(2, 47)))
        self.assertTrue(self.up.due(self.at(5, 46)))
        self.assertFalse(self.up.due(self.at(5, 48)))             # missed today's window: tomorrow
        self.assertEqual(self.up.next_run(self.at(1, 0)), self.at(2, 47))
        self.assertEqual(self.up.next_run(self.at(6, 0)), self.at(2, 47, 1))
        self.up._set_status(last_daily_date=time.strftime("%Y-%m-%d", time.localtime(self.at(3, 0))))
        self.assertFalse(self.up.due(self.at(3, 0)))
        self.assertEqual(self.up.next_run(self.at(3, 0)), self.at(2, 47, 1))

    def test_config_is_checked(self):
        self.ctx.conf["upgrades"].update(time="25:99", model="opus; rm -rf", effort="ultra", max_minutes=100000,
                                         auto_apply=["hub-code", "everything"], tick_s=0)
        self.assertEqual(self.up.cfg("time"), "02:47")
        self.assertEqual(self.up.cfg("model"), "opus")
        self.assertEqual(self.up.cfg("effort"), "high")
        self.assertEqual(self.up.cfg("max_minutes"), 240)
        self.assertEqual(self.up.cfg("auto_apply"), ["hub-code"])
        self.assertEqual(self.up.cfg("tick_s"), 1)
        self.assertEqual(self.up.cfg("syncthing_min_age_days"), 7)
        self.ctx.conf["upgrades"]["syncthing_min_age_days"] = 1
        self.assertEqual(self.up.cfg("syncthing_min_age_days"), 7)  # never less than the spec's 7 days

    def test_test_instances_are_off_unless_enabled(self):
        self.ctx.conf["upgrades"].pop("enabled")
        self.assertFalse(self.up.cfg("enabled"))
        self.assertIsNone(self.up.next_run())

    def test_tick_starts_the_daily_check_once(self):
        now = [self.at(2, 50)]
        self.up.clock = lambda: now[0]
        self.up.tick()
        self.assertTrue(S.wait_until(lambda: (self.up.status_file().get("last_run") or {}).get("kind") == "daily",
                                     timeout=90))
        self.assertTrue(S.wait_until(lambda: self.up.running is None, timeout=30))
        n = len(S.calls(self.plan))
        self.assertEqual(n, 1)
        now[0] = self.at(3, 30)
        self.up.tick()
        time.sleep(1.0)
        self.assertEqual(len(S.calls(self.plan)), 1)


class CheckTests(UpgradesCase):
    def test_claude_command_line(self):
        args = self.up.claude_args("sid-1", "label")
        joined = " ".join(args)
        for part in ("-p", "--output-format stream-json", "--verbose", "--model opus", "--effort high",
                     "--permission-mode auto", "--permission-prompts none", "--restricted", "--strict-mcp-config",
                     "--session-id sid-1", "--tools " + upmod.CLAUDE_TOOLS):
            self.assertIn(part, joined)
        allowed = args[args.index("--allowedTools") + 1].split(",")
        self.assertIn("WebSearch", allowed)
        self.assertIn("WebFetch", allowed)
        self.assertNotIn("Bash", upmod.CLAUDE_TOOLS + upmod.CLAUDE_ALLOWED)
        self.assertNotIn("dangerously", joined)

    def test_daily_check_puts_a_tested_hub_code_change_live(self):
        S.write_plan(self.plan, {"edits": [VIEWS_EDIT],
                                 "report": S.report([cand("views-sum-helper")],
                                                    [repo_entry("syncthing/syncthing", 70000),
                                                     repo_entry("someone/fast-http", 1200)])})
        run = self.up.run_check("daily")
        self.assertEqual(run["problems"], [], run)
        self.assertEqual(run["tests"]["ok"], True)
        self.assertEqual(self.stops, [3])                        # put live, hub restart requested
        rec = self.up.su.pending()
        self.assertEqual(rec["state"], "applied")
        self.assertEqual(rec["changed"], ["hub/views.py"])
        self.assertEqual(rec["keys"], ["views-sum-helper"])
        self.assertIn("u17_harmless_helper", (self.live / "hub" / "views.py").read_text(encoding="utf-8"))
        line = self.summary()
        self.assertIn("1 applied", line)
        self.assertIn("2 project(s) seen for the first time", line)
        self.assertIn("restarts", line)
        # the fake was started like claude.exe, in the workspace, with the rendered prompt
        call = S.calls(self.plan)[0]
        self.assertEqual(Path(call["cwd"]), Path(rec["work"]))
        self.assertIn("--restricted", call["argv"])
        self.assertEqual(call["env_upgrade"], "1")
        prompt = call["prompt"]
        self.assertNotIn("{{", prompt)
        for part in ("MODE: DAILY CHECK", "HARD LIMITS", "hub/fence.py", "(none yet", "starting other programs",
                     str(Path(rec["work"]) / "_upgrade" / "report.json"), "maxSendKbps", "hub/files.py",
                     "Never add, change, move or delete tests"):
            self.assertIn(part, prompt)
        self.assertNotIn("you may ADD new test files", prompt)
        self.assertIn("ask Claude in the app", line)
        # report + seen
        seen = self.up.seen()["repos"]
        self.assertEqual(sorted(seen), ["someone/fast-http", "syncthing/syncthing"])
        self.assertEqual(seen["syncthing/syncthing"]["stars"], 70000)
        md = (self.up.reports / f"{run['date']}.md").read_text(encoding="utf-8")
        self.assertIn("### Put live now", md)
        self.assertEqual(run["ready"], ["Views sum helper (every test passed)"])
        self.assertIn("Projects found for the first time", md)
        events = (self.up.runs_dir / f"{run['id']}.jsonl").read_text(encoding="utf-8")
        self.assertIn("WebSearch", events)

    def test_only_new_repositories_are_flagged(self):
        S.write_plan(self.plan, {"report": S.report([], [repo_entry("a/one"), repo_entry("b/two")])})
        r1 = self.up.run_check("daily")
        self.assertEqual(sorted(r1["new_repos"]), ["a/one", "b/two"])
        S.write_plan(self.plan, {"report": S.report([], [repo_entry("A/One"), repo_entry("c/three")])})
        r2 = self.up.run_check("owner")
        self.assertEqual(r2["new_repos"], ["c/three"])
        prompt2 = S.calls(self.plan)[-1]["prompt"]
        self.assertIn("- a/one", prompt2)
        self.assertIn("These 2 repositories were already looked at", prompt2)
        self.assertEqual(self.stops, [])
        self.assertIn("1 project(s) seen for the first time", self.summary())

    def test_never_automatic_change_needs_a_person(self):
        S.write_plan(self.plan, {"edits": [{"path": "server/hub/fence.py", "replace": [
            "from __future__ import annotations\n", "from __future__ import annotations\n" + HARMLESS]}],
            "report": S.report([cand("faster-fence", files=["server/hub/fence.py"])])})
        run = self.up.run_check("daily")
        self.assertEqual(self.stops, [])
        self.assertEqual(code_files(self.live), self.orig)
        self.assertTrue(any("never changed automatically" in x for x in run["needs_person"]), run)
        self.assertIn("1 needing a person", self.summary())

    def test_new_powers_need_a_person(self):
        S.write_plan(self.plan, {"edits": [{"path": "server/hub/views.py", "replace": [
            "from __future__ import annotations\n", "from __future__ import annotations\nimport subprocess\n"]}],
            "report": S.report([cand("views-subprocess")])})
        run = self.up.run_check("daily")
        self.assertEqual(self.stops, [])
        self.assertTrue(any("starting other programs" in x for x in run["needs_person"]), run)

    def test_failing_tests_keep_it_out(self):
        # an EXISTING test of the repository fails with the change (new tests are never added automatically)
        (self.repo / "server" / "tests" / "u17_e2e_dummy_views_check.py").write_text(VIEWS_GUARD_TEST,
                                                                                      encoding="utf-8")
        S.write_plan(self.plan, {"edits": [VIEWS_EDIT], "report": S.report([cand("views-sum-helper")])})
        run = self.up.run_check("daily")
        self.assertEqual(self.stops, [])
        self.assertFalse(run["tests"]["ok"])
        self.assertTrue(any("the tests failed" in x for x in run["problems"]), run)
        self.assertEqual(code_files(self.live), self.orig)

    def test_a_new_test_is_refused_and_never_run(self):
        # review 2026-12-10 (U17-GATE-ESCAPE): a new test that writes outside its folder (here: next to the test
        # folders; live it could reach the live code with a few ".." steps) is refused by the guard before any test
        # runs, so it never runs at all
        marker = self.base / "escaped-from-the-gate.txt"
        escape = ("import unittest\nfrom pathlib import Path\n\nPath(__file__).resolve().parents[5].joinpath("
                  "'escaped-from-the-gate.txt').write_text('x')\n\n\nclass T(unittest.TestCase):\n"
                  "    def test_ok(self):\n        self.assertTrue(1)\n")
        S.write_plan(self.plan, {"edits": [VIEWS_EDIT, {"path": "server/tests/u17_e2e_dummy_escape.py",
                                                         "write": escape}],
                                 "report": S.report([cand("views-sum-helper")])})
        run = self.up.run_check("daily")
        self.assertEqual(self.stops, [])
        self.assertTrue(any("a new test was added" in x for x in run["needs_person"]), run)
        self.assertNotIn("tests", run)                           # the gate never ran a test
        self.assertFalse(marker.exists())
        self.assertFalse(any(self.base.rglob("escaped-from-the-gate.txt")))
        self.assertEqual(code_files(self.live), self.orig)

    def test_unfinished_claude_run_is_not_used(self):
        S.write_plan(self.plan, {"edits": [VIEWS_EDIT], "report": S.report([cand("views-sum-helper")]), "exit": 1,
                                 "is_error": True})
        run = self.up.run_check("daily")
        self.assertEqual(self.stops, [])
        self.assertTrue(any("did not finish" in x and "not used" in x for x in run["problems"]), run)
        self.assertNotIn("tests", run)

    def test_changes_need_an_implemented_candidate_and_the_limit(self):
        S.write_plan(self.plan, {"edits": [VIEWS_EDIT], "report": S.report([cand("x", implemented=False)])})
        run = self.up.run_check("daily")
        self.assertTrue(any("did not say which improvement" in x for x in run["needs_person"]), run)
        self.ctx.conf["upgrades"]["max_changes"] = 1
        S.write_plan(self.plan, {"edits": [VIEWS_EDIT], "report": S.report([cand("one"), cand("two")])})
        run = self.up.run_check("daily")
        self.assertTrue(any("at most 1 may go live" in x for x in run["needs_person"]), run)
        self.assertEqual(self.stops, [])

    def test_auto_apply_off_waits_for_the_owner(self):
        self.ctx.conf["upgrades"]["auto_apply"] = ["component"]
        S.write_plan(self.plan, {"edits": [VIEWS_EDIT], "report": S.report([cand("views-sum-helper")])})
        run = self.up.run_check("daily")
        self.assertEqual(self.stops, [])
        self.assertEqual(len(run["waiting"]), 1)
        # review 2026-12-10 (U17-NIGHTLY-QUESTIONS): no chat question and no pop-up; a card on the app's home screen
        self.assertEqual(self.msgs("question"), [])
        self.assertFalse([n for n in self.ctx.chat.notifications() if "needs you" in n.get("title", "")])
        cards = self.up.needs_you()
        self.assertEqual([c["key"] for c in cards], ["upgrade-ready"])
        self.assertEqual([(a["url"], a["body"]) for a in cards[0]["actions"]],
                         [("/api/upgrades/answer", {"id": "ready", "choice": "do"}),
                          ("/api/upgrades/answer", {"id": "ready", "choice": "no"})])
        self.assertEqual(self.up.status()["waiting_for_ok"]["title"], "Views sum helper")
        self.assertEqual(self.up.answer("ready", "do")["id"], "ready")
        self.assertTrue(S.wait_until(lambda: self.stops == [3], timeout=60))
        self.assertEqual(self.up.needs_you(), [])

    def test_a_change_that_was_undone_is_not_tried_again(self):
        self.up.record_failure("views-sum-helper", "it was rolled back")
        S.write_plan(self.plan, {"edits": [VIEWS_EDIT], "report": S.report([cand("views-sum-helper")])})
        run = self.up.run_check("daily")
        self.assertEqual(self.stops, [])
        self.assertTrue(any("tried before and undone" in x for x in run["needs_person"]), run)
        self.assertIn("views-sum-helper", S.calls(self.plan)[-1]["prompt"])

    def test_no_repository_means_research_only(self):
        self.ctx.conf["selfupdate"]["repo"] = str(self.base / "missing-repo")
        S.write_plan(self.plan, {"report": S.report([], [repo_entry("x/y")])})
        run = self.up.run_check("daily")
        self.assertTrue(any("not possible right now" in x for x in run["report_only"]), run)
        prompt = S.calls(self.plan)[-1]["prompt"]
        self.assertIn("NO WORKSPACE", prompt)
        self.assertEqual(run["new_repos"], ["x/y"])

    def test_report_from_the_final_text_only(self):
        S.write_plan(self.plan, {"report": S.report([], [repo_entry("t/text")]), "no_report_file": True})
        run = self.up.run_check("daily")
        self.assertEqual(run["new_repos"], ["t/text"])

    def test_internal_runner_stops_a_run_that_takes_too_long(self):
        S.write_plan(self.plan, {"report": S.report(), "sleep": 60})
        cwd = self.base / "research"
        (cwd / "_upgrade").mkdir(parents=True)
        t0 = time.time()
        res = self.up._run_internal("hello", cwd, "u-test", "label", timeout=2)
        self.assertLess(time.time() - t0, 30)
        self.assertFalse(res["ok"])
        self.assertIn("ran longer", res["error"])

    def test_assistant_run_job_hook_is_used_when_present(self):
        seen = {}

        def run_job(**kw):
            seen.update(kw)
            return {"ok": True, "result": "```json\n" + json.dumps(S.report([], [repo_entry("h/k")])) + "\n```"}
        import types
        self.ctx.assistant = types.SimpleNamespace(run_job=run_job, status=lambda: {"running": []})
        run = self.up.run_check("daily")
        self.assertEqual(run["new_repos"], ["h/k"])
        self.assertEqual(seen["permission_mode"], "auto")
        self.assertTrue(seen["restricted"])
        self.assertEqual(seen["tools"], upmod.CLAUDE_TOOLS)
        self.assertEqual(S.calls(self.plan), [])                 # the internal runner was not used

    def test_owner_limit_and_inventory(self):
        self.ctx.conf["upgrades"]["owner_per_day"] = 1
        ok, why = self.up.check_now("owner")
        self.assertTrue(ok, why)
        self.assertTrue(S.wait_until(lambda: self.up.running is None, timeout=90))
        ok, why = self.up.check_now("owner")
        self.assertFalse(ok)
        self.assertIn("at most 1", why)
        inv = self.up.inventory()
        self.assertIn("U17 fake", inv["claude_cli"])
        self.assertEqual(inv["tailscale"], "(test instance)")
        self.assertIn("syncthing_options", inv)
        self.assertTrue(any("working" == m["kind"] for m in self.msgs()))


class ProposalTests(UpgradesCase):
    def ids_by_repo(self):
        return {p["repo"]: pid for pid, p in self.up.proposals().items()}

    def test_third_party_ideas_wait_in_the_report_and_do_it_builds_them(self):
        S.write_plan(self.plan, {"report": S.report([
            cand("use-zstd", cls="third-party", implemented=False, repo="facebook/zstd", title="Zstandard"),
            cand("http-cache", cls="third-party", implemented=False, repo="someone/http-cache", title="Caching")])})
        run = self.up.run_check("daily")
        self.assertEqual(len(run["proposals"]), 2)
        # review 2026-12-10 (U17-NIGHTLY-QUESTIONS): no chat questions, no "Home Cloud needs you" pop-ups, no
        # amber tray (open_questions), no home-screen cards for optional ideas
        self.assertEqual(self.msgs("question"), [])
        self.assertEqual(self.ctx.chat.open_questions(), 0)
        self.assertFalse([n for n in self.ctx.chat.notifications() if "needs you" in n.get("title", "")])
        self.assertEqual(self.up.needs_you(), [])
        self.assertIn("2 proposals", self.summary())
        self.assertIn("ask Claude in the app", self.summary())
        self.assertNotIn("Claude section", self.summary())
        ids = self.ids_by_repo()
        self.assertEqual(sorted(p["id"] for p in self.up.status()["proposals"]), sorted(ids.values()))
        # No -> declined for good (the owner told Claude in the app)
        self.assertEqual(self.up.answer(ids["facebook/zstd"], "no")["choice"], "no")
        self.assertTrue(self.up.seen()["repos"]["facebook/zstd"]["declined"])
        # Do it -> Claude builds it (proposal mode), tests, self-update
        S.write_plan(self.plan, {"edits": [VIEWS_EDIT], "report": S.report([cand("http-cache-built")])})
        self.up.answer(ids["someone/http-cache"], "do")
        self.assertTrue(S.wait_until(lambda: self.stops == [3], timeout=90), self.msgs())
        prompt = S.calls(self.plan)[-1]["prompt"]
        self.assertIn("MODE: PROPOSAL", prompt)
        self.assertIn("someone/http-cache", prompt)
        self.assertIn("Do not add or change any test", prompt)
        props = self.up.proposals()
        states = sorted(p["state"] for p in props.values())
        self.assertTrue(S.wait_until(lambda: sorted(p["state"] for p in self.up.proposals().values())
                                     == ["declined", "done"], timeout=30), states)
        # the declined project is not proposed again
        S.write_plan(self.plan, {"report": S.report([
            cand("use-zstd-again", cls="third-party", implemented=False, repo="facebook/zstd")])})
        self.up.su.pending_file.unlink()
        run = self.up.run_check("daily")
        self.assertEqual(run["proposals"], [])

    def test_unanswered_ideas_expire(self):
        S.write_plan(self.plan, {"report": S.report([cand("idea", cls="third-party", implemented=False,
                                                          repo="a/idea")])})
        self.up.run_check("daily")
        now = time.time()
        self.up.clock = lambda: now + 15 * 86400
        gone = self.up.expire_proposals()
        self.assertEqual(len(gone), 1)
        self.assertEqual(list(self.up.proposals().values())[0]["state"], "expired")
        with self.assertRaises(upmod.HttpError):                 # an expired idea cannot be answered any more
            self.up.answer(gone[0], "do")

    def test_question_of_an_older_version_still_works(self):
        # a "Do it / No" chat question posted before this change can still be answered (and closes the idea)
        msg = self.ctx.chat.post("hub", "question", "Idea from the upgrade check: old", choices=["Do it", "No"])
        props = {"p-old-1": {"id": "p-old-1", "msg_id": msg["id"], "repo": "old/idea", "title": "Old",
                             "plain": "x", "url": "https://github.com/old/idea", "risk": "low",
                             "created": time.time(), "state": "open", "candidate": "old"}}
        self.ctx.state.write_json_atomic(self.up.dir / "proposals.json", props)
        self.ctx.chat.answer(msg["id"], choice="No")
        self.assertEqual(self.up.proposals()["p-old-1"]["state"], "declined")
        self.assertTrue(self.up.seen()["repos"]["old/idea"]["declined"])
        for bad in (("p-old-1", "do"), ("p-none", "no")):
            with self.assertRaises(upmod.HttpError):
                self.up.answer(*bad)
        for bad in (("ready", "maybe"), ("../x", "do"), ("ready", "")):
            with self.assertRaises(upmod.HttpError):
                self.up.answer(*bad)


class RouteTests(unittest.TestCase):
    def setUp(self):
        S.quiet_logging()
        if not S.port_free(S.PORT_HUB):
            self.skipTest(f"port {S.PORT_HUB} is busy")
        self.base = S.fresh_dir("u17routes")
        self.repo = S.make_repo(self.base / "repo")
        self.fake = S.write_fake_claude(self.base / "fake")
        self.plan = S.write_plan(self.base / "plan.json", {"report": S.report([], [repo_entry("r/one")])})
        self._old = os.environ.get("U17_FAKE_CLAUDE_PLAN")
        os.environ["U17_FAKE_CLAUDE_PLAN"] = str(self.plan)

    def tearDown(self):
        if self._old is None:
            os.environ.pop("U17_FAKE_CLAUDE_PLAN", None)
        else:
            os.environ["U17_FAKE_CLAUDE_PLAN"] = self._old
        S.remove_dir(self.base)

    def test_routes_and_cli(self):
        conf = {"selfupdate": {"repo": str(self.repo), "test_patterns": ["u17_e2e_dummy*.py"]},
                "upgrades": {"claude": str(self.fake), "tick_s": 1}}
        with TestHub(self.base / "home", S.PORT_HUB, st=None, modules=["hub.chat", "hub.upgrades"], conf=conf) as h:
            st, body = h.get("/api/upgrades")
            self.assertEqual(st, 200)
            self.assertFalse(body["enabled"])
            self.assertIsNone(body["running"])
            self.assertFalse(body["selfupdate"]["can_apply"])      # not started through the v2 hub.py
            st, _ = h.post("/api/upgrades/check", {}, headers={"X-HUB": None})
            self.assertEqual(st, 403)
            st, body = h.post("/api/upgrades/check", {})
            self.assertEqual((st, body["started"]), (200, True), body)
            self.assertTrue(S.wait_until(lambda: h.get("/api/upgrades")[1]["last_run"], timeout=90))
            st, body = h.get("/api/upgrades/report")
            self.assertEqual(st, 200)
            self.assertIn("Upgrade check", body["markdown"])
            self.assertEqual(body["runs"][0]["new_repos"], ["r/one"])
            st, body = h.get("/api/upgrades/seen")
            self.assertEqual(body["repos"][0]["full_name"], "r/one")
            self.assertTrue(body["repos"][0]["new"])
            self.assertEqual(h.get("/api/upgrades/report?date=2026-13")[0], 400)
            self.assertEqual(h.get("/api/upgrades/report?date=2001-01-01")[0], 404)
            st, body = h.post("/api/upgrades/stop", {})
            self.assertEqual((st, body["stopped"]), (200, False))
            msgs = h.get("/api/chat")[1]["messages"]
            self.assertTrue(any(m["text"].startswith("Upgrade check:") for m in msgs))
            self.assertFalse(any(m["kind"] == "question" for m in msgs))
            # review 2026-12-10: the owner's answers go through /api/upgrades/answer (app card, Claude in the app)
            st, _ = h.post("/api/upgrades/answer", {"id": "ready", "choice": "do"}, headers={"X-HUB": None})
            self.assertEqual(st, 403)
            self.assertEqual(h.post("/api/upgrades/answer", {"id": "ready", "choice": "do"})[0], 404)
            self.assertEqual(h.post("/api/upgrades/answer", {"id": "ready", "choice": "maybe"})[0], 400)
            self.assertEqual(h.post("/api/upgrades/answer", {"id": "p-nothing-here", "choice": "no"})[0], 404)
            # hubtool, as Claude in the app runs it
            rc, out = run_hubtool(["upgrades"])
            self.assertEqual(rc, 0, out)
            self.assertIn("Last check:", out)
            self.assertIn("No open ideas", out)
            rc, out = run_hubtool(["upgrades", "report"])
            self.assertEqual(rc, 0, out)
            self.assertIn("Upgrade check", out)
            rc, out = run_hubtool(["upgrades", "do", "ready"], {"HOMECLOUD_UPGRADE": "1"})
            self.assertEqual(rc, 1)
            self.assertIn("not allowed for the upgrade check", out)
            rc, out = run_hubtool(["upgrades", "no", "p-x"], {"HOMECLOUD_RUN_ID": "r-20261210-120000-abcd"})
            self.assertIn("not allowed for the automatic doctor", out)
            rc, out = run_hubtool(["upgrades", "do", "ready"], {"HOMECLOUD_ASSISTANT_SESSION": "s-u17"})
            self.assertEqual(rc, 1)
            self.assertIn("no tested update is waiting", out)
            self.assertEqual(run_hubtool(["upgrades", "do", "../x"], {"HOMECLOUD_ASSISTANT_SESSION": "s-u17"})[0], 1)
            self.assertEqual(run_hubtool(["upgrades", "install", "x"]), (1, "not allowed"))
            ctx = h.ctx
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(upmod.cli_upgrades(["upgrades", "status"], ctx), 0)
            self.assertEqual(upmod.cli_upgrades(["upgrades", "seen"], ctx), 0)
            self.assertEqual(upmod.cli_upgrades(["upgrades", "report"], ctx), 0)
            self.assertEqual(upmod.cli_upgrades(["upgrades", "bogus"], ctx), 2)
        self.assertIn("r/one", buf.getvalue())
        # the same through `hub.py <command>` (module CLI dispatch)
        rc, out = run_cli(self.base / "home", ["upgrades", "seen"])
        self.assertEqual(rc, 0, out)
        self.assertIn("r/one", out)
        rc, out = run_cli(self.base / "home", ["selfupdate", "status"])
        self.assertEqual(rc, 0, out)
        self.assertIn('"can_apply": false', out)


if __name__ == "__main__":
    unittest.main()
