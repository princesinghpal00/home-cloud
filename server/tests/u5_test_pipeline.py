"""U5 pipeline tests (in-process deployer, fake ST / health / chat / doctor; real compile + unittest subprocesses).

Covers the offline acceptance cases that do not need the launcher: gates 1-4 (hold, quiet + .deploy-request.json,
sync incl. the upload-progress block, conflicts), snapshot sequence re-queue, mass-change guard, static checks and
tests, low disk, blackout with an injected clock, rollback, crash-loop watch, journal resume, retire/restore,
rename, back-port, mass delete, bootstrap, doctor/chat hooks.
"""
from __future__ import annotations

import calendar
import json
import os
import shutil
import time
import unittest
from pathlib import Path

from u5_support import (Clock, ErrorLog, FakeChat, FakeDoctor, Health, NeedST, age, base_conf, copy_dummy,
                        deployer, fresh_dir, make_ctx, quiet_logging, remove_dir, set_version, settle, wait_until)

from hub import launcherio, promote
from hub.backport import Backport
from hub.massdelete import MassDelete

PC = "PCPCPCP-AAAAAAA-BBBBBBB-CCCCCCC-DDDDDDD-EEEEEEE-FFFFFFF-GGGGGGG"


class Base(unittest.TestCase):
    conf_extra: dict = {}

    def setUp(self):
        quiet_logging()
        self.home = fresh_dir("pipe")
        conf = base_conf()
        for k, v in self.conf_extra.items():
            conf[k] = v
        self.st = NeedST()
        self.ctx = make_ctx(self.home, conf, st=self.st)
        self.ctx.chat = FakeChat()
        self.ctx.doctor = FakeDoctor()
        self.health = Health()
        self.clock = Clock()
        self.d = deployer(self.ctx, self.health, self.clock)
        self.bp = Backport(self.ctx)
        self.ctx.backport = self.bp
        self.md = MassDelete(self.ctx, now=self.clock)
        self.ctx.massdelete = self.md
        self.ws = self.ctx.paths.apps_ws
        self.ws.mkdir(parents=True, exist_ok=True)
        self.errors = ErrorLog()
        self.allow_errors = False

    def tearDown(self):
        self.errors.close()
        remove_dir(self.home)
        if not self.allow_errors:
            self.assertEqual(self.errors.records, [], "the deployer logged errors")

    # helpers
    def state(self, app_id="weather-board") -> dict:
        return self.d.get_state(app_id) or {}

    def deploys(self, app_id="weather-board") -> list:
        return self.d.deploys(app_id)

    def live(self, app_id="weather-board") -> Path:
        return self.ctx.paths.new_apps_live / app_id

    def first_deploy(self, **kw) -> Path:
        app = copy_dummy(self.ws / "Weather Board", **kw)
        age(app, 3600)                                                            # edited an hour ago on the PC
        settle(self.d)
        self.assertEqual(self.state()["state"], "live", self.state())
        return app


