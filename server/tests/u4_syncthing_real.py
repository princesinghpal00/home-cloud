"""U4: the REAL Syncthing v2.1.7 binary on GUI 127.0.0.1:18383 / listen tcp://127.0.0.1:18000 with a temp home.

init_home (generate + 3.1 options) -> WMI start (stproc) -> adopt -> options verified through REST -> base folders
with their ignore files -> ignore rules effective inside Syncthing -> events -> stop -> keeper restart -> foreign
process left alone -> CLI st-start/st-stop. Everything is stopped at the end (tearDownClass double-checks).
"""
from __future__ import annotations

import http.server
import json
import os
import re
import threading
import time
import unittest
import xml.etree.ElementTree as ET

from u4_support import SYNCTHING, fresh_dir, make_ctx, port_free, remove_dir, wait_until

from hub import stproc
from hub.events import Events
from hub.ignore import write_folder_ignores
from hub.st import FOLDER_32, STError, versioning_simple
from hub.testkit import run_cli
from hub.web import pid_listening

GUI_PORT, LISTEN_PORT = 18383, 18000
GUI = f"127.0.0.1:{GUI_PORT}"
LISTEN = f"tcp://127.0.0.1:{LISTEN_PORT}"
DEVICE_RE = re.compile(r"^[A-Z2-7]{7}(-[A-Z2-7]{7}){7}$")
OFF = ("globalAnnounceEnabled", "localAnnounceEnabled", "relaysEnabled", "natEnabled", "crashReportingEnabled",
       "startBrowser", "announceLANAddresses")


class _Foreign(http.server.ThreadingHTTPServer):
    """Something else on the GUI port: answers the no-auth health check, refuses our API key."""

    def __init__(self):
        srv = self
        self.keyed = 0

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if self.headers.get("X-API-Key"):
                    srv.keyed += 1
                body, code = (b'{"status":"OK"}', 200) if self.path == "/rest/noauth/health" else (b"no", 403)
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        super().__init__(("127.0.0.1", GUI_PORT), H)
        self.t = threading.Thread(target=self.serve_forever, daemon=True)
        self.t.start()

    def close(self):
        self.shutdown()
        self.server_close()


