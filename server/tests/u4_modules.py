"""U4: module loading (addendum H7 order, missing modules skipped, failures recorded), stop order, module CLI
dispatch, ctx helpers, event fan-out with FakeST. Port 18804."""
from __future__ import annotations

import importlib.abc
import importlib.util
import sys
import threading
import time
import types
import unittest

from u4_support import fresh_dir, make_ctx, remove_dir, wait_until

from hub import MODULE_ORDER, core
from hub.events import Events, parse_time
from hub.testkit import ALL_MODULES, FakeST, TestHub, http_json

PORT = 18804
ORDER: list = []


def _fake(name, start=True, fail=False, route=None, cli=None, needs_compress=False):
    m = types.ModuleType(name)

    if start:
        def start_fn(ctx):
            ORDER.append(("start", name, getattr(ctx, "compress", None) is not None))
            if fail:
                raise RuntimeError("cannot start")
            if route:
                ctx.web.add_route("GET", route, lambda req: {"module": name})
            return {"obj": name}
        m.start = start_fn

        def stop_fn(ctx):
            ORDER.append(("stop", name))
        m.stop = stop_fn
    if cli:
        m.CLI = cli
    return m


class _BrokenFinder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    """hub.files imports a dependency that does not exist."""

    def find_spec(self, fullname, path, target=None):
        if fullname == "hub.files":
            return importlib.util.spec_from_loader(fullname, self)
        return None

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        raise ModuleNotFoundError("No module named 'nonexistent_dep'", name="nonexistent_dep")


class ModuleLoading(unittest.TestCase):
    def setUp(self):
        ORDER.clear()
        self.saved = {n: sys.modules.get(n) for n in MODULE_ORDER + ("hub.legacy",)}
        sys.modules["hub.chat"] = _fake("hub.chat", route="/api/chat/ping")
        sys.modules["hub.doctor"] = _fake("hub.doctor", fail=True)
        sys.modules["hub.deploy"] = _fake("hub.deploy")
        sys.modules["hub.backport"] = _fake("hub.backport")
        sys.modules["hub.views"] = _fake("hub.views", start=False)
        sys.modules["hub.pairing"] = _fake("hub.pairing")
        # Integration: hub\agents.py (U11) and hub\massdelete.py (U5) exist now. A None entry in sys.modules makes
        # their import raise ModuleNotFoundError(name=<module>), which the loader reports as "absent".
        for n in ("hub.agents", "hub.massdelete"):
            sys.modules[n] = None
        sys.modules.pop("hub.files", None)
        self.finder = _BrokenFinder()
        sys.meta_path.insert(0, self.finder)
        self.home = fresh_dir("modules")

    def tearDown(self):
        sys.meta_path.remove(self.finder)
        for n, m in self.saved.items():
            if m is None:
                sys.modules.pop(n, None)
            else:
                sys.modules[n] = m
        remove_dir(self.home)

    def test_order_and_errors(self):
        # v2 integration (2026-12-10): the 10 v1 modules + simpleui, clouddrive, assistant, upgrades.
        # 2026-12-15: + usage (Claude's plan usage), before the two modules that feed it.
        self.assertEqual(ALL_MODULES, ("hub.agents", "hub.chat", "hub.doctor", "hub.compress", "hub.deploy",
                                       "hub.backport", "hub.massdelete", "hub.views", "hub.files", "hub.pairing",
                                       "hub.simpleui", "hub.clouddrive", "hub.usage", "hub.assistant", "hub.upgrades"))
        with TestHub(self.home, PORT, st=FakeST(), modules=ALL_MODULES) as th:
            mods = th.ctx.modules
            self.assertEqual(list(mods), list(MODULE_ORDER))
            self.assertEqual(mods["hub.agents"], {"loaded": False, "error": "absent"})
            self.assertEqual(mods["hub.massdelete"]["error"], "absent")
            self.assertTrue(mods["hub.chat"]["loaded"])
            self.assertEqual(mods["hub.chat"]["obj"], {"obj": "hub.chat"})
            self.assertIn("start failed: RuntimeError: cannot start", mods["hub.doctor"]["error"])
            self.assertTrue(mods["hub.compress"]["loaded"])
            self.assertIs(th.ctx.compress, mods["hub.compress"]["obj"])
            self.assertEqual(mods["hub.views"]["error"], "no start(ctx)")
            self.assertIn("import failed", mods["hub.files"]["error"])
            starts = [(n, c) for kind, n, *c in ORDER if kind == "start"]
            self.assertEqual([n for n, _ in starts], ["hub.chat", "hub.doctor", "hub.deploy", "hub.backport",
                                                      "hub.pairing"])
            self.assertEqual(dict(starts)["hub.chat"], [False])        # compress not started yet
            self.assertEqual(dict(starts)["hub.deploy"], [True])       # compress started before deploy
            st, body = th.get("/api/chat/ping")
            self.assertEqual((st, body), (200, {"module": "hub.chat"}))
            st, body = th.get("/api/storage")
            self.assertEqual(st, 200)
            self.assertIn("disk_free_gb", body)
            st, body = th.get("/api/hub/status")
            self.assertEqual(body["modules"]["hub.doctor"]["loaded"], False)
            self.assertEqual(body["modules"]["hub.chat"], {"loaded": True, "error": ""})
        stops = [n for kind, n, *_ in ORDER if kind == "stop"]
        self.assertEqual(stops, ["hub.pairing", "hub.backport", "hub.deploy", "hub.chat"])   # reverse, started only

    def test_module_cli_dispatch(self):
        calls = []
        sys.modules["hub.views"] = _fake("hub.views", start=False,
                                         cli={"views-x": lambda argv, ctx: calls.append((argv, ctx.test)) or 3})
        sys.modules["hub.deploy"].cli = lambda argv, ctx: calls.append(("deploy", argv)) or 0
        from hub import cli
        rc = cli.main(["--home", str(self.home), "views-x", "a", "--flag"])
        self.assertEqual(rc, 3)
        self.assertEqual(calls[0], (["views-x", "a", "--flag"], True))
        rc = cli.main(["hold", "--home", str(self.home), "rt"])
        self.assertEqual(rc, 0)
        self.assertEqual(calls[1], ("deploy", ["hold", "rt"]))
        self.assertEqual(cli.main(["--home", str(self.home), "no-such-command"]), 2)
        sys.modules.pop("hub.pairing")
        sys.modules["hub.pairing"] = types.ModuleType("hub.pairing")
        self.assertEqual(cli.main(["--home", str(self.home), "join-code"]), 1)   # no cli(): reported, exit 1


