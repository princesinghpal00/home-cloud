"""U10 agent: drive `agent.ps1 -ClientHome <tmp> -Once -NoTray -NoSyncthingStart` through every state against a fake
Syncthing REST server and a fake hub (127.0.0.1:18960/18961), and check the exact report JSON shape, notify handling,
the action whitelist and self-update.

Run:  python -m unittest discover -s C:\\Users\\princ\\ServerBuild\\U10-agent\\ServerHub\\tests -p "u10_test_once.py" -v
"""
import hashlib
import json
import os
import shutil
import time
import unittest

import u10_common as c
import u10_fakes as f

ST = None
HUB = None
MB = 1024 * 1024

REPORT_KEYS = ["device_id", "name", "computer", "agent_version", "at", "state", "detail", "since", "syncthing",
               "folders", "errors", "disk_free_gb", "progress",            # H3 keys + H11 "progress"
               "keep", "queue", "cloud", "review"]                                # + v2 (U13) cloud drive at the end
SYNCTHING_KEYS = ["running", "version", "uptime_s", "server_connected"]
FOLDER_KEYS = ["id", "state", "need_files", "need_bytes", "server_completion", "pull_errors", "error",
               "upload", "download", "sequence"]                           # H3 keys + H11 blocks + v2 sequence
UPLOAD_KEYS = ["need_items", "need_bytes", "need_deletes", "pct"]
DOWNLOAD_KEYS = ["need_items", "need_bytes", "pct"]
PROGRESS_KEYS = ["upload_items", "upload_bytes", "upload_pct", "upload_rate_bps", "upload_eta_s",
                 "download_items", "download_bytes", "download_pct", "download_rate_bps", "download_eta_s"]
IDLE_UP = {"need_items": 0, "need_bytes": 0, "need_deletes": 0, "pct": 100}
IDLE_DOWN = {"need_items": 0, "need_bytes": 0, "pct": 100}
IDLE_PROGRESS = {"upload_items": 0, "upload_bytes": 0, "upload_pct": 100, "upload_rate_bps": 0, "upload_eta_s": None,
                 "download_items": 0, "download_bytes": 0, "download_pct": 100, "download_rate_bps": 0,
                 "download_eta_s": None}
RESULT_KEYS = ["device_id", "id", "ok", "output"]
STATES = {"idle", "syncing", "error", "paused", "needs_you", "starting"}
SERVER_DOWN_TEXT = "Can't reach the server (asus). Your changes are kept and will sync when it is back."
NOT_JOINED_TEXT = "This computer is not joined to Home Cloud (run the join line again)"


def setUpModule():
    global ST, HUB
    ST = f.FakeSyncthing().start()
    HUB = f.FakeHub().start()


def tearDownModule():
    ST.stop()
    HUB.stop()


def now():
    return int(time.time())


class OnceBase(unittest.TestCase):
    def setUp(self):
        ST.reset()
        HUB.reset()

    def home(self, **kw):
        base, home, cfg = c.make_client_home(self._testMethodName[:20], **kw)
        return base, home

    def once(self, base, home, extra_env=None, expect_rc=0):
        rc, out, so, se = c.run_agent_once(home, base, extra_env=extra_env)
        self.assertEqual(rc, expect_rc, "exit code; stdout=%s stderr=%s" % (so[-2000:], se[-2000:]))
        self.assertIsNotNone(out, "no JSON on stdout: %r / %r" % (so[-2000:], se[-2000:]))
        self.assertEqual(se.strip(), "", "unexpected stderr: %s" % se[-2000:])
        return out

    def last_report(self):
        self.assertTrue(HUB.reports, "no report reached the fake hub")
        r = HUB.reports[-1]
        self.assertIsNotNone(r["json"], "report body is not JSON: %r" % r.get("json_error"))
        return r

    def assert_report_shape(self, rep):
        self.assertEqual(list(rep.keys()), REPORT_KEYS)
        self.assertIsInstance(rep["device_id"], str)
        self.assertIsInstance(rep["name"], str)
        self.assertIsInstance(rep["computer"], str)
        self.assertEqual(rep["agent_version"], "2.0.12")
        self.assertIsInstance(rep["at"], int)
        self.assertIsInstance(rep["since"], int)
        self.assertLessEqual(rep["since"], rep["at"])
        self.assertIn(rep["state"], STATES)
        self.assertIsInstance(rep["detail"], str)
        self.assertEqual(list(rep["syncthing"].keys()), SYNCTHING_KEYS)
        self.assertIsInstance(rep["syncthing"]["running"], bool)
        self.assertIsInstance(rep["syncthing"]["version"], str)
        self.assertIsInstance(rep["syncthing"]["uptime_s"], int)
        self.assertIsInstance(rep["syncthing"]["server_connected"], bool)
        self.assertIsInstance(rep["folders"], list)
        for fo in rep["folders"]:
            self.assertEqual(list(fo.keys()), FOLDER_KEYS)
            self.assertIsInstance(fo["need_files"], int)
            self.assertIsInstance(fo["need_bytes"], int)
            self.assertIsInstance(fo["pull_errors"], int)
            self.assertIsInstance(fo["error"], str)
            self.assertTrue(fo["server_completion"] is None or isinstance(fo["server_completion"], (int, float)))
            self.assertEqual(list(fo["upload"].keys()), UPLOAD_KEYS)
            self.assertEqual(list(fo["download"].keys()), DOWNLOAD_KEYS)
            for blk in (fo["upload"], fo["download"]):
                for k, v in blk.items():
                    if k == "pct":
                        self.assertTrue(v is None or (isinstance(v, (int, float)) and 0 <= v <= 100), blk)
                    else:
                        self.assertIsInstance(v, int)
                        self.assertGreaterEqual(v, 0)
        prog = rep["progress"]
        self.assertEqual(list(prog.keys()), PROGRESS_KEYS)
        for k in ("upload_items", "upload_bytes", "upload_rate_bps", "download_items", "download_bytes",
                  "download_rate_bps"):
            self.assertIsInstance(prog[k], int)
        for k in ("upload_pct", "download_pct"):
            self.assertTrue(prog[k] is None or (isinstance(prog[k], (int, float)) and 0 <= prog[k] <= 100), prog)
        for k in ("upload_eta_s", "download_eta_s"):
            self.assertTrue(prog[k] is None or (isinstance(prog[k], int) and prog[k] >= 1), prog)
        self.assertIsInstance(rep["errors"], list)
        self.assertLessEqual(len(rep["errors"]), 10)
        for e in rep["errors"]:
            self.assertIsInstance(e, str)
            self.assertLessEqual(len(e), 300)
        self.assertIsInstance(rep["disk_free_gb"], dict)
        for k, v in rep["disk_free_gb"].items():
            self.assertRegex(k, r"^[A-Z]:$")
            self.assertIsInstance(v, (int, float))


