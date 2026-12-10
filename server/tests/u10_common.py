"""Shared helpers for the U10 (Home Cloud agent) tests.

Everything here stays inside C:\\Users\\princ\\ServerBuild\\U10-agent\\ :
temp ClientHome folders, LOCALAPPDATA/APPDATA/TEMP/TMP/USERPROFILE overrides and test Syncthing homes.
Test servers bind 127.0.0.1 only, on the unit's ports 18960-18969.
"""
import ctypes
import json
import os
import secrets
import shutil
import subprocess
import threading
import time
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from ctypes import wintypes

HERE = os.path.dirname(os.path.abspath(__file__))
SERVERHUB = os.path.dirname(HERE)
UNIT = os.path.dirname(SERVERHUB)                       # ...\U10-agent
TEMPLATES = os.path.join(SERVERHUB, "templates")
AGENT_PS1 = os.path.join(TEMPLATES, "agent.ps1")
AGENT_VBS = os.path.join(TEMPLATES, "agent.vbs")
TMP_ROOT = os.path.join(UNIT, "_tmp")
SYNCTHING_EXE = r"C:\Users\princ\ServerBuild\_bin\syncthing.exe"
POWERSHELL = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "WindowsPowerShell", "v1.0",
                          "powershell.exe")

# Unit test ports (addendum H0: U10 agent tests 18960-18969). v2: a unit that runs these suites in its own port range
# sets HC_U10_PORT_BASE (U13: 19330 -> 19330-19338).
_PORT_BASE = int(os.environ.get("HC_U10_PORT_BASE") or "18960")
PORT_FAKE_ST = _PORT_BASE + 0         # -Once tests
PORT_FAKE_HUB = _PORT_BASE + 1
PORT_CLOSED = _PORT_BASE + 2          # nothing ever listens here (hub unreachable / Syncthing down)
PORT_FAKE_ST2 = _PORT_BASE + 3        # loop tests
PORT_FAKE_HUB2 = _PORT_BASE + 4
PORT_SMOKE_HUB = _PORT_BASE + 5       # smoke test fake hub
PORT_SMOKE_GUI = _PORT_BASE + 6
PORT_SMOKE_LISTEN = _PORT_BASE + 7
PORT_SMOKE_SERVER = _PORT_BASE + 8    # fake "asus" address in the smoke test; nothing listens

SERVER_ID = "3AZ77TM-ZK6RCO6-FN2RCJQ-MCIEBME-DMBBZAT-FVBR5O3-326I6I6-GHOAVA4"
OWN_ID = "ESDL4NK-TWTVYZ3-Q5AFV7B-SRFYNQU-5B7ZLDA-FRBEX3T-OCLFPPU-YGJAHQR"
API_KEY = "u10-test-key-0123456789abcdef"

# Real live ports that must never be touched by these tests.
FORBIDDEN_PORTS = {8770, 8771, 8784, 9770, 9771, 9784, 8790, 9700, 9790, 8384, 22000}


def ensure_dir(p):
    os.makedirs(p, exist_ok=True)
    return p


def new_tmp_dir(prefix):
    """A fresh folder inside the unit's _tmp (name contains a space to exercise quoting)."""
    d = os.path.join(TMP_ROOT, "%s %s" % (prefix, uuid.uuid4().hex[:8]))
    ensure_dir(d)
    return d


