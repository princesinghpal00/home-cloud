"""Review 2026-12-10, cross-area items from the client fixer (hub side):
money-6     an agent report's top-level "local_engines" (e.g. ["rt"]) is kept as a list of short strings; the dashboard
            shows a red card "<pc>: Reverse Trading runs as a full trading engine - only asus may trade" and the hub
            posts it in the chat once (an "error" post, so it pops up on the PCs); both go when the key goes;
dataloss-3  report folders keep "receive_only" (bool) and "receive_only_changes" (int); a devices.json review that is
            still "pending" while that folder is settled with local changes is an urgent "Needs you" card (tray
            amber + pop-up through the agent reply);
security-2  the links the hub hands out use asus's MagicDNS name (hub.public_url still wins when set).
"""
from __future__ import annotations

import json
import time
import unittest

import u11_support as S

from hub import agents as A
from hub import chat as C
from hub import pairing as P
from hub import views as V
from hub.testkit import FakeST


class Base(unittest.TestCase):
    def setUp(self):
        S.quiet()
        self.home = S.fresh_dir(self.__class__.__name__.lower())
        self.ctx = S.make_ctx(self.home, st=FakeST())
        self.clock = S.Clock(time.time())
        self.chat = C.Chat(self.ctx, self.clock)
        self.ctx.chat = self.chat
        self.ag = A.Agents(self.ctx, self.clock)
        self.ctx.agents = self.ag
        S.write_devices(self.ctx, {S.DEV1: "home-pc", S.DEV2: "laptop"})

    def tearDown(self):
        S.remove_dir(self.home)

    def rep(self, r):
        r = json.loads(json.dumps(r))
        r["at"] = r["since"] = self.clock()
        return self.ag.ingest(r)

    def set_review(self, dev, review):
        p = self.ctx.paths.devices_json
        d = json.loads(p.read_text(encoding="utf-8"))
        d["devices"][dev]["review"] = review
        p.write_text(json.dumps(d), encoding="utf-8")
        import os
        os.utime(p, ns=(time.time_ns(), time.time_ns() + 7))


class Sanitize(unittest.TestCase):
    def test_local_engines_and_receive_only_extras(self):
        r = S.report(S.DEV1, local_engines=["rt", "hanko", 7, "", "x" * 100])
        r["folders"][0].update(receive_only=True, receive_only_changes="3")
        out = A.sanitize_report(r)
        self.assertEqual(out["local_engines"][:2], ["rt", "hanko"])
        self.assertTrue(all(isinstance(k, str) and 0 < len(k) <= 32 for k in out["local_engines"]))
        self.assertIs(out["folders"][0]["receive_only"], True)
        self.assertEqual(out["folders"][0]["receive_only_changes"], 3)
        self.assertEqual(A.sanitize_report(S.report(S.DEV1, local_engines="rt"))["local_engines"], ["rt"])
        for bad in ({"rt": 1}, [], [5], None):
            self.assertNotIn("local_engines", A.sanitize_report(S.report(S.DEV1, local_engines=bad)), bad)
        r = S.report(S.DEV1)
        r["folders"][0].update(receive_only="yes", receive_only_changes=-4)
        out = A.sanitize_report(r)["folders"][0]
        self.assertNotIn("receive_only", out)
        self.assertEqual(out["receive_only_changes"], 0)
        self.assertNotIn("receive_only", A.sanitize_report(S.report(S.DEV1))["folders"][0])


class LocalEngines(Base):
    def test_card_and_one_chat_post_while_the_key_is_there(self):
        self.rep(S.report(S.DEV1))
        self.assertEqual(self.ag.needs_you(), [])
        self.rep(S.report(S.DEV1, state="error", local_engines=["rt"]))
        cards = self.ag.needs_you()
        self.assertEqual([(c["key"], c["kind"], c["level"]) for c in cards],
                         [(f"local-engine-{S.DEV1}", "local-engine", "red")])
        self.assertEqual(cards[0]["title"],
                         "home-pc: Reverse Trading runs as a full trading engine - only asus may trade")
        posts = [m for m in self.chat.recent(10) if m["from"] == "hub"]
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]["kind"], "error")
        self.assertTrue(posts[0]["text"].startswith(
            "home-pc: Reverse Trading runs as a full trading engine - only asus may trade"))
        r = self.rep(S.report(S.DEV2, "laptop"))                       # it pops up on the other PCs too
        self.assertIn(posts[0]["id"], [n["id"] for n in r["notify"]])
        for _ in range(3):                                            # no repeat while it stays
            self.rep(S.report(S.DEV1, state="error", local_engines=["rt"]))
        self.assertEqual(len([m for m in self.chat.recent(20) if m["from"] == "hub"]), 1)
        self.rep(S.report(S.DEV1))                                    # stopped: the key is gone
        self.assertEqual(self.ag.needs_you(), [])
        last = self.chat.recent(1)[0]
        self.assertEqual((last["from"], last["kind"]), ("hub", "info"))
        self.assertIn("no longer runs as a trading engine", last["text"])

    def test_two_engines_and_the_dashboard_collects_the_card(self):
        self.rep(S.report(S.DEV1, local_engines=["rt", "hanko"]))
        self.assertEqual(self.ag.needs_you()[0]["title"],
                         "home-pc: Reverse Trading and Hankotrade App run as a full trading engine - only asus may trade")
        self.ctx.modules["hub.agents"] = {"loaded": True, "error": "", "obj": self.ag}
        views = V.Views(self.ctx, self.clock)
        keys = [c["key"] for c in views.overview().get("needs_you") or []]
        self.assertIn(f"local-engine-{S.DEV1}", keys)


