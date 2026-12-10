"""U13 "free up space" (v2 H12.4): the staged agent (-Once; staging lets the job run) against the U13 fakes.

Proves the success path (rescan of the entry -> nothing left to send -> the hub confirms in sync for this PC's sequence
-> the keep line goes -> Syncthing has taken that -> the copy goes to the (test) Recycle Bin) from the app and from the
hub's "keep" action (the result is posted when the job has finished), and every refusal: always-kept names, a trading
app, a name outside the folder, a file in use, data still waiting to be sent, files that never go to the server (data\,
.env, .git, ...), a file the index does not have, a hub that does not confirm, a hub without the v2 route, a Recycle
Bin that fails (the entry is kept again) and a Recycle Bin that is switched off or too small (Windows would delete for
good). Nothing is ever removed when refused.
"""
import ctypes
import os
import unittest

import u10_common as c
import u13_support as s

ST = None
HUB = None
FAST = {"HOMECLOUD_TEST_ONCE_WORK_S": "40", "HOMECLOUD_TEST_FREE_WAIT_S": "6", "HOMECLOUD_TEST_FREE_VERIFY_S": "6"}


def setUpModule():
    global ST, HUB
    ST = s.CloudFakeSt().start()
    HUB = s.CloudFakeHub().start()


def tearDownModule():
    ST.stop()
    HUB.stop()


def lock_file(path):
    """opens a file with no sharing (like a program that has it open); returns the handle"""
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.restype = ctypes.c_void_p
    h = k.CreateFileW(path, 0x80000000, 0, None, 3, 0x80, None)
    if h in (None, ctypes.c_void_p(-1).value):
        raise OSError("CreateFileW failed %d" % ctypes.get_last_error())
    return h


def unlock_file(h):
    ctypes.WinDLL("kernel32").CloseHandle(ctypes.c_void_p(h))


class FreeBase(unittest.TestCase):
    def setUp(self):
        ST.reset()
        HUB.reset()
        self.base, self.home, self.cfg, p = s.make_home("free")
        self.f = p["files"]
        s.write_pc_layout(self.f, "files", keep=["Old Photos", "Taxes", ".server"])
        for d in ("Old Photos", "Taxes"):
            c.ensure_dir(os.path.join(self.f, d))
        with open(os.path.join(self.f, "Old Photos", "beach.jpg"), "wb") as fh:
            fh.write(b"J" * 5000)
        with open(os.path.join(self.f, ".server"), "w") as fh:
            fh.write("pc\n")
        ST.add_folder("files", self.f)
        self.recycle = s.env_for(self.base)["HOMECLOUD_TEST_RECYCLE"]

    def once(self, extra=None):
        env = dict(FAST)
        env.update(extra or {})
        rc, out, so, se = s.run_once(self.home, self.base, env, timeout=240)
        self.assertEqual(rc, 0, "stdout=%s stderr=%s" % (so[-3000:], se[-3000:]))
        self.assertEqual(se.strip(), "", se[-3000:])
        return out

    def free_cmd(self, cid, name, extra=None):
        s.write_cmd(self.home, cid, "free", {"folder": "files", "name": name})
        self.once(extra)
        r = s.cmd_result(self.home, cid)
        self.assertIsNotNone(r, "no answer to %s; log:\n%s" % (cid, s.agent_log(self.home)[-3000:]))
        return r

    def assert_untouched(self, name="Old Photos"):
        self.assertTrue(os.path.isdir(os.path.join(self.f, name)))
        self.assertIn(name, s.read_keep(self.f))
        self.assertFalse(os.path.exists(self.recycle) and os.listdir(self.recycle), "something went to the Recycle Bin")


