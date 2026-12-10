"""U12: the v2 ignore templates and the keep list helpers in hub\\ignore.py (H12.2). The behaviour inside the real
Syncthing binary is proven in u12_st_keep_real.py; this file checks the bytes, the layout rules and the hub-side
helpers (escaping, parsing, the PC variant's .stkeep-first migration, always-kept names)."""
from __future__ import annotations

import os
import unittest
from pathlib import Path

import u12_support as S
from hub import ignore as I

S.quiet()
KINDS = ("apps", "single", "files")


class Templates(unittest.TestCase):
    def test_bytes(self):
        for name in list(I.TEMPLATE_FILES.values()) + [I.SHARED_TEMPLATE]:
            with self.subTest(name=name):
                b = (I.TEMPLATES / name).read_bytes()
                self.assertFalse(b.startswith(b"\xef\xbb\xbf"), "no BOM")
                self.assertNotIn(b"\r", b, "LF line ends (Syncthing reads both; the hub serves exact bytes)")
                b.decode("ascii")
                self.assertTrue(b.endswith(b"\n"))

    def test_v1_marker_line(self):
        """join.ps1 (v1, line ~1450) treats a .stignore as the hub's own only when it matches
        '//\\s*Server Hub - MANDATORY'; any other file is "foreign" and its extra lines are MOVED into the shared,
        synced .stglobalignore - for the PC variant that would put "/*" there and stop sync on every device. So the
        v2 templates keep that exact v1 marker phrase on line 1 (all three, the files template too)."""
        import re
        for kind in KINDS:
            for part in ("server", "pc") if kind != "single" else ("server",):
                with self.subTest(kind=kind, part=part):
                    first = I.read_template(kind, part).decode("ascii").split("\n", 1)[0]
                    self.assertRegex(first, re.compile(r"//\s*Server Hub - MANDATORY", re.I))

    def test_parts(self):
        for kind in KINDS:
            with self.subTest(kind=kind):
                server = I.read_template(kind, "server")
                self.assertEqual(server, I.read_template(kind, "local"))       # the v1 name still works
                self.assertTrue(server.endswith(b"#include .stglobalignore\n"))
                self.assertNotIn(I.KEEP_MARKER.encode(), server)
                pc = I.read_template(kind, "pc")
                self.assertTrue(pc.startswith(server))
                if kind == "single":
                    self.assertEqual(pc, server)                                  # one whole app: no keep section
                    self.assertFalse(I.has_keep_section(kind))
                    continue
                self.assertTrue(I.has_keep_section(kind))
                keep = pc[len(server):].decode("ascii").splitlines()
                rules = [x for x in keep if x and not x.startswith("//")]
                self.assertEqual(rules[-2:], ["#include .stkeep", "/*"])           # the final line is "/*"
                self.assertTrue(all(x.startswith("!/") for x in rules[:-2]), rules)
                self.assertIn("!/.stglobalignore", rules)                          # the shared rules reach every PC
        with self.assertRaises(KeyError):
            I.read_template("rt", "pc")
        with self.assertRaises(KeyError):
            I.read_template("apps", "client")

    def test_mandatory_rules(self):
        for kind in KINDS:
            with self.subTest(kind=kind):
                lines = [x for x in I.read_template(kind, "server").decode("ascii").splitlines()
                         if x and not x.startswith("//")]
                # never synced, before anything else
                self.assertEqual(lines[:3], ["/.stkeep", "(?d).obsidian/workspace*.json", "(?d).obsidian/cache"])
                # no "!" line in the mandatory part: it would pull files out of cloud-only entries on a PC
                self.assertFalse([x for x in lines if x.lstrip("(?d)(?i)").startswith("!")], lines)
        m = I.mandatory_matcher("files")
        for rel in (".stkeep", "Notes/.obsidian/workspace.json", "Notes/.obsidian/workspace-mobile.json",
                    "a/b/.obsidian/cache", "a/b/.obsidian/cache/x", "x.hubpart", "x.hubtmp"):
            with self.subTest(rel=rel):
                self.assertTrue(m.match(rel).ignored)
        for rel in ("Notes/.obsidian/app.json", "Notes/.obsidian/plugins/x/main.js", "sub/.stkeep2", "Notes/n.md"):
            with self.subTest(rel=rel):
                self.assertFalse(m.match(rel).ignored)
        self.assertFalse(m.match("Sub/.stkeep").ignored)                   # only the top-level one is the keep list

    def test_env_rules_exhaustive(self):
        """'.env.<anything>' is ignored except .env.example and .env.sample - spelled out without "!" lines."""
        for kind in ("apps", "single"):
            m = I.mandatory_matcher(kind)
            ignored = [".env", ".env.", ".env.local", ".env.e", ".env.ex", ".env.exa", ".env.examp", ".env.exampl",
                       ".env.examples", ".env.example.bak", ".env.example2", ".env.s", ".env.sam", ".env.sampl",
                       ".env.samples", ".env.sample.old", ".env.production", ".env.x", ".env.E", ".ENV.LOCAL",
                       "app/.env", "app/sub/.env.dev", ".env.a", ".env.z", ".env.ef", ".env.sz"]
            for rel in ignored:
                with self.subTest(kind=kind, rel=rel):
                    self.assertTrue(m.match(rel).ignored)
            for rel in (".env.example", ".env.sample", "app/.env.example", "app/.env.sample", ".ENV.EXAMPLE",
                        "envelope.txt", ".envrc_notes.md"):
                with self.subTest(kind=kind, rel=rel):
                    self.assertFalse(m.match(rel).ignored, rel)

    def test_always_kept(self):
        self.assertEqual(I.always_kept("apps"), [".stglobalignore", "SERVER-APPS.md", "CLAUDE.md"])
        self.assertEqual(I.always_kept("files"), [".stglobalignore", ".server"])
        self.assertEqual(I.always_kept("single"), [])

    def test_shared_template(self):
        t = I.read_template("apps", "shared").decode("ascii")
        self.assertIn("Home Cloud", t)
        self.assertFalse([x for x in t.splitlines() if x.strip() and not x.startswith("//")])   # comments only


