"""Shared helpers for the U5 tests (no tests in here).

Run from the ServerHub folder (the runner script ..\\run_u5_tests.ps1 sets the environment):
    set HUB_STAGING=1 and LOCALAPPDATA/APPDATA/TEMP/TMP to folders inside the unit folder
    python -m unittest discover -s tests -p "u5_test_*.py" -v
Temp files: %HUB_TEST_TMP% or <unit>\\_tmp\\u5tests. Ports: hub 18850-18858, dummy apps 18800-18809 (T4),
private launcher lock 9701, T5 app copies 18910-18912 and their gate test ports 18913-18915.
"""
from __future__ import annotations

import http.server
import itertools
import json
import os
import shutil
import sys
import threading
import time
from pathlib import Path

CODE_ROOT = Path(__file__).resolve().parent.parent
if str(CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(CODE_ROOT))
os.environ.setdefault("HUB_STAGING", "1")

from u4_support import (PYTHON, make_ctx, port_free, quiet_logging, remove_dir,  # noqa: E402,F401
                        wait_until)
from hub import config as hubconfig  # noqa: E402
from hub.testkit import FakeST  # noqa: E402

UNIT_ROOT = CODE_ROOT.parent
TESTDATA = CODE_ROOT / "testdata" / "u5"
DUMMY = TESTDATA / "dummy_app"
_n = itertools.count(1)


def tmp_base() -> Path:
    env = os.environ.get("HUB_TEST_TMP")
    base = Path(env) / "u5" if env else UNIT_ROOT / "_tmp" / "u5tests"
    if hubconfig.is_live_home(CODE_ROOT):
        raise RuntimeError("U5 tests never run inside the live ServerHub")
    base.mkdir(parents=True, exist_ok=True)
    return base


def fresh_dir(name: str) -> Path:
    d = tmp_base() / f"{name}-{os.getpid()}-{next(_n)}"
    if d.exists():
        shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True)
    return d


# ---- fakes of other units' modules (addendum H5 contracts) ---------------------------------------------------------

class FakeChat:
    """ctx.chat: post(sender, kind, text, choices=None, reply_to=None) -> dict."""

    def __init__(self):
        self.posts = []

    def post(self, sender, kind, text, choices=None, reply_to=None):
        self.posts.append({"from": sender, "kind": kind, "text": text, "choices": choices})
        return {"ok": True, "seq": len(self.posts)}


class FakeDoctor:
    """ctx.doctor: trigger(issue_key, summary, context) -> bool."""

    def __init__(self):
        self.triggers = []

    def trigger(self, issue_key, summary, context):
        self.triggers.append((issue_key, summary, context))
        return True

    def status(self):
        return {"running": False}


class FakeAgents:
    """ctx.agents (H5): the deployer does not need it; present so modules that look it up find the H5 shape."""

    def list(self):
        return []

    def get(self, device_id):
        return None


