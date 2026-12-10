"""Review 2026-12-10, cross-area items from the apps fixer (money-3 / money-9 part 1), hub side:

- engine.json "fence_ok_at" (the engine lease): settable only as a finite number; renewed only by the fence into our
  own, enabled, not-"claimed" marker; dropped when the engine is switched on or off; never carried over by fix();
  "claimed" is removed by write(), fix() and set(enabled=True); every read-modify-write takes engine.json.lock;
- the fence renews the lease (at most every 30 s) only with no active or invalid claim and once every PC that shares
  the Files folder has connected and asus was in sync with it; otherwise the amber "engine-lease" alarm says why;
- an invalid claim file raises the red "engine-claim-invalid" alarm and does NOT set standby;
- gate 9 of the deployer runs a fence pass first (see u5_test_rv_gate9.py for the pipeline part).
"""
from __future__ import annotations

import json
import os
import threading
import time
import unittest

from u4_support import FAKE_GUID, OTHER_GUID, fresh_dir, make_ctx, remove_dir

from hub import engine_marker as em
from hub.engine_marker import Marker, MarkerError
from hub.fence import DEVICE_SETTLE_S, Fence, validate_claim

APPS = {"reverse-trading": r"C:\stage\Reverse Trading", "hankotrade": r"C:\stage\Hankotrade App"}
PC = "PCPCPCP-AAAAAAA-BBBBBBB-CCCCCCC-DDDDDDD-EEEEEEE-FFFFFFF-GGGGGGG"
PC2 = "QQQQQQQ-AAAAAAA-BBBBBBB-CCCCCCC-DDDDDDD-EEEEEEE-FFFFFFF-GGGGGGG"


def claim(apps=None, guid=OTHER_GUID, schema=1, **extra) -> dict:
    d = {"schema": schema, "machine": "HOME-PC", "machine_guid": guid, "name": "home-pc",
         "apps": {"reverse-trading": {"root": r"C:\pc\Reverse Trading", "claimed_at": 1.0}} if apps is None else apps,
         "updated_at": 1.0}
    d.update(extra)
    return d


class Clock:
    def __init__(self):
        self.t = time.time()

    def __call__(self):
        return self.t