class TestStates(OnceBase):
    def test_idle_and_exact_report_shape(self):
        base, home = self.home()
        out = self.once(base, home)
        self.assertEqual(out["state"], "idle")
        self.assertEqual(out["detail"], "All synced")
        self.assertEqual(out["tooltip"], "Home Cloud: All synced")
        self.assertEqual(out["hub"]["status"], 200)
        r = self.last_report()
        self.assertEqual(r["x_hub"], "1")
        self.assertTrue(r["ctype"].startswith("application/json"))
        self.assertFalse(r["raw"].startswith(b"\xef\xbb\xbf"))
        rep = r["json"]
        self.assert_report_shape(rep)
        self.assertEqual(rep["device_id"], c.OWN_ID)
        self.assertEqual(rep["name"], "home-pc")
        self.assertEqual(rep["computer"], os.environ["COMPUTERNAME"])
        self.assertEqual(rep["state"], "idle")
        self.assertEqual(rep["detail"], "All synced")
        self.assertEqual(rep["syncthing"], {"running": True, "version": "v2.1.7", "uptime_s": 3600,
                                            "server_connected": True})
        self.assertEqual([fo["id"] for fo in rep["folders"]], ["apps", "files"])
        self.assertEqual(rep["folders"][1], {"id": "files", "state": "idle", "need_files": 0, "need_bytes": 0,
                                             "server_completion": 100, "pull_errors": 0, "error": "",
                                             "upload": IDLE_UP, "download": IDLE_DOWN,
                                             "sequence": 5})                 # v2: db/status sequence (H12 insync)
        self.assertEqual(rep["errors"], [])
        self.assertIn("C:", rep["disk_free_gb"])
        self.assertEqual(rep["progress"], IDLE_PROGRESS)
        self.assertEqual(out["report"], rep)
        self.assertEqual(out["progress"], IDLE_PROGRESS)
        self.assertEqual(out["icon"], "idle")
        # every Syncthing call carried the key and went to 127.0.0.1
        for q in ST.requests:
            if not q["path"].startswith("/rest/noauth/"):
                self.assertTrue(q["has_key"], q)
            self.assertEqual(q["host"], "127.0.0.1:%d" % c.PORT_FAKE_ST)
        st = c.read_json(os.path.join(home, "state.json"))      # asserts no BOM
        self.assertEqual(st["state"], "idle")

    def test_syncing_with_bytes_left(self):
        ST.state["db_status"]["files"].update(state="syncing", needFiles=12, needBytes=38 * MB, needTotalItems=12)
        base, home = self.home()
        out = self.once(base, home)
        self.assertEqual(out["state"], "syncing")
        self.assertEqual(out["detail"], "Syncing - 12 files, 38 MB left")
        rep = self.last_report()["json"]
        self.assert_report_shape(rep)
        fo = rep["folders"][1]
        self.assertEqual((fo["state"], fo["need_files"], fo["need_bytes"]), ("syncing", 12, 38 * MB))

    def test_syncing_sending_to_server(self):
        ST.state["completion"]["files"].update(completion=90.04, needBytes=120 * MB, needItems=40)
        base, home = self.home()
        out = self.once(base, home)
        self.assertEqual(out["state"], "syncing")
        self.assertEqual(out["detail"], "Sending to server - 120 MB left")
        rep = self.last_report()["json"]
        self.assertEqual(rep["folders"][1]["server_completion"], 90.0)

    def test_syncing_while_scanning(self):
        ST.state["db_status"]["apps"]["state"] = "scanning"
        base, home = self.home()
        out = self.once(base, home)
        self.assertEqual((out["state"], out["detail"]), ("syncing", "Checking for changes"))

    def test_error_from_pull_errors(self):
        ST.state["db_status"]["files"].update(pullErrors=3)
        ST.state["folder_errors"]["files"] = [
            {"path": "docs\\report.docx", "error": "opening temp file: Access is denied."},
            {"path": "big.bin", "error": "insufficient space"},
            {"path": "x.txt", "error": "file modified but not rescanned; will try again later"}]
        base, home = self.home()
        out = self.once(base, home)
        self.assertEqual(out["state"], "error")
        self.assertEqual(out["detail"], "Some files can't sync (3 in Files)")
        rep = self.last_report()["json"]
        self.assert_report_shape(rep)
        self.assertEqual(rep["state"], "error")
        self.assertEqual(rep["folders"][1]["pull_errors"], 3)
        self.assertIn("Files: 3 files can't sync", rep["errors"])
        self.assertIn("Files: docs\\report.docx: opening temp file: Access is denied.", rep["errors"])

    def test_error_from_folder_error(self):
        ST.state["db_status"]["apps"].update(state="error", error="folder marker missing (this indicates potential data loss)")
        base, home = self.home()
        out = self.once(base, home)
        self.assertEqual(out["state"], "error")
        self.assertEqual(out["detail"], "Problem with folder Apps: folder marker missing (this indicates potential data loss)")
        self.assertEqual(self.last_report()["json"]["folders"][0]["error"],
                         "folder marker missing (this indicates potential data loss)")

    def test_error_folder_not_in_syncthing(self):
        ST.state["config_folders"] = [x for x in ST.state["config_folders"] if x["id"] != "apps"]
        base, home = self.home()
        out = self.once(base, home)
        self.assertEqual(out["state"], "error")
        self.assertIn("'apps' is not set up in Syncthing", out["detail"])

    def test_server_disconnected_short_is_not_error(self):
        ST.state["connections"][c.SERVER_ID].update(connected=False)
        base, home = self.home()
        out = self.once(base, home)
        self.assertEqual((out["state"], out["detail"]), ("syncing", "Connecting to the server (asus)"))
        st = c.read_json(os.path.join(home, "state.json"))
        self.assertGreater(st["server_disc_since"], 0)
        self.assertFalse(self.last_report()["json"]["syncthing"]["server_connected"])

    def test_server_disconnected_over_120s_via_state_file(self):
        ST.state["connections"][c.SERVER_ID].update(connected=False)
        ST.state["last_dial"] = {"tcp://100.85.250.28:22000": {"when": "2026-12-06T21:27:22Z",
                                                                "error": "dial tcp 100.85.250.28:22000: i/o timeout"}}
        t = now()
        base, home = self.home(state={"server_disc_since": t - 200, "server_disc_seen": t - 5})
        out = self.once(base, home)
        self.assertEqual(out["state"], "error")
        self.assertEqual(out["detail"], SERVER_DOWN_TEXT)
        rep = self.last_report()["json"]
        self.assertEqual(rep["detail"], SERVER_DOWN_TEXT)
        self.assertTrue(any(e.startswith("Server asus not connected since") and "i/o timeout" in e
                            for e in rep["errors"]), rep["errors"])

    def test_server_disconnected_old_since_after_gap_resets(self):
        ST.state["connections"][c.SERVER_ID].update(connected=False)
        t = now()
        # last observation 400 s ago: the agent was not running, so the clock restarts (no false alarm at boot)
        base, home = self.home(state={"server_disc_since": t - 3600, "server_disc_seen": t - 400})
        out = self.once(base, home)
        self.assertEqual(out["state"], "syncing")
        st = c.read_json(os.path.join(home, "state.json"))
        self.assertGreaterEqual(st["server_disc_since"], t)

    def test_server_disconnected_over_120s_via_injected_clock(self):
        ST.state["connections"][c.SERVER_ID].update(connected=False)
        base, home = self.home()
        t0 = 1765030000
        seen = []
        for dt in (0, 50, 100, 130):
            out = self.once(base, home, extra_env={"HOMECLOUD_AGENT_NOW": str(t0 + dt)})
            seen.append(out["state"])
            rep = self.last_report()["json"]
            self.assertEqual(rep["at"], t0 + dt)
        self.assertEqual(seen, ["syncing", "syncing", "syncing", "error"])
        self.assertEqual(out["detail"], SERVER_DOWN_TEXT)
        self.assertEqual(out["since"], t0 + 130)
        st = c.read_json(os.path.join(home, "state.json"))
        self.assertEqual(st["server_disc_since"], t0)

    def test_needs_you_from_hub_reply(self):
        HUB.report_reply = {"ok": True, "open_questions": 2, "notify": [], "actions": []}
        base, home = self.home()
        out = self.once(base, home)
        self.assertEqual(out["state"], "needs_you")
        self.assertEqual(out["open_questions"], 2)
        self.assertEqual(out["detail"], "Home Cloud needs you - see Messages (2)")
        self.assertEqual(self.last_report()["json"]["state"], "idle")    # computed before the reply
        out2 = self.once(base, home)
        self.assertEqual(self.last_report()["json"]["state"], "needs_you")  # remembered for the next report
        self.assertEqual(out2["state"], "needs_you")
        HUB.report_reply = {"ok": True, "open_questions": 0}
        out3 = self.once(base, home)
        self.assertEqual(out3["state"], "idle")

    def test_needs_you_overrides_syncing_and_errors_but_not_syncthing_down(self):
        HUB.report_reply = {"ok": True, "open_questions": 1}
        ST.state["db_status"]["files"].update(needFiles=3, needBytes=5 * MB)
        base, home = self.home()
        self.assertEqual(self.once(base, home)["state"], "needs_you")
        ST.state["db_status"]["files"].update(pullErrors=1)
        self.assertEqual(self.once(base, home)["state"], "needs_you")
        base2, home2 = self.home(gui_port=c.PORT_CLOSED, state={"open_questions": 1})
        out = self.once(base2, home2)
        self.assertEqual((out["state"], out["detail"]), ("error", "Syncthing is not running on this PC"))

    def test_paused(self):
        ST.state["connections"][c.SERVER_ID].update(connected=False, paused=True)
        base, home = self.home()
        out = self.once(base, home)
        self.assertEqual((out["state"], out["detail"]), ("paused", "Syncing is paused"))
        self.assertEqual(self.last_report()["json"]["state"], "paused")

    def test_paused_all_folders(self):
        for x in ST.state["config_folders"]:
            x["paused"] = True
        base, home = self.home()
        out = self.once(base, home)
        self.assertEqual(out["state"], "paused")
        self.assertEqual([fo["state"] for fo in self.last_report()["json"]["folders"]], ["paused", "paused"])

    def test_hub_unreachable_short_is_not_error(self):
        base, home = self.home(hub_port=c.PORT_CLOSED)
        out = self.once(base, home)
        self.assertEqual(out["state"], "idle")
        self.assertEqual(out["hub"]["result"], "fail")
        self.assertEqual(out["hub"]["status"], 0)
        st = c.read_json(os.path.join(home, "state.json"))
        self.assertGreater(st["hub_fail_since"], 0)
        self.assertTrue(st["hub_last_error"])

    def test_hub_unreachable_over_120s(self):
        t = now()
        base, home = self.home(hub_port=c.PORT_CLOSED, state={"hub_fail_since": t - 300, "hub_fail_seen": t - 15})
        out = self.once(base, home)
        self.assertEqual(out["state"], "error")
        self.assertEqual(out["detail"], "Can't reach Home Cloud on asus. Files still sync.")

    def test_hub_unreachable_hides_stale_needs_you(self):
        t = now()
        base, home = self.home(hub_port=c.PORT_CLOSED, state={"hub_fail_since": t - 300, "hub_fail_seen": t - 15,
                                                               "open_questions": 3})
        self.assertEqual(self.once(base, home)["state"], "error")

    def test_unknown_device_403(self):
        HUB.report_status = 403
        HUB.report_reply = {"ok": False, "error": "unknown device"}
        base, home = self.home()
        out = self.once(base, home)
        self.assertEqual(out["state"], "error")
        self.assertEqual(out["detail"], NOT_JOINED_TEXT)
        self.assertEqual(out["hub"], {"status": 403, "result": "not_joined", "error": "unknown device"})
        self.assertTrue(c.read_json(os.path.join(home, "state.json"))["not_joined"])
        # next report is accepted again -> the error clears
        HUB.report_status = 200
        HUB.report_reply = {"ok": True, "open_questions": 0}
        out = self.once(base, home)
        self.assertEqual(out["state"], "idle")

    def test_other_403_is_a_hub_failure_not_unjoined(self):
        HUB.report_status = 403
        HUB.report_reply = {"ok": False, "error": "forbidden host"}
        base, home = self.home()
        out = self.once(base, home)
        self.assertEqual(out["hub"]["result"], "fail")
        self.assertEqual(out["state"], "idle")

    def test_syncthing_down_and_keeper_disabled(self):
        base, home = self.home(gui_port=c.PORT_CLOSED)
        out = self.once(base, home)
        self.assertEqual((out["state"], out["detail"]), ("error", "Syncthing is not running on this PC"))
        rep = self.last_report()["json"]
        self.assert_report_shape(rep)
        self.assertFalse(rep["syncthing"]["running"])
        self.assertEqual([(fo["id"], fo["state"], fo["server_completion"]) for fo in rep["folders"]],
                         [("apps", "unknown", None), ("files", "unknown", None)])
        # H11: nothing is known while Syncthing is down -> zeros and pct null, never a false "100 %"
        for fo in rep["folders"]:
            self.assertEqual(fo["upload"], {"need_items": 0, "need_bytes": 0, "need_deletes": 0, "pct": None})
            self.assertEqual(fo["download"], {"need_items": 0, "need_bytes": 0, "pct": None})
        self.assertEqual(rep["progress"]["upload_pct"], None)
        self.assertEqual(rep["progress"]["download_pct"], None)
        self.assertEqual(out["progress"], rep["progress"])
        self.assertEqual(out["icon"], "error")

    def test_syncthing_rejects_key(self):
        base, home = self.home(apikey="wrong-key-123456")
        out = self.once(base, home)
        self.assertEqual(out["state"], "error")
        self.assertIn("refused the agent's key", out["detail"])

    def test_system_error_recent_and_old(self):
        ST.state["system_errors"] = [{"when": f._iso(time.time() - 30), "message": "Error on folder \"Files\": disk full"}]
        base, home = self.home()
        out = self.once(base, home)
        self.assertEqual(out["state"], "error")
        self.assertEqual(out["detail"], 'Sync program error: Error on folder "Files": disk full')
        ST.state["system_errors"] = [{"when": f._iso(time.time() - 7200), "message": "old listener problem"}]
        out = self.once(base, home)
        self.assertEqual(out["state"], "idle")
        self.assertIn("Syncthing: old listener problem", self.last_report()["json"]["errors"])

    def test_errors_list_limits(self):
        ST.state["db_status"]["files"].update(pullErrors=50)
        ST.state["folder_errors"]["files"] = [{"path": "f%02d.txt" % i, "error": "E" * 500} for i in range(50)]
        base, home = self.home()
        self.once(base, home)
        rep = self.last_report()["json"]
        self.assert_report_shape(rep)
        self.assertEqual(len(rep["errors"]), 10)
        self.assertTrue(all(len(e) <= 300 for e in rep["errors"]))

    def test_missing_client_json(self):
        base, home = self.home()
        os.remove(os.path.join(home, "client.json"))
        out = self.once(base, home, expect_rc=2)
        self.assertEqual(out["state"], "error")
        self.assertIn("client.json is missing", out["detail"])
        self.assertEqual(HUB.reports, [])

    def test_client_json_with_bom_and_extra_folder(self):
        base, home = self.home()
        cfg = c.read_json(os.path.join(home, "client.json"))
        cfg["folders"]["apps"] = None
        cfg["apps_root"] = None
        cfg["folders"]["extra"] = {"Tools": "C:\\x\\tools"}
        ST.state["config_folders"].append({"id": "app-tools", "label": "Tools", "path": "C:\\x\\tools\\",
                                           "paused": False, "devices": [{"deviceID": c.SERVER_ID}]})
        ST.state["db_status"]["app-tools"] = {"state": "idle", "needFiles": 0, "needBytes": 0, "pullErrors": 0,
                                              "error": ""}
        ST.state["completion"]["app-tools"] = {"completion": 100, "needBytes": 0, "remoteState": "valid"}
        c.write_json(os.path.join(home, "client.json"), cfg, bom=True)
        out = self.once(base, home)
        self.assertEqual(out["state"], "idle")
        self.assertEqual([fo["id"] for fo in self.last_report()["json"]["folders"]], ["files", "app-tools"])

    def test_gui_must_be_local(self):
        base, home = self.home(extra_cfg={"gui": "192.168.1.20:8384"})
        out = self.once(base, home, expect_rc=2)
        self.assertEqual(out["state"], "error")
        self.assertIn("must be a local address", out["detail"])


