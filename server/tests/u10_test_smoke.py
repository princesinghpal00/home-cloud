"""U10 real smoke test: the agent WITH the tray, a real temporary Syncthing that the keeper must start itself, and a fake
hub. Syncthing: C:\\Users\\princ\\ServerBuild\\_bin\\syncthing.exe (copied into the temp ClientHome), GUI 127.0.0.1:18966,
listen tcp://127.0.0.1:18967, discovery/relays/NAT/UR/crash/upgrade off, a fake server device at 127.0.0.1:18968 (nothing
listens there). Fake hub: 127.0.0.1:18965.

Checks: keeper starts Syncthing (exact H3 command line), reports carry the real Syncthing data, a diag + rescan action
run against the real Syncthing, a pop-up is shown, the keeper restarts a killed Syncthing, the stop file ends the agent,
and Syncthing keeps running after the agent quits (H3: the agent never stops Syncthing). Everything is stopped at the end.

H11: the reports carry the real progress (the file waiting for the never-connected server: 1 item, its size, 0.0 %, no
rate, no time left), and the tray opens the "Home Cloud - sync progress" window for about 3 s through the staging hook
HOMECLOUD_TEST_PROGRESS_WINDOW=3 (the same code path as a left-click). The window is seen on the desktop (top-level,
visible, owned by the agent process), refreshed, closed, and the agent keeps running without an error.
"""
import json
import os
import re
import shutil
import subprocess
import time
import unittest

import u10_common as c
import u10_fakes as f


