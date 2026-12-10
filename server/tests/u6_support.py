"""Shared helpers and fakes for the U6 (dashboard) tests. No tests in here.

Run from the ServerHub folder with HUB_STAGING=1 and LOCALAPPDATA/APPDATA/TEMP/TMP inside the unit folder:
    python -m unittest discover -s tests -p "u6_*.py" -v
Temp files: %HUB_TEST_TMP% or <folder above ServerHub>\\_tmp\\u6tests. Ports: 18980-18989 only (addendum H0).

Fakes follow the addendum contracts exactly:
- H5 ctx.agents: list() -> [report + report_age_s], get(id), queue(id, action, args=None) -> id, wait_result(id, t)
- H5 ctx.chat:   post(sender, kind, text, choices=None, reply_to=None) -> dict, since(seq) -> list,
                 open_questions() -> int, answer(msg_id, choice=None, text=None) -> dict
- H5 ctx.doctor: trigger(issue_key, summary, context) -> bool, status() -> dict
- H5 routes GET /api/chat?since=, POST /api/chat/send, POST /api/chat/answer (U11 builds the real ones)
- H8 route POST /api/join/new-code and spec 7 POST /api/devices/<id>/remove (U7 builds the real ones)
"""
from __future__ import annotations

import itertools
import logging
import os
import shutil
import socket
import sys
import threading
import time
from pathlib import Path

CODE_ROOT = Path(__file__).resolve().parent.parent
if str(CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(CODE_ROOT))

os.environ.setdefault("HUB_STAGING", "1")

from hub import config as hubconfig  # noqa: E402
from hub import log as hublog  # noqa: E402
from hub.web import HttpError, json_body  # noqa: E402

PYTHON = r"C:\Users\princ\AppData\Local\Programs\Python\Python312\python.exe"
U6_PORTS = range(18980, 18990)
ASUS = "ASUSSRV-AAAAAAA-BBBBBBB-CCCCCCC-DDDDDDD-EEEEEEE-FFFFFFF-GGGGGGG"
HOME_PC = "HOMEPC2-AAAAAAA-BBBBBBB-CCCCCCC-DDDDDDD-EEEEEEE-FFFFFFF-GGGGGGG"
LAPTOP = "LAPTOP2-AAAAAAA-BBBBBBB-CCCCCCC-DDDDDDD-EEEEEEE-FFFFFFF-GGGGGGG"
WORK_PC = "WORKPC2-AAAAAAA-BBBBBBB-CCCCCCC-DDDDDDD-EEEEEEE-FFFFFFF-GGGGGGG"
UNKNOWN = "STRANGE-AAAAAAA-BBBBBBB-CCCCCCC-DDDDDDD-EEEEEEE-FFFFFFF-GGGGGGG"
_n = itertools.count(1)


def tmp_base() -> Path:
    env = os.environ.get("HUB_TEST_TMP")
    base = Path(env) if env else CODE_ROOT.parent / "_tmp" / "u6tests"
    if hubconfig.is_live_home(CODE_ROOT):
        raise RuntimeError("U6 tests must not run from the live ServerHub folder")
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
    for root, dirs, files in os.walk(d, topdown=True):
        keep = []
        for name in dirs:
            p = os.path.join(root, name)
            try:
                st = os.lstat(p)
                if getattr(st, "st_file_attributes", 0) & 0x400:
                    os.rmdir(p)                      # junction / symlink to a dir: remove the link only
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


def pick_port(preferred: list) -> int:
    """The first free port of `preferred` (all inside 18980-18989)."""
    for p in preferred:
        assert p in U6_PORTS, p
        if port_free(p):
            return p
    raise RuntimeError(f"none of the U6 test ports {preferred} is free")


def quiet_logging() -> None:
    logging.getLogger("hub").setLevel(logging.CRITICAL)


# ---- H5 fakes ------------------------------------------------------------------------------------------------------

