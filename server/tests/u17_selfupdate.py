"""U17: the self-update's guard, gates, apply/restore, finish and repository commit (hub\\selfupdate.py).

Everything happens in temp folders under _tmp\\u4tests (or %HUB_TEST_TMP%): a temp copy of the hub code plays the
"live" code, a temp repository plays C:\\Users\\princ\\ServerBuild\\repo, a local bare repository plays GitHub.
"""
from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import sys
import time
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import u17_support as S

from hub import LIVE_HOME
from hub import chat as chatmod
from hub import selfupdate as su_mod
from hub.selfupdate import SelfUpdate, SelfUpdateError, code_files, line_problems, never_reason


def load_boot(code_root: Path):
    spec = importlib.util.spec_from_file_location(f"u17boot_{os.getpid()}_{time.time_ns()}", str(code_root / "hub.py"))
    m = importlib.util.module_from_spec(spec)
    saved = list(sys.path)
    try:
        spec.loader.exec_module(m)
    finally:
        sys.path[:] = saved
    return m


def append_text(p: Path, text: str) -> None:
    raw = p.read_bytes().decode("utf-8")
    nl = "\r\n" if "\r\n" in raw else "\n"
    p.write_bytes((raw + text.replace("\n", nl)).encode("utf-8"))


def replace_text(p: Path, old: str, new: str) -> None:
    raw = p.read_bytes().decode("utf-8")
    if "\r\n" in raw:
        old, new = old.replace("\n", "\r\n"), new.replace("\n", "\r\n")
    assert old in raw, f"{old!r} not in {p}"
    p.write_bytes(raw.replace(old, new, 1).encode("utf-8"))


HARMLESS = "\n\ndef u17_harmless_helper(values):\n    \"\"\"Sum a list (added by a test).\"\"\"\n    return sum(values)\n"


