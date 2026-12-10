"""U17: the Syncthing component update (H17.2) against a REAL Syncthing and a local fake release server.

Nothing is downloaded from the internet. The "installed" Syncthing is a copy of _bin\\syncthing.exe with its version
label patched from v2.1.7 to v2.1.6 (one occurrence in the binary; it runs normally and reports v2.1.6). The fake
release server on 127.0.0.1:19375 offers the genuine _bin binary as release v2.1.7 (zip + sha256sum.txt.asc), a tiny
C# program as v2.1.8 that reports its version but cannot start (for the rollback), and releases that must be skipped
(too new, new major version, pre-release). Real Syncthing runs on GUI 19373 / listen 19374 from a temp home.
"""
from __future__ import annotations

import hashlib
import http.server
import json
import os
import subprocess
import threading
import time
import unittest
import zipfile
from pathlib import Path

import u17_support as S

from hub import chat as chatmod
from hub.upgrades import SyncthingUpdate, Upgrades
from hub.web import pid_listening

GUI = f"127.0.0.1:{S.PORT_ST_GUI}"
LISTEN = f"tcp://127.0.0.1:{S.PORT_ST_LISTEN}"
REL = f"http://127.0.0.1:{S.PORT_RELEASES}"
FAKE_CS = r'''
using System;
class FakeSyncthing {
    static int Main(string[] args) {
        foreach (string a in args) {
            if (a == "--version") {
                Console.WriteLine("syncthing v2.1.8 \"U17 Fake\" (u17 test windows-amd64) test@u17 2026-11-20 10:00:00 UTC");
                return 0;
            }
        }
        Console.Error.WriteLine("u17 fake syncthing: this build cannot start");
        return 1;
    }
}
'''


def sha(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest().upper()


def iso(days_ago: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - days_ago * 86400))


class ReleaseServer(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port):
        self.releases = []
        self.files = {}                       # url path -> Path or bytes
        self.hits = []

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(h):                     # noqa: N805
                self.hits.append(h.path)
                if h.path == "/api/releases":
                    data = json.dumps(self.releases).encode("utf-8")
                else:
                    src = self.files.get(h.path)
                    if src is None:
                        h.send_response(404)
                        h.end_headers()
                        return
                    data = src if isinstance(src, bytes) else Path(src).read_bytes()
                h.send_response(200)
                h.send_header("Content-Length", str(len(data)))
                h.end_headers()
                h.wfile.write(data)
        super().__init__(("127.0.0.1", port), H)
        self.t = threading.Thread(target=self.serve_forever, daemon=True)
        self.t.start()

    def close(self):
        self.shutdown()
        self.server_close()

    def release(self, tag, days_ago, zip_path=None, sums=None, prerelease=False, prefix="/dl/"):
        zname = f"syncthing-windows-amd64-{tag}.zip"
        assets = []
        if zip_path is not None:
            self.files[f"/dl/{tag}/{zname}"] = zip_path
            self.files[f"/dl/{tag}/sha256sum.txt.asc"] = sums if sums is not None else (
                "-----BEGIN PGP SIGNED MESSAGE-----\nHash: SHA256\n\n"
                f"{sha(zip_path).lower()}  {zname}\n{'0' * 64}  syncthing-linux-amd64-{tag}.tar.gz\n"
                "-----BEGIN PGP SIGNATURE-----\nnot checked\n-----END PGP SIGNATURE-----\n").encode("utf-8")
            assets = [{"name": zname, "browser_download_url": f"{REL}{prefix}{tag}/{zname}"},
                      {"name": "sha256sum.txt.asc", "browser_download_url": f"{REL}{prefix}{tag}/sha256sum.txt.asc"}]
        return {"tag_name": tag, "draft": False, "prerelease": prerelease, "published_at": iso(days_ago),
                "assets": assets}


