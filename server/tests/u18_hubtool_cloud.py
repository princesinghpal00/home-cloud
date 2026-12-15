"""Integration tests for the v2 hubtool commands that let the owner's Claude (hub\\assistant.py) work the cloud drive
when the owner asks in plain words: cloud list / pcs / vaults / deleted / keep / free / restore and pc pause|resume.

hubtool.py runs as a real subprocess (as Claude runs it) against an in-process test hub on 127.0.0.1:19444 with the
real hub.agents, hub.pairing, hub.clouddrive and hub.simpleui modules and a fake Syncthing. No trading app, no real
Syncthing, no real PC is involved. The commands that change something (keep, free, restore, pause, resume) must work
only for the owner's Claude (HOMECLOUD_ASSISTANT_SESSION) and never for the automatic doctor (HOMECLOUD_RUN_ID).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.parse
from pathlib import Path

HERE = Path(__file__).resolve().parent
CODE_ROOT = HERE.parent
sys.path.insert(0, str(CODE_ROOT))

import hubtool as HT                         # noqa: E402
from hub import testkit                      # noqa: E402
from hub.st import STError                   # noqa: E402

PORT_HUB = 19444
PORT_NOBODY = 19446                          # nothing listens here
ASUS = "AAAAAAA-BBBBBBB-CCCCCCC-DDDDDDD-EEEEEEE-FFFFFFF-GGGGGGG-HHHHHHH"
LAPTOP = "MFZWI3D-BONSGYC-YLTMRWG-C43ENR5-QXGZDMM-FZWI3DP-BONSGYC-YLTMRWA"
HOMEPC = "NBSWY3D-PEB2GQ3-JNZXK4T-CMFZWI3-DPMFZWI-3DPEB2G-Q3JNZXK-4TCMFZA"
SESSION = {"HOMECLOUD_ASSISTANT_SESSION": "s-u18-test"}
DOCTOR = {"HOMECLOUD_RUN_ID": "r-20261210-120000-abcd"}
TEMPLATE = CODE_ROOT / "templates" / "assistant-CLAUDE.md"


def run_tool(args, port=PORT_HUB, extra_env=None, timeout=120):
    env = dict(os.environ)
    for k in ("HOMECLOUD_HUB_PORT", "HOMECLOUD_RUN_ID", "HOMECLOUD_ASSISTANT_SESSION"):
        env.pop(k, None)
    if port is not None:
        env["HOMECLOUD_HUB_PORT"] = str(port)
    env.update(extra_env or {})
    p = subprocess.run([sys.executable, str(CODE_ROOT / "hubtool.py"), *args], capture_output=True,
                       cwd=str(CODE_ROOT), env=env, timeout=timeout, creationflags=0x08000000)
    return p.returncode, p.stdout.decode("utf-8", "replace").replace("\r\n", "\n").strip()


class PauseST(testkit.FakeST):
    """FakeST plus /rest/config/devices/<id> (what POST /api/simple/pause changes)."""

    def __init__(self):
        super().__init__(my_id=ASUS)
        self.dev_paused = {LAPTOP: False, HOMEPC: False}
        self.patches = []

    def get(self, path, params=None, timeout=None):
        self._rec("get", path, params)
        pre = "/rest/config/devices/"
        if path.startswith(pre):
            dev = urllib.parse.unquote(path[len(pre):])
            if dev in self.dev_paused:
                return {"deviceID": dev, "paused": self.dev_paused[dev]}
        raise STError(404, f"no {path}")

    def patch(self, path, body=None, timeout=None):
        self._rec("patch", path, body)
        self.patches.append((path, body))
        pre = "/rest/config/devices/"
        dev = urllib.parse.unquote(path[len(pre):]) if path.startswith(pre) else ""
        if dev not in self.dev_paused:
            raise STError(404, "no such device")
        self.dev_paused[dev] = bool((body or {}).get("paused"))
        return {}


class FakeViews:
    def overview(self):
        return {"name": "asus", "needs_you": [], "devices": [
            {"device_id": ASUS, "is_server": True},
            {"device_id": LAPTOP, "is_server": False, "computer": "LAPTOP", "online": True, "progress": {}},
            {"device_id": HOMEPC, "is_server": False, "computer": "HOME-PC", "online": False, "progress": {}}]}


# ---- no hub needed -----------------------------------------------------------------------------------------------

class Offline(unittest.TestCase):
    def test_changes_only_for_the_owners_claude(self):
        # 2026-12-15: any Claude the owner talks to may (no session needed); unattended runs may not
        for args in (["cloud", "keep", "laptop", "files", "Docs"], ["cloud", "free", "laptop", "files", "Docs"],
                     ["cloud", "restore", "files", "Docs/a.txt"], ["pc", "laptop", "pause"],
                     ["pc", "laptop", "resume"]):
            with self.subTest(args=args):
                rc, out = run_tool(args, port=PORT_NOBODY)
                self.assertEqual(rc, 1)
                self.assertIn("not answering", out)                 # got past the check, to the (absent) hub
                rc, out = run_tool(args, port=PORT_NOBODY, extra_env={"HOMECLOUD_UPGRADE": "1"})
                self.assertEqual(rc, 1)
                self.assertIn("not allowed for the upgrade check", out)
                rc, out = run_tool(args, port=PORT_NOBODY, extra_env=DOCTOR)
                self.assertEqual(rc, 1)
                self.assertIn("not allowed for the automatic doctor", out)
                rc, out = run_tool(args, port=PORT_NOBODY, extra_env=dict(SESSION, **DOCTOR))
                self.assertIn("not allowed for the automatic doctor", out)

    def test_usage_and_refusals(self):
        cases = ((["cloud"], "usage: cloud"), (["cloud", "list"], "usage: cloud list"),
                 (["cloud", "list", "rt"], "must be files or apps"),
                 (["cloud", "list", "files", "../x"], "bad cloud path"),
                 (["cloud", "list", "files", "a/./b"], "bad cloud path"),
                 (["cloud", "list", "files", "C:/Windows"], "bad cloud path"),
                 (["cloud", "pcs", "--pc", "x"], "--pc goes with cloud list only"),
                 (["cloud", "keep", "laptop", "files"], "usage: cloud keep"),
                 (["cloud", "deleted"], "usage: cloud deleted"), (["cloud", "vaults", "x"], "usage: cloud vaults"),
                 (["cloud", "restore", "files"], "usage: cloud restore"), (["pc", "laptop"], "usage: pc"),
                 (["cloud", "list", "files", "--color", "red"], "unknown option --color"))
        for args, text in cases:
            with self.subTest(args=args):
                rc, out = run_tool(args, port=PORT_NOBODY, extra_env=SESSION)
                self.assertEqual(rc, 1, out)
                self.assertIn(text, out)
        for args in (["cloud", "delete", "files", "x"], ["cloud", "rename", "files", "a", "b"],
                     ["cloud", "upload", "files", "x"], ["cloud", "mkdir", "files", "x"], ["pc", "laptop", "wipe"]):
            with self.subTest(args=args):
                self.assertEqual(run_tool(args, port=PORT_NOBODY, extra_env=SESSION), (1, "not allowed"))
        for name in ("a/b", "..", "a\\b", "x:y"):
            with self.subTest(name=name):
                rc, out = run_tool(["cloud", "keep", "laptop", "files", name], port=PORT_NOBODY, extra_env=SESSION)
                self.assertEqual(rc, 1)
                self.assertIn("ONE top-level name", out)

    def test_ports(self):
        self.assertIn(PORT_HUB, HT.ALLOWED_PORTS)
        for port in (8770, 8771, 8784, 8791, 9770, 8384, 22000, 19500, 20000):
            self.assertNotIn(port, HT.ALLOWED_PORTS)

    def test_help_and_the_template_agree(self):
        rc, out = run_tool(["help"], port=None)
        self.assertEqual(rc, 0)
        md = TEMPLATE.read_text(encoding="utf-8")
        for sub in ("cloud list", "cloud pcs", "cloud vaults", "cloud deleted", "cloud keep", "cloud free",
                    "cloud restore", "pc <computer> pause|resume"):
            self.assertIn("python hubtool.py " + sub, out)
            self.assertIn("python hubtool.py " + sub, md)
        for words in ("Free up space", "Recently deleted", "Pause the upload", "Put X on my PC",
                      "What is in my cloud"):
            self.assertIn(words, md)
        self.assertIn("Never `data\\` folders", md)


# ---- against a test hub ------------------------------------------------------------------------------------------

class Online(unittest.TestCase):
    MODULES = ["hub.agents", "hub.pairing", "hub.clouddrive", "hub.simpleui"]

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="u18c-"))
        cls.home = cls.tmp / "home"
        cls.st = PauseST()
        cls.th = testkit.TestHub(cls.home, PORT_HUB, st=cls.st, modules=cls.MODULES)
        ctx = cls.th.ctx
        cls.files, cls.apps = Path(ctx.paths.files_ws), Path(ctx.paths.apps_ws)
        for d in (cls.files, cls.apps):
            d.mkdir(parents=True, exist_ok=True)
            (d / ".stfolder").mkdir(exist_ok=True)
            (d / ".stignore").write_text("// x\n", encoding="utf-8")
        for rel in ("Docs/a.txt", "Docs/sub/b.txt", "Notes/.obsidian/app.json", "Notes/n.md", "Movies/m.mkv",
                    "Trash me/t.txt", "data/secret.txt"):
            p = cls.files / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"x" * 10)
        (cls.apps / "myapp").mkdir(parents=True, exist_ok=True)
        (cls.apps / "myapp" / "main.py").write_bytes(b"print(1)\n")
        devs = {
            LAPTOP: {"name": "laptop", "computer": "LAPTOP", "device_id": LAPTOP, "seed": False,
                     "paired_at": 1765000000,
                     "folders": {"files": "C:\\Users\\x\\Home Cloud", "apps": None, "rt": None, "extra": {}},
                     "keep": {"files": ["Docs"], "at": 1, "source": "agent"}},
            HOMEPC: {"name": "home-pc", "computer": "HOME-PC", "device_id": HOMEPC, "seed": False,
                     "paired_at": 1765000000,
                     "folders": {"files": "C:\\Users\\y\\Home Cloud", "apps": "C:\\Apps", "rt": None, "extra": {}},
                     "keep": {"files": ["Docs", "Notes"], "apps": ["myapp"], "at": 1, "source": "agent"}}}
        p = Path(ctx.paths.devices_json)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"schema": 1, "devices": devs}), encoding="utf-8")
        cls.th.start()
        cls.ctx = cls.th.ctx
        cls.ctx.views = FakeViews()

    @classmethod
    def tearDownClass(cls):
        cls.th.stop()
        import shutil
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def requests(self, dev):
        return [r for r in (self.ctx.pairing.keep_requests(dev) or []) if isinstance(r, dict)]

    # -- looking (allowed for the doctor too) --
    def test_list(self):
        for env in (SESSION, DOCTOR):
            rc, out = run_tool(["cloud", "list", "files"], extra_env=env)
            self.assertEqual(rc, 0, out)
            lines = {ln.split("  (")[0]: ln for ln in out.splitlines()[1:]}
            self.assertIn("kept on home-pc, laptop", lines["Docs"])
            self.assertIn("in the cloud only", lines["Movies"])
            self.assertIn("Obsidian vault", lines["Notes"])
            self.assertNotIn("data", lines)                                    # never shown
        rc, out = run_tool(["cloud", "list", "files", "--pc", "laptop"], extra_env=SESSION)
        self.assertEqual(rc, 0, out)
        lines = {ln.split("  (")[0]: ln for ln in out.splitlines()[1:]}
        self.assertIn("; on laptop", lines["Docs"])
        self.assertIn("NOT on laptop", lines["Notes"])
        rc, out = run_tool(["cloud", "list", "files", "Docs"], extra_env=SESSION)
        self.assertEqual(rc, 0, out)
        self.assertIn("--- Files/Docs: 2 entries", out)
        self.assertIn("sub  (folder", out)
        for args in (["cloud", "list", "files", "data"], ["cloud", "list", "files", "Nope"],
                     ["cloud", "list", "files", "--pc", "nobody"]):
            with self.subTest(args=args):
                rc, out = run_tool(args, extra_env=SESSION)
                self.assertEqual(rc, 1, out)

    def test_pcs_and_vaults(self):
        rc, out = run_tool(["cloud", "pcs"], extra_env=DOCTOR)
        self.assertEqual(rc, 0, out)
        self.assertIn("home-pc (NBSWY3D)", out)
        self.assertIn("Files: keeps 2: Docs, Notes", out)
        self.assertIn("Apps: keeps 1: myapp", out)
        rc, out = run_tool(["cloud", "pcs", "laptop"], extra_env=DOCTOR)
        self.assertEqual(rc, 0, out)
        self.assertNotIn("home-pc", out)
        rc, out = run_tool(["cloud", "vaults"], extra_env=SESSION)
        self.assertEqual(rc, 0, out)
        self.assertIn("Notes: Files/Notes", out)

    # -- changing (the owner's Claude only) --
    def test_keep_and_free(self):
        before = len(self.requests(LAPTOP))
        rc, out = run_tool(["cloud", "keep", "laptop", "files", "Notes"], extra_env=DOCTOR)
        self.assertEqual(rc, 1)
        rc, out = run_tool(["cloud", "keep", "laptop", "files", "Notes"], extra_env={"HOMECLOUD_UPGRADE": "1"})
        self.assertEqual(rc, 1)
        self.assertEqual(len(self.requests(LAPTOP)), before)                   # nothing was asked
        rc, out = run_tool(["cloud", "keep", "laptop", "files", "Notes"], extra_env=SESSION)
        self.assertEqual(rc, 0, out)
        self.assertIn("Asked laptop to keep Notes", out)
        rid = re.search(r"request (r-[0-9a-f]{12})", out).group(1)
        req = [r for r in self.requests(LAPTOP) if r["id"] == rid][0]
        self.assertEqual((req["folder"], req["name"], req["keep"], req["state"]), ("files", "Notes", True, "queued"))
        act = self.ctx.agents.action(req["action_id"])
        self.assertEqual((act["action"], act["args"]["name"], act["args"]["keep"]), ("keep", "Notes", True))
        rc, out = run_tool(["cloud", "free", "LAPTOP", "files", "Docs"], extra_env=SESSION)
        self.assertEqual(rc, 0, out)
        self.assertIn("free up the space of Docs", out)
        req = [r for r in self.requests(LAPTOP) if r["name"] == "Docs"][-1]
        self.assertFalse(req["keep"])
        rc, out = run_tool(["cloud", "pcs", "laptop"], extra_env=SESSION)
        self.assertIn(f"request {rid}: keep files/Notes -> queued", out)
        # what the hub refuses comes back as a plain failure
        for args, text in ((["cloud", "keep", "laptop", "files", "data"], "refused by the hub"),
                           (["cloud", "keep", "laptop", "apps", "myapp"], "does not link the"),
                           (["cloud", "keep", "nobody", "files", "Docs"], "unknown computer"),
                           (["cloud", "keep", "laptop", "files", "Nothing here"], "nothing called")):
            with self.subTest(args=args):
                rc, out = run_tool(args, extra_env=SESSION)
                self.assertEqual(rc, 1, out)
                self.assertIn(text, out)

    def test_deleted_and_restore(self):
        p = self.files / "Trash me" / "t.txt"
        s, r = self.th.post("/api/cloud/delete", {"folder": "files", "path": "Trash me/t.txt"})
        self.assertEqual(s, 200, r)
        self.assertFalse(p.exists())
        rc, out = run_tool(["cloud", "deleted", "files", "Trash me"], extra_env=DOCTOR)
        self.assertEqual(rc, 0, out)
        self.assertIn("Trash me/t.txt  (10 B, deleted", out)
        vid = re.search(r"id: (.+)$", out, re.M).group(1).strip()
        rc, out = run_tool(["cloud", "restore", "files", vid], extra_env=DOCTOR)
        self.assertEqual(rc, 1)
        self.assertFalse(p.exists())
        rc, out = run_tool(["cloud", "restore", "files", vid], extra_env=SESSION)
        self.assertEqual(rc, 0, out)
        self.assertIn("restored 1 file(s) in Files", out)
        self.assertIn("Trash me/t.txt", out)
        self.assertEqual(p.read_bytes(), b"x" * 10)
        rc, out = run_tool(["cloud", "restore", "files", vid], extra_env=SESSION)
        self.assertEqual(rc, 1)
        self.assertIn("not in Recently deleted", out)
        rc, out = run_tool(["cloud", "deleted", "apps"], extra_env=SESSION)
        self.assertEqual(rc, 0, out)
        self.assertIn("Nothing was deleted or replaced in Apps", out)

    def test_pause_and_resume(self):
        n = len(self.st.patches)
        for env in ({"HOMECLOUD_UPGRADE": "1"}, DOCTOR):
            rc, out = run_tool(["pc", "laptop", "pause"], extra_env=env)
            self.assertEqual(rc, 1)
        self.assertEqual(len(self.st.patches), n)                             # nothing changed
        rc, out = run_tool(["pc", "laptop", "pause"], extra_env=SESSION)
        self.assertEqual(rc, 0, out)
        self.assertIn("Paused uploading between LAPTOP and the server", out)
        self.assertTrue(self.st.dev_paused[LAPTOP])
        self.assertEqual(self.st.patches[-1][1], {"paused": True})
        rc, out = run_tool(["pc", "home-pc", "pause"], extra_env=SESSION)    # by Home Cloud name
        self.assertEqual(rc, 0, out)
        self.assertTrue(self.st.dev_paused[HOMEPC])
        rc, out = run_tool(["pc", "MFZWI3D", "resume"], extra_env=SESSION)    # by short device id
        self.assertEqual(rc, 0, out)
        self.assertIn("Resumed: LAPTOP", out)
        self.assertFalse(self.st.dev_paused[LAPTOP])
        run_tool(["pc", "home-pc", "resume"], extra_env=SESSION)
        self.assertFalse(self.st.dev_paused[HOMEPC])
        rc, out = run_tool(["pc", "nobody", "pause"], extra_env=SESSION)
        self.assertEqual(rc, 1)
        self.assertIn("no joined computer called nobody", out)

    def test_nothing_touched_the_code_folder(self):
        self.assertFalse((CODE_ROOT / "state").exists())


if __name__ == "__main__":
    unittest.main()
