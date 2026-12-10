"""Shared helpers for the U16 tests (the owner's Claude in Home Cloud: hub\\assistant.py). No tests in here.

Run from the ServerHub folder with HUB_STAGING=1 and LOCALAPPDATA/APPDATA/TEMP/TMP pointing into the unit folder:
    python -m unittest discover -s tests -p "u16_*.py" -v
Temp files: %HUB_TEST_TMP%, else <folder above ServerHub>\\_tmp\\u16tests. Ports: 19360-19369 only.
Nothing here runs the real claude: the tests use tests\\u16_fakes\\fake_claude.py, which writes the event shapes the
real Claude Code 2.1.334 wrote in the one real smoke call (tests\\u16_fakes\\real_smoke_stream.jsonl).
"""
from __future__ import annotations

import http.server
import itertools
import json
import logging
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

CODE_ROOT = Path(__file__).resolve().parent.parent
if str(CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(CODE_ROOT))

os.environ.setdefault("HUB_STAGING", "1")

from hub import config as hubconfig  # noqa: E402
from hub import log as hublog  # noqa: E402

FAKES = Path(__file__).resolve().parent / "u16_fakes"
FAKE_CLAUDE = FAKES / "fake_claude.py"
REAL_STREAM = FAKES / "real_smoke_stream.jsonl"

# U16 test ports (v2 H20): 19360-19369
PORT_HUB = 19360
PORT_APP = 19361            # a dummy app answering GET /api/status
PORT_HUB2 = 19363

_n = itertools.count(1)


def tmp_base() -> Path:
    env = os.environ.get("HUB_TEST_TMP")
    if env:
        base = Path(env)
    elif hubconfig.is_live_home(CODE_ROOT):
        base = Path(tempfile.gettempdir()) / "homecloud-u16tests"
    else:
        base = CODE_ROOT.parent / "_tmp" / "u16tests"
    base.mkdir(parents=True, exist_ok=True)
    return base


def fresh_dir(name: str) -> Path:
    d = tmp_base() / f"{name}-{os.getpid()}-{next(_n)}"
    if d.exists():
        shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True)
    return d


def remove_dir(d) -> None:
    hublog.close()
    if not logging.getLogger("hub").handlers:
        logging.getLogger("hub").addHandler(logging.NullHandler())
    for _ in range(10):
        shutil.rmtree(d, ignore_errors=True)
        if not Path(d).exists():
            return
        time.sleep(0.3)


def wait_until(fn, timeout: float = 15.0, interval: float = 0.05):
    end = time.time() + timeout
    while True:
        v = fn()
        if v or time.time() >= end:
            return v
        time.sleep(interval)


def quiet() -> None:
    logging.getLogger("hub").setLevel(logging.CRITICAL)


def make_ctx(home, conf: dict | None = None):
    """A test-instance ctx (no server, no threads)."""
    from hub import core
    from hub.testkit import FakeST
    ctx = core.build_ctx(home, test=True, overrides=conf, st=FakeST(), log_stderr=False)
    for d in ctx.paths.tree():
        d.mkdir(parents=True, exist_ok=True)
    return ctx


def pid_alive(pid: int) -> bool:
    """True while the process exists and has not exited (never signals it)."""
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    k32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    k32.CloseHandle.argtypes = (wintypes.HANDLE,)
    h = k32.OpenProcess(0x1000, False, int(pid))
    if not h:
        return False
    try:
        code = wintypes.DWORD()
        return bool(k32.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259
    finally:
        k32.CloseHandle(h)


def kill_pids(pids) -> None:
    """Clean-up: end processes this test started (by pid, only if still alive)."""
    import subprocess
    for pid in pids:
        if pid and pid_alive(pid):
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True)


def read_calls(fake_dir) -> list:
    p = Path(fake_dir) / "calls.jsonl"
    if not p.is_file():
        return []
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]


def argval(argv: list, name: str):
    return argv[argv.index(name) + 1] if name in argv else None


class StatusApp:
    """A dummy app on 127.0.0.1:<port> answering GET /api/status with `payload`; counts the requests."""

    def __init__(self, port: int, payload: dict):
        self.port = port
        self.payload = payload
        self.hits: list = []
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                outer.hits.append((self.command, self.path))
                data = json.dumps(outer.payload).encode("utf-8")
                self.send_response(200 if self.path == "/api/status" else 404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                outer.hits.append((self.command, self.path))
                self.send_response(405)
                self.end_headers()

            def log_message(self, *a):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", port), H)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        return False


def port_free(port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()
