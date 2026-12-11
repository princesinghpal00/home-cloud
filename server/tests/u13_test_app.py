"""U13 the desktop app on a PC: the live agent 1.0.1 installer, kept as it is in the 2.0.0 agent (one installer only).

The hub serves web/dl/app.json {version, sha256} and web/dl/HomeCloud.zip (as the live hub does). A small fake
"Home Cloud.exe" (compiled once with the .NET Framework csc) plays the app; a running app is a "Home Cloud" process
started from the installed app folder.

Proves: agent.ps1 -InstallApp (what join.ps1 runs) and the loop's app step install into
%LOCALAPPDATA%\\Programs\\Home Cloud\\app only when the SHA-256 matches, write app\\installed.json, make the Desktop and
Start-menu "Home Cloud.lnk" (target the app, "--hub <hub>"), retire the old Desktop "Home Cloud.url", open the app once
after the first install (never after an update), leave no temporary folders, say "current" the next time; an update
never replaces an open app (it waits and goes in after the app is closed); a damaged download or no package changes
nothing; client.json "shortcuts": false means no shortcuts; join.ps1 reads -InstallApp's answer; the report carries
"app" (the last result, as 1.0.1) and cloud.app; the agent's tray icon is never hidden (the app 2.0.0 has no tray).
"""
import json
import os
import re
import shutil
import subprocess
import time
import unittest

import u10_common as c
import u13_support as s

HUB = None
ST = None


def setUpModule():
    global HUB, ST
    HUB = s.CloudFakeHub().start()
    ST = s.CloudFakeSt().start()
    s.fake_app_exe()


def tearDownModule():
    HUB.stop()
    ST.stop()


class AppBase(unittest.TestCase):
    def setUp(self):
        HUB.reset()
        ST.reset()
        self.base, self.home, self.cfg, p = s.make_home("app")
        s.write_pc_layout(p["files"], "files", keep=[])
        ST.add_folder("files", p["files"])
        self.env = s.env_for(self.base)
        self.desk, self.progs = self.env["HOMECLOUD_TEST_DESKTOP"], self.env["HOMECLOUD_TEST_STARTMENU"]
        c.ensure_dir(self.desk)
        c.ensure_dir(self.progs)
        self.root = s.app_root(self.base)
        self.app = os.path.join(self.root, "app")
        self.exe = os.path.join(self.app, "Home Cloud.exe")
        self.procs = []

    def tearDown(self):
        for pr in self.procs:
            if pr.poll() is None:
                c.kill_pids([pr.pid])
        s.stop_fake_apps(self.root)

    def offer(self, version):
        z, o = s.build_app_zip(version)
        HUB.app_zip = z
        HUB.app_offer = o
        return z, o

    def install_app(self, extra_env=None):
        args = [c.POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", os.path.join(self.home, "agent.ps1"),
                "-ClientHome", self.home, "-InstallApp"]
        p = subprocess.run(args, capture_output=True, timeout=300, env=c.isolated_env(self.base, dict(self.env, **(extra_env or {}))),
                           stdin=subprocess.DEVNULL, creationflags=0x08000000, cwd=self.base)
        so = p.stdout.decode("utf-8", "replace")
        se = p.stderr.decode("utf-8", "replace")
        self.assertEqual(se.strip(), "", se)
        lines = [l for l in so.splitlines() if l.strip().startswith("{")]
        self.assertTrue(lines, so)
        return p.returncode, json.loads(lines[-1])

    def lib(self, body, extra_env=None):
        rc, out, so, se = s.run_lib(self.home, self.base, body, extra_env)
        self.assertEqual(rc, 0, so + se)
        self.assertEqual(se.strip(), "", se)
        return out

    def marker(self):
        p = os.path.join(self.app, "installed.json")
        return c.read_json(p) if os.path.exists(p) else None

    def lnk(self, path):
        rc, so, se = s.run_ps_text("$sh = New-Object -ComObject WScript.Shell\n$l = $sh.CreateShortcut('%s')\n"
                                   "[Console]::Out.WriteLine($l.TargetPath + '|' + $l.Arguments)\n" % path.replace("'", "''"),
                                   self.base, timeout=60)
        return so.strip()

    def started(self):
        log = self.env["HOMECLOUD_TEST_OPEN_LOG"]
        return [l for l in (c.rt(log).splitlines() if os.path.exists(log) else []) if l.startswith("start-app|")]


