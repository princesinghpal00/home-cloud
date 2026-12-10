"""U5 unit tests: nytime, manifest, secret scan, ports, apps.json I/O, promote/journal, registry, venv commands,
status files."""
from __future__ import annotations

import calendar
import json
import os
import subprocess
import time
import unittest
from pathlib import Path

from u5_support import (copy_dummy, fresh_dir, make_ctx, quiet_logging, remove_dir, base_conf)

from hub import launcherio, manifest, nytime, ports, promote, registry, secretscan, statusout, legacy
from hub import venv as hvenv
from hub.ignore import Matcher


def utc(y, mo, d, h, mi) -> float:
    return float(calendar.timegm((y, mo, d, h, mi, 0)))


class NyTime(unittest.TestCase):
    def test_dst_edges_2026(self):
        # second Sunday of March 2026 = 8 March; first Sunday of November 2026 = 1 November
        self.assertFalse(nytime.is_dst(utc(2026, 3, 8, 6, 59)))
        self.assertTrue(nytime.is_dst(utc(2026, 3, 8, 7, 0)))
        self.assertEqual(nytime.ny_datetime(utc(2026, 3, 8, 6, 59)).strftime("%H:%M"), "01:59")
        self.assertEqual(nytime.ny_datetime(utc(2026, 3, 8, 7, 0)).strftime("%H:%M"), "03:00")
        self.assertTrue(nytime.is_dst(utc(2026, 11, 1, 5, 59)))
        self.assertFalse(nytime.is_dst(utc(2026, 11, 1, 6, 0)))
        self.assertEqual(nytime.ny_datetime(utc(2026, 11, 1, 5, 59)).strftime("%H:%M"), "01:59")
        self.assertEqual(nytime.ny_datetime(utc(2026, 11, 1, 6, 0)).strftime("%H:%M"), "01:00")

    def test_blackout_window_follows_dst(self):
        w = [["16:50", "17:50"]]
        # EDT (UTC-4): 16:50 NY = 20:50 UTC
        self.assertTrue(nytime.in_windows(utc(2026, 3, 9, 20, 50), w))
        self.assertFalse(nytime.in_windows(utc(2026, 3, 9, 21, 50), w))
        # EST (UTC-5): 16:50 NY = 21:50 UTC
        self.assertFalse(nytime.in_windows(utc(2026, 3, 6, 20, 50), w))
        self.assertTrue(nytime.in_windows(utc(2026, 3, 6, 21, 50), w))
        self.assertTrue(nytime.in_windows(utc(2026, 12, 10, 22, 49), w))
        self.assertFalse(nytime.in_windows(utc(2026, 12, 10, 22, 50), w))
        end = nytime.window_end(utc(2026, 12, 10, 22, 0), w)
        self.assertEqual(end, utc(2026, 12, 10, 22, 50))
        self.assertIsNone(nytime.window_end(utc(2026, 12, 10, 12, 0), w))
        self.assertTrue(nytime.in_windows(utc(2026, 12, 10, 4, 0), [["23:00", "01:00"]]))  # wraps midnight (23:00 NY)


class Manifest(unittest.TestCase):
    def test_validate(self):
        m, errs = manifest.validate({"schema": 1, "run": ["{python}", "server.py"]}, "Weather Board",
                                    {"ports": {"new_min": 8800, "new_max": 8899, "reserved": [8800]}})
        self.assertEqual(errs, [])
        self.assertEqual(m["id"], "weather-board")
        self.assertTrue(m["id_derived"])
        _m, errs = manifest.validate({"schema": 1, "run": ["x"], "port": 8800, "headers": ["Cookie"],
                                      "deploy": "never"}, "x", {"ports": {"new_min": 8800, "new_max": 8899,
                                                                          "reserved": [8800]}})
        self.assertTrue(any("port" in e for e in errs))
        self.assertTrue(any("headers" in e for e in errs))
        self.assertTrue(any("deploy" in e for e in errs))

    def test_trades_needs_guard_test(self):
        m, errs = manifest.validate({"schema": 1, "run": ["{python}", "server.py"], "trades": True}, "T", {})
        self.assertTrue(any("test" in e for e in errs))
        self.assertIn("tests/test_engine_guard.py", m["guard"]["files"])

    def test_entry_point(self):
        self.assertEqual(manifest.entry_point(["{python}", "server.py", "--port", "{port}"]), "server.py")
        self.assertEqual(manifest.entry_point(["{python}", "-m", "app.main"]), "-m:app.main")
        self.assertTrue(manifest.entry_exists(Path("."), ["{python}", "-m", "app.main"], files={"app/main.py"}))
        self.assertFalse(manifest.entry_exists(Path("."), ["{python}", "server.py"], files={"other.py"}))