def isolated_env(base_dir, extra=None):
    """Environment for every PowerShell / Syncthing process the tests start."""
    env = dict(os.environ)
    for k in ("CLAUDECODE",):
        env.pop(k, None)
    # LOCALAPPDATA/APPDATA live inside the temp profile and exist: .NET GetFolderPath(LocalApplicationData) expands
    # %USERPROFILE% from this environment and returns "" for a missing folder, and PowerShell would then write its
    # ModuleAnalysisCache relative to the current directory. PSModuleAnalysisCachePath pins that cache as well.
    profile = ensure_dir(os.path.join(base_dir, "env", "UserProfile"))
    local = ensure_dir(os.path.join(profile, "AppData", "Local"))
    roaming = ensure_dir(os.path.join(profile, "AppData", "Roaming"))
    temp = ensure_dir(os.path.join(base_dir, "env", "Temp"))
    env.update({
        "HUB_STAGING": "1",
        "LOCALAPPDATA": local,
        "APPDATA": roaming,
        "TEMP": temp,
        "TMP": temp,
        "USERPROFILE": profile,
        "PSModuleAnalysisCachePath": os.path.join(local, "PSModuleAnalysisCache"),
    })
    # Never let a staged agent see a real tailscale: diag uses this fake unless a test overrides it.
    env["HOMECLOUD_TAILSCALE_EXE"] = os.path.join(base_dir, "no-tailscale-here.exe")
    if extra:
        env.update(extra)
    return env


def write_json(path, obj, bom=False):
    data = json.dumps(obj, indent=1).encode("utf-8")
    if bom:
        data = b"\xef\xbb\xbf" + data
    with open(path, "wb") as f:
        f.write(data)


def rb(path):
    with open(path, "rb") as fh:
        return fh.read()


def rt(path):
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        return fh.read()


def read_json(path):
    with open(path, "rb") as f:
        raw = f.read()
    if raw.startswith(b"\xef\xbb\xbf"):
        raise AssertionError("%s has a UTF-8 BOM" % path)
    return json.loads(raw.decode("utf-8"))


def make_client_home(prefix="ch", gui_port=PORT_FAKE_ST, hub_port=PORT_FAKE_HUB, apps=True, copy_agent=True,
                     apikey=API_KEY, state=None, extra_cfg=None):
    """Create a temp ClientHome with client.json, secrets\\apikey.txt and (optionally) agent.ps1/agent.vbs."""
    base = new_tmp_dir(prefix)
    home = ensure_dir(os.path.join(base, "HomeCloudAgent"))
    cloud = ensure_dir(os.path.join(base, "Cloud"))
    apps_dir = ensure_dir(os.path.join(base, "Desktop", "APPLICATIONS")) if apps else None
    ensure_dir(os.path.join(home, "secrets"))
    with open(os.path.join(home, "secrets", "apikey.txt"), "w", encoding="ascii", newline="") as f:
        f.write(apikey + "\r\n")
    cfg = {
        "schema": 1, "name": "home-pc", "server": "asus", "server_fqdn": "asus.taila43958.ts.net",
        "hub": "http://127.0.0.1:%d/" % hub_port,
        "files_root": cloud, "apps_root": apps_dir,
        "folders": {"apps": apps_dir, "files": cloud, "rt": None, "extra": {}},
        "device_id": OWN_ID, "server_device_id": SERVER_ID, "gui": "127.0.0.1:%d" % gui_port,
        "agent_version": "2.0.0",
    }
    if extra_cfg:
        cfg.update(extra_cfg)
    write_json(os.path.join(home, "client.json"), cfg, bom=False)
    if state is not None:
        write_json(os.path.join(home, "state.json"), state)
    if copy_agent:
        shutil.copyfile(AGENT_PS1, os.path.join(home, "agent.ps1"))
        shutil.copyfile(AGENT_VBS, os.path.join(home, "agent.vbs"))
    return base, home, cfg


def run_agent_once(home, base, extra_args=None, extra_env=None, timeout=90, script=None):
    """Run agent.ps1 -Once -NoTray -NoSyncthingStart and return (returncode, parsed_json_or_None, stdout, stderr)."""
    script = script or os.path.join(home, "agent.ps1")
    args = [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script,
            "-ClientHome", home, "-Once", "-NoTray", "-NoSyncthingStart"]
    if extra_args:
        args += extra_args
    env = isolated_env(base, extra_env)
    p = subprocess.run(args, capture_output=True, timeout=timeout, env=env, stdin=subprocess.DEVNULL,
                       creationflags=0x08000000, cwd=base)
    out = p.stdout.decode("utf-8", "replace")
    err = p.stderr.decode("utf-8", "replace")
    parsed = None
    for line in reversed([l for l in out.splitlines() if l.strip()]):
        try:
            parsed = json.loads(line)
            break
        except ValueError:
            continue
    return p.returncode, parsed, out, err


