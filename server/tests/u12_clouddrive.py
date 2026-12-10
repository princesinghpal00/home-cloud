"""U12: hub\\clouddrive.py - the v2 cloud API (H12.8) against an in-process test hub with the real hub.agents and
hub.pairing modules: path rules, list (kept_on / origin / obsidian_vault), ranged GETs, chunked resumable uploads with
the H12.7 conflict rule, mkdir / rename / delete-to-trash / Recently deleted / restore, insync (H12.4), keep requests
through the agent action channel (new action "keep"), vaults (H19), and the gateway rules (4 MiB POST bodies, 8 MiB
GET answers, only ETag/Last-Modified survive the gateway)."""
from __future__ import annotations

import http.client as httpclient
import http.server as httpserver
import json
import os
import random
import re
import shutil
import threading
import time
import unittest
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

import u12_support as S
from hub import agents as A
from hub import clouddrive as CD
from hub import pairing as P
from hub.testkit import TestHub, http, http_json
from hub.web import HttpError

S.quiet()
MiB = 1024 * 1024


def rnd(n: int, seed: int = 1) -> bytes:
    return random.Random(seed).randbytes(n)


# ---- pure rules ------------------------------------------------------------------------------------------------------

BAD_PATHS = ["..", "../x", "a/../b", "a/..", ".", "a/./b", "a//b", "/abs", "\\abs", "\\\\server\\share\\x",
             "//server/share/x", "C:x", "C:\\Windows", "c:/windows/win.ini", "a.txt:secret", "a.txt::$DATA",
             "\\\\?\\C:\\x", "\\\\.\\PhysicalDrive0", "CON", "con.txt", "nul", "Nul.log", "COM1", "lpt9.txt",
             "AUX", "conin$", "name.", "name ", "dir./x", "a\x00b", "a*b", 'a"b', "a?b", "a<b", "a>b", "a|b",
             "x" * 256, "a/" * 600, "COM\u00b9"]