class SecretScan(unittest.TestCase):
    def test_names_and_content(self):
        self.assertTrue(secretscan.secret_name("app/.env"))
        self.assertEqual(secretscan.secret_name(".env.example"), "")
        self.assertTrue(secretscan.secret_name("x/secrets/readme.txt"))
        self.assertEqual(secretscan.scan_bytes(b"token = 'Bearer abcdefghijklmnopqrstuvwxyz'"), ["bearer token"])
        self.assertEqual(secretscan.scan_bytes(b"print('hello')"), [])
        hits = secretscan.scan_bytes(b'{"access_token": "abcdefghijklmnopqrstu"}')
        self.assertIn("oauth token field", hits)


class PortsTest(unittest.TestCase):
    def conf(self):
        return {"ports": {"new_min": 18800, "new_max": 18809, "reserved": [18800, 18801]},
                "deploy": {"gw_offset": 1000, "gateway_port": 19770}}

    def test_skips_reserved_used_and_listening(self):
        busy = {18802, 19803}
        p = ports.Ports(self.conf(), listening_fn=lambda x: x in busy, pid_fn=lambda x: None)
        self.assertEqual(p.allocate("auto", used=[18804]), (18805, ""))   # 18802 busy, 18803 gw busy, 18804 used
        ok, why = p.free(18800)
        self.assertFalse(ok)
        self.assertIn("reserved", why)
        self.assertEqual(p.allocate(18806)[0], 18806)
        self.assertIsNone(p.allocate(18802)[0])

    def test_gateway_leftover_counts_as_free(self):
        pids = {19770: 4242, 19802: 4242, 19803: 777}
        p = ports.Ports(self.conf(), listening_fn=lambda x: x in pids, pid_fn=lambda x: pids.get(x))
        self.assertEqual(p.allocate("auto")[0], 18802)                     # leftover gateway listener: free
        ok, why = p.free(18803)
        self.assertFalse(ok)
        self.assertIn("gateway", why)

    def test_full_range(self):
        p = ports.Ports(self.conf(), listening_fn=lambda x: True, pid_fn=lambda x: None)
        port, why = p.allocate("auto")
        self.assertIsNone(port)
        self.assertIn("no free port", why)


class LauncherIO(unittest.TestCase):
    def setUp(self):
        self.d = fresh_dir("launcherio")
        self.f = self.d / "apps.json"
        own = {"apps": [{"name": "Owner App", "folder": "C:\\x", "port": 18805, "cmd": ["{python}", "s.py"],
                         "headers": [], "enabled": True}]}
        self.f.write_text(json.dumps(own, indent=2) + "\n", encoding="utf-8")

    def tearDown(self):
        remove_dir(self.d)

    def test_upsert_preserves_and_formats(self):
        e = launcherio.entry("weather-board", "Weather Board", self.d, 18802, ["{python}", "server.py"], ["X-WB"])
        self.assertTrue(launcherio.upsert(self.f, e))
        self.assertFalse(launcherio.upsert(self.f, e))                       # unchanged: no write
        raw = self.f.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        data = json.loads(raw)
        self.assertEqual(raw.decode(), json.dumps(data, indent=2) + "\n")
        self.assertEqual([a["name"] for a in data["apps"]], ["Owner App", "Weather Board"])
        self.assertTrue(launcherio.set_enabled(self.f, "weather-board", False))
        self.assertFalse(launcherio.get(self.f, "weather-board")["enabled"])
        self.assertTrue(launcherio.remove(self.f, "weather-board"))
        self.assertEqual([a["name"] for a in json.loads(self.f.read_text())["apps"]], ["Owner App"])
        self.assertEqual(list(self.d.glob("*.hubtmp")), [])

    def test_refuses_owner_name_or_port(self):
        e = launcherio.entry("x-app", "owner app", self.d, 18806, ["a"])
        with self.assertRaises(launcherio.LauncherIOError):
            launcherio.upsert(self.f, e)
        e = launcherio.entry("x-app", "X", self.d, 18805, ["a"])
        with self.assertRaises(launcherio.LauncherIOError):
            launcherio.upsert(self.f, e)

    def test_damaged_file_is_not_overwritten(self):
        self.f.write_text("{not json", encoding="utf-8")
        with self.assertRaises(launcherio.LauncherIOError):
            launcherio.upsert(self.f, launcherio.entry("x-app", "X", self.d, 18806, ["a"]))
        self.assertEqual(self.f.read_text(encoding="utf-8"), "{not json")