def run_ps(script_text_or_path, base, args=None, timeout=120, extra_env=None, is_file=True):
    env = isolated_env(base, extra_env)
    if is_file:
        cmd = [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script_text_or_path] + (args or [])
    else:
        cmd = [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script_text_or_path]
    p = subprocess.run(cmd, capture_output=True, timeout=timeout, env=env, stdin=subprocess.DEVNULL,
                       creationflags=0x08000000, cwd=base)
    return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")


# ---------------------------------------------------------------- real Syncthing helpers (smoke test only)

def st_generate(home, base):
    env = isolated_env(base)
    subprocess.run([SYNCTHING_EXE, "generate", "--home=" + home, "--no-port-probing"], check=True,
                   capture_output=True, timeout=60, env=env, stdin=subprocess.DEVNULL, creationflags=0x08000000,
                   cwd=base)
    p = subprocess.run([SYNCTHING_EXE, "device-id", "--home=" + home], check=True, capture_output=True, timeout=60,
                       env=env, stdin=subprocess.DEVNULL, creationflags=0x08000000, cwd=base)
    return p.stdout.decode("ascii").strip()


def st_configure(home, gui_port, listen_port, apikey, own_id, server_id=None, server_addr=None, folders=None):
    """Edit config.xml offline: GUI on 127.0.0.1, listen 127.0.0.1 only, discovery/relays/NAT/UR/crash/upgrade off,
    plus an optional server device and folders shared with it."""
    path = os.path.join(home, "config.xml")
    tree = ET.parse(path)
    root = tree.getroot()
    gui = root.find("gui")
    gui.find("address").text = "127.0.0.1:%d" % gui_port
    gui.find("apikey").text = apikey
    opts = root.find("options")
    for el in list(opts.findall("listenAddress")):
        opts.remove(el)
    la = ET.SubElement(opts, "listenAddress")
    la.text = "tcp://127.0.0.1:%d" % listen_port
    settings = {"globalAnnounceEnabled": "false", "localAnnounceEnabled": "false", "relaysEnabled": "false",
                "natEnabled": "false", "crashReportingEnabled": "false", "startBrowser": "false",
                "announceLANAddresses": "false", "urAccepted": "-1", "autoUpgradeIntervalH": "0",
                "stunKeepaliveStartS": "0", "reconnectionIntervalS": "10"}
    for k, v in settings.items():
        el = opts.find(k)
        if el is None:
            el = ET.SubElement(opts, k)
        el.text = v
    if server_id:
        dev = ET.SubElement(root, "device", {"id": server_id, "name": "asus", "compression": "metadata",
                                             "introducer": "false", "skipIntroductionRemovals": "false",
                                             "introducedBy": ""})
        ET.SubElement(dev, "address").text = server_addr or "dynamic"
        ET.SubElement(dev, "paused").text = "false"
        ET.SubElement(dev, "autoAcceptFolders").text = "false"
    for fid, fpath in (folders or {}).items():
        ensure_dir(fpath)
        ensure_dir(os.path.join(fpath, ".stfolder"))
        f = ET.SubElement(root, "folder", {"id": fid, "label": fid.capitalize(), "path": fpath,
                                           "type": "sendreceive", "rescanIntervalS": "3600",
                                           "fsWatcherEnabled": "true", "fsWatcherDelayS": "2",
                                           "ignorePerms": "false", "autoNormalize": "true"})
        ET.SubElement(f, "filesystemType").text = "basic"
        ET.SubElement(f, "device", {"id": own_id, "introducedBy": ""})
        if server_id:
            ET.SubElement(f, "device", {"id": server_id, "introducedBy": ""})
        ET.SubElement(f, "paused").text = "false"
        ET.SubElement(f, "markerName").text = ".stfolder"
    tree.write(path, encoding="utf-8", xml_declaration=False)