class PureRules(unittest.TestCase):
    def test_split_ok(self):
        self.assertEqual(CD.split_rel("a/b.txt"), ["a", "b.txt"])
        self.assertEqual(CD.split_rel("a\\b"), ["a", "b"])
        self.assertEqual(CD.split_rel("a/"), ["a"])
        self.assertEqual(CD.split_rel(""), [])
        self.assertEqual(CD.split_rel(None), [])
        self.assertEqual(CD.split_rel("Photos [2024]/Bericht \u20ac {1}.txt"), ["Photos [2024]",
                                                                             "Bericht \u20ac {1}.txt"])
        self.assertEqual(CD.split_rel("console.txt"), ["console.txt"])

    def test_split_rejects(self):
        for bad in BAD_PATHS:
            with self.subTest(bad=bad[:40]):
                with self.assertRaises(HttpError) as cm:
                    CD.split_rel(bad)
                self.assertEqual(cm.exception.status, 400)
        with self.assertRaises(HttpError):
            CD.split_rel(["a"])

    def test_deny_table(self):
        deny = [("files", [".stfolder"], 404), ("files", [".stkeep"], 404), ("files", [".stversions", "a"], 404),
                ("files", [".stignore"], 404), ("files", [".stglobalignore"], 404),
                ("files", [".server"], 403), ("files", [".server", "claim.json"], 403),
                ("files", ["data"], 403), ("files", ["Projects", "data", "x.csv"], 403),
                ("files", [".env"], 403), ("files", ["a", ".env.local"], 403), ("files", ["k.pem"], 403),
                ("files", ["x.KEY"], 403), ("files", ["hanko.json"], 403), ("files", ["id_rsa"], 403),
                ("files", ["repo", ".git", "config"], 403), ("files", ["~syncthing~a.txt.tmp"], 403),
                ("files", [".syncthing.a.txt.tmp"], 403), ("files", ["a.hubpart"], 403),
                ("files", ["x", "b.hubtmp"], 403), ("files", ["Notes", ".obsidian", "workspace.json"], 403),
                ("files", ["Notes", ".obsidian", "workspace-mobile.json"], 403),
                ("files", ["Notes", ".obsidian", "cache"], 403),
                ("apps", ["myapp", "data"], 403), ("apps", ["myapp", "data", "config.json"], 403),
                ("apps", ["myapp", "node_modules", "x.js"], 403), ("apps", ["myapp", ".venv"], 403),
                ("apps", ["myapp", "__pycache__", "x.pyc"], 403), ("apps", ["myapp", "logs"], 403),
                ("apps", [".stkeep"], 404)]
        allow = [("files", ["Docs", "a.txt"]), ("files", ["database.txt"]), ("files", ["Notes", ".obsidian",
                                                                                       "app.json"]),
                 ("files", ["a", ".env.example"]), ("files", [".env.sample"]), ("files", ["envelope.txt"]),
                 ("apps", ["myapp", "main.py"]), ("apps", ["_server", "x.md"]), ("apps", ["SERVER-APPS.md"]),
                 ("apps", ["CLAUDE.md"]), ("apps", ["myapp", "database.py"])]
        for kind, parts, code in deny:
            with self.subTest(deny=(kind, parts)):
                self.assertEqual(CD.deny(kind, parts)[0], code)
        for kind, parts in allow:
            with self.subTest(allow=(kind, parts)):
                self.assertEqual(CD.deny(kind, parts), (0, ""))
        # read-only for the app, written by the hub
        for parts in (["_server", "x.md"], ["SERVER-APPS.md"], ["server-apps.md"]):
            with self.subTest(write=parts):
                self.assertEqual(CD.deny("apps", parts, write=True)[0], 403)
        self.assertEqual(CD.deny("apps", ["CLAUDE.md"], write=True), (0, ""))

    def test_conflict_name(self):
        t = time.mktime((2026, 12, 10, 14, 5, 0, 0, 0, -1))
        self.assertEqual(CD.conflict_name("report.docx", "laptop", t),
                         "report (conflict from laptop 2026-12-10 14.05).docx")
        self.assertEqual(CD.conflict_name("notes", "home-pc", t), "notes (conflict from home-pc 2026-12-10 14.05)")
        self.assertEqual(CD.conflict_name(".bashrc", "x", t), ".bashrc (conflict from x 2026-12-10 14.05)")
        self.assertEqual(CD.conflict_name("a.tar.gz", "x", t), "a.tar (conflict from x 2026-12-10 14.05).gz")
        name = CD.conflict_name("a.txt", 'lap:top*?"<>|/\\ ', t)
        self.assertEqual(name, "a (conflict from laptop 2026-12-10 14.05).txt")
        self.assertEqual(CD.conflict_name("a.txt", "", t), "a (conflict from another computer 2026-12-10 14.05).txt")
        CD.split_rel(name)                                   # a valid Windows name

    def test_etag(self):
        self.assertEqual(CD.etag_for(5, 123, "ab" * 32), '"sha256-' + "ab" * 32 + '-5"')
        self.assertEqual(CD.etag_for(5, 123, None), '"size-5-123"')

    def test_clean_keep_args(self):
        ok = CD.clean_keep_args({"folder": "files", "name": "Photos [2024]", "keep": True, "extra": 1})
        self.assertEqual(ok, {"folder": "files", "name": "Photos [2024]", "keep": True})
        ok = CD.clean_keep_args({"folder": "apps", "name": "new", "keep": True, "request_id": "r-0123456789ab",
                                 "rename_from": "old"})
        self.assertEqual(ok["rename_from"], "old")
        for bad in ({"folder": "rt", "name": "x", "keep": True}, {"folder": "files", "name": "a/b", "keep": True},
                    {"folder": "files", "name": "..", "keep": True}, {"folder": "files", "name": ".stkeep",
                                                                      "keep": True},
                    {"folder": "files", "name": "x", "keep": "yes"}, {"folder": "files", "name": "x"},
                    {"folder": "files", "name": "x", "keep": True, "request_id": "bad"},
                    {"folder": "files", "name": "x", "keep": True, "rename_from": "a\\b"}, None, "x"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    CD.clean_keep_args(bad)

    def test_register_agent_action(self):
        self.assertTrue(CD.register_agent_action())
        self.assertTrue(CD.register_agent_action())         # idempotent
        self.assertEqual(A.ACTIONS.count("keep"), 1)
        self.assertEqual(A.Agents.clean_args("keep", {"folder": "files", "name": "x", "keep": False}),
                         {"folder": "files", "name": "x", "keep": False})
        with self.assertRaises(ValueError):
            A.Agents.clean_args("keep", {"folder": "files", "name": "../x", "keep": True})
        self.assertEqual(A.Agents.clean_args("rescan", {"folder": "files"}), {"folder": "files"})
        self.assertEqual(A.Agents.clean_args("ping", {"x": 1}), {})
        # v2 integration: agents.py lists "keep" itself and calls clean_keep_args, so U12's stand-in patch is not
        # needed and must not be applied (register_agent_action is a no-op then)
        self.assertIn("keep", A.ACTIONS)
        self.assertFalse(getattr(A.Agents.clean_args, "_u12_keep", False))


# ---- the HTTP API ----------------------------------------------------------------------------------------------------

class DriveBase(unittest.TestCase):
    """One test hub per class; every test makes its own names (no order dependence)."""
    MODULES = ["hub.agents", "hub.pairing", "hub.clouddrive"]

    @classmethod
    def setUpClass(cls):
        cls.home = S.fresh_dir(cls.__name__.lower())
        cls.port = S.pick_port(S.HUB_PORTS)
        cls.st = S.InsyncST(my_id=S.ASUS)
        cls.hub = TestHub(cls.home, cls.port, st=cls.st, modules=cls.MODULES)
        p = cls.hub.ctx.paths
        cls.files, cls.apps = Path(p.files_ws), Path(p.apps_ws)
        cls.files.mkdir(parents=True, exist_ok=True)
        cls.apps.mkdir(parents=True, exist_ok=True)
        for d in (cls.files, cls.apps):
            (d / ".stfolder").mkdir(exist_ok=True)
            (d / ".stignore").write_text("// x\n", encoding="utf-8")
        S.write_devices(cls.hub.ctx, {
            S.LAPTOP: {"name": "laptop", "keep": {"files": ["Docs", "Photos [2024]"], "at": 1, "source": "agent"}},
            S.HOMEPC: {"name": "home-pc", "folders": {"files": "C:\\Users\\princ\\Cloud", "apps": "C:\\Apps",
                                                      "rt": None, "extra": {}}},
            S.WORKPC: {"name": "work-pc", "folders": {"files": None, "apps": "D:\\Apps", "rt": None, "extra": {}},
                       "keep": {"apps": ["myapp"]}}})
        cls.seed()
        cls.hub.start()
        cls.ctx = cls.hub.ctx
        cls.cd = cls.ctx.clouddrive

    @classmethod
    def seed(cls):
        pass

    @classmethod
    def tearDownClass(cls):
        cls.hub.stop()
        S.remove_dir(cls.home)

    # helpers
    def q(self, route, **kw):
        return f"{route}?{urllib.parse.urlencode(kw)}"

    def jget(self, route, **kw):
        return self.hub.get(self.q(route, **kw))

    def jpost(self, route, body):
        return self.hub.post(route, body)

    def upload(self, folder, path, data: bytes, base=None, device=None, chunk=4 * MiB, mtime=None):
        body = {"folder": folder, "path": path, "size": len(data), "sha256": S.sha(data), "base_sha256": base}
        if device:
            body["device"] = device
        if mtime:
            body["mtime"] = mtime
        s, r = self.jpost("/api/cloud/upload/start", body)
        self.assertEqual(s, 200, r)
        uid = r["upload_id"]
        off = r["received"]
        while off < len(data):
            part = data[off:off + chunk]
            s, _h, raw = http("POST", self.hub.url + self.q("/api/cloud/upload/chunk", upload_id=uid, offset=off),
                              part, {"Content-Type": "application/octet-stream"})
            self.assertEqual(s, 200, raw[:300])
            off += len(part)
        s, r = self.jpost("/api/cloud/upload/finish", {"upload_id": uid})
        return s, r, uid


class DriveHttp(DriveBase):
    @classmethod
    def seed(cls):
        f, a = cls.files, cls.apps
        for rel, data in {"Docs/a.txt": b"hello", "Docs/sub/b.txt": b"bee", "Notes/n.md": b"# note",
                          "Notes/.obsidian/app.json": b"{}", "Notes/.obsidian/workspace.json": b"{}",
                          "Photos [2024]/p 1.jpg": b"jpg", ".server/claim.json": b"{}",
                          "data/secret.txt": b"SECRET-1", ".env": b"SECRET-2", ".stkeep": b"!/Docs\n",
                          "Projects/data/x.csv": b"SECRET-4", "Projects/plan.txt": b"plan",
                          "loose.txt": b"loose", "big.bin": rnd(10 * MiB + 123)}.items():
            p = f / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
        for rel, data in {"myapp/main.py": b"print(1)\n", "myapp/data/config.json": b"SECRET-3",
                          "myapp/node_modules/x.js": b"x", "SERVER-APPS.md": b"# apps", "_server/info.md": b"i",
                          "CLAUDE.md": b"# c", "other/readme.txt": b"r"}.items():
            p = a / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)

    # -- roots / list --
    def test_roots(self):
        s, r = self.hub.get("/api/cloud/roots")
        self.assertEqual(s, 200)
        self.assertEqual([x["id"] for x in r["roots"]], ["files", "apps"])
        self.assertEqual(r["max_range"], 8 * MiB)
        self.assertEqual(r["chunk_size"], 4 * MiB)

    def test_list_files_top(self):
        s, r = self.jget("/api/cloud/list", folder="files")
        self.assertEqual(s, 200, r)
        names = [e["name"] for e in r["entries"]]
        for hidden in (".server", "data", ".env", ".stkeep", ".stfolder", ".stignore"):
            self.assertNotIn(hidden, names)
        types = [x["type"] for x in r["entries"]]
        self.assertEqual(types, sorted(types))                                     # folders first, then files
        dirs = [x["name"] for x in r["entries"] if x["type"] == "dir"]
        self.assertEqual(dirs, sorted(dirs, key=str.casefold))
        for n in ("Docs", "Notes", "Photos [2024]", "Projects", "loose.txt", "big.bin"):
            self.assertIn(n, names)
        e = {x["name"]: x for x in r["entries"]}
        self.assertEqual(e["Docs"]["kept_on"], ["home-pc", "laptop"])                 # home-pc: no list = v1 = all
        self.assertEqual(e["Notes"]["kept_on"], ["home-pc"])
        self.assertTrue(e["Notes"]["obsidian_vault"])
        self.assertFalse(e["Docs"]["obsidian_vault"])
        self.assertEqual(e["Docs"]["type"], "dir")
        self.assertIsNone(e["Docs"]["size"])
        self.assertEqual(e["loose.txt"]["size"], 5)
        self.assertFalse(e["loose.txt"]["deleted"])
        self.assertIn("origin", e["loose.txt"])
        self.assertFalse(r["truncated"])
        # sha256 shows once the background hasher had the file (<= 64 MiB)
        ok = S.wait_until(lambda: "sha256" in {x["name"]: x for x in self.jget("/api/cloud/list", folder="files")[1][
            "entries"]}["loose.txt"], 10)
        self.assertTrue(ok)
        e = {x["name"]: x for x in self.jget("/api/cloud/list", folder="files")[1]["entries"]}
        self.assertEqual(e["loose.txt"]["sha256"], S.sha(b"loose"))

    def test_list_device_and_subdir(self):
        s, r = self.jget("/api/cloud/list", folder="files", device="laptop")
        self.assertEqual(s, 200, r)
        e = {x["name"]: x for x in r["entries"]}
        self.assertTrue(e["Docs"]["kept_here"])
        self.assertTrue(e["Photos [2024]"]["kept_here"])
        self.assertFalse(e["Notes"]["kept_here"])
        self.assertEqual(r["device"]["keep_mode"], "list")
        s, r = self.jget("/api/cloud/list", folder="files", path="Docs", device=S.LAPTOP)
        self.assertEqual(s, 200, r)
        self.assertTrue(r["device"]["kept"])
        self.assertEqual(r["kept_on"], ["home-pc", "laptop"])
        self.assertTrue({"a.txt", "sub"} <= {x["name"] for x in r["entries"]})
        self.assertTrue(all(x["kept_on"] == ["home-pc", "laptop"] for x in r["entries"]))
        s, r = self.jget("/api/cloud/list", folder="files", path="Notes/.obsidian")
        self.assertEqual([x["name"] for x in r["entries"]], ["app.json"])            # workspace.json never shown
        s, r = self.jget("/api/cloud/list", folder="files", path="Projects")
        self.assertEqual([x["name"] for x in r["entries"]], ["plan.txt"])
        self.assertEqual(self.jget("/api/cloud/list", folder="files", device=S.UNKNOWN)[0], 404)

    def test_list_apps(self):
        s, r = self.jget("/api/cloud/list", folder="apps")
        e = {x["name"]: x for x in r["entries"]}
        self.assertTrue({"myapp", "_server", "other", "SERVER-APPS.md", "CLAUDE.md"} <= set(e))
        self.assertFalse({".stfolder", ".stignore", ".stversions"} & set(e))
        self.assertEqual(e["myapp"]["kept_on"], ["home-pc", "work-pc"])
        self.assertEqual(e["other"]["kept_on"], ["home-pc"])
        self.assertEqual(e["SERVER-APPS.md"]["kept_on"], ["home-pc", "work-pc"])   # always kept
        s, r = self.jget("/api/cloud/list", folder="apps", path="myapp")
        self.assertEqual([x["name"] for x in r["entries"]], ["main.py"])

    def test_list_refusals(self):
        cases = [({"folder": "files", "path": "data"}, 403), ({"folder": "files", "path": ".server"}, 403),
                 ({"folder": "files", "path": ".stversions"}, 404), ({"folder": "files", "path": "../x"}, 400),
                 ({"folder": "files", "path": "C:\\Windows"}, 400), ({"folder": "rt"}, 404), ({}, 404),
                 ({"folder": "files", "path": "nope"}, 404), ({"folder": "files", "path": "loose.txt"}, 400),
                 ({"folder": "apps", "path": "myapp/data"}, 403), ({"folder": "files", "path": "\\\\srv\\x"}, 400),
                 ({"folder": "files", "path": "Docs/a.txt/x"}, 404)]
        for q, code in cases:
            with self.subTest(q=q):
                self.assertEqual(self.jget("/api/cloud/list", **q)[0], code)

    def test_junction_not_followed(self):
        outside = self.home / "outside-j"
        outside.mkdir(exist_ok=True)
        (outside / "secret.txt").write_text("outside", encoding="utf-8")
        link = self.files / "jlink"
        import subprocess
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)], capture_output=True,
                       stdin=subprocess.DEVNULL)
        if not os.path.lexists(link):
            self.skipTest("could not make a junction")
        try:
            names = [x["name"] for x in self.jget("/api/cloud/list", folder="files")[1]["entries"]]
            self.assertNotIn("jlink", names)
            self.assertEqual(self.jget("/api/cloud/list", folder="files", path="jlink")[0], 403)
            self.assertEqual(http("GET", self.hub.url + self.q("/api/cloud/file", folder="files",
                                                               path="jlink/secret.txt"))[0], 403)
            s, r = self.jpost("/api/cloud/delete", {"folder": "files", "path": "jlink/secret.txt"})
            self.assertEqual(s, 403)
            self.assertTrue((outside / "secret.txt").exists())
        finally:
            os.rmdir(link)

    # -- stat / file ranges --
    def test_ranges(self):
        data = (self.files / "big.bin").read_bytes()
        got, off, etags = b"", 0, set()
        while off < len(data):
            s, h, raw = http("GET", self.hub.url + self.q("/api/cloud/file", folder="files", path="big.bin",
                                                          offset=off, length=8 * MiB))
            self.assertEqual(s, 200, raw[:200])
            self.assertLessEqual(len(raw), 8 * MiB)
            self.assertEqual(h["content-type"], "application/octet-stream")
            self.assertEqual(int(h["x-total-size"]), len(data))
            self.assertEqual(int(h["x-offset"]), off)
            self.assertIn("last-modified", h)
            etags.add(h["etag"])
            got += raw
            off += len(raw)
        self.assertEqual(got, data)
        for e in etags:
            self.assertRegex(e, r'^"(size-\d+-\d+|sha256-[0-9a-f]{64}-\d+)"$')
        # default length = the rest, capped at 8 MiB
        s, h, raw = http("GET", self.hub.url + self.q("/api/cloud/file", folder="files", path="big.bin"))
        self.assertEqual(len(raw), 8 * MiB)
        # after the hash is known: ETag and X-SHA256 carry it
        self.assertTrue(S.wait_until(lambda: self.jget("/api/cloud/stat", folder="files", path="big.bin",
                                                       hash="1")[1]["sha256"], 15))
        s, h, raw = http("GET", self.hub.url + self.q("/api/cloud/file", folder="files", path="big.bin",
                                                      offset=0, length=10))
        self.assertEqual(h["x-sha256"], S.sha(data))
        self.assertEqual(h["etag"], f'"sha256-{S.sha(data)}-{len(data)}"')
        # the end, past the end, too long, bad numbers
        s, h, raw = http("GET", self.hub.url + self.q("/api/cloud/file", folder="files", path="big.bin",
                                                      offset=len(data), length=5))
        self.assertEqual((s, raw), (200, b""))
        for q, code in (({"offset": len(data) + 1}, 416), ({"length": 8 * MiB + 1}, 400), ({"offset": -1}, 400),
                        ({"offset": "1e3"}, 400), ({"length": "x"}, 400)):
            with self.subTest(q=q):
                s, _h, _raw = http("GET", self.hub.url + self.q("/api/cloud/file", folder="files", path="big.bin",
                                                                **q))
                self.assertEqual(s, code)

    def test_file_refusals(self):
        for folder, path, code in (("files", "data/secret.txt", 403), ("files", ".env", 403),
                                   ("files", ".stkeep", 404), ("files", ".server/claim.json", 403),
                                   ("files", "Docs", 400), ("files", "nope.txt", 404),
                                   ("apps", "myapp/data/config.json", 403), ("files", "Projects/data/x.csv", 403),
                                   ("files", "Notes/.obsidian/workspace.json", 403)):
            with self.subTest(path=path):
                s, _h, raw = http("GET", self.hub.url + self.q("/api/cloud/file", folder=folder, path=path))
                self.assertEqual(s, code, raw[:200])
                self.assertNotIn(b"SECRET-", raw)

    def test_stat(self):
        s, r = self.jget("/api/cloud/stat", folder="files", path="Docs/a.txt", hash="1")
        self.assertEqual(s, 200, r)
        self.assertEqual((r["type"], r["size"], r["sha256"]), ("file", 5, S.sha(b"hello")))
        self.assertEqual(r["etag"], f'"sha256-{S.sha(b"hello")}-5"')
        self.assertEqual(r["kept_on"], ["home-pc", "laptop"])
        s, r = self.jget("/api/cloud/stat", folder="files", path="Notes")
        self.assertEqual((r["type"], r["obsidian_vault"]), ("dir", True))
        self.assertEqual(self.jget("/api/cloud/stat", folder="files", path="data/secret.txt")[0], 403)

    # -- uploads --
    def test_upload_new_and_resume(self):
        data = rnd(9 * MiB + 7, 2)
        s, r, uid = self.upload("files", "Uploads/new file [1].bin", data, device="laptop")
        self.assertEqual(s, 200, r)
        self.assertEqual(r["path_written"], "Uploads/new file [1].bin")
        self.assertFalse(r["conflict"])
        self.assertEqual((self.files / "Uploads" / "new file [1].bin").read_bytes(), data)
        self.assertEqual(self.jget("/api/cloud/upload/status", upload_id=uid)[1]["state"], "done")
        # finish again: the same answer (idempotent)
        s, r2 = self.jpost("/api/cloud/upload/finish", {"upload_id": uid})
        self.assertEqual((s, r2["path_written"]), (200, r["path_written"]))
        # the temp folder holds no part file any more
        self.assertFalse(list((self.ctx.paths.tmp / "uploads" / "cloud").glob(f"{uid}.hubpart")))
        # origin: a new top-level entry made through the app from laptop
        e = {x["name"]: x for x in self.jget("/api/cloud/list", folder="files")[1]["entries"]}
        self.assertEqual(e["Uploads"]["origin"], "laptop")

    def test_upload_resume_after_restart(self):
        data = rnd(5 * MiB, 3)
        body = {"folder": "files", "path": "resume.bin", "size": len(data), "sha256": S.sha(data),
                "base_sha256": None}
        s, r = self.jpost("/api/cloud/upload/start", body)
        uid = r["upload_id"]
        s, _h, raw = http("POST", self.hub.url + self.q("/api/cloud/upload/chunk", upload_id=uid, offset=0),
                          data[:4 * MiB])
        self.assertEqual(s, 200, raw)
        # "restart": a fresh CloudDrive object (no in-memory hasher); the same start resumes
        cd2 = CD.CloudDrive(self.ctx)
        r2 = cd2.upload_start(dict(body))
        self.assertEqual((r2["upload_id"], r2["received"], r2["resumed"]), (uid, 4 * MiB, True))
        # a wrong offset is refused with what the server has
        with self.assertRaises(HttpError) as cm:
            cd2.upload_chunk(uid, 0, data[:10])
        self.assertEqual((cm.exception.status, cm.exception.extra.get("received")), (409, 4 * MiB))
        cd2.upload_chunk(uid, 4 * MiB, data[4 * MiB:])
        status, res = cd2.upload_finish(uid)
        self.assertEqual(status, 200)
        self.assertEqual(res["path_written"], "resume.bin")
        self.assertEqual((self.files / "resume.bin").read_bytes(), data)

    def test_upload_bad_hash_writes_nothing(self):
        data = b"real bytes"
        body = {"folder": "files", "path": "badhash.txt", "size": len(data), "sha256": S.sha(b"other"),
                "base_sha256": None}
        s, r = self.jpost("/api/cloud/upload/start", body)
        uid = r["upload_id"]
        http("POST", self.hub.url + self.q("/api/cloud/upload/chunk", upload_id=uid, offset=0), data)
        s, r = self.jpost("/api/cloud/upload/finish", {"upload_id": uid})
        self.assertEqual(s, 409, r)
        self.assertIn("sha256", r["error"])
        self.assertFalse((self.files / "badhash.txt").exists())
        self.assertEqual(self.jget("/api/cloud/upload/status", upload_id=uid)[1]["state"], "failed")
        self.assertEqual(self.jpost("/api/cloud/upload/chunk?upload_id=%s&offset=10" % uid, {})[0], 409)

    def test_upload_limits_and_refusals(self):
        data = rnd(4 * MiB + 1, 4)
        s, r = self.jpost("/api/cloud/upload/start", {"folder": "files", "path": "lim.bin", "size": len(data),
                                                      "sha256": S.sha(data), "base_sha256": None})
        uid = r["upload_id"]
        c = httpclient.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:                                                       # > 4 MiB: refused by the route limit
            c.putrequest("POST", self.q("/api/cloud/upload/chunk", upload_id=uid, offset=0), skip_host=True,
                         skip_accept_encoding=True)
            c.putheader("Host", f"127.0.0.1:{self.port}")
            c.putheader("X-HUB", "1")
            c.putheader("Content-Length", str(4 * MiB + 1))
            c.endheaders()
            resp = c.getresponse()
            self.assertEqual(resp.status, 413)
            resp.read()
        finally:
            c.close()
        s, _h, raw = http("POST", self.hub.url + self.q("/api/cloud/upload/chunk", upload_id=uid, offset=0), b"")
        self.assertEqual(s, 400)
        s, r = self.jpost("/api/cloud/upload/finish", {"upload_id": uid})
        self.assertEqual((s, r.get("received")), (409, 0))         # not complete
        # past the announced size
        s, _h, raw = http("POST", self.hub.url + self.q("/api/cloud/upload/chunk", upload_id=uid, offset=0),
                          data[:4 * MiB])
        self.assertEqual(s, 200)
        s, _h, raw = http("POST", self.hub.url + self.q("/api/cloud/upload/chunk", upload_id=uid,
                                                        offset=4 * MiB), b"xx")
        self.assertEqual(s, 400)
        good = S.sha(b"x")
        bad_starts = [({"folder": "files", "path": "data/x.txt"}, 403), ({"folder": "files", "path": ".stkeep"}, 404),
                      ({"folder": "files", "path": ".server/claim.json"}, 403),
                      ({"folder": "apps", "path": "SERVER-APPS.md"}, 403), ({"folder": "apps", "path": "_server/x"}, 403),
                      ({"folder": "files", "path": "a/../b.txt"}, 400), ({"folder": "files", "path": ""}, 400),
                      ({"folder": "files", "path": "Docs"}, 409), ({"folder": "files", "path": "x.txt", "size": -1}, 400),
                      ({"folder": "files", "path": "x.txt", "sha256": "zz"}, 400),
                      ({"folder": "files", "path": "x.txt", "base_sha256": "nope"}, 400),
                      ({"folder": "files", "path": "x.txt", "size": True}, 400),
                      ({"folder": "files", "path": "x.txt", "mtime": 5}, 400),
                      ({"folder": "files", "path": "x.txt", "device": S.UNKNOWN}, 404),
                      ({"folder": "nope", "path": "x.txt"}, 404), ({"folder": "files", "path": "a.hubpart"}, 403)]
        for over, code in bad_starts:
            body = {"size": 1, "sha256": good, "base_sha256": None}
            body.update(over)
            with self.subTest(body=over):
                self.assertEqual(self.jpost("/api/cloud/upload/start", body)[0], code)
        self.assertEqual(self.jget("/api/cloud/upload/status", upload_id="zz")[0], 400)
        self.assertEqual(self.jget("/api/cloud/upload/status", upload_id="0" * 24)[0], 404)

    def test_upload_free_space_check(self):
        with mock.patch("hub.clouddrive.shutil.disk_usage", return_value=shutil._ntuple_diskusage(10, 5, 4 * 1024 ** 3)):
            s, r = self.jpost("/api/cloud/upload/start", {"folder": "files", "path": "huge.bin", "size": 2 * 1024 ** 3,
                                                          "sha256": S.sha(b""), "base_sha256": None})
        self.assertEqual(s, 507, r)
        self.assertIn("3 GB", r["error"])

    def test_upload_conflict_rules(self):
        target = self.files / "Shared" / "report.docx"
        target.parent.mkdir(parents=True, exist_ok=True)
        v1 = b"version one"
        target.write_bytes(v1)
        # 1. base = the server's current version -> overwrite, the old one goes to Recently deleted
        v2 = b"version two"
        s, r, _ = self.upload("files", "Shared/report.docx", v2, base=S.sha(v1), device=S.LAPTOP)
        self.assertEqual((s, r["conflict"], r["replaced"], r["path_written"]), (200, False, True,
                                                                               "Shared/report.docx"))
        self.assertEqual(target.read_bytes(), v2)
        vfile = self.files / ".stversions" / "Shared" / "report.docx"
        self.assertEqual(vfile.read_bytes(), v1)
        self.assertLess(abs(vfile.stat().st_mtime - time.time()), 120)          # trash time = now (30-day rule)
        d = self.jget("/api/cloud/deleted", folder="files", path="Shared")[1]
        self.assertEqual([(x["path"], x["kind"]) for x in d["items"]], [("Shared/report.docx", "replaced")])
        # 2. base = an older version (the server changed since) -> conflict copy, the server file untouched
        v3 = b"laptop edit of version one"
        s, r, _ = self.upload("files", "Shared/report.docx", v3, base=S.sha(v1), device="laptop")
        self.assertEqual(s, 200, r)
        self.assertTrue(r["conflict"])
        self.assertRegex(r["path_written"],
                         r"^Shared/report \(conflict from laptop \d{4}-\d\d-\d\d \d\d\.\d\d\)\.docx$")
        self.assertEqual(target.read_bytes(), v2)
        self.assertEqual((self.files / r["path_written"]).read_bytes(), v3)
        # 3. the same conflict again in the same minute -> a second, numbered copy
        v4 = b"another edit"
        s, r4, _ = self.upload("files", "Shared/report.docx", v4, base=S.sha(v1), device="laptop")
        self.assertTrue(r4["conflict"])
        self.assertNotEqual(r4["path_written"], r["path_written"])
        self.assertEqual((self.files / r4["path_written"]).read_bytes(), v4)
        # 4. no base but a file is there -> conflict copy (never overwrite blind); from the browser: "browser"
        s, r5, _ = self.upload("files", "Shared/report.docx", b"blind", base=None)
        self.assertTrue(r5["conflict"])
        self.assertIn("(conflict from browser ", r5["path_written"])
        # 5. identical content -> nothing written
        before = target.stat().st_mtime_ns
        s, r6, _ = self.upload("files", "Shared/report.docx", v2, base=S.sha(b"whatever"))
        self.assertEqual((r6["identical"], r6["conflict"], r6["path_written"]), (True, False, "Shared/report.docx"))
        self.assertEqual(target.stat().st_mtime_ns, before)
        # 6. a base for a file that is gone -> written back (nothing lost)
        target.unlink()
        s, r7, _ = self.upload("files", "Shared/report.docx", v3, base=S.sha(v2))
        self.assertEqual((r7["conflict"], target.read_bytes()), (False, v3))

    def test_upload_mtime_kept(self):
        t = 1_700_000_000
        s, r, _ = self.upload("files", "mtime.txt", b"m", mtime=t)
        self.assertEqual(int((self.files / "mtime.txt").stat().st_mtime), t)

    # -- mkdir / rename / delete / restore --
    def test_mkdir_rename(self):
        self.assertEqual(self.jpost("/api/cloud/mkdir", {"folder": "files", "path": "Work"})[0], 200)
        self.assertTrue((self.files / "Work").is_dir())
        self.assertEqual(self.jpost("/api/cloud/mkdir", {"folder": "files", "path": "Work"})[0], 409)
        self.assertEqual(self.jpost("/api/cloud/mkdir", {"folder": "files", "path": "No/Parent"})[0], 404)
        self.assertEqual(self.jpost("/api/cloud/mkdir", {"folder": "files", "path": "data"})[0], 403)
        self.assertEqual(self.jpost("/api/cloud/mkdir", {"folder": "files", "path": ".stversions"})[0], 404)
        self.assertEqual(self.jpost("/api/cloud/mkdir", {"folder": "files", "path": ""})[0], 400)
        (self.files / "Work" / "w.txt").write_bytes(b"w")
        s, r = self.jpost("/api/cloud/rename", {"folder": "files", "path": "Work", "new_name": "Job"})
        self.assertEqual(s, 200, r)
        self.assertEqual(r["to"], "Job")
        self.assertTrue((self.files / "Job" / "w.txt").is_file())
        # case-only rename really renames
        s, r = self.jpost("/api/cloud/rename", {"folder": "files", "path": "Job", "to": "job"})
        self.assertEqual((s, r["changed"]), (200, True))
        self.assertIn("job", os.listdir(self.files))
        # move into a sub folder
        s, r = self.jpost("/api/cloud/rename", {"folder": "files", "path": "job/w.txt", "to": "Docs/w.txt"})
        self.assertEqual(s, 200, r)
        self.assertTrue((self.files / "Docs" / "w.txt").is_file())
        bad = [({"path": "Docs", "to": "Docs/sub/inner"}, 400), ({"path": "Docs", "to": "data"}, 403),
               ({"path": "Docs", "to": "Projects"}, 409), ({"path": "nope", "to": "x"}, 404),
               ({"path": "", "to": "x"}, 400), ({"path": "Docs", "to": "../x"}, 400),
               ({"path": "Docs", "to": "No/Such/x"}, 404), ({"path": "Docs"}, 400),
               ({"path": ".server", "to": "srv"}, 403)]
        for b, code in bad:
            body = {"folder": "files"}
            body.update(b)
            with self.subTest(b=b):
                self.assertEqual(self.jpost("/api/cloud/rename", body)[0], code)
        self.assertEqual(self.jpost("/api/cloud/rename", {"folder": "apps", "path": "SERVER-APPS.md",
                                                          "new_name": "x.md"})[0], 403)

    def test_delete_restore_file(self):
        p = self.files / "Trash test" / "t.txt"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"old")
        os.utime(p, (1_600_000_000, 1_600_000_000))                 # an old file: the trash must use "now"
        s, r = self.jpost("/api/cloud/delete", {"folder": "files", "path": "Trash test/t.txt", "device": "laptop"})
        self.assertEqual((s, r["state"], r["files"], r["days"]), (200, "done", 1, 30), r)
        self.assertFalse(p.exists())
        v = self.files / ".stversions" / "Trash test" / "t.txt"
        self.assertEqual(v.read_bytes(), b"old")
        self.assertLess(abs(v.stat().st_mtime - time.time()), 120)
        self.assertFalse(list((self.ctx.paths.state / "clouddrive" / "pending").glob("*.json")))
        d = self.jget("/api/cloud/deleted", folder="files", path="Trash test")[1]
        item = d["items"][0]
        self.assertEqual((item["path"], item["kind"], item["size"]), ("Trash test/t.txt", "deleted", 3))
        self.assertIn(item["days_left"], (29, 30))
        # restore it
        s, r = self.jpost("/api/cloud/restore", {"folder": "files", "ids": [item["id"]]})
        self.assertEqual((s, r["restored"]), (200, ["Trash test/t.txt"]), r)
        self.assertEqual(p.read_bytes(), b"old")
        self.assertFalse(v.exists())
        self.assertFalse((self.files / ".stversions" / "Trash test").exists())     # empty folders pruned
        # restore over a newer file: the newer one goes to the trash first (swap, nothing lost)
        p.write_bytes(b"new1")
        self.jpost("/api/cloud/delete", {"folder": "files", "path": "Trash test/t.txt"})
        p.write_bytes(b"new2")
        d = self.jget("/api/cloud/deleted", folder="files", path="Trash test")[1]
        s, r = self.jpost("/api/cloud/restore", {"folder": "files", "id": d["items"][0]["id"]})
        self.assertEqual(s, 200, r)
        self.assertEqual(p.read_bytes(), b"new1")
        self.assertEqual(v.read_bytes(), b"new2")
        # identical: skipped
        shutil.copyfile(p, v)
        s, r = self.jpost("/api/cloud/restore", {"folder": "files", "ids": ["Trash test/t.txt"]})
        self.assertEqual((r["restored"], r["skipped"][0]["path"]), ([], "Trash test/t.txt"))
        # refusals
        for body, code in (({"folder": "files", "ids": ["nope.txt"]}, 404), ({"folder": "files", "ids": []}, 400),
                           ({"folder": "files", "ids": ["../x"]}, 400), ({"folder": "x", "ids": ["a"]}, 404),
                           ({"folder": "files", "ids": "x" * 3}, 404)):
            with self.subTest(body=body):
                self.assertEqual(self.jpost("/api/cloud/restore", body)[0], code)
        for body, code in (({"folder": "files", "path": ""}, 400), ({"folder": "files", "path": "nope"}, 404),
                           ({"folder": "files", "path": "data/secret.txt"}, 403),
                           ({"folder": "files", "path": ".stversions"}, 404),
                           ({"folder": "apps", "path": "SERVER-APPS.md"}, 403)):
            with self.subTest(body=body):
                self.assertEqual(self.jpost("/api/cloud/delete", body)[0], code)

    def test_delete_folder_and_tagged_versions(self):
        root = self.files / "Album"
        (root / "sub").mkdir(parents=True, exist_ok=True)
        (root / "a.jpg").write_bytes(b"a")
        (root / "sub" / "b.jpg").write_bytes(b"b")
        s, r = self.jpost("/api/cloud/delete", {"folder": "files", "path": "Album"})
        self.assertEqual((s, r["files"]), (200, 2), r)
        self.assertFalse(root.exists())
        # a version Syncthing's old "simple" versioner left (name~YYYYMMDD-HHMMSS.ext) lists under its real name
        sv = self.files / ".stversions" / "Album" / "c~20261201-101500.jpg"
        sv.write_bytes(b"c")
        d = self.jget("/api/cloud/deleted", folder="files", path="Album")[1]
        paths = {x["path"]: x for x in d["items"]}
        self.assertEqual(set(paths), {"Album/a.jpg", "Album/sub/b.jpg", "Album/c.jpg"})
        self.assertEqual(paths["Album/c.jpg"]["deleted_at"],
                         int(time.mktime((2026, 12, 1, 10, 15, 0, 0, 0, -1))))
        # restore the whole folder by its folder id
        s, r = self.jpost("/api/cloud/restore", {"folder": "files", "ids": ["Album"]})
        self.assertEqual(s, 200, r)
        self.assertEqual(sorted(r["restored"]), ["Album/a.jpg", "Album/c.jpg", "Album/sub/b.jpg"])
        self.assertEqual((root / "c.jpg").read_bytes(), b"c")

    def test_delete_keeps_never_synced_content(self):
        app = self.apps / "delapp"
        for rel, data in {"main.py": b"m", "data/state.json": b'{"x":1}', "node_modules/x.js": b"x",
                          "src/a.py": b"a", "src/__pycache__/a.pyc": b"c", ".env": b"SECRET=1"}.items():
            (app / rel).parent.mkdir(parents=True, exist_ok=True)
            (app / rel).write_bytes(data)
        s, r = self.jpost("/api/cloud/delete", {"folder": "apps", "path": "delapp"})
        self.assertEqual(s, 200, r)
        self.assertEqual(r["files"], 2)                     # main.py, src/a.py
        self.assertGreaterEqual(r["kept_back"], 4)
        self.assertFalse((app / "main.py").exists())
        self.assertFalse((app / "src" / "a.py").exists())
        self.assertEqual((app / "data" / "state.json").read_bytes(), b'{"x":1}')
        self.assertTrue((app / ".env").exists())
        self.assertTrue((app / "src" / "__pycache__" / "a.pyc").exists())
        self.assertEqual((self.apps / ".stversions" / "delapp" / "main.py").read_bytes(), b"m")
        self.assertFalse((self.apps / ".stversions" / "delapp" / "data").exists())

    def test_delete_crash_recovery(self):
        p = self.files / "crash.txt"
        p.write_bytes(b"crash")
        with mock.patch.object(CD.CloudDrive, "_finish_archive", side_effect=RuntimeError("power cut")):
            s, r = self.jpost("/api/cloud/delete", {"folder": "files", "path": "crash.txt"})
        self.assertGreaterEqual(s, 400)
        self.assertFalse(p.exists())                                  # out of the folder at once
        pend = list((self.ctx.paths.state / "clouddrive" / "pending").glob("*.json"))
        self.assertEqual(len(pend), 1)
        self.assertEqual(self.cd.recover(), 1)                        # what start() does after a restart
        self.assertEqual((self.files / ".stversions" / "crash.txt").read_bytes(), b"crash")
        self.assertFalse(list((self.ctx.paths.state / "clouddrive" / "pending").glob("*.json")))
        self.assertFalse(any((self.ctx.paths.tmp / "clouddrive").iterdir()))

    # -- vaults --
    def test_vaults(self):
        s, r = self.hub.get("/api/cloud/vaults")
        self.assertEqual(s, 200)
        self.assertEqual([(v["folder"], v["name"]) for v in r["vaults"]], [("files", "Notes")])
        self.assertEqual(Path(r["vaults"][0]["server_path"]), self.files / "Notes")
        self.assertEqual(self.cd.vaults(), r["vaults"])

    def test_post_needs_xhub(self):
        s, _h, raw = http("POST", self.hub.url + "/api/cloud/mkdir", {"folder": "files", "path": "nohdr"},
                          {"X-HUB": None})
        self.assertEqual(s, 403)
        self.assertFalse((self.files / "nohdr").exists())