class GuardTests(unittest.TestCase):
    """The never-automatic list and the line checks, enforced in code."""

    def test_never_automatic_paths(self):
        for rel in ("hub.py", "hub/selfupdate.py", "hub/upgrades.py", "templates/upgrades-prompt.md", "hub/fence.py",
                    "hub/web.py", "hub/config.py", "hub/engine_marker.py", "hub/massdelete.py", "hub/tsserve.py",
                    "hub/assistant.py", "hub/doctor.py", "hubtool.py", "templates/stignore-files.txt",
                    "templates/agent.ps1", "hub/__init__.py", "HUB/Fence.py", "hub/files.py", "HUB/Files.py"):
            self.assertTrue(never_reason(rel), rel)
        for rel in ("hub/data/x.py", "web/secrets/a.js", "hub/apps.json", "docs/config.json", "hub/launcher.py"):
            self.assertTrue(never_reason(rel), rel)
        self.assertIn("outside", never_reason("tests/u4_x.py"))
        self.assertIn("outside", never_reason("state/x.json"))
        for rel in ("hub/st.py", "hub/views.py", "hub/compress.py", "web/app.js", "docs/INTERFACES.md",
                    "templates/upgrades-notes.md"):
            self.assertEqual(never_reason(rel), "", rel)

    def test_guard_tokens_on_added_and_removed_lines(self):
        old = b"def f():\n    return 1\n"
        self.assertEqual(line_problems("hub/views.py", old, old + b"\ndef g():\n    return 2\n"), [])
        for line, why in ((b"    h['X-HUB'] = '1'\n", "X-HUB"), (b"    lease = 5\n", "fence"),
                          (b"    port = 8770\n", "trading apps' ports"), (b"    p = 'C:/x/data/y'\n", "data"),
                          (b"    mode = 'bypassPermissions'\n", "tool restrictions"),
                          (b"    srv.bind(('0.0.0.0', 1))\n", "beyond this computer"),
                          (b"    cap = 'maxSendKbps'\n", "bandwidth"), (b"    a = 'apps.json'\n", "launcher"),
                          (b"    tailscale_up()\n", "Tailscale")):
            probs = line_problems("hub/views.py", old, old + line)
            self.assertTrue(any(why in p for p in probs), (line, probs))
        # a removed guard line counts too
        probs = line_problems("hub/views.py", b"x = 1\nif not local_only(req):\n    raise X\n", b"x = 1\n")
        self.assertTrue(any("gateway and local-only" in p for p in probs), probs)

    def test_capabilities_on_added_code_lines(self):
        old = b"import json\n"
        bad = {b"import subprocess\n": "starting other programs", b"os.startfile('x')\n": "starting other programs",
               b"import urllib.request\n": "network", b"from socket import socket\n": "network",
               b"import ctypes\n": "Windows internals", b"import winreg\n": "Windows internals",
               b"shutil.rmtree(p)\n": "deleting", b"p.unlink()\n": "deleting", b"p.write_text('x')\n": "writing",
               b"eval(code)\n": "built at run time", b"importlib.import_module(n)\n": "built at run time",
               b"x = base64.b64decode(s)\n": "built at run time", b"root = 'C:\\\\Users\\\\x'\n": "fixed folders",
               b"home = Path.home()\n": "fixed folders", b"u = 'https://example.com/x'\n": "internet",
               b"el.innerHTML = s\n": "page content"}
        for line, why in bad.items():
            probs = line_problems("hub/views.py", old, old + line)
            self.assertTrue(any(why in p for p in probs), (line, probs))
        # fine: loopback addresses, the same words in a document, a removed capability line
        self.assertEqual(line_problems("hub/views.py", old, old + b"u = 'http://127.0.0.1:19370/api'\n"), [])
        self.assertEqual(line_problems("docs/NOTES.md", b"", b"We do not use subprocess here.\n"), [])
        self.assertEqual(line_problems("hub/views.py", b"import json\nimport subprocess\n", b"import json\n"), [])
        # new tests: the narrower test list
        self.assertTrue(line_problems("tests/u17_new.py", None, b"import subprocess\n", su_mod.TEST_CAPABILITY_TOKENS))
        self.assertTrue(line_problems("tests/u17_new.py", None, b"x = 'C:\\\\Users\\\\princ\\\\Cloud'\n",
                                      su_mod.TEST_CAPABILITY_TOKENS))
        self.assertEqual(line_problems("tests/u17_new.py", None, b"import tempfile, unittest\n",
                                       su_mod.TEST_CAPABILITY_TOKENS), [])

    def test_writing_files_in_every_spelling_is_refused(self):
        # review 2026-12-10 (U17-CAPABILITY-OPEN-WRITE): open(..., "w"), io.open, Path.open, shutil.copy*, aliases
        old = b"import os\nimport shutil\nfrom pathlib import Path\n"
        bad = [b"f = open(p, 'w')\n", b"f = open(p, mode='a')\n", b"f = open(p, 'r+b')\n", b"f = open(p, m)\n",
               b"f = io.open(p, 'wb')\n", b"f = codecs.open(p, 'w', 'utf-8')\n", b"f = Path(p).open('w')\n",
               b"f = p.open(mode='x')\n", b"shutil.copy(a, b)\n", b"shutil.copy2(a, b)\n", b"shutil.copyfile(a, b)\n",
               b"shutil.copytree(a, b)\n", b"os.truncate(p, 0)\n", b"p.touch()\n", b"p.replace(q)\n",
               b"import os as o\no.remove(p)\n", b"from shutil import copy2 as c\nc(a, b)\n",
               b"from os import remove\nremove(p)\n", b"getattr(os, name)(p)\n", b"getattr(p, 'unlink')()\n",
               b"w = open\nw(p, 'w')\n", b"x = os.__dict__\n", b"g = globals()\n", b"import builtins\n",
               b"f = os.fdopen(fd, 'w')\n", b"z = zipfile.ZipFile(p, 'w')\n", b"f = open(\n    p,\n    'w')\n",
               b"import nt\nnt.remove(p)\n", b"h = logging.FileHandler(p)\n", b"import sys\nm = sys.modules\n"]
        for add in bad:
            with self.subTest(add=add):
                probs = line_problems("hub/views.py", old, old + add)
                self.assertTrue(any("writing files" in p or "built at run time" in p for p in probs), probs)
        fine = [b"f = open(p)\n", b"f = open(p, 'rb')\n", b"f = open(p, encoding='utf-8')\n",
                b"f = Path(p).open(encoding='utf-8')\n", b"t = s.replace('a', 'b')\n", b"r = re.compile('x')\n",
                b"d = dt.replace(tzinfo=None)\n", b"n = getattr(obj, 'name', None)\n", b"f = open('weights.json')\n",
                b"x = os.path.join(a, b)\n", b"st = os.stat(p)\n"]
        for add in fine:
            with self.subTest(add=add):
                self.assertEqual(line_problems("hub/views.py", old, old + add), [])
        # an old line is never flagged again, only what a change adds
        self.assertEqual(line_problems("hub/views.py", old + b"shutil.copy(a, b)\n",
                                       old + b"shutil.copy(a, b)\nx = 1\n"), [])
        # Python that does not parse cannot be checked
        probs = line_problems("hub/views.py", old, old + b"def broken(:\n")
        self.assertTrue(any("cannot be checked" in p for p in probs), probs)

    def test_secrets_and_binary(self):
        token = b"ghp_" + b"A1b2C3d4" * 5
        probs = line_problems("hub/views.py", b"", b"KEY_FOR_TESTS = '" + token + b"'\n")
        self.assertTrue(any("secret" in p for p in probs), probs)
        probs = line_problems("web/logo.bin", b"", b"\xff\xfe\x00binary")
        self.assertTrue(any("binary" in p for p in probs), probs)

    def test_options_whitelist(self):
        base = {"server": {"copiers": 0, "maxSendKbps": 4000}, "pc": {}, "folder": {"rescanIntervalS": 3600}}
        p, ch = su_mod.options_problems(base, {"server": {"copiers": 2, "maxSendKbps": 4000}, "pc": {},
                                               "folder": {"rescanIntervalS": 7200}})
        self.assertEqual(p, [])
        self.assertEqual(sorted(ch), ["copiers", "rescanIntervalS"])
        p, _ = su_mod.options_problems(base, {"server": {"copiers": 0, "maxSendKbps": 8000}, "pc": {},
                                              "folder": {"rescanIntervalS": 3600}})
        self.assertTrue(p and "maxSendKbps" in p[0])

    def test_options_snapshot_reads_hub_st(self):
        snap = su_mod.options_snapshot(S.CODE_ROOT, S.PYTHON)
        self.assertEqual(snap["server"]["maxSendKbps"], 4000)
        self.assertIn("rescanIntervalS", snap["folder"])
        self.assertIn("reconnectionIntervalS", snap["pc"])

    def test_local_remote(self):
        for u in (r"C:\x\bare.git", r"\\server\share\r.git", "file:///C:/x/r.git", "/c/x/r.git"):
            self.assertTrue(su_mod.local_remote(u), u)
        for u in ("https://github.com/o/r.git", "git@github.com:o/r.git", "ssh://git@github.com/o/r", "origin", ""):
            self.assertFalse(su_mod.local_remote(u), u)