class NewApp(Base):
    def test_goes_live_then_edit_redeploys(self):
        app = self.first_deploy()
        st = self.state()
        self.assertEqual(st["port"], 18802)                                      # 18800/18801 reserved
        self.assertTrue(st["release"].startswith("r-"))
        e = launcherio.get(self.ctx.paths.launcher_apps, "weather-board")
        self.assertEqual((e["name"], e["port"], e["enabled"], e["managed_by"]),
                         ("Weather Board", 18802, True, "server-hub"))
        self.assertEqual(e["cmd"], ["{python}", "server.py", "--port", "{port}"])
        self.assertTrue((self.live() / "server.py").is_file())
        self.assertFalse((self.live() / "server-app.json.hubtmp").exists())
        rec = self.deploys()[-1]
        self.assertEqual(rec["result"], "deployed")
        self.assertIn("2 passed", rec["tests"])
        self.assertTrue([s for s in rec["steps"] if s["name"] == "tests" and s["ok"]])
        server = self.ctx.paths.server_dir
        self.assertTrue((server / "apps" / "weather-board.json").is_file())
        self.assertTrue((server / "logs" / "weather-board-last.txt").is_file())
        self.assertIn("Weather Board: live", (server / "STATUS.md").read_text(encoding="utf-8"))
        self.assertFalse(list(self.ctx.paths.stage.iterdir()))                    # stage deleted
        self.assertFalse((self.live() / "data" / "deploying.lock").exists())
        set_version(app, "2")
        settle(self.d)
        st2 = self.state()
        self.assertNotEqual(st2["release"], st["release"])
        self.assertEqual(st2["history"][-2:], [st["release"], st2["release"]])
        self.assertIn('VERSION = "2"', (self.live() / "server.py").read_text())
        self.assertEqual(self.deploys()[-1]["changed"], ["server.py"])
        self.assertEqual(self.ctx.chat.posts, [])
        self.assertEqual(self.ctx.doctor.triggers, [])

    def test_syntax_error_and_failing_tests_are_blocked(self):
        app = copy_dummy(self.ws / "Weather Board", broken=True)
        settle(self.d)
        st = self.state()
        self.assertEqual(st["state"], "blocked")
        self.assertIn("does not compile", st["reason"])
        self.assertFalse(self.live().exists())                                    # nothing promoted
        rec = self.deploys()[-1]
        self.assertEqual(rec["result"], "blocked")
        key, summary, context = self.ctx.doctor.triggers[-1]
        self.assertEqual(key, f"deploy-{rec['id']}")
        self.assertEqual(context["result"], "blocked")
        self.assertEqual(self.ctx.chat.posts[-1]["kind"], "error")
        n = len(self.deploys())
        settle(self.d, 3)
        self.assertEqual(len(self.deploys()), n)                                  # not retried until it changes
        (app / "app_broken.py").unlink()
        (app / "tests" / "test_fail.py").write_text("import unittest\n\nclass F(unittest.TestCase):\n"
                                                    "    def test_fails(self):\n        self.assertEqual(1, 2)\n")
        settle(self.d)
        st = self.state()
        self.assertEqual(st["state"], "blocked")
        self.assertIn("tests failed", st["reason"])
        self.assertIn("FAILED", self.deploys()[-1]["tests"])
        self.assertIn("test_fails", (self.ctx.paths.server_dir / "logs" / "weather-board-last.txt").read_text())
        (app / "tests" / "test_fail.py").unlink()
        settle(self.d)
        self.assertEqual(self.state()["state"], "live")

    def test_hold_quiet_request_and_conflict_gates(self):
        app = self.first_deploy(manifest={"quiet_s": 30})
        (app / ".deploy-hold").write_text("")
        set_version(app, "2")
        settle(self.d, 2)
        self.assertEqual((self.state()["state"], self.state()["reason"]),
                         ("held", "a .deploy-hold file is in the app folder"))
        (app / ".deploy-hold").unlink()
        settle(self.d, 2)
        self.assertEqual(self.state()["state"], "waiting")
        self.assertIn("quiet period", self.state()["reason"])
        req = app / ".deploy-request.json"
        req.write_text("{}")
        t = time.time() + 5
        os.utime(req, (t, t))
        settle(self.d, 3)
        self.assertEqual(self.state()["state"], "live")
        self.assertIn('VERSION = "2"', (self.live() / "server.py").read_text())
        self.assertFalse((self.live() / ".deploy-request.json").exists())       # deploy filter
        conflict = app / "server.sync-conflict-20261210-101010-ABCDEFG.py"
        conflict.write_text("print('other pc')\n")
        set_version(app, "3")
        os.utime(req, (time.time() + 5, time.time() + 5))
        settle(self.d, 2)
        self.assertEqual(self.state()["state"], "held")
        self.assertIn("sync conflict", self.state()["reason"])
        cs = self.d.conflicts()
        self.assertEqual(cs[0]["path"], "Weather Board/server.sync-conflict-20261210-101010-ABCDEFG.py")
        self.d.resolve_conflict({"id": cs[0]["id"], "choice": "pc"})
        self.assertFalse(conflict.exists())
        os.utime(req, (time.time() + 5, time.time() + 5))
        settle(self.d, 3)
        self.assertEqual(self.state()["state"], "live")
        self.assertIn('VERSION = "3"', (self.live() / "server.py").read_text())

    def test_mass_change_guard_needs_ok(self):
        app = copy_dummy(self.ws / "Weather Board")
        for i in range(60):
            (app / "web" / f"p{i}.html").write_text(f"<p>{i}</p>")
        settle(self.d)
        self.assertEqual(self.state()["state"], "live")
        for i in range(55):
            (app / "web" / f"p{i}.html").unlink()
        settle(self.d, 3)
        st = self.state()
        self.assertEqual(st["state"], "held")
        self.assertIn("needs your OK: it would delete 55", st["reason"])
        self.assertTrue((self.live() / "web" / "p0.html").exists())
        self.assertTrue(any("needs your OK" in p["text"] for p in self.ctx.chat.posts if p["kind"] == "info"))
        items = self.d.needs_you()
        self.assertTrue(any(i["kind"] == "approve" and i["app"] == "weather-board" for i in items))
        self.d.apply_command("deploy", "weather-board", {"approve": True})
        settle(self.d, 3)
        self.assertEqual(self.state()["state"], "live")
        self.assertFalse((self.live() / "web" / "p0.html").exists())
        # entry point missing -> also "needs your OK"
        (app / "server.py").unlink()
        settle(self.d, 3)
        self.assertIn("the entry point server.py is missing", self.state()["reason"])

    def test_sequence_change_requeues(self):
        app = self.first_deploy()
        seq = iter([1, 2, 3, 3, 3, 3, 3, 3, 3, 3, 3, 3])
        self.d.sequence = lambda fid: next(seq)
        set_version(app, "2")
        self.d.tick()
        self.d.run_pending()
        self.assertEqual(self.state()["reason"], "more changes arrived during the snapshot")
        self.assertNotIn('VERSION = "2"', (self.live() / "server.py").read_text())
        settle(self.d, 3)
        self.assertIn('VERSION = "2"', (self.live() / "server.py").read_text())

    def test_low_disk_pauses(self):
        app = self.first_deploy()
        self.d.disk_free = lambda p: 1.0
        set_version(app, "2")
        settle(self.d, 2)
        self.assertEqual(self.state()["state"], "waiting")
        self.assertIn("less than 3 GB free", self.state()["reason"])
        self.d.disk_free = lambda p: 100.0
        settle(self.d, 2)
        self.assertEqual(self.state()["state"], "live")

    def test_upload_progress_while_files_arrive(self):
        app = copy_dummy(self.ws / "Weather Board")
        self.st.add_folder("apps", self.ws, "Apps", require_ignores=False, devices=[PC])
        self.st.db["apps"].update(state="syncing", needFiles=3, needBytes=3_000_100)
        self.st.need_items["apps"] = [{"name": "Weather Board\\big.bin", "size": 2_000_000},
                                      {"name": "Weather Board/app/x.py", "size": 1_000_000},
                                      {"name": "Other App/y.py", "size": 100}]
        self.d.mark_changed_path("apps", "Weather Board/app/x.py", "PCPCPCP")
        self.d.tick()
        st = self.state()
        self.assertEqual(st["state"], "waiting")
        self.assertRegex(st["reason"], r"^files are still arriving: 2 files, 2\.9 MB left, \d+(\.\d)?%$")
        up = self.d.app_view("weather-board")["upload"]
        self.assertEqual((up["need_items"], up["need_bytes"], up["source"]), (2, 3_000_000, "server"))
        self.assertTrue(0 < up["pct"] < 100)
        self.assertIsNone(up["eta_s"])                                            # one sample: "estimating..."
        time.sleep(0.3)
        self.st.need_items["apps"] = self.st.need_items["apps"][1:]
        self.d.tick()
        up = self.d.app_view("weather-board")["upload"]
        self.assertEqual(up["need_items"], 1)
        self.assertGreater(up["rate_bps"], 0)
        self.assertIsNotNone(up["eta_s"])
        tot = self.d.overview()["upload_total"]
        self.assertEqual((tot["items"], tot["bytes"], tot["apps"], tot["source"]), (1, 1_000_000, 1, "server"))
        self.assertTrue(0 < tot["pct"] < 100)
        self.assertEqual(tot["pct"], up["pct"])                                   # one app: the same bar
        self.assertRegex(tot["text"], r"^1 file, 976\.6 KB left, [\d.]+%, ~\d+ s$")
        self.st.db["apps"].update(state="idle", needFiles=0, needBytes=0)
        self.st.need_items["apps"] = []
        settle(self.d)
        self.assertEqual(self.state()["state"], "live")
        self.assertIsNone(self.d.app_view("weather-board")["upload"])
        self.assertIsNone(self.d.overview()["upload_total"])

    def test_device_reconnect_wait_and_tmp_files(self):
        app = copy_dummy(self.ws / "Weather Board")
        self.st.add_folder("apps", self.ws, "Apps", require_ignores=False, devices=[PC])
        self.st.conns = {PC: {"connected": False}}
        self.d.mark_changed_path("apps", "Weather Board/server.py", "PCPCPCP")
        settle(self.d, 2)
        self.assertIn("to reconnect", self.state()["reason"])
        self.st.conns = {PC: {"connected": True}}
        (app / "~syncthing~server.py.tmp").write_text("partial")
        settle(self.d, 2)
        self.assertEqual(self.state()["reason"], "a file is still being transferred")
        (app / "~syncthing~server.py.tmp").unlink()
        settle(self.d)
        self.assertEqual(self.state()["state"], "live")


