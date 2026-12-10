"""U7 dry run (offline): runs tests\\t7_dry_run.ps1 (join.ps1 / leave.ps1 functions on fake folders), checks a
rendered join script parses, and that join.ps1 refuses under Claude Code: with CLAUDECODE set, and - with CLAUDECODE
removed - when a parent process is claude.exe. Also checks `irm ... | iex` style use returns instead of closing the
window. Nothing here starts Syncthing or a hub; the refusals happen before any file is written.
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

import u7_support as S
from hub import pairing as P
from hub.testkit import FakeST

DRY = S.TESTS_DIR / "t7_dry_run.ps1"


def render_join(home: Path, server: str = "127.0.0.1:18895") -> tuple:
    """(code, text) of a join.ps1 rendered by the hub code for a fresh code (fake syncthing.exe metadata)."""
    ctx = S.make_ctx(home, conf={"hub": {"public_url": f"http://{server}/"}}, st=FakeST(S.HUB_ID))
    S.fake_exe(ctx, sha="CD" * 32, size=34802944)
    pg = P.Pairing(ctx)
    r = pg.create_code(files=True, apps=True)
    return r["code"], pg.render_join(r["code"], pg._joins()["codes"][r["code"]])


class DryRun(unittest.TestCase):
    def test_t7_dry_run_ps1(self):
        base = S.fresh_dir("dry")
        try:
            profile = base / "test profile"
            work = base / "work dir"
            env = S.staging_env(base, profile)
            rc, out = S.run_ps(["-File", str(DRY), "-Work", str(work)], env=env, timeout=600)
            checks = re.findall(r"^(PASS|FAIL) (.+?)(?: :: (.*))?$", out, re.M)
            self.assertGreaterEqual(len(checks), 25, out)
            for status, name, why in checks:
                with self.subTest(check=name):
                    self.assertEqual(status, "PASS", why)
            m = re.search(r"SUMMARY pass=(\d+) fail=(\d+)", out)
            self.assertIsNotNone(m, out)
            self.assertEqual((int(m.group(2)), rc), (0, 0), out)
            # nothing outside the work folder / test profile: the dry run never needs the real profile
            self.assertFalse((profile / "HomeCloudAgent").exists())
        finally:
            S.remove_dir(base)


class Refusals(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = S.fresh_dir("refuse")
        cls.code, text = render_join(cls.base / "hub")
        cls.script = cls.base / "rendered join.ps1"
        cls.script.write_text(text, encoding="ascii", newline="")
        cls.profile = cls.base / "test profile"
        cls.client = cls.base / "client home"

    @classmethod
    def tearDownClass(cls):
        S.remove_dir(cls.base)

    def args(self):
        return ["-File", str(self.script), "-ClientHome", str(self.client), "-NoAutostart", "-NoShortcuts",
                "-Server", "127.0.0.1:18895", "-DirectAddress", "tcp://127.0.0.1:18001"]

    def assert_nothing_written(self):
        self.assertFalse(self.client.exists(), "the client folder must not be created")
        for name in ("HomeCloudAgent", "Cloud", "Desktop"):
            self.assertFalse((self.profile / name).exists(), name)

    def test_rendered_script_parses(self):
        ps = ("$e=$null; [void][System.Management.Automation.Language.Parser]::ParseFile($env:U7_SCRIPT,[ref]$null,[ref]$e); "
              "'errors=' + @($e).Count")
        rc, out = S.run_ps(["-Command", ps], env=S.staging_env(self.base, self.profile, {"U7_SCRIPT": str(self.script)}))
        self.assertIn("errors=0", out)
        text = self.script.read_text(encoding="ascii")
        self.assertIn(f"Code        = '{self.code}'", text)

    def test_refuses_with_claudecode_set(self):
        env = S.staging_env(self.base, self.profile, {"CLAUDECODE": "1"}, drop_claude=False)
        rc, out = S.run_ps(self.args(), env=env, timeout=120)
        self.assertEqual(rc, 2, out)
        self.assertIn("CLAUDECODE is set", out)
        self.assertIn("Nothing was changed", out)
        self.assert_nothing_written()

    def test_refuses_with_claude_parent(self):
        names = [n.lower() for n in S.ancestors()]
        if "claude.exe" not in names:
            self.skipTest("this test process has no claude.exe ancestor (refusal is covered by the dry run)")
        env = S.staging_env(self.base, self.profile)          # CLAUDECODE removed from the child environment
        self.assertNotIn("CLAUDECODE", env)
        rc, out = S.run_ps(self.args(), env=env, timeout=120)
        self.assertEqual(rc, 2, out)
        self.assertIn("started from Claude (claude.exe)", out)
        self.assert_nothing_written()

    def test_iex_returns_instead_of_exiting(self):
        """`irm <url> | iex` runs the script text in the user's window: a refusal must not close that window."""
        env = S.staging_env(self.base, self.profile, {"CLAUDECODE": "1", "U7_SCRIPT": str(self.script)},
                            drop_claude=False)
        ps = "[IO.File]::ReadAllText($env:U7_SCRIPT) | Invoke-Expression; 'AFTER-IEX still here'"
        rc, out = S.run_ps(["-Command", ps], env=env, timeout=120)
        self.assertIn("CLAUDECODE is set", out)
        self.assertIn("AFTER-IEX still here", out)
        self.assertEqual(rc, 0, out)
        self.assert_nothing_written()

    def test_unrendered_template_refuses(self):
        env = S.staging_env(self.base, self.profile, {"CLAUDECODE": "1"}, drop_claude=False)
        rc, out = S.run_ps(["-File", str(S.JOIN_PS1), "-ClientHome", str(self.client)], env=env, timeout=120)
        self.assertEqual(rc, 2, out)
        self.assert_nothing_written()


if __name__ == "__main__":
    unittest.main()