class KeepAndInsync(DriveBase):
    @classmethod
    def seed(cls):
        for rel in ("Docs/a.txt", "Notes/.obsidian/app.json", "Notes/n.md", "Movies/m.mkv", "Old/o.txt"):
            p = cls.files / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"x")
        for rel in ("myapp/main.py", "SERVER-APPS.md"):
            p = cls.apps / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"x")

    def agent_report(self, dev, name, **kw):
        s, r = self.jpost("/api/agent/report", S.report(dev, name, **kw))
        self.assertEqual(s, 200, r)
        return r

    def requests(self, dev):
        return self.ctx.pairing.keep_requests(dev)

    def test_keep_through_the_action_channel(self):
        s, r = self.jpost("/api/cloud/keep", {"device": "laptop", "folder": "files", "name": "Notes", "keep": True})
        self.assertEqual(s, 200, r)
        rid = r["request_id"]
        self.assertTrue(re.match(r"^r-[0-9a-f]{12}$", rid))
        req = [x for x in self.requests(S.LAPTOP) if x["id"] == rid][0]
        self.assertEqual(req["state"], "queued")
        # the agent's next report picks the action up
        reply = self.agent_report(S.LAPTOP, "laptop")
        acts = [a for a in reply["actions"] if a["action"] == "keep" and a["args"].get("request_id") == rid]
        self.assertEqual(len(acts), 1)
        self.assertEqual(acts[0]["args"], {"folder": "files", "name": "Notes", "keep": True, "request_id": rid})
        self.cd.keep_sync()
        self.assertEqual([x for x in self.requests(S.LAPTOP) if x["id"] == rid][0]["state"], "sent")
        # it does the work, answers, and reports its new keep list
        s, _ = self.jpost("/api/agent/result", {"device_id": S.LAPTOP, "id": acts[0]["id"], "ok": True,
                                                "output": "Notes is kept on this PC now"})
        self.assertEqual(s, 200)
        self.agent_report(S.LAPTOP, "laptop", keep={"files": ["Docs", "Notes", "Photos [2024]", "a/b", ".stkeep"]})
        self.cd.keep_sync()
        req = [x for x in self.requests(S.LAPTOP) if x["id"] == rid][0]
        self.assertEqual((req["state"], req["output"]), ("done", "Notes is kept on this PC now"))
        lists = self.ctx.pairing.keep_lists(S.LAPTOP)
        self.assertEqual(lists["files"], ["Docs", "Notes", "Photos [2024]"])       # invalid names dropped
        self.assertIsNone(lists["apps"])
        e = {x["name"]: x for x in self.jget("/api/cloud/list", folder="files")[1]["entries"]}
        self.assertEqual(e["Notes"]["kept_on"], ["home-pc", "laptop"])
        s, v = self.jget("/api/cloud/keep", device="laptop")
        self.assertEqual(s, 200)
        dv = v["devices"][0]
        self.assertEqual(dv["folders"]["files"]["names"], ["Docs", "Notes", "Photos [2024]"])
        self.assertEqual(dv["folders"]["files"]["always"], [".stglobalignore", ".server"])
        self.assertNotIn("apps", dv["folders"])                                         # laptop has no apps folder
        self.assertEqual(len(self.jget("/api/cloud/keep")[1]["devices"]), 3)

    def test_keep_refusals(self):
        cases = [({"device": S.UNKNOWN, "folder": "files", "name": "Docs", "keep": True}, 404),
                 ({"device": "laptop", "folder": "apps", "name": "myapp", "keep": True}, 409),   # not linked there
                 ({"device": "laptop", "folder": "files", "name": "a/b", "keep": True}, 400),
                 ({"device": "laptop", "folder": "files", "name": "data", "keep": True}, 403),
                 ({"device": "laptop", "folder": "files", "name": ".server", "keep": False}, 403),
                 ({"device": "laptop", "folder": "files", "name": ".stkeep", "keep": True}, 400),
                 ({"device": "work-pc", "folder": "apps", "name": "SERVER-APPS.md", "keep": False}, 409),
                 ({"device": "laptop", "folder": "files", "name": "Docs", "keep": "yes"}, 400),
                 ({"device": "laptop", "folder": "files", "name": "Nothing here", "keep": True}, 404),
                 ({"device": "laptop", "folder": "rt", "name": "Docs", "keep": True}, 404)]
        for body, code in cases:
            with self.subTest(body=body):
                self.assertEqual(self.jpost("/api/cloud/keep", body)[0], code)
        # un-keeping something that is not on the server is fine (it may have been deleted there)
        self.assertEqual(self.jpost("/api/cloud/keep", {"device": "laptop", "folder": "files", "name": "Gone",
                                                        "keep": False})[0], 200)

    def test_keep_report_route(self):
        s, r = self.jpost("/api/cloud/keep/report", {"device_id": S.WORKPC, "keep": {"apps": ["myapp", "x"]}})
        self.assertEqual((s, r["counts"]), (200, {"apps": 2, "files": None}), r)
        self.assertEqual(self.ctx.pairing.keep_lists(S.WORKPC)["apps"], ["myapp", "x"])
        for body, code in (({"device_id": S.UNKNOWN, "keep": {"apps": []}}, 403), ({"device_id": S.WORKPC}, 400),
                           ({"device_id": S.WORKPC, "keep": {"apps": "x"}}, 400),
                           ({"device_id": S.WORKPC, "keep": {"rt": []}}, 400)):
            with self.subTest(body=body):
                self.assertEqual(self.jpost("/api/cloud/keep/report", body)[0], code)

    def test_rename_follows_keep(self):
        self.ctx.pairing.set_keep_lists(S.LAPTOP, {"files": ["Docs", "Old"]}, "agent")
        s, r = self.jpost("/api/cloud/rename", {"folder": "files", "path": "Old", "new_name": "Older"})
        self.assertEqual(s, 200, r)
        self.assertEqual([x["device"] for x in r["keep_requests"]], [S.LAPTOP])
        req = [x for x in self.requests(S.LAPTOP) if x["id"] == r["keep_requests"][0]["request_id"]][0]
        self.assertEqual((req["name"], req["keep"], req["rename_from"]), ("Older", True, "Old"))
        reply = self.agent_report(S.LAPTOP, "laptop")
        acts = [a for a in reply["actions"] if a["action"] == "keep" and a["args"].get("request_id") == req["id"]]
        self.assertEqual(acts[0]["args"]["rename_from"], "Old")

    def test_insync(self):
        st = self.st
        st.cfg_folders["files"] = {"id": "files", "path": str(self.files), "versioning": {"type": "trashcan"}}
        st.db["files"] = {"state": "idle", "sequence": 99}
        st.completions[("files", S.LAPTOP)] = {"completion": 100.0, "sequence": 50}
        st.files[("files", "Movies")] = S.db_file()
        st.needs["files"] = []

        def ask(**kw):
            q = {"folder": "files", "path": "Movies", "device": "laptop"}
            q.update(kw)
            return self.jget("/api/cloud/insync", **{k: v for k, v in q.items() if v is not None})

        s, r = ask(sequence=50)
        self.assertEqual((s, r["in_sync"]), (200, True), r)
        self.assertEqual(r["checked"]["sequence_server"], 50)
        # not given and not reported -> never "in sync"
        r = ask()[1]
        self.assertFalse(r["in_sync"])
        self.assertIn("sequence", r["reason"])
        # the agent's report carries folders[].sequence -> used when the query has none
        self.agent_report(S.LAPTOP, "laptop", folders=[{"id": "files", "state": "idle", "sequence": 50}])
        self.assertTrue(ask()[1]["in_sync"])
        # the PC is ahead of what the server has seen
        r = ask(sequence=51)[1]
        self.assertFalse(r["in_sync"])
        self.assertIn("not seen all", r["reason"])
        # the server still needs files under that path (indexed but not here yet) - also Windows "\" names
        st.needs["files"] = ["Movies\\m2.mkv", "Other/x"]
        r = ask(sequence=50)[1]
        self.assertEqual((r["in_sync"], r["checked"]["need_items"]), (False, 1))
        st.needs["files"] = ["Moviesx/m.mkv"]                      # a sibling with the same prefix does not count
        self.assertTrue(ask(sequence=50)[1]["in_sync"])
        st.needs["files"] = [f"Movies/f{i}.mkv" for i in range(2500)]   # paging
        self.assertEqual(ask(sequence=50)[1]["checked"]["need_items"], 2500)
        st.needs["files"] = []
        # the server's index has no such entry / an older version / it is deleted there
        st.files.pop(("files", "Movies"))
        self.assertFalse(ask(sequence=50)[1]["in_sync"])
        st.files[("files", "Movies")] = S.db_file(version=("ASUS:3",), gversion=("ASUS:3", "MFZWI3D:4"))
        self.assertFalse(ask(sequence=50)[1]["in_sync"])
        st.files[("files", "Movies")] = S.db_file(deleted=True)
        self.assertFalse(ask(sequence=50)[1]["in_sync"])
        st.files[("files", "Movies")] = S.db_file()
        # pull errors under the path
        st.errors["files"] = [{"path": "Movies\\m.mkv", "error": "disk full"}]
        self.assertIn("could not save", ask(sequence=50)[1]["reason"])
        st.errors["files"] = []
        # folder in error
        st.db["files"] = {"state": "error", "error": "folder marker missing"}
        self.assertFalse(ask(sequence=50)[1]["in_sync"])
        st.db["files"] = {"state": "idle"}
        # sync down
        st.up = False
        self.assertIn("not running", ask(sequence=50)[1]["reason"])
        st.up = True
        self.assertTrue(ask(sequence=50)[1]["in_sync"])
        # not linked / denied / unknown / missing path
        self.assertIn("does not link", ask(folder="apps", path="myapp", device="laptop", sequence=1)[1]["reason"])
        self.assertFalse(ask(path="data", sequence=50)[1]["in_sync"])
        self.assertEqual(ask(device=S.UNKNOWN)[0], 404)
        self.assertEqual(ask(path="")[0], 400)
        self.assertEqual(ask(path="../x")[0], 400)
        self.assertEqual(ask(sequence="x")[0], 400)


