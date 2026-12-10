"""Shared helpers for the U7 tests (no tests in here).

Run the U7 tests from the ServerHub folder (see UNIT-REPORT.md):
    set HUB_STAGING=1 and LOCALAPPDATA/APPDATA/TEMP/TMP to folders inside the unit folder
    python -m unittest discover -s tests -p "u7_*.py" -v
Temp files go to <folder above ServerHub>\\_tmp\\u7tests (never the live ServerHub).
Ports (spec 9/U7): hub test instance 18895, in-process test hubs 18897; Syncthing GUIs 18385 (hub) / 18386 (PC),
listen 18001 (hub) / 18002 (PC).
"""
from __future__ import annotations

import base64
import itertools
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

CODE_ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = Path(__file__).resolve().parent
if str(CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(CODE_ROOT))
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

os.environ.setdefault("HUB_STAGING", "1")

from hub import config as hubconfig  # noqa: E402
from hub import log as hublog  # noqa: E402

PYTHON = r"C:\Users\princ\AppData\Local\Programs\Python\Python312\python.exe"
POWERSHELL = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
SYNCTHING = Path(r"C:\Users\princ\ServerBuild\_bin\syncthing.exe")
TEMPLATES = CODE_ROOT / "templates"
JOIN_PS1 = TEMPLATES / "join.ps1"
LEAVE_PS1 = TEMPLATES / "leave.ps1"
HUB_ID = "AAAAAAA-BBBBBBB-CCCCCCC-DDDDDDD-EEEEEEE-FFFFFFF-GGGGGGG-HHHHHHH"
PC1 = "PCPCPCA-AAAAAAA-BBBBBBB-CCCCCCC-DDDDDDD-EEEEEEE-FFFFFFF-GGGGGGG"
PC2 = "PCPCPCB-AAAAAAA-BBBBBBB-CCCCCCC-DDDDDDD-EEEEEEE-FFFFFFF-GGGGGGG"
PC3 = "PCPCPCC-AAAAAAA-BBBBBBB-CCCCCCC-DDDDDDD-EEEEEEE-FFFFFFF-GGGGGGG"
LIVE_PORTS = (8770, 8771, 8784, 9770, 9771, 9784, 8790, 9700)
INPROC_PORT = 18897
_n = itertools.count(1)


def tmp_base() -> Path:
    base = CODE_ROOT.parent / "_tmp" / "u7tests"
    if hubconfig.is_live_home(CODE_ROOT):
        raise RuntimeError("the U7 tests must not run from the live ServerHub")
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


def wait_until(fn, timeout: float = 10.0, interval: float = 0.2):
    end = time.time() + timeout
    while True:
        v = fn()
        if v or time.time() >= end:
            return v
        time.sleep(interval)


def make_ctx(home, conf: dict | None = None, st=None):
    """A test-instance ctx (no server) with a FakeST unless `st` is given."""
    from hub import core
    from hub.testkit import FakeST
    ctx = core.build_ctx(home, test=True, overrides=conf, st=st if st is not None else FakeST(HUB_ID),
                         log_stderr=False, offline=False)
    for d in ctx.paths.tree():
        d.mkdir(parents=True, exist_ok=True)
    return ctx


def fake_exe(ctx, sha: str = "AB" * 32, version: str = "v2.1.7", size: int = 1234) -> None:
    """Point ctx.stproc at a small fake syncthing.exe with fixed metadata (no real exe is run)."""
    p = Path(ctx.home) / "fake-syncthing.exe"
    p.write_bytes(b"MZ fake")
    ctx.stproc.exe = p
    ctx.stproc.exe_info = lambda: {"version": version, "sha256": sha, "size": size, "exists": True}


