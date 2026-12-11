"""U10 loop tests (agent.ps1 -NoTray -NoSyncthingStart, the real loop, not -Once):
single instance (named mutex), report cadence (15 s), notify ids remembered, stop file, mutex released on exit,
self-update end to end (download -> sha256 + parse check -> write agent.ps1 (+ .prev) -> exit -> new copy runs),
and H11 progress in the real loop: rate + time left measured over the 3 s samples, and "Upload finished" after a
large upload.
Fake Syncthing on 127.0.0.1:18963, fake hub on 127.0.0.1:18964.
"""
import hashlib
import os
import re
import subprocess
import time
import unittest

import u10_common as c
import u10_fakes as f

ST = None
HUB = None
STARTED_HOMES = []


def setUpModule():
    global ST, HUB
    ST = f.FakeSyncthing(c.PORT_FAKE_ST2).start()
    HUB = f.FakeHub(c.PORT_FAKE_HUB2).start()


def tearDownModule():
    try:
        for home in STARTED_HOMES:
            left = [p for p in c.processes_matching(home) if p[1].lower() == "powershell.exe"]
            c.kill_pids([p[0] for p in left])
    finally:
        ST.stop()
        HUB.stop()


class LoopBase(unittest.TestCase):
    def setUp(self):
        ST.reset()
        HUB.reset()

    def make(self, prefix):
        base, home, cfg = c.make_client_home(prefix, gui_port=c.PORT_FAKE_ST2, hub_port=c.PORT_FAKE_HUB2)
        STARTED_HOMES.append(home)
        return base, home

    def start_agent(self, base, home, capture=False):
        args = [c.POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", os.path.join(home, "agent.ps1"),
                "-ClientHome", home, "-NoTray", "-NoSyncthingStart"]
        out = subprocess.PIPE if capture else subprocess.DEVNULL
        return subprocess.Popen(args, env=c.isolated_env(base), stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                                creationflags=0x08000000, cwd=base)

    def wait_reports(self, n, timeout):
        return c.wait_until(lambda: len(HUB.reports) >= n, timeout)

    def state(self, home):
        try:
            return c.read_json(os.path.join(home, "state.json"))
        except Exception:
            return None

    def stop_via_file(self, home, proc=None, pid=None, timeout=20):
        open(os.path.join(home, "agent.stop"), "w").close()
        if proc is not None:
            rc = proc.wait(timeout)
            return rc
        gone = c.wait_until(lambda: not any(p[0] == pid for p in c.processes_matching(home)), timeout)
        return 0 if gone else None


