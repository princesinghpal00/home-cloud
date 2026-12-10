"""U11: hubtool.py (and the doctor\\hubtool.py shim): refusals, formatting (progress bars), commands against a
test hub."""
from __future__ import annotations

import os
import subprocess
import time
import unittest
from pathlib import Path

import u11_support as S

import hubtool as HT
from hub.testkit import FakeST, TestHub

SHIM = S.CODE_ROOT / "doctor" / "hubtool.py"
NOBODY_PORT = 18979                       # a U11 port nothing listens on


def run_tool(args, port=None, script=S.HUBTOOL, cwd=None, extra_env=None, timeout=120):
    env = dict(os.environ)
    env.pop("HOMECLOUD_HUB_PORT", None)
    env.pop("HOMECLOUD_RUN_ID", None)
    if port is not None:
        env["HOMECLOUD_HUB_PORT"] = str(port)
    env.update(extra_env or {})
    p = subprocess.run([S.PYTHON, str(script), *args], capture_output=True, cwd=str(cwd or S.CODE_ROOT), env=env,
                       timeout=timeout, creationflags=0x08000000)
    return p.returncode, p.stdout.decode("utf-8", "replace").replace("\r\n", "\n").strip()


class HubtoolOffline(unittest.TestCase):
    """No hub needed: refusals happen before any connection."""

    def test_refuses_unknown_commands(self):
        for args in (["rm", "-rf", "C:\\"], ["exec", "Get-ChildItem"], ["shell"], ["powershell", "-c", "x"],
                     ["tailscale", "serve", "reset"], ["deploy", "x"], ["write", "a.txt"], ["Ping"], ["--port", "8770"],
                     ["agent", "home-pc", "format-c"], ["agent", "home-pc", "run", "cmd.exe"],
                     ["st", "shutdown"], ["st", "stop"], ["app", "reverse-trading", "rollback"],
                     ["app", "reverse-trading", "allow-trading"], ["logs", "secrets"], ["logs", "gateway"]):
            rc, out = run_tool(args, port=NOBODY_PORT)
            self.assertEqual((rc, out), (1, "not allowed"), args)

    def test_usage_errors(self):
        rc, out = run_tool([])
        self.assertEqual(rc, 1)
        self.assertIn("python hubtool.py agent <device>", out)
        rc, out = run_tool(["help"])
        self.assertEqual(rc, 0)
        self.assertIn("python hubtool.py say", out)
        for args, text in ((["say"], "usage: say"), (["say", "x", "--kind", "fixed"], "--kind must be"),
                           (["ask", "q?", "--choice"], "--choice needs a value"),
                           (["ask", "q?", "--color", "red"], "unknown option --color"),
                           (["logs", "deploy", "..\\x"], "usage: logs deploy"),
                           (["logs", "hub", "--lines", "99999"], "--lines must be"),
                           (["agent", "home-pc", "rescan", "a", "b"], "usage: agent"),
                           (["agent", "home-pc"], "usage: agent"), (["st", "restart", "now"], "usage: st restart"),
                           (["app", "bad id!", "status"], "bad app id"), (["ping", "extra"], "usage: ping"),
                           (["say", "x" * 4001], "at most 4000"),
                           (["ask", "q", "--choice", "a", "--choice", "b", "--choice", "c", "--choice", "d",
                             "--choice", "e", "--choice", "f"], "at most 5 choices")):
            rc, out = run_tool(args, port=NOBODY_PORT)
            self.assertEqual(rc, 1, args)
            self.assertIn(text, out, args)

    def test_port_must_be_a_hub_port(self):
        for port in ("8770", "8771", "8784", "9770", "9700", "8384", "22000"):
            rc, out = run_tool(["ping"], port=port)
            self.assertEqual(rc, 1)
            self.assertIn("is not a Home Cloud hub port", out)
        rc, out = run_tool(["ping"], port="abc")
        self.assertIn("not a port number", out)

    def test_hub_down(self):
        self.assertTrue(S.port_free(NOBODY_PORT))
        rc, out = run_tool(["status"], port=NOBODY_PORT)
        self.assertEqual(rc, 1)
        self.assertIn(f"not answering on 127.0.0.1:{NOBODY_PORT}", out)

    def test_formatting(self):
        self.assertEqual(HT.bar(0, 10), "[----------]")
        self.assertEqual(HT.bar(50, 10), "[#####-----]")
        self.assertEqual(HT.bar(99.9, 10), "[#########-]")       # never full while something is pending
        self.assertEqual(HT.bar(100, 10), "[##########]")
        self.assertEqual(HT.bar(None, 4), "[????]")
        self.assertEqual(HT.bar(250, 4), "[####]")
        self.assertEqual(HT.pct_text(72.4), " 72%")
        self.assertEqual(HT.pct_text(99.7), " 99%")
        self.assertEqual(HT.pct_text(100), "100%")
        self.assertEqual(HT.human_bytes(38_000_000), "38.0 MB")
        self.assertEqual(HT.human_bytes(512), "512 B")
        self.assertEqual(HT.human_bytes(2_500_000_000), "2.5 GB")
        self.assertEqual(HT.human_secs(15), "~15 s")
        self.assertEqual(HT.human_secs(600), "~10 min")
        self.assertEqual(HT.human_secs(3900), "~1 h 5 min")
        self.assertEqual(HT.human_secs(None), "estimating...")
        p = {"upload_items": 12, "upload_bytes": 38_000_000, "upload_pct": 72.4, "upload_eta_s": 15,
             "download_items": 0, "download_bytes": 0, "download_pct": 100.0, "download_eta_s": None}
        lines = HT.progress_lines(p, indent="")
        self.assertEqual(lines[0], "upload   [##############------]  72%  12 files, 38.0 MB left, ~15 s")
        self.assertEqual(lines[1], "download [####################] 100%  up to date")
        self.assertEqual(HT.total_line({"items": 0, "bytes": 0}),
                         ["Files left to upload (all computers): none - everything is on the server"])