def staging_env(base: Path, profile: Path | None = None, extra: dict | None = None, drop_claude: bool = True) -> dict:
    """os.environ + HUB_STAGING=1 + LOCALAPPDATA/APPDATA/TEMP/TMP inside `base` (+ USERPROFILE=profile)."""
    env = dict(os.environ)
    root = Path(profile) if profile else Path(base)
    dirs = {"LOCALAPPDATA": root / "AppData" / "Local", "APPDATA": root / "AppData" / "Roaming",
            "TEMP": root / "AppData" / "Local" / "Temp", "TMP": root / "AppData" / "Local" / "Temp"}
    for k, d in dirs.items():
        d.mkdir(parents=True, exist_ok=True)
        env[k] = str(d)
    if profile:
        env["USERPROFILE"] = str(profile)
        env["HOMEPATH"] = str(profile)[2:]
        env["HOMEDRIVE"] = str(profile)[:2]
    env["HUB_STAGING"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if drop_claude:
        env.pop("CLAUDECODE", None)
    env.update(extra or {})
    return env


def run_ps(args: list, env: dict | None = None, timeout: float = 300, cwd=None) -> tuple:
    """(rc, stdout+stderr) of powershell.exe <args> (a direct child: its ancestors include this test's)."""
    r = subprocess.run([POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass"] + list(args),
                       capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
                       env=env, stdin=subprocess.DEVNULL, cwd=cwd, creationflags=0x08000000)
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def ancestors() -> list:
    """Names of this process's ancestors (to know whether a claude.exe parent will make join.ps1 refuse)."""
    rc, out = run_ps(["-Command",
                      "$all=@{}; Get-CimInstance Win32_Process | ForEach-Object { $all[[int]$_.ProcessId]=$_ }; "
                      f"$c=$all[{os.getpid()}]; $n=@(); for($i=0;$i -lt 40 -and $c;$i++){{ $p=$all[[int]$c.ParentProcessId]; "
                      "if(-not $p -or $p.CreationDate -gt $c.CreationDate){break}; $n+=$p.Name; $c=$p }; $n -join '|'"])
    return [x for x in out.strip().split("|") if x]


# ---- launching join.ps1 without a claude.exe ancestor (WMI) ----------------------------------------------------------

RUNNER_PS1 = r"""param([string]$SpecPath)
$ErrorActionPreference = 'Stop'
$spec = [IO.File]::ReadAllText($SpecPath) | ConvertFrom-Json
foreach ($p in $spec.env.PSObject.Properties) { [Environment]::SetEnvironmentVariable($p.Name, [string]$p.Value, 'Process') }
[Environment]::SetEnvironmentVariable('CLAUDECODE', $null, 'Process')
$quoted = @()
foreach ($a in @($spec.args)) { $s = [string]$a; if ($s -match '[\s"]' -or $s -eq '') { $quoted += ('"' + $s.Replace('"', '\"') + '"') } else { $quoted += $s } }
$argLine = '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "' + $spec.script + '" ' + ($quoted -join ' ')
[IO.File]::WriteAllText($spec.cmd_file, $argLine)
$p = Start-Process -FilePath $spec.powershell -ArgumentList $argLine -WorkingDirectory $spec.cwd -NoNewWindow -PassThru `
        -RedirectStandardOutput $spec.out_file -RedirectStandardError $spec.err_file
$null = $p.Handle      # PowerShell 5.1: without reading the handle first, ExitCode is $null after the exit
[IO.File]::WriteAllText($spec.pid_file, [string]$p.Id)
$p.WaitForExit()
$code = $p.ExitCode
if ($null -eq $code) { $code = -999 }
[IO.File]::WriteAllText($spec.exit_file, [string]$code)
"""


class WmiRun:
    """Run `powershell -File <script> <args>` through WMI (Win32_Process.Create), so its parents are WmiPrvSE and a
    runner - not this test (whose ancestors include claude.exe when Claude Code runs the tests). The environment is
    taken from `env` (CLAUDECODE removed)."""

    def __init__(self, work: Path, name: str, script: Path, args: list, env: dict, cwd: Path):
        self.work = Path(work)
        self.work.mkdir(parents=True, exist_ok=True)
        self.name = name
        self.out_file = self.work / f"{name}.out.txt"
        self.err_file = self.work / f"{name}.err.txt"
        self.exit_file = self.work / f"{name}.exit.txt"
        self.pid_file = self.work / f"{name}.pid.txt"
        self.cmd_file = self.work / f"{name}.cmd.txt"
        for f in (self.out_file, self.err_file, self.exit_file, self.pid_file, self.cmd_file):
            if f.exists():
                f.unlink()
        runner = self.work / "u7-runner.ps1"
        runner.write_text(RUNNER_PS1, encoding="ascii")
        env = {k: v for k, v in env.items() if k.upper() != "CLAUDECODE"}
        spec = {"env": env, "args": [str(a) for a in args], "script": str(script), "cwd": str(cwd),
                "powershell": POWERSHELL, "out_file": str(self.out_file), "err_file": str(self.err_file),
                "exit_file": str(self.exit_file), "pid_file": str(self.pid_file), "cmd_file": str(self.cmd_file)}
        self.spec_file = self.work / f"{name}.spec.json"
        self.spec_file.write_text(json.dumps(spec), encoding="utf-8")
        cmdline = f'"{POWERSHELL}" -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{runner}" -SpecPath "{self.spec_file}"'
        ps = ("$si = New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -Property @{ ShowWindow = [uint16]0 }; "
              "$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{ CommandLine = $env:U7_CMD; "
              "CurrentDirectory = $env:U7_CWD; ProcessStartupInformation = $si }; "
              "'{0} {1}' -f $r.ReturnValue, $r.ProcessId")
        env2 = dict(os.environ)
        env2["U7_CMD"] = cmdline
        env2["U7_CWD"] = str(cwd)
        rc, out = run_ps(["-Command", ps], env=env2, timeout=60)
        parts = out.strip().split()
        if rc != 0 or len(parts) < 2 or parts[0] != "0":
            raise RuntimeError(f"WMI process create failed: {out!r}")
        self.runner_pid = int(parts[1])

    def done(self) -> bool:
        return self.exit_file.exists()

    def wait(self, timeout: float) -> int | None:
        end = time.time() + timeout
        while time.time() < end:
            if self.exit_file.exists():
                try:
                    return int(self.exit_file.read_text().strip())
                except ValueError:
                    time.sleep(0.3)
                    continue
            time.sleep(1)
        return None

    def output(self) -> str:
        out = ""
        for f in (self.out_file, self.err_file):
            try:
                out += f.read_text(encoding="utf-8", errors="replace")
            except OSError:
                pass
        return out

    def kill(self) -> None:
        for pid_src in (self.pid_file,):
            try:
                pid = int(pid_src.read_text().strip())
                kill_tree(pid)
            except (OSError, ValueError):
                pass
        kill_tree(self.runner_pid)


def kill_tree(pid: int) -> None:
    subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True, creationflags=0x08000000)


def processes_matching(text: str) -> list:
    """[(pid, name, commandline)] of processes whose command line or exe path contains `text` (case-insensitive)."""
    # the text travels in an environment variable (no quoting games); [char]9 = TAB (a '`t' inside single quotes
    # would stay a literal backtick-t in PowerShell)
    ps = ("$t = $env:U7_MATCH.ToLowerInvariant(); "
          "Get-CimInstance Win32_Process | Where-Object { ([string]$_.CommandLine + ' ' + [string]$_.ExecutablePath)"
          ".ToLowerInvariant().Contains($t) -and $_.ProcessId -ne $PID } | "
          "ForEach-Object { ('{0}' + [char]9 + '{1}' + [char]9 + '{2}') -f $_.ProcessId, $_.Name, "
          "(([string]$_.CommandLine) -replace '[\\r\\n]+', ' ') }")
    env = dict(os.environ)
    env["U7_MATCH"] = text
    rc, out = run_ps(["-Command", ps], env=env, timeout=60)
    rows = []
    for line in out.splitlines():
        parts = line.split("\t", 2)
        if len(parts) == 3 and parts[0].strip().isdigit():
            if "U7_MATCH" in parts[2] or "Get-CimInstance Win32_Process" in parts[2]:
                continue
            rows.append((int(parts[0].strip()), parts[1], parts[2]))
    return rows


def b64(s: str) -> str:
    return base64.b64encode(s.encode("utf-8")).decode("ascii")


def template_bytes(kind: str, part: str) -> bytes:
    from hub.ignore import read_template
    return read_template(kind, part)


def make_app(root: Path, name: str, kind: str, token_text: str = "FAKE-TEST-TOKEN-NOT-REAL") -> Path:
    """A fake app folder with the spec 6.2 fingerprint, a data\\config.json (a fake token that must never sync), a
    .venv and a __pycache__."""
    d = Path(root) / name
    files = {"rt": ["app/oanda.py", "app/account.py", "app/supervisor.py"], "hanko": ["app/hanko.py", "app/supervisor.py"],
             "tvc": ["app/runner.py", "app/layouts.py"]}[kind]
    for rel in files:
        p = d / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"# {name} {rel} (test fake)\n", encoding="utf-8")
    (d / "README.md").write_text(f"{name} test app\n", encoding="utf-8")
    (d / "data").mkdir(parents=True, exist_ok=True)
    (d / "data" / "config.json").write_text(json.dumps({"token": token_text}), encoding="utf-8")
    (d / ".venv" / "Lib").mkdir(parents=True, exist_ok=True)
    (d / ".venv" / "Lib" / "x.py").write_text("x = 1\n", encoding="utf-8")
    (d / "app" / "__pycache__").mkdir(parents=True, exist_ok=True)
    (d / "app" / "__pycache__" / "x.cpython-312.pyc").write_bytes(b"\x00pyc")
    return d
