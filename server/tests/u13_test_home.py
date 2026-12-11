"""U13 the Home Cloud folder (v2 H12.6) and the join / leave parts of the PC side.

Re-point safety (agent -Once against the U13 fakes): an old "files" folder that holds only Syncthing markers moves to
%USERPROFILE%\\Home Cloud (pause -> markers -> new path -> resume -> client.json); a folder with the owner's files never
moves; a non-empty target is never used; a refused path change puts everything back. Plus the "Home Cloud Files"
Desktop shortcut.

join.ps1 (dot-sourced with -Library): the PC layout with .stkeep written FIRST (every entry present now, names the rules
ignore left out), the same bytes as the agent and U12, a v1 template without a keep section, an existing keep list left
alone, the built-in keep section = U12's bytes.

leave.ps1 (dot-sourced with -Library): only the shortcuts that point into this Home Cloud go (the app as the agent
installs it: %LOCALAPPDATA%\\Programs\\Home Cloud\\app); the app is asked to close only while it is hidden (a visible
window is never closed; the request is withdrawn; a running app without a presence file counts as open).
"""
import json
import os
import subprocess
import time
import unittest

import u10_common as c
import u13_support as s

ST = None
HUB = None
JOIN_PS1 = os.path.join(c.TEMPLATES, "join.ps1")
LEAVE_PS1 = os.path.join(c.TEMPLATES, "leave.ps1")


def setUpModule():
    global ST, HUB
    ST = s.CloudFakeSt().start()
    HUB = s.CloudFakeHub().start()


def tearDownModule():
    ST.stop()
    HUB.stop()


def lnk_target(base, path):
    rc, so, se = s.run_ps_text("$sh = New-Object -ComObject WScript.Shell\n"
                               "[Console]::Out.WriteLine($sh.CreateShortcut('%s').TargetPath)\n" % path.replace("'", "''"),
                               base, timeout=60)
    return so.strip()


def make_lnk(base, path, target):
    rc, so, se = s.run_ps_text("[void][IO.Directory]::CreateDirectory('%s')\n"
                               "$sh = New-Object -ComObject WScript.Shell\n$l = $sh.CreateShortcut('%s')\n"
                               "$l.TargetPath = '%s'\n$l.Save()\n" % (os.path.dirname(path), path, target), base, timeout=60)
    assert os.path.exists(path), se


class HomeBase(unittest.TestCase):
    def setUp(self):
        ST.reset()
        HUB.reset()

    def once(self, base, home):
        rc, out, so, se = s.run_once(home, base)
        self.assertEqual(rc, 0, "stdout=%s stderr=%s" % (so[-3000:], se[-3000:]))
        self.assertEqual(se.strip(), "", se[-3000:])
        return out

    def old_home(self, prefix):
        base, home, cfg, p = s.make_home(prefix, files_in_base="Cloud Files")
        return base, home, cfg, p["files"], os.path.join(s.profile(base), "Home Cloud")


