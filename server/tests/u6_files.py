"""U6 tests: hub.files - path escapes and deny rules (.., junctions, symlinks, 8.3 names, ADS, UNC, drive-relative,
device names), read-only live apps, chunked + resumable uploads, the 4 MB chunk cap, the 100 MB download cap (413),
delete-to-trash and restore."""
from __future__ import annotations

import ctypes
import http.client as httpclient
import os
import subprocess
import time
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

import u6_support as S
from hub import files as F
from hub.testkit import TestHub, http, http_json
from hub.web import HttpError

S.quiet_logging()
GB = 1024 ** 3


def short_name(p) -> str:
    buf = ctypes.create_unicode_buffer(1024)
    n = ctypes.windll.kernel32.GetShortPathNameW(str(p), buf, 1024)
    return Path(buf.value).name if n else ""


def junction(link: Path, target: Path) -> bool:
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True,
                   stdin=subprocess.DEVNULL)
    return link.exists() or os.path.lexists(link)


BAD_PATHS = ["..", "../x", "a/../b", "a/..", ".", "a/./b", "a//b", "/abs", "\\abs", "\\\\server\\share\\x",
             "//server/share/x", "C:x", "C:\\Windows", "c:/windows/win.ini", "a.txt:secret", "a.txt::$DATA",
             "\\\\?\\C:\\x", "\\\\.\\PhysicalDrive0", "CON", "con.txt", "nul", "Nul.log", "COM1", "lpt9.txt",
             "AUX", "conin$", "name.", "name ", "dir./x", "a\x00b", "a*b", 'a"b', "a?b", "a<b", "a>b", "a|b",
             "x" * 256, "a/" * 600]


class PathRules(unittest.TestCase):
    def test_split_ok(self):
        self.assertEqual(F.split_rel("a/b.txt"), ["a", "b.txt"])
        self.assertEqual(F.split_rel("a\\b"), ["a", "b"])
        self.assertEqual(F.split_rel("a/"), ["a"])
        self.assertEqual(F.split_rel(""), [])
        self.assertEqual(F.split_rel(None), [])
        self.assertEqual(F.split_rel("Bericht \u20ac.txt"), ["Bericht \u20ac.txt"])
        self.assertEqual(F.split_rel(".hidden"), [".hidden"])
        self.assertEqual(F.split_rel("console.txt"), ["console.txt"])   # only exact device names are reserved

    def test_split_rejects(self):
        for bad in BAD_PATHS:
            with self.subTest(bad=bad[:40]):
                with self.assertRaises(HttpError) as cm:
                    F.split_rel(bad)
                self.assertEqual(cm.exception.status, 400)
        with self.assertRaises(HttpError):
            F.split_rel(["a"])

    def test_deny_table(self):
        deny = [("files", [".git", "config"]), ("files", [".env"]), ("files", [".env.local"]),
                ("files", ["k.pem"]), ("files", ["x.KEY"]), ("files", ["c.pfx"]), ("files", ["hanko.json"]),
                ("files", ["id_rsa"]), ("files", ["proj", "data", "config.json"]),
                ("files", ["ReverseTradingGateway", "gateway.json"]), ("files", ["AppData", "x"]),
                ("apps", ["myapp", "data"]), ("apps", ["myapp", "data", "x.txt"]),
                ("live", ["data", "config.json"]), ("live", ["data", "state.db"]),
                ("live", ["data", "crash-reports", "a.json"]), ("live", ["sub", "data"]),
                ("live", ["data", "crash-reports", "x", "a.txt"])]
        allow = [("files", ["data", "x.txt"]), ("files", ["gateway.json"]), ("files", ["config.json"]),
                 ("files", ["notes.txt"]), ("files", ["envelope.txt"]), ("apps", ["myapp", "database.py"]),
                 ("live", ["data"]), ("live", ["data", "server.log"]), ("live", ["data", "crash-reports"]),
                 ("live", ["data", "crash-reports", "a.txt"]), ("live", ["main.py"]), ("downloads", ["data", "x"])]
        for kind, parts in deny:
            with self.subTest(deny=(kind, parts)):
                self.assertTrue(F.deny_name_reason(kind, parts))
        for kind, parts in allow:
            with self.subTest(allow=(kind, parts)):
                self.assertEqual(F.deny_name_reason(kind, parts), "")

    def test_write_only_rules(self):
        for parts in ([".stfolder"], [".stignore"], [".stversions", "a"], [".stglobalignore"], ["x.hubpart"],
                      ["~syncthing~a.txt.tmp"], [".syncthing.a.txt.tmp"], ["a", "b.hubtmp"]):
            with self.subTest(parts=parts):
                self.assertEqual(F.deny_name_reason("files", parts, write=False), "")
                self.assertTrue(F.deny_name_reason("files", parts, write=True))
        self.assertEqual(F.deny_name_reason("files", ["a", ".stignore"], write=True), "", "only at the folder top")

    def test_disposition(self):
        d = F._disposition("Bericht \u20ac \"x\".txt")
        self.assertTrue(d.startswith('attachment; filename="Bericht _ _x_.txt"'), d)
        self.assertIn("filename*=UTF-8''Bericht%20%E2%82%AC%20%22x%22.txt", d)
        d.encode("latin-1")                                   # header-safe