class CtxHelpers(unittest.TestCase):
    def setUp(self):
        self.home = fresh_dir("ctxh")
        self.ctx = make_ctx(self.home)

    def tearDown(self):
        self.ctx.stopping.set()
        for t in self.ctx._threads:
            t.join(3)
        remove_dir(self.home)

    def test_every_spawn_on_stop(self):
        ticks = []

        def tick():
            ticks.append(time.time())
            return 0.05 if len(ticks) < 3 else 10           # the return value sets the next delay
        self.ctx.every("t", 5, tick)
        self.assertTrue(wait_until(lambda: len(ticks) >= 3, 3))
        time.sleep(0.3)
        self.assertEqual(len(ticks), 3)
        boom = threading.Event()

        def crash():
            boom.set()
            raise ValueError("x")
        t = self.ctx.spawn("crash", crash)
        t.join(2)
        self.assertTrue(boom.is_set())
        self.assertFalse(t.is_alive())
        self.assertTrue(self.ctx.sleep(0) is False)
        self.ctx.stopping.set()
        self.assertTrue(self.ctx.sleep(5))
        self.assertEqual(self.ctx.logger("x").name, "hub.x")


class ReloadWatch(unittest.TestCase):
    def test_exit_on_code_change_only_when_it_compiles(self):
        home = fresh_dir("reload")
        try:
            ctx = make_ctx(home)
            hub = core.Hub(ctx, 0, services=(), modules=(), reload=False)
            f = home / "code.py"
            f.write_text("x = 1\n", encoding="utf-8")
            hub._code_files = lambda: [f]
            hub._reload_tick()                               # baseline
            f.write_text("x = (  # broken\n", encoding="utf-8")
            hub._reload_tick()                               # change seen; waits 5 s of quiet
            hub._changed_at -= 10
            hub._reload_tick()                               # does not compile: keep running
            self.assertFalse(ctx.stopping.is_set())
            f.write_text("x = 22\n", encoding="utf-8")
            hub._reload_tick()
            self.assertFalse(ctx.stopping.is_set())          # not quiet long enough yet
            hub._changed_at -= 10
            hub._reload_tick()
            self.assertTrue(ctx.stopping.is_set())
            self.assertEqual(hub.exit_code, 0)
        finally:
            remove_dir(home)