class PromoteTest(unittest.TestCase):
    def setUp(self):
        quiet_logging()
        self.home = fresh_dir("promote")
        self.ctx = make_ctx(self.home, base_conf())

    def tearDown(self):
        remove_dir(self.home)

    def test_filters(self):
        for rel in (".claude/x.md", ".deploy-hold", ".deploy-request.json", "a/b.sync-conflict-20260101-000000-ABC.py",
                    "data-seed/x.json", "~syncthing~x.tmp", ".stfolder"):
            self.assertTrue(promote.deploy_filtered(rel), rel)
        self.assertFalse(promote.deploy_filtered("sub/.deploy-hold"))
        for rel in ("data/x.json", "app/__pycache__/a.pyc", ".venv-1234abcd/x", "venv/x", ".git/HEAD"):
            self.assertTrue(promote.protected(rel), rel)
        self.assertFalse(promote.protected("app/core.py"))

    def test_tree_skips_data_ignored_and_junctions(self):
        app = self.home / "ws" / "App"
        (app / "data").mkdir(parents=True)
        (app / "data" / "secret.json").write_text("{}")
        (app / "logs").mkdir()
        (app / "logs" / "x.log").write_text("x")
        (app / "web").mkdir()
        (app / "web" / "index.html").write_text("<p>")
        (app / "server.py").write_text("print(1)\n")
        (app / ".deploy-hold").write_text("")
        target = self.home / "elsewhere"
        target.mkdir()
        (target / "borrowed.py").write_text("x")
        subprocess.run(["cmd", "/c", "mklink", "/J", str(app / "junction"), str(target)], capture_output=True)
        m = Matcher.from_text("/*/logs\n")
        tree = promote.AppTree(m, "App/")
        rels = sorted(r for r, _p, _s in tree.walk(app))
        self.assertEqual(rels, ["server.py", "web/index.html"])

    def test_journaled_promote_crash_and_resume(self):
        live = self.home / "live"
        rdir = self.home / "rel"
        for i in range(5):
            (rdir / "app").mkdir(parents=True, exist_ok=True)
            (rdir / "app" / f"m{i}.py").write_text(f"v2 {i}\n")
        (rdir / "web").mkdir()
        (rdir / "web" / "index.html").write_text("new page")
        (live / "app").mkdir(parents=True)
        (live / "web").mkdir()
        (live / "web" / "index.html").write_text("old page")
        (live / "old.py").write_text("gone soon")
        (live / "data").mkdir()
        (live / "data" / "keep.json").write_text("{}")
        old_web = time.time() - 1000
        os.utime(live / "web" / "index.html", (old_web, old_web))
        files = promote.build_manifest(rdir, promote.AppTree(None, ""))
        prev = {"old.py": {"sha256": "x", "size": 1}, "web/index.html": {"sha256": "y", "size": 1},
                "data/keep.json": {"sha256": "z", "size": 2}}
        p = promote.Promoter(self.ctx, crash_after=2)
        p.begin("d1", app_id="a", live=live, release="r1", release_dir=rdir, files=files, prev_files=prev,
                kind="deploy")
        with self.assertRaises(promote.PromoteError):
            p.apply("d1")
        j = self.ctx.state.journal_get("d1")
        self.assertEqual(j["phase"], "writing")
        self.assertEqual(len(list((live / "app").glob("*.py"))), 2)
        touched = []
        res = promote.Promoter(self.ctx, before_touch=lambda jid: touched.append(
            (live / "web" / "index.html").stat().st_mtime)).apply("d1")       # resume: idempotent
        self.assertEqual(len(res["written"]), 4)                                # 3 py + index.html (2 already done)
        self.assertEqual(res["deleted"], ["old.py"])
        self.assertTrue(res["web_touched"])
        self.assertTrue((live / "data" / "keep.json").exists())                # protected: never deleted
        self.assertAlmostEqual(touched[0], old_web, delta=2)                    # web files keep _web_version...
        self.assertGreater((live / "web" / "index.html").stat().st_mtime, time.time() - 60)  # ...until the last touch
        self.assertEqual((live / "web" / "index.html").read_text(), "new page")
        self.assertEqual(self.ctx.state.journal_get("d1")["phase"], "promoted")
        self.assertFalse((self.home / "tmp" / "promote" / "d1").exists())

    def test_releases_and_prune(self):
        src = self.home / "src"
        src.mkdir()
        (src / "a.py").write_text("a")
        files = promote.build_manifest(src, promote.AppTree(None, ""))
        r = promote.Releases(self.ctx)
        for i in range(7):
            r.create_from("app-x", f"r-{i}", src, files, kind="deploy")
            os.utime(r.dir("app-x", f"r-{i}"), (time.time() + i, time.time() + i))
        removed = r.prune("app-x", keep_names={"r-0"}, keep=5)
        self.assertEqual(sorted(removed), ["r-1"])
        self.assertTrue(r.exists("app-x", "r-0"))
        self.assertEqual(r.manifest("app-x", "r-6")["hash"], promote.manifest_hash(files))

    def test_diff_case_rename_is_change(self):
        old = {"App.py": {"sha256": "1", "size": 1}, "gone.py": {"sha256": "2", "size": 1}}
        new = {"app.py": {"sha256": "1", "size": 1}}
        changed, deleted = promote.diff(old, new)
        self.assertEqual(changed, ["app.py"])
        self.assertEqual(deleted, ["gone.py"])