class MarkerLease(unittest.TestCase):
    def setUp(self):
        self.d = fresh_dir("rv-lease-marker")
        self.path = self.d / "engine.json"
        self.m = Marker(self.path, guid_fn=lambda: FAKE_GUID, allow_live_write=False)
        self.m.write(APPS)

    def tearDown(self):
        remove_dir(self.d)

    def raw(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    def test_fence_ok_at_is_settable_only_as_a_finite_number(self):
        self.assertIn("fence_ok_at", em.SETTABLE)
        now = time.time()
        self.assertEqual(self.m.set(fence_ok_at=now)["fence_ok_at"], now)
        for bad in (True, False, float("nan"), float("inf"), "123", [1]):
            with self.assertRaises(MarkerError, msg=repr(bad)):
                self.m.set(fence_ok_at=bad)
        self.assertEqual(self.raw()["fence_ok_at"], now)
        self.assertNotIn("fence_ok_at", self.m.set(fence_ok_at=None))

    def test_renew_lease_only_into_our_enabled_unclaimed_marker(self):
        self.assertTrue(self.m.renew_lease(1000.5))
        self.assertEqual(self.raw()["fence_ok_at"], 1000.5)
        self.assertAlmostEqual(self.m.lease_age(1010.5), 10.0)
        self.m.set(enabled=False, standby_reason="test")
        self.assertNotIn("fence_ok_at", self.raw(), "switching the engine off drops the lease")
        self.assertFalse(self.m.renew_lease(2000.0))
        self.assertNotIn("fence_ok_at", self.raw())
        self.m.set(enabled=True)
        self.assertTrue(self.m.renew_lease(3000.0))
        cur = self.raw()
        cur["claimed"] = True                                  # e.g. app.engine claim was run on asus itself
        self.path.write_text(json.dumps(cur), encoding="utf-8")
        self.assertFalse(self.m.renew_lease(4000.0))
        self.assertEqual(self.raw()["fence_ok_at"], 3000.0)
        foreign = Marker(self.path, guid_fn=lambda: OTHER_GUID, allow_live_write=False)
        self.assertFalse(foreign.renew_lease(5000.0))
        self.assertIsNone(Marker(self.d / "none.json", guid_fn=lambda: FAKE_GUID).lease_age())

    def test_enable_removes_claimed_and_the_old_lease(self):
        self.m.set(fence_ok_at=time.time())
        self.m.set(enabled=False)
        cur = self.raw()
        cur.update(claimed=True, fence_ok_at=time.time())
        self.path.write_text(json.dumps(cur), encoding="utf-8")
        r = self.m.set(enabled=True)
        self.assertNotIn("claimed", r)
        self.assertNotIn("fence_ok_at", r)
        self.assertNotIn("claimed", self.raw())

    def test_write_and_fix_remove_claimed_and_fix_drops_the_lease(self):
        cur = self.raw()
        cur.update(claimed=True, fence_ok_at=time.time())
        self.path.write_text(json.dumps(cur), encoding="utf-8")
        self.m.write(APPS)                                      # same apps: still rewritten without "claimed"
        self.assertNotIn("claimed", self.raw())
        self.assertIn("fence_ok_at", self.raw())               # write() keeps a running lease
        cur = self.raw()
        cur["claimed"] = True
        self.path.write_text(json.dumps(cur), encoding="utf-8")
        fixed = self.m.fix(APPS)
        self.assertNotIn("claimed", fixed)
        self.assertNotIn("fence_ok_at", fixed)
        self.assertNotIn("fence_ok_at", self.raw())

    def test_lock_serialises_writers_and_a_stale_lock_is_taken_over(self):
        lock = self.path.with_name("engine.json.lock")
        lock.write_text("123")
        old = em.LOCK_WAIT_S
        em.LOCK_WAIT_S = 0.3
        try:
            with self.assertRaises(MarkerError):
                self.m.set(enabled=False)
            self.assertIs(self.raw()["enabled"], True)
            past = time.time() - em.LOCK_STALE_S - 5
            os.utime(lock, (past, past))
            self.m.set(enabled=False)                           # a crashed writer's lock is taken over
            self.assertIs(self.raw()["enabled"], False)
            self.assertFalse(lock.exists())
        finally:
            em.LOCK_WAIT_S = old

    def test_engine_off_is_never_lost_to_a_concurrent_lease_renewal(self):
        """The race the lock closes: the hub renews the lease while the owner runs 'hub.py engine off'."""
        stop = threading.Event()
        errors = []

        def renew():
            while not stop.is_set():
                try:
                    self.m.renew_lease()
                except MarkerError as e:
                    errors.append(e)

        t = threading.Thread(target=renew, daemon=True)
        t.start()
        try:
            time.sleep(0.05)
            for _ in range(20):
                self.m.set(enabled=False, standby_reason="hub.py engine off")
                self.assertIs(self.raw()["enabled"], False)
                time.sleep(0.01)
                self.assertIs(self.raw()["enabled"], False, "a lease renewal wrote enabled back")
                self.assertNotIn("fence_ok_at", self.raw())
                self.m.set(enabled=True)
        finally:
            stop.set()
            t.join(5)
        self.assertEqual(errors, [])

    def test_the_live_marker_is_never_locked_or_written_in_staging(self):
        live = Marker(em.LIVE_PATH, guid_fn=lambda: FAKE_GUID, allow_live_write=True)
        existed = em.LIVE_PATH.exists()
        for call in (lambda: live.renew_lease(), lambda: live.set(fence_ok_at=time.time())):
            with self.assertRaises(MarkerError):
                call()
        self.assertFalse(em.LIVE_PATH.with_name("engine.json.lock").exists())
        self.assertEqual(em.LIVE_PATH.exists(), existed)


class ClaimValidation(unittest.TestCase):
    def test_what_app_engine_claim_writes_is_valid(self):
        self.assertEqual(validate_claim(json.dumps(claim()).encode(), FAKE_GUID), "")
        hanko = claim({"hankotrade": r"C:\pc\Hankotrade App"}, computer="HOME-PC", at=1.0)   # Hanko's own shape
        self.assertEqual(validate_claim(json.dumps(hanko).encode(), FAKE_GUID), "")
        released = claim({"reverse-trading": {"root": "C:\\pc\\RT", "claimed_at": 1.0, "released_at": 2.0}})
        self.assertEqual(validate_claim(json.dumps(released).encode(), FAKE_GUID), "")

    def test_invalid_claims(self):
        cases = {
            b"\x00\xffnot json": "readable JSON",
            b"[1, 2]": "JSON object",
            json.dumps(claim(schema=2)).encode(): "schema",
            json.dumps(claim(schema=True)).encode(): "schema",
            json.dumps(claim(guid="")).encode(): "machine_guid",
            json.dumps(claim(guid=FAKE_GUID.upper())).encode(): "asus itself",
            json.dumps(claim({})).encode(): "no apps",
            json.dumps(claim({"trading-view-copy": {"root": "C:\\x"}})).encode(): "cannot be claimed",
            json.dumps(claim({"reverse-trading": {"claimed_at": 1.0}})).encode(): "no folder",
            json.dumps({"machine": "home-pc", "app": "reverse-trading"}).encode(): "schema",
            b"{" + b" " * 10 + b"}": "schema",
        }
        for raw, want in cases.items():
            self.assertIn(want, validate_claim(raw, FAKE_GUID), raw[:60])


class FenceLease(unittest.TestCase):
    def setUp(self):
        self.home = fresh_dir("rv-lease-fence")
        self.ctx = make_ctx(self.home)
        self.ctx.marker.write(APPS)
        self.clock = Clock()
        self.fence = Fence(self.ctx, clock=self.clock)
        self.ctx.fence = self.fence
        self.claim = self.ctx.paths.claim_file
        self.st = self.ctx.st

    def tearDown(self):
        remove_dir(self.home)

    def write_claim(self, obj):
        self.claim.parent.mkdir(parents=True, exist_ok=True)
        self.claim.write_bytes(obj if isinstance(obj, bytes) else json.dumps(obj).encode())

    def marker(self):
        return self.ctx.marker.read()

    def keys(self):
        return {a["key"]: a for a in self.ctx.alarms.list()}

    def share_files(self, *devs):
        self.st.cfg_folders["files"] = {"id": "files", "label": "Files", "path": str(self.ctx.paths.files_ws),
                                        "type": "sendreceive", "paused": False,
                                        "devices": [{"deviceID": self.st.my_id()}] + [{"deviceID": d} for d in devs]}
        for d in devs:
            self.st.cfg_devices[d] = {"deviceID": d, "name": {PC: "home-pc", PC2: "laptop"}[d]}
        self.st.db["files"] = {"state": "idle", "needTotalItems": 0, "needFiles": 0, "needDeletes": 0}

    def test_no_claim_writes_the_lease_and_renews_it_every_30_s(self):
        self.fence.check()
        t0 = self.marker()["fence_ok_at"]
        self.assertEqual(t0, self.clock.t)
        self.assertTrue(self.fence.lease_status()["ok"])
        self.clock.t += 10
        self.fence.check()
        self.assertEqual(self.marker()["fence_ok_at"], t0, "renewed at most every 30 s")
        self.clock.t += 25
        self.fence.check()
        self.assertEqual(self.marker()["fence_ok_at"], self.clock.t)
        self.assertEqual(self.keys(), {})

    def test_an_active_claim_sets_standby_and_no_lease_until_handled(self):
        self.write_claim(claim())
        self.fence.check()
        m = self.marker()
        self.assertIs(m["enabled"], False)
        self.assertNotIn("fence_ok_at", m)
        self.assertFalse(self.fence.lease_status()["ok"])
        self.ctx.marker.set(enabled=True)                       # hub.py engine on --force
        self.fence.resolve_current()
        self.fence.check()
        self.assertIs(self.marker()["enabled"], True)
        self.assertEqual(self.marker()["fence_ok_at"], self.clock.t, "a handled claim no longer blocks the lease")

    def test_a_released_claim_allows_the_lease(self):
        self.write_claim(claim({"reverse-trading": {"root": "C:\\pc\\RT", "claimed_at": 1.0, "released_at": 2.0}}))
        self.fence.check()
        self.assertIs(self.marker()["enabled"], True)
        self.assertEqual(self.marker()["fence_ok_at"], self.clock.t)

    def test_an_invalid_claim_raises_a_red_alarm_without_standby_and_stops_the_lease(self):
        self.fence.check()
        first = self.marker()["fence_ok_at"]
        for raw in (b"\x00garbled", json.dumps(claim(guid=FAKE_GUID)).encode(),
                    json.dumps(claim({"trading-view-copy": {"root": "x"}})).encode(),
                    json.dumps({"machine": "home-pc", "app": "reverse-trading"}).encode()):
            self.write_claim(raw)
            self.clock.t += 40
            self.fence.check()
            k = self.keys()
            self.assertIn("engine-claim-invalid", k, raw)
            self.assertEqual(k["engine-claim-invalid"]["level"], "red")
            self.assertIn("NOT switched to standby", k["engine-claim-invalid"]["text"])
            self.assertNotIn("engine-claim", k)
            self.assertIs(self.marker()["enabled"], True, raw)
            self.assertEqual(self.marker()["fence_ok_at"], first, "no lease while an invalid claim is there")
        self.assertIn("engine-lease", self.keys())              # 160 s without a lease: amber
        self.assertEqual(self.keys()["engine-lease"]["level"], "amber")
        self.claim.unlink()
        self.fence.check()
        self.assertNotIn("engine-claim-invalid", self.keys())
        self.assertEqual(self.marker()["fence_ok_at"], self.clock.t)
        self.assertNotIn("engine-lease", self.keys())

    def test_engine_on_names_an_invalid_claim(self):
        import contextlib
        import io
        from hub import cli
        self.write_claim(claim(guid=FAKE_GUID))
        self.ctx.marker.set(enabled=False, standby_reason="earlier claim")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli.engine_cmd(self.ctx, ["on"])
        self.assertEqual(rc, 1)
        self.assertIn("asus itself", out.getvalue())

    def test_waits_for_every_pc_sharing_files_to_connect_once(self):
        self.share_files(PC, PC2)
        self.fence.check()
        self.assertNotIn("fence_ok_at", self.marker())
        why = self.fence.lease_status()["why"]
        self.assertIn("home-pc", why)
        self.assertIn("laptop", why)
        self.assertNotIn("engine-lease", self.keys(), "no alarm in the first minute after the hub started")
        self.clock.t += 61
        self.fence.check()
        self.assertIn("waiting for home-pc, laptop", self.keys()["engine-lease"]["text"])
        # home-pc connects: it counts only after DEVICE_SETTLE_S with asus in sync and its index in
        self.st.conns[PC] = {"connected": True}
        self.fence.check()
        self.clock.t += DEVICE_SETTLE_S - 1
        self.fence.check()
        self.assertIn("home-pc", self.fence.lease_status()["why"])
        self.clock.t += 2
        self.st.db["files"]["needTotalItems"] = 3                # still pulling (the claim may be in it)
        self.fence.check()
        self.assertIn("home-pc", self.fence.lease_status()["why"])
        self.st.db["files"]["needTotalItems"] = 0
        self.st.completions[("files", PC)] = {"remoteState": "unknown"}
        self.fence.check()
        self.assertIn("home-pc", self.fence.lease_status()["why"])
        self.st.completions[("files", PC)] = {"remoteState": "valid"}
        self.fence.check()
        why = self.fence.lease_status()["why"]
        self.assertNotIn("home-pc", why)
        self.assertIn("laptop", why)
        self.assertNotIn("fence_ok_at", self.marker())
        # laptop too; then a disconnect later does not take the lease away (it connected since the hub started)
        self.st.conns[PC2] = {"connected": True}
        self.fence.check()
        self.clock.t += DEVICE_SETTLE_S
        self.fence.check()
        self.assertEqual(self.marker()["fence_ok_at"], self.clock.t)
        self.assertNotIn("engine-lease", self.keys())
        self.st.conns.clear()
        self.clock.t += 31
        self.fence.check()
        self.assertEqual(self.marker()["fence_ok_at"], self.clock.t)

    def test_a_new_hub_run_waits_again(self):
        self.share_files(PC)
        self.st.conns[PC] = {"connected": True}
        self.fence.check()
        self.clock.t += DEVICE_SETTLE_S
        self.fence.check()
        self.assertTrue(self.fence.lease_status()["ok"])
        self.st.conns.clear()
        again = Fence(self.ctx, clock=self.clock)                # the hub restarted while home-pc is off
        self.clock.t += 31
        again.check()
        self.assertFalse(again.lease_status()["ok"])
        self.assertIn("home-pc", again.lease_status()["why"])

    def test_syncthing_down_before_the_first_look_blocks_the_lease(self):
        self.share_files(PC)
        self.st.up = False
        self.fence.check()
        self.assertNotIn("fence_ok_at", self.marker())
        self.assertIn("Syncthing on asus does not answer", self.fence.lease_status()["why"])

    def test_default_wait_ends_after_five_minutes_even_with_syncthing_down(self):
        self.assertEqual(self.ctx.conf.get_path("fence.wait_for_pcs_max_s", None), 300)
        self.share_files(PC)                                    # home-pc is switched off
        self.fence.check()
        self.assertNotIn("fence_ok_at", self.marker())
        self.clock.t += 299
        self.fence.check()
        self.assertNotIn("fence_ok_at", self.marker())
        self.clock.t += 2
        self.fence.check()
        self.assertEqual(self.marker()["fence_ok_at"], self.clock.t)
        again = Fence(self.ctx, clock=self.clock)               # a new hub run with asus's Syncthing not answering
        self.st.up = False
        self.clock.t += 31
        again.check()
        self.assertFalse(again.lease_status()["ok"])
        self.assertIn("Syncthing on asus does not answer", again.lease_status()["why"])
        self.clock.t += 300
        again.check()
        self.assertTrue(again.lease_status()["ok"])
        self.assertEqual(self.marker()["fence_ok_at"], self.clock.t)

    def test_owner_may_set_a_maximum_wait(self):
        self.share_files(PC)
        self.ctx.conf.update_and_save(lambda c: c.setdefault("fence", {}).update(wait_for_pcs_max_s=600))
        self.fence.check()
        self.assertNotIn("fence_ok_at", self.marker())
        self.clock.t += 601
        self.fence.check()
        self.assertEqual(self.marker()["fence_ok_at"], self.clock.t)

    def test_standby_and_foreign_markers_get_no_lease(self):
        self.ctx.marker.set(enabled=False, standby_reason="hub.py engine off")
        self.clock.t += 61
        self.fence.check()
        self.assertNotIn("fence_ok_at", self.marker())
        self.assertNotIn("engine-lease", self.keys(), "standby has its own red alarm")
        self.assertIn("engine-standby", self.keys())

    def test_status_carries_the_lease(self):
        self.fence.check()
        self.assertTrue(self.fence.status()["lease"]["ok"])

    def test_doctor_says_the_fence_has_not_confirmed(self):
        from hub import cli
        live = self.home / "live" / "RT"
        (live / "app").mkdir(parents=True)
        (live / "app" / "__init__.py").write_text("", encoding="utf-8")
        (live / "app" / "engine.py").write_text(
            "import json\nprint(json.dumps({'mode': 'unknown', 'why': 'waiting for the Server Hub to confirm "
            "(engine.json has no fence_ok_at yet)'}))\nraise SystemExit(1)\n", encoding="utf-8")
        good, text = cli._engine_check(live, self.ctx)
        self.assertFalse(good)
        self.assertIn("mode unknown: the hub's engine fence has not confirmed yet", text)

    def test_engine_status_prints_the_lease(self):
        import contextlib
        import io
        from hub import cli
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.engine_cmd(self.ctx, ["status"])
        self.assertIn("engine fence lease (fence_ok_at): none", out.getvalue())
        self.fence.check()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.engine_cmd(self.ctx, ["status"])
        self.assertRegex(out.getvalue(), r"engine fence lease \(fence_ok_at\): -?\d+ s old")


if __name__ == "__main__":
    unittest.main()
