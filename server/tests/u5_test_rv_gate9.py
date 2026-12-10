"""Review 2026-12-10, cross-area (money-3, hub side): deploy gate 9 runs one engine-fence pass right before
`python -m app.engine check`, so Reverse Trading's lease (engine.json fence_ok_at) is fresh; when the check still says
"unknown" because of fence_ok_at, the deploy is blocked with "the hub's engine fence has not confirmed yet (<the
fence's own reason>)" instead of the generic "mode unknown, not engine" (blocked, not waiting: no retry churn, and the
reason stays on the card until Deploy now or the next change tries again)."""
from __future__ import annotations

import json
import unittest

from u5_support import age, copy_dummy, settle
from u5_test_pipeline import Base

ENGINE = '''import json, sys
mode, why = {mode!r}, {why!r}
print(json.dumps({{"mode": mode, "why": why}}))
sys.exit(0 if mode == "engine" else 1)
'''


class Gate9FencePass(Base):
    def trader(self, mode: str, why: str) -> dict:
        app = copy_dummy(self.ws / "Trader", manifest={"id": "trader", "trades": True,
                                                       "guard": {"files": ["server.py"], "regex": {}}})
        (app / "tests" / "test_engine_guard.py").write_text("import unittest\n", encoding="utf-8")
        (app / "app").mkdir(exist_ok=True)
        (app / "app" / "__init__.py").write_text("", encoding="utf-8")
        (app / "app" / "engine.py").write_text(ENGINE.format(mode=mode, why=why), encoding="utf-8")
        age(app, 3600)
        settle(self.d, 2)
        self.d.set_app("trader", allow_trading=True)
        self.d.apply_command("deploy", "trader", {"approve": True})
        settle(self.d, 3)
        return self.state("trader")

    def test_unknown_for_want_of_the_lease_names_the_fence(self):
        self.ctx.marker.write({"trader": str(self.live("trader"))})
        self.assertNotIn("fence_ok_at", self.ctx.marker.read())
        st = self.trader("unknown", "waiting for the Server Hub to confirm that no other PC took over the trading "
                                    "engine (engine.json has no fence_ok_at yet)")
        self.assertEqual(st["state"], "blocked", st)
        self.assertIn("the hub's engine fence has not confirmed yet", st["reason"])
        self.assertNotIn("not engine", st["reason"])
        self.assertIn("fence_ok_at", self.ctx.marker.read(), "gate 9 ran a fence pass before the check")
        self.assertFalse(self.live("trader").exists())
        rec = self.deploys("trader")[-1]
        self.assertTrue(any(s["name"] == "engine pre-check" and not s["ok"]
                            and "engine fence" in str(s.get("detail") or s.get("text") or s) for s in rec["steps"]))

    def test_the_reason_is_the_fences_own_when_it_cannot_confirm(self):
        self.ctx.marker.write({"trader": str(self.live("trader"))})
        self.ctx.paths.claim_file.parent.mkdir(parents=True, exist_ok=True)
        self.ctx.paths.claim_file.write_bytes(b"\x00garbled")
        st = self.trader("unknown", "... (engine.json has no fence_ok_at yet)")
        self.assertEqual(st["state"], "blocked", st)
        self.assertIn("not valid", st["reason"])
        self.assertNotIn("fence_ok_at", self.ctx.marker.read())

    def test_another_unknown_is_still_blocked(self):
        st = self.trader("other-copy", "this folder is not the live copy on the server")
        self.assertEqual(st["state"], "blocked", st)
        self.assertIn("engine pre-check says mode other-copy", st["reason"])

    def test_engine_passes_gate_9(self):
        self.ctx.marker.write({"trader": str(self.live("trader"))})
        self.trader("engine", "engine")
        rec = self.deploys("trader")[-1]
        steps = {s["name"]: s["ok"] for s in rec["steps"]}
        self.assertTrue(steps.get("engine pre-check"), json.dumps(rec["steps"])[:2000])


if __name__ == "__main__":
    unittest.main()
