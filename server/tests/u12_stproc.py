"""U12: server versioning (H12.5) in hub\\stproc.py - new base folders get trashcan / 30 days; existing v1 folders
(simple versioner) are switched without losing a version: pause, raise each tagged version's file time to its tag time,
then ONE config write (trashcan + unpaused), with a journal so a hub that dies halfway finishes at the next adoption.
The versioner facts this relies on are proven with the real binary in u12_st_versions_real.py."""
from __future__ import annotations

import os
import time
import unittest
from pathlib import Path

import u12_support as S
from hub import stproc as SP
from hub.st import STError, versioning_simple
from hub.testkit import FakeST

S.quiet()


class PutST(FakeST):
    """FakeST plus PUT /rest/config/folders/<id> (what the switch uses) and an optional failure."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.fail_put = False
        self.puts: list = []

    def put(self, path, body=None, params=None, timeout=None):
        self._rec("put", path)
        if self.fail_put:
            raise STError(500, "boom")
        fid = path.rsplit("/", 1)[-1]
        if not path.startswith("/rest/config/folders/") or fid not in self.cfg_folders:
            raise STError(404, "no such folder")
        self.puts.append((fid, dict(body)))
        self.cfg_folders[fid] = dict(body)
        return {}


class Pure(unittest.TestCase):
    def test_server_versioning(self):
        v = SP.server_versioning()
        self.assertEqual(v["type"], "trashcan")
        self.assertEqual(v["params"]["cleanoutDays"], "30")
        self.assertTrue(SP.versioning_is_server(v))
        v2 = SP.server_versioning({"type": "simple", "fsPath": "D:\\Versions", "fsType": "basic",
                                   "params": {"keep": "10"}})
        self.assertEqual(v2["fsPath"], "D:\\Versions")
        self.assertNotIn("keep", v2["params"])
        for bad in (None, {}, {"type": "simple", "params": {"cleanoutDays": "30"}},
                    {"type": "trashcan", "params": {"cleanoutDays": "7"}}, {"type": "trashcan",
                                                                           "params": {"cleanoutDays": "x"}}):
            self.assertFalse(SP.versioning_is_server(bad))

    def test_untag(self):
        t = time.mktime((2026, 12, 1, 10, 15, 0, 0, 0, -1))
        self.assertEqual(SP.untag_version_name("a~20261201-101500.txt"), ("a.txt", t))
        self.assertEqual(SP.untag_version_name("a b~20261201-101500"), ("a b", t))
        self.assertEqual(SP.untag_version_name("a.tar~20261201-101500.gz"), ("a.tar.gz", t))
        self.assertEqual(SP.untag_version_name("plain.txt"), ("plain.txt", None))
        self.assertEqual(SP.untag_version_name("x~20261399-999999.txt"), ("x~20261399-999999.txt", None))

    def test_versions_dir(self):
        self.assertEqual(SP.versions_dir({"path": "C:\\F"}), Path("C:\\F") / ".stversions")
        self.assertEqual(SP.versions_dir({"path": "C:\\F", "versioning": {"fsPath": "D:\\V"}}), Path("D:\\V"))
        self.assertEqual(SP.versions_dir({"path": "C:\\F", "versioning": {"fsPath": "old"}}), Path("C:\\F\\old"))
        self.assertIsNone(SP.versions_dir({}))

    def test_fix_version_mtimes(self):
        d = S.fresh_dir("mtimes")
        try:
            v = d / ".stversions"
            (v / "sub").mkdir(parents=True)
            old = v / "sub" / "a~20261201-101500.txt"
            old.write_bytes(b"a")
            os.utime(old, (1_600_000_000, 1_600_000_000))       # simple keeps the ORIGINAL mtime: an old one
            newer = v / "b~20261201-101500.txt"
            newer.write_bytes(b"b")                              # mtime now > tag: never lowered
            plain = v / "c.txt"
            plain.write_bytes(b"c")
            os.utime(plain, (1_600_000_000, 1_600_000_000))     # trashcan format: untouched
            self.assertEqual(SP.fix_version_mtimes(v), 1)
            tag = time.mktime((2026, 12, 1, 10, 15, 0, 0, 0, -1))
            self.assertEqual(int(old.stat().st_mtime), int(tag))
            self.assertGreater(newer.stat().st_mtime, tag)
            self.assertEqual(int(plain.stat().st_mtime), 1_600_000_000)
            self.assertEqual(SP.fix_version_mtimes(v), 0)        # idempotent
            self.assertEqual(SP.fix_version_mtimes(d / "missing"), 0)
        finally:
            S.remove_dir(d)


class Switch(unittest.TestCase):
    def setUp(self):
        self.home = S.fresh_dir("stswitch")
        self.st = PutST(my_id=S.ASUS)
        self.ctx = S.make_ctx(self.home, st=self.st)
        self.k = self.ctx.stproc
        p = self.ctx.paths
        self.apps, self.files = Path(p.apps_ws), Path(p.files_ws)

    def tearDown(self):
        S.remove_dir(self.home)

    def v1_folders(self):
        """What v1 made: simple versioner, keep 10/5, 30 days; one old version in files."""
        from hub.ignore import write_folder_ignores
        for fid, path, keep in (("apps", self.apps, 10), ("files", self.files, 5)):
            write_folder_ignores(path, fid)
            self.st.add_folder(fid, path, fid.title(), "sendreceive", versioning_simple(keep, 30))
        v = self.files / ".stversions" / "Docs"
        v.mkdir(parents=True)
        self.old = v / "a~20261201-101500.txt"
        self.old.write_bytes(b"old")
        os.utime(self.old, (1_600_000_000, 1_600_000_000))

    def test_new_folders_get_trashcan(self):
        added = self.k.ensure_base_folders()
        self.assertEqual(added, ["apps", "files"])
        for fid in added:
            v = self.st.cfg_folders[fid]["versioning"]
            self.assertTrue(SP.versioning_is_server(v), v)
        self.assertEqual(self.k.ensure_server_versioning(), [])     # nothing to switch
        self.assertEqual(self.st.puts, [])

    def test_switch_v1_folders(self):
        self.v1_folders()
        done = self.k.ensure_server_versioning()
        self.assertEqual(done, ["apps", "files"])
        for fid in done:
            cfg = self.st.cfg_folders[fid]
            self.assertTrue(SP.versioning_is_server(cfg["versioning"]))
            self.assertFalse(cfg["paused"])
        # paused first, then one PUT with versioning + paused=False
        calls = [c for c in self.st.calls if c[0] in ("pause_folder", "put")]
        self.assertEqual(calls, [("pause_folder", "apps", True), ("put", "/rest/config/folders/apps"),
                                 ("pause_folder", "files", True), ("put", "/rest/config/folders/files")])
        self.assertTrue(all(body["paused"] is False for _f, body in self.st.puts))
        tag = time.mktime((2026, 12, 1, 10, 15, 0, 0, 0, -1))
        self.assertEqual(int(self.old.stat().st_mtime), int(tag))
        self.assertEqual(self.ctx.state.read_json(SP.VERSIONING_JOURNAL, default={}).get("paused_by_hub"), [])
        self.assertEqual(self.k.ensure_server_versioning(), [])     # idempotent

    def test_pull_order_code_first(self):
        # 2026-12-14: Apps takes the smallest waiting files first (Reverse Trading's code before big files)
        self.k.ensure_base_folders()
        self.assertEqual(self.st.cfg_folders["apps"]["order"], "smallestFirst")      # new folders get it at once
        self.assertEqual(self.st.cfg_folders["files"]["order"], "random")            # Files is left alone
        self.assertEqual(self.k.ensure_pull_order(), [])
        self.st.cfg_folders["apps"]["order"] = "random"                              # an existing (older) folder
        self.assertEqual(self.k.ensure_pull_order(), ["apps"])
        self.assertEqual(self.st.cfg_folders["apps"]["order"], "smallestFirst")
        self.assertIn(("set_folder_order", "apps", "smallestFirst"), self.st.calls)
        self.assertEqual(self.k.ensure_pull_order(), [])                             # idempotent
        self.assertEqual(self.st.cfg_folders["apps"]["versioning"]["type"], "trashcan")   # nothing else touched
        with self.assertRaises(ValueError):
            from hub.st import ST
            ST.set_folder_order(None, "apps", "fastest")

    def test_skip_folder_paused_by_someone_else(self):
        self.v1_folders()
        self.st.cfg_folders["files"]["paused"] = True                # e.g. the mass-delete guard
        done = self.k.ensure_server_versioning()
        self.assertEqual(done, ["apps"])
        self.assertTrue(self.st.cfg_folders["files"]["paused"])
        self.assertEqual(self.st.cfg_folders["files"]["versioning"]["type"], "simple")
        self.assertEqual(int(self.old.stat().st_mtime), 1_600_000_000)

    def test_failure_unpauses(self):
        self.v1_folders()
        self.st.fail_put = True
        self.assertEqual(self.k.ensure_server_versioning(), [])
        for fid in ("apps", "files"):
            self.assertFalse(self.st.cfg_folders[fid]["paused"])
            self.assertEqual(self.st.cfg_folders[fid]["versioning"]["type"], "simple")
        self.assertEqual(self.ctx.state.read_json(SP.VERSIONING_JOURNAL, default={}).get("paused_by_hub"), [])
        self.st.fail_put = False
        self.assertEqual(self.k.ensure_server_versioning(), ["apps", "files"])

    def test_resume_after_a_crash(self):
        self.v1_folders()
        # the hub died after pausing "files" (journal says so)
        self.st.cfg_folders["files"]["paused"] = True
        self.ctx.state.write_json_atomic(SP.VERSIONING_JOURNAL, {"paused_by_hub": ["files"]})
        done = self.k.ensure_server_versioning()
        self.assertEqual(done, ["apps", "files"])
        self.assertFalse(self.st.cfg_folders["files"]["paused"])
        # died after the config write but before clearing the journal, folder still paused by an old write
        self.st.cfg_folders["apps"]["paused"] = True
        self.ctx.state.write_json_atomic(SP.VERSIONING_JOURNAL, {"paused_by_hub": ["apps"]})
        self.assertEqual(self.k.ensure_server_versioning(), [])
        self.assertFalse(self.st.cfg_folders["apps"]["paused"])
        self.assertEqual(self.ctx.state.read_json(SP.VERSIONING_JOURNAL, default={}).get("paused_by_hub"), [])

    def test_adopt_runs_the_switch(self):
        self.v1_folders()
        self.k.device_id = lambda: S.ASUS
        self.assertTrue(self.k.adopt())
        for fid in ("apps", "files"):
            self.assertTrue(SP.versioning_is_server(self.st.cfg_folders[fid]["versioning"]))


if __name__ == "__main__":
    unittest.main()