class KeepNames(unittest.TestCase):
    NAMES = ["Docs", "Photos [2024]", "My {set}", "a,b", "Bang!", "x*y?" if os.name != "nt" else "plain",
             "Bericht € 1", "with  two spaces", ".hidden", "~$lock", "#notacomment", "(d) paren",
             "trailing.dot.", "COM1-ok", "Unicode éè",
             # review 2026-12-10: v1 synced these; they must stay keepable (written as "[ ]" classes)
             " leading space", "  two leading", "nbsp at the end ", " nbsp first"]

    def test_valid(self):
        for n in self.NAMES:
            with self.subTest(n=n):
                self.assertTrue(I.valid_keep_name(n))
        for bad in ("", ".", "..", "a/b", "a\\b", "x ", " ", " ", "   ", "\tx", ".stkeep", ".STFOLDER",
                    ".stignore", ".stversions", ".stglobalignore", "a:b", "a|b", "a\x01b", "x" * 256, None, 5,
                    ["x"]):
            with self.subTest(bad=bad):
                self.assertFalse(I.valid_keep_name(bad))

    def test_escape_round_trip(self):
        self.assertEqual(I.keep_line("Photos [2024]"), "!/Photos |[2024|]")
        self.assertEqual(I.keep_line("My {set}"), "!/My |{set|}")
        self.assertEqual(I.keep_line("a,b"), "!/a|,b")
        self.assertEqual(I.keep_line("Bang!"), "!/Bang|!")
        self.assertEqual(I.keep_line("Docs"), "!/Docs")
        self.assertEqual(I.keep_line(" lead"), "!/[ ]lead")
        self.assertEqual(I.keep_line("x "), "!/x[ ]")
        self.assertEqual(I.keep_line("  a b [c] "), "!/[ ][ ]a b |[c|][ ]")
        self.assertEqual(I.keep_line(" lead").strip(), I.keep_line(" lead"))         # nothing for Syncthing to trim
        self.assertEqual(I.keep_line("x ").strip(), I.keep_line("x "))
        for n in self.NAMES:
            with self.subTest(n=n):
                self.assertEqual(I.unescape_name(I.escape_name(n)), n)
        with self.assertRaises(ValueError):
            I.keep_line("a/b")
        data = I.render_keep(self.NAMES + ["DOCS"], other_lines=["// my note", "#include other"])
        data.decode("utf-8")
        self.assertNotIn(b"\r", data)
        names, other = I.parse_keep(data.decode("utf-8"))
        self.assertEqual(names, self.NAMES)                                # order kept, DOCS = Docs on Windows
        self.assertEqual(other[-2:], ["// my note", "#include other"])
        # parse ignores junk and invalid names but keeps the lines
        names, other = I.parse_keep("!/ok\n!/a|/b\n/*\n!/\n\n   !/spaced  \n")
        self.assertEqual(names, ["ok", "spaced"])
        self.assertIn("/*", other)

    def test_write_keep(self):
        d = S.fresh_dir("keepw")
        try:
            self.assertIsNone(I.read_keep(d))
            self.assertTrue(I.write_keep(d, ["B", "A [1]"]))
            self.assertEqual(I.read_keep(d), ["B", "A [1]"])
            self.assertFalse(I.write_keep(d, ["B", "A [1]"]))               # unchanged: not rewritten
            (d / ".stkeep").write_bytes(b"\xef\xbb\xbf// owner note\n!/B\n")
            self.assertTrue(I.write_keep(d, ["B", "C"]))
            text = (d / ".stkeep").read_bytes().decode("utf-8")
            self.assertIn("// owner note", text)
            self.assertFalse(text.startswith("﻿"))
        finally:
            S.remove_dir(d)


