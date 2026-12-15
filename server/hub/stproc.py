"""Syncthing process keeper (spec 2.1, 8 "Syncthing down", 9/U4 "stproc"; addendum H4).

start(): WMI Win32_Process Create through PowerShell Invoke-CimMethod, with the command line passed in an environment
variable, exactly like RT's supervisor.launch_detached, so Syncthing belongs to nothing that started it (killing the
hub never stops sync). adopt(): /rest/noauth/health + our API key + myID == our device id. stop(): REST shutdown,
else taskkill of the pid listening on the GUI port (and its syncthing.exe parent, the v2 monitor) - only when the
image path is OUR syncthing.exe.
"""
from __future__ import annotations

import ctypes
import hashlib
import logging
import os
import re
import subprocess
import threading
import time
from ctypes import wintypes
from pathlib import Path

from . import config as _config
from . import log as _hublog
from . import state
from .ignore import write_folder_ignores
from .st import STAuthError, STError, apply_options_xml, new_apikey, new_password, versioning_trashcan
from .web import pid_listening

_log = logging.getLogger("hub.stproc")
NO_WINDOW = 0x08000000
BACKOFF = (15, 30, 60, 120, 300)
UNRESPONSIVE_S = 90          # our syncthing.exe holds the GUI port but REST does not answer -> kill and restart
# (folder id, label, ctx.paths attribute, ignore template kind, versions kept) - spec 3.2 asus side. The "versions kept"
# number belonged to v1's simple versioner; v2 (addendum v2 H12.5) uses the trashcan versioner for both folders.
BASE_FOLDERS = (("apps", "Apps", "apps_ws", "apps", 10), ("files", "Files", "files_ws", "files", 5))
# H12.5: the server's "apps" and "files" folders keep a PC's delete/overwrite in <root>\.stversions for 30 days
SERVER_VERSIONS_DAYS = 30
VERSIONING_JOURNAL = "stproc-versioning.json"      # state\ file: folders this hub paused for the versioner switch
# Syncthing's simple/staggered versioner tag: "<stem>~YYYYMMDD-HHMMSS<ext>" (local time; ext = the last extension)
SIMPLE_TAG_RE = re.compile(r"^(?P<stem>.*)~(?P<tag>\d{8}-\d{6})(?P<ext>\.[^.]*)?$", re.DOTALL)


def server_versioning(old: dict | None = None) -> dict:
    """The H12.5 versioning of the server's apps/files folders (trashcan, cleanoutDays 30). fsPath/fsType of an
    existing config are kept (a versions folder the owner moved stays where it is)."""
    v = versioning_trashcan(SERVER_VERSIONS_DAYS)
    old = old if isinstance(old, dict) else {}
    v["fsPath"] = str(old.get("fsPath") or "")
    v["fsType"] = str(old.get("fsType") or "basic")
    return v


def versioning_is_server(v) -> bool:
    if not isinstance(v, dict) or v.get("type") != "trashcan":
        return False
    try:
        return int(str((v.get("params") or {}).get("cleanoutDays") or "0")) == SERVER_VERSIONS_DAYS
    except ValueError:
        return False


def untag_version_name(name: str) -> tuple:
    """(original name, tag time as epoch seconds or None) of a file in .stversions. Simple/staggered versions carry
    "~YYYYMMDD-HHMMSS" before the extension; trashcan versions keep the plain name (time = the file's mtime)."""
    m = SIMPLE_TAG_RE.match(name)
    if not m:
        return name, None
    try:
        t = time.mktime(time.strptime(m.group("tag"), "%Y%m%d-%H%M%S"))
    except (ValueError, OverflowError):
        return name, None
    return m.group("stem") + (m.group("ext") or ""), t


def versions_dir(folder_cfg: dict) -> Path | None:
    """A folder's versions directory: versioning.fsPath (absolute, or relative to the folder) or <path>\\.stversions."""
    path = str((folder_cfg or {}).get("path") or "")
    if not path:
        return None
    fs_path = str(((folder_cfg or {}).get("versioning") or {}).get("fsPath") or "")
    if fs_path:
        p = Path(fs_path)
        return p if p.is_absolute() else Path(path) / p
    return Path(path) / ".stversions"