class NeedST(FakeST):
    """FakeST whose /rest/db/need returns `need_items[fid]` ([{"name","size"}]) page by page."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.need_items: dict = {}

    def need(self, fid, page=None, perpage=None):
        self._rec("need", fid)
        items = list(self.need_items.get(fid, []))
        page, perpage = int(page or 1), int(perpage or 100)
        chunk = items[(page - 1) * perpage: page * perpage]
        return {"progress": chunk[:1], "queued": chunk[1:2], "rest": chunk[2:], "page": page, "perpage": perpage}


class Clock:
    def __init__(self, offset: float = 0.0):
        self.offset = offset

    def __call__(self) -> float:
        return time.time() + self.offset


class Health:
    """Injected http_get for in-process deployer tests: answers (status, data, err) from `self.reply`."""

    def __init__(self):
        self.reply = (200, {"ok": True, "started": time.time() + 3600}, "")
        self.calls = []

    def __call__(self, port, path, timeout=5.0):
        self.calls.append((port, path))
        r = self.reply(port, path) if callable(self.reply) else self.reply
        return r


# ---- configs and apps ---------------------------------------------------------------------------------------------

def base_conf(**deploy) -> dict:
    d = {"autorun": False, "poll_s": 0.05, "health_window_s": 2, "crashloop_s": 30, "crashloop_down_s": 1,
         "missing_grace_s": 0.5, "retire_wait_s": 0.2, "backport_quiet_s": 0, "status_every_s": 0,
         "housekeeping_s": 10 ** 9, "rescan_s": 10 ** 9, "take_alert_s": 3600, "take_timeout_s": 3600,
         "bootstrap_quiet_s": 0}
    d.update(deploy)
    return {"ports": {"hub": 0, "new_min": 18800, "new_max": 18809, "reserved": [18800, 18801]}, "deploy": d}


def copy_dummy(dst: Path, manifest: dict | None = None, version: str = "1", mode: str = "",
               failing_test: bool = False, broken: bool = False) -> Path:
    """The dummy app at dst with server-app.json; VERSION/MODE rewritten."""
    dst = Path(dst)
    if not dst.exists():
        shutil.copytree(DUMMY, dst, ignore=shutil.ignore_patterns("__pycache__"))
    set_version(dst, version, mode)
    m = {"schema": 1, "id": "weather-board", "name": dst.name, "run": ["{python}", "server.py", "--port", "{port}"],
         "port": "auto", "health": "/", "headers": [], "requirements": None, "test":
             ["{python}", "-m", "unittest", "discover", "-s", "tests"], "import_check": None, "deploy": "auto",
         "restart": "kill", "trades": False, "protected": False, "quiet_s": 0}
    m.update(manifest or {})
    (dst / "server-app.json").write_text(json.dumps(m, indent=2) + "\n", encoding="utf-8")
    if failing_test:
        (dst / "tests" / "test_fail.py").write_text(
            "import unittest\n\nclass F(unittest.TestCase):\n    def test_fails(self):\n"
            "        self.assertEqual(1, 2)\n", encoding="utf-8")
    if broken:
        (dst / "app_broken.py").write_text("def x(:\n    pass\n", encoding="utf-8")
    return dst


def set_version(app: Path, version: str, mode: str = "") -> None:
    p = Path(app) / "server.py"
    lines = p.read_text(encoding="utf-8").splitlines()
    out = []
    for line in lines:
        if line.startswith("VERSION = "):
            line = f'VERSION = "{version}"'
        elif line.startswith("MODE = "):
            line = f'MODE = "{mode}"'
        out.append(line)
    p.write_text("\n".join(out) + "\n", encoding="utf-8")
    t = time.time()
    os.utime(p, (t, t))


def age(root: Path, seconds: float) -> None:
    """Make every file under root `seconds` old (as if the last edit on the PC was that long ago)."""
    t = time.time() - seconds
    for dirpath, _dirs, files in os.walk(root):
        for f in files:
            os.utime(os.path.join(dirpath, f), (t, t))


class ErrorLog:
    """Collects ERROR records of the "hub" loggers (tests assert that none were logged unexpectedly)."""

    def __init__(self):
        import logging
        self.records = []
        outer = self

        class H(logging.Handler):
            def emit(self, record):
                outer.records.append(record.getMessage()[:2000])
        self.h = H(level=logging.ERROR)
        self.logger = logging.getLogger("hub")
        self.logger.setLevel(logging.ERROR)
        self.logger.addHandler(self.h)

    def close(self):
        self.logger.removeHandler(self.h)


def deployer(ctx, health: Health | None = None, clock=None, disk_gb: float = 100.0, pid_on=None):
    from hub.deploy import Deployer
    d = Deployer(ctx, now=clock or time.time, http_get_fn=health or Health(), disk_free=lambda p: disk_gb,
                 pid_on=pid_on or (lambda port: None), listening_fn=lambda port: False)
    ctx.deploy = d
    return d


def settle(d, rounds: int = 6, pause: float = 0.05) -> None:
    """tick + run the queue a few times (an in-process stand-in for the 5 s loop and the worker)."""
    for _ in range(rounds):
        d.tick()
        d.run_pending()
        time.sleep(pause)


class JsonServer:
    """A tiny 127.0.0.1 JSON server (status code + body set by the test)."""

    def __init__(self, port: int):
        self.status = 200
        self.body = {"ok": True}
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                raw = json.dumps(outer.body).encode()
                self.send_response(outer.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *a):
                pass
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), H)
        self.t = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.t.start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()