@unittest.skipUnless(SYNCTHING.is_file(), f"{SYNCTHING} missing")
class RealSyncthing(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not (port_free(GUI_PORT) and port_free(LISTEN_PORT)):
            raise unittest.SkipTest(f"ports {GUI_PORT}/{LISTEN_PORT} are busy")
        cls.home = fresh_dir("st-real")
        cls.ctx = make_ctx(cls.home, conf={"syncthing": {"gui": GUI, "listen": LISTEN, "exe": str(SYNCTHING)}},
                           st="real")
        cls.ctx.conf.save()                       # so the CLI subprocess sees the same instance
        cls.k = cls.ctx.stproc
        cls.st = cls.ctx.st

    @classmethod
    def tearDownClass(cls):
        try:
            cls.k.blocked = ""
            cls.st.blocked = ""
            if pid_listening(GUI_PORT) and cls.k._ours(pid_listening(GUI_PORT)):
                cls.k.stop()
        finally:
            wait_until(lambda: port_free(GUI_PORT) and port_free(LISTEN_PORT), 30)
            remove_dir(cls.home)

    # one ordered scenario: each step needs the previous one
    def test_full_cycle(self):
        self._step1_init_home()
        self._step2_start_and_adopt()
        self._step3_options_via_rest()
        self._step4_folders_and_ignores()
        self._step5_events()
        self._step6_add_folder_rules()
        self._step7_stop()
        self._step8_keeper_restarts_it()
        self._step9_foreign_process_left_alone()
        self._step10_cli()

    def _step1_init_home(self):
        r = self.k.init_home()
        self.assertTrue(r["generated"], r)
        self.assertRegex(r["device_id"], DEVICE_RE)
        sec = json.loads(self.ctx.paths.st_secrets.read_text(encoding="utf-8"))
        self.assertEqual(len(sec["apikey"]), 32)
        self.assertEqual(sec["gui_user"], "hub")
        home = self.ctx.paths.syncthing_home
        self.assertTrue((home / "cert.pem").is_file() and (home / "key.pem").is_file())
        root = ET.fromstring((home / "config.xml").read_bytes())
        o = root.find("options")
        for k in OFF:
            self.assertEqual(o.find(k).text, "false", k)
        self.assertEqual(o.find("urAccepted").text, "-1")
        self.assertEqual(o.find("autoUpgradeIntervalH").text, "0")
        self.assertEqual(o.find("stunKeepaliveStartS").text, "0")
        self.assertEqual(o.find("setLowPriority").text, "true")
        self.assertEqual((o.find("minHomeDiskFree").text, o.find("minHomeDiskFree").get("unit")), ("5", "%"))
        self.assertEqual(o.find("maxSendKbps").text, "4000")
        self.assertEqual(o.find("maxRecvKbps").text, "4000")
        self.assertEqual(o.find("limitBandwidthInLan").text, "true")
        self.assertEqual([e.text for e in o.findall("listenAddress")], [LISTEN])
        g = root.find("gui")
        self.assertEqual(g.find("address").text, GUI)
        self.assertEqual(g.get("tls"), "false")
        self.assertEqual(g.find("apikey").text, sec["apikey"])
        self.assertEqual(g.find("user").text, "hub")
        self.assertTrue(g.find("password").text.startswith("$2"))      # bcrypt of the random password
        before = (home / "config.xml").read_bytes()
        self.assertEqual(self.k.prepare_config(), [])                  # idempotent
        self.assertEqual((home / "config.xml").read_bytes(), before)
        r2 = self.k.init_home()
        self.assertFalse(r2["generated"])
        self.assertEqual(r2["device_id"], r["device_id"])

    def _step2_start_and_adopt(self):
        pid = self.k.start(wait_s=90)
        self.assertIsInstance(pid, int)
        self.assertTrue(self.st.health(), "Syncthing did not come up")
        table = stproc.process_table()
        self.assertNotEqual(table.get(pid, (0, ""))[0], os.getpid())   # WMI: not our child
        self.assertTrue(stproc.same_file(stproc.image_path(pid), SYNCTHING))
        gui_pid = pid_listening(GUI_PORT)
        self.assertTrue(self.k._ours(gui_pid))
        self.assertTrue(wait_until(lambda: pid_listening(LISTEN_PORT), 30), "sync port 18000 not listening")
        self.assertEqual(pid_listening(LISTEN_PORT), gui_pid)
        self.assertTrue(self.k.adopt())
        s = self.k.status()
        self.assertTrue(s["adopted"] and s["running"])
        self.assertEqual(s["version"], "v2.1.7")
        self.assertEqual(self.st.my_id(), self.k.device_id())
        self.assertTrue(self.st.ping())
        with self.assertRaises(STError):
            self.k.start()                                              # something already listens
        self.k.ensure()
        self.assertEqual(self.ctx.alarms.list(), [])

    def _step3_options_via_rest(self):
        self.assertEqual(self.st.check_options(), [])
        o = self.st.options()
        for k in OFF:
            self.assertIs(o[k], False, k)
        self.assertEqual(o["listenAddresses"], [LISTEN])
        self.assertEqual((o["urAccepted"], o["autoUpgradeIntervalH"], o["stunKeepaliveStartS"]), (-1, 0, 0))
        self.assertIs(o["setLowPriority"], True)
        self.assertEqual((o["maxSendKbps"], o["maxRecvKbps"]), (4000, 4000))
        self.assertIs(o["limitBandwidthInLan"], True)
        self.assertEqual((o["minHomeDiskFree"]["value"], o["minHomeDiskFree"]["unit"]), (5, "%"))
        g = self.st.gui_config()
        self.assertEqual((g["address"], g["user"], g["useTLS"]), (GUI, "hub", False))
        self.st.patch_options({"relaysEnabled": True, "maxSendKbps": 0})
        self.assertEqual(len(self.st.check_options()), 2)
        fixed = self.st.apply_options()
        self.assertEqual(len(fixed), 2)
        self.assertEqual(self.st.check_options(), [])

    def _step4_folders_and_ignores(self):
        p = self.ctx.paths
        folders = {f["id"]: f for f in self.st.folders()}
        self.assertEqual(set(folders), {"apps", "files"})
        for fid, path, keep in (("apps", p.apps_ws, "10"), ("files", p.files_ws, "5")):
            f = folders[fid]
            self.assertEqual(os.path.normcase(f["path"]), os.path.normcase(str(path)))
            self.assertEqual(f["type"], "sendreceive")
            # v2 (U12, addendum v2 H12.5): the server's apps/files folders use the trashcan versioner, 30 days
            self.assertEqual(f["versioning"]["type"], "trashcan")
            self.assertEqual(f["versioning"]["params"], {"cleanoutDays": "30"})
            for k, v in FOLDER_32.items():
                self.assertEqual(f[k], v, f"{fid}.{k}")
            self.assertEqual([d["deviceID"] for d in f["devices"]], [self.k.device_id()])
            self.assertTrue((path / ".stignore").is_file() and (path / ".stglobalignore").is_file())
        ign = self.st.ignores("apps")
        self.assertIn("data", ign["ignore"])
        self.assertIn("#include .stglobalignore", ign["ignore"])
        self.assertTrue(ign["expanded"])
        # the rules work inside Syncthing itself
        app = p.apps_ws / "App"
        for rel, text in (("app/main.py", "print(1)\n"), ("data/config.json", "{}"), (".env", "K=1\n"),
                          (".env.example", "K=\n"), ("deep/x/data/state.json", "{}"), ("logs/run.txt", "l"),
                          ("__pycache__/m.pyc", "c")):
            f = app / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text, encoding="utf-8")
        self.st.scan("apps")

        def known(rel):
            try:
                self.st.get("/rest/db/file", {"folder": "apps", "file": rel})
                return True
            except STError as e:
                if e.status == 404:
                    return False
                raise
        self.assertTrue(wait_until(lambda: known("App/app/main.py"), 30))
        self.assertTrue(known("App/.env.example"))
        for rel in ("App/data/config.json", "App/.env", "App/deep/x/data/state.json", "App/logs/run.txt",
                    "App/__pycache__/m.pyc"):
            self.assertFalse(known(rel), rel)
        self.assertGreaterEqual(self.st.db_status("apps").get("localFiles", 0), 3)

    def _step5_events(self):
        t0 = time.time()
        one = self.st.events(since=0, timeout=0, limit=1)
        self.assertLess(time.time() - t0, 5)                             # timeout=0 answers at once
        self.assertEqual(len(one), 1)
        ev = Events(self.ctx)
        items = []
        ev.on_item(lambda *a: items.append(a))
        # Syncthing creates the subscription for our event mask on first use: nothing from before is delivered
        # (verified against v2.1.7: since=0 with events=... answers [] the first time).
        ev._resync()
        self.assertFalse(ev._first)
        f = self.ctx.paths.apps_ws / "App" / "sub" / "dir" / "new.txt"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("new\n", encoding="utf-8")
        self.st.scan("apps", "App/sub")
        end = time.time() + 40
        while time.time() < end and not any(i[1] == "App/sub/dir/new.txt" for i in items):
            ev.poll_once(timeout=5)
        hit = [i for i in items if i[1] == "App/sub/dir/new.txt"]
        self.assertTrue(hit, f"no LocalChangeDetected for the new file; got {items}")
        folder, path, action, device, t = hit[0]
        self.assertEqual((folder, device), ("apps", "local"))
        self.assertIn(action, ("added", "modified"))                     # v2.1.7 reports a new file as "modified"
        self.assertNotIn("\\", path)
        self.assertLess(abs(t - time.time()), 120)

    def _step6_add_folder_rules(self):
        rt = self.home / "Cloud" / "Reverse Trading"
        write_folder_ignores(rt, "single")
        self.st.add_folder("rt", rt, "Reverse Trading", "sendreceive", versioning_simple(10, 30))
        f = self.st.folder("rt")
        self.assertEqual(f["label"], "Reverse Trading")
        self.assertEqual(f["versioning"]["params"]["keep"], "10")
        bare = self.home / "Cloud" / "Extra" / "bare"
        bare.mkdir(parents=True)
        with self.assertRaises(STError):
            self.st.add_folder("app-bare", bare, "bare")                 # no ignore files: refused before REST
        self.assertNotIn("app-bare", {x["id"] for x in self.st.folders()})
        self.st.remove_folder("rt")
        self.assertNotIn("rt", {x["id"] for x in self.st.folders()})

    def _step7_stop(self):
        pids = [pid_listening(GUI_PORT)]
        table = stproc.process_table()
        parent = table.get(pids[0], (0, ""))[0]
        self.assertTrue(self.k.stop())
        self.assertIsNone(pid_listening(GUI_PORT))
        self.assertTrue(wait_until(lambda: port_free(LISTEN_PORT), 20))
        self.assertTrue(wait_until(lambda: pids[0] not in stproc.process_table(), 15))
        if parent and table.get(parent, (0, ""))[1].lower() == "syncthing.exe":
            self.assertTrue(wait_until(lambda: parent not in stproc.process_table(), 15), "monitor still running")
        self.assertFalse(self.st.health())
        self.assertFalse(self.k.status()["running"])

    def _step8_keeper_restarts_it(self):
        self.k.ensure()                                                  # down + manage -> starts it (WMI)
        self.assertEqual(self.k.status()["starts"], 2)
        self.assertTrue(wait_until(self.st.health, 90), "the keeper did not start Syncthing")
        self.k.ensure()
        self.assertTrue(self.k.status()["adopted"])
        self.assertIsNone(self.ctx.alarms.get("syncthing-down"))
        self.assertTrue(self.k.stop())

    def _step9_foreign_process_left_alone(self):
        fake = _Foreign()
        try:
            self.k.ensure()
            a = self.ctx.alarms.get("syncthing-foreign")
            self.assertIsNotNone(a)
            self.assertEqual(a["level"], "red")
            self.assertTrue(self.st.blocked)
            keyed = fake.keyed
            self.k.ensure()
            self.k.ensure()
            self.assertEqual(fake.keyed, keyed)                           # our API key is not sent again
            self.assertFalse(self.k.stop())                               # not ours: never killed
            self.assertEqual(self.k.status()["starts"], 2)               # and nothing started next to it
        finally:
            fake.close()
        self.k.manage = False
        try:
            self.k.ensure()
        finally:
            self.k.manage = True
        self.assertIsNone(self.ctx.alarms.get("syncthing-foreign"))
        self.assertEqual(self.st.blocked, "")

    def _step10_cli(self):
        rc, out = run_cli(self.home, ["st-start"], timeout=180)
        self.assertEqual(rc, 0, out)
        self.assertIn("adopted: True", out)
        rc, out = run_cli(self.home, ["st-status"])
        self.assertEqual(rc, 0, out)
        self.assertIn("folder apps sendreceive", out)
        rc, out = run_cli(self.home, ["doctor"])
        self.assertIn("is ours", out)
        self.assertIn("3.1 options ok", out)
        rc, out = run_cli(self.home, ["st-stop"])
        self.assertEqual(rc, 0, out)
        self.assertTrue(port_free(GUI_PORT))


if __name__ == "__main__":
    unittest.main()