class TestProgress(OnceBase):
    """H11: per-folder upload/download blocks and the top-level progress block, exact, in -Once and at the hub."""

    def run_progress(self, **kw):
        base, home = self.home(**kw)
        out = self.once(base, home)
        rep = self.last_report()["json"]
        self.assert_report_shape(rep)
        self.assertEqual(out["report"], rep)
        self.assertEqual(out["progress"], rep["progress"])
        return out, rep

    def test_exact_progress_json_byte_weighted(self):
        ST.state["completion"]["apps"].update(completion=62.0, needItems=12, needBytes=38 * MB, needDeletes=0,
                                              globalBytes=100 * MB, globalItems=50)
        ST.state["completion"]["files"].update(completion=100, needItems=0, needBytes=0, needDeletes=0,
                                               globalBytes=300 * MB, globalItems=200)
        ST.state["db_status"]["apps"].update(globalBytes=100 * MB, globalTotalItems=50)
        ST.state["db_status"]["files"].update(state="syncing", needFiles=3, needBytes=5 * MB, needTotalItems=3,
                                              globalBytes=300 * MB, globalTotalItems=200)
        out, rep = self.run_progress()
        apps, files = rep["folders"]
        self.assertEqual(apps["upload"], {"need_items": 12, "need_bytes": 38 * MB, "need_deletes": 0, "pct": 62.0})
        self.assertEqual(apps["download"], {"need_items": 0, "need_bytes": 0, "pct": 100.0})
        self.assertEqual(files["upload"], {"need_items": 0, "need_bytes": 0, "need_deletes": 0, "pct": 100.0})
        self.assertEqual(files["download"], {"need_items": 3, "need_bytes": 5 * MB, "pct": 98.3})   # 295/300
        # totals are byte-weighted across folders: upload 1 - 38/400 = 90.5 %, download 1 - 5/400 = 98.75 -> 98.7
        self.assertEqual(rep["progress"], {
            "upload_items": 12, "upload_bytes": 38 * MB, "upload_pct": 90.5, "upload_rate_bps": 0, "upload_eta_s": None,
            "download_items": 3, "download_bytes": 5 * MB, "download_pct": 98.7, "download_rate_bps": 0,
            "download_eta_s": None})
        # raw JSON: the H11 key order, and null (not 0) for an unknown time left
        raw = self.last_report()["raw"].decode("utf-8")
        self.assertIn('"progress":{"upload_items":12,"upload_bytes":%d,"upload_pct":90.5,"upload_rate_bps":0,'
                      '"upload_eta_s":null,"download_items":3,' % (38 * MB), raw)
        self.assertIn('"upload":{"need_items":12,"need_bytes":%d,"need_deletes":0,"pct":62}' % (38 * MB), raw)
        # v2 (U13): the cloud-drive blocks follow "progress"
        self.assertIn('"download_rate_bps":0,"download_eta_s":null},"keep":', raw)
        self.assertTrue(raw.rstrip().endswith('}},"review":[]}'), raw[-200:])     # 2.0.12: the review files last
        # one -Once cycle has a single sample: no rate yet -> "estimating..."; upload wins the ring
        self.assertEqual((out["state"], out["detail"]), ("syncing", "Syncing - 3 files, 5 MB left"))
        self.assertEqual(out["icon"], "up:90")
        self.assertEqual(out["tooltip"], "Uploading 12 files - 38 MB left - 90% - estimating...")
        self.assertLessEqual(len(out["tooltip"]), 63)

    def test_download_only_ring(self):
        ST.state["db_status"]["files"].update(state="syncing", needFiles=7, needBytes=20 * MB, needTotalItems=7,
                                              globalBytes=80 * MB)
        out, rep = self.run_progress()
        self.assertEqual(rep["folders"][1]["download"], {"need_items": 7, "need_bytes": 20 * MB, "pct": 75.0})
        self.assertEqual(rep["progress"]["download_pct"], 75.0)
        self.assertEqual(rep["progress"]["upload_pct"], 100)
        self.assertEqual(out["icon"], "down:75")
        self.assertEqual(out["tooltip"], "Downloading 7 files - 20 MB left - 75% - estimating...")

    def test_unknown_sides_are_null_not_100(self):
        ST.state["config_folders"][0]["paused"] = True                       # apps paused: nothing fetched
        ST.state["completion"]["files"].update(remoteState="notSharing", completion=0, needBytes=5 * MB, needItems=2)
        out, rep = self.run_progress()
        apps, files = rep["folders"]
        self.assertEqual(apps["state"], "paused")
        self.assertEqual(apps["upload"], {"need_items": 0, "need_bytes": 0, "need_deletes": 0, "pct": None})
        self.assertEqual(apps["download"], {"need_items": 0, "need_bytes": 0, "pct": None})
        self.assertEqual(files["upload"], {"need_items": 0, "need_bytes": 0, "need_deletes": 0, "pct": None})
        self.assertEqual(files["download"], {"need_items": 0, "need_bytes": 0, "pct": 100})
        self.assertEqual(rep["progress"]["upload_pct"], None)
        self.assertEqual(rep["progress"]["upload_items"], 0)
        self.assertEqual(rep["progress"]["download_pct"], 100)
        self.assertEqual(out["icon"], "idle")

    def test_server_not_connected_real_shape_no_ring(self):
        # the exact db/completion answer of the real Syncthing 2.1.7 for a server device that never connected
        ST.state["connections"][c.SERVER_ID].update(connected=False)
        ST.state["completion"]["apps"] = {"completion": 0, "globalBytes": 306000, "globalItems": 3, "needBytes": 306000,
                                          "needDeletes": 0, "needItems": 3, "remoteState": "unknown", "sequence": 0}
        out, rep = self.run_progress()
        self.assertEqual(rep["folders"][0]["upload"], {"need_items": 3, "need_bytes": 306000, "need_deletes": 0,
                                                       "pct": 0.0})
        self.assertEqual((rep["progress"]["upload_items"], rep["progress"]["upload_bytes"],
                          rep["progress"]["upload_pct"], rep["progress"]["upload_eta_s"]), (3, 306000, 0.0, None))
        self.assertEqual(out["detail"], "Connecting to the server (asus)")
        self.assertEqual(out["icon"], "syncing")              # files are waiting, not moving: no ring
        self.assertEqual(out["tooltip"], "Home Cloud: Connecting to the server (asus)")

    def test_deletes_only_and_fallback_to_syncthing_completion(self):
        ST.state["completion"]["apps"].update(completion=95, needDeletes=4, needBytes=0, needItems=0,
                                              globalBytes=10 * MB)
        ST.state["completion"]["files"].update(completion=37.46, needBytes=1 * MB, needItems=1, globalBytes=0)
        out, rep = self.run_progress()
        apps, files = rep["folders"]
        self.assertEqual(apps["upload"], {"need_items": 0, "need_bytes": 0, "need_deletes": 4, "pct": 99.9})
        self.assertEqual(files["upload"], {"need_items": 1, "need_bytes": 1 * MB, "need_deletes": 0, "pct": 37.4})
        self.assertEqual(rep["progress"]["upload_pct"], 90.0)           # 1 - 1 MB / 10 MB
        self.assertEqual(rep["progress"]["upload_items"], 1)
        self.assertEqual(out["detail"], "Sending to server - 1 MB left")
        self.assertEqual(out["icon"], "up:90")
        self.assertEqual(out["tooltip"], "Uploading 1 file - 1 MB left - 90% - estimating...")


