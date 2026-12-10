"""U12 with the REAL Syncthing v2.1.7 binary (two instances on the U12 ports: S = the server, A = a PC):
the versioner facts H12.5 and hub\\clouddrive.py rely on, the v1 -> v2 versioner switch done by hub.stproc, and the
cloud API's delete / restore / insync against a real server folder.

Facts proven here (also written up in KEEP-MECHANICS.md):
 1. the "simple" versioner (v1's) names a version "<stem>~YYYYMMDD-HHMMSS<ext>" and keeps the file's ORIGINAL mtime;
 2. the trashcan cleaner runs on a timer (versioning.cleanupIntervalS, default 3600 s: first run one interval after
    the folder (re)starts, not at once) and deletes by MTIME: after a switch to "trashcan", a version made today of a
    file last changed long ago is purged at the first clean (the hazard), unless its mtime is first raised to its tag
    time (what hub.stproc.fix_version_mtimes does) - then it survives. The lab uses a 5 s interval to see it happen;
 3. the "trashcan" versioner keeps the plain name with mtime = the archive time;
 4. /rest/folder/versions lists both formats under the original name;
 5. a hub move of a server file into .stversions reaches the PC as a delete; moving it back restores it there;
 6. insync: true once the server has indexed AND pulled everything of the entry.
"""
from __future__ import annotations

import os
import re
import time
import unittest
from pathlib import Path
from unittest import mock

import u12_support as S
from u12_stlab import SYNCTHING, Lab, tmp_base, wait_until
from hub import clouddrive as CD
from hub import stproc as SP
from hub.ignore import write_folder_ignores
from hub.st import versioning_simple, versioning_trashcan

S.quiet()
OLD = 1_704_067_200            # 2024-01-01: "last changed long ago"
def fast_trashcan(days: int) -> dict:
    return dict(versioning_trashcan(days), cleanupIntervalS=5)


TAG_RE = re.compile(r"^(?P<stem>.+)~(?P<tag>\d{8}-\d{6})(?P<ext>\.[^.]*)?$")


