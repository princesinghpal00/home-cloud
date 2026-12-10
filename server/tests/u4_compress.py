"""U4: storage compression (addendum H6) - real `compact` on a temp folder, LZX candidate selection with an injected
clock and file list, the nightly window, tick() scheduling with a fake runner."""
from __future__ import annotations

import os
import subprocess
import time
import unittest

from u4_support import fresh_dir, make_ctx, remove_dir

from hub import compress as cz
from hub.compress import Compressor, compressed_size, in_window, is_wof_compressed, select_lzx_candidates

H = 3600
CFG = {"lzx_min_age_h": 24, "min_kb": 8, "skip_ext": ["zip", "JPG", ".7z"]}


def local(y, mo, d, h, mi, s=0) -> float:
    return time.mktime((y, mo, d, h, mi, s, 0, 0, -1))


def attrs(p) -> int:
    return os.stat(p, follow_symlinks=False).st_file_attributes


def text_blob(n: int) -> bytes:
    line = b"Home Cloud compresses this repetitive line of text very well. 0123456789\r\n"
    return (line * (n // len(line) + 1))[:n]


class Selection(unittest.TestCase):
    NOW = 1_800_000_000.0

    def e(self, path, size=64 * 1024, age_h=48, lzx=False):
        return {"path": path, "size": size, "mtime": self.NOW - age_h * H, "lzx": lzx}

    def test_rules(self):
        entries = [self.e(r"C:\c\old.txt", age_h=100), self.e(r"C:\c\young.txt", age_h=1),
                   self.e(r"C:\c\tiny.txt", size=4 * 1024), self.e(r"C:\c\a.zip"), self.e(r"C:\c\b.Jpg"),
                   self.e(r"C:\c\c.7Z"), self.e(r"C:\c\done.py"), self.e(r"C:\c\changed.py", age_h=30),
                   self.e(r"C:\c\lzx.dll", lzx=True), self.e(r"C:\c\edge.txt", size=8 * 1024, age_h=24),
                   self.e(r"C:\c\noext", age_h=60)]
        done = {cz.key_of(r"C:\c\done.py"): [64 * 1024, self.NOW - 48 * H],
                cz.key_of(r"C:\c\changed.py"): [1, self.NOW - 30 * H]}
        got = select_lzx_candidates(entries, self.NOW, done, CFG)
        self.assertEqual(got, [r"C:\c\old.txt", r"C:\c\noext", r"C:\c\changed.py", r"C:\c\edge.txt"])
        self.assertEqual(select_lzx_candidates(entries, self.NOW, done, CFG, limit=2), got[:2])
        later = select_lzx_candidates(entries, self.NOW + 23 * H, done, CFG)
        self.assertIn(r"C:\c\young.txt", later)
        self.assertEqual(select_lzx_candidates([], self.NOW, {}, CFG), [])

    def test_window(self):
        w = ["03:30", "06:00"]
        self.assertFalse(in_window(local(2026, 12, 6, 3, 29, 59), w))
        self.assertTrue(in_window(local(2026, 12, 6, 3, 30), w))
        self.assertTrue(in_window(local(2026, 12, 6, 5, 59, 59), w))
        self.assertFalse(in_window(local(2026, 12, 6, 6, 0), w))
        wrap = ["23:00", "02:00"]
        self.assertTrue(in_window(local(2026, 12, 6, 23, 30), wrap))
        self.assertTrue(in_window(local(2026, 12, 7, 1, 59), wrap))
        self.assertFalse(in_window(local(2026, 12, 7, 2, 0), wrap))
        self.assertFalse(in_window(local(2026, 12, 7, 12, 0), wrap))
        self.assertEqual(cz.window_end(local(2026, 12, 6, 3, 45, 30) + 0.25, w), local(2026, 12, 6, 6, 0))
        self.assertEqual(cz.window_end(local(2026, 12, 6, 23, 10, 5), wrap), local(2026, 12, 7, 2, 0))
        t = local(2026, 12, 6, 12, 0)
        self.assertEqual(cz.window_end(t, w), t)

    def test_batches(self):
        paths = [f"C:\\x\\{i:04d}.txt" for i in range(10)]
        self.assertEqual([len(b) for b in cz.batches(paths, 10, max_items=4)], [4, 4, 2])
        self.assertEqual(sum(len(b) for b in cz.batches(paths, 10, max_len=60)), 10)
        self.assertTrue(all(len(b) <= 3 for b in cz.batches(paths, 10, max_len=60)))


class Scheduling(unittest.TestCase):
    def setUp(self):
        self.home = fresh_dir("compress-tick")
        self.ctx = make_ctx(self.home, conf={"compress": {"lzx_nightly": True}})
        files = self.ctx.paths.files_ws
        files.mkdir(parents=True)
        self.old = files / "old.txt"
        self.old.write_bytes(text_blob(64 * 1024))
        self.T = local(2026, 12, 6, 4, 0)
        os.utime(self.old, (self.T - 72 * H, self.T - 72 * H))
        self.clock = self.T
        self.calls = []
        self.comp = Compressor(self.ctx, runner=self.runner, clock=lambda: self.clock)
        d = self.comp.data()
        d["last_pass"] = self.T
        d["measure"] = {"measured_at": self.T}

    def tearDown(self):
        remove_dir(self.home)

    def runner(self, args, below_normal=True):
        self.calls.append(list(args))
        return 0, ""

    def test_lzx_runs_once_per_night(self):
        self.comp.tick()
        # the fake runner does nothing, so the file does not become WOF: it is LZNT1-compressed again right away
        self.assertEqual(self.calls, [["/c", "/exe:lzx", "/i", "/q", str(self.old)],
                                      ["/c", "/i", "/q", str(self.old)]])
        self.assertEqual(self.comp.data()["lzx_done_until"], local(2026, 12, 6, 6, 0))
        self.assertEqual(self.comp.data()["lzx_last_stats"]["declined"], 1)
        n = len(self.calls)
        self.clock = self.T + 600
        self.comp.tick()
        self.assertEqual(len([c for c in self.calls[n:] if "/exe:lzx" in c]), 0)   # tonight is done
        self.clock = local(2026, 12, 6, 7, 0)
        self.comp.tick()
        self.assertEqual(len([c for c in self.calls[n:] if "/exe:lzx" in c]), 0)   # outside the window
        self.clock = local(2026, 12, 7, 3, 31)
        self.old.write_bytes(text_blob(70 * 1024))                                  # changed: a candidate again
        os.utime(self.old, (self.clock - 30 * H, self.clock - 30 * H))
        self.comp.tick()
        self.assertEqual(len([c for c in self.calls[n:] if "/exe:lzx" in c]), 1)

    def test_lznt1_files_are_uncompressed_first(self):
        real_scan = self.comp.scan_cloud

        def scan():
            out = real_scan()
            for e in out:
                e["attrs"] |= cz.FILE_ATTRIBUTE_COMPRESSED
            return out
        self.comp.scan_cloud = scan
        self.comp.lzx_pass(until=self.T + 600)
        self.assertEqual(self.calls[0], ["/u", "/i", "/q", str(self.old)])
        self.assertEqual(self.calls[1][:2], ["/c", "/exe:lzx"])

    def test_stops_at_window_end(self):
        st = self.comp.lzx_pass(until=self.T - 1)
        self.assertFalse(st["complete"])
        self.assertEqual(self.calls, [])

    def test_disabled_and_daily_pass(self):
        self.ctx.conf["compress"]["enabled"] = False
        self.comp.tick()
        self.assertEqual(self.calls, [])
        self.ctx.conf["compress"]["enabled"] = True
        self.ctx.conf["compress"]["lzx_nightly"] = False
        self.clock = self.T + 25 * H
        self.comp.tick()                                    # > pass_every_h: attribute pass + measure
        self.assertTrue(any(c[:3] == ["/c", "/i", "/q"] for c in self.calls))
        self.assertFalse(any("/exe:lzx" in c for c in self.calls))

    def test_protected_dirs_skipped(self):
        p = self.ctx.paths
        self.ctx.conf["compress"]["dirs"] = [str(p.cloud_root), str(p.state), str(p.logs / "x"),
                                             str(p.syncthing_home), str(self.home / "missing")]
        p.state.mkdir(exist_ok=True)
        self.assertEqual(self.comp.dirs(), [str(p.cloud_root)])


@unittest.skipUnless(os.name == "nt", "NTFS compression")
class RealCompact(unittest.TestCase):
    def setUp(self):
        self.home = fresh_dir("compress-real")
        self.ctx = make_ctx(self.home)
        p = self.ctx.paths
        self.files = p.files_ws
        (self.files / "data").mkdir(parents=True)
        (self.files / "sub" / "deeper").mkdir(parents=True)
        self.big = self.files / "big.txt"
        self.big.write_bytes(text_blob(2 * 1024 * 1024))
        self.deep = self.files / "sub" / "deeper" / "notes.md"
        self.deep.write_bytes(text_blob(300 * 1024))
        self.data_file = self.files / "data" / "state.json"
        self.data_file.write_bytes(text_blob(300 * 1024))
        self.outside = self.home / "outside"
        self.outside.mkdir()
        self.out_file = self.outside / "target.txt"
        self.out_file.write_bytes(text_blob(300 * 1024))
        r = subprocess.run(["cmd", "/c", "mklink", "/J", str(self.files / "link"), str(self.outside)],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.empty = self.files / "empty.txt"
        self.empty.write_bytes(b"")

    def tearDown(self):
        try:
            os.rmdir(self.files / "link")
        except OSError:
            pass
        remove_dir(self.home)

    def test_attribute_pass_and_measure(self):
        comp = Compressor(self.ctx)
        size = self.big.stat().st_size
        self.assertEqual(compressed_size(self.big), size)
        st = comp.attribute_pass()
        self.assertEqual(st["errors"], 0)
        self.assertGreater(st["files"], 0)
        self.assertTrue(attrs(self.big) & cz.FILE_ATTRIBUTE_COMPRESSED)
        self.assertLess(compressed_size(self.big), size)                       # on disk < logical
        self.assertLess(compressed_size(self.deep), self.deep.stat().st_size)
        self.assertTrue(attrs(self.files) & cz.FILE_ATTRIBUTE_COMPRESSED)      # new files inherit it
        self.assertTrue(attrs(self.files / "sub" / "deeper") & cz.FILE_ATTRIBUTE_COMPRESSED)
        # never inside data, never through a junction
        self.assertFalse(attrs(self.data_file) & cz.FILE_ATTRIBUTE_COMPRESSED)
        self.assertFalse(attrs(self.files / "data") & cz.FILE_ATTRIBUTE_COMPRESSED)
        self.assertFalse(attrs(self.out_file) & cz.FILE_ATTRIBUTE_COMPRESSED)
        self.assertFalse(attrs(self.outside) & cz.FILE_ATTRIBUTE_COMPRESSED)
        self.assertEqual(self.big.read_bytes(), text_blob(2 * 1024 * 1024))   # content unchanged
        new = self.files / "sub" / "new.txt"
        new.write_bytes(text_blob(256 * 1024))
        self.assertTrue(attrs(new) & cz.FILE_ATTRIBUTE_COMPRESSED)
        m = comp.measure()
        self.assertLess(m["cloud_on_disk"], m["cloud_logical"])
        self.assertEqual(m["files"], 4)                     # big, notes, empty, new (not data\, not the junction)
        s = comp.storage()
        self.assertGreater(s["saved_pct"], 0)
        for k in ("disk_free_gb", "cloud_logical_gb", "cloud_on_disk_gb", "saved_pct", "files", "dirs", "lzx"):
            self.assertIn(k, s)
        again = comp.attribute_pass()
        self.assertEqual((again["dirs"], again["files"]), (0, 0))                # idempotent

    def test_real_lzx(self):
        comp = Compressor(self.ctx)
        comp.attribute_pass()
        old = time.time() - 3 * 24 * H
        os.utime(self.big, (old, old))
        os.utime(self.deep, (old, old))
        st = comp.lzx_pass(until=time.time() + 600)
        self.assertTrue(st["complete"])
        self.assertEqual(st["files"] + st["declined"], 2)
        self.assertGreaterEqual(st["files"], 1, st)
        self.assertTrue(is_wof_compressed(self.big))
        self.assertLess(compressed_size(self.big), self.big.stat().st_size)
        self.assertEqual(self.big.read_bytes(), text_blob(2 * 1024 * 1024))
        self.assertFalse(is_wof_compressed(self.data_file))
        again = comp.lzx_pass(until=time.time() + 600)                          # tracked: nothing to do
        self.assertEqual(again["batches"], 0)


if __name__ == "__main__":
    unittest.main()
