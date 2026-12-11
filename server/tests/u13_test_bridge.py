"""U13 the bridge to the desktop app (v2 H13) and Obsidian (H19): the staged agent (-Once) against the U13 fakes.

Proves: requests in state\\cmd\\<id>.json are taken (the file goes) and answered in <id>.result.json - ping, status,
pause / resume (Syncthing REST), keep, queue, reveal; refusals for unknown, invalid, unreadable and too old requests;
strange file names are never answered and half-written ".json.tmp" files are left alone. state\\status.json has the
fields the app reads (agent state, icon, tooltip, notifications incl. the hub's messages with safe links, folders,
keep, queue, cloud). On a PC with Obsidian every vault in the cloud is kept (except one the owner freed up here).
"""
import json
import os
import time
import unittest

import u10_common as c
import u13_support as s

ST = None
HUB = None


def setUpModule():
    global ST, HUB
    ST = s.CloudFakeSt().start()
    HUB = s.CloudFakeHub().start()


def tearDownModule():
    ST.stop()
    HUB.stop()


class BridgeBase(unittest.TestCase):
    def setUp(self):
        ST.reset()
        HUB.reset()
        self.base, self.home, self.cfg, p = s.make_home("bridge")
        self.f = p["files"]
        s.write_pc_layout(self.f, "files", keep=["Taxes"])
        c.ensure_dir(os.path.join(self.f, "Taxes"))
        ST.add_folder("files", self.f)
        self.cmd_dir = c.ensure_dir(os.path.join(self.home, "state", "cmd"))

    def once(self):
        rc, out, so, se = s.run_once(self.home, self.base, {"HOMECLOUD_TEST_ONCE_WORK_S": "20"}, timeout=240)
        self.assertEqual(rc, 0, "stdout=%s stderr=%s" % (so[-3000:], se[-3000:]))
        self.assertEqual(se.strip(), "", se[-3000:])
        return out


class TestBridge(BridgeBase):
    def test_requests_and_answers(self):
        s.write_cmd(self.home, "c-ping", "ping")
        s.write_cmd(self.home, "c-pause", "pause")
        s.write_cmd(self.home, "c-resume", "resume")
        s.write_cmd(self.home, "c-keep", "keep", {"folder": "FILES", "name": "Holiday", "keep": True})
        s.write_cmd(self.home, "c-queue", "queue")
        s.write_cmd(self.home, "c-reveal", "reveal", {"folder": "files", "path": "Taxes"})
        s.write_cmd(self.home, "c-status", "status")
        s.write_cmd(self.home, "c-fly", "fly")
        s.write_cmd(self.home, "c-old", "ping", at=time.time() - 7200)
        with open(os.path.join(self.cmd_dir, "c-bad.json"), "w") as fh:
            fh.write("{not json")
        with open(os.path.join(self.cmd_dir, "c-badaction.json"), "w") as fh:
            json.dump({"id": "c-badaction", "action": "Do Things!", "args": {}, "at": time.time()}, fh)
        with open(os.path.join(self.cmd_dir, "bad name!.json"), "w") as fh:
            json.dump({"action": "ping", "at": time.time()}, fh)
        with open(os.path.join(self.cmd_dir, "c-later.json.tmp"), "w") as fh:
            fh.write("{")
        self.once()
        r = {cid: s.cmd_result(self.home, cid) for cid in ("c-ping", "c-pause", "c-resume", "c-keep", "c-queue",
                                                             "c-reveal", "c-status", "c-fly", "c-old", "c-bad", "c-badaction")}
        self.assertTrue(r["c-ping"]["ok"])
        self.assertEqual(r["c-ping"]["data"]["agent_version"], "2.0.11")
        self.assertTrue(r["c-pause"]["ok"])
        self.assertTrue(r["c-resume"]["ok"])
        self.assertEqual([x["query"] for x in ST.calls("POST", "/rest/system/pause")], [{"device": c.SERVER_ID}])
        self.assertEqual([x["query"] for x in ST.calls("POST", "/rest/system/resume")], [{"device": c.SERVER_ID}])
        self.assertTrue(r["c-keep"]["ok"], r["c-keep"])
        self.assertEqual(s.read_keep(self.f), ["Taxes", "Holiday"])
        self.assertEqual(r["c-queue"]["data"]["items"], 0)
        self.assertTrue(r["c-reveal"]["ok"])
        self.assertIn("reveal|" + os.path.join(self.f, "Taxes"), c.rt(s.env_for(self.base)["HOMECLOUD_TEST_OPEN_LOG"]))
        self.assertEqual(r["c-status"]["data"]["schema"], 1)
        self.assertFalse(r["c-fly"]["ok"])
        self.assertIn('does not know the request "fly"', r["c-fly"]["error"])
        self.assertEqual(r["c-old"]["error"], "The request is too old.")
        self.assertEqual(r["c-bad"]["error"], "The request could not be read.")
        self.assertEqual(r["c-badaction"]["error"], "That is not a valid request.")
        left = sorted(os.listdir(self.cmd_dir))
        self.assertIn("c-later.json.tmp", left)
        self.assertNotIn("bad name!.json", left)
        self.assertNotIn("bad name!.result.json", left)
        self.assertFalse([n for n in left if n.endswith(".json") and not n.endswith(".result.json")], left)
        self.assertIn("Ignored a request file with a strange name", s.agent_log(self.home))

    def test_status_file_for_the_app(self):
        HUB.notify = [{"id": "n-1", "title": "Backup done", "text": "All files are safe.", "url": "javascript:alert(1)"},
                      {"id": "n-2", "title": "Look", "text": "x", "url": "#files"}]
        self.once()
        st = c.read_json(os.path.join(self.home, "state", "status.json"))
        for k in ("schema", "at", "pid", "agent_version", "state", "text", "icon", "tooltip", "since", "paused",
                  "server_connected", "hub", "open_questions", "progress", "notifications", "folders", "keep", "queue",
                  "cloud"):
            self.assertIn(k, st)
        self.assertEqual(st["agent_version"], "2.0.11")
        self.assertEqual(st["state"], "idle")
        self.assertTrue(st["server_connected"])
        self.assertLess(abs(st["at"] - time.time()), 120)
        self.assertEqual(st["folders"]["files"], self.f)
        self.assertEqual(st["keep"], {"files": ["Taxes"]})
        self.assertEqual(st["cloud"]["layout"], {"files": "ok"})
        n = {x["id"]: x for x in st["notifications"]}
        self.assertEqual(n["n-1"]["url"], self.cfg["hub"] + "#chat")       # an unsafe link becomes the hub's chat
        self.assertEqual(n["n-2"]["url"], "#files")
        self.assertTrue(st["hub"]["online"])


