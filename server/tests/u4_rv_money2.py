"""Review fix money-2: after a PC claimed the engine, `hub.py engine on` refuses until that PC released the claim
(python -m app.engine unclaim writes released_at per app), unless --force; a released claim does not fence asus."""
from __future__ import annotations

import contextlib
import io
import json
import time
import unittest

from u4_support import fresh_dir, make_ctx, remove_dir

from hub import cli
from hub.fence import Fence, open_apps


def claim_doc(apps: dict) -> dict:
    return {"schema": 1, "machine": "HOME-PC", "machine_guid": "x", "name": "home-pc", "apps": apps,
            "updated_at": time.time()}


class EngineOnAfterClaim(unittest.TestCase):
    def setUp(self):
        self.home = fresh_dir("rv-money2")
        self.ctx = make_ctx(self.home)
        self.ctx.marker.write({"reverse-trading": r"C:\stage\RT", "hankotrade": r"C:\stage\Hanko"})
        self.fence = Fence(self.ctx)
        self.ctx.fence = self.fence
        self.claim = self.ctx.paths.claim_file

    def tearDown(self):
        remove_dir(self.home)

    def write_claim(self, obj):
        self.claim.parent.mkdir(parents=True, exist_ok=True)
        self.claim.write_bytes(obj if isinstance(obj, bytes) else json.dumps(obj).encode())

    def engine(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli.engine_cmd(self.ctx, list(args))
        return rc, out.getvalue()

    def enabled(self):
        return self.ctx.marker.read()["enabled"]

    def alarm(self, key):
        return {a["key"]: a for a in self.ctx.alarms.list()}.get(key)

    def test_engine_on_refused_until_released(self):
        self.write_claim(claim_doc({"reverse-trading": {"root": r"C:\pc\RT", "claimed_at": 1.0}}))
        self.fence.check()
        self.assertIs(self.enabled(), False)
        self.assertIn("unclaim", self.alarm("engine-claim")["text"])
        rc, out = self.engine("on")
        self.assertEqual(rc, 1, out)
        self.assertIn("unclaim", out)
        self.assertIs(self.enabled(), False, "engine on must not enable asus while home-pc still claims")
        # home-pc steps down: python -m app.engine unclaim writes released_at
        self.write_claim(claim_doc({"reverse-trading": {"root": r"C:\pc\RT", "claimed_at": 1.0,
                                                        "released_at": 2.0}}))
        self.fence.check()
        self.assertIsNone(self.alarm("engine-claim"))
        self.assertIsNotNone(self.alarm("engine-standby"))            # still off until the owner says so
        self.assertIs(self.enabled(), False)
        rc, out = self.engine("on")
        self.assertEqual(rc, 0, out)
        self.assertIs(self.enabled(), True)
        self.fence.check()
        self.assertEqual([a["key"] for a in self.ctx.alarms.list()], [])

    def test_force_overrides_with_a_warning(self):
        self.write_claim(claim_doc({"reverse-trading": {"root": r"C:\pc\RT", "claimed_at": 1.0}}))
        self.fence.check()
        rc, out = self.engine("on", "--force")
        self.assertEqual(rc, 0, out)
        self.assertIn("TWO ENGINES", out)
        self.assertIs(self.enabled(), True)

    def test_partly_released_and_garbled_claims_stay_active(self):
        # each app carries its folder ("root"), as app.engine claim writes it (claims without it are invalid since
        # the review's claim validation, u4_rv_lease.py)
        self.write_claim(claim_doc({"reverse-trading": {"root": r"C:\pc\RT", "claimed_at": 1.0, "released_at": 2.0},
                                    "hankotrade": {"root": r"C:\pc\Hanko", "claimed_at": 1.0}}))
        self.assertEqual(open_apps(self.claim.read_bytes()), ["hankotrade"])
        self.fence.check()
        self.assertEqual(self.engine("on")[0], 1)
        for raw in (b"\x00garbled", json.dumps({"machine": "home-pc", "app": "reverse-trading"}).encode(),
                    json.dumps(claim_doc({})).encode()):
            self.write_claim(raw)
            self.assertTrue(open_apps(raw), raw)
            self.assertEqual(self.engine("on")[0], 1, raw)
        self.assertIs(self.enabled(), False)

    def test_released_claim_never_fences(self):
        self.write_claim(claim_doc({"reverse-trading": {"claimed_at": 1.0, "released_at": 2.0}}))
        self.fence.check()
        self.assertIs(self.enabled(), True)
        self.assertIsNone(self.alarm("engine-claim"))
        self.assertEqual(self.engine("on")[0], 0)

    def test_no_claim_engine_on_works(self):
        self.ctx.marker.set(enabled=False, standby_reason="test")
        rc, out = self.engine("on")
        self.assertEqual(rc, 0, out)
        self.assertIs(self.enabled(), True)


if __name__ == "__main__":
    unittest.main()
