"""U16 docs (Home Cloud v2 H15.4 / H16.5): SERVER-APPS.md gains rule 16 (a change never reloads the whole page, with
livepatch.js) and rule 17 (Claude inside an app goes through Home Cloud's Claude), plus the sections "Changing a page
without reloading" and "Claude inside an app" (with the plain-words diagnosis). APPLICATIONS-CLAUDE.md is rebuilt from
it with U8's own builder.

Proven here:
  - only text was ADDED to the U8 text (every earlier line is still there, in order), and U8's checklist proofs remain;
  - U8's own format / secret / markdown / manifest / example-app checks pass on the U16 files (U8's test module is
    loaded read-only and pointed at the U16 files; the example app runs on 127.0.0.1:19366);
  - APPLICATIONS-CLAUDE.md equals U8's builder output for the U16 SERVER-APPS.md;
  - the rules are numbered 1-17 and the assistant's CLAUDE.md points at the right rule;
  - the names rule 16 gives (manifest and wait routes, module paths, exports, data-lp-key, saveAll) are the ones
    livepatch.js really uses (U15's copy, read only);
  - the bridge example of "Claude inside an app" really works: it is run against a test hub (127.0.0.1:19364) with the
    fake claude and gets the answer, continues the same conversation and is refused for an unknown app.
"""
from __future__ import annotations

import difflib
import importlib.util
import os
import re
import sys
import time
import unittest
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import u16_support as S  # noqa: E402
from hub import testkit  # noqa: E402

UNIT = S.CODE_ROOT.parent                                    # v2\U16
TEMPLATES = S.CODE_ROOT / "templates"
SERVER_APPS = TEMPLATES / "SERVER-APPS.md"
CLAUDE_MD = TEMPLATES / "APPLICATIONS-CLAUDE.md"
ASSISTANT_MD = TEMPLATES / "assistant-CLAUDE.md"
U16_DOCS = [UNIT / "ServerHub" / "docs" / "INTERFACES-v2-U16.md", UNIT / "UNIT-REPORT.md"]
U8 = Path(r"C:\Users\princ\ServerBuild\U8-docs")
U8_TESTS = U8 / "tests" / "u8_docs.py"
U8_BUILDER = U8 / "build_applications_claude.py"
V1_TEMPLATES = Path(r"C:\Users\princ\ServerBuild\hub-integrated\ServerHub\templates")
# v2 integration (2026-12-10): the hub serves its own copy of U15's livepatch.js at /web/lib/livepatch.js
LIVEPATCH = Path(__file__).resolve().parent.parent / "web" / "lib" / "livepatch.js"
PORT_BRIDGE = 19364
PORT_EXAMPLE = 19366


def text(p: Path) -> str:
    return p.read_text(encoding="utf-8")


def rules_block(s: str) -> str:
    return s[s.index("<!-- rules:begin -->"):s.index("<!-- rules:end -->")]


def rule(s: str, n: int) -> str:
    """The text of rule n (up to the next rule or the end of the block), on one line."""
    block = rules_block(s)
    m = re.search(rf"^{n}\. (.*?)(?=^\d+\. |\Z)", block, re.S | re.M)
    return re.sub(r"\s+", " ", m.group(1)) if m else ""