class SelfUpdateCase(unittest.TestCase):
    """A temp "live" code folder, a temp repository with the same code, a test-instance ctx with the chat."""
    git_repo = False

    def setUp(self):
        S.quiet_logging()
        self.base = S.fresh_dir("u17su")
        self.live = S.copy_code(self.base / "live")
        self.repo = S.make_repo(self.base / "repo")
        self.bare = self.base / "remote.git"
        if self.git_repo:
            if not S.GIT.is_file():
                self.skipTest(f"{S.GIT} is not installed")
            S.git_init(self.repo, self.base, self.bare)
        self.home = self.base / "home"
        conf = {"selfupdate": {"repo": str(self.repo), "test_patterns": ["u17_e2e_dummy*.py"]}}
        if self.git_repo:
            conf["tools"] = {"git": str(S.GIT)}
        self.ctx = S.make_ctx(self.home, conf)
        chatmod.start(self.ctx)
        self.stops = []
        self.su = SelfUpdate(self.ctx, stopper=self.stops.append)
        self.su.code_root = self.live
        self.orig = code_files(self.live)

    def tearDown(self):
        S.remove_dir(self.base)

    def msgs(self, kind=None):
        return [m for m in self.ctx.chat.recent(50) if kind is None or m["kind"] == kind]

    def make_tested_work(self, edit=None):
        """A workspace with `edit(work)` applied, checked and tested; returns (stamp, work, check, tests)."""
        stamp = self.su.new_stamp()
        work = self.su.prepare_workspace(stamp)
        if edit:
            edit(work)
        chk = self.su.check(work)
        tests = self.su.run_tests(work)
        return stamp, work, chk, tests