class RegistryTest(unittest.TestCase):
    def setUp(self):
        quiet_logging()
        self.home = fresh_dir("registry")
        conf = base_conf()
        self.live = self.home / "legacy-live" / "Hanko"
        (self.live / "app").mkdir(parents=True)
        conf["legacy"] = {"hankotrade": {"name": "Hankotrade App", "fingerprint": ["app/hanko.py"],
                                         "live": str(self.live), "port": 18911, "restart": "self", "trades": True,
                                         "deploy": "auto"}}
        self.ctx = make_ctx(self.home, conf)
        self.ws = self.ctx.paths.apps_ws

    def tearDown(self):
        remove_dir(self.home)

    def test_scan(self):
        (self.ws / "Hanko Copy" / "app").mkdir(parents=True)
        (self.ws / "Hanko Copy" / "app" / "hanko.py").write_text("x")       # fingerprint beats the name
        copy_dummy(self.ws / "Weather Board")
        (self.ws / "Notes").mkdir()
        (self.ws / "Notes" / "a.txt").write_text("x")
        (self.ws / "Tool").mkdir()
        (self.ws / "Tool" / "server.py").write_text("print(1)")
        (self.ws / "_server").mkdir()
        (self.ws / "Bad").mkdir()
        (self.ws / "Bad" / "server-app.json").write_text("{nope")
        res = registry.scan(self.ctx)
        self.assertEqual(sorted(res.apps), ["hankotrade", "weather-board"])
        self.assertEqual(res.apps["hankotrade"].kind, "legacy")
        self.assertEqual(res.apps["hankotrade"].conf["class"], "trading-demo")
        self.assertEqual(res.apps["weather-board"].live, self.ctx.paths.new_apps_live / "weather-board")
        self.assertIn("tool", res.suggested)
        self.assertEqual([x[1] for x in res.files_only], ["Notes", "Tool"])
        self.assertEqual(len(res.problems), 1)
        self.assertIn("not valid JSON", res.problems[0]["error"])

    def test_template_matcher_and_legacy_conf(self):
        m = registry.folder_matcher(self.ws, "apps")                         # no .stignore yet: template rules
        self.assertTrue(m.match("X/.runtime/a").ignored)
        self.assertTrue(m.match("X/node_modules/a.js").ignored)
        self.assertFalse(m.match("X/app/core.py").ignored)
        c = legacy.entry_conf("reverse-trading", legacy.DEFAULTS["reverse-trading"], {"rt_auto_approved": True})
        self.assertEqual(c["deploy"], "auto")
        self.assertEqual(c["class"], "trading-live")
        self.assertIn("is_engine", c["health_checks"])
        self.assertEqual(c["health_window_s"], 180.0)
        self.assertEqual(legacy.entry_conf("trading-view-copy", legacy.DEFAULTS["trading-view-copy"], {})
                         ["health_checks"], ["status", "started"])

    def test_baseline(self):
        (self.live / "app" / "hanko.py").write_text("x = 1\n")
        (self.live / "data").mkdir()
        (self.live / "data" / "state.json").write_text("{}")
        out = legacy.baseline(self.ctx)
        rel = out["hankotrade"]["release"]
        self.assertTrue(rel.startswith("r-baseline-"))
        files = promote.Releases(self.ctx).files("hankotrade", rel)
        self.assertEqual(sorted(files), ["app/hanko.py"])                       # never data\
        st = self.ctx.state.read_json(self.ctx.paths.apps_state / "hankotrade.json")
        self.assertEqual(st["bootstrap"], "pending")
        self.assertEqual(legacy.baseline(self.ctx)["hankotrade"]["skipped"], "already has a release")


