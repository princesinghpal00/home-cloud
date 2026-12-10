"""U4: ignore templates (byte-exact, spec 3.3) and the Syncthing-compatible Matcher."""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
import unittest
from pathlib import Path

from u4_support import CODE_ROOT, fresh_dir, remove_dir

from hub import ignore
from hub.ignore import IgnoreError, Matcher, read_template, write_folder_ignores

SPEC = Path(r"C:\Users\princ\ServerBuild\_spec\spec.md")
# v2 (unit U12, addendum v2 H12.2): the templates gained the never-synced lines (/.stkeep, Obsidian per-machine files),
# spelled-out .env rules (no "!" line) and, for apps/files, the PC keep section. Pinned again; spec 3.3's rules are
# still checked one by one in test_matches_spec.
TEMPLATE_SHA256 = {
    "stglobalignore.txt": "A770AE5678053B3CA4498AFB00E09034C5A1B2227B72B0575C3A94E1F672563E",
    "stignore-apps.txt": "09B61AD245FAE5CE090F0C55796DB55E53CABDC34EEDEC39FDAABE5BAA706C97",
    "stignore-files.txt": "154EE46D2346188C2306B435D81889ECFED1F27E59F09FAAA876AF1263E09D98",
    "stignore-single.txt": "6221B23E935EFD1DC5677C999B74838997F194909B99C2803E9B4ECE1D4B091A",
}
# v2 replaced these three with spelled-out ".env.<x>" rules that ignore the same names (test_env_example_first here,
# u12_ignore.py for the full check): ".env.*" minus .env.example / .env.sample, without a "!" line.
V2_REPLACED = {"!.env.example", "!.env.sample", ".env.*"}


def spec_templates(spec_text: str) -> dict:
    """Rebuild the four templates from spec.md section 3.3 (the code blocks and the stignore-files list)."""
    lines = spec_text.split("\n")

    def block_after(marker):
        i = next(k for k, l in enumerate(lines) if marker in l)
        j = next(k for k in range(i + 1, len(lines)) if lines[k].startswith("```"))
        k = next(k for k in range(j + 1, len(lines)) if lines[k].startswith("```"))
        return [l.rstrip("\r") for l in lines[j + 1:k]]

    apps = block_after("**`templates/stignore-apps.txt`**")
    shared = block_after("**`templates/stglobalignore.txt`**")
    single = [("/.runtime" if l == "/*/.runtime" else "/logs" if l == "/*/logs" else l) for l in apps]
    files_line = next(l for l in lines if l.startswith("- **`templates/stignore-files.txt`**"))
    pats = re.findall(r"`([^`]+)`", files_line.split('(folder "files"):', 1)[1].split("then", 1)[0])
    inc = re.findall(r"then `([^`]+)`", files_line)[0]
    out = {}
    for name, content in (("stignore-apps.txt", apps), ("stignore-single.txt", single),
                          ("stignore-files.txt", pats + [inc]), ("stglobalignore.txt", shared)):
        out[name] = ("\n".join(content) + "\n").encode("utf-8")
    return out