class TestNotify(OnceBase):
    def test_notify_shown_once_and_remembered(self):
        HUB.report_reply = {"ok": True, "open_questions": 1, "notify": [
            {"id": "m-1", "title": "Home Cloud needs you", "text": "Should I restart sync on home-pc?",
             "url": "http://asus:8790/#chat"},
            {"id": "m-2", "title": "", "text": "Fixed: Syncthing restarted", "url": "javascript:alert(1)"},
            {"id": "m-1", "title": "dup", "text": "dup", "url": "http://asus:8790/#chat"}]}
        base, home = self.home()
        out = self.once(base, home)
        self.assertEqual(out["notified"], ["m-1", "m-2"])
        st = c.read_json(os.path.join(home, "state.json"))
        self.assertEqual(st["shown_notify"], ["m-1", "m-2"])
        log = c.rt(os.path.join(home, "agent.log"))
        self.assertIn("Message m-1: Home Cloud needs you - Should I restart sync on home-pc?", log)
        self.assertIn("Message m-2: Home Cloud - Fixed: Syncthing restarted", log)
        out = self.once(base, home)
        self.assertEqual(out["notified"], [])

    def test_notify_ids_capped_at_200(self):
        old = ["old-%03d" % i for i in range(199)]
        HUB.report_reply = {"ok": True, "notify": [{"id": "n-%d" % i, "title": "t", "text": "x"} for i in range(3)]}
        base, home = self.home(state={"shown_notify": old})
        out = self.once(base, home)
        self.assertEqual(out["notified"], ["n-0", "n-1", "n-2"])
        st = c.read_json(os.path.join(home, "state.json"))
        self.assertEqual(len(st["shown_notify"]), 200)
        self.assertEqual(st["shown_notify"][-3:], ["n-0", "n-1", "n-2"])
        self.assertEqual(st["shown_notify"][0], "old-002")