class FakeAgents:
    """ctx.agents (H5): latest report per device + report_age_s."""

    def __init__(self):
        self.reports: dict = {}
        self.queued: list = []

    def set(self, device_id: str, report: dict, age_s: float = 5.0) -> None:
        rec = dict(report)
        rec["device_id"] = device_id
        rec["report_age_s"] = age_s
        self.reports[device_id] = rec

    def list(self) -> list:
        return [dict(r) for r in self.reports.values()]

    def get(self, device_id: str):
        r = self.reports.get(device_id)
        return dict(r) if r else None

    def queue(self, device_id: str, action: str, args=None) -> str:
        aid = f"a-{len(self.queued) + 1}"
        self.queued.append((aid, device_id, action, args))
        return aid

    def wait_result(self, action_id: str, timeout_s: float):
        return None


class FakeChat:
    """ctx.chat (H5)."""

    def __init__(self):
        self.msgs: list = []
        self._seq = 0
        self._lock = threading.Lock()

    def post(self, sender, kind, text, choices=None, reply_to=None) -> dict:
        with self._lock:
            self._seq += 1
            m = {"seq": self._seq, "id": f"m-{self._seq}", "at": int(time.time()), "from": sender, "kind": kind,
                 "text": text, "choices": list(choices or []), "answered": False, "reply_to": reply_to}
            self.msgs.append(m)
            return dict(m)

    def since(self, seq) -> list:
        with self._lock:
            return [dict(m) for m in self.msgs if m["seq"] > int(seq or 0)]

    def open_questions(self) -> int:
        with self._lock:
            return sum(1 for m in self.msgs if m["kind"] == "question" and not m["answered"])

    def answer(self, msg_id, choice=None, text=None) -> dict:
        with self._lock:
            q = next((m for m in self.msgs if m["id"] == msg_id and m["kind"] == "question"), None)
            if q is None:
                raise KeyError("no such question")
            q["answered"] = True
        return self.post("owner", "answer", choice if choice is not None else (text or ""), reply_to=msg_id)


class FakeDoctor:
    """ctx.doctor (H5)."""

    def __init__(self):
        self.running = False
        self.issue = ""
        self.since = 0
        self.triggers: list = []

    def trigger(self, issue_key, summary, context) -> bool:
        self.triggers.append((issue_key, summary, context))
        return True

    def status(self) -> dict:
        return {"running": self.running, "issue": self.issue, "since": self.since}


class FakeCompress:
    """ctx.compress (U4 H6 interface, only what the dashboard reads)."""

    def overview_block(self) -> dict:
        return {"disk_free_gb": 181.2, "cloud_logical_gb": 12.4, "cloud_on_disk_gb": 8.5, "saved_pct": 31,
                "measured_at": int(time.time()) - 3600}

    def storage(self) -> dict:
        b = self.overview_block()
        b.update(files=48211, versions_gb=1.7, dirs=[{"path": "C:\\Users\\princ\\Cloud", "logical_gb": 12.4,
                                                     "on_disk_gb": 8.5, "files": 48211}],
                 lzx={"enabled": True, "window": ["03:30", "06:00"], "files_done": 30120, "last_run": 0,
                      "running": False}, last_pass=0, enabled=True, running=False)
        return b