class TestObsidian(BridgeBase):
    def obsidian_here(self):
        exe = os.path.join(s.profile(self.base), "AppData", "Local", "Programs", "Obsidian", "Obsidian.exe")
        c.ensure_dir(os.path.dirname(exe))
        open(exe, "wb").close()

    def test_vaults_are_kept_on_a_pc_with_obsidian(self):
        self.obsidian_here()
        c.ensure_dir(os.path.join(self.f, "Taxes", ".obsidian"))           # a local vault
        HUB.vaults = [{"folder": "files", "name": "Notes Vault", "path": "Notes Vault"},
                      {"folder": "files", "name": "Freed Vault", "path": "Freed Vault"},
                      {"folder": "apps", "name": "Not Linked", "path": "Not Linked"}]
        c.ensure_dir(os.path.join(self.home, "state"))
        c.write_json(os.path.join(self.home, "state", "cloud.json"),
                     {"schema": 1, "obsidian_skip": {"apps": [], "files": ["Freed Vault"]}})
        self.once()
        self.assertEqual(s.read_keep(self.f), ["Taxes", "Notes Vault"])
        ob = HUB.reports[-1]["cloud"]["obsidian"]
        self.assertTrue(ob["installed"])
        self.assertEqual(sorted((v["name"], v["kept"]) for v in ob["vaults"]),
                         [("Freed Vault", False), ("Notes Vault", True), ("Taxes", True)])
        self.assertIn("Obsidian is on this PC: keeping the vault Notes Vault here", s.agent_log(self.home))
        # "open in Obsidian" of a kept vault opens it with the obsidian:// link
        s.write_cmd(self.home, "ob-1", "open", {"folder": "files", "path": "Taxes", "with": "obsidian"})
        self.once()
        r = s.cmd_result(self.home, "ob-1")
        self.assertTrue(r["ok"], r)
        self.assertIn("open|obsidian://open?path=", c.rt(s.env_for(self.base)["HOMECLOUD_TEST_OPEN_LOG"]))

    def test_a_moved_vault_is_not_brought_back(self):
        # 2.0.1 (home-pc, 2026-12-10): the owner moved vaults from the Desktop into the Files folder; the old cloud
        # copies must stay cloud-only instead of downloading again next to the moved ones
        self.obsidian_here()
        c.ensure_dir(os.path.join(self.f, "Taxes", "Moved Vault", ".obsidian"))      # two levels down on this PC
        HUB.vaults = [{"folder": "files", "name": "Moved Vault", "path": "Moved Vault"},
                      {"folder": "files", "name": "Notes Vault", "path": "Notes Vault"}]
        self.once()
        keep = s.read_keep(self.f)
        self.assertIn("Notes Vault", keep)
        self.assertNotIn("Moved Vault", keep)
        self.assertIn("Obsidian: the vault Moved Vault is already on this PC", s.agent_log(self.home))
        store = c.read_json(os.path.join(self.home, "state", "cloud.json"))
        self.assertIn("Moved Vault", store["obsidian_skip"]["files"])
        ob = HUB.reports[-1]["cloud"]["obsidian"]
        self.assertIn(("Moved Vault", False), [(v["name"], v["kept"]) for v in ob["vaults"]])

    def test_no_obsidian_no_keeping(self):
        HUB.vaults = [{"folder": "files", "name": "Notes Vault", "path": "Notes Vault"}]
        self.once()
        self.assertEqual(s.read_keep(self.f), ["Taxes"])
        self.assertFalse(HUB.reports[-1]["cloud"]["obsidian"]["installed"])
        self.assertNotIn("/api/cloud/vaults", HUB.paths("GET"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
