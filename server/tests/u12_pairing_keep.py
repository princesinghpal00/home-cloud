"""U12: the hub.pairing parts of the v2 cloud drive - keep lists and keep requests in devices.json (H12.2/H13),
the PC ignore variant served at /ignore/<kind>/pc.txt, the join defaults for the new %USERPROFILE%\\Home Cloud folder
(H12.6), trashcan versioning for new server folders (H12.5) and keep lists surviving a re-join."""
from __future__ import annotations

import json
import shutil
import unittest
from pathlib import Path

import u12_support as S
from hub import ignore as I
from hub import pairing as P
from hub import stproc as SP
from hub.testkit import FakeST, TestHub, http

S.quiet()
PC1, PC2 = S.LAPTOP, S.HOMEPC


class Clock:
    def __init__(self, t: float = 1_800_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


class FakeChat:
    def post(self, *a, **kw):
        return {"ok": True}


def fake_exe(ctx) -> None:
    p = Path(ctx.home) / "fake-syncthing.exe"
    p.write_bytes(b"MZ fake")
    ctx.stproc.exe = p
    ctx.stproc.exe_info = lambda: {"version": "v2.1.7", "sha256": "AB" * 32, "size": 1234, "exists": True}


class Base(unittest.TestCase):
    def setUp(self):
        self.home = S.fresh_dir("pairkeep")
        self.st = FakeST(S.ASUS)
        self.ctx = S.make_ctx(self.home, st=self.st)
        self.clock = Clock()
        self.pg = P.Pairing(self.ctx, clock=self.clock)
        self.ctx.pairing = self.pg
        self.ctx.chat = FakeChat()

    def tearDown(self):
        S.remove_dir(self.home)

    def body(self, code, dev=PC1, **kw):
        b = {"code": code, "device_id": dev, "name": kw.pop("name", "laptop"), "computer": "LAPTOP",
             "folders": {"apps": r"C:\Users\x\Desktop\APPLICATIONS", "files": r"C:\Users\x\Home Cloud", "rt": None,
                         "extra": {}},
             "detect": {"apps_found": [], "rt_mode": "none", "onedrive_desktop": False, "local_engines_stopped": []}}
        b.update(kw)
        return b

    def pair(self, dev=PC1, **kw):
        return self.pg.pair(self.body(self.pg.create_code(files=True, apps=True)["code"], dev=dev, **kw))


class KeepStorage(Base):
    def test_clean_names(self):
        c = P.Pairing.clean_keep_names
        self.assertIsNone(c(None))
        self.assertEqual(c("x"), [])
        # review 2026-12-10: a leading space is a valid name now (kept as "[ ]x"); a trailing space is not (Windows
        # and Syncthing cannot use such a name), nor is whitespace alone
        self.assertEqual(c(["Docs", "docs", "a/b", "", ".stkeep", 5, "Photos [2024]", " x", "y ", " "]),
                         ["Docs", "Photos [2024]", " x"])
        self.assertEqual(len(c([f"n{i}" for i in range(P.KEEP_NAMES_MAX + 10)])), P.KEEP_NAMES_MAX)

    def test_set_and_read(self):
        self.pair()
        self.assertEqual(self.pg.keep_lists(PC1), {"apps": None, "files": None, "at": None, "source": None})
        self.assertTrue(self.pg.set_keep_lists(PC1, {"files": ["Docs", "DOCS", "x/y"]}, "agent"))
        self.assertFalse(self.pg.set_keep_lists(PC1, {"files": ["Docs"]}, "agent"))       # unchanged
        k = self.pg.keep_lists(PC1)
        self.assertEqual((k["files"], k["apps"], k["source"], k["at"]), (["Docs"], None, "agent", self.clock.t))
        self.assertTrue(self.pg.set_keep_lists(PC1, {"apps": [], "rt": ["ignored"]}, "api"))
        k = self.pg.keep_lists(PC1)
        self.assertEqual((k["files"], k["apps"]), (["Docs"], []))                          # [] = keeps nothing
        self.assertTrue(self.pg.set_keep_lists(PC1, {"files": None}))                       # None = unknown again
        self.assertIsNone(self.pg.keep_lists(PC1)["files"])
        with self.assertRaises(KeyError):
            self.pg.set_keep_lists(S.UNKNOWN, {"files": []})
        with self.assertRaises(KeyError):
            self.pg.keep_lists(S.UNKNOWN)
        raw = json.loads(Path(self.ctx.paths.devices_json).read_text(encoding="utf-8"))
        self.assertIn("keep", raw["devices"][PC1])

    def test_requests_trimmed_open_ones_kept(self):
        self.pair()

        def add(reqs):
            for i in range(250):
                reqs.append({"id": f"r-{i:012x}", "state": "done", "name": f"n{i}"})
            for i in range(3):
                reqs.append({"id": f"r-open{i:08x}", "state": "queued" if i else "sent", "name": f"o{i}"})
        out = self.pg.update_keep_requests(PC1, add)
        self.assertEqual(len(out), P.KEEP_REQUESTS_MAX)
        self.assertEqual(sum(1 for r in out if r["state"] in ("queued", "sent")), 3)
        self.assertEqual(out[-1]["name"], "n249")                       # the newest finished ones stay
        self.assertEqual(len(self.pg.keep_requests(PC1)), P.KEEP_REQUESTS_MAX)
        with self.assertRaises(KeyError):
            self.pg.update_keep_requests(S.UNKNOWN, lambda r: None)

    def test_rejoin_keeps_lists_and_requests(self):
        r = self.pair()
        self.assertEqual(r["ignore_variant"], "pc")
        self.assertEqual(r["files_default"], "%USERPROFILE%\\Home Cloud")
        self.assertEqual(r["files_dir_name"], "Home Cloud")
        self.assertIn(r["keep"], ({}, None, {"apps": None, "files": None}))
        self.pg.set_keep_lists(PC1, {"files": ["Docs"], "apps": ["myapp"]})
        self.pg.update_keep_requests(PC1, lambda reqs: reqs.append({"id": "r-000000000001", "state": "queued"}))
        self.clock.t += 100
        r = self.pair()                                                   # a repair / re-join of the same PC
        self.assertTrue(r["rejoin"])
        k = self.pg.keep_lists(PC1)
        self.assertEqual((k["files"], k["apps"]), (["Docs"], ["myapp"]))
        self.assertEqual(r["keep"]["files"], ["Docs"])
        self.assertEqual([x["id"] for x in self.pg.keep_requests(PC1)], ["r-000000000001"])
        # a different PC starts with nothing
        self.pair(dev=PC2, name="home-pc")
        self.assertIsNone(self.pg.keep_lists(PC2)["files"])

    def test_new_server_folders_use_trashcan(self):
        self.pair(folders={"apps": r"C:\A", "files": r"C:\F", "rt": r"C:\RT", "extra": {}})
        for fid in ("apps", "files"):
            self.assertTrue(SP.versioning_is_server(self.st.cfg_folders[fid]["versioning"]), fid)
        self.assertEqual(self.st.cfg_folders["rt"]["versioning"]["type"], "simple")        # app folders as v1
        # the server's own .stignore has no keep part (the server keeps everything)
        self.assertEqual((Path(self.ctx.paths.files_ws) / ".stignore").read_bytes(),
                         I.read_template("files", "server"))
        self.assertFalse((Path(self.ctx.paths.files_ws) / ".stkeep").exists())


class JoinRender(Base):
    def test_files_dir_placeholder(self):
        fake_exe(self.ctx)
        code = self.pg.create_code(files=True, apps=False)["code"]
        rec = self.pg._joins()["codes"][code]
        text = self.pg.render_join(code, rec)                    # today's join.ps1 (no placeholder): unchanged
        self.assertNotIn("__HC_", text)
        tdir = self.home / "templates-copy"
        shutil.copytree(self.ctx.paths.templates, tdir)
        jp = tdir / "join.ps1"
        jp.write_text(jp.read_text(encoding="ascii") + "\r\n$HcFilesDir = '__HC_FILES_DIR__'\r\n", encoding="ascii")
        self.ctx.paths.templates = tdir
        text = self.pg.render_join(code, rec)
        self.assertIn("$HcFilesDir = 'Home Cloud'", text)
        self.assertNotIn("__HC_", text)
        self.assertIn("__HC_FILES_DIR__", P.OPTIONAL_PLACEHOLDERS)


class IgnoreRoutes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.home = S.fresh_dir("ignroutes")
        cls.port = S.pick_port(S.HUB_PORTS)
        cls.hub = TestHub(cls.home, cls.port, st=FakeST(S.ASUS), modules=["hub.pairing"]).start()

    @classmethod
    def tearDownClass(cls):
        cls.hub.stop()
        S.remove_dir(cls.home)

    def test_parts(self):
        for kind in ("apps", "single", "files"):
            for part, want in (("pc", "pc"), ("server", "server"), ("local", "server"), ("shared", "shared")):
                with self.subTest(kind=kind, part=part):
                    s, h, raw = http("GET", f"{self.hub.url}/ignore/{kind}/{part}.txt")
                    self.assertEqual(s, 200)
                    self.assertEqual(raw, I.read_template(kind, want))
                    self.assertTrue(h["content-type"].startswith("text/plain"))
        s, h, raw = http("GET", f"{self.hub.url}/ignore/files/pc.txt")
        self.assertTrue(raw.rstrip().endswith(b"/*"))
        for bad in ("/ignore/files/client.txt", "/ignore/rt/pc.txt", "/ignore/files/pc", "/ignore/files/../x.txt",
                    "/ignore/files/PC.txt"):
            with self.subTest(bad=bad):
                self.assertEqual(http("GET", self.hub.url + bad)[0], 404)


if __name__ == "__main__":
    unittest.main()
