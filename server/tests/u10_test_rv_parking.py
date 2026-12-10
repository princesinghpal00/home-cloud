"""Review regression tests for money-8 (root fix), agent side: the trading apps' autostarts that the join parked
(client.json "parked", %USERPROFILE%\\homecloud-parked-tasks.txt, Startup *.homecloud-disabled) come back only once
every Reverse Trading / Hankotrade folder of this PC has the guarded code and runs in client mode. Then the agent
enables the recorded tasks, renames the Startup entries back, deletes the record, clears client.json "parked", logs
and reports "autostarts restored (client mode)".

The agent runs -Once against a fake Syncthing and a fake hub. Scheduled tasks are the fake JSON list
HOMECLOUD_TEST_TASKS_FILE (staging never calls the ScheduledTasks cmdlets), the Startup folder is a test folder
(HOMECLOUD_TEST_STARTUP) and python is HOMECLOUD_TEST_PYTHON running fake app.engine modules.
Ports 19186-19187 (fix-client range 19180-19189), 127.0.0.1 only.
"""
import json
import os
import unittest

import u10_common as c
import u10_fakes as fk

_RB = int(os.environ.get("HC_U10_RV_PORT_BASE") or "19180")   # v2: a unit's own range (U13: 19320)
PORT_ST = _RB + 6
PORT_HUB = _RB + 7
PY = r"C:\Users\princ\AppData\Local\Programs\Python\Python312\python.exe"
ENGINE_PY = 'import json\nprint(json.dumps({"is_engine": False, "mode": %r}, indent=1))\n'
LINE_RT = "\\|Reverse Trading Supervisor"
LINE_HANKO = "\\Hanko\\|Hankotrade App boot"

ST = None
HUB = None


def setUpModule():
    global ST, HUB
    ST = fk.FakeSyncthing(PORT_ST).start()
    HUB = fk.FakeHub(PORT_HUB).start()


def tearDownModule():
    ST.stop()
    HUB.stop()