class TestFreeUpSuccess(FreeBase):
    def test_free_from_the_app_moves_the_copy_to_the_recycle_bin(self):
        r = self.free_cmd("free-1", "Old Photos")
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["data"]["result"], "done")
        self.assertIn("Recycle Bin", r["data"]["text"])
        self.assertFalse(os.path.exists(os.path.join(self.f, "Old Photos")))
        binned = os.listdir(self.recycle)
        self.assertEqual(len(binned), 1)
        self.assertTrue(binned[0].endswith(" Old Photos"))
        self.assertEqual(c.rb(os.path.join(self.recycle, binned[0], "beach.jpg")), b"J" * 5000)
        self.assertEqual(s.read_keep(self.f), ["Taxes", ".server"])
        # the order of the safety steps: rescan of the entry, then the hub's word for this PC's sequence
        self.assertIn({"folder": "files", "sub": "Old Photos"}, [r["query"] for r in ST.calls("POST", "/rest/db/scan")])
        q = HUB.insync_queries[-1]
        self.assertEqual((q["folder"], q["path"], q["device"], q["sequence"]), ("files", "Old Photos", c.OWN_ID, "7"))
        self.assertTrue(ST.calls("GET", "/rest/db/file"))
        # the progress file is gone once the answer is there; the report shows the finished job
        self.assertFalse(os.path.exists(os.path.join(self.home, "state", "cmd", "free-1.progress.json")))
        jobs = HUB.reports[-1]["cloud"]["jobs"]
        self.assertEqual([(j["name"], j["phase"], j["by"]) for j in jobs], [("Old Photos", "done", "app")])
        # auto-keep does not bring the freed name back
        self.once()
        self.assertEqual(s.read_keep(self.f), ["Taxes", ".server"])

    def test_hub_keep_false_posts_the_result_when_the_job_is_done(self):
        HUB.actions = [{"id": "a-free-1", "action": "keep", "args": {"folder": "files", "name": "Old Photos", "keep": False}}]
        self.once()
        res = [r for r in HUB.results if r["id"] == "a-free-1"]
        self.assertEqual(len(res), 1, HUB.results)
        self.assertTrue(res[0]["ok"])
        self.assertIn("Recycle Bin", res[0]["output"])
        self.assertFalse(os.path.exists(os.path.join(self.f, "Old Photos")))
        log = s.agent_log(self.home)
        self.assertIn("'keep': started; the result follows when it is done", log)

    def test_cloud_only_entry_just_loses_its_line(self):
        s.write_cmd(self.home, "free-2", "free", {"folder": "files", "name": "Gone Already"})
        with open(os.path.join(self.f, ".stkeep"), "ab") as fh:
            fh.write(b"!/Gone Already\n")
        self.once()
        r = s.cmd_result(self.home, "free-2")
        self.assertTrue(r["ok"], r)
        self.assertNotIn("Gone Already", s.read_keep(self.f))
        self.assertEqual(HUB.insync_queries, [])          # nothing on this PC could be lost: no question needed