def fix_version_mtimes(vdir) -> int:
    """Before a folder switches from the simple to the trashcan versioner: trashcan's cleaner deletes by MTIME (proven
    with v2.1.7, tests\\u12_st_versions_real.py), but the simple versioner keeps each file's ORIGINAL mtime, so a
    version made today of a file last edited 3 months ago would be purged at the first clean (the cleaner runs every
    versioning.cleanupIntervalS, the first time one interval after the folder starts). Each tagged file's mtime is
    raised to its tag time (never lowered). Returns how many changed. Never follows a junction or symbolic link."""
    vdir = Path(vdir)
    if not vdir.is_dir():
        return 0
    changed = 0
    stack = [str(vdir)]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                entries = list(it)
        except OSError:
            continue
        for e in entries:
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            if getattr(st, "st_file_attributes", 0) & 0x400:        # reparse point: never followed or touched
                continue
            if e.is_dir(follow_symlinks=False):
                stack.append(e.path)
                continue
            _orig, tag_t = untag_version_name(e.name)
            if tag_t is None or st.st_mtime >= tag_t - 1:
                continue
            try:
                os.utime(e.path, (tag_t, tag_t))
                changed += 1
            except OSError as ex:
                _log.warning("could not set the time of the old version %s: %s", e.path, ex)
    return changed


def _add_paused(d: dict, fid: str) -> dict:
    d = d if isinstance(d, dict) else {}
    ids = [x for x in (d.get("paused_by_hub") or []) if isinstance(x, str)]
    if fid not in ids:
        ids.append(fid)
    d["paused_by_hub"] = ids
    d["at"] = time.time()
    return d


def _drop_paused(d: dict, fid: str) -> dict:
    d = d if isinstance(d, dict) else {}
    d["paused_by_hub"] = [x for x in (d.get("paused_by_hub") or []) if isinstance(x, str) and x != fid]
    return d


# ---- process helpers --------------------------------------------------------------------------------------------

def run(args, timeout: float = 60, input_text: str | None = None, env=None) -> tuple:
    """(returncode, stdout, stderr) of a hidden child process; (-1, "", error) when it cannot run."""
    try:
        r = subprocess.run([str(a) for a in args], capture_output=True, timeout=timeout, input=input_text,
                           text=True, encoding="utf-8", errors="replace", creationflags=NO_WINDOW,
                           stdin=None if input_text is not None else subprocess.DEVNULL, env=env)
        return r.returncode, r.stdout or "", r.stderr or ""
    except (OSError, subprocess.SubprocessError) as e:
        return -1, "", f"{type(e).__name__}: {e}"


class _PE32(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_wchar * 260)]


def process_table() -> dict:
    """{pid: (parent_pid, exe_name)} from a toolhelp snapshot."""
    out: dict = {}
    if os.name != "nt":
        return out
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    snap = k.CreateToolhelp32Snapshot(0x2, 0)
    if not snap or snap == wintypes.HANDLE(-1).value:
        return out
    try:
        e = _PE32()
        e.dwSize = ctypes.sizeof(_PE32)
        ok = k.Process32FirstW(snap, ctypes.byref(e))
        while ok:
            out[int(e.th32ProcessID)] = (int(e.th32ParentProcessID), e.szExeFile)
            ok = k.Process32NextW(snap, ctypes.byref(e))
    finally:
        k.CloseHandle(snap)
    return out


def image_path(pid: int) -> str:
    """Full exe path of a process ("" if it cannot be opened)."""
    if os.name != "nt" or not pid:
        return ""
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype = wintypes.HANDLE
    h = k.OpenProcess(0x1000, False, int(pid))         # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(32768)
        n = wintypes.DWORD(32768)
        if k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
            return buf.value
        return ""
    finally:
        k.CloseHandle(h)


