"""U17 end to end: a real hub process updates its own code, restarts, and keeps or undoes the update by itself.

Layout like the live install, in a temp folder whose name has spaces: "live hub\\" holds the code AND is the hub's home
(state\\, logs\\, hub.json); "repo\\" is the repository (server\\ + server\\tests\\, H18) with a local bare repository
"github.git" as its origin; the git used is the portable MinGit with a temp HOME. A small launcher loop in this test
starts `python "live hub\\hub.py" serve --port 19371 ...` and starts it again whenever it exits (like the real
launcher). Claude is the fake script; its plan file says what it changes in the workspace.

  1. good update: Claude adds a route GET /api/chat/e2e to hub\\chat.py -> tests pass -> it goes live, the hub exits
     with code 3, the launcher starts it again, hub.py marks it healthy, the hub commits it to the repository and
     pushes it to the bare origin, and tells the owner;
  2. broken update: Claude adds an import of a module that does not exist to hub\\chat.py (the gate's tests do not
     import the chat, so they pass) -> it goes live, the new hub's chat module fails to load, hub.py puts the
     previous version back at once and exits with 3, the restarted (old) hub posts a red card; /api/chat/e2e from
     update 1 still works and nothing was committed.
"""
from __future__ import annotations

import json
import subprocess
import threading
import time
import unittest
from pathlib import Path

import u17_support as S

from hub.testkit import http, http_json, staging_env

PORT = S.PORT_E2E
URL = f"http://127.0.0.1:{PORT}"


class Launcher:
    """Starts the hub and starts it again after every exit (1 s pause), until stop()."""

    def __init__(self, cmd, env, logdir: Path):
        self.cmd, self.env, self.logdir = cmd, env, logdir
        self.exits = []                       # (start, end, rc)
        self.proc = None
        self._stop = threading.Event()
        self.t = threading.Thread(target=self.loop, daemon=True)
        self.t.start()

    def loop(self):
        n = 0
        while not self._stop.is_set():
            n += 1
            with open(self.logdir / f"hub-run-{n}.txt", "wb") as out:
                t0 = time.time()
                self.proc = subprocess.Popen(self.cmd, env=self.env, stdin=subprocess.DEVNULL, stdout=out,
                                             stderr=subprocess.STDOUT, creationflags=S.NO_WINDOW)
                rc = self.proc.wait()
            self.exits.append((t0, time.time(), rc))
            if self._stop.wait(1.0):
                break

    def stop(self):
        self._stop.set()
        p = self.proc
        if p is not None and p.poll() is None:
            try:
                http("POST", URL + "/api/test/stop", {}, timeout=5)
                p.wait(40)
            except (OSError, subprocess.TimeoutExpired):
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True)
                p.wait(10)
        self.t.join(15)


def get(path, timeout=5):
    try:
        return http_json("GET", URL + path, timeout=timeout)
    except OSError:
        return None, None