class TestSmoke(unittest.TestCase):
    def test_tray_agent_with_real_syncthing(self):
        self.assertFalse(c.st_health(c.PORT_SMOKE_GUI), "something already listens on 127.0.0.1:18966")
        base = c.new_tmp_dir("smoke")
        home = c.ensure_dir(os.path.join(base, "HomeCloudAgent"))
        st_home = os.path.join(home, "syncthing-home")
        c.ensure_dir(os.path.join(home, "syncthing"))
        shutil.copyfile(c.SYNCTHING_EXE, os.path.join(home, "syncthing", "syncthing.exe"))
        own_id = c.st_generate(st_home, base)
        server_id = c.st_generate(os.path.join(base, "server-identity-only"), base)   # never started
        key = c.new_apikey()
        cloud = os.path.join(base, "Cloud")
        c.st_configure(st_home, c.PORT_SMOKE_GUI, c.PORT_SMOKE_LISTEN, key, own_id, server_id=server_id,
                       server_addr="tcp://127.0.0.1:%d" % c.PORT_SMOKE_SERVER, folders={"files": cloud})
        with open(os.path.join(cloud, "hello.txt"), "w", encoding="utf-8") as fh:
            fh.write("smoke test file\n")
        hello_size = os.path.getsize(os.path.join(cloud, "hello.txt"))
        c.ensure_dir(os.path.join(home, "secrets"))
        with open(os.path.join(home, "secrets", "apikey.txt"), "w", encoding="ascii") as fh:
            fh.write(key)
        c.write_json(os.path.join(home, "client.json"), {
            "schema": 1, "name": "smoke-pc", "server": "asus", "server_fqdn": "asus.taila43958.ts.net",
            "hub": "http://127.0.0.1:%d/" % c.PORT_SMOKE_HUB, "files_root": cloud, "apps_root": None,
            "folders": {"apps": None, "files": cloud, "rt": None, "extra": {}},
            "device_id": own_id, "server_device_id": server_id, "gui": "127.0.0.1:%d" % c.PORT_SMOKE_GUI,
            "agent_version": "2.0.0"})
        shutil.copyfile(c.AGENT_PS1, os.path.join(home, "agent.ps1"))
        shutil.copyfile(c.AGENT_VBS, os.path.join(home, "agent.vbs"))

        hub = f.FakeHub(c.PORT_SMOKE_HUB).start()
        sent = {"diag": False}

        def reply(entry):
            r = {"ok": True, "open_questions": 0, "actions": [],
                 "notify": [{"id": "m-smoke-1", "title": "Home Cloud",
                             "text": "Build test of the Home Cloud agent (U10) - please ignore",
                             "url": "http://127.0.0.1:%d/#chat" % c.PORT_SMOKE_HUB}],
                 "agent": {"version": "2.0.0", "sha256": "0" * 64}}
            j = entry.get("json") or {}
            if j.get("syncthing", {}).get("running") and not sent["diag"]:
                sent["diag"] = True
                r["actions"] = [{"id": "a-smoke-diag", "action": "diag", "args": {}},
                                {"id": "a-smoke-rescan", "action": "rescan", "args": {"folder": "files"}}]
            return r
        hub.report_reply = reply

        env = c.isolated_env(base, {"HOMECLOUD_TEST_PROGRESS_WINDOW": "3"})
        agent = subprocess.Popen([c.POWERSHELL, "-NoProfile", "-STA", "-ExecutionPolicy", "Bypass", "-File",
                                  os.path.join(home, "agent.ps1"), "-ClientHome", home],
                                 env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, creationflags=0x08000000, cwd=base)
        t_start = time.time()
        watcher = c.WindowWatcher("Home Cloud - sync progress", agent.pid)
        watcher.start()
        try:
            # 1. the keeper starts Syncthing by itself
            self.assertTrue(c.wait_until(lambda: c.st_health(c.PORT_SMOKE_GUI), 40), "keeper did not start Syncthing")
            procs = [p for p in c.processes_matching(st_home) if p[1].lower() == "syncthing.exe"]
            self.assertTrue(procs, "no syncthing.exe with our home")
            cl = procs[0][2]
            self.assertIn('serve --home="%s" --no-browser --no-upgrade --log-file="%s" --log-max-size=10485760 '
                          '--log-max-old-files=3' % (st_home, os.path.join(home, "syncthing.log")), cl)
            first_pids = {p[0] for p in procs}

            # 2. a report with the real Syncthing data
            got = c.wait_until(lambda: [r for r in hub.reports if (r["json"] or {}).get("syncthing", {}).get("running")], 45)
            self.assertTrue(got, "no report with Syncthing running")
            rep = got[0]["json"]
            self.assertEqual(rep["device_id"], own_id)
            self.assertEqual(rep["name"], "smoke-pc")
            self.assertEqual(rep["syncthing"]["version"], "v2.1.7")
            self.assertFalse(rep["syncthing"]["server_connected"])
            self.assertEqual([fo["id"] for fo in rep["folders"]], ["files"])
            self.assertIn(rep["state"], ("syncing", "idle"))
            self.assertIn(rep["detail"], ("Connecting to the server (asus)", "Checking for changes"))

            # 2b. H11 progress from the real Syncthing: hello.txt waits for the server that never connects
            got = c.wait_until(lambda: [r for r in hub.reports
                                        if ((r["json"] or {}).get("progress") or {}).get("upload_bytes") == hello_size], 45)
            self.assertTrue(got, "no report with the waiting file in progress.upload_bytes")
            rep = got[0]["json"]
            self.assertEqual(rep["progress"], {
                "upload_items": 1, "upload_bytes": hello_size, "upload_pct": 0.0, "upload_rate_bps": 0,
                "upload_eta_s": None, "download_items": 0, "download_bytes": 0, "download_pct": 100,
                "download_rate_bps": 0, "download_eta_s": None})
            self.assertEqual(rep["folders"][0]["upload"], {"need_items": 1, "need_bytes": hello_size,
                                                           "need_deletes": 0, "pct": 0.0})
            self.assertEqual(rep["folders"][0]["download"], {"need_items": 0, "need_bytes": 0, "pct": 100})
            self.assertEqual(list(rep.keys())[-5:], ["progress", "keep", "queue", "cloud", "review"])   # v2 (U13) blocks at the end

            # 2c. the sync progress window (staging hook = left-click path) was on screen for about 3 s
            log_path = os.path.join(home, "agent.log")
            self.assertTrue(c.wait_until(lambda: "Sync progress window closed after" in c.rt(log_path), 30),
                            "the progress window was not opened and closed")
            time.sleep(0.5)
            self.assertTrue(watcher.seen, "the progress window never appeared on the desktop")
            self.assertTrue(1.5 <= watcher.visible_span() <= 6.0, watcher.visible_span())
            self.assertEqual(c.find_windows("Home Cloud - sync progress", agent.pid), [], "window still there")
            log = c.rt(log_path)
            self.assertIn("Sync progress window opened (1 folder)", log)
            m = re.search(r"Sync progress window closed after (\d+) refreshes; last: (.*)", log)
            self.assertTrue(m, log[-2000:])
            self.assertGreaterEqual(int(m.group(1)), 2, m.group(0))          # first fill + the 2 s refresh
            self.assertIsNone(agent.poll(), "tray agent died")

            # 3. actions against the real Syncthing, results posted
            res = c.wait_until(lambda: len(hub.results) >= 2 and hub.results, 60)
            self.assertTrue(res, "no action results")
            by_id = {r["json"]["id"]: r["json"] for r in res}
            diag = by_id["a-smoke-diag"]
            self.assertTrue(diag["ok"])
            self.assertIn("health: OK", diag["output"])
            self.assertIn("version: v2.1.7", diag["output"])
            self.assertIn("files (Files): state=", diag["output"])
            self.assertIn("this device: %s  client.json device_id matches: True" % own_id, diag["output"])
            self.assertNotIn(key, diag["output"])
            self.assertTrue(by_id["a-smoke-rescan"]["ok"], by_id["a-smoke-rescan"])

            # 4. pop-up shown by the tray (UI thread) and remembered
            self.assertTrue(c.wait_until(lambda: "Pop-up shown: m-smoke-1" in c.rt(os.path.join(home, "agent.log")), 20))
            self.assertIn("m-smoke-1", c.read_json(os.path.join(home, "state.json"))["shown_notify"])
            time.sleep(max(0.0, 12 - (time.time() - t_start)))     # the tray runs at least ~10 s
            self.assertIsNone(agent.poll(), "tray agent died")

            # 5. Syncthing dies -> the keeper starts it again (health every 10 s)
            c.kill_pids(sorted(first_pids))
            self.assertTrue(c.wait_until(lambda: not c.st_health(c.PORT_SMOKE_GUI, timeout=1), 15))
            self.assertTrue(c.wait_until(lambda: c.st_health(c.PORT_SMOKE_GUI), 40), "keeper did not restart Syncthing")
            new_pids = {p[0] for p in c.processes_matching(st_home) if p[1].lower() == "syncthing.exe"}
            self.assertTrue(new_pids and not (new_pids & first_pids), (first_pids, new_pids))

            # 6. stop the agent (stop file); Syncthing keeps running
            self.assertIsNone(agent.poll(), "tray agent died")
            open(os.path.join(home, "agent.stop"), "w").close()
            self.assertEqual(agent.wait(30), 0)
            self.assertTrue(c.st_health(c.PORT_SMOKE_GUI), "Syncthing must keep running when the agent quits")
            log = c.rt(os.path.join(home, "agent.log"))
            self.assertIn("starting (pid %d, tray True)" % agent.pid, log)
            self.assertIn("Syncthing is not running - starting it", log)
            self.assertIn("Started Syncthing (pid", log)
            self.assertIn("Stop file found - quitting", log)
            self.assertNotIn("[ERROR]", log)
            self.assertNotIn(key, log)
        finally:
            watcher.stop()
            if agent.poll() is None:
                agent.kill()
            # stop the temp Syncthing (test port only), then make sure nothing of ours is left
            try:
                c.http("POST", "http://127.0.0.1:%d/rest/system/shutdown" % c.PORT_SMOKE_GUI,
                       headers={"X-API-Key": key}, body=b"", timeout=5)
            except Exception:
                pass
            c.wait_until(lambda: not c.processes_matching(st_home), 20)
            c.kill_pids([p[0] for p in c.processes_matching(st_home)])
            c.kill_pids([p[0] for p in c.processes_matching(home) if p[1].lower() == "powershell.exe"])
            hub.stop()
        self.assertEqual(c.processes_matching(st_home), [])
        self.assertFalse(c.st_health(c.PORT_SMOKE_GUI))


if __name__ == "__main__":
    unittest.main(verbosity=2)
