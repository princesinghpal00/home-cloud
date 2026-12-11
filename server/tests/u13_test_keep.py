"""U13 keep lists (v2 H12.2 / H12.3 / H13): the staged agent (-Once) against the U13 fake Syncthing (which reads the
folders' real ignore files) and the fake hub (U12 templates from tests\\u13_fixtures).

Proves: migration of a v1 PC (.stkeep = every top-level entry present, written BEFORE .stignore; names the rules ignore
stay out; special characters escaped), first lines kept, a hub without pc.txt (built-in section = U12's bytes), foreign
or missing .stignore left alone, auto-keep of new entries (+ a rescan of exactly that entry), the hub's "keep" action,
the report's "keep" lists and the separate keep report when the lists are too long for one report.
"""
import os
import stat
import time
import unittest

import u10_common as c
import u13_support as s

ST = None
HUB = None


def setUpModule():
    global ST, HUB
    ST = s.CloudFakeSt().start()
    HUB = s.CloudFakeHub().start()


def tearDownModule():
    ST.stop()
    HUB.stop()


class KeepBase(unittest.TestCase):
    def setUp(self):
        ST.reset()
        HUB.reset()

    def once(self, base, home, extra_env=None):
        rc, out, so, se = s.run_once(home, base, extra_env)
        self.assertEqual(rc, 0, "stdout=%s stderr=%s" % (so[-3000:], se[-3000:]))
        self.assertEqual(se.strip(), "", se[-3000:])
        self.assertIsNotNone(out, so[-3000:])
        return out

    def scans(self, sub=None):
        return [r["query"] for r in ST.calls("POST", "/rest/db/scan") if sub is None or r["query"].get("sub") == sub]