def install_fakes(ctx, routes: bool = True) -> dict:
    """Put the H5 fakes on ctx (agents/chat/doctor/compress) and, optionally, register fake routes with the exact
    H5/H8 shapes. Returns the fakes plus 'joins' / 'removed' records."""
    f = {"agents": FakeAgents(), "chat": FakeChat(), "doctor": FakeDoctor(), "compress": FakeCompress(),
         "joins": [], "removed": [], "app_posts": []}
    ctx.agents, ctx.chat, ctx.doctor, ctx.compress = f["agents"], f["chat"], f["doctor"], f["compress"]
    if not routes:
        return f
    web = ctx.web
    chat, doctor = f["chat"], f["doctor"]

    def chat_get(req):
        try:
            since = int(req.query.get("since") or 0)
        except ValueError:
            raise HttpError(400, "since must be a number")
        msgs = chat.since(since)
        return 200, {"messages": msgs, "open_questions": chat.open_questions(),
                     "last_seq": max([m["seq"] for m in chat.since(0)] or [0]), "doctor": doctor.status()}

    def chat_send(req):
        b = json_body(req)
        text = str(b.get("text") or "").strip()
        if not text or len(text) > 4000:
            raise HttpError(400, "text must be 1-4000 characters")
        m = chat.post("owner", "info", text)
        chat.post("claude", "working", "Looking into it...")
        return 200, {"ok": True, "seq": m["seq"], "started": True, "why": ""}

    def chat_answer(req):
        b = json_body(req)
        chat.answer(str(b.get("id") or ""), choice=b.get("choice"), text=b.get("text"))
        return 200, {"ok": True}

    def new_code(req):
        b = json_body(req)
        f["joins"].append(b)
        return 200, {"code": "K7Q2-M9XD", "line": "irm http://asus:8790/join/K7Q2-M9XD.ps1 | iex",
                     "expires_at": int(time.time()) + 1800}

    def remove(req):
        f["removed"].append(req.params["id"])
        return 200, {"ok": True}

    def storage(req):
        return 200, f["compress"].storage()

    def app_post(req):
        f["app_posts"].append((req.params["id"], req.params["verb"], req.json))
        return 200, {"ok": True}

    web.add_route("GET", "/api/chat", chat_get)
    web.add_route("POST", "/api/chat/send", chat_send, max_body=64 * 1024)
    web.add_route("POST", "/api/chat/answer", chat_answer, max_body=64 * 1024)
    web.add_route("POST", "/api/join/new-code", new_code, max_body=8192)
    web.add_route("POST", "/api/devices/<id>/remove", remove, max_body=8192)
    web.add_route("GET", "/api/storage", storage)
    web.add_route("POST", "/api/apps/<id>/<verb>", app_post, max_body=8192)
    return f


def start(ctx):
    """Loaded as a hub module ("u6_support" before "hub.views" in TestHub(modules=...)): installs the fakes and
    their routes; they are reachable as ctx.u6 afterwards."""
    ctx.u6 = install_fakes(ctx, routes=True)
    return None


def make_ctx(home, conf: dict | None = None, st=None):
    """A test-instance ctx without threads or web server (for driving hub.views.Views / hub.files.Files directly)."""
    from hub import core
    from hub.testkit import FakeST
    ctx = core.build_ctx(home, test=True, overrides=conf, st=st if st is not None else FakeST(my_id=ASUS),
                         log_stderr=False)
    for d in ctx.paths.tree():
        d.mkdir(parents=True, exist_ok=True)
    return ctx


# ---- Syncthing fixture -----------------------------------------------------------------------------------------------

def folder_cfg(fid: str, label: str, path, devices: list) -> dict:
    return {"id": fid, "label": label, "path": str(path), "type": "sendreceive", "paused": False,
            "devices": [{"deviceID": ASUS}] + [{"deviceID": d} for d in devices]}


def conn(connected: bool = True, inb: int = 0, outb: int = 0) -> dict:
    return {"connected": connected, "paused": False, "address": "100.64.0.7:22000" if connected else "",
            "clientVersion": "v2.1.7" if connected else "", "inBytesTotal": inb, "outBytesTotal": outb}


def db_status(state="idle", global_bytes=0, need_bytes=0, need_files=0, need_deletes=0, pull_errors=0) -> dict:
    return {"state": state, "globalBytes": global_bytes, "globalFiles": 100, "localFiles": 100, "needBytes": need_bytes,
            "needFiles": need_files, "needDeletes": need_deletes, "pullErrors": pull_errors, "sequence": 1}