class TestLoop(LoopBase):
    def test_single_instance_cadence_notify_and_stop_file(self):
        base, home = self.make("loop")
        HUB.report_reply = {"ok": True, "open_questions": 0,
                            "notify": [{"id": "m-9", "title": "Home Cloud", "text": "hello from the hub",
                                        "url": "http://asus:8790/#chat"}]}
        p1 = self.start_agent(base, home)
        try:
            self.assertTrue(self.wait_reports(1, 20), "no first report")
            st = c.wait_until(lambda: (self.state(home) or {}).get("pid") == p1.pid and self.state(home), 10)
            self.assertTrue(st, "state.json does not carry the agent pid")
            # a second copy exits silently while the first one holds the mutex
            p2 = self.start_agent(base, home, capture=True)
            out2, err2 = p2.communicate(timeout=30)
            self.assertEqual(p2.returncode, 0)
            self.assertEqual((out2.strip(), err2.strip()), (b"", b""))
            # reports every 15 s
            self.assertTrue(self.wait_reports(2, 25), "no second report")
            at = [r["json"]["at"] for r in HUB.reports[:2]]
            self.assertTrue(13 <= at[1] - at[0] <= 18, at)
            self.assertEqual(HUB.reports[0]["json"]["state"], "idle")
            st = self.state(home)
            self.assertEqual(st["shown_notify"], ["m-9"])
            self.assertIn("Message m-9: Home Cloud - hello from the hub", c.rt(os.path.join(home, "agent.log")))
            # stop file -> clean exit
            rc = self.stop_via_file(home, proc=p1)
            self.assertEqual(rc, 0)
            self.assertFalse(os.path.exists(os.path.join(home, "agent.stop")))
            log = c.rt(os.path.join(home, "agent.log"))
            self.assertIn("Stop file found - quitting", log)
            self.assertIn("Home Cloud agent stopped (Syncthing keeps running)", log)
            self.assertEqual(ST.posts(), [], "the agent must not POST anything to Syncthing on its own")
            # the mutex was released: a new copy runs and reports
            n = len(HUB.reports)
            p3 = self.start_agent(base, home)
            self.assertTrue(self.wait_reports(n + 1, 20), "restarted agent did not report")
            self.assertEqual(self.stop_via_file(home, proc=p3), 0)
        finally:
            for p in (p1,):
                if p.poll() is None:
                    p.kill()

    def test_self_update_restarts_the_new_copy(self):
        base, home = self.make("upd")
        old = c.rb(os.path.join(home, "agent.ps1"))
        new = old.replace(b"$script:AgentVersion = '2.0.10'", b"$script:AgentVersion = '2.0.11'")
        self.assertNotEqual(new, old)
        HUB.agent_ps1 = new
        sha = hashlib.sha256(new).hexdigest().upper()
        HUB.report_reply = {"ok": True, "open_questions": 0, "agent": {"version": "2.0.11", "sha256": sha}}
        p1 = self.start_agent(base, home)
        rc = p1.wait(60)
        self.assertEqual(rc, 0)
        self.assertEqual(c.rb(os.path.join(home, "agent.ps1")), new)
        self.assertEqual(c.rb(os.path.join(home, "agent.ps1.prev")), old)
        got = c.wait_until(lambda: [r for r in HUB.reports if r["json"]["agent_version"] == "2.0.11"], 40)
        self.assertTrue(got, "the updated copy did not report")
        st = c.wait_until(lambda: (self.state(home) or {}).get("pid") not in (None, 0, p1.pid) and self.state(home), 20)
        self.assertTrue(st)
        new_pid = st["pid"]
        procs = c.processes_matching(home)
        self.assertTrue(any(p[0] == new_pid and p[1].lower() == "powershell.exe" for p in procs), procs)
        log = c.rt(os.path.join(home, "agent.log"))
        self.assertIn("Agent updated to 2.0.11 (previous copy kept as agent.ps1.prev)", log)
        self.assertIn("Started the updated agent", log)
        self.assertIn("Home Cloud agent 2.0.11 starting", log)
        self.assertEqual(self.stop_via_file(home, pid=new_pid), 0)

    def test_progress_rate_eta_and_upload_finished(self):
        """H11 in the real loop: the server takes 80 MB (80 files) from this PC at 2 MB/s, starting with the first
        completion request. Report 1 has one sample (no rate yet), report 2 a measured rate and time left, then the
        upload ends (> 50 files) -> exactly one "Upload finished" and a report with nothing left."""
        base, home = self.make("prog")
        mb = 1024 * 1024
        t0 = []

        def completion():
            if not t0:
                t0.append(time.time())
            need = max(0, 80 * mb - int(2 * mb * (time.time() - t0[0])))
            return {"completion": 100.0 * (1 - need / (100.0 * mb)), "needBytes": need, "needItems": -(-need // mb),
                    "needDeletes": 0, "globalBytes": 100 * mb, "globalItems": 100, "remoteState": "valid"}
        ST.state["completion"]["apps"] = completion
        p = self.start_agent(base, home)
        log_path = os.path.join(home, "agent.log")
        try:
            self.assertTrue(self.wait_reports(2, 30), "no second report")
            r1 = HUB.reports[0]["json"]["progress"]
            self.assertEqual((r1["upload_rate_bps"], r1["upload_eta_s"]), (0, None))     # one sample: estimating
            self.assertGreater(r1["upload_items"], 50)
            r2 = HUB.reports[1]["json"]["progress"]
            rate = r2["upload_rate_bps"]
            self.assertTrue(0.8 * 2 * mb <= rate <= 1.2 * 2 * mb, r2)
            self.assertGreater(r2["upload_bytes"], 0)
            self.assertLessEqual(abs(r2["upload_eta_s"] - r2["upload_bytes"] / rate), 1, r2)   # eta = need / rate
            self.assertLess(r2["upload_pct"], 100)
            self.assertGreater(r2["upload_pct"], r1["upload_pct"])
            fo = HUB.reports[1]["json"]["folders"][0]
            self.assertEqual(fo["upload"]["need_bytes"], r2["upload_bytes"])
            # the upload ends at about 40 s -> one "Upload finished" log line (the tray would show the balloon)
            self.assertTrue(c.wait_until(lambda: "Upload finished - everything is on the server" in c.rt(log_path), 50),
                            "no 'Upload finished' line")
            n = len(HUB.reports)
            self.assertTrue(self.wait_reports(n + 1, 20), "no report after the upload")
            last = HUB.reports[-1]["json"]["progress"]
            self.assertEqual((last["upload_items"], last["upload_bytes"], last["upload_pct"], last["upload_rate_bps"],
                              last["upload_eta_s"]), (0, 0, 100, 0, None))
            log = c.rt(log_path)
            self.assertEqual(log.count("Upload finished - everything is on the server"), 1, log[-3000:])
            m = re.search(r"Upload finished - everything is on the server \((\d+) files, (\d+) MB\)", log)
            self.assertTrue(m and int(m.group(1)) > 50, log[-3000:])
            self.assertEqual(self.stop_via_file(home, proc=p), 0)
            self.assertEqual(ST.posts(), [])
        finally:
            if p.poll() is None:
                p.kill()


if __name__ == "__main__":
    unittest.main(verbosity=2)
