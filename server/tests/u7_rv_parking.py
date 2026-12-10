"""Review regression tests for money-8 (root fix): the join parks the OLD Reverse Trading / Hankotrade autostarts
(scheduled tasks are disabled and recorded in %USERPROFILE%\\homecloud-parked-tasks.txt as <TaskPath>|<TaskName>,
Startup entries are renamed to <name>.homecloud-disabled - the record, line format and suffix of INTEGRATION-REPORT
L5 step 4 / L8) and records them in client.json "parked"; the agent puts them back only once every RT / Hankotrade
folder has the guarded code (app\\engine.py + app\\clientmode.py) and `python -m app.engine status` says "client".

Nothing real is touched: scheduled tasks are a fake JSON list (HOMECLOUD_TEST_TASKS_FILE; t7_rv_parking.ps1 also
replaces the ScheduledTasks cmdlets by throwing stubs), the Startup folder and USERPROFILE are test folders, and the
"apps" are fake folders whose app.engine prints a fixed mode. No ports.
"""
from __future__ import annotations

import json
import os
import re
import unittest
from pathlib import Path

import u7_support as s

T7 = s.TESTS_DIR / "t7_rv_parking.ps1"
AGENT_PS1 = s.TEMPLATES / "agent.ps1"

TASKS = [
    {"TaskPath": "\\", "TaskName": "Reverse Trading Supervisor", "State": "Ready"},
    {"TaskPath": "\\Hanko\\", "TaskName": "Hankotrade App boot", "State": "Running"},
    {"TaskPath": "\\", "TaskName": "Reverse Trading old", "State": "Disabled"},
    {"TaskPath": "\\", "TaskName": "Trading View Copy", "State": "Ready"},
    {"TaskPath": "\\", "TaskName": "OneDrive Standalone Update Task", "State": "Ready"},
    {"TaskPath": "\\", "TaskName": "Hankotrade Admin", "State": "Ready", "Deny": True},
]
RECORD = ["\\|Reverse Trading Supervisor", "\\Hanko\\|Hankotrade App boot", "\\|Hankotrade Admin"]
PARKED_STARTUP = ["Start trading.lnk.homecloud-disabled", "hanko.bat.homecloud-disabled"]
UNTOUCHED_STARTUP = ["Home Cloud.lnk", "Trading View Copy.lnk", "Notepad.lnk", "notes.txt"]

ENGINE_PY = 'import json\nprint(json.dumps({"is_engine": False, "mode": %r}, indent=1))\n'


class ParkingCase(unittest.TestCase):
    def setUp(self):
        self.base = s.fresh_dir("rv-parking")
        self.profile = self.base / "profile"
        self.profile.mkdir(parents=True)
        self.startup = self.base / "Startup Folder"
        self.tasks = self.base / "tasks.json"
        self.tasks.write_text(json.dumps(TASKS, indent=1), encoding="utf-8")
        self.apps = self.base / "Apps Root"
        self.apps.mkdir()
        self.agent_home = self.base / "HomeCloudAgent"
        self.agent_home.mkdir()

    def tearDown(self):
        s.remove_dir(self.base)

    def run_t7(self, scenario: str) -> tuple:
        env = s.staging_env(self.base, profile=self.profile,
                            extra={"HOMECLOUD_TEST_TASKS_FILE": str(self.tasks), "HOMECLOUD_TEST_PYTHON": s.PYTHON,
                                   "PYTHONDONTWRITEBYTECODE": "1"})
        rc, out = s.run_ps(["-File", str(T7), "-Scenario", scenario, "-Startup", str(self.startup),
                            "-AppsRoot", str(self.apps), "-AgentHome", str(self.agent_home)], env=env, timeout=180)
        self.assertEqual(rc, 0, out[-4000:])
        m = re.search(r"^RESULT (.*)$", out, re.M)
        self.assertIsNotNone(m, out[-4000:])
        return json.loads(m.group(1)), out

    def task_states(self) -> dict:
        return {t["TaskName"]: t["State"] for t in json.loads(self.tasks.read_text(encoding="utf-8"))}

    def record(self) -> Path:
        return self.profile / "homecloud-parked-tasks.txt"

    def startup_names(self) -> set:
        return {p.name for p in self.startup.iterdir()}

    def make_app(self, name: str, mode: str = "client", guarded: bool = True) -> Path:
        d = self.apps / name
        (d / "app").mkdir(parents=True, exist_ok=True)
        (d / "app" / "__init__.py").write_text("", encoding="ascii")
        (d / "app" / "engine.py").write_text(ENGINE_PY % mode, encoding="ascii")
        cm = d / "app" / "clientmode.py"
        if guarded:
            cm.write_text("# fake guarded code\n", encoding="ascii")
        elif cm.exists():
            cm.unlink()
        return d