class TestMigration(KeepBase):
    def test_v1_pc_gets_keep_list_first_then_pc_layout(self):
        base, home, cfg, p = s.make_home("migrate")
        f = p["files"]
        s.write_v1_layout(f, "files")
        for d in ("Taxes 2024", "Photos [2024]", ".git", "Old, stuff!"):
            c.ensure_dir(os.path.join(f, d))
        for n in ("notes.txt", "Thumbs.db", "~syncthing~x.tmp"):
            open(os.path.join(f, n), "w").close()
        open(os.path.join(f, "Taxes 2024", "a.pdf"), "w").close()
        ST.add_folder("files", f)
        out = self.once(base, home)
        want = ["notes.txt", "Old, stuff!", "Photos [2024]", "Taxes 2024"]       # lower-case order, ignored names out
        self.assertEqual(s.read_keep(f), want)
        self.assertEqual(c.rb(os.path.join(f, ".stkeep")), s.keep_text(want))
        self.assertIn(b"!/Photos |[2024|]\n", c.rb(os.path.join(f, ".stkeep")))
        self.assertIn(b"!/Old|, stuff|!\n", c.rb(os.path.join(f, ".stkeep")))
        self.assertEqual(c.rb(os.path.join(f, ".stignore")), s.fixture("stignore-files.txt"))
        # .stkeep is older than (or as old as) .stignore: Syncthing never sees "#include .stkeep" without the file
        self.assertLessEqual(os.stat(os.path.join(f, ".stkeep")).st_mtime_ns,
                             os.stat(os.path.join(f, ".stignore")).st_mtime_ns)
        log = s.agent_log(home)
        self.assertLess(log.index("keep list created"), log.index(".stignore written with the keep section"))
        self.assertIn("/ignore/files/pc.txt", HUB.paths("GET"))
        self.assertTrue(ST.calls("GET", "/rest/db/ignores"), "the rules were not reloaded")
        self.assertIn({"folder": "files"}, self.scans())
        rep = HUB.reports[-1]
        self.assertEqual(rep["keep"], {"files": want})
        self.assertEqual(rep["cloud"]["layout"], {"files": "ok"})
        self.assertEqual(out["report"]["keep"], {"files": want})
        # a second pass changes nothing
        st1 = os.stat(os.path.join(f, ".stkeep")).st_mtime_ns
        st2 = os.stat(os.path.join(f, ".stignore")).st_mtime_ns
        ST.reset(); ST.add_folder("files", f)
        self.once(base, home)
        self.assertEqual(os.stat(os.path.join(f, ".stkeep")).st_mtime_ns, st1)
        self.assertEqual(os.stat(os.path.join(f, ".stignore")).st_mtime_ns, st2)
        self.assertEqual(self.scans(), [])

    def test_apps_first_lines_stay_and_their_names_are_not_kept(self):
        base, home, cfg, p = s.make_home("apps first", files=False, apps=True)
        a = p["apps"]
        s.write_v1_layout(a, "apps")
        ign = os.path.join(a, ".stignore")
        old = c.rb(ign)
        with open(ign, "wb") as fh:
            fh.write(b"/Reverse Trading\n" + old)
        for d in ("Reverse Trading", "Hankotrade App", "Notes App"):
            c.ensure_dir(os.path.join(a, d))
        ST.add_folder("apps", a)
        self.once(base, home)
        self.assertEqual(c.rb(ign), b"/Reverse Trading\n" + s.fixture("stignore-apps.txt"))
        kept = s.read_keep(a)
        self.assertIn("Hankotrade App", kept)
        self.assertIn("Notes App", kept)
        self.assertNotIn("Reverse Trading", kept)

    def test_hub_without_pc_template_uses_the_builtin_section_byte_for_byte(self):
        base, home, cfg, p = s.make_home("builtin")
        f = p["files"]
        s.write_v1_layout(f, "files")
        c.ensure_dir(os.path.join(f, "Music"))
        ST.add_folder("files", f)
        HUB.pc_missing = True
        self.once(base, home)
        self.assertEqual(c.rb(os.path.join(f, ".stignore")), s.fixture("stignore-files.txt"))
        self.assertEqual(s.read_keep(f), ["Music"])
        self.assertIn("/ignore/files/local.txt", HUB.paths("GET"))

    def test_names_with_whitespace_at_the_start_or_end_are_kept(self):
        """review 2026-12-10: a name with a leading space or a trailing NBSP used to be left out of .stkeep (so it
        stopped syncing); now it is kept, written as "[c]" because Syncthing trims ignore lines"""
        base, home, cfg, p = s.make_home("whitespace")
        f = p["files"]
        s.write_v1_layout(f, "files")
        for d in (" lead dir", "nb ", " first"):
            c.ensure_dir(os.path.join(f, d))
        open(os.path.join(f, "plain.txt"), "w").close()
        ST.add_folder("files", f)
        self.once(base, home)
        kept = s.read_keep(f)
        self.assertEqual(sorted(kept), sorted([" lead dir", "nb ", " first", "plain.txt"]), kept)
        raw = c.rb(os.path.join(f, ".stkeep")).decode("utf-8")
        for line in ("!/[ ]lead dir\n", "!/nb[ ]\n", "!/[ ]first\n"):
            self.assertIn(line, raw)
        self.assertEqual(c.rb(os.path.join(f, ".stkeep")), s.keep_text(kept))
        # a new one later is kept by auto-keep the same way
        c.ensure_dir(os.path.join(f, "  two"))
        ST.reset(); ST.add_folder("files", f)
        self.once(base, home)
        self.assertIn("  two", s.read_keep(f))
        self.assertIn("!/[ ][ ]two\n", c.rb(os.path.join(f, ".stkeep")).decode("utf-8"))

    def test_missing_or_foreign_ignore_file_is_left_alone(self):
        base, home, cfg, p = s.make_home("foreign")
        f = p["files"]
        c.ensure_dir(os.path.join(f, "Stuff"))
        ST.add_folder("files", f)
        self.once(base, home)
        self.assertFalse(os.path.exists(os.path.join(f, ".stkeep")))
        self.assertFalse(os.path.exists(os.path.join(f, ".stignore")))
        self.assertEqual(HUB.reports[-1]["keep"], {"files": None})
        self.assertEqual(HUB.reports[-1]["cloud"]["layout"], {"files": "no-ignore-file"})
        mine = b"// my own rules\n*.bak\n"
        with open(os.path.join(f, ".stignore"), "wb") as fh:
            fh.write(mine)
        self.once(base, home)
        self.assertEqual(c.rb(os.path.join(f, ".stignore")), mine)
        self.assertFalse(os.path.exists(os.path.join(f, ".stkeep")))
        self.assertEqual(HUB.reports[-1]["cloud"]["layout"], {"files": "foreign"})
        self.assertEqual(ST.calls("POST", "/rest/db/scan"), [])