def completion(pct=100.0, need_bytes=0, need_items=0, global_bytes=10_000_000, need_deletes=0) -> dict:
    return {"completion": pct, "needBytes": need_bytes, "needItems": need_items, "needDeletes": need_deletes,
            "globalBytes": global_bytes, "remoteState": "valid"}


def cluster(st, ctx) -> None:
    """asus + home-pc, laptop (both connected) and work-pc (offline). Folders: files (all three PCs), apps (home-pc,
    laptop). asus still needs 3 MB / 3 files of 'files' (an upload from a PC is in progress)."""
    files_dir, apps_dir = ctx.paths.files_ws, ctx.paths.apps_ws
    files_dir.mkdir(parents=True, exist_ok=True)
    apps_dir.mkdir(parents=True, exist_ok=True)
    for dev, name in ((HOME_PC, "home-pc"), (LAPTOP, "laptop"), (WORK_PC, "work-pc")):
        st.cfg_devices[dev] = {"deviceID": dev, "name": name, "addresses": ["dynamic"]}
    st.cfg_folders["files"] = folder_cfg("files", "Files", files_dir, [HOME_PC, LAPTOP, WORK_PC])
    st.cfg_folders["apps"] = folder_cfg("apps", "Apps", apps_dir, [HOME_PC, LAPTOP])
    st.db["files"] = db_status("syncing", 10_000_000, 3_000_000, 3)
    st.db["apps"] = db_status("idle", 2_000_000)
    st.conns.update({HOME_PC: conn(True), LAPTOP: conn(True), WORK_PC: conn(False)})
    st.completions[("files", HOME_PC)] = completion()
    st.completions[("apps", HOME_PC)] = completion(global_bytes=2_000_000)
    st.completions[("files", LAPTOP)] = completion(90.0, 1_000_000, 2)
    st.completions[("apps", LAPTOP)] = completion(global_bytes=2_000_000)
    st.completions[("files", WORK_PC)] = completion(50.0, 5_000_000, 10)


def home_pc_agent(fakes, age: float = 5.0) -> None:
    """A fresh H3/H11 report from home-pc: uploading 4 files / 2 MB of 'files' at 500 kB/s."""
    prog = {"upload_items": 4, "upload_bytes": 2_000_000, "upload_pct": 80.0, "upload_rate_bps": 500_000,
            "upload_eta_s": 4, "download_items": 0, "download_bytes": 0, "download_pct": 100.0,
            "download_rate_bps": 0, "download_eta_s": None}
    folders = [{"id": "files", "state": "syncing", "server_completion": 80.0, "need_files": 0, "need_bytes": 0,
                "upload": {"need_items": 4, "need_bytes": 2_000_000, "need_deletes": 0, "pct": 80.0},
                "download": {"need_items": 0, "need_bytes": 0, "pct": 100.0}},
               {"id": "apps", "state": "idle", "server_completion": 100.0, "need_files": 0, "need_bytes": 0,
                "upload": {"need_items": 0, "need_bytes": 0, "need_deletes": 0, "pct": 100.0},
                "download": {"need_items": 0, "need_bytes": 0, "pct": 100.0}}]
    fakes["agents"].set(HOME_PC, agent_report("home-pc", "syncing", "Uploading 4 files", prog, folders), age)


def agent_report(name: str, state: str = "syncing", detail: str = "", progress: dict | None = None,
                 folders: list | None = None, errors=None, since: int | None = None) -> dict:
    """An H3/H11 agent report as U11's ctx.agents.list() returns it (minus device_id / report_age_s)."""
    return {"name": name, "computer": name.upper(), "agent_version": "1.0.0", "at": int(time.time()),
            "state": state, "detail": detail, "since": since or int(time.time()) - 30,
            "syncthing": {"running": True, "version": "v2.1.7", "uptime_s": 3600, "server_connected": True},
            "folders": folders or [], "errors": list(errors or []), "disk_free_gb": {"C:": 120.5},
            "progress": progress}