class WorkspaceTests(SelfUpdateCase):
    def test_repo_rules_for_test_instances(self):
        self.ctx.conf["selfupdate"]["repo"] = ""
        with self.assertRaises(SelfUpdateError):
            self.su.repo()
        for bad in (su_mod.REAL_REPO, su_mod.REAL_REPO + r"\server", r"C:\Users\princ\ServerBuild"):
            self.ctx.conf["selfupdate"]["repo"] = bad
            with self.assertRaises(SelfUpdateError, msg=bad):
                self.su.repo()
        self.ctx.conf["selfupdate"]["repo"] = "relative\\repo"
        with self.assertRaises(SelfUpdateError):
            self.su.repo()

    def test_prepare_workspace_needs_h18_layout(self):
        shutil.rmtree(self.repo / "server" / "tests")
        with self.assertRaises(SelfUpdateError):
            self.su.prepare_workspace(self.su.new_stamp())
        with self.assertRaises(SelfUpdateError):
            self.su.prepare_workspace("../../evil")

    def test_clean_workspace_changes_nothing(self):
        work = self.su.prepare_workspace(self.su.new_stamp())
        self.assertTrue((work / "server" / "hub" / "selfupdate.py").is_file())
        self.assertTrue((work / "_upgrade").is_dir())
        chk = self.su.check(work)
        self.assertEqual((chk["added"], chk["changed"], chk["removed"], chk["problems"]), ([], [], [], []))
        self.assertTrue(chk["notes"])

    def test_check_accepts_a_small_hub_code_change(self):
        work = self.su.prepare_workspace(self.su.new_stamp())
        append_text(work / "server" / "hub" / "views.py", HARMLESS)
        chk = self.su.check(work)
        self.assertEqual(chk["problems"], [])
        self.assertEqual(chk["changed"], ["hub/views.py"])
        self.assertEqual(chk["workspace_changes"]["changed"], ["server/hub/views.py"])

    def test_new_tests_are_never_added_automatically(self):
        # review 2026-12-10 (U17-GATE-ESCAPE): even a harmless-looking new test needs a person (it would run in the
        # gate with the hub's rights); so does new test data
        work = self.su.prepare_workspace(self.su.new_stamp())
        append_text(work / "server" / "hub" / "views.py", HARMLESS)
        (work / "server" / "tests" / "u17_e2e_dummy_extra.py").write_text(
            "import unittest\n\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(1)\n",
            encoding="utf-8")
        (work / "server" / "testdata").mkdir(exist_ok=True)
        (work / "server" / "testdata" / "u17_new.json").write_text("{}", encoding="utf-8")
        probs = "\n".join(self.su.check(work)["problems"])
        self.assertIn("server/tests/u17_e2e_dummy_extra.py: a new test was added", probs)
        self.assertIn("server/testdata/u17_new.json: a new test was added", probs)

    def test_published_desktop_app_is_never_part_of_an_update(self):
        # integration: web\dl (the desktop app download) is build output - not compared, never copied, never changed
        work = self.su.prepare_workspace(self.su.new_stamp())
        self.assertTrue((self.live / "web" / "dl" / "app.json").is_file())
        self.assertFalse(any(r.startswith("web/dl/") for r in code_files(self.live)))
        (self.live / "web" / "dl" / "app.json").write_text('{"version": "9.9.9"}', encoding="utf-8")
        self.assertEqual(self.su.check(work)["problems"], [])         # a newer live download is not "drift"
        append_text(work / "server" / "web" / "dl" / "install.ps1", "\n# changed by a test\n")
        chk = self.su.check(work)
        self.assertTrue(any("server/web/dl/install.ps1" in p and "build output" in p for p in chk["problems"]),
                        chk["problems"])
        self.assertEqual((chk["added"], chk["changed"], chk["removed"]), ([], [], []))

    def test_check_refuses_never_automatic_and_test_edits(self):
        work = self.su.prepare_workspace(self.su.new_stamp())
        append_text(work / "server" / "hub" / "fence.py", HARMLESS)
        append_text(work / "server" / "tests" / "u17_e2e_dummy_test.py", "\n# changed\n")
        (work / "README.md").write_text("changed\n", encoding="utf-8")
        (work / "server" / "tests" / "u17_new_bad.py").write_text("import subprocess\n", encoding="utf-8")
        probs = "\n".join(self.su.check(work)["problems"])
        self.assertIn("hub/fence.py: never changed automatically", probs)
        self.assertIn("an existing test was changed", probs)
        self.assertIn("README.md: outside the hub code", probs)
        self.assertIn("u17_new_bad.py: a new test was added", probs)

    def test_check_refuses_when_live_code_differs_from_the_repository(self):
        append_text(self.live / "hub" / "views.py", "\n# hand edit on the server\n")
        work = self.su.prepare_workspace(self.su.new_stamp())
        probs = self.su.check(work)["problems"]
        self.assertTrue(any("live hub code and the repository differ" in p for p in probs), probs)

    def test_syncthing_options_whitelist_in_hub_st(self):
        work = self.su.prepare_workspace(self.su.new_stamp())
        st = work / "server" / "hub" / "st.py"
        replace_text(st, '"rescanIntervalS": 3600', '"rescanIntervalS": 7200')
        chk = self.su.check(work)
        self.assertEqual(chk["problems"], [])
        self.assertEqual(chk["options_changed"], ["rescanIntervalS"])
        replace_text(st, '"maxConflicts": 10', '"maxConflicts": 20')
        probs = self.su.check(work)["problems"]
        self.assertTrue(any("maxConflicts" in p for p in probs), probs)
        replace_text(st, '"maxSendKbps": int(max_kbps)', '"maxSendKbps": int(max_kbps) * 2')
        probs = "\n".join(self.su.check(work)["problems"])
        self.assertIn("bandwidth caps", probs)
        self.assertIn("maxSendKbps", probs)

    def test_run_tests_pass_fail_and_nothing_ran(self):
        stamp, work, chk, tests = self.make_tested_work(lambda w: append_text(w / "server" / "hub" / "views.py", HARMLESS))
        self.assertTrue(tests["ok"], tests)
        self.assertGreaterEqual(tests["ran"], 1)
        (work / "server" / "tests" / "u17_e2e_dummy_fail.py").write_text(
            "import unittest\n\n\nclass T(unittest.TestCase):\n    def test_fails(self):\n        self.fail('no')\n",
            encoding="utf-8")
        bad = self.su.run_tests(work)
        self.assertFalse(bad["ok"])
        self.assertIn("FAILED", bad["suites"][0]["result"])
        none = self.su.run_tests(work, patterns=["u99_nothing*.py"])
        self.assertFalse(none["ok"])
        self.assertIn("no test ran", none["suites"][-1]["result"])

    def test_run_tests_environment_is_staged(self):
        env = self.su.test_env(self.su.prepare_workspace(self.su.new_stamp()))
        self.assertEqual(env["HUB_STAGING"], "1")
        for k in ("LOCALAPPDATA", "APPDATA", "TEMP", "TMP"):
            self.assertTrue(env[k].startswith(str(self.su.stage)), k)
        self.assertNotIn("U17_REAL_CLAUDE", env)


