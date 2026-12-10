"""U17: ONE real call of Claude Code through the upgrade check's internal runner (opt-in).

Skipped unless U17_REAL_CLAUDE=1. It proves that the runner's command line, stdin prompt and stream-json parsing work
with the installed claude.exe. Per H20: model haiku, a tiny prompt, no tools at all (--tools ""), permission mode
default, a temp working folder, no session kept. It needs the owner's Claude sign-in, so run it WITHOUT -TempProfile:
    $env:U17_REAL_CLAUDE = "1"; run-tests.ps1 -Pattern "u17_real_claude_smoke.py" -Name u17_smoke
"""
from __future__ import annotations

import json
import os
import unittest
from pathlib import Path

import u17_support as S

from hub.doctor import CLAUDE_WINGET
from hub.upgrades import Upgrades


@unittest.skipUnless(os.environ.get("U17_REAL_CLAUDE") == "1", "set U17_REAL_CLAUDE=1 for the one real Claude call")
class RealClaudeSmoke(unittest.TestCase):
    def test_one_tiny_call(self):
        if not Path(CLAUDE_WINGET).is_file():
            self.skipTest(f"{CLAUDE_WINGET} is not installed")
        base = S.fresh_dir("u17smoke")
        try:
            ctx = S.make_ctx(base / "home", {"upgrades": {"claude": CLAUDE_WINGET}})
            up = Upgrades(ctx)

            def args(session_id, label):
                return ["-p", "--input-format", "text", "--output-format", "stream-json", "--verbose",
                        "--model", "haiku", "--permission-mode", "default", "--tools", "", "--strict-mcp-config",
                        "--no-session-persistence", "--session-id", session_id]
            up.claude_args = args
            cwd = base / "cwd"
            (cwd / "_upgrade").mkdir(parents=True)
            res = up._run_internal("Reply with exactly one word: pong", cwd, "u-smoke", "u17 smoke", timeout=180)
            self.assertTrue(res["ok"], res)
            self.assertIn("pong", res["result"].lower())
            self.assertTrue(res["session_id"])
            self.assertIsNotNone(res["turns"])
            events = (up.runs_dir / "u-smoke.jsonl").read_text(encoding="utf-8")
            types = [json.loads(line)["type"] for line in events.splitlines() if line.strip()]
            self.assertEqual(types[0], "system")
            self.assertEqual(types[-1], "result")
            self.assertEqual(res["tools"], [])
        finally:
            S.remove_dir(base)


if __name__ == "__main__":
    unittest.main()