class TestAutoKeep(KeepBase):
    def test_new_top_level_entries_are_kept_and_rescanned(self):
        base, home, cfg, p = s.make_home("autokeep")
        f = p["files"]
        s.write_pc_layout(f, "files", keep=["Taxes"])
        c.ensure_dir(os.path.join(f, "Taxes"))
        ST.add_folder("files", f)
        c.ensure_dir(os.path.join(f, "New Folder"))
        with open(os.path.join(f, "song.mp3"), "wb") as fh:
            fh.write(b"x" * 10)
        open(os.path.join(f, "draft.tmp"), "w").close()          # ignored by the rules: never kept
        open(os.path.join(f, "big.iso.hc.part"), "w").close()    # a Home Cloud temp file
        self.once(base, home)
        self.assertEqual(s.read_keep(f), ["Taxes", "New Folder", "song.mp3"])
        self.assertTrue(self.scans("New Folder"))
        self.assertTrue(self.scans("song.mp3"))
        self.assertIn("files: kept on this PC (new here, uploading): New Folder, song.mp3", s.agent_log(home))

    def test_hub_keep_action_keeps_a_cloud_entry(self):
        base, home, cfg, p = s.make_home("hubkeep")
        f = p["files"]
        s.write_pc_layout(f, "files", keep=[])
        ST.add_folder("files", f)
        HUB.actions = [{"id": "a-keep-1", "action": "keep", "args": {"folder": "files", "name": "Holiday [2023]",
                                                                      "keep": True}},
                       {"id": "a-keep-2", "action": "keep", "args": {"folder": "files", "name": "..\\evil", "keep": True}}]
        out = self.once(base, home)
        self.assertEqual(s.read_keep(f), ["Holiday [2023]"])
        self.assertIn(b"!/Holiday |[2023|]\n", c.rb(os.path.join(f, ".stkeep")))
        self.assertTrue(self.scans("Holiday [2023]"))
        by = {r["id"]: r for r in HUB.results}
        self.assertTrue(by["a-keep-1"]["ok"], by)
        self.assertFalse(by["a-keep-2"]["ok"], by)
        self.assertIn("not a name at the top", by["a-keep-2"]["output"])

    def test_long_keep_lists_go_to_the_keep_report(self):
        base, home, cfg, p = s.make_home("longkeep")
        f = p["files"]
        names = ["Project number %05d with a long name" % i for i in range(3000)]
        s.write_pc_layout(f, "files", keep=names)
        ST.add_folder("files", f)
        self.once(base, home)
        self.assertEqual(HUB.reports[-1]["keep"], {})
        self.assertEqual(len(HUB.keep_reports), 1)
        kr = HUB.keep_reports[0]
        self.assertEqual(kr["device_id"], c.OWN_ID)
        self.assertEqual(kr["keep"]["files"], names)


