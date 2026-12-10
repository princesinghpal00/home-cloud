"""Shared helpers for the U4 tests (no tests in here).

Run all U4 tests from the ServerHub folder:
    set HUB_STAGING=1 (and LOCALAPPDATA/APPDATA/TEMP/TMP to temp folders)
    python -m unittest discover -s tests -p "u4_*.py" -v
Temp files go to %HUB_TEST_TMP%, else <folder above ServerHub>\\_tmp\\u4tests (never the live ServerHub).
Ports: 18800-18899 except 18895 (reserved for U7); real Syncthing on 18383 (GUI) / 18000 (listen).
"""
from __future__ import annotations

import itertools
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

os.environ.setdefault("HUB_STAGING", "1")          # belt and braces: the marker module refuses live writes

from hub import LIVE_HOME  # noqa: E402
from hub import config as hubconfig  # noqa: E402
from hub import log as hublog  # noqa: E402

FAKE_GUID = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
OTHER_GUID = "99999999-8888-7777-6666-555555555555"
PYTHON = r"C:\Users\princ\AppData\Local\Programs\Python\Python312\python.exe"
SYNCTHING = Path(r"C:\Users\princ\ServerBuild\_bin\syncthing.exe")
_n = itertools.count(1)


def tmp_base() -> Path:
    env = os.environ.get("HUB_TEST_TMP")
    if env:
        base = Path(env)
    elif hubconfig.is_live_home(CODE_ROOT):
        base = Path(tempfile.gettempdir()) / "homecloud-u4tests"
    else:
        base = CODE_ROOT.parent / "_tmp" / "u4tests"
    base.mkdir(parents=True, exist_ok=True)
    return base


def fresh_dir(name: str) -> Path:
    d = tmp_base() / f"{name}-{os.getpid()}-{next(_n)}"
    if d.exists():
        shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True)
    return d


def remove_dir(d) -> None:
    hublog.close()                                   # release logs\hub.log so the folder can go
    if not logging.getLogger("hub").handlers:
        logging.getLogger("hub").addHandler(logging.NullHandler())   # no "last resort" stderr noise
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


def wait_until(fn, timeout: float = 10.0, interval: float = 0.1):
    end = time.time() + timeout
    while True:
        v = fn()
        if v:
            return v
        if time.time() >= end:
            return v
        time.sleep(interval)


def quiet_logging() -> None:
    logging.getLogger("hub").setLevel(logging.CRITICAL)


def make_ctx(home, conf: dict | None = None, st="fake", guid: str = FAKE_GUID, offline: bool = False):
    """A test-instance ctx (no threads, no server) with a fake MachineGuid. st: "fake" (a FakeST), "real" (the real
    REST client from the config) or an object."""
    from hub import core
    from hub.testkit import FakeST
    if st == "fake":
        st = FakeST()
    elif st == "real":
        st = None
    ctx = core.build_ctx(home, test=True, overrides=conf, st=st, log_stderr=False, offline=offline)
    ctx.marker.guid_fn = lambda: guid
    for d in ctx.paths.tree():
        d.mkdir(parents=True, exist_ok=True)
    return ctx
