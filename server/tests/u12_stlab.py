"""U12 helper (no tests in here): several REAL Syncthing v2.1.7 instances on the U12 test ports, for the H12.2 keep
mechanics (tests\\u12_st_keep_real.py) and the hub integration test.

Every instance: its own home inside the unit's temp folder, GUI 127.0.0.1:<gui>, listen tcp://127.0.0.1:<listen>,
discovery/relays/NAT/UPnP off (hub.st.options_31), no bandwidth cap (max_kbps 0), started as a child process with
--no-restart (one process; killed at the end). PCs dial the server (the server has them as "dynamic", like asus).
"""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

CODE_ROOT = Path(__file__).resolve().parent.parent
if str(CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(CODE_ROOT))
os.environ.setdefault("HUB_STAGING", "1")

from hub.st import ST, STError, apply_options_xml, new_apikey  # noqa: E402

SYNCTHING = Path(r"C:\Users\princ\ServerBuild\_bin\syncthing.exe")
NO_WINDOW = 0x08000000
# U12 owns 19300-19319: GUI 19301.., listen 19311..
PORTS = {"S": (19301, 19311), "A": (19302, 19312), "B": (19303, 19313), "C": (19304, 19314)}


def port_free(port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def wait_until(fn, timeout: float = 30.0, interval: float = 0.25):
    end = time.time() + timeout
    while True:
        try:
            v = fn()
        except (STError, OSError):
            v = None
        if v:
            return v
        if time.time() >= end:
            return v
        time.sleep(interval)


def tmp_base() -> Path:
    env = os.environ.get("HUB_TEST_TMP")
    base = Path(env) if env else CODE_ROOT.parent / "_tmp" / "u12tests"
    base.mkdir(parents=True, exist_ok=True)
    return base


def child_env(base: Path) -> dict:
    env = dict(os.environ)
    for k, sub in (("LOCALAPPDATA", "_lad"), ("APPDATA", "_ad"), ("TEMP", "_tmp"), ("TMP", "_tmp"),
                   ("USERPROFILE", "_profile")):
        p = base / sub
        p.mkdir(parents=True, exist_ok=True)
        env[k] = str(p)
    env["HUB_STAGING"] = "1"
    env["STNOUPGRADE"] = "1"
    env.pop("STGUIADDRESS", None)
    env.pop("STGUIAPIKEY", None)
    return env


class Instance:
    def __init__(self, name: str, base: Path, gui_port: int, listen_port: int):
        self.name = name
        self.base = base
        self.home = base / f"st-{name}"
        self.gui_port, self.listen_port = gui_port, listen_port
        self.gui = f"127.0.0.1:{gui_port}"
        self.listen = f"tcp://127.0.0.1:{listen_port}"
        self.apikey = new_apikey()
        self.st = ST(self.gui, lambda: self.apikey, timeout=30, listen=self.listen, max_kbps=0)
        self.proc: subprocess.Popen | None = None
        self.device_id = ""
        self.env = child_env(base)

    def run(self, *args, timeout=120):
        r = subprocess.run([str(SYNCTHING), *args], capture_output=True, text=True, timeout=timeout,
                           creationflags=NO_WINDOW, env=self.env, stdin=subprocess.DEVNULL)
        return r.returncode, (r.stdout or "") + (r.stderr or "")

    def generate(self):
        self.home.mkdir(parents=True, exist_ok=True)
        rc, out = self.run("generate", f"--home={self.home}", "--no-port-probing")
        if rc != 0:
            raise RuntimeError(f"generate {self.name}: {out[-500:]}")
        apply_options_xml(self.home / "config.xml", self.gui, self.listen, self.apikey, max_kbps=0, pc=True)
        rc, out = self.run("device-id", f"--home={self.home}")
        self.device_id = out.strip().splitlines()[-1].strip()
        return self.device_id

    def start(self):
        args = [str(SYNCTHING), "serve", f"--home={self.home}", "--no-browser", "--no-restart", "--no-upgrade",
                f"--log-file={self.home / 'syncthing.log'}"]
        self.proc = subprocess.Popen(args, creationflags=NO_WINDOW, env=self.env, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=str(self.home))
        if not wait_until(self.st.health, 90):
            raise RuntimeError(f"Syncthing {self.name} did not come up on {self.gui}")
        wait_until(lambda: self.st.ping(), 30)

    def stop(self):
        if self.proc is None:
            return
        try:
            self.st.shutdown()
        except STError:
            pass
        try:
            self.proc.wait(20)
        except subprocess.TimeoutExpired:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.proc.pid)], capture_output=True,
                           creationflags=NO_WINDOW)
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                pass
        self.proc = None

    # -- convenience --
    def scan(self, fid, sub=None):
        return self.st.scan(fid, sub)

    def status(self, fid):
        return self.st.db_status(fid)

    def file_info(self, fid, rel):
        """GET /rest/db/file (None for 404)."""
        try:
            return self.st.get("/rest/db/file", {"folder": fid, "file": rel})
        except STError as e:
            if e.status == 404:
                return None
            raise

    def connected(self, dev) -> bool:
        c = (self.st.connections() or {}).get("connections") or {}
        return bool((c.get(dev) or {}).get("connected"))

    def idle(self, fid) -> bool:
        s = self.status(fid)
        return s.get("state") == "idle" and int(s.get("needFiles") or 0) == 0 and int(s.get("needDeletes") or 0) == 0

    def folder_error(self, fid) -> str:
        s = self.status(fid)
        return str(s.get("error") or s.get("invalid") or "")


class Lab:
    """S (server) + PCs. Folders are added on S with every PC; on each PC with S only."""

    def __init__(self, base: Path, names=("S", "A", "B")):
        self.base = base
        self.inst = {n: Instance(n, base, *PORTS[n]) for n in names}

    def __getitem__(self, n) -> Instance:
        return self.inst[n]

    @staticmethod
    def ports_free(names=("S", "A", "B")) -> bool:
        return all(port_free(p) for n in names for p in PORTS[n])

    def start(self):
        for i in self.inst.values():
            i.generate()
        for i in self.inst.values():
            i.start()
        s = self.inst["S"]
        for n, i in self.inst.items():
            if n == "S":
                continue
            s.st.add_device(i.device_id, n, ("dynamic",))
            i.st.add_device(s.device_id, "S", (s.listen,))
        for n, i in self.inst.items():
            if n != "S" and not wait_until(lambda: s.connected(i.device_id), 60):
                raise RuntimeError(f"{n} did not connect to S")

    def add_folder(self, fid: str, paths: dict, versioning: dict | None = None, pc_versioning: dict | None = None,
                   watcher: bool = True):
        """paths = {instance name: folder path}; the ignore files must already be in place."""
        s = self.inst["S"]
        pcs = [n for n in paths if n != "S"]
        extra = {} if watcher else {"fsWatcherEnabled": False}
        s.st.add_folder(fid, paths["S"], fid, "sendreceive", versioning,
                        devices=[self.inst[n].device_id for n in pcs], **extra)
        for n in pcs:
            self.inst[n].st.add_folder(fid, paths[n], fid, "sendreceive", pc_versioning,
                                       devices=[s.device_id], **extra)

    def stop(self):
        for i in self.inst.values():
            i.stop()

    def cleanup(self):
        self.stop()
        for _ in range(10):
            shutil.rmtree(self.base, ignore_errors=True)
            if not self.base.exists():
                return
            time.sleep(0.5)