class TestJoinParks(ParkingCase):
    def test_park_is_idempotent_and_matches_the_checklist_format(self):
        self.run_t7("setup")
        res, out = self.run_t7("park")
        self.assertEqual(res["tasks"], RECORD)
        self.assertEqual(res["failed"], ["Hankotrade Admin"])
        self.assertEqual(sorted(res["startup"]), sorted(PARKED_STARTUP))
        self.assertIn("Parked until this PC has the new app code (Home Cloud puts them back by itself):", out)
        self.assertIn("disable it in an admin PowerShell before rebooting this PC", out)
        st = self.task_states()
        self.assertEqual(st["Reverse Trading Supervisor"], "Disabled")
        self.assertEqual(st["Hankotrade App boot"], "Disabled")
        self.assertEqual(st["Hankotrade Admin"], "Ready", "Access is denied: left as it was (and recorded)")
        self.assertEqual(st["Trading View Copy"], "Ready")
        self.assertEqual(st["OneDrive Standalone Update Task"], "Ready")
        self.assertEqual(st["Reverse Trading old"], "Disabled")
        raw = self.record().read_bytes()
        self.assertEqual(raw, ("\r\n".join(RECORD) + "\r\n").encode("ascii"), "ANSI, CRLF, <TaskPath>|<TaskName>")
        names = self.startup_names()
        self.assertEqual(names, set(PARKED_STARTUP) | set(UNTOUCHED_STARTUP))

        res2, _ = self.run_t7("park")                         # a second join: harmless
        self.assertEqual(res2["tasks"], RECORD)
        self.assertEqual(self.record().read_bytes(), raw, "no line is recorded twice")
        self.assertEqual(self.startup_names(), names, "nothing is renamed twice")

    def test_client_json_records_what_was_parked(self):
        self.run_t7("setup")
        cj, out = self.run_t7("clientjson")
        self.assertEqual(cj["parked"]["tasks"], RECORD)
        self.assertEqual(sorted(cj["parked"]["startup"]), sorted(PARKED_STARTUP))
        none = json.loads(re.search(r"^NONE (.*)$", out, re.M).group(1))
        self.assertNotIn("parked", none, "nothing parked: no key")
        self.assertEqual(none["folders"]["apps"], "C:\\Apps")

    def test_staging_refuses_the_real_profile(self):
        text = s.JOIN_PS1.read_text(encoding="ascii")
        fn = text[text.index("function Disable-HcAppAutostarts"):text.index("# ---", text.index("function Disable-HcAppAutostarts"))]
        self.assertIn("Get-HcRealProfile", fn)
        self.assertIn("Start Menu\\Programs\\Startup", fn)
        lib = text[text.index("function Get-HcAppTasks"):text.index("function Set-HcAppTaskEnabled")]
        self.assertLess(lib.index("HOMECLOUD_TEST_TASKS_FILE"), lib.index("Get-ScheduledTask"),
                        "staging returns before any ScheduledTasks cmdlet")

    def test_join_parks_whenever_apps_brings_rt_or_hanko(self):
        text = s.JOIN_PS1.read_text(encoding="ascii")
        main = text[text.index("# ---- 0c. park"):]
        main = main[:main.index("if ($wantFiles)")]
        self.assertIn("$wantApps -and $tradeApps.Count -gt 0", main)
        self.assertIn("Disable-HcAppAutostarts -Startup $startup -UserProfile $env:USERPROFILE", main)
        self.assertIn("-Parked $parked", text)
        step = text[text.index("function Invoke-HcEngineStep"):text.index("function Show-HcScheduledTasks")]
        self.assertNotIn("Show-HcScheduledTasks", step, "the engine step no longer only lists the tasks")
        self.assertNotIn("left alone; with the new code they run in client mode", text)


