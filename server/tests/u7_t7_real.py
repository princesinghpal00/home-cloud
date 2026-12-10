"""T7 (spec 9/U7) - REAL run: a hub test instance on 127.0.0.1:18895 with its own Syncthing (GUI 18385, listen
tcp://127.0.0.1:18001) pairs a second local Syncthing (GUI 18386, listen tcp://127.0.0.1:18002) through join.ps1
(-NoAutostart -NoShortcuts, a test ClientHome and a test USERPROFILE).

Order (each step needs the ones before it):
  01 PC1 joins (first PC, both folders send-receive): files go up, ignore files byte-identical, data\\ never leaves,
     H11 progress seen in join.ps1's output, on the hub (server view) and from the agent
  02 files flow both ways
  03 a re-run with a new code is idempotent (same identity/config/ignores, review "clean", one agent)
  04 join codes are single-use; 05 they expire (refusal script + 403, and join.ps1 stops with rc 3)
  06 join.ps1 refuses when CLAUDECODE is set (rc 2, nothing written, the code stays usable)
  07 leave.ps1 removes PC1 (agent + Syncthing stopped, hub forgets it, files stay)
  08 PC2 joins with local differences: receive-only, then the review: Apps "S" (server wins), Files "M" (mine win)
Everything started is stopped in tearDownClass (agents, Syncthings, hub); nothing may be left running.

join.ps1 is started through WMI (u7_support.WmiRun) so neither CLAUDECODE nor a claude.exe parent is in its
environment; the refusal itself is tested separately (step 06 and u7_dry_run).
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import u7_support as S
from hub.testkit import http, http_json, subprocess_instance

HUB_PORT = 18895
HUB_GUI = "127.0.0.1:18385"
HUB_LISTEN = "tcp://127.0.0.1:18001"
PC_GUI = "127.0.0.1:18386"
PC_LISTEN = "tcp://127.0.0.1:18002"
PORTS = (HUB_PORT, 18385, 18386, 18001, 18002)
HUB = f"http://127.0.0.1:{HUB_PORT}"
JOIN_TIMEOUT = 480
# v2 integration (2026-12-10): a new PC's "files" folder is %USERPROFILE%\Home Cloud (homecloud-v2.md H12.1/H12.6,
# hub\pairing.py FILES_DIR_NAME, join.ps1 $script:HcFilesDirName); v1 used %USERPROFILE%\Cloud.
PC_FILES_DIR = "Home Cloud"
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def st_rest(gui: str, key: str, method: str, path: str, body=None, timeout: float = 10):
    """(status, parsed json or text) from a Syncthing REST API."""
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(f"http://{gui}{path}", data=data, method=method,
                                 headers={"X-API-Key": key, "Content-Type": "application/json"})
    try:
        with _opener.open(req, timeout=timeout) as r:
            raw = r.read()
            st = r.status
    except urllib.error.HTTPError as e:
        raw, st = e.read(), e.code
    except OSError:
        return 0, None
    try:
        return st, json.loads(raw.decode("utf-8")) if raw else None
    except ValueError:
        return st, raw.decode("utf-8", "replace")


def sha(p: Path) -> str:
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def read(p: Path) -> str:
    try:
        return Path(p).read_text(encoding="utf-8")
    except OSError:
        return ""


class T7(unittest.TestCase):
    ok_steps: set = set()
    notes: list = []

    # ------------------------------------------------------------------------------------------------ setup
    @classmethod
    def setUpClass(cls):
        busy = [p for p in PORTS if not S.port_free(p)]
        if busy:
            raise unittest.SkipTest(f"T7 ports busy: {busy}")
        if not S.SYNCTHING.is_file():
            raise unittest.SkipTest(f"missing {S.SYNCTHING}")
        cls.base = S.fresh_dir("t7 run")                                   # a path with spaces
        cls.hub_home = cls.base / "hub home"
        (cls.hub_home / "syncthing").mkdir(parents=True)
        shutil.copy2(S.SYNCTHING, cls.hub_home / "syncthing" / "syncthing.exe")   # own exe path: ours to stop
        cls.scripts = cls.base / "scripts"
        cls.scripts.mkdir()
        cls.p1 = cls.base / "pc1 profile"
        cls.p2 = cls.base / "pc2 profile"
        cls.hc1 = cls.base / "pc1 agent home"
        cls.hc2 = cls.base / "pc2 agent home"
        cls.ids = {}
        cls.runs = []
        conf = {"syncthing": {"gui": HUB_GUI, "listen": HUB_LISTEN,
                              "exe": str(cls.hub_home / "syncthing" / "syncthing.exe")},
                "hub": {"public_url": f"{HUB}/"},
                "pairing": {"addresses": [HUB_LISTEN], "server_name": "asus"}}
        cls.hub = subprocess_instance(cls.hub_home, HUB_PORT, conf=conf, env_extra={"PYTHONPATH": str(S.TESTS_DIR)},
                                      args=("--modules", "u7_fake_agents,hub.pairing"), wait_s=60)
        cls.apps_ws = cls.hub_home / "Cloud" / "Apps"
        cls.files_ws = cls.hub_home / "Cloud" / "Files"
        sec = json.loads((cls.hub_home / "secrets" / "syncthing.json").read_text(encoding="utf-8"))
        cls.hub_key = sec["apikey"]
        up = S.wait_until(lambda: st_rest(HUB_GUI, cls.hub_key, "GET", "/rest/system/status")[0] == 200, 120, 1)
        if not up:
            cls._cleanup()
            raise RuntimeError("the hub's Syncthing did not come up on " + HUB_GUI)
        cls.hub_id = st_rest(HUB_GUI, cls.hub_key, "GET", "/rest/system/status")[1]["myID"]

    @classmethod
    def tearDownClass(cls):
        cls._cleanup()
        left = S.processes_matching(str(cls.base))
        busy = [p for p in PORTS if not S.port_free(p)]
        print("\nT7 notes:\n  " + "\n  ".join(cls.notes))
        if left or busy:
            for pid, _n, _c in left:
                S.kill_tree(pid)
            raise AssertionError(f"T7 left processes {left} / busy ports {busy}")
        if {"01", "02", "03", "06", "07", "08"} <= cls.ok_steps:
            S.remove_dir(cls.base)
        else:
            print(f"T7: a step failed; files kept in {cls.base}")

    @classmethod
    def _cleanup(cls):
        for hc in (getattr(cls, "hc1", None), getattr(cls, "hc2", None)):
            if hc and hc.exists():
                cls._stop_client(hc)
        for r in getattr(cls, "runs", []):
            if not r.done():
                r.kill()
        hub = getattr(cls, "hub", None)
        if hub is not None:
            hub.stop()
        # the hub stops its own Syncthing (stop_on_exit); anything of ours still running is killed by pid
        S.wait_until(lambda: not S.processes_matching(str(cls.hub_home)), 30, 1)

    @classmethod
    def _stop_client(cls, hc: Path):
        """Stop the agent (stop file, then its pid) and our Syncthing (REST, then by exe path) of one client home."""
        stopf = hc / "agent.stop"
        try:
            pid = int(json.loads(read(hc / "state.json") or "{}").get("pid") or 0)
        except ValueError:
            pid = 0
        if pid and any(p == pid for p, _n, _c in S.processes_matching(str(hc))):
            stopf.write_text("stop", encoding="ascii")
            S.wait_until(lambda: not any(p == pid for p, _n, _c in S.processes_matching(str(hc / "agent.ps1"))), 25, 1)
        key = read(hc / "secrets" / "apikey.txt").strip()
        if key:
            st_rest(PC_GUI, key, "POST", "/rest/system/shutdown")
        S.wait_until(lambda: not S.processes_matching(str(hc)), 20, 1)
        for pid, _n, _c in S.processes_matching(str(hc)):
            S.kill_tree(pid)
        try:
            stopf.unlink()
        except OSError:
            pass

    # ------------------------------------------------------------------------------------------------ helpers
    def need(self, *steps):
        miss = [s for s in steps if s not in self.ok_steps]
        if miss:
            self.skipTest(f"needs step(s) {miss}")

    def new_code(self, **kw) -> str:
        body = {"files": True, "apps": True}
        body.update(kw)
        st, j = http_json("POST", HUB + "/api/join/new-code", body)
        self.assertEqual(st, 200, j)
        return j["code"]

    def fetch_script(self, code: str) -> tuple:
        st, h, body = http("GET", f"{HUB}/join/{code}.ps1")
        self.assertEqual(st, 200)
        p = self.scripts / f"join {code}.ps1"
        p.write_bytes(body)
        return p, h.get("x-homecloud-join"), body

    def env_for(self, profile: Path, extra: dict | None = None) -> dict:
        e = {"HOMECLOUD_TEST_WAIT_S": "300"}
        e.update(extra or {})
        return S.staging_env(self.base, profile, e)

    def join_args(self, hc: Path) -> list:
        return ["-ClientHome", str(hc), "-NoAutostart", "-NoShortcuts", "-Server", f"127.0.0.1:{HUB_PORT}",
                "-DirectAddress", HUB_LISTEN, "-GuiAddress", PC_GUI, "-ListenAddress", PC_LISTEN]

    def run_join(self, name: str, script: Path, hc: Path, profile: Path, extra_env=None, poll=None) -> tuple:
        run = S.WmiRun(self.base / "runs", name, script, self.join_args(hc), self.env_for(profile, extra_env), self.base)
        self.runs.append(run)
        stop = threading.Event()
        th = None
        if poll:
            th = threading.Thread(target=poll, args=(stop,), daemon=True)
            th.start()
        rc = run.wait(JOIN_TIMEOUT)
        stop.set()
        if th:
            th.join(10)
        out = run.output()
        if rc is None:
            run.kill()
            self.fail(f"{name}: join.ps1 did not finish in {JOIN_TIMEOUT} s:\n{out[-4000:]}")
        log = read(hc / "join.log")
        self.notes.append(f"{name}: rc {rc}; command: {read(run.cmd_file)[:300]}")
        return rc, out, log

    def hub_devices(self) -> dict:
        d = json.loads(read(self.hub_home / "state" / "devices.json") or "{}")
        return d.get("devices") or {}

    def pc_rest(self, hc: Path, method: str, path: str, body=None):
        return st_rest(PC_GUI, read(hc / "secrets" / "apikey.txt").strip(), method, path, body)

    def agent_pids(self, hc: Path) -> list:
        return [p for p, n, c in S.processes_matching(str(hc / "agent.ps1")) if n.lower() == "powershell.exe"]

    def st_pids(self, hc: Path) -> list:
        return [p for p, n, c in S.processes_matching(str(hc / "syncthing" / "syncthing.exe"))
                if n.lower() == "syncthing.exe"]

    def assert_ignores(self, root: Path, kind: str, side: str = "server"):
        # v2 integration (2026-12-10): a PC's linked folders get the "pc" variant (the server part + the H12.2 keep
        # section: always-kept lines, "#include .stkeep", "/*"), and a .stkeep listing every top-level entry that
        # was there at the join (nothing on the PC changes); the server's folders keep the server part only.
        self.assertEqual((root / ".stignore").read_bytes(), S.template_bytes(kind, "pc" if side == "pc" else "local"),
                         f"{root}\\.stignore")
        self.assertEqual((root / ".stglobalignore").read_bytes(), S.template_bytes(kind, "shared"),
                         f"{root}\\.stglobalignore")
        if side == "pc":
            from hub.ignore import always_kept, read_keep
            kept = read_keep(root)
            self.assertIsNotNone(kept, f"{root}\\.stkeep missing")
            fixed = set(always_kept(kind))
            for e in root.iterdir():
                if not e.name.startswith((".st", "~syncthing~")) and not e.name.endswith(".tmp") \
                        and e.name not in fixed:
                    self.assertIn(e.name, kept, f"{e.name} is on the PC but not kept")

    def scan_hub(self, *folders):
        for f in folders:
            st_rest(HUB_GUI, self.hub_key, "POST", f"/rest/db/scan?folder={f}")

    # ------------------------------------------------------------------------------------------------ steps
    def test_01_first_pc_joins(self):
        apps1 = self.p1 / "Desktop" / "APPLICATIONS"
        S.make_app(apps1, "Reverse Trading", "rt")
        S.make_app(apps1, "Hankotrade App", "hanko")
        cloud1 = self.p1 / PC_FILES_DIR
        (cloud1 / "Photos").mkdir(parents=True)
        (cloud1 / "notes.txt").write_text("pc1 notes v1\n", encoding="utf-8")
        (cloud1 / "doc with spaces.txt").write_text("hello from pc1\n", encoding="utf-8")
        (cloud1 / "Photos" / "big.bin").write_bytes(os.urandom(24 * 1024 * 1024))
        (cloud1 / "Photos" / "big.bin.tmp").write_text("temp - must not sync", encoding="utf-8")
        code = self.new_code()
        script, state, _b = self.fetch_script(code)
        self.assertEqual(state, "waiting")
        seen = {"server_up_max": 0, "server_up_bytes_max": 0, "texts": set()}

        def poll(stop):
            while not stop.is_set():
                try:
                    st, j = http_json("GET", HUB + "/api/pair/devices", timeout=5)
                    if st == 200:
                        for d in j.get("devices") or []:
                            # the hub's own view (asus db/status) and whatever the dashboard shows (agent if fresh)
                            for p in (d.get("server_view") or {}, d.get("progress") or {}):
                                seen["server_up_max"] = max(seen["server_up_max"], int(p.get("upload_items") or 0))
                                seen["server_up_bytes_max"] = max(seen["server_up_bytes_max"],
                                                                  int(p.get("upload_bytes") or 0))
                            if d.get("text"):
                                seen["texts"].add(d["text"])
                except (OSError, ValueError):
                    pass
                stop.wait(1)

        rc, out, log = self.run_join("pc1-join", script, self.hc1, self.p1, poll=poll)
        self.assertEqual(rc, 0, out[-6000:])
        self.assertIn("Home Cloud is set up on", out)
        self.assertIn("Paired with asus", out)
        self.assertIn("Everything is synced.", out)
        # H11: the ASCII bar in join.ps1's output, and the server view while files were going up
        bars = [ln for ln in out.splitlines() if ln.startswith("Upload to asus")]
        self.assertTrue(bars, out[-3000:])
        self.assertTrue(all("[" in b and "%" in b for b in bars), bars)
        self.assertTrue(bars[-1].rstrip().endswith("Up to date") or "100.0%" in bars[-1], bars[-1])
        self.notes.append(f"pc1 join bars: {bars[:4]} ... {bars[-1]}")
        self.notes.append(f"pc1 hub view during the join: max upload items {seen['server_up_max']}, "
                          f"max bytes {seen['server_up_bytes_max']}, texts {sorted(seen['texts'])[:6]}")
        self.assertGreater(seen["server_up_bytes_max"], 0, "the hub never saw files left to upload")
        # identity, hub record
        cj = json.loads(read(self.hc1 / "client.json"))
        dev = cj["device_id"]
        self.ids["pc1"] = dev
        rec = self.hub_devices()[dev]
        self.assertTrue(rec["seed"])
        self.assertEqual(rec["folder_types"], {"apps": "sendreceive", "files": "sendreceive"})
        self.assertEqual(rec["review"], {"apps": "not-needed", "files": "not-needed"})
        self.assertEqual(cj["server_device_id"], self.hub_id)
        self.assertEqual(cj["hub"], f"{HUB}/")
        self.assertEqual(cj["gui"], PC_GUI)
        self.assertEqual(Path(cj["folders"]["apps"]), apps1)
        self.assertEqual(Path(cj["folders"]["files"]), cloud1)
        self.assertFalse((self.hc1 / "client.json").read_bytes().startswith(b"\xef\xbb\xbf"))
        # ignore files byte-identical to the hub templates (PC and asus)
        self.assert_ignores(apps1, "apps", "pc")
        self.assert_ignores(cloud1, "files", "pc")
        self.assert_ignores(self.apps_ws, "apps")
        self.assert_ignores(self.files_ws, "files")
        # files went up; runtime state, environments and temp files did not
        for rel in ("Reverse Trading/app/oanda.py", "Hankotrade App/app/hanko.py", "Hankotrade App/README.md",
                    "CLAUDE.md"):
            self.assertTrue((self.apps_ws / rel).is_file(), rel)
        self.assertEqual(sha(self.files_ws / "Photos" / "big.bin"), sha(cloud1 / "Photos" / "big.bin"))
        self.assertEqual(read(self.files_ws / "doc with spaces.txt"), "hello from pc1\n")
        for rel in ("Reverse Trading/data", "Hankotrade App/data", "Hankotrade App/.venv",
                    "Hankotrade App/app/__pycache__"):
            self.assertFalse((self.apps_ws / rel).exists(), rel)
        self.assertFalse((self.files_ws / "Photos" / "big.bin.tmp").exists())
        hits = [p for p in self.hub_home.rglob("*") if p.is_file() and p.suffix in (".json", ".py", ".md", ".txt")
                and b"FAKE-TEST-TOKEN-NOT-REAL" in p.read_bytes()]
        self.assertEqual(hits, [], "a data\\ token reached the server")
        # the agent runs (one), reports to the hub, and the hub prefers its fresh progress block
        self.assertEqual(len(self.agent_pids(self.hc1)), 1)
        self.assertTrue(S.wait_until(lambda: any(r.get("device_id") == dev for r in
                                                 http_json("GET", HUB + "/api/test/agent-reports")[1]["reports"]), 60, 2),
                        "no agent report reached the hub")
        st, ps = http_json("GET", f"{HUB}/api/pair/status?device={dev}")
        self.assertEqual(st, 200, ps)
        self.assertEqual(ps["progress"]["source"], "agent", ps)
        self.assertIn("upload_pct", ps["progress"])
        self.assertTrue(ps["connected"])
        self.notes.append(f"pc1 status after join: {ps['text']!r}; agent progress {ps['progress']}")
        # nothing in the real profile and no Startup/Desktop shortcuts (NoAutostart / NoShortcuts)
        self.assertFalse(list((self.p1 / "AppData").rglob("*.lnk")))
        self.assertFalse((self.p1 / "Desktop" / "Home Cloud.url").exists())
        self.ok_steps.add("01")

    def test_02_files_flow_both_ways(self):
        self.need("01")
        cloud1 = self.p1 / PC_FILES_DIR
        apps1 = self.p1 / "Desktop" / "APPLICATIONS"
        # v2 integration (2026-12-10, H12): a server change inside an entry the PC keeps arrives on the PC; a NEW
        # top-level entry made elsewhere stays in the cloud only on this PC (v1 downloaded it).
        (self.files_ws / "Photos" / "from asus.txt").write_text("written on the server\n", encoding="utf-8")
        (self.files_ws / "only on asus.txt").write_text("server-only top-level file\n", encoding="utf-8")
        (self.apps_ws / "Hankotrade App" / "server-note.md").write_text("server note\n", encoding="utf-8")
        self.scan_hub("files", "apps")
        self.assertTrue(S.wait_until(lambda: read(cloud1 / "Photos" / "from asus.txt") == "written on the server\n",
                                     90, 1), "server -> PC (Files, a kept folder) did not arrive")
        self.assertTrue(S.wait_until(lambda: (apps1 / "Hankotrade App" / "server-note.md").is_file(), 90, 1),
                        "server -> PC (Apps) did not arrive")
        time.sleep(3)
        self.assertFalse((cloud1 / "only on asus.txt").exists(), "a cloud-only top-level entry was downloaded")
        (cloud1 / "after join.txt").write_text("written on pc1 after the join\n", encoding="utf-8")
        (cloud1 / "notes.txt").write_text("pc1 notes v2\n", encoding="utf-8")
        self.assertTrue(S.wait_until(lambda: read(self.files_ws / "after join.txt") == "written on pc1 after the join\n",
                                     90, 1), "PC -> server did not arrive")
        self.assertTrue(S.wait_until(lambda: read(self.files_ws / "notes.txt") == "pc1 notes v2\n", 90, 1))
        self.ok_steps.add("02")

    def test_03_rerun_is_idempotent(self):
        self.need("01")
        apps1 = self.p1 / "Desktop" / "APPLICATIONS"
        cloud1 = self.p1 / PC_FILES_DIR
        before = {"client": json.loads(read(self.hc1 / "client.json")),
                  "ign": {str(p): sha(p) for r in (apps1, cloud1) for p in (r / ".stignore", r / ".stglobalignore")},
                  "cert": sha(self.hc1 / "syncthing-home" / "cert.pem"),
                  "apikey": read(self.hc1 / "secrets" / "apikey.txt"),
                  "paired_at": self.hub_devices()[self.ids["pc1"]]["paired_at"],
                  "claude": read(apps1 / "CLAUDE.md")}
        code = self.new_code()
        script, _state, _b = self.fetch_script(code)
        rc, out, log = self.run_join("pc1-rerun", script, self.hc1, self.p1)
        self.assertEqual(rc, 0, out[-6000:])
        self.assertIn("Stopped the running Home Cloud agent and Syncthing", out)
        self.assertIn("Syncthing is already installed (checksum ok)", out)
        self.assertNotIn("Created this computer's Syncthing identity", out)
        self.assertEqual(out.count("nothing the server does not have"), 2, out[-4000:])   # review: clean x2
        self.assertEqual(json.loads(read(self.hc1 / "client.json")), before["client"])
        self.assertEqual({str(p): sha(p) for r in (apps1, cloud1) for p in (r / ".stignore", r / ".stglobalignore")},
                         before["ign"])
        self.assertEqual(sha(self.hc1 / "syncthing-home" / "cert.pem"), before["cert"])
        self.assertEqual(read(self.hc1 / "secrets" / "apikey.txt"), before["apikey"])
        self.assertEqual(read(apps1 / "CLAUDE.md"), before["claude"])
        self.assertEqual(list(apps1.glob(".stignore.before-hub*")) + list(cloud1.glob(".stignore.before-hub*")), [])
        devs = self.hub_devices()
        self.assertEqual(list(devs), [self.ids["pc1"]])
        rec = devs[self.ids["pc1"]]
        self.assertEqual(rec["paired_at"], before["paired_at"])
        self.assertIn("rejoined_at", rec)
        self.assertEqual(rec["review"], {"apps": "clean", "files": "clean"})
        self.assertEqual(rec["folder_types"], {"apps": "sendreceive", "files": "sendreceive"})
        st, folders = self.pc_rest(self.hc1, "GET", "/rest/config/folders")
        self.assertEqual(st, 200)
        self.assertEqual(sorted((f["id"], f["type"]) for f in folders), [("apps", "sendreceive"), ("files", "sendreceive")])
        st, devices = self.pc_rest(self.hc1, "GET", "/rest/config/devices")
        self.assertEqual(sorted(d["deviceID"] for d in devices), sorted([self.ids["pc1"], self.hub_id]))
        self.assertEqual(len(self.agent_pids(self.hc1)), 1, "exactly one agent after a re-run")
        self.assertLessEqual(len(self.st_pids(self.hc1)), 2, "one Syncthing (monitor + child) after a re-run")
        self.notes.append(f"pc1 re-run: agents {self.agent_pids(self.hc1)}, syncthing {self.st_pids(self.hc1)}")
        self.ok_steps.add("03")

    def test_04_codes_are_single_use(self):
        self.need("01")
        jr = json.loads(read(self.hub_home / "state" / "joins.json"))
        used = [c for c, r in jr["codes"].items() if r.get("used_by") == self.ids["pc1"]]
        self.assertGreaterEqual(len(used), 1)
        for code in used:
            st, j = http_json("POST", HUB + "/api/pair", {
                "code": code, "device_id": S.PC3, "name": "intruder", "computer": "X",
                "folders": {"apps": None, "files": r"C:\Users\x\Cloud", "rt": None, "extra": {}}, "detect": {}})
            self.assertEqual(st, 403, j)
            self.assertIn("already used", j.get("error", ""))
            st, cs = http_json("GET", f"{HUB}/api/join/code-status?code={code}")
            self.assertEqual((cs["state"], cs["device_id"]), ("used", self.ids["pc1"]))
        self.assertNotIn(S.PC3, self.hub_devices())

    def test_05_codes_expire(self):
        code = self.new_code()
        early, _state, _b = self.fetch_script(code)          # fetched while still valid
        p = self.hub_home / "state" / "joins.json"
        j = json.loads(read(p))
        j["codes"][code]["expires_at"] = time.time() - 5
        tmp = p.with_suffix(".t7tmp")
        tmp.write_text(json.dumps(j), encoding="utf-8")
        os.replace(tmp, p)
        st, h, body = http("GET", f"{HUB}/join/{code}.ps1")
        self.assertEqual((st, h.get("x-homecloud-join")), (200, "expired"))
        self.assertIn(b"expired", body)
        self.assertNotIn(b"Invoke-HcJoin", body)
        st, j2 = http_json("POST", HUB + "/api/pair", {
            "code": code, "device_id": S.PC3, "name": "late", "computer": "X",
            "folders": {"apps": None, "files": r"C:\Users\x\Cloud", "rt": None, "extra": {}}, "detect": {}})
        self.assertEqual(st, 403, j2)
        self.assertIn("expired", j2.get("error", ""))
        # the script fetched before expiry stops at its code check (rc 3) before writing anything
        hc = self.base / "expired agent home"
        rc, out, _log = self.run_join("expired-join", early, hc, self.p2)
        self.assertEqual(rc, 3, out)
        self.assertIn("this join code is expired", out)
        self.assertFalse(hc.exists())
        self.assertFalse((self.p2 / PC_FILES_DIR).exists())

    def test_06_refuses_under_claude(self):
        self.code_pc2 = None
        code = self.new_code(files=True, apps=True)
        script, _state, _b = self.fetch_script(code)
        env = S.staging_env(self.base, self.p2, {"CLAUDECODE": "1"}, drop_claude=False)
        rc, out = S.run_ps(["-File", str(script)] + self.join_args(self.hc2), env=env, timeout=120)
        self.assertEqual(rc, 2, out)
        self.assertIn("CLAUDECODE is set", out)
        self.assertIn("Nothing was changed", out)
        self.assertFalse(self.hc2.exists())
        st, cs = http_json("GET", f"{HUB}/api/join/code-status?code={code}")
        self.assertEqual(cs["state"], "waiting", "a refused run must not use up the code")
        type(self).code_pc2 = code
        type(self).script_pc2 = script
        self.ok_steps.add("06")

    def test_07_leave_removes_pc1(self):
        self.need("01")
        dev = self.ids["pc1"]
        leave = self.hc1 / "leave.ps1"
        self.assertEqual(leave.read_bytes(), S.LEAVE_PS1.read_bytes())
        rc, out = S.run_ps(["-File", str(leave), "-ClientHome", str(self.hc1)], env=self.env_for(self.p1), timeout=180)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.agent_pids(self.hc1), [])
        self.assertEqual(self.st_pids(self.hc1), [])
        self.assertNotIn(dev, self.hub_devices())
        hist = [json.loads(x) for x in read(self.hub_home / "state" / "devices-removed.jsonl").splitlines() if x.strip()]
        self.assertEqual(hist[-1]["device_id"], dev)
        st, devices = st_rest(HUB_GUI, self.hub_key, "GET", "/rest/config/devices")
        self.assertNotIn(dev, [d["deviceID"] for d in devices])
        self.assertTrue((self.hc1 / "client.json.left").is_file())
        self.assertFalse((self.hc1 / "client.json").exists())
        self.assertTrue((self.p1 / PC_FILES_DIR / "notes.txt").is_file(), "files stay on the PC")
        self.ok_steps.add("07")

    def test_08_later_pc_review(self):
        self.need("01", "02", "06", "07")
        apps2 = self.p2 / "Desktop" / "APPLICATIONS"
        hanko2 = S.make_app(apps2, "Hankotrade App", "hanko", token_text="FAKE-PC2-TOKEN-NOT-REAL")
        (hanko2 / "README.md").write_text("pc2 changed this readme\n", encoding="utf-8")
        (hanko2 / "pc2-only.txt").write_text("only on pc2\n", encoding="utf-8")
        cloud2 = self.p2 / PC_FILES_DIR
        cloud2.mkdir(parents=True, exist_ok=True)
        (cloud2 / "notes.txt").write_text("pc2 notes\n", encoding="utf-8")
        (cloud2 / "pc2 local only.txt").write_text("pc2 local file\n", encoding="utf-8")
        time.sleep(2)                                         # PC2's edits are newer than the server's copies
        rc, out, log = self.run_join("pc2-join", self.script_pc2, self.hc2, self.p2,
                                     extra_env={"HOMECLOUD_TEST_ANSWERS": "apps=S;files=M"})
        self.notes.append("pc2 join output (tail): " + " | ".join(out.strip().splitlines()[-14:]))
        self.assertEqual(rc, 0, out[-6000:])
        self.assertIn("Folders: Apps (receive first, then review), Files (receive first, then review)", out)
        self.assertIn("Apps: the server copy won; this PC now sends and receives.", out)
        self.assertIn("Files: this PC's files are being sent to the server (where both had a file, both copies are kept).",
                      out)
        dev = json.loads(read(self.hc2 / "client.json"))["device_id"]
        rec = self.hub_devices()[dev]
        self.assertFalse(rec["seed"], rec)
        self.assertEqual(rec["review"], {"apps": "server-wins", "files": "mine-win"})
        self.assertEqual(rec["folder_types"], {"apps": "sendreceive", "files": "sendreceive"})
        st, folders = self.pc_rest(self.hc2, "GET", "/rest/config/folders")
        self.assertEqual(sorted((f["id"], f["type"]) for f in folders), [("apps", "sendreceive"), ("files", "sendreceive")])
        # Apps, S: PC2's local additions are gone and the server's README is back; its data\ is untouched
        self.assertFalse((hanko2 / "pc2-only.txt").exists())
        self.assertEqual(read(hanko2 / "README.md"), read(self.apps_ws / "Hankotrade App" / "README.md"))
        self.assertTrue((hanko2 / "data" / "config.json").is_file())
        self.assertFalse((self.apps_ws / "Hankotrade App" / "pc2-only.txt").exists())
        # v2 integration (2026-12-10, H12.2): PC2 never had Reverse Trading, so it stays in the cloud only there
        # (v1 downloaded every app to every PC)
        self.assertFalse((apps2 / "Reverse Trading").exists(), "a cloud-only app was downloaded to PC2")
        vers = sorted(str(p.relative_to(apps2)) for p in (apps2 / ".stversions").rglob("*") if p.is_file()) \
            if (apps2 / ".stversions").is_dir() else []
        conflicts_apps = sorted(p.name for p in hanko2.glob("*sync-conflict*"))
        self.notes.append(f"pc2 Apps after S: .stversions = {vers}; conflict copies left = {conflicts_apps}")
        self.assertEqual(conflicts_apps, [])
        self.assertTrue(any(v.endswith("pc2-only.txt") for v in vers), "S keeps the undone file in .stversions")
        # Files, M: PC2's local file reaches the server; PC2's text is not lost (notes.txt or a conflict copy)
        self.assertTrue(S.wait_until(lambda: read(self.files_ws / "pc2 local only.txt") == "pc2 local file\n", 90, 1),
                        "PC2's local-only file did not reach the server")

        def pc2_notes_on_server():
            return [p.name for p in self.files_ws.glob("notes*.txt") if read(p) == "pc2 notes\n"]
        self.assertTrue(S.wait_until(pc2_notes_on_server, 90, 1), "PC2's notes text did not reach the server")
        # receive-only never makes a local edit global: the server keeps notes.txt, PC2's text is the conflict copy
        self.assertEqual(read(self.files_ws / "notes.txt"), "pc1 notes v2\n")
        self.assertTrue(all("sync-conflict" in n for n in pc2_notes_on_server()), pc2_notes_on_server())
        self.notes.append(f"pc2 Files after M: server notes.txt = {read(self.files_ws / 'notes.txt')!r}; files with "
                          f"PC2's text on the server = {pc2_notes_on_server()}; PC2 has "
                          f"{sorted(p.name for p in cloud2.glob('notes*'))}")
        self.assertFalse(any(b"FAKE-PC2-TOKEN-NOT-REAL" in p.read_bytes() for p in self.apps_ws.rglob("config.json")))
        self.ok_steps.add("08")


if __name__ == "__main__":
    unittest.main()