class TestRepoint(HomeBase):
    def test_marker_only_folder_moves_to_home_cloud(self):
        base, home, cfg, old, target = self.old_home("repoint")
        s.write_v1_layout(old, "files")
        ST.add_folder("files", old)
        out = self.once(base, home)
        for n in (".stfolder", ".stignore", ".stglobalignore", ".stkeep"):
            self.assertTrue(os.path.exists(os.path.join(target, n)), n)
            self.assertFalse(os.path.exists(os.path.join(old, n)), n)
        self.assertEqual(c.rb(os.path.join(target, ".stignore")), s.fixture("stignore-files.txt"))
        patches = [json.loads(r["body"]) for r in ST.calls("PATCH", "/rest/config/folders/files")]
        self.assertEqual(patches[0], {"paused": True})
        self.assertEqual(patches[-1], {"path": target, "paused": False})
        self.assertEqual(ST.folders["files"]["path"], target)
        cj = c.read_json(os.path.join(home, "client.json"))
        self.assertEqual(cj["folders"]["files"], target)
        self.assertEqual(cj["files_root"], target)
        self.assertEqual(cj["server_device_id"], c.SERVER_ID)          # every other key stays
        self.assertEqual(HUB.reports[-1]["cloud"]["home"]["state"], "repointed")
        lnk = os.path.join(s.env_for(base)["HOMECLOUD_TEST_DESKTOP"], "Home Cloud Files.lnk")
        self.assertFalse(os.path.exists(lnk))                       # 2.0.2: no Desktop shortcut
        # the next run works in the new place (no second move)
        ST.reset(); ST.add_folder("files", target)
        self.once(base, home)
        self.assertEqual(ST.calls("PATCH"), [])
        self.assertEqual(HUB.reports[-1]["cloud"]["home"]["state"], "ok")

    def test_folder_with_owner_files_never_moves(self):
        base, home, cfg, old, target = self.old_home("keptold")
        s.write_v1_layout(old, "files")
        with open(os.path.join(old, "letter.docx"), "wb") as fh:
            fh.write(b"mine")
        ST.add_folder("files", old)
        desk = s.env_for(base)["HOMECLOUD_TEST_DESKTOP"]
        make_lnk(base, os.path.join(desk, "Home Cloud Files.lnk"), old)           # made by 2.0.0/2.0.1
        make_lnk(base, os.path.join(desk, "Other.lnk"), old)                      # not ours by name: stays
        self.once(base, home)
        self.assertEqual(c.rb(os.path.join(old, "letter.docx")), b"mine")
        self.assertTrue(os.path.exists(os.path.join(old, ".stfolder")))
        self.assertFalse(os.path.exists(target))
        self.assertEqual(ST.calls("PATCH"), [])
        home_rep = HUB.reports[-1]["cloud"]["home"]
        self.assertEqual(home_rep["state"], "kept-old")
        self.assertIn("never your files", home_rep["note"])
        self.assertEqual(c.read_json(os.path.join(home, "client.json"))["folders"]["files"], old)
        self.assertFalse(os.path.exists(os.path.join(desk, "Home Cloud Files.lnk")))   # 2.0.2 removes it
        self.assertTrue(os.path.exists(os.path.join(desk, "Other.lnk")))
        self.assertIn('Desktop shortcut "Home Cloud Files" removed', s.agent_log(home))

    def test_target_with_something_in_it_is_not_used(self):
        base, home, cfg, old, target = self.old_home("busytarget")
        s.write_v1_layout(old, "files")
        c.ensure_dir(target)
        with open(os.path.join(target, "notes.txt"), "w") as fh:
            fh.write("x")
        ST.add_folder("files", old)
        self.once(base, home)
        self.assertEqual(ST.calls("PATCH"), [])
        self.assertEqual(sorted(os.listdir(target)), ["notes.txt"])
        self.assertTrue(os.path.exists(os.path.join(old, ".stfolder")))
        self.assertIn("is not empty", HUB.reports[-1]["cloud"]["home"]["note"])

    def test_refused_path_change_puts_everything_back(self):
        base, home, cfg, old, target = self.old_home("rollback")
        s.write_v1_layout(old, "files")
        ST.add_folder("files", old)
        ST.fail_path_patch = True
        self.once(base, home)
        for n in (".stfolder", ".stignore", ".stglobalignore", ".stkeep"):
            self.assertTrue(os.path.exists(os.path.join(old, n)), n)
            self.assertFalse(os.path.exists(os.path.join(target, n)), n)
        self.assertEqual(ST.folders["files"], {"path": old, "paused": False, "type": "sendreceive"})
        self.assertEqual(c.read_json(os.path.join(home, "client.json"))["folders"]["files"], old)
        rep = HUB.reports[-1]["cloud"]["home"]
        self.assertEqual(rep["state"], "error")
        self.assertIn("It stays at", rep["note"])

    def test_no_shortcuts_when_the_join_said_so(self):
        base, home, cfg, p = s.make_home("noshort", extra_cfg={"shortcuts": False})
        s.write_pc_layout(p["files"], "files", keep=[])
        ST.add_folder("files", p["files"])
        self.once(base, home)
        self.assertFalse(os.path.exists(os.path.join(s.env_for(base)["HOMECLOUD_TEST_DESKTOP"], "Home Cloud Files.lnk")))


