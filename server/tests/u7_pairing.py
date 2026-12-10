"""U7 hub side (hub/pairing.py): join codes, pairing rules, review, remove, H11 progress, routes, CLI.

FakeST stands in for Syncthing; a small fake ctx.agents follows the H5 contract (get(device_id) -> latest report +
report_age_s). No real Syncthing, no network beyond 127.0.0.1:18897.
"""
from __future__ import annotations

import json
import time
import unittest
from pathlib import Path

import u7_support as S
from hub import pairing as P
from hub.testkit import FakeST, TestHub, http, http_json, run_cli


class Clock:
    def __init__(self, t: float = 1_800_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


class FakeAgents:
    """H5 ctx.agents: get(device_id) -> latest report + report_age_s (or None)."""

    def __init__(self):
        self.reports = {}

    def get(self, dev):
        r = self.reports.get(dev)
        return dict(r) if r else None

    def list(self):
        return [dict(r) for r in self.reports.values()]


class FakeChat:
    def __init__(self):
        self.posts = []

    def post(self, sender, kind, text, choices=None, reply_to=None):
        self.posts.append((sender, kind, text))
        return {"ok": True}


class Base(unittest.TestCase):
    def setUp(self):
        S.quiet = True
        self.home = S.fresh_dir("pair")
        self.st = FakeST(S.HUB_ID)
        self.ctx = S.make_ctx(self.home, st=self.st)
        self.clock = Clock()
        self.pg = P.Pairing(self.ctx, clock=self.clock)
        self.ctx.pairing = self.pg
        self.chat = FakeChat()
        self.ctx.chat = self.chat

    def tearDown(self):
        S.remove_dir(self.home)

    def body(self, code, dev=S.PC1, **kw):
        b = {"code": code, "device_id": dev, "name": kw.pop("name", "home-pc"), "computer": "HOME-PC",
             "folders": {"apps": r"C:\Users\x\Desktop\APPLICATIONS", "files": r"C:\Users\x\Cloud", "rt": None,
                         "extra": {}},
             "detect": {"apps_found": ["Hankotrade App"], "rt_mode": "inside", "onedrive_desktop": False,
                        "local_engines_stopped": []}}
        b.update(kw)
        return b

    def devices_file(self) -> dict:
        return json.loads(Path(self.ctx.paths.devices_json).read_text(encoding="utf-8"))


class CodeTests(Base):
    def test_code_format_line_and_store(self):
        r = self.pg.create_code(files=True, apps=True)
        self.assertRegex(r["code"], r"^[A-HJ-NP-Z2-9]{4}-[A-HJ-NP-Z2-9]{4}$")
        # review 2026-12-10 (security-2): the default join line uses asus's MagicDNS name, not the bare "asus"
        self.assertEqual(r["line"], f"irm http://{P.DEFAULT_FQDN}:8790/join/{r['code']}.ps1 | iex")
        self.assertEqual(r["expires_at"], int(self.clock.t + 1800))
        j = json.loads(Path(self.ctx.paths.joins_json).read_text(encoding="utf-8"))
        self.assertEqual(j["schema"], 1)
        rec = j["codes"][r["code"]]
        self.assertEqual((rec["files"], rec["apps"], rec["used_by"]), (True, True, None))
        self.assertEqual(self.pg.code_status(r["code"])["state"], "waiting")

    def test_codes_are_unique_and_avoid_confusable_letters(self):
        codes = {self.pg.create_code()["code"] for _ in range(60)}
        self.assertEqual(len(codes), 60)
        for c in codes:
            self.assertFalse(set(c) & set("01OI"), c)

    def test_public_url_from_config(self):
        d = S.fresh_dir("pub")
        self.addCleanup(S.remove_dir, d)
        ctx = S.make_ctx(d, conf={"hub": {"public_url": "http://127.0.0.1:18895"}}, st=FakeST(S.HUB_ID))
        r = P.Pairing(ctx).create_code()
        self.assertTrue(r["line"].startswith("irm http://127.0.0.1:18895/join/"))

    def test_apps_default_only_when_no_pc_has_apps(self):
        self.assertTrue(self.pg.create_code()["apps"])
        code = self.pg.create_code(files=True, apps=True)["code"]
        self.pg.pair(self.body(code))
        self.assertFalse(self.pg.create_code()["apps"])                 # home-pc has Apps now
        self.assertTrue(self.pg.create_code(apps=True)["apps"])          # explicit wins

    def test_needs_a_folder_and_a_good_apps_path(self):
        with self.assertRaises(P.HttpError) as e:
            self.pg.create_code(files=False, apps=False)
        self.assertEqual(e.exception.status, 400)
        for bad in ("relative\\path", "C:\\a\\..\\b", "C:\\x\ty", "\\\\server\\share"):
            with self.assertRaises(P.HttpError, msg=bad):
                self.pg.create_code(apps=True, apps_path=bad)
        self.assertEqual(self.pg.create_code(apps=True, apps_path=r"C:\Users\me\Desktop\APPLICATIONS")["apps_path"],
                         r"C:\Users\me\Desktop\APPLICATIONS")
        self.assertEqual(self.pg.create_code(apps=False, apps_path=r"C:\x")["apps_path"], "")   # ignored without Apps

    def test_single_use_other_device_refused(self):
        code = self.pg.create_code()["code"]
        self.pg.pair(self.body(code))
        with self.assertRaises(P.HttpError) as e:
            self.pg.pair(self.body(code, dev=S.PC2, name="laptop"))
        self.assertEqual(e.exception.status, 403)
        self.assertIn("already used", e.exception.message)
        st = self.pg.code_status(code)
        self.assertEqual((st["state"], st["device_id"], st["name"]), ("used", S.PC1, "home-pc"))
        self.assertNotIn(S.PC2, self.pg.devices())

    def test_same_device_may_repair_with_its_code(self):
        code = self.pg.create_code()["code"]
        self.pg.pair(self.body(code))
        r = self.pg.pair(self.body(code))
        self.assertTrue(r["rejoin"])
        self.assertEqual({f["pc_type"] for f in r["folders"]}, {"receiveonly"})
        j = json.loads(Path(self.ctx.paths.joins_json).read_text(encoding="utf-8"))
        self.assertEqual(j["codes"][code]["uses"], 2)

    def test_code_expires_after_30_minutes(self):
        code = self.pg.create_code()["code"]
        self.clock.t += 1799
        self.assertEqual(self.pg.code_status(code)["state"], "waiting")
        self.clock.t += 2
        self.assertEqual(self.pg.code_status(code)["state"], "expired")
        with self.assertRaises(P.HttpError) as e:
            self.pg.pair(self.body(code))
        self.assertEqual(e.exception.status, 403)
        self.assertIn("expired", e.exception.message)
        self.assertEqual(self.pg.devices(), {})

    def test_used_code_cannot_repair_after_expiry(self):
        code = self.pg.create_code()["code"]
        self.pg.pair(self.body(code))
        self.clock.t += 1801
        self.assertEqual(self.pg.code_status(code)["state"], "used")
        with self.assertRaises(P.HttpError):
            self.pg.pair(self.body(code))

    def test_old_codes_are_pruned(self):
        old = self.pg.create_code()["code"]
        self.clock.t += 8 * 86400
        self.pg.create_code()
        self.assertEqual(self.pg.code_status(old)["state"], "unknown")

    def test_bad_inputs(self):
        code = self.pg.create_code()["code"]
        cases = [({"code": "nope"}, 400), ({"device_id": "ABC"}, 400), ({"device_id": S.HUB_ID}, 400),
                 ({"code": "ABCD-EFGH"}, 403), ({"folders": "x"}, 400),
                 ({"folders": {"apps": "relative"}}, 400), ({"folders": {}}, 400),
                 ({"folders": {"files": r"C:\c", "extra": {"bad id": r"C:\x"}}}, 400)]
        for over, status in cases:
            with self.subTest(over=over):
                b = self.body(code)
                b.update(over)
                with self.assertRaises(P.HttpError) as e:
                    self.pg.pair(b)
                self.assertEqual(e.exception.status, status)
        self.assertEqual(self.pg.code_status(code)["state"], "waiting")    # nothing consumed the code

    def test_code_without_apps_refuses_apps(self):
        code = self.pg.create_code(files=True, apps=False)["code"]
        with self.assertRaises(P.HttpError) as e:
            self.pg.pair(self.body(code))
        self.assertEqual(e.exception.status, 403)
        b = self.body(code)
        b["folders"]["apps"] = None
        r = self.pg.pair(b)
        self.assertEqual([f["id"] for f in r["folders"]], ["files"])

    def test_syncthing_down_is_503_and_code_kept(self):
        code = self.pg.create_code()["code"]
        self.st.up = False
        with self.assertRaises(P.HttpError) as e:
            self.pg.pair(self.body(code))
        self.assertEqual(e.exception.status, 503)
        self.st.up = True
        self.assertEqual(self.pg.code_status(code)["state"], "waiting")


class PairTests(Base):
    def test_first_pc_seeds_sendreceive(self):
        code = self.pg.create_code()["code"]
        r = self.pg.pair(self.body(code))
        self.assertTrue(r["ok"])
        self.assertEqual(r["server_device_id"], S.HUB_ID)
        self.assertEqual(r["server_name"], "asus")
        self.assertEqual(r["addresses"], ["tcp://asus.taila43958.ts.net:22000", "tcp://100.85.250.28:22000"])
        self.assertEqual(r["folders"], [{"id": "apps", "label": "Apps", "pc_type": "sendreceive"},
                                        {"id": "files", "label": "Files", "pc_type": "sendreceive"}])
        self.assertTrue(r["seed"])
        dev = self.st.cfg_devices[S.PC1]
        self.assertEqual((dev["name"], dev["addresses"], dev["autoAcceptFolders"], dev["introducer"]),
                         ("home-pc", ["dynamic"], False, False))
        for fid in ("apps", "files"):
            self.assertIn({"deviceID": S.PC1}, self.st.cfg_folders[fid]["devices"])
            self.assertEqual(self.st.cfg_folders[fid]["type"], "sendreceive")        # asus side stays sendreceive
        # ignore files were written before the folders were added (FakeST refuses otherwise)
        self.assertEqual((Path(self.ctx.paths.apps_ws) / ".stignore").read_bytes(), S.template_bytes("apps", "local"))
        self.assertEqual((Path(self.ctx.paths.files_ws) / ".stglobalignore").read_bytes(), S.template_bytes("files", "shared"))
        self.assertIn(("dismiss_pending_device", S.PC1), self.st.calls)
        self.assertTrue(any("joined Home Cloud" in p[2] for p in self.chat.posts))

    def test_devices_json_shape_h8(self):
        code = self.pg.create_code()["code"]
        self.pg.pair(self.body(code))
        d = self.devices_file()
        self.assertEqual(d["schema"], 1)
        self.assertIsInstance(d["devices"], dict)
        rec = d["devices"][S.PC1]
        for k in ("name", "computer", "device_id", "folders", "seed", "paired_at"):
            self.assertIn(k, rec)
        self.assertEqual(rec["device_id"], S.PC1)
        self.assertEqual(rec["folders"], {"apps": r"C:\Users\x\Desktop\APPLICATIONS", "files": r"C:\Users\x\Cloud",
                                          "rt": None, "extra": {}})
        self.assertEqual(rec["paired_at"], self.clock.t)
        self.assertNotIn("removed", rec)
        self.assertNotIn("removed_at", rec)

    def test_later_pc_starts_receiveonly(self):
        self.pg.pair(self.body(self.pg.create_code()["code"]))
        r = self.pg.pair(self.body(self.pg.create_code(files=True, apps=False)["code"], dev=S.PC2, name="laptop",
                                   folders={"apps": None, "files": r"C:\Users\y\Cloud", "rt": None, "extra": {}}))
        self.assertFalse(r["seed"])
        self.assertEqual(r["folders"], [{"id": "files", "label": "Files", "pc_type": "receiveonly"}])
        self.assertEqual(self.pg.devices()[S.PC2]["review"], {"files": "pending"})
        self.assertNotIn({"deviceID": S.PC2}, self.st.cfg_folders["apps"]["devices"])

    def test_first_pc_receiveonly_when_server_has_content(self):
        self.ctx.stproc.ensure_base_folders()
        (Path(self.ctx.paths.files_ws) / "already here.txt").write_text("x", encoding="utf-8")
        (Path(self.ctx.paths.apps_ws) / "SERVER-APPS.md").write_text("hub file", encoding="utf-8")
        (Path(self.ctx.paths.apps_ws) / "_server").mkdir()
        r = self.pg.pair(self.body(self.pg.create_code()["code"]))
        types = {f["id"]: f["pc_type"] for f in r["folders"]}
        self.assertEqual(types, {"apps": "sendreceive", "files": "receiveonly"})
        self.assertTrue(r["seed"])

    def test_removed_pc_that_rejoins_is_not_first(self):
        self.pg.pair(self.body(self.pg.create_code()["code"]))
        self.pg.remove(S.PC1)
        r = self.pg.pair(self.body(self.pg.create_code()["code"]))
        self.assertEqual({f["pc_type"] for f in r["folders"]}, {"receiveonly"})
        self.assertFalse(r["rejoin"])           # not in devices.json any more, but it was paired before

    def test_rt_and_extra_folders_created_with_single_ignores(self):
        code = self.pg.create_code()["code"]
        b = self.body(code)
        b["folders"]["rt"] = r"C:\Users\x\Desktop\Reverse Trading APp\Reverse Trading"
        b["folders"]["extra"] = {"app-trading-view-copy": r"D:\Other\Trading View Copy"}
        r = self.pg.pair(b)
        ids = [f["id"] for f in r["folders"]]
        self.assertEqual(ids, ["apps", "files", "rt", "app-trading-view-copy"])
        self.assertEqual(r["folders"][3]["label"], "Trading View Copy")
        rt = Path(self.st.cfg_folders["rt"]["path"])
        ex = Path(self.st.cfg_folders["app-trading-view-copy"]["path"])
        self.assertEqual(rt, Path(self.ctx.paths.rt_ws))
        self.assertEqual(ex, Path(self.ctx.paths.extra_ws) / "Trading View Copy")
        for p in (rt, ex):
            self.assertEqual((p / ".stignore").read_bytes(), S.template_bytes("single", "local"))
            self.assertEqual((p / ".stglobalignore").read_bytes(), S.template_bytes("single", "shared"))
        self.assertEqual(self.st.cfg_folders["rt"]["versioning"]["type"], "simple")
        self.assertEqual(self.st.cfg_folders["rt"]["versioning"]["params"]["keep"], "10")

    def test_rejoin_with_fewer_folders_unshares(self):
        code = self.pg.create_code()["code"]
        self.pg.pair(self.body(code))
        b = self.body(code)
        b["folders"]["apps"] = None
        self.pg.pair(b)
        self.assertNotIn({"deviceID": S.PC1}, self.st.cfg_folders["apps"]["devices"])
        self.assertIn({"deviceID": S.PC1}, self.st.cfg_folders["files"]["devices"])
        self.assertEqual(self.pg.devices()[S.PC1]["folders"]["apps"], None)

    def test_ignored_device_is_unignored_when_it_joins(self):
        self.st.ignore_device(S.PC1, "home-pc")
        self.pg.pair(self.body(self.pg.create_code()["code"]))
        self.assertEqual(self.st.ignored, [])

    def test_name_falls_back_to_computer(self):
        r = self.pg.pair(self.body(self.pg.create_code()["code"], name="bad/name<>", computer="DESKTOP-ABC 1"))
        self.assertEqual(r["name"], "desktop-abc 1")

    def test_addresses_from_config_and_tailscale(self):
        d = S.fresh_dir("addr")
        self.addCleanup(S.remove_dir, d)
        ctx = S.make_ctx(d, conf={"pairing": {"addresses": ["tcp://127.0.0.1:18001", "bad"]}},
                         st=FakeST(S.HUB_ID))
        self.assertEqual(P.Pairing(ctx).server_addresses()["addresses"], ["tcp://127.0.0.1:18001"])
        status = {"Self": {"DNSName": "asus.taila43958.ts.net.", "HostName": "asus",
                           "TailscaleIPs": ["100.85.250.28", "fd7a:115c::1"]}}
        calls = []

        def runner(args, timeout=30):
            calls.append(list(args))
            return 0, json.dumps(status), ""
        self.pg.ts_runner = runner
        a = self.pg.server_addresses()
        self.assertEqual(a["addresses"], ["tcp://asus.taila43958.ts.net:22000", "tcp://100.85.250.28:22000"])
        self.assertEqual((a["fqdn"], a["name"], a["source"]), ("asus.taila43958.ts.net", "asus", "tailscale"))
        self.assertEqual(calls, [["status", "--json"]])            # read-only; never serve/set/up
        self.pg.ts_runner = lambda args, timeout=30: (1, "", "down")
        self.assertEqual(self.pg.server_addresses()["source"], "cached")
        fresh = P.Pairing(self.ctx)                                 # a restarted hub reads the last good answer
        self.assertEqual(fresh.server_addresses()["source"], "cached")

    def test_test_instance_never_runs_real_tailscale(self):
        class Boom:
            def __call__(self, *a, **k):
                raise AssertionError("tailscale must not run in a test instance")
        self.ctx.tsserve.runner = Boom()
        self.assertEqual(self.pg.server_addresses()["source"], "default")

    def test_parse_tailscale_status(self):
        self.assertEqual(P.parse_tailscale_status("", 22000), {})
        self.assertEqual(P.parse_tailscale_status("{bad", 22000), {})
        self.assertEqual(P.parse_tailscale_status(json.dumps({"Self": {"TailscaleIPs": ["10.0.0.1"]}}), 22000), {})
        got = P.parse_tailscale_status(json.dumps({"Self": {"DNSName": "Asus.Tail.ts.net.", "TailscaleIPs": ["100.1.2.3"]}}), 22001)
        self.assertEqual(got["addresses"], ["tcp://asus.tail.ts.net:22001", "tcp://100.1.2.3:22001"])


class ReviewRemoveTests(Base):
    def setUp(self):
        super().setUp()
        self.pg.pair(self.body(self.pg.create_code()["code"]))
        self.pg.pair(self.body(self.pg.create_code(apps=True)["code"], dev=S.PC2, name="laptop"))

    def test_review_records_result_and_type(self):
        r = self.pg.review({"device_id": S.PC2, "folder": "files", "result": "mine-win", "files": 3})
        self.assertTrue(r["ok"])
        rec = self.pg.devices()[S.PC2]
        self.assertEqual(rec["review"]["files"], "mine-win")
        self.assertEqual(rec["review"]["apps"], "pending")
        self.assertEqual(rec["folder_types"], {"apps": "receiveonly", "files": "sendreceive"})
        self.assertEqual(rec["review_files"]["files"], 3)
        self.pg.review({"device_id": S.PC2, "folder": "apps", "result": "pending"})
        self.assertEqual(self.pg.devices()[S.PC2]["folder_types"]["apps"], "receiveonly")

    def test_review_errors(self):
        for body, status in (({"device_id": "x", "folder": "files", "result": "clean"}, 400),
                             ({"device_id": S.PC2, "folder": "files", "result": "maybe"}, 400),
                             ({"device_id": S.PC3, "folder": "files", "result": "clean"}, 404),
                             ({"device_id": S.PC2, "folder": "rt", "result": "clean"}, 404)):
            with self.subTest(body=body):
                with self.assertRaises(P.HttpError) as e:
                    self.pg.review(body)
                self.assertEqual(e.exception.status, status)

    def test_remove_unshares_forgets_and_keeps_history(self):
        r = self.pg.remove(S.PC2)
        self.assertEqual(r["unshared"], ["apps", "files"])
        self.assertNotIn(S.PC2, self.st.cfg_devices)
        for f in self.st.cfg_folders.values():
            self.assertNotIn({"deviceID": S.PC2}, f["devices"])
        self.assertNotIn(S.PC2, self.devices_file()["devices"])
        self.assertIn(S.PC1, self.devices_file()["devices"])
        hist = self.ctx.state.read_jsonl("devices-removed.jsonl")
        self.assertEqual(hist[-1]["device_id"], S.PC2)
        self.assertEqual(hist[-1]["name"], "laptop")
        with self.assertRaises(P.HttpError) as e:
            self.pg.remove(S.PC2)
        self.assertEqual(e.exception.status, 404)

    def test_remove_with_syncthing_down_still_forgets(self):
        self.st.up = False
        r = self.pg.remove(S.PC2)
        self.assertIn("not running", r["syncthing_error"])
        self.assertNotIn(S.PC2, self.pg.devices())


class ProgressTests(Base):
    def setUp(self):
        super().setUp()
        self.agents = FakeAgents()
        self.ctx.agents = self.agents
        self.pg.pair(self.body(self.pg.create_code()["code"]))
        self.st.conns = {S.PC1: {"connected": True, "address": "127.0.0.1:50000", "paused": False}}

    def test_pct_rules(self):
        self.assertEqual(P.pct_of(0, 0, 0), 100.0)
        self.assertEqual(P.pct_of(0, 1000, 0), 100.0)
        self.assertEqual(P.pct_of(250, 1000, 3), 75.0)
        self.assertEqual(P.pct_of(1, 10_000_000, 1), 99.9)          # never 100 while something is left
        self.assertEqual(P.pct_of(0, 1000, 2), 99.9)                 # deletes only
        self.assertEqual(P.pct_of(500, 0, 1), 0.0)

    def test_server_view_upload_and_download(self):
        self.st.db["apps"] = {"state": "syncing", "needFiles": 10, "needDeletes": 2, "needBytes": 30_000_000,
                              "globalBytes": 100_000_000, "globalFiles": 500, "localFiles": 490, "pullErrors": 0}
        self.st.db["files"] = {"state": "idle", "needFiles": 0, "needDeletes": 0, "needBytes": 0, "globalBytes": 50,
                               "globalFiles": 3, "localFiles": 3, "pullErrors": 0}
        self.st.completions[("apps", S.PC1)] = {"completion": 90.0, "needBytes": 4_000_000, "needItems": 4,
                                                "needDeletes": 0, "globalBytes": 100_000_000, "remoteState": "valid"}
        v = self.pg.status(S.PC1)
        p = v["progress"]
        self.assertEqual(p["source"], "server")
        self.assertEqual((p["upload_items"], p["upload_bytes"]), (12, 30_000_000))
        self.assertEqual(p["upload_pct"], 70.0)
        self.assertEqual((p["download_items"], p["download_bytes"]), (4, 4_000_000))
        self.assertEqual(p["download_pct"], 96.0)
        f = {x["id"]: x for x in v["folders"]}
        self.assertEqual(f["apps"]["upload"], {"need_items": 12, "need_bytes": 30_000_000, "need_deletes": 2,
                                               "pct": 70.0})
        self.assertEqual(f["files"]["upload"]["pct"], 100.0)
        self.assertEqual(f["apps"]["server"]["global_files"], 500)
        self.assertTrue(v["connected"])
        self.assertIn("Uploading 12 files, 30 MB left, 70%", v["text"])

    def test_fresh_agent_report_wins_stale_falls_back(self):
        agent_prog = {"upload_items": 3, "upload_bytes": 1000, "upload_pct": 50.0, "upload_rate_bps": 100,
                      "upload_eta_s": 10, "download_items": 0, "download_bytes": 0, "download_pct": 100.0,
                      "download_rate_bps": 0, "download_eta_s": None}
        self.agents.reports[S.PC1] = {"device_id": S.PC1, "progress": agent_prog, "report_age_s": 5,
                                      "state": "syncing", "detail": "Sending", "agent_version": "1.0.0"}
        v = self.pg.status(S.PC1)
        self.assertEqual(v["progress"]["source"], "agent")
        self.assertEqual(v["progress"]["upload_items"], 3)
        self.assertEqual(v["server_view"]["source"], "server")
        self.assertIn("~10 s", v["text"])
        self.agents.reports[S.PC1]["report_age_s"] = 600
        self.assertEqual(self.pg.status(S.PC1)["progress"]["source"], "server")

    def test_status_errors(self):
        with self.assertRaises(P.HttpError) as e:
            self.pg.status("nope")
        self.assertEqual(e.exception.status, 400)
        with self.assertRaises(P.HttpError) as e:
            self.pg.status(S.PC3)
        self.assertEqual(e.exception.status, 404)

    def test_devices_view_totals(self):
        self.st.db["apps"] = {"state": "idle", "needFiles": 1, "needDeletes": 0, "needBytes": 500, "globalBytes": 1000}
        self.st.db["files"] = {"state": "idle", "needFiles": 1, "needDeletes": 0, "needBytes": 500, "globalBytes": 1000}
        v = self.pg.devices_view()
        self.assertEqual(len(v["devices"]), 1)
        self.assertTrue(v["apps_taken"])
        self.assertEqual(v["upload_total"]["items"], 2)
        self.assertEqual(v["upload_total"]["bytes"], 1000)
        self.assertEqual(v["upload_total"]["pct"], 50.0)
        self.assertEqual(v["upload_total"]["source"], "server")

    def test_total_counts_each_folder_once(self):
        # a second PC sharing Files: asus's need for Files is the same number in both rows, counted once
        self.pg.pair(self.body(self.pg.create_code(files=True, apps=False)["code"], dev=S.PC2, name="laptop",
                               folders={"apps": None, "files": r"C:\Users\y\Cloud", "rt": None, "extra": {}}))
        self.st.db["apps"] = {"state": "idle", "needFiles": 3, "needDeletes": 0, "needBytes": 300, "globalBytes": 1000}
        self.st.db["files"] = {"state": "syncing", "needFiles": 2, "needDeletes": 0, "needBytes": 200,
                               "globalBytes": 1000}
        v = self.pg.devices_view()
        rows = {d["device_id"]: d for d in v["devices"]}
        self.assertEqual(rows[S.PC2]["progress"]["upload_bytes"], 200)
        self.assertEqual(rows[S.PC1]["progress"]["upload_bytes"], 500)
        t = v["upload_total"]
        self.assertEqual((t["items"], t["bytes"], t["source"]), (5, 500, "server"))   # not 7 / 700
        self.assertEqual(t["pct"], 75.0)
        # fresh agent reports that know more than asus does yet win the total
        prog = {"upload_items": 40, "upload_bytes": 9000, "upload_pct": 10.0, "upload_eta_s": 30,
                "download_items": 0, "download_bytes": 0, "download_pct": 100.0}
        self.agents.reports[S.PC2] = {"device_id": S.PC2, "progress": prog, "report_age_s": 3}
        t = self.pg.devices_view()["upload_total"]
        self.assertEqual((t["items"], t["bytes"], t["source"], t["eta_s"]), (40, 9000, "agent", 30))

    def test_disconnected_and_synced_texts(self):
        self.st.conns = {}
        self.assertEqual(self.pg.status(S.PC1)["text"], "Not connected")
        self.st.conns = {S.PC1: {"connected": True}}
        self.assertEqual(self.pg.status(S.PC1)["text"], "All synced")


class RenderTests(Base):
    def setUp(self):
        super().setUp()
        S.fake_exe(self.ctx, sha="CD9AEA20AFDA2B9BDBA5AFF2E6AC964ED5C2E741ED4CEB48AD9E1BE096CA7891", size=34802944)

    def test_render_replaces_every_placeholder(self):
        r = self.pg.create_code(files=True, apps=True, apps_path=r"C:\Users\Zoe O'Neil\Desktop\APPLICATIONS")
        rec = self.pg._joins()["codes"][r["code"]]
        text = self.pg.render_join(r["code"], rec)
        self.assertNotIn("__HC_", text)
        text.encode("ascii")
        self.assertIn(f"Code        = '{r['code']}'", text)
        self.assertIn(f"Server      = '{P.DEFAULT_FQDN}:8790'", text)
        self.assertIn("StSha256    = 'CD9AEA20AFDA2B9BDBA5AFF2E6AC964ED5C2E741ED4CEB48AD9E1BE096CA7891'", text)
        self.assertIn("StSize      = '34802944'", text)
        self.assertIn("WantApps    = '1'", text)
        self.assertIn(f"AppsPathB64 = '{S.b64(r['apps_path'])}'", text)
        for ph in P.TEMPLATE_PLACEHOLDERS:
            self.assertIn(ph, S.JOIN_PS1.read_text(encoding="ascii"))

    def test_changed_exe_is_refused(self):
        self.ctx.conf["syncthing"]["sha256"] = "00" * 32
        r = self.pg.create_code()
        with self.assertRaises(P.HttpError) as e:
            self.pg.render_join(r["code"], self.pg._joins()["codes"][r["code"]])
        self.assertEqual(e.exception.status, 503)

    def test_refusal_script_is_harmless(self):
        t = P.Pairing.refusal_script("it's \"bad\"; Remove-Item C:\\ -Recurse $(evil)")
        self.assertIn("Write-Host 'Home Cloud: it''s \"bad\"; Remove-Item C:\\ -Recurse $(evil)' -ForegroundColor Red", t)
        lines = [ln for ln in t.splitlines() if ln and not ln.startswith("#")]
        self.assertTrue(all(ln.startswith("Write-Host '") for ln in lines), lines)


class RouteTests(unittest.TestCase):
    """The HTTP routes on an in-process test hub (FakeST, fake agents, port 18897)."""

    @classmethod
    def setUpClass(cls):
        if not S.port_free(S.INPROC_PORT):
            raise unittest.SkipTest(f"port {S.INPROC_PORT} is busy")
        cls.home = S.fresh_dir("routes")
        cls.st = FakeST(S.HUB_ID)
        cls.hub = TestHub(cls.home, S.INPROC_PORT, st=cls.st, modules=["hub.pairing"],
                          conf={"hub": {"public_url": f"http://127.0.0.1:{S.INPROC_PORT}/"}})
        cls.hub.start()
        S.fake_exe(cls.hub.ctx, sha="CD9AEA20AFDA2B9BDBA5AFF2E6AC964ED5C2E741ED4CEB48AD9E1BE096CA7891", size=34802944)
        cls.pg = cls.hub.ctx.pairing

    @classmethod
    def tearDownClass(cls):
        cls.hub.stop()
        S.remove_dir(cls.home)

    def url(self, path):
        return f"http://127.0.0.1:{S.INPROC_PORT}{path}"

    def new_code(self, **kw):
        body = {"files": True, "apps": True, "apps_path": ""}
        body.update(kw)
        st, j = self.hub.post("/api/join/new-code", body)
        self.assertEqual(st, 200, j)
        return j

    def pair_body(self, code, dev):
        return {"code": code, "device_id": dev, "name": "pc-" + dev[6].lower(), "computer": "PC",
                "folders": {"apps": None, "files": r"C:\Users\x\Cloud", "rt": None, "extra": {}}, "detect": {}}

    def test_new_code_needs_x_hub(self):
        st, _h, body = http("POST", self.url("/api/join/new-code"), {"files": True}, headers={"X-HUB": None})
        self.assertEqual(st, 403)
        j = self.new_code()
        self.assertEqual(set(j) >= {"ok", "code", "line", "expires_at"}, True)
        self.assertEqual(j["line"], f"irm http://127.0.0.1:{S.INPROC_PORT}/join/{j['code']}.ps1 | iex")
        st, _j = self.hub.post("/api/join/new-code", {"files": "yes"})
        self.assertEqual(st, 400)

    def test_join_script_route(self):
        j = self.new_code()
        st, h, body = http("GET", self.url(f"/join/{j['code']}.ps1"))
        self.assertEqual(st, 200)
        self.assertEqual(h["x-homecloud-join"], "waiting")
        self.assertTrue(h["content-type"].startswith("text/plain"))
        text = body.decode("ascii")
        self.assertIn(j["code"], text)
        self.assertNotIn("__HC_", text)
        self.assertIn(f"Server      = '127.0.0.1:{S.INPROC_PORT}'", text)
        st, h, body = http("GET", self.url(f"/join/{j['code'].lower()}.ps1"))    # case does not matter
        self.assertEqual(h["x-homecloud-join"], "waiting")
        jr = json.loads(Path(self.hub.ctx.paths.joins_json).read_text(encoding="utf-8"))
        self.assertGreaterEqual(jr["codes"][j["code"]]["fetched"], 2)

    def test_join_script_refusals(self):
        for path, reason in (("/join/NOPE.ps1", "bad-code"), ("/join/ABCD-EFGH.ps1", "unknown")):
            st, h, body = http("GET", self.url(path))
            self.assertEqual((st, h["x-homecloud-join"]), (200, reason))
            self.assertIn(b"Nothing was changed", body)
            self.assertNotIn(b"Invoke-HcJoin", body)
        j = self.new_code()

        def expire(d):
            d["codes"][j["code"]]["expires_at"] = time.time() - 5
        self.hub.ctx.state.update_json("joins.json", expire)
        st, h, body = http("GET", self.url(f"/join/{j['code']}.ps1"))
        self.assertEqual(h["x-homecloud-join"], "expired")
        self.assertIn(b"expired", body)
        st, b2 = self.hub.post("/api/pair", self.pair_body(j["code"], S.PC3))
        self.assertEqual(st, 403)
        st, h, body = http("GET", self.url("/join/x.txt"))
        self.assertEqual(st, 404)

    def test_static_routes(self):
        st, h, body = http("GET", self.url("/join"))
        self.assertEqual(st, 200)
        self.assertTrue(h["content-type"].startswith("text/html"))
        self.assertEqual(body, (S.TEMPLATES / "join.html").read_bytes())
        st, h, body = http("GET", self.url("/join/leave.ps1"))
        self.assertEqual((st, body), (200, S.LEAVE_PS1.read_bytes()))
        for kind in ("apps", "single", "files"):
            for part in ("local", "shared"):
                st, h, body = http("GET", self.url(f"/ignore/{kind}/{part}.txt"))
                self.assertEqual(st, 200)
                self.assertEqual(body, S.template_bytes(kind, part), f"{kind}/{part}")
                self.assertNotIn(b"\r", body)
                self.assertFalse(body.startswith(b"\xef\xbb\xbf"))
        for bad in ("/ignore/x/local.txt", "/ignore/apps/other.txt", "/ignore/apps/local"):
            self.assertEqual(http("GET", self.url(bad))[0], 404, bad)

    def test_pair_status_devices_remove_over_http(self):
        j = self.new_code(apps=False)
        st, cs = self.hub.get(f"/api/join/code-status?code={j['code']}")
        self.assertEqual(cs["state"], "waiting")
        st, r = self.hub.post("/api/pair", self.pair_body(j["code"], S.PC2))
        self.assertEqual(st, 200, r)
        st, cs = self.hub.get(f"/api/join/code-status?code={j['code']}")
        self.assertEqual((cs["state"], cs["device_id"], cs["name"]), ("used", S.PC2, "pc-b"))
        st, ps = self.hub.get(f"/api/pair/status?device={S.PC2}")
        self.assertEqual(st, 200)
        self.assertEqual(ps["progress"]["source"], "server")
        self.assertIn("upload_pct", ps["progress"])
        st, dv = self.hub.get("/api/pair/devices")
        self.assertIn(S.PC2, [d["device_id"] for d in dv["devices"]])
        self.assertIn("upload_total", dv)
        st, rv = self.hub.post("/api/pair/review", {"device_id": S.PC2, "folder": "files", "result": "clean"})
        self.assertEqual(st, 200, rv)
        self.assertEqual(self.hub.get(f"/api/pair/status?device=bad")[0], 400)
        st, rm = self.hub.post(f"/api/devices/{S.PC2}/remove", {})
        self.assertEqual((st, rm["ok"]), (200, True))
        self.assertEqual(self.hub.post(f"/api/devices/{S.PC2}/remove", {})[0], 404)
        self.assertEqual(self.hub.get(f"/api/pair/status?device={S.PC2}")[0], 404)


class CliTests(unittest.TestCase):
    def test_join_code_cli(self):
        home = S.fresh_dir("cli")
        try:
            rc, out = run_cli(home, ["join-code", "--no-apps", "--json"])
            self.assertEqual(rc, 0, out)
            r = json.loads(out.strip().splitlines()[-1])
            self.assertEqual((r["files"], r["apps"]), (True, False))
            j = json.loads((home / "state" / "joins.json").read_text(encoding="utf-8"))
            self.assertEqual(j["codes"][r["code"]]["by"], "cli")
            rc, out = run_cli(home, ["join-code", "--apps-path", r"C:\Users\me\Desktop\APPLICATIONS"])
            self.assertEqual(rc, 0, out)
            self.assertIn(f"irm http://{P.DEFAULT_FQDN}:8790/join/", out)
            self.assertIn("Valid 30 minutes, once", out)
            rc, out = run_cli(home, ["join-code", "--no-files", "--no-apps"])
            self.assertEqual(rc, 1)
            rc, out = run_cli(home, ["join-code", "--bogus"])
            self.assertEqual(rc, 2)
        finally:
            S.remove_dir(home)


if __name__ == "__main__":
    unittest.main()