def http(method, url, headers=None, body=None, timeout=5):
    port = int(url.split("//", 1)[1].split("/", 1)[0].rsplit(":", 1)[1])
    if port in FORBIDDEN_PORTS:
        raise AssertionError("test tried to contact a live port %d" % port)
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def st_health(port, timeout=2):
    try:
        code, body = http("GET", "http://127.0.0.1:%d/rest/noauth/health" % port, timeout=timeout)
        return code == 200 and b"OK" in body
    except Exception:
        return False


def wait_until(fn, timeout, interval=0.5):
    end = time.time() + timeout
    while time.time() < end:
        try:
            v = fn()
            if v:
                return v
        except Exception:
            pass
        time.sleep(interval)
    return None


def processes_matching(fragment):
    """Return [(pid, name, cmdline)] of processes whose command line contains fragment (case-insensitive)."""
    ps = ("Get-CimInstance Win32_Process | Where-Object { $_.CommandLine } | "
          "ForEach-Object { '{0}|{1}|{2}' -f $_.ProcessId, $_.Name, $_.CommandLine }")
    q = ensure_dir(os.path.join(TMP_ROOT, "procquery"))
    p = subprocess.run([POWERSHELL, "-NoProfile", "-Command", ps], capture_output=True, timeout=60,
                       env=isolated_env(q), cwd=q, stdin=subprocess.DEVNULL, creationflags=0x08000000)
    res = []
    for line in p.stdout.decode("utf-8", "replace").splitlines():
        parts = line.split("|", 2)
        if len(parts) == 3 and fragment.lower() in parts[2].lower() and parts[0].isdigit():
            res.append((int(parts[0]), parts[1], parts[2]))
    return res


def kill_pids(pids):
    for pid in pids:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True, timeout=30,
                       stdin=subprocess.DEVNULL, creationflags=0x08000000)


def new_apikey():
    return secrets.token_urlsafe(24)


# ---------------------------------------------------------------- top-level windows (smoke test: progress window)

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
_user32.EnumWindows.argtypes = [_EnumProc, wintypes.LPARAM]
_user32.EnumWindows.restype = wintypes.BOOL
_user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
_user32.GetWindowTextLengthW.restype = ctypes.c_int
_user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
_user32.GetWindowTextW.restype = ctypes.c_int
_user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
_user32.GetWindowThreadProcessId.restype = wintypes.DWORD
_user32.IsWindowVisible.argtypes = [wintypes.HWND]
_user32.IsWindowVisible.restype = wintypes.BOOL


def find_windows(title, pid):
    """[(hwnd, visible)] of the top-level windows of process pid whose title is exactly title (read-only)."""
    found = []

    def cb(hwnd, lparam):
        n = _user32.GetWindowTextLengthW(hwnd)
        if n > 0:
            buf = ctypes.create_unicode_buffer(n + 1)
            _user32.GetWindowTextW(hwnd, buf, n + 1)
            if buf.value == title:
                owner = wintypes.DWORD()
                _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
                if owner.value == pid:
                    found.append((hwnd, bool(_user32.IsWindowVisible(hwnd))))
        return True
    _user32.EnumWindows(_EnumProc(cb), 0)
    return found


class WindowWatcher(threading.Thread):
    """Polls every 0.1 s for a visible top-level window (title, pid) and records when it was seen."""

    def __init__(self, title, pid):
        super().__init__(daemon=True)
        self.title, self.pid = title, pid
        self.seen = []
        self._stop_evt = threading.Event()

    def run(self):
        while not self._stop_evt.is_set():
            try:
                if any(vis for _, vis in find_windows(self.title, self.pid)):
                    self.seen.append(time.time())
            except Exception:
                pass
            self._stop_evt.wait(0.1)

    def stop(self):
        self._stop_evt.set()
        self.join(5)

    def visible_span(self):
        return (self.seen[-1] - self.seen[0]) if self.seen else 0.0
