"""U13 cache + resumable upload queue + ranged downloads (v2 H12.7 / H12.8): the staged agent (-Once) against the U13
fakes, driven through the desktop-app bridge (state\\cmd\\<id>.json).

Proves: files the app uploads into a cloud-only place are usable at once (cache) and go up in <= 4 MiB pieces; a broken
network leaves the queue in state\\queue.json and the next run of the agent goes on from the piece the hub has (no new
upload, no piece sent twice); "verifying" (202) is waited for; uploads into a kept place are plain copies (Syncthing
sends them) with "name (2)" instead of overwriting. A cloud-only file opens after a ranged download (<= 8 MiB pieces,
sha256-checked) that resumes after a restart; an edited cached file goes up with base = the version it came from;
programs and scripts are never started.
"""
import hashlib
import os
import time
import unittest

import u10_common as c
import u13_support as s
from u13_test_free import lock_file, unlock_file

ST = None
HUB = None
MIB = s.MIB


def setUpModule():
    global ST, HUB
    ST = s.CloudFakeSt().start()
    HUB = s.CloudFakeHub().start()


def tearDownModule():
    ST.stop()
    HUB.stop()


class CloudBase(unittest.TestCase):
    def setUp(self):
        ST.reset()
        HUB.reset()
        self.base, self.home, self.cfg, p = s.make_home("cloud")
        self.f = p["files"]
        s.write_pc_layout(self.f, "files", keep=["Taxes"])
        c.ensure_dir(os.path.join(self.f, "Taxes"))
        with open(os.path.join(self.f, "Taxes", "report.pdf"), "wb") as fh:
            fh.write(b"%PDF-old")
        ST.add_folder("files", self.f)
        self.open_log = s.env_for(self.base)["HOMECLOUD_TEST_OPEN_LOG"]

    def once(self, work_s="30"):
        rc, out, so, se = s.run_once(self.home, self.base, {"HOMECLOUD_TEST_ONCE_WORK_S": work_s}, timeout=240)
        self.assertEqual(rc, 0, "stdout=%s stderr=%s" % (so[-3000:], se[-3000:]))
        self.assertEqual(se.strip(), "", se[-3000:])
        return out

    def queue(self):
        p = os.path.join(self.home, "state", "queue.json")
        return c.read_json(p)["items"] if os.path.exists(p) else []

    def wait_for_retry(self, at_least=5.5):
        """waits until a failed upload may be tried again (its back-off grows with every failed attempt)"""
        due = max([float(q.get("next_at") or 0) for q in self.queue()] + [0.0])
        time.sleep(min(max(at_least, due - time.time() + 0.5), 90))

    def opened(self):
        return c.rt(self.open_log).splitlines() if os.path.exists(self.open_log) else []


