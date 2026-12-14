"""U10 static checks: agent.ps1 parses with zero errors (PowerShell 5.1 parser), file encodings and line endings,
agent.vbs shape, and a real agent.vbs launch (wscript -> hidden powershell -STA -File "<dir with spaces>\\agent.ps1")
using a dummy agent.ps1 that only writes a marker file.
"""
import os
import re
import shutil
import subprocess
import time
import unittest

import u10_common as c

SECTION = "# ------------------------------------------------------------------------------------------------ "
MONEY8 = SECTION + "parked autostarts (money-8)"


def money8_section(text):
    """review 2026-12-10 money-8: the one part of the agent that may touch the Startup folder and scheduled tasks (it
    only puts back what the join parked)"""
    start = text.index(MONEY8)
    return text[start:text.index(SECTION, start + len(MONEY8))]


def code_lines(text):
    return "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))


class TestStatic(unittest.TestCase):
    def test_parser_zero_errors(self):
        base = c.new_tmp_dir("parse")
        script = (
            "$e = $null; $t = $null; "
            "foreach ($f in @('%s', '%s')) { "
            "[void][System.Management.Automation.Language.Parser]::ParseFile($f, [ref]$t, [ref]$e); "
            "[Console]::Out.WriteLine(('{0}|{1}' -f $e.Count, $f)); "
            "foreach ($x in $e) { [Console]::Out.WriteLine(('  line {0}: {1}' -f $x.Extent.StartLineNumber, $x.Message)) } }"
            % (c.AGENT_PS1, os.path.join(c.HERE, "u10_lib_tests.ps1")))
        rc, out, err = c.run_ps(script, base, is_file=False)
        self.assertEqual(rc, 0, err)
        lines = [l for l in out.splitlines() if "|" in l]
        self.assertEqual(len(lines), 2, out)
        for l in lines:
            self.assertTrue(l.startswith("0|"), out)

    def test_agent_ps1_encoding(self):
        data = c.rb(c.AGENT_PS1)
        self.assertFalse(data.startswith(b"\xef\xbb\xbf"), "agent.ps1 must not need a BOM: keep it ASCII")
        self.assertTrue(all(b < 128 for b in data), "agent.ps1 must be pure ASCII")
        self.assertNotIn(b"\t", data)
        self.assertEqual(data.count(b"\n"), data.count(b"\r\n"), "CRLF line endings only")
        self.assertTrue(data.endswith(b"\r\n"))
        text = data.decode("ascii")
        m = re.findall(r"(?m)^\$script:AgentVersion\s*=\s*'([0-9.]+)'", text)
        self.assertEqual(m, ["2.0.12"])   # v2 (U13): the cloud-drive agent

    def test_agent_ps1_has_no_dangerous_constructs(self):
        text = c.rb(c.AGENT_PS1).decode("ascii")
        # the money-8 section (and its documented staging hook) is checked on its own below
        rest = text.replace(money8_section(text), "")
        rest = "\n".join(l for l in rest.splitlines() if "HOMECLOUD_TEST_STARTUP" not in l)
        # 2.0.12: the remote "run" refusal patterns name what is refused (Stop-Process, taskkill, ...); they only match
        # text, so those lines (and only those) are left out here
        rest = "\n".join(l for l in rest.splitlines() if not l.lstrip().startswith("if ($Command -match '(?i)"))
        # 2.0.7: the folder guard's one P/Invoke (kernel32 CreateFileW, nothing else) is the only compiled code allowed
        guard_cs = re.search(r"\$script:HcGuardCs = @'\r?\n(.*?)\r?\n'@", text, re.S)
        self.assertIsNotNone(guard_cs)
        self.assertEqual(re.findall(r"extern\s+\S+\s+(\w+)\(", guard_cs.group(1)), ["CreateFileW"])
        self.assertEqual(re.findall(r"DllImport\(\"([^\"]+)\"", guard_cs.group(1)), ["kernel32.dll"])
        self.assertEqual(text.count("Add-Type -TypeDefinition"), 1)
        rest = rest.replace("Add-Type -TypeDefinition $script:HcGuardCs", "")
        code = code_lines(rest)
        for bad in ("Invoke-Expression", "iex ", "-EncodedCommand", "DownloadString", "Add-Type -TypeDefinition",
                    "Remove-Item", "Set-ItemProperty", "New-ItemProperty", "schtasks", "Register-ScheduledTask",
                    "tailscale serve", "tailscale set", "tailscale up", "/rest/system/shutdown",
                    "Stop-Process", "taskkill", "Startup"):
            self.assertNotIn(bad.lower(), code.lower(), "agent.ps1 contains %r" % bad)
        # the whitelist is exactly H3's plus the live 1.0.2 "send-rt-book" plus v2 H12's "keep" (keep / free up one
        # entry on this PC)
        # 2.0.12 (2026-12-14): + the owner-approved remote access actions (review, fs-*, run)
        self.assertIn("$script:HcAllowedActions = @('ping', 'diag', 'rescan', 'restart-sync', 'pause-all', "
                      "'resume-all', 'start-sync', 'send-rt-book', 'keep', 'review', 'fs-list', 'fs-read', "
                      "'fs-write', 'fs-delete', 'run')", text)
        # params exactly as H3 plus v2 H14.6's -InstallApp (join.ps1 installs the desktop app with it)
        self.assertRegex(text, r"param\(\s*\[string\]\$ClientHome = '',\s*\[switch\]\$Once,\s*\[switch\]\$NoTray,\s*"
                               r"\[switch\]\$NoSyncthingStart,\s*\[switch\]\$Library,\s*\[switch\]\$InstallApp\s*\)")
        # the Syncthing command line is the H3 one
        self.assertIn("'serve --home=\"{0}\" --no-browser --no-upgrade --log-file=\"{1}\" --log-max-size=10485760 "
                      "--log-max-old-files=3'", text)

    def test_agent_ps1_only_puts_parked_autostarts_back(self):
        """money-8: the agent may only ENABLE a recorded task and rename a Startup '*.homecloud-disabled' back."""
        text = c.rb(c.AGENT_PS1).decode("ascii")
        sec = code_lines(money8_section(text))
        self.assertEqual(set(re.findall(r"\b([A-Za-z]+)-ScheduledTask\b", code_lines(text))), {"Enable"},
                         "the only ScheduledTasks cmdlet is Enable-ScheduledTask")
        self.assertEqual(code_lines(text).count("Enable-ScheduledTask"), 1)
        for bad in ("Remove-Item", "Rename-Item", "Move-Item", "CreateShortcut", "Copy-Item", "New-Item", "schtasks",
                    "Stop-Process", "Start-Process"):
            self.assertNotIn(bad.lower(), sec.lower(), "the money-8 section contains %r" % bad)
        self.assertEqual(re.findall(r"\[System\.IO\.File\]::(Move|Delete|Copy|Replace)\(([^)]*)\)", sec),
                         [("Delete", "$rec"), ("Move", "$src, $dst")],
                         "only the record is deleted; only a parked Startup entry is renamed back")
        self.assertIn("$back = $n.Substring(0, $n.Length - $script:HcParkSuffix.Length)", sec)
        self.assertIn("EndsWith($script:HcParkSuffix, [System.StringComparison]::OrdinalIgnoreCase)", sec)
        self.assertIn("$script:HcParkSuffix = '.homecloud-disabled'", text)
        # never while no RT / Hankotrade folder is known or one lacks the guarded code
        self.assertIn("no Reverse Trading or Hankotrade folder is known on this PC", sec)
        self.assertIn("@('app\\engine.py', 'app\\clientmode.py')", sec)
        self.assertLess(sec.index("Test-HcAppsClientReady $Cfg"), sec.index("Enable-HcParkedTask -TaskPath"))

    def test_agent_vbs_shape(self):
        data = c.rb(c.AGENT_VBS)
        self.assertTrue(all(b < 128 for b in data))
        self.assertEqual(data.count(b"\n"), data.count(b"\r\n"))
        lines = data.decode("ascii").split("\r\n")
        self.assertEqual(lines[-1], "")
        self.assertEqual(len(lines) - 1, 3, "3-line launcher")
        self.assertIn('CreateObject("WScript.Shell").Run "powershell.exe -NoProfile -STA -ExecutionPolicy Bypass '
                      '-WindowStyle Hidden -File """ & d & "\\agent.ps1""", 0, False', lines[2])
        self.assertIn("GetParentFolderName(WScript.ScriptFullName)", lines[1])

    def test_agent_vbs_launches_hidden_sta_powershell_in_a_folder_with_spaces(self):
        base = c.new_tmp_dir("vbs launch")
        d = c.ensure_dir(os.path.join(base, "Home Cloud Agent dir"))
        shutil.copyfile(c.AGENT_VBS, os.path.join(d, "agent.vbs"))
        marker = os.path.join(d, "launched.txt")
        with open(os.path.join(d, "agent.ps1"), "w", encoding="ascii", newline="\r\n") as fh:
            fh.write("$m = Join-Path $PSScriptRoot 'launched.txt'\n"
                     "$s = [System.Threading.Thread]::CurrentThread.ApartmentState.ToString() + '|' + $PSCommandPath + "
                     "'|' + ($args -join ',') + '|' + $env:HUB_STAGING\n"
                     "[System.IO.File]::WriteAllText($m, $s)\n")
        env = c.isolated_env(base)
        wscript = os.path.join(os.environ["SystemRoot"], "System32", "wscript.exe")
        p = subprocess.run([wscript, os.path.join(d, "agent.vbs")], env=env, timeout=60, capture_output=True,
                           stdin=subprocess.DEVNULL, cwd=base)
        self.assertEqual(p.returncode, 0, p.stderr)
        got = c.wait_until(lambda: os.path.exists(marker) and c.rt(marker), 30)
        self.assertTrue(got, "agent.vbs did not start agent.ps1")
        self.assertEqual(got, "STA|%s||1" % os.path.join(d, "agent.ps1"))   # apartment|script|args|HUB_STAGING


if __name__ == "__main__":
    unittest.main(verbosity=2)