class TestAgentRestores(ParkingCase):
    def park(self):
        self.run_t7("setup")
        self.run_t7("park")
        self.assertTrue(self.record().exists())

    def test_never_without_a_known_app_folder(self):
        self.park()
        res, _ = self.run_t7("restore")
        self.assertEqual(res["result"], "waiting")
        self.assertIn("no Reverse Trading or Hankotrade folder is known", res["detail"])
        self.assertTrue(self.record().exists())
        self.assertEqual(self.task_states()["Reverse Trading Supervisor"], "Disabled")

    def test_restores_only_when_every_app_runs_in_client_mode(self):
        self.park()
        self.make_app("Reverse Trading")
        self.make_app("Hankotrade App", guarded=False)          # old code still here
        res, _ = self.run_t7("restore")
        self.assertEqual(res["result"], "waiting")
        self.assertIn("Hankotrade App does not have the new app code yet (app\\clientmode.py missing)", res["detail"])
        self.assertEqual(self.task_states()["Hankotrade App boot"], "Disabled")
        self.assertIn("hanko.bat.homecloud-disabled", self.startup_names())

        self.make_app("Hankotrade App", mode="engine")          # guarded files, but it would trade
        res, _ = self.run_t7("restore")
        self.assertEqual(res["result"], "waiting")
        self.assertIn('says mode "engine", not "client"', res["detail"])
        self.assertTrue(self.record().exists())

        self.make_app("Hankotrade App", mode="client")
        res, _ = self.run_t7("restore")
        self.assertEqual(res["result"], "partial", "the admin task is still denied")
        self.assertEqual(res["tasks"], RECORD[:2])
        self.assertEqual(sorted(res["startup"]), ["Start trading.lnk", "hanko.bat"])
        st = self.task_states()
        self.assertEqual((st["Reverse Trading Supervisor"], st["Hankotrade App boot"]), ("Ready", "Ready"))
        self.assertEqual(st["Reverse Trading old"], "Disabled", "a task that was disabled before is left alone")
        self.assertEqual(self.record().read_bytes(), (RECORD[2] + "\r\n").encode("ascii"), "only the failed line stays")
        self.assertEqual(self.startup_names(), {"Start trading.lnk", "hanko.bat"} | set(UNTOUCHED_STARTUP))

        tasks = json.loads(self.tasks.read_text(encoding="utf-8"))
        for t in tasks:
            t.pop("Deny", None)
        self.tasks.write_text(json.dumps(tasks), encoding="utf-8")
        res, _ = self.run_t7("restore")
        self.assertEqual(res["result"], "restored")
        self.assertEqual(res["tasks"], [RECORD[2]])
        self.assertFalse(self.record().exists(), "the record is deleted once everything is back")


class TestLeaveLists(ParkingCase):
    def test_leave_lists_what_stays_parked_and_changes_nothing(self):
        self.run_t7("setup")
        self.run_t7("park")
        raw = self.record().read_bytes()
        names = self.startup_names()
        states = self.task_states()
        res, out = self.run_t7("leave")
        self.assertEqual(res["listed"], 5)
        self.assertIn("stay parked", out)
        self.assertIn("scheduled task \\|Reverse Trading Supervisor", out)
        self.assertIn("Startup entry hanko.bat.homecloud-disabled", out)
        self.assertIn("never while asus trades", out)
        self.assertEqual(self.record().read_bytes(), raw)
        self.assertEqual(self.startup_names(), names)
        self.assertEqual(self.task_states(), states)


class TestScripts(unittest.TestCase):
    def test_scripts_parse_and_stay_ascii(self):
        for p in (s.JOIN_PS1, AGENT_PS1, s.LEAVE_PS1, T7):
            data = Path(p).read_bytes()
            self.assertTrue(all(b < 128 for b in data), "%s is not pure ASCII" % p)
        rc, out = s.run_ps(["-Command",
                            "$n = 0; foreach ($f in @($env:RV_A, $env:RV_B, $env:RV_C, $env:RV_D)) { $e = $null; "
                            "[void][System.Management.Automation.Language.Parser]::ParseFile($f, [ref]$null, [ref]$e); "
                            "$n += @($e).Count }; $n"],
                           env=dict(os.environ, RV_A=str(s.JOIN_PS1), RV_B=str(AGENT_PS1), RV_C=str(T7),
                                    RV_D=str(s.LEAVE_PS1)), timeout=60)
        self.assertEqual(out.strip(), "0", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