class ApplyTests(SelfUpdateCase):
    def test_apply_needs_the_tested_digest(self):
        stamp, work, chk, tests = self.make_tested_work(lambda w: append_text(w / "server" / "hub" / "views.py", HARMLESS))
        res = self.su.apply(work, stamp, "t", tested_digest="0" * 20)
        self.assertFalse(res["applied"])
        self.assertIn("tested again", res["why"])
        self.assertEqual(self.stops, [])
        self.assertEqual(code_files(self.live), self.orig)

    def test_apply_puts_it_live_and_the_bootstrapper_restores_it(self):
        def edit(w):
            append_text(w / "server" / "hub" / "views.py", HARMLESS)
            (w / "server" / "docs" / "U17-NOTE.md").write_text("note\n", encoding="utf-8")
        stamp, work, chk, tests = self.make_tested_work(edit)
        self.assertTrue(tests["ok"], tests)
        res = self.su.apply(work, stamp, "Faster views", tested_digest=chk["digest"], keys=["faster-views"])
        self.assertTrue(res["applied"], res)
        self.assertEqual(self.stops, [3])
        self.assertIn("u17_harmless_helper", (self.live / "hub" / "views.py").read_text(encoding="utf-8"))
        self.assertTrue((self.live / "docs" / "U17-NOTE.md").is_file())
        rec = self.su.pending()
        self.assertEqual(rec["state"], "applied")
        self.assertEqual(rec["changed"], ["hub/views.py"])
        self.assertIn("docs/U17-NOTE.md", rec["added"])
        self.assertEqual(rec["keys"], ["faster-views"])
        self.assertEqual(Path(rec["code_root"]), self.live)
        self.assertTrue(Path(rec["prev_dir"], "hub", "views.py").is_file())
        # hub.py (the bootstrapper of this code) puts the previous version back
        boot = load_boot(self.live)
        self.assertEqual(boot.restore(rec, str(self.live)), [])
        self.assertEqual(code_files(self.live), self.orig)
        # the busy gate: an update is pending
        self.assertIn("previous update", self.su.busy())

    def test_apply_refused_while_busy(self):
        stamp, work, chk, tests = self.make_tested_work(lambda w: append_text(w / "server" / "hub" / "views.py", HARMLESS))
        cases = []
        self.ctx.deploy = types.SimpleNamespace(busy_deploy_ids=lambda: {"notes"})
        cases.append("a deploy is running")
        r = self.su.apply(work, stamp, "t", tested_digest=chk["digest"])
        self.assertEqual((r["applied"], r["retry"]), (False, True))
        self.assertIn("deploy", r["why"])
        self.ctx.deploy = types.SimpleNamespace(busy_deploy_ids=lambda: set())
        self.ctx.doctor = types.SimpleNamespace(status=lambda: {"running": True})
        self.assertIn("doctor", self.su.busy())
        self.assertEqual(self.su.busy(restart=False), "")
        self.ctx.doctor = types.SimpleNamespace(status=lambda: {"running": False})
        self.ctx.assistant = types.SimpleNamespace(status=lambda: {"running": [{"turn": "t1"}]})
        self.assertIn("Claude is answering", self.su.busy())
        self.ctx.assistant = types.SimpleNamespace(busy=lambda: False, status=lambda: {"running": []})
        self.assertEqual(self.su.busy(), "")
        self.assertEqual(self.stops, [])
        self.assertEqual(code_files(self.live), self.orig)

    def test_lease_gate_waits_for_every_files_pc(self):
        st = self.ctx.st
        st.add_device("PCONE", "office-pc")
        st.add_folder("files", self.base / "files", "Files", devices=["PCONE"], require_ignores=False)
        st.conns = {"PCONE": {"connected": False}}
        self.ctx.fence = types.SimpleNamespace(lease_status=lambda: {"ok": True}, status=lambda: {})
        self.assertIn("office-pc is offline", self.su.busy())
        st.conns = {"PCONE": {"connected": True}}
        st.db["files"]["needFiles"] = 3
        self.assertIn("still syncing", self.su.busy())
        st.db["files"]["needFiles"] = 0
        self.assertEqual(self.su.busy(), "")
        st.up = False
        self.assertIn("not answering", self.su.busy())
        self.ctx.fence = types.SimpleNamespace(lease_status=lambda: {"ok": False, "why": "no engine"}, status=dict)
        self.assertEqual(self.su.busy(), "")        # no lease is renewed now: a restart cannot cut it short

    def test_can_apply_rules(self):
        su = SelfUpdate(self.ctx)                     # no stopper, and unittest is not hub.py
        su.code_root = self.live
        ok, why = su.can_apply()
        self.assertFalse(ok)
        self.assertIn("v2 hub.py", why)
        for root in (LIVE_HOME, Path(su_mod.REAL_LIVE_HOME), Path(su_mod.REAL_LIVE_HOME) / "hub"):
            self.su.code_root = Path(root)
            ok, why = self.su.can_apply()
            self.assertFalse(ok, root)
            self.assertIn("never changes the live hub code", why)
        # started through the v2 hub.py: only the process that is the running hub (state\hub-run.json) may apply
        fake_main = types.SimpleNamespace(homecloud_request_exit=lambda code: None, guard_serve=lambda home: None)
        saved = sys.modules["__main__"]
        run_file = Path(self.ctx.paths.state) / "hub-run.json"
        sys.modules["__main__"] = fake_main
        try:
            ok, why = su.can_apply()
            self.assertFalse(ok)
            self.assertIn("not the running hub", why)
            run_file.write_text(json.dumps({"pid": os.getpid() + 1, "port": 1}), encoding="utf-8")
            self.assertFalse(su.can_apply()[0])
            run_file.write_text(json.dumps({"pid": os.getpid(), "port": 1}), encoding="utf-8")
            self.assertEqual(su.can_apply(), (True, ""))
        finally:
            sys.modules["__main__"] = saved
            run_file.unlink(missing_ok=True)

    def test_a_failed_copy_is_put_back_at_once(self):
        stamp, work, chk, tests = self.make_tested_work(lambda w: append_text(w / "server" / "hub" / "views.py", HARMLESS))
        real = su_mod._copy_file

        def broken(src, dst):
            real(src, dst)
            raise OSError("disk full (simulated)")
        su_mod._copy_file = broken
        try:
            res = self.su.apply(work, stamp, "Faster views", tested_digest=chk["digest"], keys=["fv"])
        finally:
            su_mod._copy_file = real
        self.assertFalse(res["applied"])
        self.assertEqual(self.stops, [])
        self.assertEqual(code_files(self.live), self.orig)
        self.assertIsNone(self.su.pending())
        self.assertTrue(any("undone" in m["text"] for m in self.msgs("error")))
        self.assertEqual(self.su.history(1)[0]["state"], "rolled_back")

    def test_offer_needs_ok_then_owner_says_do_it(self):
        stamp, work, chk, tests = self.make_tested_work(lambda w: append_text(w / "server" / "hub" / "views.py", HARMLESS))
        rec = self.su.offer(work, stamp, "Faster views", "test", "msg", ["fv"], chk["digest"], True, 24)
        # review 2026-12-10 (U17-NIGHTLY-QUESTIONS): no chat question (it popped up on every PC); the app's card
        # and Claude in the app answer through answer()
        self.assertIsNone(rec["msg_id"])
        self.assertEqual(self.msgs("question"), [])
        self.assertEqual(self.ctx.chat.open_questions(), 0)
        self.assertEqual(self.su.waiting_for_ok()["title"], "Faster views")
        self.assertIsNone(self.su.try_ready())                 # waits for the owner
        self.assertTrue(self.su.answer(True))
        self.assertIsNone(self.su.waiting_for_ok())
        self.assertFalse(self.su.answer(True))                 # nothing waits any more
        res = self.su.try_ready()
        self.assertTrue(res["applied"], res)
        self.assertEqual(self.stops, [3])
        self.assertIsNone(self.su.ready())

    def test_offer_owner_says_no_and_expiry(self):
        stamp, work, chk, tests = self.make_tested_work(lambda w: append_text(w / "server" / "hub" / "views.py", HARMLESS))
        self.su.offer(work, stamp, "Faster views", "test", "msg", ["fv"], chk["digest"], True, 24)
        self.assertTrue(self.su.answer(False))
        self.assertIsNone(self.su.ready())
        self.assertFalse(self.su.answer(False))
        rec = self.su.offer(work, stamp, "Faster views", "test", "msg", ["fv"], chk["digest"], False, 1)
        now = time.time()
        self.su.clock = lambda: now + 7200
        self.assertIsNone(self.su.try_ready())
        self.assertIsNone(self.su.ready())
        self.assertTrue(any("could not be put live in time" in m["text"] for m in self.msgs("info")))
        self.assertEqual(self.stops, [])