class PrivateDirs(unittest.TestCase):
    """A root that contains the hub's own folders (test home as Cloud Files) never shows them."""

    def setUp(self):
        self.home = S.fresh_dir("files-private")
        self.ctx = S.make_ctx(self.home, conf={"paths": {"files_ws": str(self.home)}})
        (self.home / "Docs").mkdir()
        (self.home / "Docs" / "a.txt").write_text("a", encoding="utf-8")
        (self.ctx.paths.secrets / "syncthing.json").write_text("{}", encoding="utf-8")
        self.f = F.Files(self.ctx)

    def tearDown(self):
        S.remove_dir(self.home)

    def test_private(self):
        names = {e["name"].lower() for e in self.f.list("files", "")["entries"]}
        self.assertIn("docs", names)
        for hidden in ("secrets", "state", "logs", "trash", "tmp", "hub.json"):
            self.assertNotIn(hidden, names)
        for rel in ("secrets", "secrets/syncthing.json", "state", "logs/hub.log", "hub.json"):
            with self.subTest(rel=rel):
                with self.assertRaises(HttpError) as cm:
                    self.f.resolve("files", rel)
                self.assertEqual(cm.exception.status, 403)
        lad = self.home / "Docs" / "lad"
        lad.mkdir()
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": str(lad)}):
            with self.assertRaises(HttpError) as cm:
                self.f.resolve("files", "Docs/lad")
            self.assertEqual(cm.exception.status, 403)
        self.assertEqual(self.f.resolve("files", "Docs/a.txt").exists, True)


