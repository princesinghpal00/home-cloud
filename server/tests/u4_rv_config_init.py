"""Review fixes install-4 and install-5 / dataloss-8.

install-4: hub.json is saved by more than one process (the running hub, `hub.py serve-tcp`, `hub.py init`). A save must
not undo what another process saved, and the running hub must not act on a stale copy (re-adding the public TCP entry
after `hub.py serve-tcp off`).
install-5 / dataloss-8: `hub.py init` never creates or edits Cloud\\Apps\\CLAUDE.md (it would meet the owner's own
APPLICATIONS\\CLAUDE.md as a sync conflict at the first join).
"""
from __future__ import annotations

import json
import unittest

from u4_support import fresh_dir, make_ctx, remove_dir

from hub import config as hubconfig
from hub.testkit import run_cli
from hub.tsserve import FakeRunner, TsServe


class ConfigSavedByTwoProcesses(unittest.TestCase):
    def setUp(self):
        self.home = fresh_dir("rv-conf")
        self.ctx = make_ctx(self.home)
        self.ctx.conf.save()
        self.file = self.ctx.conf.file

    def tearDown(self):
        remove_dir(self.home)

    def other_process(self):
        return hubconfig.load(self.home, self.file, test=True)

    def disk(self):
        return json.loads(self.file.read_text(encoding="utf-8"))

    def test_no_lost_update(self):
        hub = self.ctx.conf                                   # the running hub's copy, loaded earlier
        cli = self.other_process()                            # hub.py serve-tcp on
        cli.update_and_save(lambda c: c["tailnet"].__setitem__("tcp_approved", True))
        hub.update_and_save(lambda c: c.update(rt_auto_approved=True))    # the owner allows RT auto updates
        d = self.disk()
        self.assertIs(d["tailnet"]["tcp_approved"], True, "the hub's save undid `serve-tcp on`")
        self.assertIs(d["rt_auto_approved"], True)
        self.assertIs(hub["tailnet"]["tcp_approved"], True)

    def test_running_hub_does_not_re_add_tcp_after_serve_tcp_off(self):
        hub = self.ctx.conf
        hub.update_and_save(lambda c: c["tailnet"].__setitem__("tcp_approved", True))
        runner = FakeRunner()
        ts = TsServe(self.ctx, runner=runner)
        self.other_process().update_and_save(lambda c: c["tailnet"].__setitem__("tcp_approved", False))
        ts.reconcile()
        adds = [c for c in runner.calls if any("--tcp" in str(a) for a in c)]
        self.assertEqual(adds, [], "the hub re-added the TCP entry from its stale copy")
        self.assertIs(hub["tailnet"]["tcp_approved"], False)
        self.assertFalse(hub.reload_if_changed())             # nothing new on disk

    def test_broken_edit_keeps_the_last_good_config(self):
        hub = self.ctx.conf
        self.file.write_text("{not json", encoding="utf-8")
        self.assertFalse(hub.reload_if_changed())
        self.assertIn("tailnet", hub)


class InitLeavesClaudeMdToThePcs(unittest.TestCase):
    def setUp(self):
        self.home = fresh_dir("rv-init")

    def tearDown(self):
        remove_dir(self.home)

    def test_init_does_not_create_or_edit_apps_claude_md(self):
        rc, out = run_cli(self.home, ["init", "--no-compress"])
        self.assertEqual(rc, 0, out)
        apps = self.home / "Cloud" / "Apps"
        self.assertTrue((apps / "SERVER-APPS.md").is_file(), out)
        self.assertFalse((apps / "CLAUDE.md").exists(), "asus created CLAUDE.md: it would conflict with home-pc's")
        mine = b"# my own rules\r\nkeep this\r\n"
        (apps / "CLAUDE.md").write_bytes(mine)                 # arrived from home-pc without the import line
        rc, out = run_cli(self.home, ["init", "--no-compress"])
        self.assertEqual(rc, 0, out)
        self.assertEqual((apps / "CLAUDE.md").read_bytes(), mine, "asus edited the owner's CLAUDE.md")
        self.assertIn("does not import @SERVER-APPS.md", out)


if __name__ == "__main__":
    unittest.main()