class KeepSettle(unittest.TestCase):
    """The keep-request bookkeeping with a fake action channel and a controllable clock."""

    def setUp(self):
        self.home = S.fresh_dir("settle")
        self.ctx = S.make_ctx(self.home)
        S.write_devices(self.ctx, {S.LAPTOP: {"name": "laptop", "keep": {"files": ["Docs"]}}})
        self.ctx.pairing = P.Pairing(self.ctx)
        self.actions = {}
        self.queued = []
        outer = self

        class Agents:
            def queue(self, dev, action, args=None):
                aid = f"a-{len(outer.queued) + 1}"
                outer.queued.append((aid, dev, action, dict(args)))
                outer.actions[aid] = {"id": aid, "result": None, "sent_at": None}
                return aid

            def action(self, aid):
                return outer.actions.get(aid)

            def get(self, dev):
                return {"reported": False}

        self.ctx.agents = Agents()
        for n in ("Notes", "Docs"):
            (Path(self.ctx.paths.files_ws) / n).mkdir(parents=True, exist_ok=True)
        self.cd = CD.CloudDrive(self.ctx)

    def tearDown(self):
        S.remove_dir(self.home)

    def req(self):
        return self.ctx.pairing.keep_requests(S.LAPTOP)[-1]

    def test_settle_paths(self):
        t0 = time.time()
        r = self.cd.request_keep("laptop", "files", "Notes", True)
        self.assertEqual(self.queued[-1][2:], ("keep", {"folder": "files", "name": "Notes", "keep": True,
                                                        "request_id": r["request_id"]}))
        with mock.patch("hub.clouddrive._now", return_value=t0 + 1):
            self.cd.keep_sync()
        self.assertEqual(self.req()["state"], "queued")
        # the hub restarted: the action is unknown -> asked again after a minute, tries counted
        self.actions.clear()
        with mock.patch("hub.clouddrive._now", return_value=t0 + 30):
            self.cd.keep_sync()
        self.assertEqual(len(self.queued), 1)
        with mock.patch("hub.clouddrive._now", return_value=t0 + 61):
            self.cd.keep_sync()
        self.assertEqual((len(self.queued), self.req()["tries"], self.req()["action_id"]), (2, 2, "a-2"))
        # sent, never answered for 15 min -> asked again
        self.actions["a-2"]["sent_at"] = t0 + 62
        with mock.patch("hub.clouddrive._now", return_value=t0 + 70):
            self.cd.keep_sync()
        self.assertEqual(self.req()["state"], "sent")
        with mock.patch("hub.clouddrive._now", return_value=t0 + 62 + 901):
            self.cd.keep_sync()
        self.assertEqual((len(self.queued), self.req()["state"]), (3, "queued"))
        # an answer -> done / failed with the agent's words
        self.actions["a-3"]["result"] = {"ok": False, "output": "Notes is still being uploaded"}
        self.cd.keep_sync()
        self.assertEqual((self.req()["state"], self.req()["output"]), ("failed", "Notes is still being uploaded"))
        # expired action, but the PC's keep list already shows the wish -> done without asking again
        r = self.cd.request_keep("laptop", "files", "Docs", True)
        self.actions[self.req()["action_id"]]["result"] = {"ok": False, "expired": True}
        n = len(self.queued)
        self.cd.keep_sync()
        self.assertEqual(self.req()["state"], "done")
        self.assertEqual(len(self.queued), n)
        # a newer request for the same entry replaces an open older one
        self.cd.request_keep("laptop", "files", "Notes", True)
        self.cd.request_keep("laptop", "files", "Notes", False)
        reqs = [x for x in self.ctx.pairing.keep_requests(S.LAPTOP) if x["name"] == "Notes"]
        self.assertEqual([x["state"] for x in reqs[-2:]], ["replaced", "queued"])

    def test_channel_down(self):
        self.ctx.agents = None
        with self.assertRaises(HttpError) as cm:
            self.cd.request_keep("laptop", "files", "Notes", True)
        self.assertEqual(cm.exception.status, 503)