class TestUploadQueue(CloudBase):
    def test_upload_resumes_after_a_broken_network_and_a_restart(self):
        data = os.urandom(10 * MIB + 12345)
        src = os.path.join(self.base, "From USB", "big video.mp4")
        c.ensure_dir(os.path.dirname(src))
        with open(src, "wb") as fh:
            fh.write(data)
        s.write_cmd(self.home, "up-1", "upload", {"folder": "files", "path": "Archive 2020", "files": [src]})
        HUB.chunk_fail_after = 1                     # the first 4 MiB arrive, then the network breaks
        self.once()
        r = s.cmd_result(self.home, "up-1")
        self.assertTrue(r["ok"], r)
        self.assertEqual((r["data"]["mode"], r["data"]["copied"], r["data"]["queued"]), ("cache", 1, 1))
        cached = os.path.join(self.home, "cache", "files", "Archive 2020", "big video.mp4")
        self.assertEqual(c.rb(cached), data)                              # usable on this PC at once
        self.assertFalse(os.path.exists(os.path.join(self.f, "Archive 2020")))   # not in the synced folder
        q = self.queue()
        self.assertEqual(len(q), 1)
        self.assertEqual((q[0]["folder"], q[0]["path"], q[0]["offset"], q[0]["size"]), ("files", "Archive 2020/big video.mp4", 4 * MIB, len(data)))
        self.assertTrue(q[0]["upload_id"])
        self.assertIn("the server is busy", q[0]["error"])
        rep = HUB.reports[-1]["queue"]
        self.assertEqual((rep["items"], rep["bytes"]), (1, len(data) - 4 * MIB))
        self.assertGreater(rep["pct"], 30.0)
        start = [e for e in HUB.log if e["path"] == "/api/cloud/upload/start"]
        self.assertEqual(len(start), 1)
        up = list(HUB.uploads.values())[0]
        self.assertEqual((up["sha256"], up["base"], up["device"], up["size"]), (s.sha_hex(data), None, c.OWN_ID, len(data)))
        # a restart of the agent: it goes on from 4 MiB with the same upload (the hub answers "verifying" once)
        HUB.chunk_fail_after = None
        HUB.finish_202 = 1
        time.sleep(5.5)
        self.once()
        self.assertEqual([(o, n) for _, o, n in HUB.chunks], [(0, 4 * MIB), (4 * MIB, 4 * MIB), (8 * MIB, len(data) - 8 * MIB)])
        self.assertEqual(len([e for e in HUB.log if e["path"] == "/api/cloud/upload/start"]), 1)
        self.assertEqual(self.queue()[0]["state"], "verifying")
        self.assertEqual(HUB.written, {})
        time.sleep(5.5)
        self.once()
        self.assertEqual(HUB.written[("files", "Archive 2020/big video.mp4")], data)
        self.assertEqual(self.queue(), [])
        self.assertEqual(HUB.reports[-1]["queue"]["items"], 0)
        self.assertIn("Uploaded files/Archive 2020/big video.mp4", s.agent_log(self.home))

    def test_upload_into_a_kept_folder_is_a_copy_with_a_free_name(self):
        src = os.path.join(self.base, "From USB", "report.pdf")
        c.ensure_dir(os.path.dirname(src))
        with open(src, "wb") as fh:
            fh.write(b"%PDF-new")
        s.write_cmd(self.home, "up-2", "upload", {"folder": "files", "path": "Taxes", "files": [src]})
        self.once()
        r = s.cmd_result(self.home, "up-2")
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["data"]["mode"], "local")
        self.assertEqual(c.rb(os.path.join(self.f, "Taxes", "report.pdf")), b"%PDF-old")
        self.assertEqual(c.rb(os.path.join(self.f, "Taxes", "report (2).pdf")), b"%PDF-new")
        self.assertEqual(self.queue(), [])
        self.assertEqual(HUB.uploads, {})

    def test_a_file_in_use_waits_and_the_rest_of_the_queue_goes_on(self):
        """review 2026-12-10: a queued file another program holds open without sharing used to throw out of the queue
        step, leaving the item 'hashing' with no back-off (the queue stalled and the loop spun every 20 ms). Now that
        item waits with a plain reason and the next item is uploaded; nothing counts as due work afterwards."""
        locked = os.path.join(self.base, "From USB", "open in excel.xlsx")
        free = os.path.join(self.base, "From USB", "notes.txt")
        c.ensure_dir(os.path.dirname(locked))
        with open(locked, "wb") as fh:
            fh.write(b"X" * 3000)
        with open(free, "wb") as fh:
            fh.write(b"plain notes")
        body = (
            "$a = Add-HcUpload -Kind 'files' -Rel 'Inbox/open in excel.xlsx' -Src '%s'\n"
            "$b = Add-HcUpload -Kind 'files' -Rel 'Inbox/notes.txt' -Src '%s'\n"
            "Step-HcQueue -Cfg $cfg -Until ((Get-HcMonoSeconds) + 20)\n"
            "$out['items'] = @((Get-HcQueue).items | ForEach-Object { [ordered]@{ path = $_.path; state = $_.state;"
            " attempts = [int64]$_.attempts; wait_s = [double]$_.next_at - (Get-HcUnixReal); error = [string]$_.error } })\n"
            "$out['busy'] = [bool](Test-HcCloudBusy)\n") % (locked.replace("'", "''"), free.replace("'", "''"))
        h = lock_file(locked)
        try:
            rc, out, so, se = s.run_lib(self.home, self.base, body)
        finally:
            unlock_file(h)
        self.assertEqual(rc, 0, so[-2000:] + se[-2000:])
        self.assertEqual(len(out["items"]), 1, out)
        it = out["items"][0]
        self.assertEqual((it["path"], it["state"], it["attempts"]), ("Inbox/open in excel.xlsx", "pending", 1))
        self.assertGreater(it["wait_s"], 1)
        self.assertIn("in use by another program", it["error"])
        self.assertEqual(HUB.written[("files", "Inbox/notes.txt")], b"plain notes")
        self.assertFalse(out["busy"])
        # once the program lets go, the next run sends it
        q = c.read_json(os.path.join(self.home, "state", "queue.json"))
        q["items"][0]["next_at"] = 0
        c.write_json(os.path.join(self.home, "state", "queue.json"), q)
        self.once()
        self.assertEqual(HUB.written[("files", "Inbox/open in excel.xlsx")], b"X" * 3000)
        self.assertEqual(self.queue(), [])

    def test_waiting_work_does_not_count_as_busy(self):
        """review 2026-12-10: the loop turns every 20 ms only while cloud work is due; a free-up job waiting for its
        next step, a download or upload in back-off and an Obsidian wait do not count (they still keep -Once going)"""
        body = (
            "$cl = $script:Hc.cloud\n"
            "$out['empty'] = [bool](Test-HcCloudBusy)\n"
            "$cl.jobs.Add([ordered]@{ id = 'j1'; result = ''; next = (Get-HcMonoSeconds) + 600 })\n"
            "$out['job_later'] = [bool](Test-HcCloudBusy)\n"
            "$cl.waits.Add([ordered]@{ id = 'w1'; until = (Get-HcUnixReal) + 600 })\n"
            "$out['wait'] = [bool](Test-HcCloudBusy)\n"
            "[void](Get-HcDownloads).Add([ordered]@{ dest = 'x'; next_at = (Get-HcUnixReal) + 600 })\n"
            "$out['download_later'] = [bool](Test-HcCloudBusy)\n"
            "$out['pending'] = [bool](Test-HcCloudPending)\n"
            "(Get-HcDownloads)[0].next_at = 0\n"
            "$out['download_due'] = [bool](Test-HcCloudBusy)\n"
            "(Get-HcDownloads).Clear()\n"
            "$cl.jobs[0].next = 0\n"
            "$out['job_due'] = [bool](Test-HcCloudBusy)\n")
        rc, out, so, se = s.run_lib(self.home, self.base, body)
        self.assertEqual(rc, 0, so[-2000:] + se[-2000:])
        self.assertEqual(out, {"empty": False, "job_later": False, "wait": False, "download_later": False,
                               "pending": True, "download_due": True, "job_due": True})

    def test_upload_of_nothing_and_to_a_bad_place(self):
        s.write_cmd(self.home, "up-3", "upload", {"folder": "files", "path": "..\\..\\Windows", "files": [__file__]})
        s.write_cmd(self.home, "up-4", "upload", {"folder": "files", "path": "Taxes", "files": [os.path.join(self.base, "nothing here.txt")]})
        s.write_cmd(self.home, "up-5", "upload", {"folder": "rt", "path": "", "files": [__file__]})
        self.once()
        self.assertIn("not valid", s.cmd_result(self.home, "up-3")["error"])
        self.assertEqual(s.cmd_result(self.home, "up-4")["error"], "No files to upload.")
        self.assertEqual(s.cmd_result(self.home, "up-5")["error"], "That folder is not on this PC.")