class TemplateBytes(unittest.TestCase):
    def test_encoding_and_line_endings(self):
        for name in TEMPLATE_SHA256:
            data = (CODE_ROOT / "templates" / name).read_bytes()
            self.assertFalse(data.startswith(b"\xef\xbb\xbf"), f"{name} has a BOM")
            self.assertNotIn(b"\r", data, f"{name} has CR characters")
            self.assertTrue(data.endswith(b"\n"), f"{name} must end with a newline")
            self.assertFalse(data.endswith(b"\n\n"), f"{name} ends with an empty line")
            data.decode("ascii")

    def test_pinned_hashes(self):
        for name, want in TEMPLATE_SHA256.items():
            got = hashlib.sha256((CODE_ROOT / "templates" / name).read_bytes()).hexdigest().upper()
            self.assertEqual(got, want, f"{name} changed; it must stay byte-exact to spec 3.3")

    @unittest.skipUnless(SPEC.is_file(), "spec.md not present")
    def test_matches_spec(self):
        """v2: every spec 3.3 rule is still in the server part of its template, in the same order (except the two
        "!" lines v2 replaced); v2 only adds rules. The shared file keeps its comment-only content."""
        want = spec_templates(SPEC.read_text(encoding="utf-8"))
        for name, data in want.items():
            if name == "stglobalignore.txt":
                got = [x for x in (CODE_ROOT / "templates" / name).read_text("ascii").splitlines()
                       if x.strip() and not x.startswith("//")]
                self.assertEqual(got, [], name)
                continue
            kind = {"stignore-apps.txt": "apps", "stignore-single.txt": "single", "stignore-files.txt": "files"}[name]
            have = read_template(kind, "server").decode("ascii").splitlines()
            rules = [x for x in data.decode().splitlines() if x.strip() and not x.startswith("//")
                     and x not in V2_REPLACED]
            pos = -1
            for r in rules:
                self.assertIn(r, have, f"{name}: spec rule {r!r} is missing")
                i = have.index(r)
                self.assertGreater(i, pos, f"{name}: spec rule {r!r} is out of order")
                pos = i

    def test_files_template_content(self):
        lines = read_template("files", "local").decode().splitlines()
        self.assertEqual(lines[-1], "#include .stglobalignore")
        rules = [x for x in lines if x and not x.startswith("//")]
        self.assertEqual(rules[:3], ["/.stkeep", "(?d).obsidian/workspace*.json", "(?d).obsidian/cache"])
        self.assertEqual(rules[3:5], ["(?d)~$*", "(?d)*.tmp"])

    def test_single_differs_only_in_two_lines(self):
        a = read_template("apps", "local").decode().splitlines()
        s = read_template("single", "local").decode().splitlines()
        self.assertEqual(len(a), len(s))
        diff = [(x, y) for x, y in zip(a, s) if x != y]
        self.assertEqual(diff, [("/*/.runtime", "/.runtime"), ("/*/logs", "/logs")])

    def test_every_template_line_parses(self):
        d = fresh_dir("ign-parse")
        try:
            for kind in ("apps", "single", "files"):
                f = d / kind
                write_folder_ignores(f, kind)
                m = Matcher(f / ".stignore")
                self.assertGreater(len(m.patterns), 10)
                self.assertEqual(len(m.files), 2)          # .stignore + .stglobalignore
        finally:
            remove_dir(d)