class Failures(Base):
    def test_unhealthy_start_blocks_new_app_then_rollback(self):
        self.health.reply = (0, None, "ConnectionRefusedError")
        app = copy_dummy(self.ws / "Weather Board")
        settle(self.d, 3)
        st = self.state()
        self.assertEqual(st["state"], "blocked")
        self.assertIn("did not start", st["reason"])
        self.assertFalse(launcherio.get(self.ctx.paths.launcher_apps, "weather-board")["enabled"])
        self.assertEqual(self.ctx.doctor.triggers[-1][2]["result"], "blocked")
        self.health.reply = (200, {"ok": True}, "")
        set_version(app, "2")
        settle(self.d)
        self.assertEqual(self.state()["state"], "live")
        self.assertTrue(launcherio.get(self.ctx.paths.launcher_apps, "weather-board")["enabled"])
        good = self.state()["release"]
        live = self.live()

        def reply(port, path):
            return (500, None, "") if 'VERSION = "3"' in (live / "server.py").read_text() else (200, {}, "")
        self.health.reply = reply
        set_version(app, "3")
        settle(self.d, 3)
        st = self.state()
        self.assertEqual(st["state"], "rolled_back")
        self.assertEqual(st["release"], good)
        self.assertIn('VERSION = "2"', (live / "server.py").read_text())
        rec = self.deploys()[-1]
        self.assertEqual(rec["result"], "rolled_back")
        self.assertTrue(any(s["name"] == "rollback" for s in rec["steps"]))
        self.assertEqual(self.ctx.doctor.triggers[-1][0], f"deploy-{rec['id']}")
        self.assertTrue(any(a["key"] == "deploy-weather-board" for a in self.ctx.alarms.list()))
        n = len(self.deploys())
        settle(self.d, 3)
        self.assertEqual(len(self.deploys()), n)                                  # held until the app changes
        set_version(app, "4")
        settle(self.d)
        self.assertEqual(self.state()["state"], "live")

    def test_crash_loop_watch_rolls_back(self):
        app = self.first_deploy()
        good = self.state()["release"]
        set_version(app, "2")
        settle(self.d)
        self.assertEqual(self.state()["release"], "r-" + self.d.watches["weather-board"]["deploy"])
        self.health.reply = (0, None, "refused")                                  # it stopped answering
        wait_until(lambda: (self.d.tick(), self.d.run_pending(), self.state()["state"] == "rolled_back")[2], 10, 0.3)
        self.assertEqual(self.state()["state"], "rolled_back")
        self.assertEqual(self.deploys()[-1]["trigger"], "rollback")
        self.assertEqual(self.state()["release"], good)

    def test_rollback_unhealthy_holds_everything(self):
        app = self.first_deploy()
        self.health.reply = (500, None, "")
        set_version(app, "2")
        settle(self.d, 3)
        self.assertEqual(self.state()["state"], "rolled_back")
        self.assertIn("still unhealthy", self.state()["reason"])
        self.assertTrue(self.d.global_hold())
        self.assertTrue(any(a["key"] == "deploy-hold-all" for a in self.ctx.alarms.list()))
        self.d.release_global_hold()
        self.assertIsNone(self.d.global_hold())

    def test_hub_killed_mid_promote_is_resumed(self):
        app = self.first_deploy()
        for i in range(4):
            (app / f"mod{i}.py").write_text(f"X = {i}\n")
        self.d.promoter_hooks = {"crash_after": 1}
        self.allow_errors = True                                                  # the simulated crash is logged
        settle(self.d, 2)
        pend = self.ctx.state.journal_pending()
        self.assertEqual(len(pend), 1)
        self.assertEqual(pend[0]["phase"], "writing")
        self.assertTrue((self.live() / "data" / "deploying.lock").exists())
        d2 = deployer(self.ctx, self.health, self.clock)                          # "the hub restarted"
        d2.startup()
        d2.run_pending()
        self.assertEqual(self.ctx.state.journal_pending(), [])
        self.assertEqual(sorted(p.name for p in self.live().glob("mod*.py")), [f"mod{i}.py" for i in range(4)])
        self.assertEqual(d2.get_state("weather-board")["state"], "live")
        self.assertEqual(d2.deploys("weather-board")[-1]["trigger"], "resume")
        self.assertFalse((self.live() / "data" / "deploying.lock").exists())