def fenced_after(s: str, heading: str, lang: str) -> str:
    i = s.index(heading)
    return re.compile(r"```" + lang + r"\n(.*?)\n```", re.S).search(s, i).group(1)


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class RulesTest(unittest.TestCase):
    def test_rules_are_numbered_1_to_17(self):
        nums = [int(x) for x in re.findall(r"^(\d+)\. \*\*", rules_block(text(SERVER_APPS)), re.M)]
        self.assertEqual(nums, list(range(1, 18)))

    def test_rule_16_no_reload(self):
        r = rule(text(SERVER_APPS), 16)
        for must in ("never reloads the whole page", "`livepatch.js`", "`http://asus:8790/web/lib/livepatch.js`",
                     "no CORS", "`GET /api/ui/manifest`", "`GET /api/ui/wait?since=<hash>`", "at most 25 s",
                     "`/app/features/<name>/<hash>/index.js`", "`meta`", "`mount(el, api, prevState)`", "`unmount()`",
                     "`handover()`", "`data-lp-key`", "Never call `location.reload()`", "only while the page is hidden",
                     "`lp.saveAll()`", "`shell.js`"):
            self.assertIn(must, r)

    def test_rule_17_claude_inside_an_app(self):
        r = rule(text(SERVER_APPS), 17)
        for must in ("Home Cloud's Claude", "Never call `claude -p` with no tools", "forgets what was said",
                     "`http://127.0.0.1:8790/api/assistant/send`", "`X-HUB: 1`", "`session`", "`text`", "`app`",
                     "every later message", "`GET http://127.0.0.1:8790/api/assistant/poll?session=<id>&after=<seq>&wait=20`",
                     "remembers the whole conversation", "read tools", "`--resume`", "effort high",
                     "the last `result` message"):
            self.assertIn(must, r)
        s = text(SERVER_APPS)
        diag = s[s.index("## Claude inside an app"):s.index("## Where to look when something is wrong")]
        for must in ("same model", "**No tools.**", "**No memory.**", "**Too little context.**",
                     "**One shot in a strict format.**", "**No notes about the app.**", "`turn_end`", "`result`",
                     "/api/assistant/stop", "gateway gives up after 120 s"):
            self.assertIn(must, diag)

    def test_assistant_claude_md_points_at_rule_16(self):
        md = text(ASSISTANT_MD)
        self.assertIn("SERVER-APPS.md, rule 16", md)
        self.assertIn("never reloads the whole page", rule(text(SERVER_APPS), 16))

    def test_only_added_to_the_v1_text(self):
        if not (V1_TEMPLATES / "SERVER-APPS.md").is_file():
            self.skipTest("the v1 (integrated) templates are not on this PC")
        for name in ("SERVER-APPS.md", "APPLICATIONS-CLAUDE.md"):
            old = text(V1_TEMPLATES / name).splitlines()
            new = text(TEMPLATES / name).splitlines()
            removed = [l for l in difflib.ndiff(old, new) if l.startswith("- ")]
            self.assertEqual(removed, [], f"{name}: earlier lines changed or removed")
            self.assertGreater(len(new), len(old), name)

    def test_u8_checklist_proofs_remain(self):
        if not U8_TESTS.is_file():
            self.skipTest("U8's docs unit is not on this PC")
        u8 = load("u16_u8_docs_rows", U8_TESTS)
        n = 0
        for rid, _req, rel, _where, proof in u8.checklist_rows():
            if not rel.startswith("ServerHub/templates/"):
                continue
            pm = re.fullmatch(r"``\s(.+)\s``", proof)
            if not pm:
                continue
            n += 1
            self.assertIn(u8.norm(pm.group(1)), u8.norm(text(UNIT / rel)), f"{rid}: proof text gone from {rel}")
        self.assertGreater(n, 20)

    def test_applications_claude_md_is_u8_builder_output(self):
        if not U8_BUILDER.is_file():
            self.skipTest("U8's builder is not on this PC")
        b = load("u16_u8_builder", U8_BUILDER)
        b.TEMPLATES = TEMPLATES
        self.assertEqual(text(CLAUDE_MD), b.build(), "stale: run _tools\\u16_build_applications_claude.py")
        self.assertIn(rules_block(text(SERVER_APPS)), text(CLAUDE_MD))


class U8ChecksOnU16Test(unittest.TestCase):
    """U8's own acceptance checks, run on the U16 files."""

    @classmethod
    def setUpClass(cls):
        if not U8_TESTS.is_file():
            raise unittest.SkipTest("U8's docs unit is not on this PC")
        u8 = load("u16_u8_docs", U8_TESTS)
        u8.TEMPLATES = TEMPLATES
        u8.SERVER_APPS = SERVER_APPS
        u8.CLAUDE_MD = CLAUDE_MD
        u8.DELIVERABLES = [SERVER_APPS, CLAUDE_MD, ASSISTANT_MD]
        u8.SCANNED = u8.DELIVERABLES + [p for p in U16_DOCS if p.exists()]
        u8.EXAMPLE_PORT = PORT_EXAMPLE
        cls.u8 = u8

    def run_u8(self, name):
        case = self.u8.Docs(name)
        res = unittest.TestResult()
        case.run(res)
        problems = [f"{t}: {tb[-1500:]}" for t, tb in res.failures + res.errors]
        self.assertEqual(problems, [], name)
        self.assertEqual(res.skipped, [], name)

    def test_encoding_ascii_lf_no_bom(self):
        self.run_u8("test_encoding_ascii_lf_no_bom")

    def test_markdown_structure(self):
        self.run_u8("test_markdown_structure")

    def test_no_secrets_and_no_open_notes(self):
        self.run_u8("test_no_secrets")

    def test_no_dropped_credential_steps(self):
        self.run_u8("test_no_dropped_credential_steps")

    def test_imports_server_apps(self):
        self.run_u8("test_claude_md_imports_server_apps")

    def test_manifest_examples_valid(self):
        self.run_u8("test_manifest_examples_valid")

    def test_example_app_runs(self):
        self.run_u8("test_example_app_runs")

    def test_the_checks_really_read_the_u16_files(self):
        """Failure path: a broken copy of the U16 SERVER-APPS.md (a trailing space, a code span over two lines, a tab)
        makes U8's checks fail, so the passes above are about these files."""
        bad = S.fresh_dir("docs-bad") / "SERVER-APPS.md"
        s = text(SERVER_APPS).replace("## Claude inside an app\n", "## Claude inside an app \n`open\nspan`\n\t\n", 1)
        bad.write_bytes(s.encode("utf-8"))
        old = (self.u8.SERVER_APPS, self.u8.DELIVERABLES)
        self.u8.SERVER_APPS, self.u8.DELIVERABLES = bad, [bad]
        try:
            for name, want in (("test_markdown_structure", "trailing space"), ("test_encoding_ascii_lf_no_bom", "tab")):
                res = unittest.TestResult()
                self.u8.Docs(name).run(res)
                self.assertEqual(len(res.failures), 1, name)
                self.assertIn(want, res.failures[0][1])
        finally:
            self.u8.SERVER_APPS, self.u8.DELIVERABLES = old
            S.remove_dir(bad.parent)