class TestJoinLayout(unittest.TestCase):
    def run_join(self, base, body):
        text = (". '%s' -Library\n$ErrorActionPreference = 'Stop'\n%s\n" % (JOIN_PS1, body))
        rc, so, se = s.run_ps_text(text, base, timeout=120)
        self.assertEqual(rc, 0, so + se)
        self.assertEqual(se.strip(), "", se)
        return [l for l in so.splitlines() if l.strip()]

    def write_fixtures(self, base):
        for n in ("stignore-files.txt", "stignore-apps.txt", "stglobalignore.txt"):
            with open(os.path.join(base, n), "wb") as fh:
                fh.write(s.fixture(n))
        v1 = s.fixture("stignore-files.txt")
        with open(os.path.join(base, "v1-files.txt"), "wb") as fh:
            fh.write(v1[:v1.find(b"\n// ==== Home Cloud keep section") + 1])

    def test_pc_layout_keep_list_first_and_same_bytes(self):
        base = c.new_tmp_dir("u13 join")
        self.write_fixtures(base)
        f = os.path.join(base, "Existing Files")
        s.write_v1_layout(f, "files")
        for d in ("Taxes", "Photos [2024]", "node_modules", ".git"):
            c.ensure_dir(os.path.join(f, d))
        for n in ("a,b!.txt", "Thumbs.db", "x.tmp", "~syncthing~y.tmp", ".server"):
            open(os.path.join(f, n), "w").close()
        empty = os.path.join(base, "env", "UserProfile", "Home Cloud")
        out = self.run_join(base, (
            "$pc = [IO.File]::ReadAllBytes('{b}\\stignore-files.txt'); $g = [IO.File]::ReadAllBytes('{b}\\stglobalignore.txt')\n"
            "$r = Write-HcFolderIgnores -Folder '{f}' -Local $pc -Shared $g\n"
            "[Console]::Out.WriteLine(('A {{0}} {{1}}' -f $r.kept, $r.changed))\n"
            "$r = Write-HcFolderIgnores -Folder '{e}' -Local $pc -Shared $g\n"
            "[Console]::Out.WriteLine(('B {{0}} {{1}}' -f $r.kept, $r.changed))\n"
            "$r = Write-HcFolderIgnores -Folder '{f}' -Local $pc -Shared $g\n"
            "[Console]::Out.WriteLine(('C {{0}} {{1}}' -f $r.kept, $r.changed))\n"
            "$v1 = [IO.File]::ReadAllBytes('{b}\\v1-files.txt')\n"
            "$r = Write-HcFolderIgnores -Folder '{b}\\v1 folder' -Local $v1 -Shared $g\n"
            "[Console]::Out.WriteLine(('D {{0}} {{1}}' -f $r.kept, $r.changed))\n"
            "[IO.File]::WriteAllBytes('{b}\\builtin-files.bin', (Get-HcBuiltinKeepSection 'files'))\n"
            "[IO.File]::WriteAllBytes('{b}\\builtin-apps.bin', (Get-HcBuiltinKeepSection 'apps'))\n"
        ).format(b=base, f=f, e=empty))
        self.assertEqual(out, ["A 4 True", "B 0 True", "C -1 False", "D -1 True"])
        self.assertEqual(s.read_keep(f), [".server", "a,b!.txt", "Photos [2024]", "Taxes"])
        self.assertEqual(c.rb(os.path.join(f, ".stkeep")), s.keep_text([".server", "a,b!.txt", "Photos [2024]", "Taxes"]))
        self.assertEqual(c.rb(os.path.join(f, ".stignore")), s.fixture("stignore-files.txt"))
        self.assertLessEqual(os.stat(os.path.join(f, ".stkeep")).st_mtime_ns, os.stat(os.path.join(f, ".stignore")).st_mtime_ns)
        self.assertEqual(c.rb(os.path.join(empty, ".stkeep")), s.keep_text([]))
        self.assertFalse(os.path.exists(os.path.join(base, "v1 folder", ".stkeep")))
        for kind in ("files", "apps"):
            data = s.fixture("stignore-%s.txt" % kind)
            section = data[data.find(b"// ==== Home Cloud keep section"):]
            self.assertEqual(c.rb(os.path.join(base, "builtin-%s.bin" % kind)), section, kind)

    def test_join_template_has_no_unknown_placeholder_and_uses_home_cloud(self):
        text = c.rt(JOIN_PS1)
        self.assertNotIn("__HC_FILES_DIR__", text)
        self.assertIn("$script:HcFilesDirName = 'Home Cloud'", text)
        self.assertIn("pc.txt", text)
        raw = c.rb(JOIN_PS1)
        self.assertNotIn(b"\r\n", raw)
        raw.decode("ascii")