class Lifecycle(Base):
    def test_missing_retires_after_grace_and_restores(self):
        app = self.first_deploy()
        (self.live() / "data").mkdir(exist_ok=True)
        (self.live() / "data" / "notes.json").write_text("{}")
        shutil.rmtree(app)
        self.d.tick()
        self.assertEqual(self.state()["state"], "missing")
        self.assertTrue(launcherio.get(self.ctx.paths.launcher_apps, "weather-board"))
        wait_until(lambda: (self.d.tick(), self.state()["state"] == "retired")[1], 5, 0.2)
        st = self.state()
        self.assertEqual(st["state"], "retired")
        self.assertIsNone(launcherio.get(self.ctx.paths.launcher_apps, "weather-board"))
        self.assertFalse(self.live().exists())
        retired = Path(st["retired_to"])
        self.assertTrue((retired / "data" / "notes.json").exists())               # moved with data, never deleted
        settle(self.d, 3)
        self.assertTrue(retired.exists())
        self.assertEqual(len(self.d.retired_list()), 1)
        self.d.restore("weather-board")
        self.assertTrue((self.live() / "data" / "notes.json").exists())
        self.assertTrue((self.ws / "Weather Board" / "server.py").exists())      # workspace seeded again
        settle(self.d)
        st = self.state()
        self.assertEqual((st["state"], st["port"]), ("live", 18802))
        self.assertTrue(launcherio.get(self.ctx.paths.launcher_apps, "weather-board")["enabled"])
        with self.assertRaises(ValueError):
            self.d.delete_retired("x", "y")

    def test_rename_by_id_keeps_port_and_live(self):
        app = self.first_deploy()
        new = self.ws / "Weather Station"
        os.rename(app, new)
        m = json.loads((new / "server-app.json").read_text())
        m["name"] = "Weather Station"
        (new / "server-app.json").write_text(json.dumps(m, indent=2))
        settle(self.d)
        st = self.state()
        self.assertEqual((st["state"], st["name"], st["port"]), ("live", "Weather Station", 18802))
        self.assertEqual(st["live"], str(self.live()))
        e = launcherio.get(self.ctx.paths.launcher_apps, "weather-board")
        self.assertEqual((e["name"], e["port"]), ("Weather Station", 18802))

    def test_protected_and_trading_apps(self):
        copy_dummy(self.ws / "Weather Board", manifest={"protected": True})
        settle(self.d)
        with self.assertRaises(PermissionError):
            self.d.retire("weather-board")
        copy_dummy(self.ws / "Trader", manifest={"id": "trader", "trades": True,
                                                 "guard": {"files": ["server.py"], "regex": {}}})
        settle(self.d, 2)
        st = self.state("trader")
        self.assertEqual(st["state"], "held")
        self.assertIn("Allow this app to trade", st["reason"])
        with self.assertRaises(ValueError):
            self.d.apply_command("mode", "trader", {"mode": "auto"})

    def test_blackout_with_injected_clock(self):
        live = self.home / "legacy-live" / "Hanko"
        (live / "app").mkdir(parents=True)
        (live / "app" / "hanko.py").write_text("X = 1\n")
        (live / "server.py").write_text("print(1)\n")
        conf_legacy = {"blackout-app": {"name": "Blackout App", "fingerprint": ["app/hanko.py"], "live": str(live),
                                        "port": 18803, "restart": "self", "trades": False, "deploy": "auto",
                                        "quiet_s": 0, "blackout_ny": [["16:50", "17:50"]], "test": None,
                                        "health_checks": ["status"]}}
        self.ctx.conf.update_and_save(lambda c: c.update(legacy=conf_legacy))
        ws = self.ws / "Blackout App"
        shutil.copytree(live, ws)
        (ws / "app" / "hanko.py").write_text("X = 2\n")
        self.d.set_app("blackout-app", bootstrap="done")
        self.clock.offset = calendar.timegm((2026, 3, 9, 20, 55, 0)) - time.time()   # 16:55 EDT
        settle(self.d, 2)
        st = self.state("blackout-app")
        self.assertEqual(st["state"], "waiting")
        self.assertIn("New York time (until 17:50 NY)", st["reason"])
        self.clock.offset = calendar.timegm((2026, 3, 9, 21, 50, 0)) - time.time()   # 17:50 EDT: over
        settle(self.d, 3)
        self.assertEqual(self.state("blackout-app")["state"], "live")
        self.assertEqual((live / "app" / "hanko.py").read_text(), "X = 2\n")