class TestActions(OnceBase):
    def test_whitelist_and_results(self):
        acts = [
            {"id": "a-1", "action": "ping", "args": {}},
            {"id": "a-2", "action": "rescan", "args": {"folder": "files"}},
            {"id": "a-3", "action": "rescan", "args": {}},
            {"id": "a-4", "action": "pause-all", "args": {}},
            {"id": "a-5", "action": "resume-all", "args": {}},
            {"id": "a-6", "action": "restart-sync", "args": {}},
            {"id": "a-7", "action": "start-sync", "args": {}},
            {"id": "a-8", "action": "format-disk", "args": {"cmd": "del C:\\*"}},
            {"id": "a-9", "action": "PING", "args": {}},
            {"id": "a-10", "action": "rescan", "args": {"folder": "../../etc"}},
            {"id": "a-11", "action": "run", "args": {"command": "Get-ChildItem C:\\"}},
            {"id": "a-12", "action": None},
        ]
        HUB.report_reply = {"ok": True, "open_questions": 0, "notify": [], "actions": acts}
        base, home = self.home()
        out = self.once(base, home)
        res = {r["json"]["id"]: r["json"] for r in HUB.results}
        self.assertEqual(sorted(res), sorted("a-%d" % i for i in range(1, 13)))
        for r in HUB.results:
            self.assertEqual(r["x_hub"], "1")
            self.assertEqual(list(r["json"].keys()), RESULT_KEYS)
            self.assertEqual(r["json"]["device_id"], c.OWN_ID)
            self.assertIsInstance(r["json"]["ok"], bool)
            self.assertIsInstance(r["json"]["output"], str)
        self.assertTrue(res["a-1"]["ok"])
        self.assertTrue(res["a-1"]["output"].startswith("pong from home-pc"))
        for i in (2, 3, 4, 5, 6, 7):
            self.assertTrue(res["a-%d" % i]["ok"], res["a-%d" % i])
        self.assertEqual(res["a-7"]["output"], "Syncthing is already running")
        for i in (8, 9, 12):
            self.assertEqual(res["a-%d" % i], {"device_id": c.OWN_ID, "id": "a-%d" % i, "ok": False,
                                               "output": "action not allowed"})
        # 2.0.12: "run" is a remote-access action; without the hub's remote_access in the reply the PC refuses it
        self.assertFalse(res["a-11"]["ok"])
        self.assertIn("remote access is switched off", res["a-11"]["output"])
        self.assertFalse(res["a-10"]["ok"])
        self.assertIn("unknown folder", res["a-10"]["output"])
        posts = [(p["path"], p["query"]) for p in ST.posts()]
        self.assertIn(("/rest/db/scan", {"folder": "files"}), posts)
        self.assertEqual(posts.count(("/rest/db/scan", {"folder": "files"})), 2)
        self.assertIn(("/rest/db/scan", {"folder": "apps"}), posts)
        self.assertIn(("/rest/system/pause", {}), posts)
        self.assertIn(("/rest/system/resume", {}), posts)
        self.assertIn(("/rest/system/restart", {}), posts)
        self.assertEqual(len(posts), 6, posts)        # nothing else was POSTed to Syncthing
        self.assertEqual([a["id"] for a in out["actions"]], ["a-%d" % i for i in range(1, 13)])

    def test_start_sync_when_down_and_keeper_disabled(self):
        HUB.report_reply = {"ok": True, "actions": [{"id": "s-1", "action": "start-sync"},
                                                    {"id": "s-2", "action": "rescan"}]}
        base, home = self.home(gui_port=c.PORT_CLOSED)
        self.once(base, home)
        res = {r["json"]["id"]: r["json"] for r in HUB.results}
        self.assertEqual(res["s-1"]["output"], "Syncthing start is disabled for this agent (-NoSyncthingStart)")
        self.assertFalse(res["s-1"]["ok"])
        self.assertFalse(res["s-2"]["ok"])           # Syncthing is down: the scan request fails, reported as such
        self.assertIn("failed", res["s-2"]["output"])

    def test_diag_filters_secrets_and_is_capped(self):
        base, home = self.home()
        key = c.API_KEY
        st_lines = []
        for i in range(260):
            st_lines.append("2026-12-06 10:%02d:%02d INF normal line %d %s" % (i // 60, i % 60, i, "x" * 1500))
        st_lines += ["2026-12-06 11:00:00 INF GUI apikey=abcdef", "2026-12-06 11:00:01 INF set Password to x",
                     "2026-12-06 11:00:02 INF bearer TOKEN 123", "2026-12-06 11:00:03 INF my secret thing",
                     "2026-12-06 11:00:04 INF header API-Key: zzz", "2026-12-06 11:00:05 INF raw " + key,
                     "2026-12-06 11:00:06 INF last normal line"]
        with open(os.path.join(home, "syncthing.log"), "w", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(st_lines) + "\n")
        with open(os.path.join(home, "agent.log"), "w", encoding="utf-8", newline="\r\n") as fh:
            fh.write("2026-12-06 10:00:00 [INFO] agent ok line\n2026-12-06 10:00:01 [INFO] token=abc\n")
        ts_dir = os.path.join(c.TMP_ROOT, "fakets_" + os.urandom(4).hex())
        c.ensure_dir(ts_dir)
        ts = {"Self": {"HostName": "home-pc", "Online": True, "DNSName": "home-pc.taila43958.ts.net.",
                       "TailscaleIPs": ["100.1.2.3"]},
              "Peer": {"nodekey:aaa": {"HostName": "phone", "DNSName": "phone.taila43958.ts.net.", "Online": False},
                       "nodekey:bbb": {"HostName": "asus", "DNSName": "asus.taila43958.ts.net.", "Online": True,
                                       "LastSeen": "2026-12-06T21:00:00Z", "AuthKey": "tskey-secret"}}}
        with open(os.path.join(ts_dir, "ts.json"), "w", encoding="utf-8") as fh:
            json.dump(ts, fh)
        with open(os.path.join(ts_dir, "tailscale.cmd"), "w", encoding="ascii", newline="\r\n") as fh:
            fh.write('@echo off\ntype "%~dp0ts.json"\n')
        HUB.report_reply = {"ok": True, "actions": [{"id": "d-1", "action": "diag", "args": {}}]}
        self.once(base, home, extra_env={"HOMECLOUD_TAILSCALE_EXE": os.path.join(ts_dir, "tailscale.cmd")})
        r = HUB.results[-1]
        out = r["json"]["output"]
        self.assertTrue(r["json"]["ok"])
        self.assertLessEqual(len(out.encode("utf-8")), 262144)
        self.assertLessEqual(len(r["raw"]), 262144 + 1024)
        import re
        for line in out.splitlines():
            self.assertIsNone(re.search(r"(?i)apikey|api-key|password|token|secret", line), line)
        self.assertNotIn(key, out)
        for section in ("== Home Cloud agent ==", "== Syncthing ==", "== Connections ==", "== Folders ==",
                        "== Disk free (GB) ==", "== Time ==", "== Tailscale ==", "== syncthing.log"):
            self.assertIn(section, out)
        self.assertIn("health: OK", out)
        self.assertIn("version: v2.1.7", out)
        self.assertIn("files (Files): state=idle", out)
        self.assertIn('{"self":{"online":true,"host_name":"home-pc"},"server":{"host_name":"asus","online":true,'
                      '"last_seen":"2026-12-06T21:00:00Z"}}', out)
        self.assertIn("[output truncated to 256 KB]", out)     # the 260 x 1.5 KB log lines push it over the cap

    def test_diag_small_has_agent_log_and_no_tailscale_in_staging(self):
        base, home = self.home()
        with open(os.path.join(home, "agent.log"), "w", encoding="utf-8") as fh:
            fh.write("2026-12-06 10:00:00 [INFO] agent ok line\n2026-12-06 10:00:01 [INFO] password=abc\n")
        HUB.report_reply = {"ok": True, "actions": [{"id": "d-2", "action": "diag"}]}
        env = {"HOMECLOUD_TAILSCALE_EXE": ""}
        self.once(base, home, extra_env=env)
        out = HUB.results[-1]["json"]["output"]
        self.assertIn("agent ok line", out)
        self.assertNotIn("password=abc", out)
        self.assertIn("not checked (staging)", out)
        self.assertIn("== agent.log (last 100 lines, filtered) ==", out)


class TestSelfUpdate(OnceBase):
    def make_new_agent(self, version="2.0.13", break_it=False):
        src = c.rb(c.AGENT_PS1)
        new = src.replace(b"$script:AgentVersion = '2.0.12'", ("$script:AgentVersion = '%s'" % version).encode())
        new = new.replace(b"# The hub (hub.py init) reads", b"# updated copy\r\n# The hub (hub.py init) reads")
        if break_it:
            new += b"\r\nfunction Broken-Thing {\r\n    if ($true) {\r\n"
        return new

    def offer(self, data, version="2.0.13", sha=None):
        HUB.agent_ps1 = data
        HUB.report_reply = {"ok": True, "open_questions": 0,
                            "agent": {"version": version, "sha256": sha or hashlib.sha256(data).hexdigest()}}

    def test_accepts_good_file(self):
        base, home = self.home()
        old = c.rb(os.path.join(home, "agent.ps1"))
        new = self.make_new_agent()
        self.offer(new)
        out = self.once(base, home)
        self.assertEqual(out["update"], {"result": "updated", "reason": "", "version": "2.0.13"})
        self.assertEqual(c.rb(os.path.join(home, "agent.ps1")), new)
        self.assertEqual(c.rb(os.path.join(home, "agent.ps1.prev")), old)
        self.assertFalse(os.path.exists(os.path.join(home, "agent.ps1.new")))
        self.assertIn("/agent/agent.ps1", HUB.gets)
        # the updated file runs and reports its new version
        HUB.report_reply = {"ok": True, "agent": {"version": "2.0.13", "sha256": hashlib.sha256(new).hexdigest()}}
        HUB.gets.clear()
        out = self.once(base, home)
        self.assertEqual(self.last_report()["json"]["agent_version"], "2.0.13")
        self.assertEqual(out["update"]["result"], "none")
        self.assertEqual(HUB.gets, [])

    def test_refuses_bad_sha256(self):
        base, home = self.home()
        old = c.rb(os.path.join(home, "agent.ps1"))
        new = self.make_new_agent()
        self.offer(new, sha=hashlib.sha256(b"something else").hexdigest())
        out = self.once(base, home)
        self.assertEqual(out["update"]["result"], "refused")
        self.assertIn("sha256 mismatch", out["update"]["reason"])
        self.assertEqual(c.rb(os.path.join(home, "agent.ps1")), old)
        self.assertFalse(os.path.exists(os.path.join(home, "agent.ps1.prev")))
        st = c.read_json(os.path.join(home, "state.json"))
        self.assertEqual(st["update_failed_version"], "2.0.13")
        # not downloaded again for 30 minutes
        HUB.gets.clear()
        out = self.once(base, home)
        self.assertEqual(out["update"]["result"], "skipped")
        self.assertEqual(HUB.gets, [])

    def test_refuses_file_that_does_not_parse(self):
        base, home = self.home()
        old = c.rb(os.path.join(home, "agent.ps1"))
        bad = self.make_new_agent(break_it=True)
        self.offer(bad)
        out = self.once(base, home)
        self.assertEqual(out["update"]["result"], "refused")
        self.assertIn("does not parse", out["update"]["reason"])
        self.assertEqual(c.rb(os.path.join(home, "agent.ps1")), old)

    def test_refuses_version_mismatch_and_non_ascii(self):
        base, home = self.home()
        same = self.make_new_agent(version="2.0.12")
        self.offer(same, version="2.0.13")
        out = self.once(base, home)
        self.assertEqual(out["update"]["result"], "refused")
        self.assertIn("file says version 2.0.12", out["update"]["reason"])
        base2, home2 = self.home()
        utf = self.make_new_agent().replace(b"# updated copy", "# updated copy \u2713".encode("utf-8"))
        self.offer(utf)
        out = self.once(base2, home2)
        self.assertEqual(out["update"]["result"], "refused")
        self.assertIn("non-ASCII", out["update"]["reason"])

    def test_not_newer_is_not_downloaded(self):
        base, home = self.home()
        self.offer(self.make_new_agent(version="2.0.12"), version="2.0.12")
        out = self.once(base, home)
        self.assertEqual(out["update"]["result"], "none")
        HUB.report_reply["agent"]["version"] = "1.9.9"
        out = self.once(base, home)
        self.assertEqual(out["update"]["result"], "none")
        self.assertEqual(HUB.gets, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