class AppsMatcher(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = fresh_dir("ign-apps")
        write_folder_ignores(cls.dir, "apps")
        (cls.dir / ".stglobalignore").write_bytes(read_template("apps", "shared") + b"*.bak\n/Scratch\n")
        cls.m = Matcher(cls.dir / ".stignore")

    @classmethod
    def tearDownClass(cls):
        remove_dir(cls.dir)

    def ign(self, rel):
        return self.m.match(rel)

    def test_data_any_depth(self):
        for rel in ("Reverse Trading/data", "Reverse Trading/data/config.json", "A/b/c/data",
                    "A/b/c/data/x/y.json", "data/state.json", "A/B/DATA/x"):
            r = self.ign(rel)
            self.assertTrue(r.ignored, rel)
            self.assertFalse(r.deletable, rel)
            self.assertEqual(r.pattern, "data", rel)
        for rel in ("Reverse Trading/database.py", "A/app/data.py", "A/mydata/x", "A/data2"):
            self.assertFalse(self.ign(rel).ignored, rel)

    def test_env_example_first(self):
        self.assertFalse(self.ign("App/.env.example").ignored)
        self.assertFalse(self.ign(".env.sample").ignored)
        self.assertTrue(self.ign("App/.env").ignored)
        self.assertTrue(self.ign("App/.env.local").ignored)
        self.assertTrue(self.ign("App/.ENV").ignored)                 # case-insensitive on Windows
        # v2: no "!" line any more (a "!" line would pull .env.example out of cloud-only entries on a PC), so the
        # "data" rule now covers data/.env.example too - safer than v1, where Syncthing itself synced it.
        self.assertTrue(self.ign("App/data/.env.example").ignored)

    def test_runtime_and_logs_only_at_app_level(self):
        self.assertTrue(self.ign("Reverse Trading/.runtime/x.json").ignored)
        self.assertTrue(self.ign("Reverse Trading/logs/today.txt").ignored)
        self.assertEqual(self.ign("Reverse Trading/logs/today.txt").pattern, "/*/logs")
        self.assertFalse(self.ign("Reverse Trading/app/logs/readme.md").ignored)
        self.assertFalse(self.ign("Reverse Trading/app/.runtime").ignored)
        self.assertFalse(self.ign("logs/x.txt").ignored)                # depth 0 is not /*/logs
        r = self.ign("Reverse Trading/app/logs/run.log")                 # nested logs: only *.log, deletable
        self.assertTrue(r.ignored and r.deletable)

    def test_secrets_and_vcs(self):
        for rel in ("App/key.pem", "App/sub/id_rsa", "App/id_ed25519.pub", "App/secrets/x", "App/token.json",
                    "App/hanko.json", "App/.git/config", "App/.git", ".claude/settings.local.json",
                    "App/.claude/settings.local.json", "App/.claude/worktrees/w1/file.py"):
            r = self.ign(rel)
            self.assertTrue(r.ignored, rel)
            self.assertFalse(r.deletable, rel)
        self.assertFalse(self.ign("App/.claude/settings.json").ignored)
        self.assertFalse(self.ign("App/app/token_utils.py").ignored)

    def test_deletable(self):
        for rel in ("App/__pycache__/m.cpython-312.pyc", "App/node_modules/x/index.js", "App/.venv/Scripts/python.exe",
                    "App/x.pyc", "App/a.log", "App/~$report.docx", "App/Thumbs.db", "App/shortcut.lnk",
                    "App/f.hubtmp", "App/f.hubpart", "App/.pytest_cache/v"):
            r = self.ign(rel)
            self.assertTrue(r.ignored and r.deletable, rel)
        self.assertEqual(self.ign("App/__pycache__/m.pyc").pattern, "(?d)__pycache__")

    def test_include_global(self):
        self.assertTrue(self.ign("App/old.bak").ignored)
        self.assertTrue(self.ign("Scratch/x").ignored)
        self.assertFalse(self.ign("App/Scratch/x").ignored)

    def test_internal(self):
        for rel in (".stfolder", ".stignore", ".stversions/App/x~20250101-000000.py", "App/~syncthing~f.py.tmp",
                    "App/.syncthing.f.py.tmp"):
            self.assertTrue(self.ign(rel).ignored, rel)
            self.assertEqual(self.ign(rel).pattern, "(internal)")
        self.assertFalse(self.ign("App/stfolder.txt").ignored)

    def test_backslashes_and_root(self):
        self.assertTrue(self.ign("Reverse Trading\\data\\config.json").ignored)
        self.assertFalse(self.ign("").ignored)
        self.assertFalse(self.ign("App/app/main.py").ignored)
        self.assertFalse(self.ign("App/README.md").ignored)


class SingleAndFiles(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = fresh_dir("ign-sf")
        write_folder_ignores(cls.dir / "rt", "single")
        write_folder_ignores(cls.dir / "files", "files")
        cls.single = Matcher(cls.dir / "rt" / ".stignore")
        cls.files = Matcher(cls.dir / "files" / ".stignore")

    @classmethod
    def tearDownClass(cls):
        remove_dir(cls.dir)

    def test_single(self):
        self.assertTrue(self.single.match("logs/x.txt").ignored)
        self.assertTrue(self.single.match(".runtime/state").ignored)
        self.assertFalse(self.single.match("app/logs/readme.md").ignored)
        self.assertTrue(self.single.match("data/config.json").ignored)
        self.assertTrue(self.single.match("app/data/x").ignored)

    def test_files(self):
        self.assertTrue(self.files.match("Docs/Thumbs.db").deletable)
        self.assertTrue(self.files.match("Projects/p/.git/HEAD").ignored)
        self.assertFalse(self.files.match("Projects/p/.git/HEAD").deletable)
        self.assertFalse(self.files.match("Docs/.env").ignored)          # owner's own cloud: secrets do sync
        self.assertFalse(self.files.match("Docs/data/x.csv").ignored)
        self.assertTrue(self.files.match("Docs/~$letter.docx").deletable)


class Syntax(unittest.TestCase):
    def m(self, text, **kw):
        return Matcher.from_text(text, **kw)

    def test_prefix_order(self):
        for line in ("!(?d)foo", "(?d)!foo"):
            r = self.m(line + "\nfoo\n").match("foo")
            self.assertFalse(r.ignored, line)
        for line in ("(?d)(?i)Foo", "(?i)(?d)Foo"):
            r = self.m(line, case_sensitive=True).match("x/FOO")
            self.assertTrue(r.ignored and r.deletable, line)

    def test_case(self):
        self.assertFalse(self.m("Foo", case_sensitive=True).match("foo").ignored)
        self.assertTrue(self.m("Foo", case_sensitive=False).match("foo").ignored)

    def test_globs(self):
        m = self.m("{a,b}.txt\n[xy].md\n?.ini\n/root*.cfg\n**/deep/x\nbuild/\n")
        self.assertTrue(m.match("a.txt").ignored and m.match("q/b.txt").ignored)
        self.assertFalse(m.match("c.txt").ignored)
        self.assertTrue(m.match("x.md").ignored and not m.match("z.md").ignored)
        self.assertTrue(m.match("k.ini").ignored and not m.match("kk.ini").ignored)
        self.assertTrue(m.match("root1.cfg").ignored and not m.match("sub/root1.cfg").ignored)
        self.assertTrue(m.match("deep/x").ignored and m.match("a/b/deep/x").ignored)
        self.assertTrue(m.match("build/out.o").ignored)
        self.assertFalse(m.match("build").ignored)                      # trailing "/": contents only
        self.assertFalse(m.match("a*b").ignored)

    def test_star_does_not_cross_slash(self):
        m = self.m("/a/*.py\n")
        self.assertTrue(m.match("a/x.py").ignored)
        self.assertTrue(m.match("a/x.py/inner").ignored)                # "p/**" form
        self.assertFalse(m.match("a/b/x.py").ignored)

    @unittest.skipUnless(os.name == "nt", "Windows escape character")
    def test_escape_pipe(self):
        m = self.m("a|*b\n")
        self.assertTrue(m.match("a*b").ignored)
        self.assertFalse(m.match("aXb").ignored)

    def test_comments_and_blank(self):
        m = self.m("// comment\n\n   \nfoo\n")
        self.assertEqual(len(m.patterns), 4)                            # foo, **/foo, foo/**, **/foo/**

    def test_include_errors(self):
        d = fresh_dir("ign-inc")
        try:
            (d / ".stignore").write_text("#include missing.txt\n", encoding="utf-8")
            with self.assertRaises(IgnoreError):
                Matcher(d / ".stignore")
            (d / ".stignore").write_text("#include a.txt\n#include a.txt\n", encoding="utf-8")
            (d / "a.txt").write_text("x\n", encoding="utf-8")
            with self.assertRaises(IgnoreError):
                Matcher(d / ".stignore")
            with self.assertRaises(IgnoreError):
                Matcher.from_text("#include a.txt\n")                   # no base folder
            with self.assertRaises(IgnoreError):
                Matcher.from_text("!\n")
        finally:
            remove_dir(d)


class WalkAndWrite(unittest.TestCase):
    def setUp(self):
        self.d = fresh_dir("ign-walk")

    def tearDown(self):
        remove_dir(self.d)

    def test_walk_never_enters_data_or_junctions(self):
        root = self.d / "Apps"
        write_folder_ignores(root, "apps")
        files = {
            "Reverse Trading/app/main.py": "x", "Reverse Trading/data/config.json": "{}",
            "Reverse Trading/data/.env.example": "x", "Reverse Trading/.env.example": "x",
            "Reverse Trading/.env": "SECRET=1", "Tool/a/b/data/deep.json": "{}", "Tool/a/b/keep.txt": "k",
            "Tool/__pycache__/m.pyc": "c", "Tool/logs/x.txt": "l",
        }
        for rel, text in files.items():
            p = root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8")
        outside = self.d / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("s", encoding="utf-8")
        r = subprocess.run(["cmd", "/c", "mklink", "/J", str(root / "Tool" / "link"), str(outside)],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        m = Matcher(root / ".stignore")
        got = set(m.walk())
        self.assertEqual(got, {"Reverse Trading/app/main.py", "Reverse Trading/.env.example", "Tool/a/b/keep.txt",
                               ".stglobalignore"})
        dirs = {x for x in m.walk(include_dirs=True) if x.endswith("/")}
        self.assertNotIn("Tool/link/", dirs)
        self.assertNotIn("Reverse Trading/data/", dirs)
        os.rmdir(root / "Tool" / "link")                              # remove the junction itself, not the target
        self.assertTrue((outside / "secret.txt").exists())

    def test_write_folder_ignores(self):
        f = self.d / "Files"
        r = write_folder_ignores(f, "files")
        self.assertEqual(r, {"stignore": True, "stglobalignore": True})
        self.assertEqual((f / ".stignore").read_bytes(), read_template("files", "local"))
        (f / ".stglobalignore").write_bytes(b"// mine\n*.iso\n")
        (f / ".stignore").write_bytes(b"tampered\n")
        r = write_folder_ignores(f, "files")
        self.assertEqual(r, {"stignore": True, "stglobalignore": False})
        self.assertEqual((f / ".stglobalignore").read_bytes(), b"// mine\n*.iso\n")   # owner's extras kept
        self.assertEqual(write_folder_ignores(f, "files"), {"stignore": False, "stglobalignore": False})
        r = write_folder_ignores(self.d / "Apps", "apps", first_lines=["/Reverse Trading"])
        data = (self.d / "Apps" / ".stignore").read_bytes()
        self.assertTrue(data.startswith(b"/Reverse Trading\n// Server Hub"))
        self.assertTrue(Matcher(self.d / "Apps" / ".stignore").match("Reverse Trading/app/x.py").ignored)
        self.assertEqual(list(f.glob("*.hubtmp")), [])

    def test_unknown_template(self):
        with self.assertRaises(KeyError):
            read_template("nope", "local")
        self.assertTrue(ignore.TEMPLATES.is_dir())


if __name__ == "__main__":
    unittest.main()