def same_file(a, b) -> bool:
    try:
        return os.path.normcase(os.path.realpath(str(a))) == os.path.normcase(os.path.realpath(str(b)))
    except (OSError, ValueError):
        return False


def kill_pid(pid: int) -> bool:
    rc, _out, _err = run(["taskkill", "/T", "/F", "/PID", str(pid)], timeout=30)
    return rc == 0


def sha256_file(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest().upper()


def exe_version(exe) -> str:
    rc, out, err = run([exe, "--version"], timeout=30)
    m = re.search(r"syncthing (v\d+\.\d+\.\d+\S*)", out + err)
    return m.group(1) if m else ""


# ---- keeper ------------------------------------------------------------------------------------------------------

class Keeper:
    def __init__(self, ctx):
        self.ctx = ctx
        c = ctx.conf["syncthing"]
        self.exe = Path(c["exe"])
        self.home = Path(c["home"])
        self.gui = c["gui"]
        self.listen = c["listen"]
        self.max_kbps = int(c["max_kbps"])
        self.enabled = bool(self.gui)
        self.manage = bool(c.get("manage", True))
        self.stop_on_exit = bool(c.get("stop_on_exit", False))
        self.gui_port = _config.gui_port(self.gui)
        self._lock = threading.RLock()
        self._device_id = ""
        self._exe_info: dict = {}
        self._options_checked = False
        self.st_state = {"running": False, "adopted": False, "pid": None, "since": None, "down_since": None,
                         "starts": 0, "last_start": None, "next_start": 0.0, "last_error": "", "version": "",
                         "foreign": ""}
        self._fails = 0
        self._unresponsive_since = None

    # -- secrets --
    def secrets(self) -> dict:
        s = state.read_json(self.ctx.paths.st_secrets, default=None)
        return s if isinstance(s, dict) else {}

    def apikey(self) -> str:
        return str(self.secrets().get("apikey") or "")

    def ensure_secrets(self) -> tuple:
        """(secrets, created_now)."""
        s = self.secrets()
        if s.get("apikey") and s.get("gui_password"):
            _hublog.add_secret(s["apikey"])
            _hublog.add_secret(s["gui_password"])
            return s, False
        s = {"apikey": s.get("apikey") or new_apikey(), "gui_user": "hub", "gui_password": new_password()}
        state.write_json_atomic(self.ctx.paths.st_secrets, s)
        _hublog.add_secret(s["apikey"])
        _hublog.add_secret(s["gui_password"])
        return s, True

    # -- identity / exe --
    def device_id(self, refresh: bool = False) -> str:
        if self._device_id and not refresh:
            return self._device_id
        if not (self.home / "cert.pem").exists() or not self.exe.exists():
            return ""
        rc, out, _err = run([self.exe, "device-id", f"--home={self.home}"], timeout=30)
        m = re.search(r"\b([A-Z2-7]{7}(?:-[A-Z2-7]{7}){7})\b", out)
        if rc == 0 and m:
            self._device_id = m.group(1)
            state.update_json(self.ctx.paths.state / "syncthing.json",
                              lambda o: {**(o or {}), "device_id": self._device_id}, default={})
        return self._device_id

    def exe_info(self) -> dict:
        try:
            st = self.exe.stat()
        except OSError:
            return {"version": "", "sha256": "", "size": 0, "exists": False}
        key = (st.st_size, st.st_mtime_ns)
        if self._exe_info.get("key") != key:
            self._exe_info = {"key": key, "version": exe_version(self.exe), "sha256": sha256_file(self.exe),
                              "size": st.st_size, "exists": True}
        return {k: v for k, v in self._exe_info.items() if k != "key"}

    # -- home setup (hub.py init) --
    def init_home(self) -> dict:
        """Create the Syncthing home with `generate` (GUI user hub + random password on stdin), then write the 3.1
        options, GUI address and our API key into config.xml. If our Syncthing is running, apply through REST."""
        if not self.enabled:
            return {"skipped": "syncthing.gui is empty (Syncthing disabled for this instance)"}
        if not self.exe.exists():
            return {"skipped": f"{self.exe} is missing"}
        self.home.mkdir(parents=True, exist_ok=True)
        sec, created = self.ensure_secrets()
        out = {"generated": False, "changes": [], "running": False}
        if self.ctx.st.health():
            if self.adopt():
                out["running"] = True
                out["changes"] = ["(applied through REST)"]
                out["device_id"] = self.device_id()
                return out
            raise STError(0, f"something else answers on {self.gui}: {self.st_state['foreign']}")
        cfg = self.home / "config.xml"
        if created or not cfg.exists() or not (self.home / "cert.pem").exists():
            rc, so, se = run([self.exe, "generate", f"--home={self.home}", "--gui-user=hub", "--gui-password=-",
                              "--no-port-probing"], timeout=120, input_text=sec["gui_password"] + "\n")
            if rc != 0 or not cfg.exists():
                raise STError(0, f"syncthing generate failed ({rc}): {(so + se).strip()[-400:]}")
            out["generated"] = True
        out["changes"] = apply_options_xml(cfg, self.gui, self.listen, sec["apikey"], self.max_kbps)
        out["device_id"] = self.device_id(refresh=True)
        for p in self.home.glob(".syncthing.tmp.*"):
            try:
                p.unlink()
            except OSError:
                pass
        return out

    # -- start / adopt / stop --
    def command_line(self) -> str:
        logf = self.ctx.paths.syncthing_log
        args = [str(self.exe), "serve", f"--home={self.home}", "--no-browser", "--no-console", "--no-upgrade",
                f"--log-file={logf}", "--log-max-size=10485760", "--log-max-old-files=3"]
        return subprocess.list2cmdline(args)

    def prepare_config(self) -> list:
        """Re-apply the 3.1 options to config.xml (only while Syncthing is stopped)."""
        cfg = self.home / "config.xml"
        if not cfg.exists():
            raise STError(0, f"{cfg} is missing: run hub.py init")
        sec, _ = self.ensure_secrets()
        return apply_options_xml(cfg, self.gui, self.listen, sec["apikey"], self.max_kbps)

    def start(self, wait_s: float = 0.0) -> int | None:
        """Start Syncthing detached through WMI. Returns its process id (None on failure)."""
        with self._lock:
            if not self.enabled:
                raise STError(0, "Syncthing is disabled for this instance")
            if not self.exe.exists():
                raise STError(0, f"{self.exe} is missing")
            if self.gui_port and pid_listening(self.gui_port):
                raise STError(0, f"something already listens on {self.gui}")
            changes = self.prepare_config()
            if changes:
                _log.info("config.xml corrected before start: %s", "; ".join(changes))
            self.ctx.paths.syncthing_log.parent.mkdir(parents=True, exist_ok=True)
            cmd = self.command_line()
            env = {**os.environ, "HUB_ST_CMD": cmd, "HUB_ST_DIR": str(self.home)}
            ps = ("$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments "
                  "@{CommandLine=$env:HUB_ST_CMD; CurrentDirectory=$env:HUB_ST_DIR}; "
                  "if ($r.ReturnValue -eq 0) { [Console]::Out.Write([string]$r.ProcessId) }; exit [int]$r.ReturnValue")
            rc, out, err = run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                                "-Command", ps], timeout=60, env=env)
            pid = int(out.strip()) if rc == 0 and out.strip().isdigit() else None
            self.st_state["starts"] += 1
            self.st_state["last_start"] = time.time()
            if pid is None:
                self.st_state["last_error"] = f"WMI start failed ({rc}): {(out + err).strip()[-300:]}"
                _log.error("could not start Syncthing through WMI (%s): %s", rc, (out + err).strip()[-300:])
                return None
            _log.info("started Syncthing (pid %s): %s", pid, cmd)
        if wait_s:
            end = time.time() + wait_s
            while time.time() < end:
                if self.ctx.st.health():
                    break
                time.sleep(0.5)
        return pid

    def _foreign(self, why: str) -> None:
        self.st_state["foreign"] = why
        self.ctx.st.blocked = f"not our Syncthing on {self.gui}: {why}"
        self.ctx.alarms.raise_("syncthing-foreign", "red",
                               f"Something else answers on {self.gui} ({why}); the hub does not touch it.")

    def adopt(self) -> bool:
        st = self.ctx.st
        if not st.health():
            return False
        st.blocked = ""
        try:
            my = st.my_id()
        except STAuthError:
            self._foreign("our API key is refused")
            return False
        except STError as e:
            self.st_state["last_error"] = str(e)
            return False
        expected = self.device_id()
        if expected and my != expected:
            self._foreign(f"device {my[:7]} is not ours ({expected[:7]})")
            return False
        if self.st_state["foreign"]:
            self.st_state["foreign"] = ""
            self.ctx.alarms.clear("syncthing-foreign")
        if not self.st_state["adopted"]:
            try:
                v = st.version()
                self.st_state["version"] = str((v or {}).get("version", ""))
            except STError:
                pass
            _log.info("Syncthing %s adopted on %s (device %s)", self.st_state["version"], self.gui, my[:7])
        if not self._options_checked:
            try:
                fixed = st.apply_options()
                if fixed:
                    _log.info("Syncthing options corrected through REST: %s", "; ".join(fixed))
                added = self.ensure_base_folders()
                if added:
                    _log.info("Syncthing folders added: %s", ", ".join(added))
                switched = self.ensure_server_versioning()
                if switched:
                    _log.info("Syncthing folders now keep deleted/overwritten files for %d days (trashcan): %s",
                              SERVER_VERSIONS_DAYS, ", ".join(switched))
                ordered = self.ensure_pull_order()
                if ordered:
                    _log.info("Syncthing folders now take the smallest waiting files first (app code before big "
                              "files): %s", ", ".join(ordered))
                self._options_checked = True
            except STError as e:
                _log.warning("could not check Syncthing options/folders: %s", e)
        self.st_state.update(adopted=True, running=True, pid=pid_listening(self.gui_port) if self.gui_port else None)
        if self.st_state["since"] is None:
            self.st_state["since"] = time.time()
        return True

    def ensure_base_folders(self) -> list:
        """The asus folders "apps" and "files" (spec 3.2): created with their ignore files (spec 3.3: they must exist
        before the folder is added) when missing, with the trashcan versioner (30 days, addendum v2 H12.5). Devices
        are shared later by pairing (U7). Returns ids added."""
        st = self.ctx.st
        have = {f.get("id") for f in st.folders()}
        added = []
        for fid, label, attr, kind, _keep in BASE_FOLDERS:
            if fid in have:
                continue
            path = getattr(self.ctx.paths, attr)
            write_folder_ignores(path, kind)
            st.add_folder(fid, path, label, "sendreceive", server_versioning())
            added.append(fid)
        return added

    def _versioning_journal(self, fn=None) -> dict:
        if fn is None:
            d = self.ctx.state.read_json(VERSIONING_JOURNAL, default={})
            return d if isinstance(d, dict) else {}
        return self.ctx.state.update_json(VERSIONING_JOURNAL, fn, default={})

    def ensure_server_versioning(self) -> list:
        """H12.5 for EXISTING server folders "apps" and "files" (v1 made them with the simple versioner): switch them
        to trashcan / 30 days without losing a version:
        1. skip a folder somebody else paused (e.g. the mass-delete guard); it is retried at the next adoption;
        2. record it in state\\stproc-versioning.json, pause it (no versioner runs while paused);
        3. raise the mtime of every simple-format version to its tag time (fix_version_mtimes);
        4. ONE config write: versioning = trashcan 30 days AND paused = false (no versioner of either kind runs
           between the time fix and the switch, so every version the first trashcan clean sees has its archive time);
        5. clear the record.
        A hub that dies between 2 and 4 finds the record at its next adoption, finishes and unpauses. Returns the ids
        switched."""
        st = self.ctx.st
        done = []
        journal = self._versioning_journal()
        try:
            cfgs = {f.get("id"): f for f in (st.folders() or []) if isinstance(f, dict)}
        except STError as e:
            _log.warning("could not read the Syncthing folders for the versioning check: %s", e)
            return done
        for fid, _label, _attr, _kind, _keep in BASE_FOLDERS:
            cfg = cfgs.get(fid)
            if not cfg:
                continue
            ours = fid in (journal.get("paused_by_hub") or [])
            if versioning_is_server(cfg.get("versioning")):
                if ours and cfg.get("paused"):
                    self._unpause_after_switch(fid)
                elif ours:
                    self._versioning_journal(lambda d: _drop_paused(d, fid))
                continue
            if cfg.get("paused") and not ours:
                _log.info("folder %s is paused (not by the versioning switch); its versioner is switched later", fid)
                continue
            try:
                self._versioning_journal(lambda d: _add_paused(d, fid))
                if not cfg.get("paused"):
                    st.pause_folder(fid, True)
                n = fix_version_mtimes(versions_dir(cfg))
                if n:
                    _log.info("folder %s: %d old versions got their archive time as file time (kept 30 days)", fid, n)
                new = dict(cfg)
                new["versioning"] = server_versioning(cfg.get("versioning"))
                new["paused"] = False
                st.put(f"/rest/config/folders/{fid}", new)
                self._versioning_journal(lambda d: _drop_paused(d, fid))
                done.append(fid)
            except (STError, OSError) as e:
                _log.warning("could not switch folder %s to the trashcan versioner: %s", fid, e)
                self._unpause_after_switch(fid)
        return done

    def ensure_pull_order(self) -> list:
        """st.FOLDER_ORDER for EXISTING server folders (2026-12-14): Reverse Trading's small code files are taken
        before big files in the same folder. Only the "order" field changes; returns the ids changed."""
        from .st import FOLDER_ORDER
        st = self.ctx.st
        done = []
        try:
            cfgs = {f.get("id"): f for f in (st.folders() or []) if isinstance(f, dict)}
        except STError as e:
            _log.warning("could not read the Syncthing folders for the pull order check: %s", e)
            return done
        for fid, order in FOLDER_ORDER.items():
            cfg = cfgs.get(fid)
            if not cfg or cfg.get("order") == order:
                continue
            try:
                st.set_folder_order(fid, order)
                done.append(fid)
            except STError as e:
                _log.warning("could not set the pull order of folder %s: %s", fid, e)
        return done

    def _unpause_after_switch(self, fid: str) -> None:
        try:
            self.ctx.st.pause_folder(fid, False)
            self._versioning_journal(lambda d: _drop_paused(d, fid))
        except STError as e:
            _log.warning("could not resume folder %s after the versioner switch: %s (retried at the next adoption)",
                         fid, e)

    def _ours(self, pid: int) -> bool:
        img = image_path(pid)
        return bool(img) and same_file(img, self.exe)

    def _rest_says_ours(self) -> bool:
        """When Windows will not tell the image path (access denied: ''), the REST identity decides: it accepts OUR API
        key and reports OUR device id. Only used to ask it to shut down through REST, never to kill a process."""
        try:
            my = self.ctx.st.my_id()
        except STError:
            return False
        expected = self.device_id()
        return bool(my) and bool(expected) and my == expected

    def stop(self, timeout_s: float = 20.0) -> bool:
        """Shut our Syncthing down. True when nothing listens on the GUI port afterwards."""
        if not self.enabled or not self.gui_port:
            return True
        pid = pid_listening(self.gui_port)
        if pid is None and not self.ctx.st.health():
            return True
        if pid and not self._ours(pid):
            if image_path(pid) == "" and self._rest_says_ours():
                _log.info("pid %s on %s: image path not readable; its REST identity is ours, stopping it through "
                          "REST", pid, self.gui)
            else:
                _log.warning("pid %s on %s is not %s; not stopping it", pid, self.gui, self.exe)
                return False
        try:
            self.ctx.st.blocked = ""
            self.ctx.st.shutdown()
        except STError as e:
            _log.info("REST shutdown failed (%s); will kill", e)
        end = time.time() + timeout_s
        while time.time() < end:
            if pid_listening(self.gui_port) is None:
                break
            time.sleep(0.5)
        pid = pid_listening(self.gui_port)
        if pid:
            table = process_table()
            parent = table.get(pid, (0, ""))[0]
            targets = [pid] + ([parent] if parent and self._ours(parent) else [])
            for p in targets:
                if self._ours(p):
                    _log.warning("killing Syncthing pid %s", p)
                    kill_pid(p)
            time.sleep(1.0)
        self.st_state.update(running=False, adopted=False, pid=None, since=None)
        self._options_checked = False
        return pid_listening(self.gui_port) is None

    def ensure(self) -> None:
        """One keeper tick."""
        if not self.enabled:
            return
        now = time.time()
        if self.st_state["foreign"] and self.gui_port and pid_listening(self.gui_port) is not None:
            return                       # still something else on our port: do not even send it our API key again
        if self.adopt():
            if self.st_state["down_since"] is not None:
                _log.info("Syncthing is up again")
            self.st_state["down_since"] = None
            self._unresponsive_since = None
            self._fails = 0
            self.ctx.alarms.clear("syncthing-down")
            self.ctx.alarms.clear("syncthing-init")
            return
        if self.st_state["running"]:
            _log.warning("Syncthing stopped answering on %s", self.gui)
        self.st_state.update(running=False, adopted=False, since=None)
        self._options_checked = False
        if self.st_state["down_since"] is None:
            self.st_state["down_since"] = now
        down_for = now - self.st_state["down_since"]
        pid = pid_listening(self.gui_port) if self.gui_port else None
        if self.st_state["foreign"]:
            if pid is not None:
                return                                   # the foreign process is still there: leave it alone
            self.st_state["foreign"] = ""                # it went away: the port is ours again
            self.ctx.st.blocked = ""
            self.ctx.alarms.clear("syncthing-foreign")
        if self.manage:
            if pid:
                if not self._ours(pid):
                    self._foreign(f"pid {pid} is not {self.exe.name} from {self.exe.parent}")
                    return
                # Our process holds the GUI port but REST does not answer. Give it UNRESPONSIVE_S, counted from the
                # first such tick and from our last start (a fresh start may still be opening its database).
                if self._unresponsive_since is None:
                    self._unresponsive_since = now
                hung_for = now - max(self._unresponsive_since, self.st_state["last_start"] or 0.0)
                if hung_for >= UNRESPONSIVE_S:
                    _log.warning("Syncthing pid %s has not answered for %d s; restarting it", pid, hung_for)
                    parent = process_table().get(pid, (0, ""))[0]
                    for p in [pid] + ([parent] if parent and self._ours(parent) else []):
                        kill_pid(p)
                    self._unresponsive_since = None
                    self.st_state["next_start"] = 0.0
            elif now >= self.st_state["next_start"]:
                self._unresponsive_since = None
                if not (self.home / "config.xml").exists():
                    self.ctx.alarms.raise_("syncthing-init", "amber",
                                           "Syncthing is not set up on this server yet (run hub.py init).")
                else:
                    try:
                        self.start()
                    except STError as e:
                        self.st_state["last_error"] = str(e)
                        _log.error("Syncthing start failed: %s", e)
                    self.st_state["next_start"] = now + BACKOFF[min(self._fails, len(BACKOFF) - 1)]
                    self._fails += 1
        if down_for >= 600:
            self.ctx.alarms.raise_("syncthing-down", "red",
                                   f"Syncthing has been down for {int(down_for // 60)} minutes.")
        elif down_for >= 60:
            self.ctx.alarms.raise_("syncthing-down", "amber", "Syncthing is not running; the hub is restarting it.")

    def status(self) -> dict:
        s = dict(self.st_state)
        s.update(enabled=self.enabled, manage=self.manage, gui=self.gui, listen=self.listen,
                 device_id=self._device_id)
        return s

    def run_loop(self) -> None:
        self.ctx.every("syncthing-keeper", 15, self.ensure)