class TestInstall(AppBase):
    def test_install_with_shortcuts_opens_once(self):
        z, o = self.offer("2.0.0")
        with open(os.path.join(self.desk, "Home Cloud.url"), "w") as fh:          # the join's browser link
            fh.write("[InternetShortcut]\r\nURL=%s\r\n" % self.cfg["hub"])
        with open(os.path.join(self.desk, "Other.url"), "w") as fh:
            fh.write("[InternetShortcut]\r\nURL=https://example.com/\r\n")
        rc, out = self.install_app()
        self.assertEqual(rc, 0, out)
        self.assertEqual((out["result"], out["version"], out["error"], out["app"]), ("installed", "2.0.0", "", self.exe))
        self.assertEqual(c.rb(self.exe), c.rb(s.fake_app_exe()))
        mk = self.marker()
        self.assertEqual((mk["version"], mk["sha256"], mk["by"]), ("2.0.0", o["sha256"], "agent 2.0.11"))
        for left in ("app.new", "app.old", "download.zip"):
            self.assertFalse(os.path.exists(os.path.join(self.root, left)), left)
        for d in (os.path.join(self.desk, "HOME CLOUD DESKTOP"), self.progs):     # 2.0.11: the Desktop folder
            self.assertEqual(self.lnk(os.path.join(d, "Home Cloud.lnk")), self.exe + "|--hub " + self.cfg["hub"])
        self.assertFalse(os.path.exists(os.path.join(self.desk, "Home Cloud.lnk")))
        self.assertFalse(os.path.exists(os.path.join(self.desk, "Home Cloud.url")))
        self.assertTrue(os.path.exists(os.path.join(self.desk, "Other.url")))
        self.assertEqual(self.started(), ["start-app|%s|--hub %s" % (self.exe, self.cfg["hub"])])   # opened once
        self.assertEqual((HUB.app_info_gets, HUB.app_gets), (1, 1))
        # the next look: current, nothing downloaded, not opened again
        rc, out = self.install_app()
        self.assertEqual((rc, out["result"], out["version"]), (0, "current", "2.0.0"))
        self.assertEqual(HUB.app_gets, 1)
        self.assertEqual(len(self.started()), 1)
        self.assertIn("Home Cloud app 2.0.0 installed in " + self.app, s.agent_log(self.home))

    def test_no_shortcuts_when_the_join_said_so(self):
        cj = c.read_json(os.path.join(self.home, "client.json"))
        cj["shortcuts"] = False
        c.write_json(os.path.join(self.home, "client.json"), cj)
        self.offer("2.0.0")
        rc, out = self.install_app()
        self.assertEqual(out["result"], "installed")
        self.assertFalse(os.path.exists(os.path.join(self.desk, "HOME CLOUD DESKTOP")))
        self.assertFalse(os.path.exists(os.path.join(self.progs, "Home Cloud.lnk")))

    def test_damaged_download_and_no_package_change_nothing(self):
        z, o = self.offer("2.0.0")
        HUB.app_offer = dict(o, sha256="AB" * 32)                     # the download does not match app.json
        rc, out = self.install_app()
        self.assertEqual((rc, out["result"]), (1, "failed"), out)
        self.assertIn("download damaged", out["error"])
        self.assertFalse(os.path.exists(self.root) and os.listdir(self.root), os.listdir(self.root) if os.path.exists(self.root) else "")
        self.assertFalse(os.path.exists(os.path.join(self.desk, "Home Cloud.lnk")))
        HUB.app_offer = None
        rc, out = self.install_app()
        self.assertEqual((rc, out["result"]), (1, "no-offer"))
        self.assertIn("installed later by itself", out["error"])
        self.assertEqual(self.started(), [])
        # an installed app stays as it is when a later download is damaged
        self.offer("2.0.0")
        self.assertEqual(self.install_app()[1]["result"], "installed")
        before = os.stat(self.exe).st_mtime_ns
        out = self.lib("Set-Content -LiteralPath (Get-HcAppPaths).Marker -Value ('{\"sha256\":\"' + ('0' * 64) + '\"}') -Encoding ascii\n"
                       "$out.r = Sync-HcDesktopApp $cfg -ZipPath 'web/dl/damaged.zip'")
        self.assertTrue(out["r"].startswith("download damaged (SHA-256 "), out)
        self.assertEqual(os.stat(self.exe).st_mtime_ns, before)