class LivepatchNamesTest(unittest.TestCase):
    def test_rule_16_names_match_livepatch_js(self):
        if not LIVEPATCH.is_file():
            self.skipTest("U15's livepatch.js is not on this PC")
        js = text(LIVEPATCH)
        for must in ("manifestUrl: '/api/ui/manifest'", "'/api/ui/wait?since='", "'/app/features/' + name + '/' + hash + '/index.js'",
                     "export function mount(el, api, prevState)", "export function unmount()", "export function handover()",
                     "export const meta", "data-lp-key", "saveAll()", "location.reload() is never called",
                     "only while hidden", "export class LivePatch"):
            self.assertIn(must, js)
        shell = fenced_after(text(SERVER_APPS), "## Changing a page without reloading", "js")
        self.assertIn("import {LivePatch} from './lib/livepatch.js';", shell)
        for opt in re.findall(r"^\s+(\w+): ", shell, re.M):
            self.assertRegex(js, rf"\n  {opt}: ", f"livepatch.js has no option {opt}")


class BridgeExampleTest(unittest.TestCase):
    """The Python example of "Claude inside an app", run as written against a test hub with the fake claude."""

    def setUp(self):
        if not S.port_free(PORT_BRIDGE):
            self.skipTest(f"port {PORT_BRIDGE} is in use")
        self.home = S.fresh_dir("bridge")
        self.fake = S.fresh_dir("bridge-fake")
        self._old = os.environ.get("U16_FAKE_DIR")
        os.environ["U16_FAKE_DIR"] = str(self.fake)
        self.h = testkit.TestHub(self.home, PORT_BRIDGE, st=testkit.FakeST(), modules=["hub.assistant"],
                                 conf={"assistant": {"claude": str(S.FAKE_CLAUDE), "turn_timeout_s": 60}})
        self.h.start()
        code = fenced_after(text(SERVER_APPS), "## Claude inside an app", "python")
        self.assertIn('HUB = "http://127.0.0.1:8790"', code)
        self.ns: dict = {"__name__": "bridge_example"}
        exec(compile(code.replace('"http://127.0.0.1:8790"', f'"http://127.0.0.1:{PORT_BRIDGE}"'),
                     "SERVER-APPS.md bridge example", "exec"), self.ns)

    def tearDown(self):
        self.h.stop()
        if self._old is None:
            os.environ.pop("U16_FAKE_DIR", None)
        else:
            os.environ["U16_FAKE_DIR"] = self._old
        S.remove_dir(self.home)
        S.remove_dir(self.fake)

    def answer(self, session, turn, after=0):
        text_, end = "", time.time() + 30
        while time.time() < end:
            _events, after, finished, final = self.ns["read_answer"](session, turn, after)
            text_ += final
            if finished:
                return text_, after
        self.fail("the answer did not come")

    def test_the_example_asks_continues_and_is_refused_for_an_unknown_app(self):
        sid, turn = self.ns["ask_claude"]("Hello from an app")
        self.assertEqual(turn, 1)
        got, after = self.answer(sid, turn)
        self.assertEqual(got, "You said: Hello from an app. This is message 1 of our conversation.")
        sid2, turn2 = self.ns["ask_claude"]("And once more", sid)
        self.assertEqual((sid2, turn2), (sid, 2))
        got2, _ = self.answer(sid, turn2, after)
        self.assertEqual(got2, "You said: And once more. This is message 2 of our conversation.")
        calls = S.read_calls(self.fake)
        self.assertEqual(S.argval(calls[1]["argv"], "--resume"), sid)          # the same Claude conversation
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.ns["ask_claude"]("hi", None, "no-such-app")
        self.assertEqual(e.exception.code, 400)
        e.exception.close()


if __name__ == "__main__":
    unittest.main()