class VersionsReal(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not SYNCTHING.is_file():
            raise unittest.SkipTest("no syncthing.exe in ServerBuild\\_bin")
        if not Lab.ports_free(("S", "A")):
            raise unittest.SkipTest("the U12 Syncthing test ports are busy")
        cls.base = tmp_base() / f"versions-{os.getpid()}"
        cls.lab = Lab(cls.base, ("S", "A"))
        try:
            cls.lab.start()
            cls.s, cls.a = cls.lab["S"], cls.lab["A"]
            cls.sF, cls.aF = cls.base / "S-Files", cls.base / "A-Files"
            cls.sC, cls.aC = cls.base / "S-Ctl", cls.base / "A-Ctl"
            for d in (cls.sF, cls.aF, cls.sC, cls.aC):
                write_folder_ignores(d, "files")
            cls.lab.add_folder("files", {"S": cls.sF, "A": cls.aF}, versioning=versioning_simple(5, 30))
            cls.lab.add_folder("ctl", {"S": cls.sC, "A": cls.aC}, versioning=versioning_simple(5, 30))
        except BaseException:
            cls.lab.cleanup()
            raise

    @classmethod
    def tearDownClass(cls):
        cls.lab.cleanup()
        S.remove_dir(cls.base)

    # helpers
    def put_on_a(self, folder: Path, fid: str, name: str, data: bytes, mtime=None):
        p = folder / name
        p.write_bytes(data)
        if mtime:
            os.utime(p, (mtime, mtime))
        self.a.scan(fid)
        srv = (self.sF if fid == "files" else self.sC) / name
        self.assertTrue(wait_until(lambda: srv.is_file() and srv.read_bytes() == data, 60), f"{name} reached S")

    def delete_on_a(self, folder: Path, fid: str, name: str):
        (folder / name).unlink()
        self.a.scan(fid)
        srv = (self.sF if fid == "files" else self.sC) / name
        self.assertTrue(wait_until(lambda: not srv.exists(), 60), f"{name} deleted on S")

    @staticmethod
    def versions(root: Path) -> list:
        v = root / ".stversions"
        return sorted(p.name for p in v.iterdir() if p.is_file()) if v.is_dir() else []

    def test_versioning_facts_switch_and_cloud_api(self):
        # ---- 1. simple versioner: tagged name, ORIGINAL mtime ----
        for name in ("doc.txt", "fresh.txt", "gone.txt"):
            self.put_on_a(self.aF, "files", name, name.encode() * 3, OLD)
        self.put_on_a(self.aC, "ctl", "c.txt", b"control", OLD)
        self.delete_on_a(self.aF, "files", "doc.txt")
        self.delete_on_a(self.aC, "ctl", "c.txt")
        self.assertTrue(wait_until(lambda: self.versions(self.sF) and self.versions(self.sC), 30))
        doc_v = self.versions(self.sF)[0]
        m = TAG_RE.match(doc_v)
        self.assertTrue(m, doc_v)
        self.assertEqual((m.group("stem"), m.group("ext")), ("doc", ".txt"))
        tag_t = time.mktime(time.strptime(m.group("tag"), "%Y%m%d-%H%M%S"))
        self.assertLess(abs(tag_t - time.time()), 600)
        self.assertEqual(int((self.sF / ".stversions" / doc_v).stat().st_mtime), OLD)
        ctl_v = self.versions(self.sC)[0]
        self.assertEqual(int((self.sC / ".stversions" / ctl_v).stat().st_mtime), OLD)
        # an untagged old file in the files trash: whatever the format, the cleaner judges by mtime
        anc = self.sF / ".stversions" / "ancient.txt"
        anc.write_bytes(b"ancient")
        os.utime(anc, (OLD, OLD))

        # ---- 2a. the hazard: a plain switch to trashcan purges today's version of an old file ----
        cfg = self.s.st.folder("ctl")
        cfg["versioning"] = dict(versioning_trashcan(30), cleanupIntervalS=5)
        self.s.st.put("/rest/config/folders/ctl", cfg)
        self.assertTrue(wait_until(lambda: not (self.sC / ".stversions" / ctl_v).exists(), 60),
                        "the trashcan cleaner purged a version made minutes ago (it looks at the mtime)")

        # ---- 2b. the hub's switch (hub.stproc): mtime raised to the tag time first -> the version survives ----
        home = self.base / "hub"
        ctx = S.make_ctx(home, st=self.s.st)
        with mock.patch.object(SP, "versioning_trashcan", fast_trashcan):    # the real code path, a 5 s clean timer
            done = ctx.stproc.ensure_server_versioning()
        self.assertEqual(done, ["files"])                    # "apps" is not configured on this lab server
        f = self.s.st.folder("files")
        self.assertTrue(SP.versioning_is_server(f["versioning"]), f["versioning"])
        self.assertFalse(f["paused"])
        self.assertTrue(wait_until(lambda: not anc.exists(), 60), "the cleaner ran (it removed ancient.txt)")
        time.sleep(3)
        self.assertTrue((self.sF / ".stversions" / doc_v).is_file(), "today's version of doc.txt survived")
        self.assertEqual(int((self.sF / ".stversions" / doc_v).stat().st_mtime), int(tag_t))
        self.assertEqual(ctx.stproc.ensure_server_versioning(), [])

        # ---- 3. trashcan: plain name, mtime = archive time ----
        self.delete_on_a(self.aF, "files", "fresh.txt")
        fv = self.sF / ".stversions" / "fresh.txt"
        self.assertTrue(wait_until(fv.is_file, 30))
        self.assertLess(abs(fv.stat().st_mtime - time.time()), 300)

        # ---- 4. /rest/folder/versions lists both under the original names ----
        vers = self.s.st.versions("files")
        self.assertIn("doc.txt", vers)
        self.assertIn("fresh.txt", vers)

        # ---- 5. the cloud API on the real server folder ----
        hub2 = self.base / "hub2"
        ctx2 = S.make_ctx(hub2, conf={"paths": {"files_ws": str(self.sF)}}, st=self.s.st)
        S.write_devices(ctx2, {self.a.device_id: {"name": "pc-a", "folders": {"files": str(self.aF), "apps": None,
                                                                              "rt": None, "extra": {}}}})
        cd = CD.CloudDrive(ctx2)
        listed = cd.deleted("files")
        self.assertEqual({x["path"] for x in listed["items"]}, {"doc.txt", "fresh.txt"})
        r = cd.delete("files", "gone.txt", device=None)
        self.assertEqual(r["state"], "done")
        self.s.scan("files")
        self.assertTrue(wait_until(lambda: not (self.aF / "gone.txt").exists(), 60), "the PC deleted gone.txt too")
        gid = [x["id"] for x in cd.deleted("files")["items"] if x["path"] == "gone.txt"][0]
        r = cd.restore("files", [gid, doc_v])                # a trashcan id and a v1 tagged id
        self.assertEqual(sorted(r["restored"]), ["doc.txt", "gone.txt"])
        self.s.scan("files")
        for name in ("gone.txt", "doc.txt"):
            self.assertTrue(wait_until(lambda: (self.aF / name).is_file() and
                                       (self.aF / name).read_bytes() == name.encode() * 3, 60),
                            f"{name} restored on the server -> back on the PC")

        # ---- 6. insync against the real server ----
        (self.aF / "big").mkdir()
        (self.aF / "big" / "x.bin").write_bytes(os.urandom(3 * 1024 * 1024))
        self.a.scan("files")
        self.assertTrue(wait_until(lambda: self.a.idle("files"), 60))
        seq = int(self.a.status("files").get("sequence") or 0)
        self.assertGreater(seq, 0)
        res = wait_until(lambda: cd.insync("files", "big", self.a.device_id, seq)["in_sync"], 90)
        self.assertTrue(res, cd.insync("files", "big", self.a.device_id, seq))
        self.assertTrue((self.sF / "big" / "x.bin").is_file())
        r = cd.insync("files", "big", self.a.device_id, seq + 1000)
        self.assertFalse(r["in_sync"])
        r = cd.insync("files", "not-there", self.a.device_id, seq)
        self.assertFalse(r["in_sync"])


if __name__ == "__main__":
    unittest.main()