class TestFreeUpRefused(FreeBase):
    def test_refused_at_once(self):
        cases = [(".server", "always kept"), ("..\\Taxes", "not a name at the top"), ("Taxes/sub", "not a name at the top")]
        for i, (name, why) in enumerate(cases):
            r = self.free_cmd("ref-%d" % i, name)
            self.assertFalse(r["ok"], r)
            self.assertIn(why, r["error"])
        self.assertTrue(os.path.exists(os.path.join(self.f, ".server")))
        self.assertEqual(HUB.insync_queries, [])
        self.assert_untouched("Taxes")

    def test_file_in_use_is_refused(self):
        h = lock_file(os.path.join(self.f, "Old Photos", "beach.jpg"))
        try:
            r = self.free_cmd("busy-1", "Old Photos")
        finally:
            unlock_file(h)
        self.assertFalse(r["ok"], r)
        self.assertIn("is in use (beach.jpg is open)", r["error"])
        self.assert_untouched()

    def test_still_uploading_is_refused_after_the_wait(self):
        ST.need["files"] = {"needItems": 2, "needBytes": 500}
        ST.remoteneed["files"] = ["Taxes/2024.pdf", "Old Photos/new.jpg"]
        r = self.free_cmd("unsent-1", "Old Photos")
        self.assertFalse(r["ok"], r)
        self.assertIn("not fully on the server yet", r["error"])
        self.assertIn("Nothing was removed", r["error"])
        self.assertEqual(HUB.insync_queries, [])
        self.assert_untouched()

    def test_other_entries_waiting_do_not_block(self):
        ST.need["files"] = {"needItems": 1, "needBytes": 500}
        ST.remoteneed["files"] = ["Taxes/2024.pdf", "Old Photos2/x.jpg"]
        r = self.free_cmd("other-1", "Old Photos")
        self.assertTrue(r["ok"], r)

    def test_hub_says_not_in_sync(self):
        HUB.insync = {"in_sync": False, "reason": "the server has an older version", "checked": True}
        r = self.free_cmd("nosync-1", "Old Photos")
        self.assertFalse(r["ok"], r)
        self.assertIn("Nothing was removed", r["error"])
        self.assertTrue(HUB.insync_queries)
        self.assert_untouched()

    def test_hub_without_v2_refuses(self):
        HUB.insync_status = 404
        r = self.free_cmd("v1hub-1", "Old Photos")
        self.assertFalse(r["ok"], r)
        self.assertIn("needs the v2 update", r["error"])
        self.assert_untouched()

    def test_files_that_never_go_to_the_server_block_free_up(self):
        """data safety: data\\, .env, keys, .git, logs ... never reach the server, so an entry that holds one is never
        freed up (its only copy is on this PC); Windows leftovers (desktop.ini) do not count"""
        for rel, data in (("Old Photos/data/account.json", b'{"FAKE": 1}'), ("Old Photos/desktop.ini", b"[x]")):
            p = os.path.join(self.f, *rel.split("/"))
            c.ensure_dir(os.path.dirname(p))
            with open(p, "wb") as fh:
                fh.write(data)
        r = self.free_cmd("never-1", "Old Photos")
        self.assertFalse(r["ok"], r)
        self.assertIn("never sent to the server (for example Old Photos/data/account.json)", r["error"])
        self.assertIn("Nothing was removed", r["error"])
        self.assertEqual(HUB.insync_queries, [])
        self.assert_untouched()
        self.assertEqual(c.rb(os.path.join(self.f, "Old Photos", "data", "account.json")), b'{"FAKE": 1}')
        # without the never-synced file, the Windows leftover alone does not stop it
        os.remove(os.path.join(self.f, "Old Photos", "data", "account.json"))
        r = self.free_cmd("never-2", "Old Photos")
        self.assertTrue(r["ok"], r)
        binned = os.listdir(self.recycle)
        self.assertTrue(os.path.exists(os.path.join(self.recycle, binned[0], "desktop.ini")))

    def test_a_file_missing_from_the_index_or_no_index_answer_blocks_free_up(self):
        ST.browse_hide = {"old photos/beach.jpg"}
        r = self.free_cmd("idx-1", "Old Photos")
        self.assertFalse(r["ok"], r)
        self.assertIn("for example Old Photos/beach.jpg", r["error"])
        self.assert_untouched()
        ST.browse_hide = set()
        ST.browse_status = 500
        r = self.free_cmd("idx-2", "Old Photos")
        self.assertFalse(r["ok"], r)
        self.assertIn("could not check every file in Old Photos", r["error"])
        self.assert_untouched()

    def test_recycle_bin_failure_keeps_the_entry_again(self):
        r = self.free_cmd("bin-1", "Old Photos", {"HOMECLOUD_TEST_RECYCLE": ""})
        self.assertFalse(r["ok"], r)
        self.assertIn("It stays on this PC and is kept again", r["error"])
        self.assertTrue(os.path.isdir(os.path.join(self.f, "Old Photos")))
        self.assertIn("Old Photos", s.read_keep(self.f))

    def test_recycle_bin_switched_off_or_too_small_is_refused(self):
        """review 2026-12-10: Windows deletes for good, without asking, when the Recycle Bin is off for the drive or
        the item is larger than the bin; free up space must refuse then (nothing removed, nothing asked of the hub)"""
        r = self.free_cmd("rboff-1", "Old Photos", {"HOMECLOUD_TEST_RECYCLE_SETTINGS": '{"off": true}'})
        self.assertFalse(r["ok"], r)
        self.assertIn("cannot go to the Recycle Bin: the Recycle Bin is switched off", r["error"])
        self.assertIn("Nothing was removed", r["error"])
        self.assertEqual(HUB.insync_queries, [])
        self.assert_untouched()
        # 5000 bytes against a bin of about 1 KB (90 % of it is the limit)
        r = self.free_cmd("rbsmall-1", "Old Photos", {"HOMECLOUD_TEST_RECYCLE_SETTINGS": '{"max_mb": 0.001}'})
        self.assertFalse(r["ok"], r)
        self.assertIn("is too big for the Recycle Bin", r["error"])
        self.assertIn("Nothing was removed", r["error"])
        self.assertEqual(HUB.insync_queries, [])
        self.assert_untouched()
        # a bin that is large enough lets it go
        r = self.free_cmd("rbbig-1", "Old Photos", {"HOMECLOUD_TEST_RECYCLE_SETTINGS": '{"max_mb": 50}'})
        self.assertTrue(r["ok"], r)
        self.assertFalse(os.path.exists(os.path.join(self.f, "Old Photos")))

    def test_recycle_rules_and_the_live_settings_reader(self):
        """Get-HcRecycleRefusal (the check right before the move uses it too) and the live reader of the Recycle Bin
        settings (registry and volume info, read only): it answers for this PC's drive and refuses a network path"""
        body = (
            "$out['plain'] = Get-HcRecycleRefusal -Path '%(p)s' -Name 'A' -Bytes 100\n"
            "$env:HOMECLOUD_TEST_RECYCLE_SETTINGS = '{\"max_mb\": 1}'\n"
            "$out['small_ok'] = Get-HcRecycleRefusal -Path '%(p)s' -Name 'A' -Bytes 900000\n"
            "$out['small_no'] = Get-HcRecycleRefusal -Path '%(p)s' -Name 'A' -Bytes 1000000\n"
            "$env:HOMECLOUD_TEST_RECYCLE_SETTINGS = '{\"max_mb\": 0}'\n"
            "$out['zero'] = Get-HcRecycleRefusal -Path '%(p)s' -Name 'A' -Bytes 1\n"
            "$env:HOMECLOUD_TEST_RECYCLE_SETTINGS = ''\n"
            "$env:HUB_STAGING = '0'\n"
            "try {\n"
            "  $i = Get-HcRecycleInfo '%(p)s'\n"
            "  $out['live'] = [ordered]@{ known = [bool]$i.known; off = [bool]$i.off; max = [int64]$i.max_bytes; why = [string]$i.why }\n"
            "  $u = Get-HcRecycleInfo '\\\\nas\\share\\x'\n"
            "  $out['unc'] = [ordered]@{ off = [bool]$u.off; why = [string]$u.why }\n"
            "} finally { $env:HUB_STAGING = '1' }\n") % {"p": self.f.replace("'", "''")}
        rc, out, so, se = s.run_lib(self.home, self.base, body)
        self.assertEqual(rc, 0, so[-2000:] + se[-2000:])
        self.assertEqual(out["plain"], "")
        self.assertEqual(out["small_ok"], "")
        self.assertIn("is too big for the Recycle Bin", out["small_no"])
        self.assertIn("is too big for the Recycle Bin", out["zero"])
        self.assertIn(out["live"]["off"], (True, False))
        self.assertIsInstance(out["live"]["max"], int)
        self.assertTrue(out["unc"]["off"])
        self.assertIn("network drive", out["unc"]["why"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