class HubtoolOnline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        S.quiet()
        cls.home = S.fresh_dir("hubtool")
        cls.fake = FakeST()
        cls.fake.cfg_folders["files"] = {"id": "files", "label": "Files", "paused": False,
                                         "devices": [{"deviceID": cls.fake.my_id()}, {"deviceID": S.DEV1}]}
        cls.fake.db["files"] = {"state": "syncing", "needFiles": 3, "needBytes": 4_000_000, "pullErrors": 0,
                                "error": ""}
        cls.th = TestHub(cls.home, S.PORT_HUBTOOL, st=cls.fake, modules=["hub.agents", "hub.chat", "hub.doctor"],
                         conf={"doctor": {"check_every_s": 3600}}).start()
        S.write_devices(cls.th.ctx, {S.DEV1: "home-pc", S.DEV2: "laptop"})
        cls.th.post("/api/agent/report", S.uploading(S.DEV1))

    @classmethod
    def tearDownClass(cls):
        cls.th.stop()
        S.remove_dir(cls.home)

    def tool(self, *args, **kw):
        return run_tool(list(args), port=S.PORT_HUBTOOL, **kw)

    def test_ping_and_shim(self):
        rc, out = self.tool("ping")
        self.assertEqual(rc, 0)
        self.assertIn("pong - Home Cloud hub", out)
        self.assertIn("(TEST instance)", out)
        # the doctor\hubtool.py shim runs ..\hubtool.py with the same arguments and exit code
        rc2, out2 = self.tool("ping", script=SHIM, cwd=SHIM.parent)
        self.assertEqual((rc2, out2), (rc, out))
        rc3, out3 = self.tool("frobnicate", script=SHIM, cwd=SHIM.parent)
        self.assertEqual((rc3, out3), (1, "not allowed"))

    def test_devices_shows_upload_progress_bars(self):
        self.th.post("/api/agent/report", S.uploading(S.DEV1))
        rc, out = self.tool("devices")
        self.assertEqual(rc, 0, out)
        self.assertIn(f"home-pc [{S.DEV1[:7]}]: syncing - Uploading 12 files - 38 MB left", out)
        self.assertIn("upload   [##############------]  72%  12 files, 38.0 MB left, ~15 s", out)
        self.assertIn("download [####################] 100%  up to date", out)
        self.assertIn("files: idle, upload [#######---] 72% (12 files, 38.0 MB left), download done", out)
        self.assertIn(f"laptop [{S.DEV2[:7]}]: no report from its agent yet", out)
        self.assertIn("Files left to upload (all computers):", out)
        self.assertIn("[##############------]  72%  12 files, 38.0 MB left, ~15 s", out.split("all computers):")[1])

    def test_status(self):
        self.th.post("/api/agent/report", S.uploading(S.DEV1))          # fresh again (an earlier test waits 60 s)
        rc, out = self.tool("status")
        self.assertEqual(rc, 0, out)
        self.assertIn("Home Cloud hub", out)
        self.assertIn("Syncthing on asus: running", out)
        self.assertIn("files (Files): syncing, needs 3 files / 4.0 MB, shared with 1 computers", out)
        self.assertIn("Computers (agents):", out)
        self.assertIn(f"home-pc [{S.DEV1[:7]}]: syncing - Uploading 12 files - 38 MB left  (report ", out)
        self.assertIn("upload   [##############------]  72%", out)
        self.assertNotIn("asus not connected", out)                      # asus itself is not a "connection"
        self.assertIn("Alarms: none", out)
        self.assertIn("Chat: ", out)
        self.assertIn("Doctor: idle", out)

    def test_say_ask_resolve(self):
        chat = self.th.ctx.chat
        rc, out = self.tool("say", "Restarted sync; all good now", "--kind", "info",
                            extra_env={"HOMECLOUD_RUN_ID": "r-20261209-120000-abcd"})
        self.assertEqual((rc, out), (0, "posted to the Home Cloud chat"))
        m = chat.since(0)[-1]
        self.assertEqual((m["from"], m["kind"], m["text"]), ("claude", "info", "Restarted sync; all good now"))
        self.assertEqual(chat.get(m["id"])["run_id"], "r-20261209-120000-abcd")
        rc, out = self.tool("say", "two", "words")                         # unquoted words are joined
        self.assertEqual(chat.since(0)[-1]["text"], "two words")
        rc, out = self.tool("ask", "Delete the old copy on laptop?", "--choice", "Yes", "--choice=No")
        self.assertEqual(rc, 0, out)
        q = chat.since(0)[-1]
        self.assertEqual((q["kind"], q["choices"]), ("question", ["Yes", "No"]))
        rc, out = self.tool("resolve", "Rescanned files on home-pc.")
        self.assertEqual((rc, chat.since(0)[-1]["kind"]), (0, "fixed"))
        chat.answer(q["id"], choice="No")

    def test_logs_agent_st_app(self):
        Path(self.th.ctx.paths.syncthing_log).write_text("ok line\napikey=123456789abc\nlast line\n",
                                                         encoding="utf-8")
        rc, out = self.tool("logs", "syncthing", "--lines", "10")
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.splitlines()[1:], ["ok line", "last line"])
        self.assertIn("lines that may hold secrets removed", out.splitlines()[0])
        rc, out = self.tool("logs", "agent", "home-pc")
        self.assertEqual(rc, 0, out)
        self.assertIn("no diag result yet", out)
        t0 = time.monotonic()
        rc, out = run_tool(["agent", "laptop", "ping"], port=S.PORT_HUBTOOL, timeout=120)
        self.assertEqual(rc, 1)
        self.assertIn("no answer from the computer within 60 s", out)
        self.assertGreater(time.monotonic() - t0, 55)
        rc, out = self.tool("agent", "nobody", "ping")
        self.assertEqual(rc, 1)
        self.assertIn("unknown device", out)
        rc, out = self.tool("st", "rescan", "files")
        self.assertEqual((rc, out), (0, "rescan of files started"))
        rc, out = self.tool("st", "rescan", "nope")
        self.assertEqual(rc, 1)
        rc, out = self.tool("app", "weather-board", "status")              # U5 is not in this hub
        self.assertEqual(rc, 1)
        self.assertIn("is the deployer installed", out)


if __name__ == "__main__":
    unittest.main()