@unittest.skipUnless(S.SYNCTHING.is_file(), f"{S.SYNCTHING} missing")
class SyncthingComponentUpdate(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        S.quiet_logging()
        for p in (S.PORT_ST_GUI, S.PORT_ST_LISTEN, S.PORT_RELEASES):
            if not S.port_free(p):
                raise unittest.SkipTest(f"port {p} is busy")
        cls.base = S.fresh_dir("u17st")
        cls.home = cls.base / "home"
        exe = cls.home / "syncthing" / "syncthing.exe"
        exe.parent.mkdir(parents=True)
        raw = S.SYNCTHING.read_bytes()
        assert raw.count(b"v2.1.7") == 1, "the _bin Syncthing is not the expected v2.1.7 build"
        exe.write_bytes(raw.replace(b"v2.1.7", b"v2.1.6"))
        cls.old_sha = sha(exe)
        cls.genuine_sha = sha(S.SYNCTHING)
        # release files
        rel = cls.base / "releases"
        rel.mkdir()
        cls.zip17 = rel / "syncthing-windows-amd64-v2.1.7.zip"
        with zipfile.ZipFile(cls.zip17, "w", zipfile.ZIP_STORED) as z:
            z.write(S.SYNCTHING, "syncthing-windows-amd64-v2.1.7/syncthing.exe")
            z.writestr("syncthing-windows-amd64-v2.1.7/README.txt", "readme")
        cls.zip18 = None
        if S.CSC.is_file():
            (rel / "fake.cs").write_text(FAKE_CS, encoding="utf-8")
            fake_exe = rel / "fake18" / "syncthing.exe"
            fake_exe.parent.mkdir()
            r = subprocess.run([str(S.CSC), "/nologo", f"/out:{fake_exe}", str(rel / "fake.cs")], capture_output=True,
                               text=True, timeout=120, creationflags=S.NO_WINDOW)
            if r.returncode == 0:
                cls.zip18 = rel / "syncthing-windows-amd64-v2.1.8.zip"
                with zipfile.ZipFile(cls.zip18, "w") as z:
                    z.write(fake_exe, "syncthing-windows-amd64-v2.1.8/syncthing.exe")
        cls.zip_two = rel / "two.zip"
        with zipfile.ZipFile(cls.zip_two, "w", zipfile.ZIP_STORED) as z:
            z.writestr("a/syncthing.exe", b"MZ")
            z.writestr("b/syncthing.exe", b"MZ")
        cls.srv = ReleaseServer(S.PORT_RELEASES)
        conf = {"syncthing": {"gui": GUI, "listen": LISTEN, "exe": str(exe)},
                "upgrades": {"syncthing_api": f"{REL}/api/releases", "syncthing_download_prefix": f"{REL}/dl/",
                             "syncthing_start_s": 10}}
        cls.ctx = S.make_ctx(cls.home, conf, st="real")
        cls.ctx.conf.save()
        chatmod.start(cls.ctx)
        cls.k = cls.ctx.stproc
        cls.up = Upgrades(cls.ctx)

    @classmethod
    def tearDownClass(cls):
        try:
            cls.k.manage = False
            pid = pid_listening(S.PORT_ST_GUI)
            if pid and cls.k._ours(pid):
                cls.k.stop(timeout_s=30)
            SyncthingUpdate.free_exe(Path(cls.k.exe), 30)
        finally:
            cls.srv.close()
            S.wait_until(lambda: S.port_free(S.PORT_ST_GUI) and S.port_free(S.PORT_ST_LISTEN), 30)
            S.remove_dir(cls.base)

    def rest_version(self):
        return str((self.ctx.st.version() or {}).get("version", ""))

    def check(self, *releases, apply=True):
        self.srv.releases = list(releases)
        return self.up.st.check(apply=apply)

    def clear_failed(self):
        p = self.up.dir / "failed.json"
        if p.exists():
            p.unlink()

    # one ordered scenario: each step needs the state the previous one left
    def test_component_update_cycle(self):
        self._step1_start_installed_v216()
        self._step2_nothing_to_do()
        self._step3_downloads_that_are_refused()
        self._step4_update_to_v217()
        self._step5_failing_release_is_rolled_back()
        self._step6_busy_gate()

    def test_exe_outside_the_home_is_never_swapped(self):
        su = SyncthingUpdate(self.up)
        real = self.k.exe
        try:
            self.k.exe = S.SYNCTHING                   # e.g. the shared _bin copy: never touched from here
            r = su.check(apply=True)
        finally:
            self.k.exe = real
        self.assertEqual(r["state"], "skipped")
        self.assertIn("not inside this hub's folder", r["text"])

    def _step1_start_installed_v216(self):
        r = self.k.init_home()
        self.assertTrue(r["generated"], r)
        self.assertTrue(self.k.start(wait_s=90))
        self.assertTrue(S.wait_until(self.k.adopt, 60))
        self.assertEqual(self.rest_version(), "v2.1.6")
        self.assertEqual(self.up.st.current()["version"], "v2.1.6")
        old = self.ctx.conf["upgrades"].pop("syncthing_api"), self.ctx.conf["upgrades"].pop("syncthing_download_prefix")
        try:
            r = self.up.st.check(apply=True)
            self.assertEqual(r["state"], "failed")
            self.assertIn("never contacts GitHub", r["text"])
            self.ctx.conf["upgrades"]["syncthing_api"] = "https://api.github.com/repos/syncthing/syncthing/releases"
            self.ctx.conf["upgrades"]["syncthing_download_prefix"] = old[1]
            r = self.up.st.check(apply=True)
            self.assertIn("127.0.0.1", r["text"])
        finally:
            self.ctx.conf["upgrades"]["syncthing_api"], self.ctx.conf["upgrades"]["syncthing_download_prefix"] = old
        self.assertEqual(self.srv.hits, [])

    def _step2_nothing_to_do(self):
        r = self.check(self.srv.release("v2.1.6", 30))
        self.assertEqual(r["state"], "up-to-date")
        r = self.check(self.srv.release("v2.1.7", 2, self.zip17))
        self.assertEqual(r["state"], "up-to-date")
        self.assertIn("younger than 7 days", r["text"])
        r = self.check(self.srv.release("v3.0.0", 30, self.zip17), self.srv.release("v2.1.7", 30, self.zip17,
                                                                                         prerelease=True))
        self.assertEqual(r["state"], "report")
        self.assertIn("new major version", r["text"])
        r = self.check(self.srv.release("v2.1.7", 30, self.zip17), apply=False)
        self.assertEqual(r["state"], "report")
        self.assertIn("v2.1.7 is available", r["text"])
        self.assertFalse(any(h.endswith(".zip") for h in self.srv.hits))

    def _step3_downloads_that_are_refused(self):
        bad_sums = f"{'ab' * 32}  syncthing-windows-amd64-v2.1.7.zip\n".encode("utf-8")
        r = self.check(self.srv.release("v2.1.7", 30, self.zip17, sums=bad_sums))
        self.assertEqual(r["state"], "failed")
        self.assertIn("does not match", r["text"])
        self.assertIn("syncthing-v2.1.7", self.up.failed())
        self.clear_failed()
        r = self.check(self.srv.release("v2.1.7", 30, self.zip17, prefix="/elsewhere/"))
        self.assertEqual(r["state"], "failed")
        self.assertIn("not on the official release page", r["text"])
        r = self.check(self.srv.release("v2.1.7", 30, self.zip_two))
        self.assertEqual(r["state"], "failed")
        self.assertIn("exactly one syncthing.exe", r["text"])
        self.clear_failed()
        self.assertEqual(sha(Path(self.k.exe)), self.old_sha)
        self.assertEqual(self.rest_version(), "v2.1.6")

    def _step4_update_to_v217(self):
        r = self.check(self.srv.release("v2.1.9", 3, self.zip17), self.srv.release("v2.1.7", 10, self.zip17),
                       self.srv.release("v3.0.0", 30, self.zip17))
        self.assertEqual(r["state"], "updated", r)
        self.assertEqual((r["from"], r["version"]), ("v2.1.6", "v2.1.7"))
        self.assertEqual(sha(Path(self.k.exe)), self.genuine_sha)
        self.assertEqual(self.rest_version(), "v2.1.7")
        self.assertTrue(self.k.status()["adopted"])
        self.assertTrue(self.k.manage)
        backup = Path(self.k.exe).with_name("syncthing.exe.prev-v2.1.6")
        self.assertEqual(sha(backup), self.old_sha)
        saved = json.loads(Path(self.ctx.conf.file).read_text(encoding="utf-8"))
        self.assertEqual(saved["syncthing"]["version"], "v2.1.7")
        self.assertEqual(saved["syncthing"]["sha256"], self.genuine_sha)
        self.assertEqual(self.ctx.conf["syncthing"]["sha256"], self.genuine_sha)

    def _step5_failing_release_is_rolled_back(self):
        if self.zip18 is None:
            self.skipTest("csc.exe could not build the failing fake release")
        r = self.check(self.srv.release("v2.1.8", 10, self.zip18))
        self.assertEqual(r["state"], "failed", r)
        self.assertTrue(r.get("rolled_back"), r)
        self.assertTrue(r.get("restored"), r)
        self.assertEqual(sha(Path(self.k.exe)), self.genuine_sha)
        self.assertEqual(self.rest_version(), "v2.1.7")
        self.assertIn("syncthing-v2.1.8", self.up.failed())
        errs = [m for m in self.ctx.chat.recent(50) if m["kind"] == "error"]
        self.assertTrue(any("v2.1.8 did not start" in m["text"] for m in errs), errs)
        saved = json.loads(Path(self.ctx.conf.file).read_text(encoding="utf-8"))
        self.assertEqual(saved["syncthing"]["version"], "v2.1.7")
        # it is not tried again
        r = self.check(self.srv.release("v2.1.8", 10, self.zip18))
        self.assertEqual(r["state"], "up-to-date")

    def _step6_busy_gate(self):
        self.clear_failed()
        self.up.su.pending_file.parent.mkdir(parents=True, exist_ok=True)
        self.up.su.pending_file.write_text(json.dumps({"stamp": "x", "state": "applied"}), encoding="utf-8")
        try:
            r = self.check(self.srv.release("v2.1.8", 10, self.zip18 or self.zip17))
            self.assertEqual(r["state"], "waiting")
        finally:
            self.up.su.pending_file.unlink()


if __name__ == "__main__":
    unittest.main()