class FinishTests(SelfUpdateCase):
    def pending(self, state, **kw):
        rec = {"schema": 1, "stamp": "20261210-101010-ab12", "state": state, "code_root": str(self.live),
               "prev_dir": str(self.base / "prev"), "work": str(self.base / "nowork"), "added": [], "changed": [],
               "removed": [], "title": "Faster views", "keys": ["faster-views"], "runs": []}
        rec.update(kw)
        self.ctx.state.write_json_atomic(self.su.pending_file, rec)
        return rec

    def test_rolled_back_posts_a_red_card_once(self):
        self.pending("rolled_back", rolled_back_at=self.ctx.started - 5,
                     rollback_reason="the new version stopped 3 times within 5 minutes")
        out = self.su.finish()
        self.assertEqual(out["outcome"], "rolled_back")
        errs = self.msgs("error")
        self.assertEqual(len(errs), 1)
        self.assertIn("An update was undone: Faster views", errs[0]["text"])
        self.assertIn("stopped 3 times", errs[0]["text"])
        failed = json.loads((Path(self.ctx.paths.state) / "upgrades" / "failed.json").read_text(encoding="utf-8"))
        self.assertIn("faster-views", failed)
        self.assertIsNone(self.su.pending())
        self.assertIsNone(self.su.finish())
        self.assertEqual(len(self.msgs("error")), 1)

    def test_rollback_is_finished_by_the_restored_process_only(self):
        self.pending("rolled_back", rolled_back_at=self.ctx.started + 5, rollback_reason="x")
        self.assertIsNone(self.su.finish())                    # this process runs the code that was taken away
        self.assertIsNotNone(self.su.pending())
        self.assertEqual(self.msgs("error"), [])

    def test_rollback_failed_raises_a_red_alarm(self):
        self.pending("rollback_failed", rolled_back_at=self.ctx.started - 5, rollback_reason="x",
                     rollback_problems=["could not restore hub/views.py: locked"])
        self.su.finish()
        self.assertTrue(any(a.get("key") == "selfupdate-rollback" or a.get("id") == "selfupdate-rollback"
                            for a in self.ctx.alarms.list()), self.ctx.alarms.list())
        self.assertIn("could not be fully undone", self.msgs("error")[0]["text"])

    def test_healthy_without_repository_change(self):
        self.pending("healthy", healthy_at=time.time())
        out = self.su.finish()
        self.assertEqual(out["outcome"], "healthy")
        self.assertIn("updated itself", self.msgs("info")[-1]["text"])
        self.assertFalse(out["commit"]["committed"])

    def test_applied_state_is_left_to_the_bootstrapper(self):
        self.pending("applied")
        self.assertIsNone(self.su.finish())
        self.assertEqual(self.su.pending()["state"], "applied")


