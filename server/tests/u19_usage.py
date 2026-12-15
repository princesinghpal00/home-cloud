"""Tests for hub\\usage.py (Claude's plan usage, read by the hub itself; the owner, 2026-12-15) and for
`hubtool.py usage` / the usage line of `hubtool.py status`.

Nothing here runs the real claude: the probe tests start a FAKE claude (a small .py written into the test's temp
folder, named in hub.json usage.claude) that prints what the real one printed on asus on 2026-12-15, and the other
tests inject the runner. The route tests use an in-process test hub on 127.0.0.1:19450 (19451: nothing listens).

Covered: the real rate_limit_event, extra windows under their own keys, an event without unifiedWindows, a window that
has reset, garbage that must never raise, the once-a-minute rule, one probe at a time, a failing probe (the old reading
stays, the error text is kept), the scheduler (never in a test instance without a fake; usage.probe_every_min; 0 =
off), the probe's command line / empty folder / clean environment / timeout, GET /api/usage (+ ?fresh=1), the feed
from hub\\assistant.py and hub\\upgrades.py, and the text of `hubtool.py usage [--fresh] [--json]` and `status`.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
CODE_ROOT = HERE.parent
sys.path.insert(0, str(CODE_ROOT))
os.environ.setdefault("HUB_STAGING", "1")

import hubtool as HT                          # noqa: E402
from hub import assistant as amod             # noqa: E402
from hub import core, testkit                 # noqa: E402
from hub import log as hublog                 # noqa: E402
from hub import upgrades as upmod             # noqa: E402
from hub import usage as U                    # noqa: E402

PORT_HUB = 19450
PORT_NOBODY = 19451
# Tuesday 2026-12-15 10:00 local time; the 5-hour window resets the same day 13:20, the weekly one Wednesday 20:00
T0 = time.mktime((2026, 12, 15, 10, 0, 0, 0, 0, -1))
R5 = time.mktime((2026, 12, 15, 13, 20, 0, 0, 0, -1))
R7 = time.mktime((2026, 12, 16, 20, 0, 0, 0, 0, -1))


def real_info(r5=R5, r7=R7, u5=0.23, u7=0.59, **extra) -> dict:
    """The rate_limit_info the real claude printed on asus on 2026-12-15 (reset times movable)."""
    d = {"isUsingOverage": False, "overageDisabledReason": "org_level_disabled", "overageStatus": "rejected",
         "rateLimitType": "five_hour", "resetsAt": r5, "status": "allowed",
         "unifiedWindows": {"five_hour": {"resetsAt": r5, "status": "allowed", "utilization": u5},
                            "seven_day": {"resetsAt": r7, "status": "allowed", "utilization": u7}}}
    d.update(extra)
    return d


class Clock:
    def __init__(self, start: float = T0):
        self.t = float(start)

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float) -> float:
        self.t += float(s)
        return self.t


def remove_dir(d) -> None:
    hublog.close()                            # the test hub's log file is inside
    shutil.rmtree(d, ignore_errors=True)


def make_ctx(home, conf=None):
    ctx = core.build_ctx(home, test=True, overrides=conf, st=testkit.FakeST(), log_stderr=False)
    for d in ctx.paths.tree():
        d.mkdir(parents=True, exist_ok=True)
    return ctx


FAKE_CLAUDE = r'''"""A fake `claude -p` for the usage probe: prints plan.json's lines, records how it was started."""
import json, os, sys, time
here = os.path.dirname(os.path.abspath(__file__))
plan = json.load(open(os.path.join(here, "plan.json"), encoding="utf-8"))
prompt = sys.stdin.read()
with open(os.path.join(here, "calls.jsonl"), "a", encoding="utf-8") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(), "cwd_files": os.listdir("."), "prompt": prompt,
                        "env": sorted(k for k in os.environ
                                      if k.upper().startswith(("CLAUDE", "ANTHROPIC", "AI_AGENT")))}) + "\n")
time.sleep(float(plan.get("sleep") or 0))
for line in plan.get("lines") or []:
    sys.stdout.write(json.dumps(line) + "\n")