class ReceiveOnlyReview(Base):
    def ro_report(self, changes, state="idle", need=0):
        r = S.report(S.DEV1, state="needs_you")
        r["folders"][0].update(receive_only=True, receive_only_changes=changes, state=state, need_files=need)
        return r

    def test_pending_review_with_local_changes_is_an_urgent_need(self):
        self.set_review(S.DEV1, {"files": "pending"})
        self.rep(self.ro_report(0))
        self.assertEqual(self.ag.needs_you(), [], "first sync, nothing to review yet")
        self.rep(self.ro_report(3, state="syncing", need=5))
        self.assertEqual(self.ag.needs_you(), [], "still syncing")
        self.rep(self.ro_report(3))
        cards = self.ag.needs_you()
        self.assertEqual([c["key"] for c in cards], [f"review-{S.DEV1}-files"])
        self.assertEqual(cards[0]["title"], "home-pc: changes on this PC in Files wait for your review - use the "
                                            "tray menu Review changes")
        self.assertIn("3 changes", cards[0]["text"])
        # the dashboard snapshot makes it an urgent need: it counts in the agents' open_questions and pops up
        self.ctx.modules["hub.agents"] = {"loaded": True, "error": "", "obj": self.ag}
        views = V.Views(self.ctx, self.clock)
        self.ctx.views = views
        views.refresh()
        self.assertIn(f"review-{S.DEV1}-files", [n["key"] for n in views.urgent_needs()])
        r = self.rep(self.ro_report(3))
        self.assertGreaterEqual(r["open_questions"], 1)
        self.assertIn(f"need-review-{S.DEV1}-files", [n["id"] for n in r["notify"]])
        # the owner chose in the tray: the agent posts the result and the review is no longer pending
        self.set_review(S.DEV1, {"files": "mine-win"})
        self.assertEqual(self.ag.needs_you(), [])


class PublicUrl(Base):
    def test_default_is_the_magicdns_name(self):
        self.assertEqual(P.public_url(self.ctx), f"http://{P.DEFAULT_FQDN}:8790/")
        self.assertEqual(self.chat.public_url(), f"http://{P.DEFAULT_FQDN}:8790/#chat")
        self.assertEqual(self.ag.public_url(), f"http://{P.DEFAULT_FQDN}:8790/")
        self.assertNotIn("http://asus:", self.ag._need_url())

    def test_the_saved_tailscale_name_and_config_win(self):
        self.ctx.state.write_json_atomic(self.ctx.paths.state / "pairing.json",
                                         {"last_addresses": {"fqdn": "asus.example-tail.ts.net."}})
        self.assertEqual(P.public_url(self.ctx), "http://asus.example-tail.ts.net:8790/")
        self.ctx.state.write_json_atomic(self.ctx.paths.state / "pairing.json",
                                         {"last_addresses": {"fqdn": "asus"}})            # not a full name: ignored
        self.assertEqual(P.public_url(self.ctx), f"http://{P.DEFAULT_FQDN}:8790/")
        self.ctx.conf.update_and_save(lambda c: c.setdefault("pairing", {}).update(server_fqdn="asus.mine.ts.net"))
        self.assertEqual(P.public_url(self.ctx), "http://asus.mine.ts.net:8790/")
        self.ctx.conf.update_and_save(lambda c: c["hub"].update(public_url="http://127.0.0.1:18970"))
        self.assertEqual(P.public_url(self.ctx), "http://127.0.0.1:18970/")
        self.assertEqual(self.chat.public_url(), "http://127.0.0.1:18970/#chat")


if __name__ == "__main__":
    unittest.main()