@unittest.skipUnless(S.GIT.is_file(), f"{S.GIT} is not installed")
class EndToEndSelfUpdate(unittest.TestCase):
    def setUp(self):
        S.quiet_logging()
        if not S.port_free(PORT):
            self.skipTest(f"port {PORT} is busy")
        self.base = S.fresh_dir("u17 e2e")
        self.live = S.copy_code(self.base / "live hub")
        self.repo = S.make_repo(self.base / "repo")
        self.bare = self.base / "github.git"
        S.git_init(self.repo, self.base, self.bare)
        self.fake = S.write_fake_claude(self.base / "fake claude")
        self.plan = self.base / "plan.json"
        S.write_plan(self.plan, {"report": S.report()})
        conf = {"selfupdate": {"repo": str(self.repo), "test_patterns": ["u17_e2e_dummy*.py"]},
                "upgrades": {"claude": str(self.fake), "tick_s": 1, "max_minutes": 5},
                "tools": {"git": str(S.GIT)}}
        (self.live / "hub.json").write_text(json.dumps(conf, indent=1), encoding="utf-8")
        cmd = [S.PYTHON, str(self.live / "hub.py"), "--home", str(self.live), "--config", str(self.live / "hub.json"),
               "serve", "--port", str(PORT), "--no-reload", "--modules", "hub.chat,hub.upgrades",
               "--services", "fence"]
        env = staging_env(self.base / "env", {"HUB_SELFUPDATE_HEALTH_S": "40",
                                              "U17_FAKE_CLAUDE_PLAN": str(self.plan)})
        self.launcher = Launcher(cmd, env, self.base)

    def tearDown(self):
        self.launcher.stop()
        S.wait_until(lambda: S.port_free(PORT), 30)
        S.remove_dir(self.base)

    # helpers
    def chat(self):
        st, body = get("/api/chat")
        return body["messages"] if st == 200 else []

    def wait(self, fn, timeout, what):
        v = S.wait_until(fn, timeout=timeout, interval=0.5)
        if not v:
            runs = sorted(self.base.glob("hub-run-*.txt"))
            tail = runs[-1].read_text(encoding="utf-8", errors="replace")[-3000:] if runs else ""
            log = self.live / "logs" / "selfupdate.log"
            self.fail(f"timed out waiting for {what}; exits {self.launcher.exits};\nselfupdate.log:\n"
                      f"{log.read_text(encoding='utf-8') if log.is_file() else '-'}\nlast hub output:\n{tail}")
        return v

    def history(self):
        d = self.live / "state" / "selfupdate" / "history"
        return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(d.glob("*.json"))] if d.is_dir() else []

    def pending(self):
        p = self.live / "state" / "selfupdate" / "pending.json"
        return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else None

    def commits(self):
        return S.git(["log", "--format=%an|%s"], self.bare, self.base).splitlines()

    def check_now(self):
        st, body = http_json("POST", URL + "/api/upgrades/check", {})
        self.assertEqual(st, 200, body)
        self.assertTrue(body["started"], body)

    def test_good_update_goes_live_and_broken_update_is_rolled_back(self):
        self.wait(lambda: get("/api/ping")[0] == 200, 60, "the first hub")
        self.assertEqual(get("/api/chat/e2e")[0], 404)
        self.assertEqual(len(self.commits()), 1)

        # ---- 1. a good update ----------------------------------------------------------------------------------
        S.write_plan(self.plan, {"edits": [S.CHAT_ROUTE_EDIT],
                                 "report": S.report([{"id": "chat-e2e-route", "class": "hub-code",
                                                      "title": "Chat e2e route", "plain": "Adds a tiny check page.",
                                                      "benefit": "test", "risk": "low", "implemented": True,
                                                      "files": ["server/hub/chat.py"]}],
                                                    [{"full_name": "syncthing/syncthing", "stars": 70000,
                                                      "topic": "sync", "why": "used"}])})
        self.check_now()
        self.wait(lambda: any(rc == 3 for _s, _e, rc in self.launcher.exits), 180, "the hub to exit with 3")
        st, body = self.wait(lambda: (lambda r: r if r[0] == 200 else None)(get("/api/chat/e2e")), 90,
                             "the new route")
        self.assertEqual(body, {"ok": True, "e2e": "u17"})
        h = self.wait(lambda: [x for x in self.history() if x.get("state") == "healthy"], 90, "healthy + finish")[0]
        self.assertIsNone(self.pending())
        self.assertEqual(h["changed"], ["hub/chat.py"])
        self.assertTrue(h["commit_result"]["committed"] and h["commit_result"]["pushed"], h["commit_result"])
        self.assertEqual(self.commits()[0], "Home Cloud|Home Cloud upgrade: Chat e2e route")
        self.assertIn("/api/chat/e2e", (self.repo / "server" / "hub" / "chat.py").read_text(encoding="utf-8"))
        texts = [m["text"] for m in self.chat()]
        self.assertTrue(any(t.startswith("Upgrade check: 1 applied") for t in texts), texts)
        self.assertTrue(any("Home Cloud updated itself: Chat e2e route" in t and "Saved to GitHub" in t
                            for t in texts), texts)
        n_exits = len(self.launcher.exits)
        self.assertEqual([rc for _s, _e, rc in self.launcher.exits], [3])

        # ---- 2. a broken update --------------------------------------------------------------------------------
        S.write_plan(self.plan, {"edits": [S.CHAT_BROKEN_EDIT],
                                 "report": S.report([{"id": "chat-broken", "class": "hub-code",
                                                      "title": "Chat import tidy-up", "plain": "Tidies imports.",
                                                      "benefit": "test", "risk": "low", "implemented": True,
                                                      "files": ["server/hub/chat.py"]}])})
        self.check_now()
        # apply (exit 3) -> broken start: chat fails, hub.py puts the old code back (exit 3) -> old code runs
        self.wait(lambda: len(self.launcher.exits) >= n_exits + 2, 240, "apply + rollback restarts")
        self.wait(lambda: [x for x in self.history() if x.get("state") == "rolled_back"], 90, "the rollback record")
        msgs = self.wait(lambda: [m for m in self.chat() if m["kind"] == "error" and "undone" in m["text"]], 60,
                         "the red card")
        self.assertIn("Chat import tidy-up", msgs[-1]["text"])
        self.assertIn("hub.chat", msgs[-1]["text"])
        rb = [x for x in self.history() if x.get("state") == "rolled_back"][0]
        self.assertIn("import failed", rb["rollback_reason"])
        self.assertLess(rb["rolled_back_at"] - rb["applied_at"], 40)      # at once, not after the 40 s limit
        live_chat = (self.live / "hub" / "chat.py").read_text(encoding="utf-8")
        self.assertNotIn("nonexistent_module_u17", live_chat)
        self.assertIn("/api/chat/e2e", live_chat)
        self.assertEqual(get("/api/chat/e2e")[0], 200)
        st, status = get("/api/hub/status")
        self.assertTrue(status["modules"]["hub.chat"]["loaded"], status["modules"])
        failed = json.loads((self.live / "state" / "upgrades" / "failed.json").read_text(encoding="utf-8"))
        self.assertIn("chat-broken", failed)
        self.assertEqual(len(self.commits()), 2)                           # nothing committed for the broken one
        self.assertNotIn("nonexistent_module_u17",
                         (self.repo / "server" / "hub" / "chat.py").read_text(encoding="utf-8"))
        self.assertEqual([rc for _s, _e, rc in self.launcher.exits], [3, 3, 3])
        st, up = get("/api/upgrades")
        self.assertEqual([x["state"] for x in up["selfupdate"]["history"]][:2], ["rolled_back", "healthy"])


if __name__ == "__main__":
    unittest.main()