class PcVariant(unittest.TestCase):
    def setUp(self):
        self.d = S.fresh_dir("pcvariant")

    def tearDown(self):
        S.remove_dir(self.d)

    def test_migration_keeps_what_is_there(self):
        f = self.d / "Cloud"
        for rel in ("Docs/a.txt", "Photos [2024]/p.jpg", "loose.txt", "data/x", "Thumbs.db", "x.hubpart",
                    ".stfolder/", "~syncthing~a.tmp"):
            p = f / rel
            if rel.endswith("/"):
                p.mkdir(parents=True, exist_ok=True)
            else:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"x")
        order = []

        def w(p, data):
            order.append(Path(p).name)
            from hub.state import write_bytes_atomic
            write_bytes_atomic(p, data)
        out = I.write_folder_ignores(f, "files", write_bytes=w, variant="pc")
        self.assertEqual(out, {"stignore": True, "stglobalignore": True, "stkeep": True})
        self.assertLess(order.index(".stkeep"), order.index(".stignore"))      # include target exists first
        self.assertEqual(I.read_keep(f), ["data", "Docs", "loose.txt", "Photos [2024]"])
        self.assertEqual((f / ".stignore").read_bytes(), I.read_template("files", "pc"))
        # Syncthing's view through the include chain: kept entries sync, the rest is cloud-only on this PC
        m = I.Matcher(f / ".stignore")
        for rel in ("Docs/a.txt", "Photos [2024]/p.jpg", "loose.txt", ".stglobalignore", ".server/claim.json"):
            with self.subTest(kept=rel):
                self.assertFalse(m.match(rel).ignored, rel)
        for rel in ("NewFromServer", "NewFromServer/x.txt", "Photos 2024/p.jpg", ".stkeep",
                    "Docs/.obsidian/workspace.json", "Docs/x.hubpart"):
            with self.subTest(ignored=rel):
                self.assertTrue(m.match(rel).ignored, rel)
        # a second run never rewrites the keep list (the agent owns it from now on)
        I.write_keep(f, ["Docs"])
        out = I.write_folder_ignores(f, "files", variant="pc")
        self.assertEqual(out, {"stignore": False, "stglobalignore": False, "stkeep": False})
        self.assertEqual(I.read_keep(f), ["Docs"])
        self.assertTrue(I.Matcher(f / ".stignore").match("loose.txt").ignored)

    def test_apps_pc_and_server(self):
        a = self.d / "Apps"
        (a / "myapp").mkdir(parents=True)
        (a / "myapp" / "main.py").write_bytes(b"x")
        I.write_folder_ignores(a, "apps", variant="pc")
        self.assertEqual(I.read_keep(a), ["myapp"])
        m = I.Matcher(a / ".stignore")
        for rel in ("myapp/main.py", "SERVER-APPS.md", "CLAUDE.md"):
            self.assertFalse(m.match(rel).ignored, rel)
        for rel in ("myapp/data/config.json", "_server/x.md", "other/x.py", "myapp/.env"):
            self.assertTrue(m.match(rel).ignored, rel)
        # the server variant has no keep part and no .stkeep
        s = self.d / "ServerApps"
        out = I.write_folder_ignores(s, "apps")
        self.assertNotIn("stkeep", out)
        self.assertFalse((s / ".stkeep").exists())
        m = I.Matcher(s / ".stignore")
        self.assertFalse(m.match("_server/x.md").ignored)
        self.assertFalse(m.match("other/x.py").ignored)
        self.assertTrue(m.match("other/data/x").ignored)
        with self.assertRaises(ValueError):
            I.write_folder_ignores(s, "apps", variant="laptop")

    def test_missing_include_is_an_error(self):
        f = self.d / "NoKeep"
        f.mkdir()
        (f / ".stglobalignore").write_bytes(I.read_template("files", "shared"))
        (f / ".stignore").write_bytes(I.read_template("files", "pc"))
        with self.assertRaises(I.IgnoreError):                 # as Syncthing: the folder would stop
            I.Matcher(f / ".stignore")

    def test_keep_candidates(self):
        f = self.d / "Cand"
        for rel in ("b.txt", "A", ".stfolder", ".stignore", ".stkeep", ".stversions", "node_modules", "x.tmp",
                    "~syncthing~x.tmp", "desktop.ini"):
            p = f / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            if "." in rel and rel not in (".stfolder", ".stversions"):
                p.write_bytes(b"x")
            else:
                p.mkdir(exist_ok=True)
        self.assertEqual(I.keep_candidates(f, "files"), ["A", "b.txt"])


if __name__ == "__main__":
    unittest.main()
