"""Review fixes in U4 code:

security-5  web.from_gateway: a request whose TCP peer process cannot be found fails closed (local-only routes refuse
            it), and a peer pid missing from the 30 s gateway cache triggers a fresh look (the gateway restarted).
windows-4   Keeper.stop: when Windows will not tell the image path of the pid on the GUI port (access denied), the REST
            identity (our API key accepted, our device id) lets the hub shut OUR Syncthing down through REST; a foreign
            identity is still left alone and nothing is ever killed on that basis.
ux-9        Compressor.overview_block before the first measurement: unknown (None), not "0 GB, 0 % saved".
"""
from __future__ import annotations

import time
import unittest

from u4_support import fresh_dir, make_ctx, remove_dir

from hub import stproc, web
from hub.compress import Compressor
from hub.testkit import FakeST

PORT = 19173
MY = "AAAAAAA-BBBBBBB-CCCCCCC-DDDDDDD-EEEEEEE-FFFFFFF-GGGGGGG-HHHHHHH"


class FromGateway(unittest.TestCase):
    def setUp(self):
        self.saved = (web.peer_pid, web.pid_listening, dict(web._gw_cache))

    def tearDown(self):
        web.peer_pid, web.pid_listening = self.saved[0], self.saved[1]
        web._gw_cache.clear()
        web._gw_cache.update(self.saved[2])

    def req(self):
        return {"headers": {"host": f"127.0.0.1:{PORT}"}, "_server_port": PORT, "client": ("127.0.0.1", 50000)}

    def test_unknown_peer_fails_closed(self):
        web.peer_pid = lambda req: None
        self.assertTrue(web.from_gateway(self.req()))

    def test_known_local_peer_is_local(self):
        web.peer_pid = lambda req: 4242
        web.pid_listening = lambda port: 999
        web._gw_cache.update(at=0.0, pids=set(), ports=())
        self.assertFalse(web.from_gateway(self.req()))

    def test_a_restarted_gateway_is_recognised_before_the_cache_expires(self):
        web.peer_pid = lambda req: 5555                     # the new gateway process
        web.pid_listening = lambda port: 5555
        web._gw_cache.update(at=time.monotonic() - 5, pids={999}, ports=(9770,))   # 5 s old, the old gateway pid
        self.assertTrue(web.from_gateway(self.req()))

    def test_forwarded_headers_still_count(self):
        r = self.req()
        r["headers"]["x-forwarded-for"] = "100.64.0.9"
        web.peer_pid = lambda req: 4242
        self.assertTrue(web.from_gateway(r))


class KeeperStop(unittest.TestCase):
    def setUp(self):
        self.home = fresh_dir("rv-keeper")
        self.st = FakeST(my_id=MY)
        self.ctx = make_ctx(self.home, conf={"syncthing": {"gui": f"127.0.0.1:{PORT}",
                                                           "listen": f"tcp://127.0.0.1:{PORT + 1}"}}, st=self.st)
        self.k = stproc.Keeper(self.ctx)
        self.saved = (stproc.pid_listening, stproc.image_path, stproc.process_table, stproc.kill_pid)
        self.killed = []
        stproc.pid_listening = lambda port: 4242 if self.st.up else None
        stproc.image_path = lambda pid: ""                    # access denied
        stproc.process_table = lambda: {}
        stproc.kill_pid = lambda pid: self.killed.append(pid) or True

    def tearDown(self):
        stproc.pid_listening, stproc.image_path, stproc.process_table, stproc.kill_pid = self.saved
        remove_dir(self.home)

    def shutdowns(self):
        return [c for c in self.st.calls if c[0] == "shutdown"]

    def test_unreadable_image_but_our_rest_identity_is_stopped_through_rest(self):
        self.k._device_id = MY
        self.assertTrue(self.k.stop(timeout_s=2))
        self.assertEqual(len(self.shutdowns()), 1)
        self.assertEqual(self.killed, [])

    def test_unreadable_image_and_a_foreign_identity_is_left_alone(self):
        self.k._device_id = "ZZZZZZZ-BBBBBBB-CCCCCCC-DDDDDDD-EEEEEEE-FFFFFFF-GGGGGGG-HHHHHHH"
        self.assertFalse(self.k.stop(timeout_s=2))
        self.assertEqual(self.shutdowns(), [])
        self.assertEqual(self.killed, [])

    def test_another_exe_is_left_alone_even_with_our_identity(self):
        stproc.image_path = lambda pid: r"C:\Somewhere\else.exe"
        self.k._device_id = MY
        self.assertFalse(self.k.stop(timeout_s=2))
        self.assertEqual(self.shutdowns(), [])


class EventsBacklogDeletes(unittest.TestCase):
    """dataloss-6: deletes in Syncthing's backlog at hub start (pulled while the hub was down / before its first look)
    still reach the mass-delete guard; nothing else from the backlog is replayed, and old deletes are not."""

    def test_recent_deletes_are_replayed_once(self):
        from hub.events import Events
        fst = FakeST(my_id=MY)
        now = time.time()
        fst.emit("ItemFinished", {"folder": "files", "item": "old.txt", "action": "delete"}, t=now - 3600)
        fst.emit("ItemFinished", {"folder": "files", "item": "a.txt", "action": "delete"}, t=now - 30)
        fst.emit("RemoteChangeDetected", {"folder": "files", "path": "b.txt", "action": "deleted",
                                          "modifiedBy": "HOMEPC2"}, t=now - 20)
        fst.emit("ItemFinished", {"folder": "files", "item": "c.txt", "action": "update"}, t=now - 10)
        fst.emit("StateChanged", {"folder": "files", "from": "idle", "to": "scanning"}, t=now - 5)
        ev = Events(st=fst)
        got = []
        ev.on("ItemFinished", lambda e: got.append(("if", e["data"].get("item"))))
        ev.on("RemoteChangeDetected", lambda e: got.append(("rc", e["data"].get("path"))))
        ev.on("StateChanged", lambda e: got.append(("sc", "")))
        ev._resync()
        self.assertEqual(got, [("if", "a.txt"), ("rc", "b.txt")])
        self.assertEqual(ev.last_id, 5)                              # the backlog is behind us
        self.assertEqual(ev.poll_once(timeout=0), 0)                 # nothing delivered twice
        self.assertEqual(len(got), 2)


class StorageBeforeMeasuring(unittest.TestCase):
    def setUp(self):
        self.home = fresh_dir("rv-compress")
        self.ctx = make_ctx(self.home)

    def tearDown(self):
        remove_dir(self.home)

    def test_unknown_before_the_first_measurement(self):
        b = Compressor(self.ctx).overview_block()
        self.assertIsNone(b["cloud_logical_gb"])
        self.assertIsNone(b["cloud_on_disk_gb"])
        self.assertIsNone(b["saved_pct"])
        self.assertIsNone(b["measured_at"])
        s = Compressor(self.ctx).storage()
        self.assertIsNone(s["saved_pct"])


if __name__ == "__main__":
    unittest.main()