class CommitTests(SelfUpdateCase):
    git_repo = True

    def apply_healthy(self, edit, keys=("faster-views",)):
        stamp, work, chk, tests = self.make_tested_work(edit)
        self.assertTrue(tests["ok"], tests)
        res = self.su.apply(work, stamp, "Faster views", commit_message="Faster views", keys=keys,
                            tested_digest=chk["digest"])
        self.assertTrue(res["applied"], res)
        rec = self.su.pending()
        rec["state"] = "healthy"
        self.ctx.state.write_json_atomic(self.su.pending_file, rec)
        return work

    def test_healthy_update_is_committed_and_pushed(self):
        def edit(w):
            append_text(w / "server" / "hub" / "views.py", HARMLESS)
            (w / "server" / "docs" / "U17-NOTE.md").write_text("note\n", encoding="utf-8")
        self.apply_healthy(edit)
        out = self.su.finish()
        c = out["commit"]
        self.assertTrue(c["copied"] and c["committed"] and c["pushed"], c)
        self.assertIn("u17_harmless_helper", (self.repo / "server" / "hub" / "views.py").read_text(encoding="utf-8"))
        self.assertTrue((self.repo / "server" / "docs" / "U17-NOTE.md").is_file())
        log = S.git(["log", "--format=%an|%s", "-n", "1"], self.bare, self.base)
        self.assertEqual(log, "Home Cloud|Faster views")
        files = S.git(["show", "--name-only", "--format=", "HEAD"], self.repo, self.base).split()
        self.assertEqual(sorted(files), ["server/docs/U17-NOTE.md", "server/hub/views.py"])
        self.assertIn("Saved to GitHub", self.msgs("info")[-1]["text"])

    def test_internet_remote_is_never_pushed_from_a_test_instance(self):
        S.git(["remote", "set-url", "origin", "https://github.com/example/never.git"], self.repo, self.base)
        self.apply_healthy(lambda w: append_text(w / "server" / "hub" / "views.py", HARMLESS))
        c = self.su.finish()["commit"]
        self.assertTrue(c["committed"])
        self.assertFalse(c["pushed"])
        self.assertIn("never uploads", c["note"])

    def test_push_failure_only_notes_it(self):
        # integration 2026-12-10: on asus the hub runs as an S4U task and the owner's GitHub sign-in is in the Windows
        # keyring, so the push can fail; the healthy update stays live, the commit stays, the owner gets a note
        S.git(["remote", "set-url", "origin", str(self.base / "no such remote.git")], self.repo, self.base)
        self.apply_healthy(lambda w: append_text(w / "server" / "hub" / "views.py", HARMLESS))
        out = self.su.finish()
        self.assertEqual(out["outcome"], "healthy")
        c = out["commit"]
        self.assertTrue(c["copied"] and c["committed"], c)
        self.assertFalse(c["pushed"])
        self.assertIn("uploading to GitHub failed", c["note"])
        self.assertIn("updated itself", self.msgs("info")[-1]["text"])
        self.assertIn("uploading to GitHub failed", self.msgs("info")[-1]["text"])
        self.assertIn("u17_harmless_helper", (self.live / "hub" / "views.py").read_text(encoding="utf-8"))

    def test_repository_changed_meanwhile_is_not_overwritten(self):
        work = self.apply_healthy(lambda w: append_text(w / "server" / "hub" / "views.py", HARMLESS))
        append_text(self.repo / "server" / "hub" / "views.py", "\n# someone else's edit\n")
        c = self.su.finish()["commit"]
        self.assertFalse(c["copied"])
        self.assertIn("changed meanwhile", c["note"])
        self.assertIn("someone else's edit", (self.repo / "server" / "hub" / "views.py").read_text(encoding="utf-8"))
        self.assertTrue(work.is_dir())

    def test_no_git_tool_saves_the_files_only(self):
        self.ctx.conf["tools"]["git"] = str(self.base / "missing" / "git.exe")
        self.apply_healthy(lambda w: append_text(w / "server" / "hub" / "views.py", HARMLESS))
        c = self.su.finish()["commit"]
        self.assertTrue(c["copied"])
        self.assertFalse(c["committed"])
        self.assertIn("git is not set up", c["note"])

    def test_cli_status_and_rollback_of_a_healthy_update(self):
        self.apply_healthy(lambda w: append_text(w / "server" / "hub" / "views.py", HARMLESS))
        self.su.finish()
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(su_mod.cli(["selfupdate", "status"], self.ctx), 0)
        self.assertIn('"history"', buf.getvalue())
        # `hub.py selfupdate rollback` puts the code before the last healthy update back (here: on the temp copy)
        real = su_mod.SelfUpdate.__init__

        def init(this, ctx, stopper=None, clock=time.time):
            real(this, ctx, stopper, clock)
            this.code_root = self.live
        su_mod.SelfUpdate.__init__ = init
        try:
            with redirect_stdout(io.StringIO()):
                self.assertEqual(su_mod.cli(["selfupdate", "rollback"], self.ctx), 0)
                self.assertEqual(su_mod.cli(["selfupdate", "rollback"], self.ctx), 1)   # nothing left to undo
        finally:
            su_mod.SelfUpdate.__init__ = real
        self.assertEqual(code_files(self.live), self.orig)


if __name__ == "__main__":
    unittest.main()