class TestLeave(unittest.TestCase):
    def run_leave(self, base, body, extra_env=None):
        text = (". '%s' -Library\n%s\n" % (LEAVE_PS1, body))
        rc, so, se = s.run_ps_text(text, base, extra_env, timeout=120)
        self.assertEqual(rc, 0, so + se)
        return [l for l in so.splitlines() if l.strip()]

    def test_only_our_shortcuts_go(self):
        base, home, cfg, p = s.make_home("leave lnk")
        env = s.env_for(base)
        desk, progs = env["HOMECLOUD_TEST_DESKTOP"], env["HOMECLOUD_TEST_STARTMENU"]
        appexe = os.path.join(s.app_root(base), "app", "Home Cloud.exe")     # where the agent installs the app
        c.ensure_dir(os.path.dirname(appexe))
        open(appexe, "wb").close()
        make_lnk(base, os.path.join(progs, "Home Cloud.lnk"), appexe)
        make_lnk(base, os.path.join(desk, "Home Cloud.lnk"), r"C:\Windows\notepad.exe")      # not ours: stays
        make_lnk(base, os.path.join(desk, "Home Cloud Files.lnk"), p["files"])
        hcd = os.path.join(desk, "HOME CLOUD DESKTOP")                     # agent 2.0.11: the Desktop folder
        c.ensure_dir(hcd)
        make_lnk(base, os.path.join(hcd, "Home Cloud.lnk"), appexe)
        fname = os.path.basename(p["files"].rstrip("\\"))
        fl = os.path.join(hcd, ("Home Cloud Files" if fname.lower() == "home cloud" else fname) + ".lnk")
        make_lnk(base, fl, p["files"])
        out = self.run_leave(base, "$r = Remove-HlShortcuts -Dir '%s' -FilesRoot '%s'\n"
                                   "foreach ($x in $r) { [Console]::Out.WriteLine($x) }" % (home, p["files"]))
        self.maxDiff = None
        self.assertEqual(sorted(out), sorted([os.path.join(progs, "Home Cloud.lnk"), os.path.join(desk, "Home Cloud Files.lnk"),
                                              os.path.join(hcd, "Home Cloud.lnk"), fl, hcd]))
        self.assertTrue(os.path.exists(os.path.join(desk, "Home Cloud.lnk")))
        self.assertFalse(os.path.exists(hcd))

    def test_app_is_closed_only_while_hidden(self):
        base, home, cfg, p = s.make_home("leave app")
        root = s.app_root(base)                                         # %LOCALAPPDATA%\Programs\Home Cloud (test)
        appexe = os.path.join(root, "app", "Home Cloud.exe")
        ctl = os.path.join(root, "state", "app")
        c.ensure_dir(os.path.dirname(appexe))
        import shutil
        shutil.copyfile(s.fake_app_exe(), appexe)
        out = self.run_leave(base, "[Console]::Out.WriteLine((Stop-HlApp))")
        self.assertEqual(out, ["not running"])
        procs = []
        try:
            procs.append(s.start_fake_app(root, tray=False))           # window open
            out = self.run_leave(base, "[Console]::Out.WriteLine((Stop-HlApp))")
            self.assertEqual(out, ["still open"])
            self.assertIsNone(procs[-1].poll())
            self.assertFalse(os.path.exists(os.path.join(ctl, "quit-for-update.json")))
            open(os.path.join(ctl, "fake-exit"), "w").close()
            procs[-1].wait(10)
            os.remove(os.path.join(ctl, "fake-exit"))
            procs.append(s.start_fake_app(root, tray=True))            # in the tray (--with-tray, window hidden)
            out = self.run_leave(base, "[Console]::Out.WriteLine((Stop-HlApp))")
            self.assertEqual(out, ["closed"])
            procs[-1].wait(10)
            ack = c.read_json(os.path.join(ctl, "quit-for-update.ack.json"))
            self.assertTrue(ack["id"].startswith("leave-"))
        finally:
            for pr in procs:
                if pr.poll() is None:
                    c.kill_pids([pr.pid])

    def test_running_app_without_presence_is_left_open(self):
        base, home, cfg, p = s.make_home("leave app2")
        root = s.app_root(base)
        appexe = os.path.join(root, "app", "Home Cloud.exe")
        c.ensure_dir(os.path.dirname(appexe))
        # a stand-in for the app that writes no presence file (PING.EXE renamed, as in the live installer test)
        import shutil
        shutil.copyfile(os.path.join(os.environ["SystemRoot"], "System32", "PING.EXE"), appexe)
        pr = subprocess.Popen([appexe, "-n", "60", "127.0.0.1"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, creationflags=0x08000000)
        try:
            time.sleep(1.0)
            out = self.run_leave(base, "[Console]::Out.WriteLine((Stop-HlApp))")
            self.assertEqual(out, ["still open"])
            self.assertIsNone(pr.poll())
            self.assertFalse(os.path.exists(os.path.join(root, "state", "app", "quit-for-update.json")))
        finally:
            if pr.poll() is None:
                c.kill_pids([pr.pid])


if __name__ == "__main__":
    unittest.main(verbosity=2)
