"""U12: the H12.2 keep mechanics, proven with the REAL Syncthing v2.1.7 binary (C:\\Users\\princ\\ServerBuild\\_bin).

Three instances on the U12 ports (GUI 19301-19303, listen 19311-19313), temp homes inside the unit folder:
S = the server (asus; server variant of the templates, trashcan versioning 30 days), A and B = two PCs (PC variant:
keep section + .stkeep). Folders "files" (PC path with a space: "...\\Home Cloud") and "apps".

One ordered scenario (each step needs the previous one). What it proves is written up in KEEP-MECHANICS.md:
 a  a kept entry syncs two-way (PC -> server and server -> PC)
 b  an entry another PC created is NOT downloaded where it is not kept; the server still counts that PC 100 % complete
    (the PC records it as ignored/invalid)
 c  removing "!/X" from .stkeep, a scan, then deleting local X does NOT delete X on the server (no .stversions entry)
 c2 the same when the delete happens BEFORE the scan (the .stkeep edit on disk is what counts)
 d  adding "!/X" back + a scan downloads X again (a GET /rest/db/ignores in between does not hide the change)
 e  an identical file written locally where the server already has it: no .sync-conflict (blocks-equal shortcut);
    a DIFFERENT file: a .sync-conflict copy (nothing is lost)
 f  a new local top-level entry is not uploaded until it is kept, then it is
 g  the v1 rule order ("!.env.example" first) LEAKS .env.example files (and creates their folders) out of cloud-only
    entries; the v2 template does not
 h  names with spaces, [ ] { } ! , are kept with "|" escaping; an unescaped "[" stops the folder with an ignore error;
    whitespace at the start or end of a name (" lead", "nb<NBSP>") is kept as "[c]" (Syncthing trims ignore lines)
 i  Obsidian per-machine files and .stkeep never reach the server; .obsidian\\app.json does
 j  trashcan versioning on the server: a PC's delete/overwrite lands in <root>\\.stversions\\<path> (plain name, mtime =
    time of the archive) and /rest/folder/versions lists it
 k  the insync handshake: PC /rest/db/status "sequence" == server /rest/db/completion?device=<PC> "sequence"
 l  .stglobalignore and .server are always kept (synced both ways) even though no .stkeep line names them
 m  an edit of .stkeep alone (no scan) changes nothing: the agent must trigger a scan
 n  a server-side rename of a kept top-level entry deletes it on the PCs and the new name stays cloud-only
 o  a missing .stkeep (#include target) stops the PC's folder with an error until it is back
"""
from __future__ import annotations

import os
import shutil
import stat
import time
import unittest
from pathlib import Path

from u12_stlab import SYNCTHING, Lab, tmp_base, wait_until

from hub import ignore as I
from hub.st import versioning_trashcan
from hub.state import write_bytes_atomic