class TestRollbackToAnAgentWithoutKeepLists(KeepBase):
    """review 2026-12-10: "agent-rollback" publishes the 1.0.x code (no keep lists) under a higher version. That code
    never maintains .stkeep, so with the v2 layout new top-level entries would silently stop uploading. Before such an
    agent takes over, this agent puts the v1 layout back (everything syncs); a normal update leaves the layout alone."""

    def setUp(self):
        super().setUp()
        self.base, self.home, self.cfg, p = s.make_home("rollback")
        self.f = p["files"]
        s.write_pc_layout(self.f, "files", keep=["Taxes"])
        c.ensure_dir(os.path.join(self.f, "Taxes"))
        ST.add_folder("files", self.f)
        self.keep_bytes = c.rb(os.path.join(self.f, ".stkeep"))

    def offer(self, keeps_lists):
        new = c.rb(c.AGENT_PS1).replace(b"$script:AgentVersion = '2.0.10'", b"$script:AgentVersion = '2.0.11'")
        if not keeps_lists:
            # like 1.0.2: no keep-list code at all
            new = new.replace(b"\nfunction Invoke-HcAutoKeep {", b"\nfunction Invoke-HcOldAutoKeep {")
        HUB.agent_ps1 = new
        HUB.agent_offer = {"version": "2.0.11", "sha256": s.sha_hex(new)}
        return new

    def test_v1_layout_is_put_back_before_an_agent_without_keep_lists_takes_over(self):
        new = self.offer(keeps_lists=False)
        out = self.once(self.base, self.home)
        self.assertEqual(out["update"]["result"], "updated", out["update"])
        self.assertEqual(c.rb(os.path.join(self.home, "agent.ps1")), new)
        v1 = s.fixture("stignore-files.txt")
        v1 = v1[:v1.find(b"\n// ==== Home Cloud keep section") + 1]
        self.assertEqual(c.rb(os.path.join(self.f, ".stignore")), v1)
        self.assertNotIn(b"#include .stkeep", c.rb(os.path.join(self.f, ".stignore")))
        self.assertFalse(os.path.exists(os.path.join(self.f, ".stkeep")))
        bk = os.path.join(self.home, "state", "keep-backup")
        saved = [n for n in os.listdir(bk) if n.startswith("files-") and n.endswith(".stkeep")]
        self.assertEqual(len(saved), 1, saved)
        self.assertEqual(c.rb(os.path.join(bk, saved[0])), self.keep_bytes)
        self.assertIn({"folder": "files"}, self.scans())
        self.assertTrue(ST.calls("GET", "/rest/db/ignores"))
        log = s.agent_log(self.home)
        self.assertIn("has no keep lists: putting back the v1 folder layout", log)
        self.assertIn("v1 layout put back for the older agent - everything syncs again", log)
        self.assertLess(log.index("v1 layout put back"), log.index("Agent updated to 2.0.11"))

    def test_a_normal_update_leaves_the_keep_layout_alone(self):
        ign = c.rb(os.path.join(self.f, ".stignore"))
        self.offer(keeps_lists=True)
        out = self.once(self.base, self.home)
        self.assertEqual(out["update"]["result"], "updated", out["update"])
        self.assertEqual(c.rb(os.path.join(self.f, ".stignore")), ign)
        self.assertEqual(c.rb(os.path.join(self.f, ".stkeep")), self.keep_bytes)
        self.assertFalse(os.path.exists(os.path.join(self.home, "state", "keep-backup")))

    def test_the_keep_layout_comes_back_when_the_update_cannot_be_written(self):
        ign = c.rb(os.path.join(self.f, ".stignore"))
        agent = os.path.join(self.home, "agent.ps1")
        old = c.rb(agent)
        self.offer(keeps_lists=False)
        os.chmod(agent, stat.S_IREAD)                  # agent.ps1 cannot be replaced
        try:
            out = self.once(self.base, self.home)
        finally:
            for n in ("agent.ps1", "agent.ps1.prev"):
                if os.path.exists(os.path.join(self.home, n)):
                    os.chmod(os.path.join(self.home, n), stat.S_IREAD | stat.S_IWRITE)
        self.assertEqual(out["update"]["result"], "refused", out["update"])
        self.assertEqual(c.rb(agent), old)
        self.assertEqual(c.rb(os.path.join(self.f, ".stignore")), ign)
        self.assertEqual(c.rb(os.path.join(self.f, ".stkeep")), self.keep_bytes)
        self.assertIn("keep layout put back (the agent update did not happen)", s.agent_log(self.home))


if __name__ == "__main__":
    unittest.main(verbosity=2)
