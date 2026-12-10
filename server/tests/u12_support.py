"""Shared helpers for the U12 tests (cloud drive, hub side). No tests in here.

Run from the ServerHub folder with HUB_STAGING=1 and LOCALAPPDATA/APPDATA/TEMP/TMP/USERPROFILE inside the unit folder
(..\\run-tests.ps1 does that):
    python -m unittest discover -s tests -p "u12_*.py" -v
Temp files: %HUB_TEST_TMP% or <folder above ServerHub>\\_tmp\\u12tests. Ports: 19300-19319 only (addendum H20):
19301-19304 + 19311-19314 real Syncthing (u12_stlab), 19305-19309 in-process test hubs, 19315-19319 fake gateways.
"""
from __future__ import annotations

import hashlib
import itertools
import json
import logging
import os
import shutil
import socket
import sys
import time
from pathlib import Path

CODE_ROOT = Path(__file__).resolve().parent.parent
if str(CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(CODE_ROOT))

os.environ.setdefault("HUB_STAGING", "1")

from hub import config as hubconfig  # noqa: E402
from hub import log as hublog  # noqa: E402
from hub.st import STError  # noqa: E402
from hub.testkit import FakeST  # noqa: E402

U12_PORTS = range(19300, 19320)
HUB_PORTS = [19305, 19306, 19307, 19308, 19309]
GW_PORTS = [19315, 19316, 19317, 19318, 19319]

ASUS = "AAAAAAA-BBBBBBB-CCCCCCC-DDDDDDD-EEEEEEE-FFFFFFF-GGGGGGG-HHHHHHH"
LAPTOP = "MFZWI3D-BONSGYC-YLTMRWG-C43ENR5-QXGZDMM-FZWI3DP-BONSGYC-YLTMRWA"
HOMEPC = "NBSWY3D-PEB2GQ3-JNZXK4T-CMFZWI3-DPMFZWI-3DPEB2G-Q3JNZXK-4TCMFZA"
WORKPC = "KRUGS4Z-ANUXMZL-SQ2ZCAZ-PVY6KRU-GS4ZANU-XMZLSQ2-ZCAZPVY-6KRUGSA"
UNKNOWN = "ORSXG5D-FONZXG5-DUNUSED-AAAAAAA-BBBBBBB-CCCCCCC-DDDDDDD-EEEEEEE"

_n = itertools.count(1)


def tmp_base() -> Path:
    env = os.environ.get("HUB_TEST_TMP")
    base = Path(env) if env else CODE_ROOT.parent / "_tmp" / "u12tests"
    if hubconfig.is_live_home(CODE_ROOT):
        raise RuntimeError("U12 tests must not run from the live ServerHub folder")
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
        _rm_tree(d)
        if not Path(d).exists():
            return
        time.sleep(0.3)


def _rm_tree(d) -> None:
    """rmtree that removes junctions as links (never enters them)."""
    d = Path(d)
    if not d.exists():
        return
    for root, dirs, _files in os.walk(d, topdown=True):
        keep = []
        for name in dirs:
            p = os.path.join(root, name)
            try:
                if getattr(os.lstat(p), "st_file_attributes", 0) & 0x400:
                    os.rmdir(p)
                    continue
            except OSError:
                pass
            keep.append(name)
        dirs[:] = keep
    shutil.rmtree(d, ignore_errors=True)


def port_free(port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def pick_port(preferred) -> int:
    for p in preferred:
        assert p in U12_PORTS, p
        if port_free(p):
            return p
    raise RuntimeError(f"none of the U12 test ports {list(preferred)} is free")


def quiet() -> None:
    logging.getLogger("hub").setLevel(logging.CRITICAL)


def wait_until(fn, timeout: float = 10.0, interval: float = 0.05):
    end = time.time() + timeout
    while True:
        v = fn()
        if v or time.time() >= end:
            return v
        time.sleep(interval)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_ctx(home, conf: dict | None = None, st=None):
    """A test-instance ctx without threads or a web server."""
    from hub import core
    ctx = core.build_ctx(home, test=True, overrides=conf, st=st if st is not None else FakeST(my_id=ASUS),
                         log_stderr=False)
    for d in ctx.paths.tree():
        d.mkdir(parents=True, exist_ok=True)
    return ctx


def write_devices(ctx, recs: dict) -> Path:
    """state\\devices.json as hub.pairing writes it: {"schema": 1, "devices": {id: rec}}. recs: id -> dict with at least
    "name"; "folders" defaults to {"files": "C:\\\\Users\\\\x\\\\Home Cloud", "apps": None}."""
    out = {}
    for dev, r in recs.items():
        rec = {"name": r["name"], "computer": r["name"].upper(), "device_id": dev, "seed": False,
               "paired_at": 1765000000,
               "folders": r.get("folders", {"files": "C:\\Users\\x\\Home Cloud", "apps": None, "rt": None,
                                            "extra": {}})}
        for k in ("keep", "keep_requests"):
            if k in r:
                rec[k] = r[k]
        out[dev] = rec
    p = Path(ctx.paths.devices_json)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"schema": 1, "devices": out}), encoding="utf-8")
    os.utime(p, ns=(time.time_ns(), time.time_ns() + next(_n)))
    return p


def report(dev: str, name: str, keep=None, folders=None, **kw) -> dict:
    """An H3/H11 agent report (+ the v2 fields keep and folders[].sequence)."""
    r = {"device_id": dev, "name": name, "computer": name.upper(), "agent_version": "2.0.0", "at": time.time(),
         "state": "idle", "detail": "All synced", "since": time.time() - 100,
         "syncthing": {"running": True, "version": "v2.1.7", "uptime_s": 3600, "server_connected": True},
         "folders": folders if folders is not None else [{"id": "files", "state": "idle", "need_files": 0,
                                                           "need_bytes": 0, "server_completion": 100.0,
                                                           "pull_errors": 0, "error": "", "sequence": 10}],
         "errors": [], "disk_free_gb": {"C:": 120.5}}
    if keep is not None:
        r["keep"] = keep
    r.update(kw)
    return r


class InsyncST(FakeST):
    """FakeST plus what /api/cloud/insync reads: /rest/db/file answers (files[(folder, path)] = {...} or missing ->
    404), a configurable need list (needs[folder] = [names]) and completion sequences."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.files: dict = {}
        self.needs: dict = {}

    def get(self, path, params=None, timeout=None):
        self._rec("get", path, params)
        if path == "/rest/db/file":
            key = (params.get("folder"), params.get("file"))
            if key not in self.files:
                raise STError(404, "no such object in the index")
            return json.loads(json.dumps(self.files[key]))
        raise STError(404, f"InsyncST has no {path}")

    def need(self, fid, page=None, perpage=None):
        self._rec("need", fid, page, perpage)
        names = list(self.needs.get(fid, []))
        page, perpage = int(page or 1), int(perpage or 100)
        chunk = names[(page - 1) * perpage: page * perpage]
        return {"progress": [], "queued": [{"name": n} for n in chunk[:1]],
                "rest": [{"name": n} for n in chunk[1:]], "page": page, "perpage": perpage}


def db_file(version=("ASUS:3",), deleted=False, ignored=False, invalid=False, gversion=None) -> dict:
    loc = {"name": "x", "deleted": deleted, "ignored": ignored, "invalid": invalid, "version": list(version)}
    glob = {"name": "x", "deleted": False, "version": list(gversion if gversion is not None else version),
            "modifiedBy": "MFZWI3D"}
    return {"local": loc, "global": glob, "availability": []}