def w(p: Path, text: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def tree(p: Path) -> list:
    out = []
    for r, _ds, fs in os.walk(p):
        for f in fs:
            out.append(os.path.relpath(os.path.join(r, f), p).replace("\\", "/"))
    return sorted(out)


def read(p: Path) -> str | None:
    try:
        return p.read_text(encoding="utf-8")
    except OSError:
        return None


@unittest.skipUnless(SYNCTHING.is_file(), f"{SYNCTHING} missing")
class KeepMechanicsReal(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not Lab.ports_free():
            raise unittest.SkipTest("U12 Syncthing ports 19301-19303/19311-19313 are busy")
        cls.base = tmp_base() / f"keep-real-{os.getpid()}"
        shutil.rmtree(cls.base, ignore_errors=True)
        cls.lab = Lab(cls.base)
        b = cls.base
        cls.f = {"S": b / "S" / "Files", "A": b / "A" / "Home Cloud", "B": b / "B" / "Home Cloud"}
        cls.a = {"S": b / "S" / "Apps", "A": b / "A" / "My Desktop", "B": b / "B" / "My Desktop"}
        f, a = cls.f, cls.a
        # PC A has content before it is linked (the migration case); B has its own entry
        for rel, t in {"Alpha Docs/a.txt": "alpha\n", "Alpha Docs/old.txt": "old\n", "Photos [2024]/p.txt": "p\n",
                       "notes {old}.txt": "n\n", "a[b/x.txt": "x\n", "Bang!, ok/y.txt": "y\n",
                       "Vault/.obsidian/workspace.json": "{\"w\":1}", "Vault/.obsidian/cache/c.bin": "c",
                       "Vault/.obsidian/app.json": "{}", "Vault/n.md": "# n\n", "Zeta/z.txt": "z\n",
                       "Zeta2/z2.txt": "z2\n", "Theta/t.txt": "t\n"}.items():
            w(f["A"] / rel, t)
        w(f["B"] / "Beta/b.txt", "beta\n")
        I.write_folder_ignores(f["S"], "files", variant="server")
        cls.migrated = I.write_folder_ignores(f["A"], "files", variant="pc")
        I.write_folder_ignores(f["B"], "files", variant="pc")
        I.write_folder_ignores(a["S"], "apps", variant="server")
        w(a["A"] / "MyApp/app/main.py", "print(1)\n")
        w(a["A"] / "MyApp/.env.example", "K=\n")
        w(a["A"] / "MyApp/.env", "SECRET=1\n")
        w(a["A"] / "MyApp/data/config.json", "{}")
        I.write_folder_ignores(a["A"], "apps", variant="pc")
        # B's apps folder uses the NAIVE order (the v1 "!.env.example" lines first) to prove the leak (step g)
        a["B"].mkdir(parents=True)
        (a["B"] / ".stglobalignore").write_bytes(I.read_template("apps", "shared"))
        (a["B"] / ".stkeep").write_bytes(I.render_keep([]))
        (a["B"] / ".stignore").write_bytes(b"!.env.example\n!.env.sample\n" + I.read_template("apps", "pc"))
        try:
            cls.lab.start()
            cls.lab.add_folder("files", f, versioning=versioning_trashcan(30), pc_versioning=versioning_trashcan(30))
            cls.lab.add_folder("apps", a, versioning=versioning_trashcan(30), pc_versioning=versioning_trashcan(30))
            S, A, B = cls.lab["S"], cls.lab["A"], cls.lab["B"]
            for i in (S, A, B):
                for fid in ("files", "apps"):
                    wait_until(lambda: i.status(fid).get("state") == "idle", 60)
        except Exception:
            cls.lab.cleanup()
            raise

    @classmethod
    def tearDownClass(cls):
        cls.lab.cleanup()

    # helpers
    def sync(self, *pairs, timeout=45):
        """Scan the given (instance, folder) pairs and wait until everyone is idle with nothing needed."""
        for inst, fid in pairs:
            self.lab[inst].scan(fid)
        ok = wait_until(lambda: all(self.lab[n].idle(fid) for n in ("S", "A", "B") for fid in ("files", "apps")),
                        timeout)
        self.assertTrue(ok, "the lab did not settle")
        time.sleep(1.0)

    def keep(self, pc: str, folder: str, names, add=True):
        root = (self.f if folder == "files" else self.a)[pc]
        cur = I.read_keep(root) or []
        if add:
            new = cur + [n for n in names if n not in cur]
        else:
            new = [n for n in cur if n not in names]
        I.write_keep(root, new)

    def test_keep_mechanics(self):
        self._a_two_way()
        self._b_cloud_only_not_downloaded()
        self._g_env_example_leak()
        self._i_obsidian_and_stkeep_never_synced()
        self._h_escaped_names()
        self._l_always_kept()
        self._m_stkeep_edit_needs_a_scan()
        self._c_unkeep_then_delete_keeps_server_copy()
        self._d_rekeep_downloads_again()
        self._e_identical_and_different_files()
        self._f_new_local_entry_after_keep()
        self._j_trashcan_versions()
        self._k_sequence_handshake()
        self._n_server_rename_of_kept_entry()
        self._o_missing_stkeep_stops_folder()

    def _a_two_way(self):
        S, A = self.lab["S"], self.lab["A"]
        self.assertTrue(self.migrated["stkeep"])
        self.assertEqual(I.read_keep(self.f["A"]), ["a[b", "Alpha Docs", "Bang!, ok", "notes {old}.txt",
                                                     "Photos [2024]", "Theta", "Vault", "Zeta", "Zeta2"])
        self.assertIn("!/Photos |[2024|]", read(self.f["A"] / ".stkeep"))
        self.sync(("A", "files"), ("B", "files"), ("A", "apps"))
        self.assertTrue(wait_until(lambda: read(self.f["S"] / "Alpha Docs" / "a.txt") == "alpha\n", 30))
        self.assertEqual(read(self.f["S"] / "Beta" / "b.txt"), "beta\n")
        w(self.f["S"] / "Alpha Docs" / "a.txt", "alpha v2 from the server\n")
        S.scan("files", "Alpha Docs")
        self.assertTrue(wait_until(lambda: read(self.f["A"] / "Alpha Docs" / "a.txt") == "alpha v2 from the server\n",
                                   30), "server edit did not reach the PC that keeps it")
        w(self.f["A"] / "Alpha Docs" / "a.txt", "alpha v3 from A\n")
        A.scan("files", "Alpha Docs")
        self.assertTrue(wait_until(lambda: read(self.f["S"] / "Alpha Docs" / "a.txt") == "alpha v3 from A\n", 30))
        # apps: code goes up, secrets and data never do
        self.assertTrue(wait_until(lambda: (self.a["S"] / "MyApp" / "app" / "main.py").exists(), 30))
        self.assertTrue((self.a["S"] / "MyApp" / ".env.example").exists())
        self.assertFalse((self.a["S"] / "MyApp" / ".env").exists())
        self.assertFalse((self.a["S"] / "MyApp" / "data").exists())

    def _b_cloud_only_not_downloaded(self):
        S, B = self.lab["S"], self.lab["B"]
        self.sync(("S", "files"))
        self.assertEqual(sorted(x for x in os.listdir(self.f["B"]) if not x.startswith(".st")), ["Beta"])
        info = B.file_info("files", "Alpha Docs/a.txt")
        self.assertIsNotNone(info)
        self.assertTrue(info["local"]["ignored"], info["local"])       # recorded as ignored: "cloud only"
        self.assertFalse(info["global"]["ignored"])
        done = wait_until(lambda: S.st.completion("files", B.device_id).get("completion") == 100, 30)
        c = S.st.completion("files", B.device_id)
        self.assertTrue(done, c)
        self.assertEqual((c["completion"], c["needItems"], c["needBytes"]), (100, 0, 0), c)
        self.assertEqual(B.status("files")["needFiles"], 0)

    def _g_env_example_leak(self):
        S = self.lab["S"]
        w(self.a["S"] / "Epsilon" / "sub" / ".env.example", "K=\n")
        w(self.a["S"] / "Epsilon" / "sub" / "code.py", "x\n")
        self.sync(("S", "apps"))
        self.assertTrue(wait_until(lambda: (self.a["B"] / "Epsilon" / "sub" / ".env.example").exists(), 20),
                        "expected the naive v1 order to leak Epsilon/sub/.env.example into B")
        self.assertFalse((self.a["B"] / "Epsilon" / "sub" / "code.py").exists())
        self.assertFalse((self.a["A"] / "Epsilon").exists(), "the v2 template must not leak")
        # the v2 template still syncs .env.example inside a KEPT entry (step a) and keeps .env away
        self.assertTrue((self.a["S"] / "MyApp" / ".env.example").exists())
        # p: Syncthing marks .stignore HIDDEN; on Windows a plain truncating write of a hidden file is refused
        #    ("access denied"), an atomic temp-file + replace works (the agent must do the same, see KEEP-MECHANICS)
        stig = self.a["B"] / ".stignore"
        self.assertTrue(os.stat(stig).st_file_attributes & stat.FILE_ATTRIBUTE_HIDDEN, "Syncthing hides .stignore")
        with self.assertRaises(PermissionError):
            stig.write_bytes(I.read_template("apps", "pc"))
        # B gets the fixed template (with its keep list of nothing) for the rest of the scenario
        write_bytes_atomic(stig, I.read_template("apps", "pc"))
        shutil.rmtree(self.a["B"] / "Epsilon")
        shutil.rmtree(self.a["B"] / "MyApp", ignore_errors=True)
        self.sync(("B", "apps"))
        self.assertTrue((self.a["S"] / "Epsilon" / "sub" / ".env.example").exists(),
                        "removing the leaked copy on B must not delete it on the server")

    def _i_obsidian_and_stkeep_never_synced(self):
        self.assertTrue((self.f["S"] / "Vault" / ".obsidian" / "app.json").exists())
        self.assertFalse((self.f["S"] / "Vault" / ".obsidian" / "workspace.json").exists())
        self.assertFalse((self.f["S"] / "Vault" / ".obsidian" / "cache").exists())
        self.assertFalse((self.f["S"] / ".stkeep").exists())
        self.assertFalse((self.a["S"] / ".stkeep").exists())
        self.assertIsNone(self.lab["A"].file_info("files", "Vault/.obsidian/workspace.json"))

    def _h_escaped_names(self):
        B = self.lab["B"]
        for n in ("Photos [2024]", "notes {old}.txt", "a[b", "Bang!, ok"):
            self.assertTrue((self.f["S"] / n).exists(), n)
        self.keep("B", "files", ["Photos [2024]", "notes {old}.txt", "a[b", "Bang!, ok"])
        B.scan("files")
        self.assertTrue(wait_until(lambda: all((self.f["B"] / n).exists() for n in (
            "Photos [2024]/p.txt", "notes {old}.txt", "a[b/x.txt", "Bang!, ok/y.txt")), 30), tree(self.f["B"]))
        self.assertFalse((self.f["B"] / "Alpha Docs").exists())          # still cloud-only there
        # an UNESCAPED bracket breaks the whole folder (why escaping is mandatory)
        probe = self.base / "B" / "probe"
        probe.mkdir(parents=True)
        (probe / ".stglobalignore").write_text("", encoding="utf-8")
        (probe / ".stignore").write_text("!/a[b\n/*\n", encoding="utf-8")
        B.st.add_folder("probe", probe, "probe", "sendreceive", None, devices=[])
        self.assertTrue(wait_until(lambda: B.status("probe").get("state") == "error", 20))
        self.assertIn("invalid pattern", B.status("probe")["error"])
        self.assertIn("invalid pattern", str(B.st.ignores("probe").get("error")))
        write_bytes_atomic(probe / ".stignore", b"!/a|[b\n/*\n")
        try:
            B.scan("probe")
        except Exception:
            pass
        self.assertTrue(wait_until(lambda: B.status("probe").get("state") == "idle", 30), B.status("probe"))
        B.st.remove_folder("probe")
        # review 2026-12-10: Syncthing trims ignore lines, so whitespace at the start or end of a name is written as
        # "[c]" ("!/[ ]lead", "!/nb[NBSP]"); the kept names arrive, the same names without the whitespace do not
        S = self.lab["S"]
        for rel in (" lead/l.txt", "nb /n.txt", "lead/x.txt", "nb/y.txt"):
            w(self.f["S"] / rel, "w\n")
        S.scan("files")
        self.sync(("S", "files"))
        self.keep("B", "files", [" lead", "nb "])
        keep_text = read(self.f["B"] / ".stkeep") or ""
        self.assertIn("!/[ ]lead\n", keep_text)
        self.assertIn("!/nb[ ]\n", keep_text)
        B.scan("files")
        self.assertTrue(wait_until(lambda: (self.f["B"] / " lead" / "l.txt").exists()
                                   and (self.f["B"] / "nb " / "n.txt").exists(), 30), tree(self.f["B"]))
        self.sync(("B", "files"))
        self.assertFalse((self.f["B"] / "lead").exists(), "a name without the leading space must stay cloud-only")
        self.assertFalse((self.f["B"] / "nb").exists(), "a name without the NBSP must stay cloud-only")
        self.assertFalse(B.status("files").get("error"), B.status("files"))

    def _l_always_kept(self):
        S, A, B = self.lab["S"], self.lab["A"], self.lab["B"]
        g = self.f["S"] / ".stglobalignore"
        g.write_bytes(I.read_template("files", "shared") + b"*.bak\n")
        S.scan("files")
        self.assertTrue(wait_until(lambda: (self.f["A"] / ".stglobalignore").read_bytes().endswith(b"*.bak\n"), 30))
        self.assertTrue(wait_until(lambda: (self.f["B"] / ".stglobalignore").read_bytes().endswith(b"*.bak\n"), 30))
        # .server (the engine claim) goes up from a PC without any keep line, and comes back down
        self.assertNotIn(".server", I.read_keep(self.f["A"]))
        w(self.f["A"] / ".server" / "engine-claim.json", "{\"schema\":1}")
        A.scan("files")
        self.assertTrue(wait_until(lambda: (self.f["S"] / ".server" / "engine-claim.json").exists(), 30))
        self.assertTrue(wait_until(lambda: (self.f["B"] / ".server" / "engine-claim.json").exists(), 30))
        w(self.f["S"] / ".server" / "engine-claim.json", "{\"schema\":1,\"released\":true}")
        S.scan("files")
        self.assertTrue(wait_until(lambda: "released" in (read(self.f["A"] / ".server" / "engine-claim.json") or ""),
                                   30))
        # apps: SERVER-APPS.md / CLAUDE.md are always kept
        w(self.a["S"] / "SERVER-APPS.md", "# rules\n")
        S.scan("apps")
        self.assertTrue(wait_until(lambda: (self.a["A"] / "SERVER-APPS.md").exists()
                                   and (self.a["B"] / "SERVER-APPS.md").exists(), 30))
        (self.f["A"] / ".server" / "engine-claim.json").unlink()
        A.scan("files")
        self.sync(("S", "files"))
        B.scan("files")

    def _m_stkeep_edit_needs_a_scan(self):
        # Observed with v2.1.7: with the folder watcher ON, an edit of the included .stkeep is picked up by itself
        # within seconds (the watcher reports the file, the scan reloads the ignores). The agent must still request
        # a scan itself, because the watcher can be off, delayed or overflowed; both together must be harmless.
        self.keep("B", "files", ["Zeta2"])
        by_itself = bool(wait_until(lambda: (self.f["B"] / "Zeta2" / "z2.txt").exists(), 15))
        print(f"\n[m] .stkeep edit acted without an explicit scan (watcher on): {by_itself}")
        self.lab["B"].scan("files", "Zeta2")
        self.assertTrue(wait_until(lambda: (self.f["B"] / "Zeta2" / "z2.txt").exists(), 30))
        # with the watcher OFF nothing happens until a scan is requested
        B = self.lab["B"]
        cfg = B.st.get(f"/rest/config/folders/files")
        cfg["fsWatcherEnabled"] = False
        B.st.put("/rest/config/folders/files", cfg)
        wait_until(lambda: B.status("files").get("state") == "idle", 20)
        self.keep("B", "files", ["Zeta"])
        time.sleep(12)
        self.assertFalse((self.f["B"] / "Zeta").exists(), "watcher off: a .stkeep edit alone must not act")
        B.scan("files", "Zeta")
        self.assertTrue(wait_until(lambda: (self.f["B"] / "Zeta" / "z.txt").exists(), 30))
        cfg["fsWatcherEnabled"] = True
        B.st.put("/rest/config/folders/files", cfg)
        wait_until(lambda: B.status("files").get("state") == "idle", 20)
        self.keep("B", "files", ["Zeta"], add=False)
        B.scan("files", "Zeta")
        shutil.rmtree(self.f["B"] / "Zeta")
        B.scan("files")

    def _c_unkeep_then_delete_keeps_server_copy(self):
        A = self.lab["A"]
        sv = self.f["S"] / ".stversions"
        # (step a's edits already archived the older a.txt versions there: the un-keep must not add anything)
        before = tree(sv) if sv.exists() else []
        self.keep("A", "files", ["Alpha Docs"], add=False)
        A.scan("files", "Alpha Docs")
        info = A.file_info("files", "Alpha Docs/a.txt")
        self.assertTrue(info["local"]["ignored"], info["local"])
        shutil.rmtree(self.f["A"] / "Alpha Docs")
        A.scan("files")
        time.sleep(4)
        self.assertEqual(read(self.f["S"] / "Alpha Docs" / "a.txt"), "alpha v3 from A\n")
        self.assertEqual(read(self.f["S"] / "Alpha Docs" / "old.txt"), "old\n")
        self.assertEqual(tree(sv) if sv.exists() else [], before)
        self.assertFalse(self.lab["S"].file_info("files", "Alpha Docs/a.txt")["global"]["deleted"])
        # c2: delete first, scan afterwards - the .stkeep on disk is what the next scan reads
        self.keep("A", "files", ["Zeta"], add=False)
        shutil.rmtree(self.f["A"] / "Zeta")
        A.scan("files")
        time.sleep(4)
        self.assertEqual(read(self.f["S"] / "Zeta" / "z.txt"), "z\n")
        self.assertEqual(tree(sv) if sv.exists() else [], before)

    def _d_rekeep_downloads_again(self):
        A = self.lab["A"]
        self.keep("A", "files", ["Alpha Docs"])
        A.st.ignores("files")                         # a GET of the ignores in between must not hide the change
        A.scan("files", "Alpha Docs")
        self.assertTrue(wait_until(lambda: read(self.f["A"] / "Alpha Docs" / "a.txt") == "alpha v3 from A\n", 30))
        self.assertEqual(read(self.f["A"] / "Alpha Docs" / "old.txt"), "old\n")

    def _e_identical_and_different_files(self):
        S, B = self.lab["S"], self.lab["B"]
        w(self.f["S"] / "Gamma" / "g.txt", "same content\n")
        w(self.f["S"] / "Gamma" / "h.txt", "server version\n")
        S.scan("files", "Gamma")
        time.sleep(2)
        w(self.f["B"] / "Gamma" / "g.txt", "same content\n")
        old = time.time() - 3600
        os.utime(self.f["B"] / "Gamma" / "g.txt", (old, old))
        w(self.f["B"] / "Gamma" / "h.txt", "B's different version\n")
        self.keep("B", "files", ["Gamma"])
        B.scan("files")
        self.sync(("B", "files"), ("S", "files"))

        def conflict_everywhere():
            S.scan("files", "Gamma")
            B.scan("files", "Gamma")
            return all([n for n in os.listdir(self.f[side] / "Gamma") if n.startswith("h.sync-conflict")]
                       for side in ("S", "B"))
        self.assertTrue(wait_until(conflict_everywhere, 45, 1.0),
                        (os.listdir(self.f["S"] / "Gamma"), os.listdir(self.f["B"] / "Gamma")))
        self.sync(("S", "files"))
        for side in ("S", "B"):
            names = os.listdir(self.f[side] / "Gamma")
            self.assertFalse([n for n in names if n.startswith("g.sync-conflict")], (side, names))
            self.assertEqual(read(self.f[side] / "Gamma" / "g.txt"), "same content\n")
            texts = sorted(read(self.f[side] / "Gamma" / n) for n in names if n.startswith("h"))
            self.assertEqual(texts, sorted(["server version\n", "B's different version\n"]), (side, names))

    def _f_new_local_entry_after_keep(self):
        A = self.lab["A"]
        w(self.f["A"] / "Delta" / "d.txt", "d\n")
        A.scan("files")
        time.sleep(3)
        self.assertFalse((self.f["S"] / "Delta").exists(), "not kept yet: must not upload")
        self.keep("A", "files", ["Delta"])
        A.scan("files", "Delta")
        self.assertTrue(wait_until(lambda: read(self.f["S"] / "Delta" / "d.txt") == "d\n", 30))

    def _j_trashcan_versions(self):
        S, A = self.lab["S"], self.lab["A"]
        (self.f["A"] / "Delta" / "d.txt").unlink()
        w(self.f["A"] / "Vault" / "n.md", "# n v2\n")
        A.scan("files")
        self.assertTrue(wait_until(lambda: not (self.f["S"] / "Delta" / "d.txt").exists()
                                   and read(self.f["S"] / "Vault" / "n.md") == "# n v2\n", 30))
        sv = self.f["S"] / ".stversions"
        self.assertTrue(wait_until(lambda: (sv / "Delta" / "d.txt").exists() and (sv / "Vault" / "n.md").exists(), 10),
                        tree(sv) if sv.exists() else "no .stversions")
        self.assertEqual(read(sv / "Delta" / "d.txt"), "d\n")
        self.assertEqual(read(sv / "Vault" / "n.md"), "# n\n")
        self.assertLess(abs(time.time() - (sv / "Delta" / "d.txt").stat().st_mtime), 120,
                        "trashcan sets the mtime to the time of the archive (the 30-day clock)")
        v = S.st.versions("files")
        self.assertIn("Delta/d.txt", v)
        self.assertIn("Vault/n.md", v)
        self.assertEqual(v["Delta/d.txt"][0]["size"], (sv / "Delta" / "d.txt").stat().st_size)

    def _k_sequence_handshake(self):
        # The server has INDEXED the PC's change once its completion "sequence" for that PC reaches the PC's own
        # /rest/db/status "sequence"; it HAS the data only once, after that, its own need list holds nothing under the
        # path any more (a first run of this scenario renamed Theta on the server between the two moments and the
        # server's puller re-created "Theta" for t2.txt). /api/cloud/insync therefore checks both, in that order.
        S, A = self.lab["S"], self.lab["A"]
        w(self.f["A"] / "Theta" / "t2.txt", "t2\n")
        A.scan("files", "Theta")
        seq = int(A.status("files")["sequence"])
        self.assertTrue(wait_until(lambda: int(S.st.completion("files", A.device_id).get("sequence") or 0) >= seq, 30))
        self.assertEqual(int(S.st.completion("files", A.device_id)["sequence"]), seq)

        def need_under_theta():
            need = S.st.need("files", page=1, perpage=1000) or {}
            names = [str(x.get("name") or "").replace("\\", "/") for k in ("progress", "queued", "rest")
                     for x in (need.get(k) or [])]
            return [n for n in names if n == "Theta" or n.startswith("Theta/")]
        self.assertTrue(wait_until(lambda: not need_under_theta() and read(self.f["S"] / "Theta" / "t2.txt") == "t2\n",
                                   30), need_under_theta())
        self.sync()

    def _n_server_rename_of_kept_entry(self):
        S = self.lab["S"]
        self.assertTrue((self.f["A"] / "Theta" / "t.txt").exists())
        self.assertEqual(sorted(os.listdir(self.f["S"] / "Theta")), ["t.txt", "t2.txt"])
        os.rename(self.f["S"] / "Theta", self.f["S"] / "Theta renamed")
        S.scan("files")
        A = self.lab["A"]
        ok = wait_until(lambda: not (self.f["A"] / "Theta").exists(), 30)
        diag = None
        if not ok:
            diag = {"A_tree": tree(self.f["A"] / "Theta"), "S_top": sorted(os.listdir(self.f["S"])),
                    "A_status": {k: A.status("files").get(k) for k in ("state", "needFiles", "needDeletes",
                                                                       "pullErrors", "error")},
                    "A_errors": A.st.folder_errors("files"),
                    "S_info": S.file_info("files", "Theta"), "A_info": A.file_info("files", "Theta/t.txt")}
        self.assertTrue(ok, f"the old name is deleted on the PC that kept it: {diag}")
        time.sleep(3)
        self.assertFalse((self.f["A"] / "Theta renamed").exists(), "the new name is cloud-only there")
        self.keep("A", "files", ["Theta renamed"])
        self.lab["A"].scan("files", "Theta renamed")
        self.assertTrue(wait_until(lambda: (self.f["A"] / "Theta renamed" / "t2.txt").exists(), 30))

    def _o_missing_stkeep_stops_folder(self):
        B = self.lab["B"]
        k = self.f["B"] / ".stkeep"
        data = k.read_bytes()
        k.unlink()
        try:
            B.scan("files")
        except Exception:
            pass
        self.assertTrue(wait_until(lambda: B.status("files").get("state") == "error", 20), B.status("files"))
        k.write_bytes(data)
        try:
            B.scan("files")
        except Exception:
            pass
        self.assertTrue(wait_until(lambda: B.status("files").get("state") == "idle", 30), B.status("files"))
        self.assertTrue((self.f["B"] / "Gamma" / "g.txt").exists(), "nothing was lost while the folder stopped")


if __name__ == "__main__":
    unittest.main()