class BackportCases(Base):
    def setUp(self):
        super().setUp()
        self.app = self.first_deploy()
        self.r1 = self.state()["release"]
        set_version(self.app, "2")
        settle(self.d)
        self.r2 = self.state()["release"]

    def run_bp(self):
        return self.bp.run_app("weather-board", now=time.time() + 1000)

    def test_clean_edit_flows_back(self):
        p = self.live() / "server.py"
        p.write_text(p.read_text() + "# fixed on the server\n")
        r = self.run_bp()
        self.assertEqual(r["accepted"], ["server.py"])
        self.assertIn("# fixed on the server", (self.app / "server.py").read_text())
        st = self.state()
        self.assertTrue(st["release"].endswith("-bp"))
        self.assertEqual(promote.Releases(self.ctx).files("weather-board", st["release"])["server.py"]["sha256"],
                         promote.file_sha256(p))
        settle(self.d, 2)
        self.assertEqual(self.state()["state"], "live")                           # nothing to deploy back
        self.assertEqual(self.state()["release"], st["release"])

    def test_conflict_goes_to_server_folder_and_pc_wins(self):
        (self.live() / "tests" / "test_basic.py").write_text((self.app / "tests" / "test_basic.py").read_text()
                                                             + "# server\n")
        (self.app / "tests" / "test_basic.py").write_text((self.app / "tests" / "test_basic.py").read_text()
                                                          + "# pc\n")
        r = self.run_bp()
        self.assertEqual(len(r["conflicts"]), 1)
        folder = Path(r["conflicts"][0]["folder"])
        self.assertTrue((folder / "tests" / "test_basic.py").read_text().endswith("# server\n"))
        self.assertTrue((folder / "NOTE.txt").exists())
        self.assertEqual(self.run_bp()["conflicts"], [])                          # reported once
        self.assertTrue(any(c["kind"] == "backport" for c in self.d.conflicts()))
        settle(self.d)
        self.assertTrue((self.live() / "tests" / "test_basic.py").read_text().endswith("# pc\n"))

    def test_revert_delete_new_and_secret(self):
        r1_server = promote.Releases(self.ctx).dir("weather-board", self.r1) / "server.py"
        shutil.copy2(r1_server, self.live() / "server.py")                         # a fixer restore() of old code
        os.remove(self.live() / "web" / "index.html")                              # deleted on the server
        (self.live() / "extra.py").write_text("X = 1\n")                            # new code file
        (self.live() / "blob.bin").write_bytes(b"\0" * 10)                          # new non-code file
        r = self.run_bp()
        self.assertEqual(r["reverted"], ["server.py"])
        self.assertIn('VERSION = "2"', (self.live() / "server.py").read_text())
        self.assertEqual(r["reapplied"], ["web/index.html"])
        self.assertTrue((self.live() / "web" / "index.html").exists())
        self.assertEqual(r["accepted"], ["extra.py"])
        self.assertTrue((self.app / "extra.py").exists())
        self.assertEqual(r["reported"], [{"path": "blob.bin", "why": "not a code file"}])
        self.assertFalse((self.app / "blob.bin").exists())
        p = self.live() / "server.py"
        p.write_text(p.read_text() + "# Bearer abcdefghijklmnopqrstuvwxyz0123\n")
        r = self.run_bp()
        self.assertEqual(r["held"][0]["path"], "server.py")
        self.assertNotIn("Bearer", (self.app / "server.py").read_text())
        self.assertTrue(any(a["key"] == "secret-weather-board" and a["level"] == "red"
                            for a in self.ctx.alarms.list()))
        self.assertNotIn("abcdefghijklmnop", json.dumps(self.ctx.alarms.list()))   # never the value
        self.assertTrue(any(i["kind"] == "secret" for i in self.d.needs_you()))