class FilesHttp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.home = S.fresh_dir("files-http")
        live = cls.home / "APPLICATIONS" / "Demo"
        conf = {"legacy": {"demo": {"name": "Demo", "live": str(live), "port": 18989, "deploy": "auto",
                                    "trades": False}}}
        cls.port = S.pick_port([18983, 18986])
        cls.hub = TestHub(cls.home, cls.port, modules=["hub.files"], conf=conf)
        p = cls.hub.ctx.paths
        cls.files, cls.apps, cls.dl = p.files_ws, p.apps_ws, p.server_downloads
        for d in (cls.files, cls.apps, cls.dl, live / "data" / "crash-reports", p.new_apps_live / "newapp"):
            d.mkdir(parents=True, exist_ok=True)
        (live / "main.py").write_text("print('demo')\n", encoding="utf-8")
        (live / "data" / "server.log").write_bytes(b"line 1\nline 2\n")
        (live / "data" / "config.json").write_text('{"token": "never shown"}', encoding="utf-8")
        (live / "data" / "state.db").write_bytes(b"\x00db")
        (live / "data" / "crash-reports" / "c1.txt").write_text("crash", encoding="utf-8")
        (live / "data" / "crash-reports" / "c1.json").write_text("{}", encoding="utf-8")
        (p.new_apps_live / "newapp" / "app.py").write_text("x = 1\n", encoding="utf-8")
        cls.outside = cls.home / "outside"
        cls.outside.mkdir()
        (cls.outside / "secret.txt").write_text("outside the root", encoding="utf-8")
        cls.hub.start()

    @classmethod
    def tearDownClass(cls):
        cls.hub.stop()
        S.remove_dir(cls.home)

    # helpers
    def url(self, route, **q):
        return f"{self.hub.url}{route}?{urllib.parse.urlencode(q)}"

    def lst(self, path="", root="files"):
        return http_json("GET", self.url("/api/files/list", root=root, path=path))

    def get(self, path, root="files", **kw):
        return http("GET", self.url("/api/files/get", root=root, path=path, **kw))

    def up(self, path, offset, total, body, root="files", fmod="", overwrite=False):
        q = {"root": root, "path": path, "offset": offset, "total": total, "fmod": fmod}
        if overwrite:
            q["overwrite"] = "1"
        return http_json("POST", self.url("/api/files/upload", **q), bytes(body))

    def status(self, path, total, fmod="", root="files"):
        return http_json("GET", self.url("/api/files/upload-status", root=root, path=path, total=total, fmod=fmod))

    def post(self, route, body):
        return self.hub.post(route, body)

    def names(self, path="", root="files"):
        st, d = self.lst(path, root)
        self.assertEqual(st, 200, d)
        return [e["name"] for e in d["entries"]]

    # tests
    def test_roots(self):
        st, d = self.hub.get("/api/files/roots")
        self.assertEqual(st, 200)
        r = {x["id"]: x for x in d["roots"]}
        self.assertEqual(set(r), {"files", "apps", "downloads", "live"})
        self.assertFalse(r["live"]["rw"])
        self.assertTrue(r["files"]["rw"])
        self.assertEqual(r["files"]["versions_folder"], "files")
        self.assertEqual(d["max_download"], 100 * 1024 * 1024)
        self.assertEqual(self.lst("", root="nope")[0], 404)

    def test_escape_attempts_are_400(self):
        for bad in BAD_PATHS:
            with self.subTest(bad=bad[:40]):
                self.assertEqual(self.lst(bad)[0], 400)
                self.assertEqual(self.get(bad)[0], 400)
                self.assertEqual(self.post("/api/files/delete", {"root": "files", "path": bad})[0], 400)
                self.assertEqual(self.post("/api/files/mkdir", {"root": "files", "path": bad})[0], 400)
                self.assertEqual(self.up(bad, 0, 1, b"x")[0], 400)
        self.assertTrue((self.outside / "secret.txt").is_file())

    def test_junction_is_not_followed(self):
        link = self.files / "jl"
        if not junction(link, self.outside):
            self.skipTest("mklink /J failed")
        st, d = self.lst("")
        e = next(x for x in d["entries"] if x["name"] == "jl")
        self.assertTrue(e.get("link"))
        self.assertEqual(self.lst("jl")[0], 403)
        self.assertEqual(self.get("jl/secret.txt")[0], 403)
        self.assertEqual(self.up("jl/new.txt", 0, 1, b"x")[0], 403)
        self.assertEqual(self.post("/api/files/mkdir", {"root": "files", "path": "jl/sub"})[0], 403)
        self.assertEqual(self.post("/api/files/delete", {"root": "files", "path": "jl/secret.txt"})[0], 403)
        self.assertEqual(self.post("/api/files/delete", {"root": "files", "path": "jl"})[0], 403)
        self.assertEqual(sorted(os.listdir(self.outside)), ["secret.txt"])
        # a junction pointing INTO another root is refused too
        (self.files / "inner").mkdir(exist_ok=True)
        link2 = self.apps / "toFiles"
        if junction(link2, self.files / "inner"):
            self.assertEqual(self.lst("toFiles", root="apps")[0], 403)
            os.rmdir(link2)
        os.rmdir(link)
        self.assertTrue((self.outside / "secret.txt").is_file())

    def test_symlink_is_not_followed(self):
        link = self.files / "sl.txt"
        try:
            os.symlink(self.outside / "secret.txt", link)
        except OSError:
            self.skipTest("creating symbolic links needs Developer Mode or admin rights here")
        try:
            self.assertEqual(self.get("sl.txt")[0], 403)
            self.assertEqual(self.up("sl.txt", 0, 1, b"x", overwrite=True)[0], 403)
        finally:
            os.unlink(link)

    def test_short_names_cannot_bypass_deny_rules(self):
        gw = self.files / "ReverseTradingGateway"
        gw.mkdir(exist_ok=True)
        (gw / "gateway.json").write_text('{"secret": 1}', encoding="utf-8")
        env = self.files / ".env.production"
        env.write_text("TOKEN=x", encoding="utf-8")
        self.assertEqual(self.get("ReverseTradingGateway/gateway.json")[0], 403)
        self.assertEqual(self.get(".env.production")[0], 403)
        s_gw, s_env = short_name(gw), short_name(env)
        if not s_gw or s_gw == gw.name:
            self.skipTest("8.3 short names are disabled on this volume")
        self.assertEqual(self.get(f"{s_gw}/gateway.json")[0], 403, s_gw)
        self.assertEqual(self.lst(s_gw)[0], 200, "the folder itself is fine; only gateway.json is denied")
        self.assertNotIn("gateway.json", self.names(s_gw))
        if s_env and s_env != env.name:
            self.assertEqual(self.get(s_env)[0], 403, s_env)

    def test_alternate_data_streams(self):
        p = self.files / "ads.txt"
        p.write_text("main", encoding="utf-8")
        try:
            with open(str(p) + ":hidden", "w", encoding="utf-8") as fh:
                fh.write("stream data")
        except OSError:
            self.skipTest("no alternate data streams on this volume")
        self.assertEqual(self.get("ads.txt:hidden")[0], 400)
        self.assertEqual(self.get("ads.txt:hidden:$DATA")[0], 400)
        self.assertEqual(self.up("ads.txt:x", 0, 1, b"x")[0], 400)
        st, _h, body = self.get("ads.txt")
        self.assertEqual((st, body), (200, b"main"))
        self.assertNotIn("ads.txt:hidden", self.names())

    def test_deny_names(self):
        f = self.files
        for rel, data in ((".env", "A=1"), ("k.pem", "x"), ("hanko.json", "{}"), ("proj/data/config.json", "{}"),
                          ("proj/data/ok.txt", "ok"), ("AppData/x.txt", "x"), (".git/config", "x")):
            (f / rel).parent.mkdir(parents=True, exist_ok=True)
            (f / rel).write_text(data, encoding="utf-8")
        for rel in (".env", "k.pem", "hanko.json", "proj/data/config.json", "AppData/x.txt", ".git/config", ".git"):
            with self.subTest(rel=rel):
                self.assertEqual(self.get(rel)[0], 403)
        top = self.names()
        for hidden in (".env", "k.pem", "hanko.json", "AppData", ".git"):
            self.assertNotIn(hidden, top)
        self.assertEqual(self.names("proj/data"), ["ok.txt"])
        self.assertEqual(self.get("proj/data/ok.txt")[0], 200)
        (self.apps / "myapp" / "data").mkdir(parents=True, exist_ok=True)
        (self.apps / "myapp" / "data" / "secret.txt").write_text("s", encoding="utf-8")
        (self.apps / "myapp" / "main.py").write_text("x", encoding="utf-8")
        self.assertEqual(self.names("myapp", root="apps"), ["main.py"])
        self.assertEqual(self.get("myapp/data/secret.txt", root="apps")[0], 403)
        self.assertEqual(self.up("myapp/data/new.txt", 0, 1, b"x", root="apps")[0], 403)

    def test_live_apps_read_only(self):
        self.assertEqual(sorted(self.names(root="live")), ["Demo", "newapp"])
        self.assertEqual(self.names("Demo", root="live"), ["data", "main.py"])
        self.assertEqual(self.names("Demo/data", root="live"), ["crash-reports", "server.log"])
        self.assertEqual(self.names("Demo/data/crash-reports", root="live"), ["c1.txt"])
        st, _h, body = self.get("Demo/data/server.log", root="live")
        self.assertEqual((st, body), (200, b"line 1\nline 2\n"))
        self.assertEqual(self.get("Demo/data/crash-reports/c1.txt", root="live")[0], 200)
        for rel in ("Demo/data/config.json", "Demo/data/state.db", "Demo/data/crash-reports/c1.json"):
            self.assertEqual(self.get(rel, root="live")[0], 403, rel)
        self.assertEqual(self.get("Nope/x", root="live")[0], 404)
        self.assertEqual(self.post("/api/files/mkdir", {"root": "live", "path": "Demo/new"})[0], 403)
        self.assertEqual(self.post("/api/files/delete", {"root": "live", "path": "Demo/main.py"})[0], 403)
        self.assertEqual(self.up("Demo/x.txt", 0, 1, b"x", root="live")[0], 403)
        self.assertTrue((self.home / "APPLICATIONS" / "Demo" / "main.py").is_file())

    def test_chunked_upload_and_resume(self):
        data = os.urandom(2500)
        path = "new/deep/file.bin"
        st, d = self.up(path, 0, 2500, data[:1000], fmod="123")
        self.assertEqual((st, d["done"], d["have"]), (200, False, 1000), d)
        self.assertEqual(self.status(path, 2500, "123")[1], {"have": 1000, "exists": False, "is_dir": False})
        st, d = self.up(path, 2000, 2500, data[2000:], fmod="123")
        self.assertEqual((st, d["have"]), (409, 1000), "a gap is refused with what the server has")
        st, d = self.up(path, 1000, 2500, data[1000:2000], fmod="123")
        self.assertEqual((st, d["have"]), (200, 2000))
        part = [e for e in self.lst("new/deep")[1]["entries"] if e["name"] == "file.bin.hubpart"]
        self.assertTrue(part and part[0]["partial"])
        self.assertEqual(self.up("new/deep/file.bin.hubpart", 0, 1, b"x")[0], 403)
        st, d = self.up(path, 2000, 2500, data[2000:], fmod="123")
        self.assertEqual((st, d["done"]), (200, True), d)
        self.assertEqual((self.files / "new" / "deep" / "file.bin").read_bytes(), data)
        self.assertFalse((self.files / "new" / "deep" / "file.bin.hubpart").exists())
        self.assertEqual(list((self.hub.ctx.paths.tmp / "uploads").glob("*.json")), [])
        self.assertEqual(self.status(path, 2500, "123")[1]["exists"], True)
        st, d = self.up("empty.txt", 0, 0, b"")
        self.assertEqual((st, d["done"]), (200, True))
        self.assertEqual((self.files / "empty.txt").stat().st_size, 0)

    def test_resume_needs_the_same_file(self):
        st, _d = self.up("r.bin", 0, 3000, b"a" * 1000, fmod="111")
        self.assertEqual(st, 200)
        self.assertEqual(self.status("r.bin", 9999, "111")[1]["have"], 0)
        self.assertEqual(self.status("r.bin", 3000, "222")[1]["have"], 0)
        self.assertEqual(self.status("r.bin", 3000, "111")[1]["have"], 1000)
        st, d = self.up("r.bin", 1000, 3000, b"b" * 1000, fmod="222")
        self.assertEqual((st, d.get("have")), (409, 0))
        st, d = self.up("r.bin", 1000, 9999, b"b" * 1000, fmod="111")
        self.assertEqual((st, d.get("have")), (409, 0))
        st, d = self.up("r.bin", 0, 10, b"x" * 11)
        self.assertEqual(st, 400, "a chunk past the end is refused")
        st, d = self.up("r.bin", 0, 10, b"")
        self.assertEqual(st, 400, "empty chunk")

    def test_overwrite_moves_the_old_file_to_the_trash(self):
        (self.files / "report.txt").write_text("old", encoding="utf-8")
        st, d = self.up("report.txt", 0, 3, b"new")
        self.assertEqual((st, d.get("exists")), (409, True))
        self.assertEqual(self.status("report.txt", 3)[1]["exists"], True)
        st, d = self.up("report.txt", 0, 3, b"new", overwrite=True)
        self.assertEqual((st, d["done"]), (200, True))
        self.assertEqual((self.files / "report.txt").read_text(encoding="utf-8"), "new")
        items = [i for i in self.hub.get("/api/files/trash")[1]["items"] if i["path"] == "report.txt"]
        self.assertEqual(items[0]["reason"], "replaced by an upload")
        self.assertEqual((self.hub.ctx.paths.trash / items[0]["id"] / "report.txt").read_text(encoding="utf-8"),
                         "old")

    def test_last_chunk_asks_before_replacing(self):
        st, _d = self.up("race.txt", 0, 20, b"a" * 10)
        self.assertEqual(st, 200)
        (self.files / "race.txt").write_text("appeared meanwhile", encoding="utf-8")
        st, d = self.up("race.txt", 10, 20, b"b" * 10)
        self.assertEqual((st, d.get("exists"), d.get("have")), (409, True, 10))
        self.assertEqual((self.files / "race.txt.hubpart").stat().st_size, 10, "nothing appended before the answer")
        st, d = self.up("race.txt", 10, 20, b"b" * 10, overwrite=True)
        self.assertEqual((st, d["done"]), (200, True))
        self.assertEqual((self.files / "race.txt").read_bytes(), b"a" * 10 + b"b" * 10)

    def test_chunk_over_4_mb_is_413(self):
        c = httpclient.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            q = urllib.parse.urlencode({"root": "files", "path": "big.bin", "offset": 0, "total": 10 ** 8})
            c.putrequest("POST", "/api/files/upload?" + q, skip_host=True, skip_accept_encoding=True)
            c.putheader("Host", f"127.0.0.1:{self.port}")
            c.putheader("X-HUB", "1")
            c.putheader("Content-Length", str(F.MAX_CHUNK + 1))
            c.endheaders()
            r = c.getresponse()
            self.assertEqual(r.status, 413)
            r.read()
        finally:
            c.close()
        self.assertFalse((self.files / "big.bin.hubpart").exists())
        st, d = self.up("four.bin", 0, F.MAX_CHUNK, b"z" * F.MAX_CHUNK)
        self.assertEqual((st, d["done"]), (200, True), "exactly 4 MB is fine")
        os.remove(self.files / "four.bin")

    def test_not_enough_disk_space_is_507(self):
        with mock.patch.object(F.Files, "disk_free", staticmethod(lambda path: 4 * GB)):
            st, d = self.up("huge.iso", 0, 2 * GB, b"x" * 10)
            self.assertEqual(st, 507, d)
            st, d = self.up("small.txt", 0, 10, b"x" * 10)
            self.assertEqual(st, 200, d)
        self.assertFalse((self.files / "huge.iso.hubpart").exists())

    def test_download_over_100_mb_is_413(self):
        big = self.dl / "big.bin"
        with open(big, "wb") as fh:
            fh.truncate(F.MAX_DOWNLOAD + 1)
        try:
            st, d = http_json("GET", self.url("/api/files/get", root="downloads", path="big.bin"))
            self.assertEqual(st, 413)
            self.assertEqual(d["size"], F.MAX_DOWNLOAD + 1)
            self.assertIn("100 MB", d["error"])
            st, d = self.lst("", root="downloads")
            self.assertEqual(next(e for e in d["entries"] if e["name"] == "big.bin")["size"], F.MAX_DOWNLOAD + 1)
        finally:
            os.remove(big)

    def test_download_headers(self):
        name = "Bericht \u20ac.txt"
        (self.files / name).write_text("hallo", encoding="utf-8")
        st, h, body = self.get(name)
        self.assertEqual((st, body), (200, b"hallo"))
        self.assertEqual(h["content-type"], "application/octet-stream")
        self.assertIn("filename*=UTF-8''Bericht%20%E2%82%AC.txt", h["content-disposition"])
        self.assertTrue(h["content-disposition"].startswith("attachment;"))
        self.assertIn("sandbox", h["content-security-policy"])
        self.assertEqual(h["x-content-type-options"], "nosniff")
        self.assertEqual(self.get("missing.txt")[0], 404)
        (self.files / "adir").mkdir(exist_ok=True)
        self.assertEqual(self.get("adir")[0], 400)

    def test_preview(self):
        (self.files / "p.txt").write_text("preview me", encoding="utf-8")
        st, h, body = self.get("p.txt", preview="1")
        self.assertEqual((st, body), (200, b"preview me"))
        self.assertTrue(h["content-type"].startswith("text/plain"))
        self.assertEqual(h["x-truncated"], "0")
        png = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15"
               b"\xc4\x89\x00\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND"
               b"\xaeB`\x82")
        (self.files / "p.png").write_bytes(png)
        st, h, body = self.get("p.png", preview="1")
        self.assertEqual((st, h["content-type"], body), (200, "image/png", png))
        (self.files / "p.svg").write_text("<svg onload='alert(1)'/>", encoding="utf-8")
        st, h, _b = self.get("p.svg", preview="1")
        self.assertTrue(h["content-type"].startswith("text/plain"), "SVG is shown as text, never rendered")
        (self.files / "p.bin").write_bytes(b"\x00\x01\x02")
        self.assertEqual(self.get("p.bin", preview="1")[0], 415)
        log = self.files / "long.log"
        log.write_bytes(b"a" * (F.PREVIEW_TEXT_MAX + 10) + b"END")
        st, h, body = self.get("long.log", preview="1", tail="1")
        self.assertEqual(h["x-truncated"], "1")
        self.assertTrue(body.endswith(b"END"))

    def test_mkdir(self):
        ok = lambda path: self.post("/api/files/mkdir", {"root": "files", "path": path})[0]  # noqa: E731
        self.assertEqual(ok("made"), 200)
        self.assertTrue((self.files / "made").is_dir())
        self.assertEqual(ok("made"), 409)
        self.assertEqual(ok("missing/child"), 404)
        self.assertEqual(ok("CON"), 400)
        self.assertEqual(ok(".stfolder"), 403)
        self.assertEqual(ok(""), 400)
        self.assertEqual(self.post("/api/files/mkdir", {"root": "downloads", "path": "dl-dir"})[0], 200)

    def test_delete_to_trash_and_restore(self):
        (self.files / "gone.txt").write_text("bye", encoding="utf-8")
        (self.files / "olddir" / "sub").mkdir(parents=True, exist_ok=True)
        (self.files / "olddir" / "a.txt").write_text("a", encoding="utf-8")
        (self.files / "olddir" / "sub" / "b.txt").write_text("bb", encoding="utf-8")
        st, d = self.post("/api/files/delete", {"root": "files", "path": "gone.txt"})
        self.assertEqual(st, 200, d)
        tid = d["trash_id"]
        self.assertFalse((self.files / "gone.txt").exists())
        self.assertTrue((self.hub.ctx.paths.trash / tid / "gone.txt").is_file())
        st, d = self.post("/api/files/delete", {"root": "files", "path": "olddir"})
        self.assertEqual(st, 200)
        did = d["trash_id"]
        st, t = self.hub.get("/api/files/trash")
        items = {i["id"]: i for i in t["items"]}
        self.assertEqual(items[did]["files"], 2)
        self.assertEqual(items[did]["size"], 3)
        self.assertTrue(items[did]["is_dir"])
        self.assertEqual(items[tid]["reason"], "deleted from the dashboard")
        st, d = self.post("/api/files/trash/restore", {"id": did})
        self.assertEqual(st, 200, d)
        self.assertEqual((self.files / "olddir" / "sub" / "b.txt").read_text(encoding="utf-8"), "bb")
        self.assertEqual(self.post("/api/files/trash/restore", {"id": did})[0], 404)
        (self.files / "gone.txt").write_text("new one", encoding="utf-8")
        self.assertEqual(self.post("/api/files/trash/restore", {"id": tid})[0], 409, "never overwrites")
        os.remove(self.files / "gone.txt")
        self.assertEqual(self.post("/api/files/trash/restore", {"id": tid})[0], 200)
        self.assertEqual((self.files / "gone.txt").read_text(encoding="utf-8"), "bye")
        self.assertEqual(self.post("/api/files/trash/restore", {"id": "../../x"})[0], 400)
        self.assertEqual(self.post("/api/files/delete", {"root": "files", "path": ""})[0], 400)
        self.assertEqual(self.post("/api/files/delete", {"root": "files", "path": "nothing.txt"})[0], 404)

    def test_post_without_x_hub_is_refused(self):
        (self.files / "keep.txt").write_text("k", encoding="utf-8")
        st, _h, _b = http("POST", self.hub.url + "/api/files/delete", {"root": "files", "path": "keep.txt"},
                          headers={"X-HUB": None})
        self.assertEqual(st, 403)
        st, _h, _b = http("POST", self.hub.url + "/api/files/delete", {"root": "files", "path": "keep.txt"},
                          headers={"Origin": "http://evil.example"})
        self.assertEqual(st, 403)
        self.assertTrue((self.files / "keep.txt").exists())

    def test_list_hides_sync_internals(self):
        d = self.files / "lst"
        (d / ".stfolder").mkdir(parents=True, exist_ok=True)
        for n in ("~syncthing~a.txt.tmp", ".syncthing.b.txt.tmp", "x.hubpart", "b.txt", "A.txt"):
            (d / n).write_text("x", encoding="utf-8")
        (d / "zdir").mkdir(exist_ok=True)
        self.assertEqual(self.names("lst"), [".stfolder", "zdir", "A.txt", "b.txt", "x.hubpart"],
                         ".stfolder is hidden only at the top of a root")
        (self.files / ".stfolder").mkdir(exist_ok=True)
        self.assertNotIn(".stfolder", self.names())

    def test_cleanup_of_abandoned_uploads(self):
        st, _d = self.up("abandoned.bin", 0, 100, b"x" * 10)
        self.assertEqual(st, 200)
        self.assertTrue((self.files / "abandoned.bin.hubpart").exists())
        f = self.hub.ctx.files
        self.assertEqual(f.cleanup_uploads(now=time.time() + 3600), 0, "recent uploads are kept")
        self.assertGreaterEqual(f.cleanup_uploads(now=time.time() + 4 * 86400), 1)
        self.assertFalse((self.files / "abandoned.bin.hubpart").exists())


if __name__ == "__main__":
    unittest.main()
