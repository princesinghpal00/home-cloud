"""Review regression tests for the agent (fix area "client"):

  money-6     a full trading engine on this PC (e.g. old Reverse Trading started again by its boot task) is a red
              alarm in the tray and is reported to the hub (report.local_engines)
  dataloss-3  a receive-only folder is never shown as "All synced"; unsent local changes make the state needs_you with
              a tray review (keep mine / server copy wins); a clean folder becomes send-receive by itself and the hub
              gets POST /api/pair/review
  security-2  the hub is reached only at a Tailscale (or loopback) address of its name, pinned, with the name as Host
  ux-4        tray ring / tooltip / window show the percent of the current batch; report.progress keeps the H11 value

u10_rv_client.ps1 runs the library checks against a fake Syncthing and a fake hub; the -Once runs check the whole
agent. Ports 19180-19183 (fix-client range), 127.0.0.1 only.
"""
import json
import os
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler

import u10_common as c
import u10_fakes as fk

_RB = int(os.environ.get("HC_U10_RV_PORT_BASE") or "19180")   # v2: a unit's own range (U13: 19320)
PORT_ST = _RB + 0
PORT_HUB = _RB + 1
PORT_ENGINE = _RB + 2
PORT_CLOSED = _RB + 3

ST = None
HUB = None