class MassDeleteCases(Base):
    def test_trip_hold_restore_accept(self):
        copy_dummy(self.ws / "Weather Board")
        self.st.add_folder("apps", self.ws, "Apps", require_ignores=False, devices=[PC])
        settle(self.d)
        self.st.db["apps"]["globalFiles"] = 40
        for i in range(3):
            self.md.count("apps", f"Weather Board/n{i}.txt", "PCPCPCP")
        self.assertEqual(self.md.check(), [])                                     # 3 of 43: below the 10 floor
        for i in range(60):
            self.md.on_event({"type": "ItemFinished", "data": {"folder": "apps", "item": f"Weather Board\\f{i}.txt",
                                                               "action": "delete", "error": None}})
        self.assertEqual(self.md.check(), ["apps"])
        self.assertTrue(self.st.cfg_folders["apps"]["paused"])
        self.assertTrue(any(a["key"] == "massdelete-apps" for a in self.ctx.alarms.list()))
        set_version(self.ws / "Weather Board", "2")
        settle(self.d, 2)
        self.assertIn("deleted at once", self.state()["reason"])
        with self.assertRaises(RuntimeError):
            self.d.retire("weather-board")                                        # never during a mass-delete hold
        # the folder is paused: restored on disk from .stversions (Syncthing refuses the REST versions API then)
        vdir = self.ws / ".stversions" / "Weather Board"
        vdir.mkdir(parents=True)
        (vdir / "f1~20261210-100000.txt").write_text("old")
        (vdir / "f1~20261210-110000.txt").write_text("newest")
        res = self.md.restore("apps")
        self.assertEqual(res["restored"], 1)
        self.assertEqual((self.ws / "Weather Board" / "f1.txt").read_text(), "newest")
        self.assertFalse([c for c in self.st.calls if c[0] == "restore_versions"])
        self.assertFalse(self.st.cfg_folders["apps"]["paused"])
        self.assertFalse(any(a["key"] == "massdelete-apps" for a in self.ctx.alarms.list()))
        settle(self.d)
        self.assertEqual(self.state()["state"], "live")
        for i in range(12):
            self.md.count("apps", f"Weather Board/g{i}.txt", "PCPCPCP")
        self.assertEqual(self.md.check(), ["apps"])                               # 12 > 20 % of 52
        self.md.accept("apps")
        self.assertFalse(self.md.holding())