class VenvCommands(unittest.TestCase):
    def test_commands(self):
        self.assertTrue(hvenv.dir_name(b"requests==2\n", "3.12.1").startswith(".venv-"))
        self.assertNotEqual(hvenv.dir_name(b"a\n", "3.12.1"), hvenv.dir_name(b"a\n", "3.12.2"))
        cmd = hvenv.pip_cmd(Path("C:/x/.venv-1"), Path("C:/x/requirements.txt"), False, "C:/wheels", True)
        self.assertEqual(cmd[1:8], ["-m", "pip", "install", "--disable-pip-version-check", "--no-input",
                                    "--only-binary=:all:", "--no-index"])
        self.assertIn("--find-links", cmd)
        self.assertNotIn("--only-binary=:all:", hvenv.pip_cmd(Path("v"), Path("r"), True))
        out = "ERROR: Could not find a version that satisfies the requirement lxml==5.0 (from versions: none)"
        self.assertEqual(hvenv.source_build_package(out), "lxml")
        self.assertIsNone(hvenv.source_build_package("all good"))


class StatusOutTest(unittest.TestCase):
    def setUp(self):
        quiet_logging()
        self.home = fresh_dir("statusout")
        self.ctx = make_ctx(self.home, base_conf())

    def tearDown(self):
        remove_dir(self.home)

    def test_written_only_when_changed(self):
        so = statusout.StatusOut(self.ctx)
        st = {"id": "weather-board", "name": "Weather Board", "state": "live", "port": 18802, "release": "r-1",
              "last_deploy": {"result": "deployed", "changed": ["a.py"], "tests": "2 passed"}}
        w1 = so.write_all([st], [{"app": "weather-board", "result": "deployed", "at": time.time(), "trigger": "sync"}])
        self.assertEqual(w1["apps"], 1)
        self.assertTrue(w1["status"])
        self.assertTrue(w1["md"])
        p = self.ctx.paths.server_dir / "apps" / "weather-board.json"
        rec = json.loads(p.read_text(encoding="utf-8"))
        self.assertEqual(rec["url"], "http://asus:18802/")
        self.assertEqual(rec["last_deploy"]["log"], "_server/logs/weather-board-last.txt")
        so2 = statusout.StatusOut(self.ctx)                                    # a restarted hub: nothing rewritten
        w2 = so2.write_all([st], [{"app": "weather-board", "result": "deployed", "at": w1 and time.time() - 1,
                                   "trigger": "sync"}])
        self.assertEqual(w2["apps"], 0)
        self.assertFalse(w2["status"])
        so.write_last_log("weather-board", "x" * 300_000)
        self.assertLessEqual((self.ctx.paths.server_dir / "logs" / "weather-board-last.txt").stat().st_size,
                             statusout.LAST_LOG_MAX)


if __name__ == "__main__":
    unittest.main()