class TestAgentPutsAutostartsBack(unittest.TestCase):
    def setUp(self):
        ST.reset()
        HUB.reset()
        parked = {"tasks": [LINE_RT, LINE_HANKO], "startup": ["rt.bat.homecloud-disabled"]}
        self.base, self.home, self.cfg = c.make_client_home(
            "rv parking", gui_port=PORT_ST, hub_port=PORT_HUB,
            extra_cfg={"hub": "http://localhost:%d/" % PORT_HUB, "parked": parked})
        self.profile = os.path.join(self.base, "env", "UserProfile")       # c.isolated_env's USERPROFILE
        c.ensure_dir(self.profile)
        self.record = os.path.join(self.profile, "homecloud-parked-tasks.txt")
        with open(self.record, "wb") as f:
            f.write(("%s\r\n%s\r\n" % (LINE_RT, LINE_HANKO)).encode("ascii"))
        self.startup = c.ensure_dir(os.path.join(self.base, "Startup"))
        with open(os.path.join(self.startup, "rt.bat.homecloud-disabled"), "w", encoding="ascii") as f:
            f.write('cd /d "C:\\Apps\\Reverse Trading"\r\n')
        self.tasks = os.path.join(self.base, "tasks.json")
        c.write_json(self.tasks, [
            {"TaskPath": "\\", "TaskName": "Reverse Trading Supervisor", "State": "Disabled"},
            {"TaskPath": "\\Hanko\\", "TaskName": "Hankotrade App boot", "State": "Disabled"},
            {"TaskPath": "\\", "TaskName": "Trading View Copy", "State": "Ready"}])
        self.apps = self.cfg["apps_root"]

    def make_app(self, name, mode="client", guarded=True):
        d = os.path.join(self.apps, name, "app")
        c.ensure_dir(d)
        for fn, text in (("__init__.py", ""), ("engine.py", ENGINE_PY % mode)):
            with open(os.path.join(d, fn), "w", encoding="ascii") as f:
                f.write(text)
        cm = os.path.join(d, "clientmode.py")
        if guarded:
            with open(cm, "w", encoding="ascii") as f:
                f.write("# fake guarded code\n")
        elif os.path.exists(cm):
            os.remove(cm)

    def once(self, python=PY):
        rc, out, stdout, stderr = c.run_agent_once(self.home, self.base, extra_env={
            "HOMECLOUD_TEST_TASKS_FILE": self.tasks, "HOMECLOUD_TEST_STARTUP": self.startup,
            "HOMECLOUD_TEST_PYTHON": python, "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertEqual(rc, 0, stderr[-2000:])
        self.assertIsNotNone(out, stdout[-2000:])
        with HUB.lock:
            self.assertTrue(HUB.reports, "no report reached the hub")
            rep = HUB.reports[-1]["json"]
        HUB.reset()
        return out, rep

    def states(self):
        return {t["TaskName"]: t["State"] for t in c.read_json(self.tasks)}

    def log(self):
        p = os.path.join(self.home, "agent.log")
        return c.rt(p) if os.path.exists(p) else ""

    def test_parked_until_client_mode_then_put_back(self):
        # 1. the RT folder still has the old code: nothing comes back
        self.make_app("Reverse Trading", guarded=False)
        _, rep = self.once()
        self.assertTrue(rep["autostarts"].startswith("parked: "), rep.get("autostarts"))
        self.assertIn("Reverse Trading does not have the new app code yet", rep["autostarts"])
        self.assertEqual(self.states()["Reverse Trading Supervisor"], "Disabled")
        self.assertTrue(os.path.exists(self.record))
        self.assertIn("parked", c.read_json(os.path.join(self.home, "client.json")))
        self.assertIn("Autostarts of the trading apps stay parked", self.log())

        # 2. guarded code, but `python -m app.engine status` says engine: still parked
        self.make_app("Reverse Trading", mode="engine")
        _, rep = self.once()
        self.assertIn('says mode "engine", not "client"', rep["autostarts"])
        self.assertEqual(self.states()["Hankotrade App boot"], "Disabled")

        # 3. client mode: everything comes back, once
        self.make_app("Reverse Trading", mode="client")
        _, rep = self.once()
        self.assertEqual(rep["autostarts"], "autostarts restored (client mode)")
        self.assertEqual(self.states(), {"Reverse Trading Supervisor": "Ready", "Hankotrade App boot": "Ready",
                                         "Trading View Copy": "Ready"})
        self.assertFalse(os.path.exists(self.record))
        self.assertEqual(sorted(os.listdir(self.startup)), ["rt.bat"])
        cj = c.read_json(os.path.join(self.home, "client.json"))
        self.assertNotIn("parked", cj)
        for k in ("name", "hub", "device_id", "server_device_id", "gui", "files_root", "apps_root", "folders"):
            self.assertEqual(cj[k], self.cfg[k] if k != "hub" else "http://localhost:%d/" % PORT_HUB, k)
        self.assertIn("autostarts restored (client mode): task \\|Reverse Trading Supervisor, task "
                      "\\Hanko\\|Hankotrade App boot, Startup rt.bat", self.log())

        _, rep = self.once()                                    # nothing parked any more: no report field
        self.assertNotIn("autostarts", rep)

    def test_without_python_the_guarded_files_decide(self):
        self.make_app("Reverse Trading", mode="engine")         # python is not asked
        self.make_app("Hankotrade App", mode="engine")
        _, rep = self.once(python="none")
        self.assertEqual(rep["autostarts"], "autostarts restored (client mode)")
        self.assertEqual(self.states()["Reverse Trading Supervisor"], "Ready")

    def test_no_app_folder_known_never_restores(self):
        out, rep = self.once()                                  # the apps root is empty
        self.assertIn("no Reverse Trading or Hankotrade folder is known", rep["autostarts"])
        self.assertTrue(os.path.exists(self.record))
        self.assertEqual(self.states()["Reverse Trading Supervisor"], "Disabled")
        self.assertEqual(os.listdir(self.startup), ["rt.bat.homecloud-disabled"])
        self.assertEqual(out["state"] in ("idle", "syncing", "needs_you", "error", "paused", "starting"), True)

    def test_nothing_parked_changes_nothing(self):
        os.remove(self.record)
        os.remove(os.path.join(self.startup, "rt.bat.homecloud-disabled"))
        cj = c.read_json(os.path.join(self.home, "client.json"))
        cj.pop("parked")
        c.write_json(os.path.join(self.home, "client.json"), cj)
        before = c.rb(os.path.join(self.home, "client.json"))
        _, rep = self.once()
        self.assertNotIn("autostarts", rep)
        self.assertEqual(c.rb(os.path.join(self.home, "client.json")), before)
        self.assertEqual(self.states()["Reverse Trading Supervisor"], "Disabled")


if __name__ == "__main__":
    unittest.main(verbosity=2)