# ---- the gateway's rules ---------------------------------------------------------------------------------------------

FWD_REQ = ("Content-Type", "X-RT", "X-TVC", "Accept", "If-None-Match", "If-Modified-Since", "User-Agent", "X-HUB")
FWD_RESP = ("Content-Type", "Cache-Control", "X-Content-Type-Options", "ETag", "Last-Modified")
GW_MAX_BODY = 5 * 1000 * 1000


class FakeGateway:
    """What ReverseTradingGateway\\gateway.py does to a hub request (read from its source, never run): GET/POST only,
    request bodies <= 5 MB, only a fixed list of request headers forwarded (plus the app's X-HUB), only Content-Type,
    Cache-Control, X-Content-Type-Options, ETag and Last-Modified passed back, the whole answer buffered."""

    def __init__(self, port: int, upstream: str):
        up = upstream

        class H(httpserver.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _fwd(self, method):
                n = int(self.headers.get("Content-Length") or 0)
                if n > GW_MAX_BODY:
                    self.send_response(413)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = self.rfile.read(n) if n else None
                hdrs = {k: self.headers[k] for k in FWD_REQ if self.headers.get(k) is not None}
                req = urllib.request.Request(up + self.path, data=body if method == "POST" else None,
                                             headers=hdrs, method=method)
                try:
                    with urllib.request.urlopen(req, timeout=120) as r:
                        status, rh, data = r.status, r.headers, r.read()
                except urllib.error.HTTPError as e:
                    status, rh, data = e.code, e.headers, e.read()
                self.send_response(status)
                for k in FWD_RESP:
                    if rh.get(k) is not None:
                        self.send_header(k, rh[k])
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self._fwd("GET")

            def do_POST(self):
                self._fwd("POST")

        self.srv = httpserver.ThreadingHTTPServer(("127.0.0.1", port), H)
        self.url = f"http://127.0.0.1:{port}"
        self.t = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.t.start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class ThroughGateway(DriveBase):
    @classmethod
    def seed(cls):
        (cls.files / "Video").mkdir(exist_ok=True)
        (cls.files / "Video" / "clip.mp4").write_bytes(rnd(17 * MiB + 5, 9))

    def setUp(self):
        self.gw = FakeGateway(S.pick_port(S.GW_PORTS), self.hub.url)

    def tearDown(self):
        self.gw.close()

    def test_download_and_upload_via_gateway(self):
        # metadata survives only in ETag / JSON: stat first, then ranges
        s, h, raw = http("GET", self.gw.url + "/api/cloud/stat?folder=files&path=Video/clip.mp4&hash=1")
        meta = json.loads(raw)
        self.assertEqual(s, 200)
        size, sha = meta["size"], meta["sha256"]
        self.assertTrue(sha)
        got, off = b"", 0
        while off < size:
            s, h, raw = http("GET", self.gw.url + f"/api/cloud/file?folder=files&path=Video/clip.mp4&offset={off}"
                                                  f"&length={8 * MiB}")
            self.assertEqual(s, 200)
            self.assertNotIn("x-total-size", h)                        # the gateway drops X-* headers...
            m = re.match(r'^"sha256-([0-9a-f]{64})-(\d+)"$', h["etag"])  # ...the ETag carries the same facts
            self.assertEqual((m.group(1), int(m.group(2))), (sha, size))
            got += raw
            off += len(raw)
        self.assertEqual(S.sha(got), sha)
        # upload 9 MiB in 4 MiB chunks through the gateway
        data = rnd(9 * MiB, 10)
        s, h, raw = http("POST", self.gw.url + "/api/cloud/upload/start",
                         {"folder": "files", "path": "Video/up.bin", "size": len(data), "sha256": S.sha(data),
                          "base_sha256": None})
        self.assertEqual(s, 200, raw)
        uid = json.loads(raw)["upload_id"]
        for off in range(0, len(data), 4 * MiB):
            s, h, raw = http("POST", self.gw.url + f"/api/cloud/upload/chunk?upload_id={uid}&offset={off}",
                             data[off:off + 4 * MiB], {"Content-Type": "application/octet-stream"})
            self.assertEqual(s, 200, raw)
        s, h, raw = http("POST", self.gw.url + "/api/cloud/upload/finish", {"upload_id": uid})
        self.assertEqual((s, json.loads(raw)["path_written"]), (200, "Video/up.bin"))
        self.assertEqual((self.files / "Video" / "up.bin").read_bytes(), data)
        # a request without X-HUB never passes
        s, h, raw = http("POST", self.gw.url + "/api/cloud/mkdir", {"folder": "files", "path": "x"}, {"X-HUB": None})
        self.assertEqual(s, 403)


if __name__ == "__main__":
    unittest.main()
