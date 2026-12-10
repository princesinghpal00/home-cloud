"""Shared helpers for the U11 tests (chat + doctor + agent registry). No tests in here.

Run from the ServerHub folder with HUB_STAGING=1 and LOCALAPPDATA/APPDATA/TEMP/TMP pointing into the unit folder:
    python -m unittest discover -s tests -p "u11_*.py" -v
Temp files: %HUB_TEST_TMP%, else <folder above ServerHub>\\_tmp\\u11tests. Ports: 18970-18979 only.
Nothing here runs the real claude: the doctor tests use fake "claude" scripts (tests\\u11_fakes\\*.py).
"""
from __future__ import annotations

import itertools
import json
import logging
import os
import shutil
import socket
import sys
import tempfile
import time
from pathlib import Path

CODE_ROOT = Path(__file__).resolve().parent.parent
if str(CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(CODE_ROOT))

os.environ.setdefault("HUB_STAGING", "1")

from hub import config as hubconfig  # noqa: E402
from hub import log as hublog  # noqa: E402

PYTHON = r"C:\Users\princ\AppData\Local\Programs\Python\Python312\python.exe"
FAKES = Path(__file__).resolve().parent / "u11_fakes"
HUBTOOL = CODE_ROOT / "hubtool.py"

# U11 test ports (addendum H0): 18970-18979
PORT_AGENTS = 18970
PORT_CHAT = 18971
PORT_DOCTOR = 18972
PORT_GW = 18973            # a socket bound here plays "the gateway process" (local_only peer-pid check)
PORT_HUBTOOL = 18974
PORT_E2E = 18975
PORT_REAL = 18976          # ..\verify\real_doctor_run.py (manual, real claude)
PORT_SERVE = 18977         # u11_serve.py: a real `hub.py serve` subprocess

DEV1 = "MFZWI3D-BONSGYC-YLTMRWG-C43ENR5-QXGZDMM-FZWI3DP-BONSGYC-YLTMRWA"
DEV2 = "NBSWY3D-PEB2GQ3-JNZXK4T-CMFZWI3-DPMFZWI-3DPEB2G-Q3JNZXK-4TCMFZA"
DEV3 = "ORSXG5D-FONZXG5D-UNUSED"                     # deliberately NOT a valid id
UNKNOWN = "KRUGS4Z-ANUXMZL-SQ2ZCAZ-PVY6KRU-GS4ZANU-XMZLSQ2-ZCAZPVY-6KRUGSA"

_n = itertools.count(1)


def tmp_base() -> Path:
    env = os.environ.get("HUB_TEST_TMP")
    if env:
        base = Path(env)
    elif hubconfig.is_live_home(CODE_ROOT):
        base = Path(tempfile.gettempdir()) / "homecloud-u11tests"
    else:
        base = CODE_ROOT.parent / "_tmp" / "u11tests"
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


def port_free(port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def wait_until(fn, timeout: float = 10.0, interval: float = 0.05):
    end = time.time() + timeout
    while True:
        v = fn()
        if v or time.time() >= end:
            return v
        time.sleep(interval)


class Clock:
    """An injectable clock: c() -> now; c.advance(s)."""

    def __init__(self, start: float = 1_765_030_000.0):
        self.t = float(start)

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float) -> float:
        self.t += float(s)
        return self.t


def make_ctx(home, conf: dict | None = None, st="fake"):
    """A test-instance ctx (no server, no threads)."""
    from hub import core
    from hub.testkit import FakeST
    if st == "fake":
        st = FakeST()
    ctx = core.build_ctx(home, test=True, overrides=conf, st=st, log_stderr=False)
    for d in ctx.paths.tree():
        d.mkdir(parents=True, exist_ok=True)
    return ctx


def write_devices(ctx, devices: dict, shape: str = "dict") -> Path:
    """state\\devices.json as U7 writes it (H8): name, computer, device_id, folders, seed, paired_at."""
    recs = {}
    for dev, name in devices.items():
        recs[dev] = {"name": name, "computer": name.upper(), "device_id": dev, "folders": ["files"],
                     "seed": False, "paired_at": 1765000000}
    if shape == "dict":
        data = {"devices": recs}
    elif shape == "list":
        data = {"devices": list(recs.values())}
    else:
        data = recs
    p = Path(ctx.paths.devices_json)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data), encoding="utf-8")
    # devices() caches by mtime: make sure a rewrite within the same tick is seen
    os.utime(p, ns=(time.time_ns(), time.time_ns() + next(_n)))
    return p


def report(dev: str, name: str = "home-pc", **kw) -> dict:
    """An H3 report with the H11 progress fields."""
    r = {"device_id": dev, "name": name, "computer": name.upper(), "agent_version": "1.0.0", "at": time.time(),
         "state": "idle", "detail": "All synced", "since": time.time() - 100,
         "syncthing": {"running": True, "version": "v2.1.7", "uptime_s": 3600, "server_connected": True},
         "folders": [{"id": "files", "state": "idle", "need_files": 0, "need_bytes": 0, "server_completion": 100.0,
                      "pull_errors": 0, "error": "",
                      "upload": {"need_items": 0, "need_bytes": 0, "need_deletes": 0, "pct": 100.0},
                      "download": {"need_items": 0, "need_bytes": 0, "pct": 100.0}}],
         "errors": [], "disk_free_gb": {"C:": 120.5},
         "progress": {"upload_items": 0, "upload_bytes": 0, "upload_pct": 100.0, "upload_rate_bps": 0,
                      "upload_eta_s": None, "download_items": 0, "download_bytes": 0, "download_pct": 100.0,
                      "download_rate_bps": 0, "download_eta_s": None}}
    r.update(kw)
    return r


def uploading(dev: str, name: str = "home-pc", items: int = 12, need: int = 38_000_000, pct: float = 72.4,
              rate=2_500_000, eta=15) -> dict:
    r = report(dev, name, state="syncing", detail=f"Uploading {items} files - 38 MB left")
    r["folders"][0].update(state="idle", server_completion=pct,
                           upload={"need_items": items, "need_bytes": need, "need_deletes": 0, "pct": pct})
    r["progress"].update(upload_items=items, upload_bytes=need, upload_pct=pct, upload_rate_bps=rate,
                         upload_eta_s=eta)
    return r


def quiet() -> None:
    logging.getLogger("hub").setLevel(logging.CRITICAL)


def pid_alive(pid: int) -> bool:
    """True while the process exists and has not exited (never signals it: os.kill(pid, 0) would KILL on Windows)."""
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    k32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    k32.CloseHandle.argtypes = (wintypes.HANDLE,)
    h = k32.OpenProcess(0x1000, False, int(pid))            # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    try:
        code = wintypes.DWORD()
        return bool(k32.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259   # STILL_ACTIVE
    finally:
        k32.CloseHandle(h)


def kill_pids(pids) -> None:
    """Clean-up for the hang test: end processes this test started (by pid, only if still alive)."""
    import subprocess
    for pid in pids:
        if pid and pid_alive(pid):
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True)
