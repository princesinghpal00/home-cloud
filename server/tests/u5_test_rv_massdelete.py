"""Review fix dataloss-1: [Restore all] after a mass delete restores from .stversions ON DISK while the folder is still
paused (Syncthing answers /rest/folder/versions of a paused folder with 500 "folder is paused"), newest version first,
and only then unpauses; a failed copy keeps the folder paused and the hold."""
from __future__ import annotations

import os
import unittest

from u5_support import fresh_dir, make_ctx, quiet_logging, remove_dir

from hub.massdelete import MassDelete, go_ext, newest_version
from hub.st import STError
from hub.testkit import FakeST

PC = "PCPCPCP-AAAAAAA-BBBBBBB-CCCCCCC-DDDDDDD-EEEEEEE-FFFFFFF-GGGGGGG"


class RestoreWhilePaused(unittest.TestCase):
    def setUp(self):
        quiet_logging()
        self.home = fresh_dir("rv-md")
        self.st = FakeST()
        self.ctx = make_ctx(self.home, st=self.st)
        self.root = self.home / "Files"
        self.root.mkdir()
        self.st.add_folder("files", self.root, "Files", require_ignores=False, devices=[PC],
                           versioning={"type": "simple", "params": {"keep": "5"}})
        self.st.db["files"]["globalFiles"] = 10
        self.md = MassDelete(self.ctx)
        self.ctx.massdelete = self.md
        self.v = self.root / ".stversions"

    def tearDown(self):
        remove_dir(self.home)

    def put_version(self, rel: str, text: str):
        p = self.v / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    def trip(self, paths):
        for p in paths:
            self.md.count("files", p, "PCPCPCP")
        self.assertEqual(self.md.check(), ["files"])
        self.assertTrue(self.st.cfg_folders["files"]["paused"])
        with self.assertRaises(STError):                         # what real Syncthing does for a paused folder
            self.st.versions("files")

    def test_restore_on_disk_then_unpause(self):
        paths = [f"Docs/d{i}.txt" for i in range(55)] + ["Docs/sub/report.tar.gz", ".hidden", "README",
                                                           "Trash/plain.txt", "Docs/kept.txt", "Docs/none.txt"]
        for i in range(55):
            self.put_version(f"Docs/d{i}~20261209-090000.txt", f"old {i}")
            self.put_version(f"Docs/d{i}~20261210-101500.txt", f"newest {i}")
        self.put_version("Docs/sub/report.tar~20261210-101500.gz", "tgz")
        self.put_version("~20261210-101500.hidden", "hidden")
        self.put_version("README~20261210-101500", "readme")
        self.put_version("Trash/plain.txt", "trashcan")               # trashcan versioning: untagged name
        self.put_version("Docs/kept~20261210-101500.txt", "older copy")
        (self.root / "Docs").mkdir()
        (self.root / "Docs" / "kept.txt").write_text("arrived again meanwhile", encoding="utf-8")
        self.trip(paths)
        res = self.md.restore("files")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["restored"], 59)
        self.assertEqual(res["already_there"], 1)
        self.assertEqual(res["without_version"], ["Docs/none.txt"])
        self.assertEqual((self.root / "Docs" / "d7.txt").read_text(encoding="utf-8"), "newest 7")
        self.assertEqual((self.root / "Docs" / "sub" / "report.tar.gz").read_text(encoding="utf-8"), "tgz")
        self.assertEqual((self.root / ".hidden").read_text(encoding="utf-8"), "hidden")
        self.assertEqual((self.root / "README").read_text(encoding="utf-8"), "readme")
        self.assertEqual((self.root / "Trash" / "plain.txt").read_text(encoding="utf-8"), "trashcan")
        self.assertEqual((self.root / "Docs" / "kept.txt").read_text(encoding="utf-8"), "arrived again meanwhile")
        self.assertFalse(list(self.root.rglob("~syncthing~*")))
        self.assertFalse([c for c in self.st.calls if c[0] == "restore_versions"])
        # restored BEFORE unpausing: the last pause_folder call is the unpause, after the files were written
        self.assertEqual([c for c in self.st.calls if c[0] == "pause_folder"][-1], ("pause_folder", "files", False))
        self.assertFalse(self.st.cfg_folders["files"]["paused"])
        self.assertFalse(self.md.holding())
        self.assertFalse(any(a["key"] == "massdelete-files" for a in self.ctx.alarms.list()))

    def test_failed_copy_keeps_folder_paused(self):
        paths = [f"Blocked/b{i}.txt" for i in range(60)] + ["../outside.txt"]
        for i in range(60):
            self.put_version(f"Blocked/b{i}~20261210-101500.txt", "x")
        (self.root / "Blocked").write_text("a FILE where the folder should be", encoding="utf-8")
        self.trip(paths)
        res = self.md.restore("files")
        self.assertFalse(res["ok"])
        self.assertEqual(len(res["errors"]), 60)
        self.assertEqual(res["refused"], ["../outside.txt"])
        self.assertTrue(self.st.cfg_folders["files"]["paused"], "the deletes must not spread")
        self.assertTrue(self.md.holding())
        self.assertTrue(any(a["key"] == "massdelete-files" for a in self.ctx.alarms.list()))
        self.assertFalse((self.home / "outside.txt").exists())
        # fixed (the stray file removed): the retry restores everything and only then unpauses
        (self.root / "Blocked").unlink()
        res = self.md.restore("files")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["restored"], 60)
        self.assertTrue((self.root / "Blocked" / "b5.txt").is_file())
        self.assertFalse(self.st.cfg_folders["files"]["paused"])
        self.assertFalse(self.md.holding())
        self.assertFalse((self.home / "outside.txt").exists())

    def test_helpers(self):
        self.assertEqual(go_ext("a.tar.gz"), ".gz")
        self.assertEqual(go_ext(".hidden"), ".hidden")
        self.assertEqual(go_ext("README"), "")
        self.put_version("x~20261210-101500.txt", "1")
        self.put_version("x~20261211-000001.txt", "2")
        self.put_version("x~notastamp.txt", "3")
        self.put_version("xx~20261212-000000.txt", "4")
        got = newest_version(str(self.v), ["x.txt"], {})
        self.assertEqual(os.path.basename(got), "x~20261211-000001.txt")
        self.assertIsNone(newest_version(str(self.v), ["nothing.txt"], {}))


if __name__ == "__main__":
    unittest.main()