class TestUpdate(AppBase):
    def test_open_app_is_never_replaced(self):
        self.offer("2.0.0")
        self.assertEqual(self.install_app()[1]["result"], "installed")
        self.procs.append(s.start_fake_app(self.root, tray=False))        # the app's window is open
        z, o = self.offer("2.0.1")
        out = self.lib("$out.r = Invoke-HcAppStep $cfg\n$out.info = Get-HcAppInfo")
        self.assertEqual(out["r"], "update to 2.0.1 waits until the app is closed")
        self.assertEqual(out["info"], {"installed": True, "version": "2.0.0", "running": True,
                                       "status": "update to 2.0.1 waits until the app is closed"})
        self.assertIsNone(self.procs[-1].poll())                           # the agent never closes the app
        self.assertEqual(self.marker()["version"], "2.0.0")
        # the owner closes the app: the next look updates it (not opened again: only the first install opens it)
        open(os.path.join(self.root, "state", "app", "fake-exit"), "w").close()
        self.procs[-1].wait(10)
        out = self.lib("$out.r = Invoke-HcAppStep $cfg")
        self.assertEqual(out["r"], "updated 2.0.1")
        self.assertEqual((self.marker()["version"], self.marker()["sha256"]), ("2.0.1", o["sha256"]))
        self.assertFalse(os.path.exists(os.path.join(self.root, "app.old")))
        self.assertEqual(len(self.started()), 1)
        self.assertIn("Home Cloud app: updated 2.0.1", s.agent_log(self.home))

    def test_join_reads_the_answer_of_install_app(self):
        self.offer("2.0.0")
        join = os.path.join(c.TEMPLATES, "join.ps1")
        text = (". '%s' -Library\n$ErrorActionPreference = 'Stop'\n$script:HcLogPath = '%s'\n"
                "$r = Install-HcDesktopApp -Dir '%s'\n"
                "[Console]::Out.WriteLine(('{0}|{1}|{2}' -f $r.result, $r.version, $r.error))\n"
                % (join, os.path.join(self.base, "join.log"), self.home))
        rc, so, se = s.run_ps_text(text, self.base, timeout=300)
        self.assertEqual(rc, 0, so + se)
        self.assertIn("installed|2.0.0|", so)
        self.assertTrue(os.path.exists(self.exe))


class TestReport(AppBase):
    def test_report_carries_the_app(self):
        self.offer("2.0.0")
        self.assertEqual(self.install_app()[1]["result"], "installed")
        out = self.lib("Update-HcStatusCycle\n[void](Invoke-HcAppStep $cfg)\n$r = Invoke-HcReportCycle\n"
                       "$out.app = $r.report['app']; $out.cloud_app = $r.report['cloud']['app']")
        self.assertEqual(out["app"], "current 2.0.0")
        self.assertEqual(out["cloud_app"], {"installed": True, "version": "2.0.0", "running": False, "status": "current 2.0.0"})
        self.assertEqual(HUB.reports[-1]["app"], "current 2.0.0")

    def test_the_agent_tray_icon_is_never_hidden(self):
        text = c.rt(c.AGENT_PS1)
        # the tray tick (every status change) never hides the icon; it is only hidden when the agent quits
        tick = text[text.index("function Invoke-HcUiTick"):]
        tick = tick[:tick.index("\nfunction ", 10)]
        self.assertIsNone(re.search(r"\.Visible\s*=", tick), "the tray icon must stay visible")
        self.assertNotIn("TryDequeue([ref]$b)) { }", text)              # balloons are never thrown away
        self.assertNotIn("app_tray", text)
        self.assertNotIn("owns_tray", text)
        self.assertIn("$ni.Visible = $true", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