class FakeEngine:
    """GET /api/status like Reverse Trading: mode engine (standalone), client (client mode) or standby."""

    def __init__(self, port=PORT_ENGINE):
        self.mode = "engine"
        self.gets = 0
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                fake.gets += 1
                if fake.mode == "client":
                    obj = {"ok": True, "mirror": {}, "client_mode": True}
                elif fake.mode == "standby":
                    obj = {"ok": True, "mirror": {}, "engine": {"is_engine": False}}
                else:
                    obj = {"ok": True, "mirror": {"on": True}}
                b = json.dumps(obj).encode()
                self.send_response(200 if self.path.startswith("/api/status") else 404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

        self.httpd = fk._Server(("127.0.0.1", port), H)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def setUpModule():
    global ST, HUB
    ST = fk.FakeSyncthing(PORT_ST).start()
    HUB = fk.FakeHub(PORT_HUB).start()


def tearDownModule():
    ST.stop()
    HUB.stop()


def st_requests(method=None, path_prefix=""):
    with ST.lock:
        return [dict(r) for r in ST.requests if (method is None or r["method"] == method) and r["path"].startswith(path_prefix)]


class TestRvLibrary(unittest.TestCase):
    def setUp(self):
        ST.reset()
        HUB.reset()
        with ST.lock:
            ST.state["config_folders"].append({"id": "odd|id", "label": "Odd", "path": "C:\\x\\odd", "paused": False,
                                               "devices": [{"deviceID": c.OWN_ID}, {"deviceID": c.SERVER_ID}]})
            ST.state["local_changed"] = {"apps": [
                {"name": "mine.txt", "deleted": False, "size": 5, "type": "FILE_INFO_TYPE_FILE"},
                {"name": "gone.txt", "deleted": True, "size": 0, "type": "FILE_INFO_TYPE_FILE"}]}

    def test_library_and_fakes(self):
        base = c.new_tmp_dir("rv lib")
        rc, out, err = c.run_ps(os.path.join(c.HERE, "u10_rv_client.ps1"), base,
                                args=["-AgentPath", c.AGENT_PS1, "-WorkDir", base, "-StPort", str(PORT_ST),
                                      "-HubPort", str(PORT_HUB), "-ApiKey", c.API_KEY], timeout=300)
        results = [json.loads(l) for l in out.splitlines() if l.strip().startswith("{")]
        self.assertEqual(rc, 0, "rc=%s stderr=%s" % (rc, err[-3000:]))
        self.assertEqual(err.strip(), "", err[-3000:])
        self.assertGreaterEqual(len(results), 19, out[-3000:])
        for r in results:
            with self.subTest(r["name"]):
                self.assertTrue(r["ok"], r["detail"])

        # what Syncthing was asked to do
        patches = [(urllib.parse.unquote(r["path"]), json.loads(r["body"].decode())) for r in st_requests("PATCH")]
        self.assertEqual(patches, [("/rest/config/folders/files", {"type": "sendreceive"}),      # clean for 30 s
                                   ("/rest/config/folders/apps", {"type": "sendreceive"}),       # keep mine
                                   ("/rest/config/folders/files", {"type": "sendreceive"}),      # after the revert
                                   ("/rest/config/folders/odd|id", {"type": "sendreceive"})])    # menu command
        self.assertTrue(all(r["has_key"] for r in st_requests("PATCH")))
        reverts = [(r["path"], r["query"]) for r in st_requests("POST", "/rest/db/revert")]
        self.assertEqual(reverts, [("/rest/db/revert", {"folder": "files"})])
        lc = st_requests("GET", "/rest/db/localchanged")
        self.assertEqual([(r["query"]["folder"], r["query"]["perpage"]) for r in lc], [("apps", "15")],
                         "the list is read once and cached for 60 s")

        # what the hub was told (spec 3.6 review results)
        with HUB.lock:
            reviews = list(HUB.reviews)
        got = [(e["json"]["folder"], e["json"]["result"], e["json"]["files"]) for e in reviews]
        self.assertEqual(got, [("files", "clean", 0), ("apps", "mine-win", 2), ("files", "server-wins", 5),
                               ("odd|id", "mine-win", 1), ("host-check", "pending", 0)])
        for e in reviews:
            self.assertEqual(e["x_hub"], "1")
            self.assertEqual(e["json"]["device_id"], "DEV-RV")
            self.assertEqual(e["headers"].get("Host"), "localhost:%d" % PORT_HUB, "the hub name stays the Host header")


class TestRvOnce(unittest.TestCase):
    def setUp(self):
        ST.reset()
        HUB.reset()

    def once(self, extra_cfg=None, extra_env=None):
        cfg = {"hub": "http://localhost:%d/" % PORT_HUB}
        cfg.update(extra_cfg or {})
        base, home, _ = c.make_client_home("rv once", gui_port=PORT_ST, hub_port=PORT_HUB, extra_cfg=cfg)
        rc, out, stdout, stderr = c.run_agent_once(home, base, extra_env=extra_env)
        self.assertEqual(rc, 0, stderr[-2000:])
        self.assertIsNotNone(out, stdout[-2000:])
        return out

    def last_report(self):
        with HUB.lock:
            self.assertTrue(HUB.reports, "no report reached the hub")
            return HUB.reports[-1]

    def test_engine_on_this_pc_is_a_red_alarm(self):
        eng = FakeEngine()
        try:
            out = self.once(extra_env={"HOMECLOUD_TEST_ENGINE_PORTS": "rt=%d" % PORT_ENGINE})
            self.assertEqual(out["state"], "error")
            self.assertTrue(out["detail"].startswith("Reverse Trading runs as a full trading engine on this PC - only "
                                                     "asus may trade."), out["detail"])
            self.assertEqual(out["icon"], "error")
            rep = self.last_report()
            self.assertEqual(rep["json"]["local_engines"], ["rt"])
            self.assertEqual(rep["json"]["state"], "error")
            self.assertIn(out["detail"], rep["json"]["errors"])
            self.assertEqual(rep["headers"].get("Host"), "localhost:%d" % PORT_HUB)
            self.assertGreaterEqual(eng.gets, 1)

            for mode in ("client", "standby"):
                HUB.reset()
                eng.mode = mode
                out = self.once(extra_env={"HOMECLOUD_TEST_ENGINE_PORTS": "rt=%d" % PORT_ENGINE})
                self.assertEqual(out["state"], "idle", mode)
                self.assertNotIn("local_engines", self.last_report()["json"], mode)
        finally:
            eng.stop()

    def test_receive_only_folder_is_not_all_synced(self):
        with ST.lock:
            for fo in ST.state["config_folders"]:
                if fo["id"] == "files":
                    fo["type"] = "receiveonly"
        out = self.once()
        self.assertEqual(out["state"], "syncing")
        self.assertTrue(out["detail"].startswith("Finishing the first sync of Files"), out["detail"])
        fo = {f["id"]: f for f in self.last_report()["json"]["folders"]}
        self.assertIs(fo["files"]["receive_only"], True)
        self.assertEqual(fo["files"]["receive_only_changes"], 0)
        self.assertNotIn("receive_only", fo["apps"])
        self.assertEqual(st_requests("PATCH"), [], "-Once never switches a folder")

        with ST.lock:
            ST.state["db_status"]["files"]["receiveOnlyChangedFiles"] = 2
            ST.state["db_status"]["files"]["receiveOnlyChangedDeletes"] = 1
        out = self.once()
        self.assertEqual(out["state"], "needs_you")
        self.assertTrue(out["detail"].startswith("Files: 3 changes on this PC are not being sent"), out["detail"])
        self.assertEqual({f["id"]: f for f in self.last_report()["json"]["folders"]}["files"]["receive_only_changes"], 3)

    def test_hub_name_that_is_not_on_the_tailnet_gets_nothing(self):
        out = self.once(extra_cfg={"hub": "http://192.0.2.1:%d/" % PORT_CLOSED})
        self.assertEqual(out["hub"]["result"], "fail")
        self.assertEqual(out["hub"]["status"], 0)
        self.assertIn("not to a Tailscale address", out["hub"]["error"])
        with HUB.lock:
            self.assertEqual(HUB.reports, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