class BootstrapCases(Base):
    def setUp(self):
        super().setUp()
        self.live_tvc = self.home / "legacy-live" / "Trading View Copy"
        (self.live_tvc / "app").mkdir(parents=True)
        (self.live_tvc / "app" / "runner.py").write_text("R = 1\n")
        (self.live_tvc / "server.py").write_text("print('tvc')\n")
        (self.live_tvc / "notes.md").write_text("server notes\n")
        for i in range(5):
            (self.live_tvc / "app" / f"m{i}.py").write_text(f"M = {i}\n")
        (self.live_tvc / "data").mkdir()
        (self.live_tvc / "data" / "x.json").write_text("{}")
        legacy = {"tvc-test": {"name": "Trading View Copy", "fingerprint": ["app/runner.py"],
                               "live": str(self.live_tvc), "port": 18804, "restart": "self", "trades": False,
                               "deploy": "auto", "quiet_s": 0, "test": None, "health_checks": ["status", "started"]}}
        self.ctx.conf.update_and_save(lambda c: c.update(legacy=legacy))
        from hub import legacy as hlegacy
        hlegacy.baseline(self.ctx)
        self.st.add_folder("apps", self.ws, "Apps", require_ignores=False, devices=[PC])
        self.st.conns = {PC: {"connected": True}}

    def test_equal_is_done_without_a_click(self):
        shutil.copytree(self.live_tvc, self.ws / "Trading View Copy", ignore=shutil.ignore_patterns("data"))
        settle(self.d, 2)
        st = self.state("tvc-test")
        self.assertEqual((st["bootstrap"], st["state"]), ("done", "live"))

    def test_no_copy_seeds_the_workspace(self):
        settle(self.d, 2)
        self.assertEqual(self.state("tvc-test")["bootstrap"], "done")
        self.assertTrue((self.ws / "Trading View Copy" / "app" / "runner.py").exists())
        self.assertFalse((self.ws / "Trading View Copy" / "data").exists())

    def test_waits_for_first_sync(self):
        self.st.conns = {PC: {"connected": False}}
        settle(self.d, 2)
        self.assertEqual(self.state("tvc-test")["bootstrap"], "pending")

    def test_differ_needs_choice_then_pc(self):
        ws = self.ws / "Trading View Copy"
        shutil.copytree(self.live_tvc, ws, ignore=shutil.ignore_patterns("data"))
        (ws / "app" / "runner.py").write_text("R = 2  # pc\n")
        (ws / "pc_only.py").write_text("P = 1\n")
        (ws / "notes.md").unlink()
        settle(self.d, 2)
        st = self.state("tvc-test")
        self.assertEqual((st["bootstrap"], st["state"]), ("needs_choice", "needs_choice"))
        self.assertEqual(st["bootstrap_diff"], {"only_server": 1, "only_pc": 1, "differ": 1, "suggest": "pc"})
        self.assertEqual((self.live_tvc / "app" / "runner.py").read_text(), "R = 1\n")   # observe only
        self.assertTrue(any(i["kind"] == "bootstrap" for i in self.d.needs_you()))
        cmp_ = self.d.bootstrap.compare("tvc-test", with_diffs=True)
        self.assertIn("+R = 2  # pc", cmp_["differ"][0]["diff"])
        res = self.d.apply_command("bootstrap", "tvc-test", {"choice": "pc"})
        out = Path(res["folder"])
        self.assertEqual((out / "server" / "app" / "runner.py").read_text(), "R = 1\n")
        self.assertTrue((out / "server" / "notes.md").exists())
        self.assertTrue((out / "NOTE.txt").exists())
        settle(self.d)
        self.assertEqual(self.state("tvc-test")["state"], "live")
        self.assertEqual((self.live_tvc / "app" / "runner.py").read_text(), "R = 2  # pc\n")
        self.assertFalse((self.live_tvc / "notes.md").exists())
        self.assertTrue((self.live_tvc / "data" / "x.json").exists())

    def test_differ_then_server(self):
        ws = self.ws / "Trading View Copy"
        shutil.copytree(self.live_tvc, ws, ignore=shutil.ignore_patterns("data"))
        (ws / "app" / "runner.py").write_text("R = 0  # old pc\n")
        (ws / "pc_only.py").write_text("P = 1\n")
        settle(self.d, 2)
        res = self.d.bootstrap.choose("tvc-test", "server")
        out = Path(res["folder"])
        self.assertEqual((out / "home" / "app" / "runner.py").read_text(), "R = 0  # old pc\n")
        self.assertTrue((out / "home" / "pc_only.py").exists())
        self.assertEqual((ws / "app" / "runner.py").read_text(), "R = 1\n")
        self.assertFalse((ws / "pc_only.py").exists())
        settle(self.d, 2)
        self.assertEqual(self.state("tvc-test")["state"], "live")
        self.assertEqual(len(self.d.deploys("tvc-test")), 0)


if __name__ == "__main__":
    unittest.main()