sys.stdout.flush()
sys.stderr.write(plan.get("stderr") or "")
sys.exit(int(plan.get("exit") or 0))
'''


class FakeClaude:
    """The fake's folder: fake_claude.py, plan.json (what it prints) and calls.jsonl (how it was started)."""

    def __init__(self, folder: Path):
        self.dir = Path(folder)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "fake_claude.py"
        self.path.write_text(FAKE_CLAUDE, encoding="utf-8")
        self.ok()

    def plan(self, lines=(), exit=0, stderr="", sleep=0) -> None:
        (self.dir / "plan.json").write_text(json.dumps({"lines": list(lines), "exit": exit, "stderr": stderr,
                                                        "sleep": sleep}), encoding="utf-8")

    def ok(self, **kw) -> None:
        now = time.time()
        info = real_info(r5=int(now) + 3 * 3600, r7=int(now) + 2 * 86400, **kw)
        self.plan([{"type": "system", "subtype": "init", "model": "claude-haiku"},
                   {"type": "rate_limit_event", "rate_limit_info": info},
                   {"type": "result", "subtype": "success", "is_error": False, "result": "OK",
                    "total_cost_usd": 0.0005}])

    def calls(self) -> list:
        try:
            return [json.loads(ln) for ln in (self.dir / "calls.jsonl").read_text(encoding="utf-8").splitlines()]
        except OSError:
            return []


def run_tool(args, port=PORT_HUB, extra_env=None, timeout=120):
    env = dict(os.environ)
    for k in ("HOMECLOUD_HUB_PORT", "HOMECLOUD_RUN_ID", "HOMECLOUD_ASSISTANT_SESSION", "HOMECLOUD_UPGRADE"):
        env.pop(k, None)
    if port is not None:
        env["HOMECLOUD_HUB_PORT"] = str(port)
    env.update(extra_env or {})
    p = subprocess.run([sys.executable, str(CODE_ROOT / "hubtool.py"), *args], capture_output=True,
                       cwd=str(CODE_ROOT), env=env, timeout=timeout, creationflags=0x08000000)
    return p.returncode, p.stdout.decode("utf-8", "replace").replace("\r\n", "\n").strip()


# ---- the reading (pure) --------------------------------------------------------------------------------------------

class Reading(unittest.TestCase):
    def test_the_real_event(self):
        ev = json.loads('{"type":"rate_limit_event","rate_limit_info":{"isUsingOverage": false, '
                        '"overageDisabledReason": "org_level_disabled", "overageStatus": "rejected", '
                        '"rateLimitType": "five_hour", "resetsAt": 1797358800, "status": "allowed", '
                        '"unifiedWindows": {"five_hour": {"resetsAt": 1797358800, "status": "allowed", '
                        '"utilization": 0.23}, "seven_day": {"resetsAt": 1797469200, "status": "allowed", '
                        '"utilization": 0.59}}}}')
        r = U.merge(None, ev["rate_limit_info"], "probe", 1797350000.0)
        self.assertEqual(r["windows"], {
            "five_hour": {"pct": 23.0, "resets_at": 1797358800.0, "status": "allowed", "read_at": 1797350000.0},
            "seven_day": {"pct": 59.0, "resets_at": 1797469200.0, "status": "allowed", "read_at": 1797350000.0}})
        self.assertEqual((r["read_at"], r["seen_at"], r["source"]), (1797350000.0, 1797350000.0, "probe"))
        self.assertEqual((r["status"], r["limit_type"]), ("allowed", "five_hour"))
        self.assertEqual(r["overage"], {"status": "rejected", "using": False, "disabled_reason": "org_level_disabled"})
        self.assertEqual(r["schema"], 1)
        json.dumps(r)                                                     # plain JSON

    def test_every_window_is_kept_under_its_own_key(self):
        info = real_info()
        info["unifiedWindows"]["seven_day_overage_included"] = {"resetsAt": R7, "status": "allowed",
                                                                "utilization": 0.12}
        info["unifiedWindows"]["seven_day_opus"] = {"resetsAt": R7, "status": "allowed_warning", "utilization": 0.9}
        r = U.merge(None, info, "assistant", T0)
        self.assertEqual(sorted(r["windows"]), ["five_hour", "seven_day", "seven_day_opus",
                                                "seven_day_overage_included"])
        self.assertEqual(r["windows"]["seven_day_overage_included"]["pct"], 12.0)
        self.assertEqual(r["windows"]["seven_day_opus"]["status"], "allowed_warning")
        # a later event that names only two windows does not wipe the others (they have not reset)
        r2 = U.merge(r, real_info(u5=0.3), "probe", T0 + 600)
        self.assertEqual(r2["windows"]["five_hour"]["pct"], 30.0)
        self.assertEqual(r2["windows"]["seven_day_opus"]["pct"], 90.0)
        self.assertEqual(r2["windows"]["seven_day_opus"]["read_at"], T0)
        self.assertEqual(U.label("five_hour"), "5-hour")
        self.assertEqual(U.label("seven_day"), "weekly")
        self.assertEqual(U.label("seven_day_opus"), "weekly (opus)")
        self.assertEqual(U.label("seven_day_overage_included"), "weekly (overage included)")
        self.assertEqual(U.label("monthly_pool"), "monthly pool")

    def test_an_event_without_unified_windows_keeps_the_percentages(self):
        r = U.merge(None, real_info(), "probe", T0)
        r2 = U.merge(r, {"status": "allowed_warning", "rateLimitType": "five_hour", "resetsAt": R5}, "assistant",
                     T0 + 300)
        self.assertEqual(r2["windows"]["five_hour"], {"pct": 23.0, "resets_at": R5, "status": "allowed_warning",
                                                      "read_at": T0})
        self.assertEqual(r2["windows"]["seven_day"], r["windows"]["seven_day"])
        self.assertEqual((r2["read_at"], r2["source"]), (T0, "probe"))    # the percentages are still the probe's
        self.assertEqual((r2["seen_at"], r2["status"]), (T0 + 300, "allowed_warning"))
        # with nothing known yet: what there is (status, type, reset), no percentage, no "read" time
        r3 = U.merge(None, {"status": "allowed", "rateLimitType": "five_hour", "resetsAt": R5}, "assistant", T0)
        self.assertEqual(r3["windows"], {"five_hour": {"pct": None, "resets_at": R5, "status": "allowed",
                                                       "read_at": None}})
        self.assertIsNone(r3["read_at"])
        r4 = U.merge(None, {"status": "allowed", "rateLimitType": "five_hour"}, "assistant", T0)   # u16's fake
        self.assertEqual(r4["windows"]["five_hour"]["resets_at"], None)
        r5 = U.merge(None, {"status": "rejected"}, "assistant", T0)        # not even a type
        self.assertEqual((r5["windows"], r5["status"]), ({}, "rejected"))

    def test_a_window_that_has_reset_loses_its_percentage(self):
        r = U.merge(None, real_info(), "probe", T0)
        later = R5 + 600                                                  # the 5-hour window is over
        new_reset = later + 5 * 3600
        r2 = U.merge(r, {"status": "allowed", "rateLimitType": "five_hour", "resetsAt": new_reset}, "assistant", later)
        self.assertEqual(r2["windows"]["five_hour"], {"pct": None, "resets_at": new_reset, "status": "allowed",
                                                      "read_at": T0})
        self.assertEqual(r2["windows"]["seven_day"]["pct"], 59.0)         # the weekly one has not reset
        # an event about another window: the expired 5-hour percentage goes as well
        r3 = U.merge(r, {"status": "allowed", "rateLimitType": "seven_day", "resetsAt": R7}, "assistant", later)
        self.assertIsNone(r3["windows"]["five_hour"]["pct"])
        self.assertEqual(r3["windows"]["five_hour"]["resets_at"], R5)
        self.assertEqual(r3["windows"]["seven_day"]["pct"], 59.0)
        # a later reset time while the old one had not passed is a new window too
        r4 = U.merge(r, {"status": "allowed", "rateLimitType": "five_hour", "resetsAt": R5 + 3600}, "assistant",
                     T0 + 60)
        self.assertIsNone(r4["windows"]["five_hour"]["pct"])
        # and a fresh full reading fills it again
        r5 = U.merge(r2, real_info(r5=new_reset, u5=0.02), "probe", later + 60)
        self.assertEqual(r5["windows"]["five_hour"]["pct"], 2.0)

    def test_garbage_never_raises(self):
        base = U.merge(None, real_info(), "probe", T0)
        for info in ({"unifiedWindows": "x"}, {"unifiedWindows": {"five_hour": "x", "bad key!": {"utilization": 1},
                                                                  7: {}, "seven_day": {"utilization": "0.5"}}},
                     {"unifiedWindows": {"five_hour": {"utilization": True, "resetsAt": "soon"}}},
                     {"unifiedWindows": {"five_hour": {"utilization": float("nan")}}},
                     {"rateLimitType": 5, "status": ["x"], "resetsAt": {}}, {"rateLimitType": "x" * 100}):
            r = U.merge(base, info, "probe", T0 + 1)
            self.assertEqual(r["windows"]["five_hour"]["pct"], 23.0, info)
            self.assertEqual(r["windows"]["seven_day"]["pct"], 59.0, info)
            self.assertEqual(r["read_at"], T0, info)
        many = {"unifiedWindows": {f"w{i}": {"utilization": 0.1} for i in range(40)}}
        self.assertEqual(len(U.merge(None, many, "probe", T0)["windows"]), U.MAX_WINDOWS)
        for old in ("garbled", [], {"windows": []}, {"windows": {"five_hour": "x", "bad key": {}}, "probe": 3}):
            self.assertEqual(U.merge(old, real_info(), "probe", T0)["windows"]["five_hour"]["pct"], 23.0)
        self.assertFalse(U.note(None, "assistant"))                       # no hub running in this process: nothing


# ---- ctx.usage with an injected clock and runner ------------------------------------------------------------------

class UsageObject(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="u19-"))
        self.clock = Clock()
        self.runs = []
        self.result = {"ok": True, "error": "", "seconds": 2.0, "cost_usd": 0.0005}

    def tearDown(self):
        remove_dir(self.tmp)

    def make(self, conf=None, feed=True, name="home"):
        ctx = make_ctx(self.tmp / name, conf)
        box = {}

        def runner():
            self.runs.append(self.clock())
            if self.result.get("ok") and feed:
                box["u"].note(real_info(), "probe")
            if self.result.get("raise"):
                raise RuntimeError("the runner broke")
            return dict(self.result)

        box["u"] = U.Usage(ctx, clock=self.clock, runner=runner)
        return box["u"]

    def test_note_is_stored_whole_and_read_back(self):
        u = self.make()
        self.assertTrue(u.note(real_info(), "assistant"))
        on_disk = json.loads(u.file.read_text(encoding="utf-8"))
        self.assertEqual(u.file.name, "claude-usage.json")
        self.assertEqual(u.file.parent, Path(u.ctx.paths.state))
        self.assertEqual(on_disk, u.data)
        self.assertEqual(on_disk["windows"]["five_hour"], {"pct": 23.0, "resets_at": R5, "status": "allowed",
                                                           "read_at": T0})
        self.assertEqual(on_disk["source"], "assistant")
        self.assertEqual([p.name for p in u.file.parent.glob("*.hubtmp")], [])
        u2 = U.Usage(u.ctx, clock=self.clock)                             # a hub restart
        self.assertEqual(u2.data, u.data)
        for bad in (None, "x", [], {}, 5):
            self.assertFalse(u.note(bad, "assistant"))
        self.assertEqual(json.loads(u.file.read_text(encoding="utf-8")), on_disk)
        u.file.write_text("{ not json", encoding="utf-8")                 # a garbled file is an empty reading
        self.assertEqual(U.Usage(u.ctx, clock=self.clock).view()["windows"], {})

    def test_note_never_raises(self):
        u = self.make()
        with mock.patch.object(U._state, "write_json_atomic", side_effect=OSError("disk full")):
            self.assertFalse(u.note(real_info(), "assistant"))
        with mock.patch.object(U, "merge", side_effect=RuntimeError("boom")):
            self.assertFalse(u.note(real_info(), "assistant"))
            with mock.patch.object(U, "_current", u):
                self.assertFalse(U.note(real_info(), "assistant"))
        with mock.patch.object(U, "_current", u):
            self.assertTrue(U.note(real_info(), "upgrades"))
            self.assertEqual(u.data["source"], "upgrades")

    def test_view(self):
        u = self.make()
        v = u.view()
        self.assertEqual((v["windows"], v["order"], v["age_s"], v["stale"], v["read_at"]), ({}, [], None, True, None))
        info = real_info()
        info["unifiedWindows"]["seven_day_opus"] = {"resetsAt": R7, "status": "allowed", "utilization": 0.4}
        info["unifiedWindows"]["a_first"] = {"utilization": 0.01}
        u.note(info, "probe")
        self.clock.advance(180)
        v = u.view()
        self.assertEqual(v["order"], ["five_hour", "seven_day", "a_first", "seven_day_opus"])
        self.assertEqual((v["age_s"], v["stale"], v["now"], v["probe_every_min"]), (180, False, T0 + 180, 15))
        self.assertEqual(v["windows"]["five_hour"], {"pct": 23.0, "resets_at": R5, "status": "allowed", "read_at": T0,
                                                     "expired": False, "label": "5-hour"})
        self.clock.t = R5 + 1                                             # the 5-hour window has reset meanwhile
        v = u.view()
        self.assertEqual((v["windows"]["five_hour"]["pct"], v["windows"]["five_hour"]["expired"]), (None, True))
        self.assertEqual((v["windows"]["seven_day"]["pct"], v["windows"]["seven_day"]["expired"]), (59.0, False))
        self.assertTrue(v["stale"])                                       # more than an hour old
        self.assertEqual(u.data["windows"]["five_hour"]["pct"], 23.0)     # view() changes nothing that is stored

    def test_never_more_than_one_probe_a_minute(self):
        u = self.make()
        v = u.probe()
        self.assertEqual(len(self.runs), 1)
        self.assertEqual(v["windows"]["five_hour"]["pct"], 23.0)
        self.assertEqual(v["probe"], {"at": T0, "ok": True, "error": "", "seconds": 2.0, "cost_usd": 0.0005})
        for step in (1, 20, 38):                                          # 1 s, 21 s, 59 s after the first
            self.clock.advance(step)
            u.probe()
        self.assertEqual(len(self.runs), 1)
        self.clock.advance(1)                                             # 60 s
        u.probe()
        self.assertEqual(len(self.runs), 2)
        # the rule holds over a hub restart (the time of the last probe is in the file) and for a failed probe too
        self.result = {"ok": False, "error": "nope"}
        self.clock.advance(61)
        u.probe()
        self.assertEqual(len(self.runs), 3)
        u2 = U.Usage(u.ctx, clock=self.clock, runner=u.runner)
        self.clock.advance(30)
        u2.probe()
        self.assertEqual(len(self.runs), 3)
        self.clock.advance(30)
        u2.probe()
        self.assertEqual(len(self.runs), 4)

    def test_a_failing_probe_keeps_the_old_reading_and_records_why(self):
        u = self.make()
        u.note(real_info(), "assistant")
        before = json.loads(json.dumps(u.data))
        self.clock.advance(120)
        self.result = {"ok": False, "error": "Not logged in. Please run /login", "seconds": 0.4}
        v = u.probe()
        self.assertEqual(v["windows"]["five_hour"]["pct"], 23.0)
        self.assertEqual((v["read_at"], v["source"], v["age_s"]), (T0, "assistant", 120))
        self.assertEqual(v["probe"], {"at": T0 + 120, "ok": False, "error": "Not logged in. Please run /login",
                                      "seconds": 0.4, "cost_usd": None})
        disk = json.loads(u.file.read_text(encoding="utf-8"))
        self.assertEqual(disk["windows"], before["windows"])
        self.assertEqual(disk["probe"]["error"], "Not logged in. Please run /login")
        self.clock.advance(120)
        self.result = {"raise": True}                                     # a runner that breaks is a failed probe
        v = u.probe()
        self.assertEqual((v["probe"]["ok"], v["probe"]["error"]), (False, "RuntimeError: the runner broke"))
        self.assertEqual(v["windows"]["seven_day"]["pct"], 59.0)
        out = HT.render_usage(v)
        self.assertIn("5-hour 23% used", out)
        self.assertIn("The last check failed (0 s ago): RuntimeError: the runner broke", out)

    def test_one_probe_at_a_time(self):
        u = self.make(feed=False)
        gate, started = threading.Event(), threading.Event()
        inner = u.runner

        def slow():
            started.set()
            gate.wait(10)
            return inner()

        u.runner = slow
        threads = [threading.Thread(target=u.probe) for _ in range(4)]
        threads[0].start()
        self.assertTrue(started.wait(10))
        for t in threads[1:]:
            t.start()
        time.sleep(0.3)
        self.assertEqual(len(self.runs), 0)                               # the others wait for the running one
        gate.set()
        for t in threads:
            t.join(10)
        self.assertEqual(len(self.runs), 1)

    def test_the_scheduler(self):
        u = self.make()                                                   # a test instance, no fake named
        for _ in range(3):
            self.clock.advance(3600)
            u.tick()
        self.assertEqual(self.runs, [])                                   # never the real claude from a test instance
        self.assertIsNone(u.claude_program())
        self.assertEqual(u.run_probe(), {"ok": False, "error": "Claude Code (claude.exe) was not found on this server"})
        fake = self.tmp / "fake.py"
        fake.write_text("", encoding="utf-8")
        u = self.make({"usage": {"claude": str(fake)}}, name="home2")
        self.assertEqual(u.claude_program(), [str(u.ctx.paths.python), str(fake)])
        u.tick()                                                          # no reading yet: probe
        self.assertEqual(len(self.runs), 1)
        for _ in range(14):                                               # 14 minutes: nothing
            self.clock.advance(60)
            u.tick()
        self.assertEqual(len(self.runs), 1)
        self.clock.advance(60)                                            # 15 minutes old
        u.tick()
        self.assertEqual(len(self.runs), 2)
        self.clock.advance(14 * 60)
        u.note(real_info(), "assistant")                                  # a reading from the hub's own run counts
        self.clock.advance(60)
        u.tick()
        self.assertEqual(len(self.runs), 2)
        self.result = {"ok": False, "error": "offline"}                   # a failed try also waits a whole period
        self.clock.advance(14 * 60)
        u.tick()
        self.assertEqual(len(self.runs), 3)
        self.clock.advance(5 * 60)
        u.tick()
        self.assertEqual(len(self.runs), 3)
        self.clock.advance(10 * 60)
        u.tick()
        self.assertEqual(len(self.runs), 4)

    def test_the_scheduler_follows_hub_json(self):
        fake = self.tmp / "fake.py"
        fake.write_text("", encoding="utf-8")
        u = self.make({"usage": {"claude": str(fake), "probe_every_min": 0}})
        for _ in range(5):
            self.clock.advance(3600)
            u.tick()
        self.assertEqual(self.runs, [])                                   # 0 = no automatic probe
        self.assertEqual(u.probe()["windows"]["seven_day"]["pct"], 59.0)  # asking for one still works
        self.assertEqual(len(self.runs), 1)
        u.ctx.conf["usage"]["probe_every_min"] = 5
        self.clock.advance(4 * 60)
        u.tick()
        self.assertEqual(len(self.runs), 1)
        self.clock.advance(60)
        u.tick()
        self.assertEqual(len(self.runs), 2)
        u.ctx.conf["usage"]["probe_every_min"] = "often"                  # nonsense: the default (15)
        self.assertEqual(u.cfg("probe_every_min"), 15)

    def test_hubtool_text(self):
        u = self.make()
        self.assertEqual(HT.render_usage(u.view()),
                         "Claude usage: no reading yet (the hub reads it by itself; ask for one now with: "
                         "python hubtool.py usage --fresh)")
        self.assertEqual(HT.usage_short(u.view()), "Claude usage: no reading yet (python hubtool.py usage --fresh)")
        u.probe()
        self.clock.advance(180)
        self.assertEqual(HT.render_usage(u.view()),
                         "Claude usage (read 3 min ago by probe): 5-hour 23% used, resets 13:20; "
                         "weekly 59% used, resets Wed 20:00")
        self.assertEqual(HT.usage_short(u.view()),
                         "Claude usage: 5-hour 23%, weekly 59% used (read 3 min ago; details: python hubtool.py usage)")
        info = real_info(u7=0.85)
        info["unifiedWindows"]["seven_day_overage_included"] = {"resetsAt": R7, "status": "allowed",
                                                                "utilization": 0.12}
        u.note(info, "assistant")
        self.assertEqual(HT.render_usage(u.view()).splitlines(), [
            "Claude usage (read 0 s ago by assistant): 5-hour 23% used, resets 13:20; "
            "weekly 85% used, resets Wed 20:00",
            "  weekly (overage included): 12% used, resets Wed 20:00",
            "WARNING: the weekly window is at 85% of its limit (resets Wed 20:00)."])
        self.clock.advance(3700)                                          # older than an hour
        lines = HT.render_usage(u.view()).splitlines()
        self.assertEqual(lines[-1], "NOTE: this reading is more than an hour old (read 1 h 1 min ago); get a new one "
                                    "with: python hubtool.py usage --fresh")
        self.assertIn("older than an hour", HT.usage_short(u.view()))
        self.clock.t = R5 + 60                                            # the 5-hour window has reset
        lines = HT.render_usage(u.view()).splitlines()
        self.assertIn("5-hour no reading since it reset at 13:20; weekly 85% used, resets Wed 20:00", lines[0])
        self.assertEqual(HT.usage_short(u.view()).split(" used")[0], "Claude usage: weekly 85%, "
                                                                     "weekly (overage included) 12%")
        u.note({"status": "rejected", "rateLimitType": "seven_day", "resetsAt": R7}, "assistant")
        self.assertIn("LIMIT REACHED: the weekly limit is used up (resets Wed 20:00).", HT.render_usage(u.view()))
        self.assertEqual(HT.usage_when("x"), "?")


# ---- the probe itself, with a fake claude -------------------------------------------------------------------------

class Probe(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="u19p-"))
        self.fake = FakeClaude(self.tmp / "fake")
        self.ctx = make_ctx(self.tmp / "home", {"usage": {"claude": str(self.fake.path), "probe_timeout_s": 5}})
        self.u = U.Usage(self.ctx)

    def tearDown(self):
        remove_dir(self.tmp)

    def test_the_tiny_call(self):
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "cli", "AI_AGENT": "x",
                                          "ANTHROPIC_API_KEY": "not-a-real-key", "ANTHROPIC_BASE_URL": "http://x"}):
            v = self.u.probe()
        self.assertEqual((v["probe"]["ok"], v["probe"]["error"], v["probe"]["cost_usd"]), (True, "", 0.0005))
        self.assertEqual((v["windows"]["five_hour"]["pct"], v["windows"]["seven_day"]["pct"]), (23.0, 59.0))
        self.assertEqual((v["source"], v["status"], v["limit_type"]), ("probe", "allowed", "five_hour"))
        self.assertLessEqual(v["age_s"], 5)
        calls = self.fake.calls()
        self.assertEqual(len(calls), 1)
        c = calls[0]
        self.assertEqual(c["argv"], ["-p", "--restricted", "--tools", "", "--strict-mcp-config",
                                     "--no-session-persistence", "--output-format", "stream-json", "--verbose",
                                     "--model", "haiku"])
        self.assertEqual(c["prompt"], "Reply with the single word OK.")
        self.assertEqual(c["cwd_files"], [])                              # an empty folder ...
        self.assertFalse(Path(c["cwd"]).exists())                         # ... that is gone afterwards
        self.assertNotEqual(Path(c["cwd"]).resolve(), Path(self.ctx.paths.home).resolve())
        self.assertEqual(c["env"], [])                                    # no CLAUDE*, AI_AGENT or ANTHROPIC* variable
        self.u.probe()                                                    # within the same minute: no second call
        self.assertEqual(len(self.fake.calls()), 1)

    def test_a_reached_limit_is_still_a_reading(self):
        now = time.time()
        self.fake.plan([{"type": "rate_limit_event",
                         "rate_limit_info": real_info(r5=now + 1800, r7=now + 86400, u5=1.0, status="rejected")},
                        {"type": "result", "is_error": True, "result": "Claude AI usage limit reached|1765100000",
                         "total_cost_usd": 0}], exit=1)
        v = self.u.probe()
        self.assertEqual((v["probe"]["ok"], v["status"], v["windows"]["five_hour"]["pct"]), (True, "rejected", 100.0))

    def test_failures_keep_the_old_reading(self):
        self.u.note(real_info(r5=time.time() + 3600, r7=time.time() + 86400), "assistant")
        self.fake.plan([], exit=1, stderr="Not logged in. Please run /login\n")
        v = self.u.probe()
        self.assertEqual((v["probe"]["ok"], v["probe"]["error"]), (False, "Not logged in. Please run /login"))
        self.assertEqual((v["windows"]["five_hour"]["pct"], v["source"]), (23.0, "assistant"))
        for plan, want in (
                (dict(lines=[{"type": "result", "is_error": True, "result": "Invalid API key"}], exit=1),
                 "Invalid API key"),
                (dict(lines=[{"type": "result", "is_error": False, "result": "OK"}]),
                 "the call gave no usage reading (exit code 0)"),
                (dict(lines=["not an object", {"type": "rate_limit_event", "rate_limit_info": "x"}], exit=3),
                 "the call gave no usage reading (exit code 3)")):
            self.fake.plan(**plan)
            self.u._last_probe = 0.0
            v = self.u.probe()
            self.assertEqual((v["probe"]["ok"], v["probe"]["error"]), (False, want))
            self.assertEqual(v["windows"]["five_hour"]["pct"], 23.0)
        self.assertIn("usage probe failed: Invalid API key", Path(self.ctx.paths.hub_log).read_text("utf-8"))

    def test_a_hanging_call_is_stopped(self):
        self.fake.plan([], sleep=120)
        t0 = time.monotonic()
        v = self.u.probe()
        self.assertLess(time.monotonic() - t0, 40)
        self.assertEqual((v["probe"]["ok"], v["probe"]["error"]),
                         (False, "the call took longer than 5 s and was stopped"))

    def test_command_and_environment(self):
        self.assertEqual(U.probe_command(["c.exe"], "haiku")[-2:], ["--model", "haiku"])
        self.assertEqual(U.probe_command(["c.exe"], "bad model; rm")[-1], "haiku")
        env = U.probe_env({"PATH": "p", "CLAUDECODE": "1", "claude_code_x": "1", "AI_AGENT": "a",
                           "ANTHROPIC_API_KEY": "k", "anthropic_model": "m", "CLAUDE_CONFIG_DIR": "d",
                           "USERPROFILE": "u"})
        self.assertEqual(env, {"PATH": "p", "CLAUDE_CONFIG_DIR": "d", "USERPROFILE": "u"})
        missing = U.Usage(make_ctx(self.tmp / "home2", {"usage": {"claude": str(self.tmp / "nope.exe")}}))
        self.assertIsNone(missing.claude_program())
        self.assertIn("was not found", missing.probe()["probe"]["error"])


# ---- the route, the feeds and hubtool against a test hub ---------------------------------------------------------

class Online(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="u19o-"))
        cls.fake = FakeClaude(cls.tmp / "fake")
        cls.th = testkit.TestHub(cls.tmp / "home", PORT_HUB, st=testkit.FakeST(),
                                 modules=["hub.chat", "hub.doctor", "hub.usage"],
                                 conf={"usage": {"claude": str(cls.fake.path)}, "doctor": {"check_every_s": 3600}})
        cls.th.start()
        cls.u = cls.th.ctx.usage

    @classmethod
    def tearDownClass(cls):
        cls.th.stop()
        remove_dir(cls.tmp)

    def test_1_module_and_empty_reading(self):
        self.assertTrue(self.th.ctx.modules["hub.usage"]["loaded"])
        self.assertIs(U._current, self.u)
        self.assertIn(("GET", "/api/usage"), self.th.ctx.web.routes())
        st, d = self.th.get("/api/usage")
        self.assertEqual(st, 200)
        self.assertEqual((d["ok"], d["windows"], d["read_at"], d["stale"]), (True, {}, None, True))
        self.assertEqual(self.fake.calls(), [])                           # a plain GET never probes
        rc, out = run_tool(["usage"])
        self.assertEqual(rc, 0, out)
        self.assertIn("Claude usage: no reading yet", out)
        st, d = self.th.post("/api/usage", {})                            # read-only: there is no POST
        self.assertEqual(st, 405)

    def test_2_fresh_probes_at_most_once_a_minute(self):
        rc, out = run_tool(["usage", "--fresh"])
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"^Claude usage \(read \d+ s ago by probe\): 5-hour 23% used, resets \S+( \S+)?; "
                              r"weekly 59% used, resets \S+ \S+$")
        self.assertEqual(len(self.fake.calls()), 1)
        st, d = self.th.get("/api/usage?fresh=1")                         # the reading is younger than 60 s
        self.assertEqual((st, d["windows"]["five_hour"]["pct"], d["source"]), (200, 23.0, "probe"))
        self.assertEqual(len(self.fake.calls()), 1)
        with self.u._lock:                                                # an old reading, but a probe 10 s ago
            self.u.data["read_at"] -= 600
        self.u._last_probe = time.time() - 10
        st, d = self.th.get("/api/usage?fresh=1")
        self.assertEqual(len(self.fake.calls()), 1)
        self.assertGreaterEqual(d["age_s"], 600)
        self.u._last_probe = time.time() - 61                             # a minute later it may
        self.fake.ok(u5=0.31)
        st, d = self.th.get("/api/usage?fresh=1")
        self.assertEqual((len(self.fake.calls()), d["windows"]["five_hour"]["pct"]), (2, 31.0))
        self.assertLessEqual(d["age_s"], 5)

    def test_3_hubtool(self):
        self.u.note(real_info(r5=time.time() + 3 * 3600, r7=time.time() + 2 * 86400), "probe")
        rc, out = run_tool(["usage", "--json"])
        self.assertEqual(rc, 0, out)
        d = json.loads(out)
        self.assertEqual(sorted(d["windows"]), ["five_hour", "seven_day"])
        self.assertEqual((d["windows"]["five_hour"]["pct"], d["windows"]["seven_day"]["label"]), (23.0, "weekly"))
        self.assertNotIn("ok", d)
        for env in ({}, {"HOMECLOUD_RUN_ID": "r-20261215-120000-abcd"}, {"HOMECLOUD_ASSISTANT_SESSION": "s-u19-test"},
                    {"HOMECLOUD_UPGRADE": "1"}):                          # read-only: every Claude may look
            rc, out = run_tool(["usage"], extra_env=env)
            self.assertEqual(rc, 0, out)
            self.assertIn("5-hour 23% used", out)
        rc, out = run_tool(["status"])
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"(?m)^Claude usage: 5-hour 23%, weekly 59% used \(read \d+ s ago; details: "
                              r"python hubtool\.py usage\)$")
        for args in (["usage", "now"], ["usage", "--fresh", "--fresh"], ["usage", "--port", "1"]):
            rc, out = run_tool(args)
            self.assertEqual((rc, out), (1, "usage: usage [--fresh] [--json]"), args)
        rc, out = run_tool(["help"], port=None)
        self.assertIn("python hubtool.py usage [--fresh] [--json]", out)
        rc, out = run_tool(["usage"], port=PORT_NOBODY)
        self.assertEqual(rc, 1)
        self.assertIn("not answering", out)

    def test_4_the_hubs_own_claude_runs_feed_it(self):
        now = time.time()
        p = amod.StreamParser()
        evs = p.feed({"type": "rate_limit_event", "rate_limit_info": real_info(r5=now + 3600, r7=now + 86400, u5=0.44)})
        self.assertEqual(evs, [])                                         # "allowed": nothing to tell the owner
        self.assertEqual((self.u.data["windows"]["five_hour"]["pct"], self.u.data["source"]), (44.0, "assistant"))
        evs = p.feed({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed_warning",
                                                                      "rateLimitType": "five_hour"}})
        self.assertIn("usage limit is close", evs[0]["text"])             # the old behaviour is untouched
        self.assertEqual(self.u.data["windows"]["five_hour"]["pct"], 44.0)
        self.assertEqual(self.u.data["windows"]["five_hour"]["status"], "allowed_warning")
        self.assertEqual(p.feed({"type": "rate_limit_event", "rate_limit_info": "garbage"}), [])
        res, log = {}, self.tmp / "upgrade-run.jsonl"
        fake_self = SimpleNamespace(clock=time.time)
        upmod.Upgrades._event(fake_self, {"type": "rate_limit_event",
                                          "rate_limit_info": real_info(r5=now + 3600, r7=now + 86400, u7=0.61)},
                              res, log)
        self.assertEqual((self.u.data["windows"]["seven_day"]["pct"], self.u.data["source"]), (61.0, "upgrades"))
        upmod.Upgrades._event(fake_self, {"type": "rate_limit_event"}, res, log)       # nothing in it: no error
        self.assertFalse(log.exists())                                    # and no line in the run's log
        st, d = self.th.get("/api/usage")
        self.assertEqual((d["windows"]["seven_day"]["pct"], d["source"]), (61.0, "upgrades"))
        st, d = self.th.get("/api/tool/status")
        self.assertEqual(d["usage"]["windows"]["seven_day"]["pct"], 61.0)

    def test_5_the_app_shows_the_line(self):
        page = (CODE_ROOT / "web" / "simple" / "index.html").read_text(encoding="utf-8")
        js = (CODE_ROOT / "web" / "simple" / "app.js").read_text(encoding="utf-8")
        css = (CODE_ROOT / "web" / "simple" / "app.css").read_text(encoding="utf-8")
        self.assertIn('id="claudeUsage"', page)
        self.assertIn("'/api/usage'", js)
        self.assertIn("$('claudeUsage')", js)
        self.assertIn(".chat-usage", css)
        self.assertNotIn("fresh=1", js)                                   # the page only reads; it never starts a probe


class Stopped(unittest.TestCase):
    def test_a_stopped_hub_takes_no_more_readings(self):
        tmp = Path(tempfile.mkdtemp(prefix="u19s-"))
        try:
            with testkit.TestHub(tmp / "home", PORT_HUB, st=testkit.FakeST(), modules=["hub.usage"]) as th:
                self.assertIs(U._current, th.ctx.usage)
                self.assertTrue(U.note(real_info(), "assistant"))
            self.assertIsNone(U._current)
            self.assertFalse(U.note(real_info(), "assistant"))
        finally:
            remove_dir(tmp)


if __name__ == "__main__":
    unittest.main()
