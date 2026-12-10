"""Review fix dataloss-5: the bootstrap's "first full sync" latch and the seed of a legacy app.

- remoteState "valid" comes from the PC's cluster config, before its index (in batches) has arrived: the latch now
  needs the synced look to stay unchanged (same index sequences) for deploy.bootstrap_quiet_s;
- a fresh agent report saying the PC is still scanning/sending the folder keeps the latch open;
- an app the PC reported at join (devices.json detect.apps_found) is never seeded from the server while the PC's copy
  is on the way (that made conflict copies and skipped the owner's pc/server choice).
"""
from __future__ import annotations

import json
import shutil
import unittest

from u5_test_pipeline import PC, Base


class FakeAgents:
    def __init__(self):
        self.views = {}

    def get(self, dev):
        return self.views.get(dev)


class BootstrapLatch(Base):
    def setUp(self):
        super().setUp()
        self.live_tvc = self.home / "legacy-live" / "Trading View Copy"
        (self.live_tvc / "app").mkdir(parents=True)
        (self.live_tvc / "app" / "runner.py").write_text("R = 1\n")
        (self.live_tvc / "server.py").write_text("print('tvc')\n")
        legacy = {"tvc-test": {"name": "Trading View Copy", "fingerprint": ["app/runner.py"],
                               "live": str(self.live_tvc), "port": 18804, "restart": "self", "trades": False,
                               "deploy": "auto", "quiet_s": 0, "test": None, "health_checks": ["status", "started"]}}
        self.ctx.conf.update_and_save(lambda c: c.update(legacy=legacy))
        from hub import legacy as hlegacy
        hlegacy.baseline(self.ctx)
        self.st.add_folder("apps", self.ws, "Apps", require_ignores=False, devices=[PC])
        self.st.conns = {PC: {"connected": True}}
        self.d.refresh_registry()
        self.t = [1_000_000.0]
        self.d.bootstrap.clock = lambda: self.t[0]
        self.bs = self.d.bootstrap

    def set_quiet(self, s):
        self.ctx.conf.update_and_save(lambda c: c["deploy"].update(bootstrap_quiet_s=s))

    def remote(self, seq, items):
        self.st.completions[("apps", PC)] = {"completion": 100.0, "needBytes": 0, "needItems": 0, "needDeletes": 0,
                                             "globalBytes": items * 10, "globalItems": items, "sequence": seq,
                                             "remoteState": "valid"}

    def test_latch_needs_a_quiet_period_with_unchanged_indexes(self):
        self.set_quiet(120)
        self.remote(0, 0)
        self.assertFalse(self.bs.first_sync_done())               # "valid" on connect: not yet
        self.assertEqual(self.bs.check(), [])
        self.assertEqual(self.d.get_state("tvc-test")["bootstrap"], "pending")
        self.t[0] += 100
        self.remote(40, 40)                                         # the PC's index batch arrives
        self.assertFalse(self.bs.first_sync_done())                # the quiet period starts again
        self.t[0] += 60
        self.assertFalse(self.bs.first_sync_done())
        self.assertFalse((self.ws / "Trading View Copy").exists())  # nothing seeded meanwhile
        self.t[0] += 61
        self.assertTrue(self.bs.first_sync_done())
        self.assertIn("apps", self.d.dstate().get("first_sync") or {})

    def test_a_disconnect_restarts_the_quiet_period(self):
        self.set_quiet(120)
        self.remote(5, 5)
        self.assertFalse(self.bs.first_sync_done())
        self.t[0] += 100
        self.st.conns = {PC: {"connected": False}}
        self.assertFalse(self.bs.first_sync_done())
        self.st.conns = {PC: {"connected": True}}
        self.t[0] += 30
        self.assertFalse(self.bs.first_sync_done())                # 130 s since the first look, 0 s since reconnect
        self.t[0] += 121
        self.assertTrue(self.bs.first_sync_done())

    def test_a_pc_still_scanning_keeps_the_latch_open(self):
        self.set_quiet(0)
        ag = FakeAgents()
        self.ctx.agents = ag
        ag.views[PC] = {"stale": False, "folders": [{"id": "apps", "state": "scanning"}]}
        self.assertFalse(self.bs.first_sync_done())
        ag.views[PC] = {"stale": False, "folders": [{"id": "apps", "state": "idle",
                                                     "upload": {"need_items": 3, "need_bytes": 300}}]}
        self.assertFalse(self.bs.first_sync_done())
        ag.views[PC] = {"stale": True, "folders": [{"id": "apps", "state": "scanning"}]}   # an old report: ignored
        self.assertTrue(self.bs.first_sync_done())

    def test_an_app_the_pc_reported_is_not_seeded_while_its_copy_is_on_the_way(self):
        self.set_quiet(0)
        self.ctx.paths.devices_json.parent.mkdir(parents=True, exist_ok=True)
        self.ctx.paths.devices_json.write_text(json.dumps({"schema": 1, "devices": {PC: {
            "name": "home-pc", "detect": {"apps_found": ["Trading View Copy"], "rt_mode": "none"}}}}),
            encoding="utf-8")
        self.assertEqual(self.bs.check(), [("tvc-test", "waiting")])
        self.assertFalse((self.ws / "Trading View Copy").exists())
        st = self.d.get_state("tvc-test")
        self.assertEqual(st["bootstrap"], "pending")
        self.assertIn("waiting for home-pc", st.get("reason") or "")
        # the PC's copy arrives (equal to live): done without a click, nothing seeded over it
        shutil.copytree(self.live_tvc, self.ws / "Trading View Copy")
        self.d.refresh_registry()
        res = self.bs.check()
        self.assertEqual(res, [("tvc-test", "equal")], res)
        self.assertEqual(self.d.get_state("tvc-test")["bootstrap"], "done")

    def test_dataloss7_secret_files_are_kept_before_the_choice_overwrites_them(self):
        self.set_quiet(0)
        ws = self.ws / "Trading View Copy"
        shutil.copytree(self.live_tvc, ws)
        (ws / "app" / "runner.py").write_text("R = 0  # old pc\n")
        secret = "KEY = 'sk-" + "A" * 30 + "'\n"
        (ws / "pc_settings.py").write_text(secret)               # PC-only, looks like a secret
        self.d.refresh_registry()
        self.assertEqual(self.bs.check(), [("tvc-test", "needs_choice")])
        res = self.bs.choose("tvc-test", "server")
        self.assertFalse((ws / "pc_settings.py").exists())        # the choice removed it from the workspace ...
        kept = [s for s in res["skipped"] if s["path"] == "pc_settings.py"]
        self.assertEqual(len(kept), 1, res["skipped"])
        from pathlib import Path
        kp = Path(kept[0]["kept"])
        self.assertEqual(kp.read_text(), secret)                  # ... but a copy is kept on the server
        self.assertTrue(str(kp).startswith(str(self.ctx.paths.state)), kp)   # not in the synced _server folder
        self.assertFalse((Path(res["folder"]) / "home" / "pc_settings.py").exists())
        note = (Path(res["folder"]) / "NOTE.txt").read_text(encoding="utf-8")
        self.assertIn(str(kp), note)

    def test_an_app_the_pc_does_not_have_is_still_seeded(self):
        self.set_quiet(0)
        self.ctx.paths.devices_json.parent.mkdir(parents=True, exist_ok=True)
        self.ctx.paths.devices_json.write_text(json.dumps({"schema": 1, "devices": {PC: {
            "name": "home-pc", "detect": {"apps_found": ["Hankotrade App"], "rt_mode": "none"}}}}),
            encoding="utf-8")
        self.assertEqual(self.bs.check(), [("tvc-test", "seeded")])
        self.assertTrue((self.ws / "Trading View Copy" / "app" / "runner.py").exists())


if __name__ == "__main__":
    unittest.main()