class EventFanOut(unittest.TestCase):
    def test_items_and_resync(self):
        fst = FakeST()
        home = fresh_dir("events")
        try:
            ctx = make_ctx(home, st=fst)
            ev = Events(ctx)
            fst.emit("StateChanged", {"folder": "apps", "from": "idle", "to": "scanning"})   # backlog
            items, raw, typed = [], [], []
            ev.on_item(lambda *a: items.append(a))
            ev.subscribe(lambda e: raw.append(e["type"]))
            ev.on("FolderCompletion", lambda e: typed.append(e["data"]["completion"]))
            ev._resync()
            self.assertEqual(ev.last_id, 1)                              # backlog skipped at start
            fst.emit("RemoteChangeDetected", {"folder": "apps", "path": "Reverse Trading\\app\\x.py",
                                              "action": "modified", "modifiedBy": "ABCDEFG", "type": "file"})
            fst.emit("LocalChangeDetected", {"folder": "files", "path": "Docs/a.txt", "action": "deleted",
                                             "type": "file"}, t=1_700_000_000)
            fst.emit("FolderCompletion", {"folder": "apps", "device": "X", "completion": 99.5})
            self.assertEqual(ev.poll_once(timeout=1), 3)
            self.assertEqual(items[0][:4], ("apps", "Reverse Trading/app/x.py", "modified", "ABCDEFG"))
            self.assertEqual(items[1][:4], ("files", "Docs/a.txt", "deleted", "local"))
            self.assertAlmostEqual(items[1][4], 1_700_000_000, delta=1)
            self.assertEqual(raw, ["RemoteChangeDetected", "LocalChangeDetected", "FolderCompletion"])
            self.assertEqual(typed, [99.5])
            self.assertEqual(ev.poll_once(timeout=0), 0)
            self.assertEqual(len(ev.recent(types="FolderCompletion")), 1)
            # Syncthing restarted: ids start again from 1
            fst._events.clear()
            fst._eid = 0
            fst.emit("StartupComplete", {})
            ev._resync()
            self.assertEqual(ev.last_id, 0)
            self.assertEqual(ev.poll_once(timeout=0), 1)
            self.assertEqual(ev.resyncs, 1)
        finally:
            remove_dir(home)

    def test_parse_time(self):
        import datetime as dt
        base = dt.datetime(2026, 12, 6, 9, 0, 0, tzinfo=dt.timezone.utc).timestamp()
        self.assertAlmostEqual(parse_time("2026-12-06T10:00:00.123456789+01:00"), base + 0.123456, places=5)
        self.assertAlmostEqual(parse_time("2026-12-06T09:00:00Z"), base, places=3)
        self.assertAlmostEqual(parse_time("2026-12-06T09:00:00.5Z"), base + 0.5, places=3)
        self.assertGreater(parse_time("garbage"), 1_700_000_000)

    def test_loop_in_hub(self):
        fst = FakeST()
        home = fresh_dir("events-hub")
        try:
            seen = []
            with TestHub(home, PORT, st=fst, services=("events",)) as th:
                th.ctx.events.on_item(lambda *a: seen.append(a))
                self.assertTrue(wait_until(lambda: th.ctx.events.running, 5))
                time.sleep(0.3)
                fst.emit("LocalChangeDetected", {"folder": "apps", "path": "a\\b.txt", "action": "added"})
                self.assertTrue(wait_until(lambda: seen, 5))
                self.assertEqual(seen[0][:4], ("apps", "a/b.txt", "added", "local"))
                st, body = th.get("/api/hub/status")
                self.assertTrue(body["events"]["running"])
        finally:
            remove_dir(home)


if __name__ == "__main__":
    unittest.main()