class TestDownloads(CloudBase):
    def test_cloud_only_file_is_fetched_in_ranges_and_resumes(self):
        data = os.urandom(20 * MIB + 777)
        HUB.files[("files", "Docs/plan.pdf")] = data
        s.write_cmd(self.home, "open-1", "open", {"folder": "files", "path": "Docs/plan.pdf"})
        HUB.file_fail_after = 1                      # the first 8 MiB arrive, then the hub is busy
        self.once(work_s="8")
        self.assertIsNone(s.cmd_result(self.home, "open-1"))
        part = os.path.join(self.home, "cache", "files", "Docs", "plan.pdf.hc.part")
        self.assertEqual(os.path.getsize(part), 8 * MIB)
        d = c.read_json(os.path.join(self.home, "state", "downloads.json"))["items"]
        self.assertEqual((d[0]["offset"], d[0]["total"], d[0]["cmd"]), (8 * MIB, len(data), "open-1"))
        self.assertTrue(os.path.exists(os.path.join(self.home, "state", "cmd", "open-1.progress.json")))
        # the next run (after "retry" from the app) asks only for what is missing
        HUB.file_fail_after = None
        n_before = len(HUB.file_gets)
        s.write_cmd(self.home, "retry-1", "retry", {})
        self.once()
        self.assertEqual([(o, l) for _, o, l in HUB.file_gets[n_before:]], [(8 * MIB, 8 * MIB), (16 * MIB, len(data) - 16 * MIB)])
        r = s.cmd_result(self.home, "open-1")
        self.assertTrue(r["ok"], r)
        cached = os.path.join(self.home, "cache", "files", "Docs", "plan.pdf")
        self.assertTrue(r["data"]["cached"])
        self.assertEqual(c.rb(cached), data)
        self.assertFalse(os.path.exists(part))
        self.assertIn("open|" + cached, self.opened())
        self.assertFalse(os.path.exists(os.path.join(self.f, "Docs")))          # the synced folder is untouched
        # the owner edits the cached file: it goes up with base = the server's version it came from
        with open(cached, "ab") as fh:
            fh.write(b"my notes")
        self.once()
        up = list(HUB.uploads.values())
        self.assertEqual(len(up), 1)
        self.assertEqual((up[0]["path"], up[0]["base"]), ("Docs/plan.pdf", s.sha_hex(data)))
        self.assertEqual(HUB.written[("files", "Docs/plan.pdf")], data + b"my notes")

    def test_owner_changes_in_the_cache_are_never_replaced(self):
        """data safety: a cached file with the owner's unsent changes opens as it is, even when the server has a newer
        version; once the changes are on the server (here as a conflict copy) the newer version may replace it"""
        key = ("files", "Docs/plan.txt")
        v1, v2, mine = b"version one\r\n", b"version two from another PC\r\n", b"version one\r\nmy changes\r\n"
        HUB.files[key] = v1
        s.write_cmd(self.home, "o-1", "open", {"folder": "files", "path": "Docs/plan.txt"})
        self.once()
        cached = os.path.join(self.home, "cache", "files", "Docs", "plan.txt")
        self.assertEqual(c.rb(cached), v1)
        # the owner saves changes; meanwhile another PC changed the file on the server; the network breaks
        with open(cached, "wb") as fh:
            fh.write(mine)
        HUB.files[key] = v2
        HUB.chunk_fail_after = 0
        self.once()
        self.assertEqual([(q["path"], q["base"]) for q in self.queue()], [("Docs/plan.txt", s.sha_hex(v1).upper())])
        n = len(HUB.file_gets)
        s.write_cmd(self.home, "o-2", "open", {"folder": "files", "path": "Docs/plan.txt"})
        self.once()
        r = s.cmd_result(self.home, "o-2")
        self.assertTrue(r["ok"] and r["data"]["cached"], r)
        self.assertEqual(c.rb(cached), mine)                               # opened as it is, never replaced
        self.assertEqual(HUB.file_gets[n:], [])                             # nothing fetched over it
        # the network is back: the changes go up; the server has a newer version -> a conflict copy (both kept)
        HUB.chunk_fail_after = None
        self.wait_for_retry()
        self.once()
        self.assertEqual(self.queue(), [])
        self.assertEqual(HUB.written[("files", "Docs/plan (conflict from home-pc).txt")], mine)
        self.assertEqual(HUB.files[key], v2)
        # now the cached copy is safe on the server: the next open brings the server's version
        s.write_cmd(self.home, "o-3", "open", {"folder": "files", "path": "Docs/plan.txt"})
        self.once()
        self.assertTrue(s.cmd_result(self.home, "o-3")["ok"])
        self.assertEqual(c.rb(cached), v2)

    def test_a_download_never_overwrites_changes_made_while_it_runs(self):
        key = ("files", "Docs/big.bin")
        v1 = os.urandom(1000)
        v2 = os.urandom(10 * MIB + 5)
        mine = v1 + b"my changes"
        HUB.files[key] = v1
        s.write_cmd(self.home, "b-1", "open", {"folder": "files", "path": "Docs/big.bin"})
        self.once()
        cached = os.path.join(self.home, "cache", "files", "Docs", "big.bin")
        self.assertEqual(c.rb(cached), v1)
        # the server has a newer version: the open fetches it (the 1-byte check + the first 8 MiB, then a break)
        HUB.files[key] = v2
        HUB.file_fail_after = 2
        s.write_cmd(self.home, "b-2", "open", {"folder": "files", "path": "Docs/big.bin"})
        self.once(work_s="8")
        self.assertIsNone(s.cmd_result(self.home, "b-2"))
        self.assertEqual(os.path.getsize(cached + ".hc.part"), 8 * MIB)
        # ... and while it is being fetched the owner saves changes into the cached copy
        with open(cached, "wb") as fh:
            fh.write(mine)
        HUB.file_fail_after = None
        s.write_cmd(self.home, "b-retry", "retry", {})
        self.once()
        r = s.cmd_result(self.home, "b-2")
        self.assertTrue(r["ok"], r)
        self.assertTrue(r["data"]["kept_local"])
        self.assertEqual(c.rb(cached), mine)                               # the owner's copy stays
        self.assertFalse(os.path.exists(cached + ".hc.part"))
        self.assertIn("your changed copy on this PC was kept", s.agent_log(self.home))
        self.wait_for_retry()
        self.once()
        self.assertEqual(HUB.written[("files", "Docs/big (conflict from home-pc).bin")], mine)   # and goes up
        self.assertEqual(HUB.files[key], v2)

    def test_programs_are_never_started_and_local_files_open_at_once(self):
        HUB.files[("files", "Tools/setup.exe")] = b"MZ"
        s.write_cmd(self.home, "open-2", "open", {"folder": "files", "path": "Tools/setup.exe"})
        s.write_cmd(self.home, "open-3", "open", {"folder": "files", "path": "Taxes/report.pdf"})
        s.write_cmd(self.home, "open-4", "open", {"folder": "files", "path": "Nope/missing.txt"})
        s.write_cmd(self.home, "open-5", "open", {"folder": "files", "path": "../outside.txt"})
        self.once()
        r2 = s.cmd_result(self.home, "open-2")
        self.assertFalse(r2["ok"])
        self.assertTrue(r2["data"]["blocked"])
        self.assertIn("does not start programs", r2["error"])
        self.assertEqual([g for g in HUB.file_gets if g[0][1] == "Tools/setup.exe"], [])
        self.assertTrue(s.cmd_result(self.home, "open-3")["ok"])
        self.assertIn("open|" + os.path.join(self.f, "Taxes", "report.pdf"), self.opened())
        r4 = s.cmd_result(self.home, "open-4")
        self.assertFalse(r4["ok"])
        self.assertIn("is not in the cloud", r4["error"])
        self.assertFalse(s.cmd_result(self.home, "open-5")["ok"])
        self.assertEqual(len(self.opened()), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
