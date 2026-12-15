"""Safe self-update of the hub code (homecloud-v2.md H17.3, H18). Used by hub\\upgrades.py; not a module of its own.

The canonical source is the repository working tree (hub.json `selfupdate.repo`, default C:\\Users\\princ\\ServerBuild\\repo
for the live hub; a test instance must name its own and may never use that one). H18 layout: server\\ holds the hub
code, server\\tests + server\\testdata the tests (they find the code as their parent folder). One self-update:
  1. prepare_workspace(stamp): a fresh copy of the repository (no .git) in stage\\selfupdate\\<stamp>\\work, and
     stage\\selfupdate\\<stamp>\\base.json (sha256 of every file) so the changes made there can be found later.
  2. Claude (or the owner through the assistant) changes files in work\\server\\...
  3. check(work): what would change in the live code, and the guard - enforced HERE, in code, not only by the prompt:
     the never-automatic paths, lines that touch security/trading/secrets, lines that add new powers (programs,
     network, registry, deleting, moving or writing files, code built at run time, fixed folders, internet
     addresses, raw HTML; Python lines are also read as code, so aliases and write modes are seen), the "tests are
     never added, changed or removed automatically" rule and the syncthing-options whitelist.
  4. run_tests(work): the repository's own hub test suites in the workspace (HUB_STAGING=1, temp profile folders);
     all must pass and at least one test must have run. (Review 2026-12-10: a new test would run here with the hub's
     rights, so new tests always need a person.)
  5. apply(...): copy work\\server's code over the live code (CODE_TOP only: never state\\, secrets\\, logs\\,
     syncthing-home\\, syncthing\\, releases\\, retired\\, hub.json, engine.json, and never hub.py), keep the previous
     code in stage\\selfupdate\\prev-<stamp>\\, write state\\selfupdate\\pending.json and exit with code 3 (the launcher
     starts the hub again). hub.py, the stable bootstrapper, then watches the new code and rolls it back.
     Only while nothing is busy: no deploy, no doctor or assistant turn, no earlier update pending, and - so Reverse
     Trading's 120 s lease survives the restart - every PC that shares Files is connected and Files is in sync.
  6. finish(): "healthy" -> copy the change into the repository working tree, git commit (+ push) through hub.json
     tools.git / tools.gh (skipped cleanly when missing), tell the owner; "rolled_back" -> a red chat card.
"""
from __future__ import annotations

import ast
import difflib
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from . import LIVE_HOME
from . import state as _state

DEFAULT_REPO = r"C:\Users\princ\ServerBuild\repo"
REAL_REPO = DEFAULT_REPO                                   # a test instance may never read or write this one
REAL_LIVE_HOME = r"C:\Users\princ\ServerHub"               # ... nor change this code (also when USERPROFILE is moved)
# What goes live from work\server (an allow-list: anything else in server\ is never copied live).
CODE_TOP = ("hub", "hubtool.py", "templates", "web", "docs")
# Instance folders/files of a hub home: never copied, never compared, never restored.
INSTANCE_TOP = {"hub.json", "engine.json", "state", "secrets", "logs", "syncthing-home", "syncthing", "releases",
                "retired", "stage", "tmp", "trash", "downloads", "doctor", "agent", "assistant"}
TEST_TOP = ("tests", "testdata")
SKIP_DIRS = {"__pycache__", ".git", "_tmp", ".pytest_cache", "node_modules", ".venv", "venv"}
SKIP_SUFFIXES = (".pyc", ".pyo", ".hubtmp")
WORK_SKIP_TOP = {"_upgrade", "_env", "_tmp", ".git"}      # the run's own scratch folders in the workspace
DEFAULT_TEST_PATTERNS = ["u4_*.py", "u5_test_*.py", "u6_*.py", "u7_*.py", "u10_test_*.py", "u11_*.py",
                         "u1[2-9]_*.py"]
CODE_SUFFIXES = (".py", ".js", ".mjs", ".html", ".htm", ".css", ".ps1", ".psm1", ".vbs", ".bat", ".cmd", ".cs")
MAX_FILES = 300
MAX_FILE_BYTES = 4 * 1024 * 1024
KEEP_PREV = 5
KEEP_WORK = 6
PYTHON = r"C:\Users\princ\AppData\Local\Programs\Python\Python312\python.exe"
NO_WINDOW = 0x08000000
STAMP_RE = re.compile(r"^\d{8}-\d{6}(-[a-z0-9]{1,12})?$")

# H17.2: the Syncthing options an automatic "syncthing-options" change may touch (never the 4000 KiB/s caps).
OPTION_WHITELIST = {"copiers", "hashers", "pullerMaxPendingKiB", "maxConcurrentIncomingRequestKiB", "setLowPriority",
                    "rescanIntervalS", "fsWatcherDelayS", "maxFolderConcurrency"}

# H17.2 "Never automatic", enforced on every file an update would add, change or remove.
NEVER_AUTOMATIC = {
    "hub.py": "the stable bootstrapper that checks and rolls back updates",
    "hub/__init__.py": "the module list and version the bootstrapper's health check relies on",
    "hub/selfupdate.py": "the self-update and its safety checks",
    "hub/upgrades.py": "the upgrade check and its safety checks",
    "templates/upgrades-prompt.md": "the hard limits of the upgrade check",
    "hub/fence.py": "the engine fence and the lease that protect Reverse Trading",
    "hub/engine_marker.py": "the trading engine marker and lease",
    "hub/apphealth.py": "the trading apps' engine alarms",
    "hub/legacy.py": "the trading apps and their engine guard",
    "hub/registry.py": "the app registry (which apps trade)",
    "hub/deploy.py": "the deploy gates of the apps (engine guard, approvals)",
    "hub/promote.py": "what writes into the live app folders",
    "hub/bootstrap.py": "the first copy of the trading apps",
    "hub/backport.py": "copying live app edits back",
    "hub/launcherio.py": "the launcher's app list",
    "hub/massdelete.py": "the mass-delete guard",
    "hub/web.py": "the web security checks (local only, X-HUB, Host and Origin)",
    "hub/config.py": "the live/test separation checks and the live paths",
    "hub/pairing.py": "who may join Home Cloud",
    "hub/agents.py": "what the hub may ask a computer to do",
    "hub/clouddrive.py": "the cloud file API's path checks (data and secret files are never served)",
    "hub/files.py": "the file API's live-app filter (data and secret files of the live apps are never served)",
    "hub/appdist.py": "the desktop app that every computer installs",
    "hub/tsserve.py": "Tailscale publishing (apps are never exposed)",
    "hub/secretscan.py": "the secret scan",
    "hub/log.py": "hiding secrets in the logs",
    "hub/ignore.py": "what is never synced (data and secrets)",
    "hub/doctor.py": "the doctor's tool restrictions",
    "hub/assistant.py": "the assistant's tool restrictions",
    "hub/simpleui.py": "the trading apps' API keys and the Reverse Trading book upload (the owner's app)",
    "hubtool.py": "the doctor's only tool",
    "templates/doctor-prompt.md": "the doctor's rules",
    "templates/assistant-CLAUDE.md": "the assistant's rules",
    "templates/APPLICATIONS-CLAUDE.md": "the rules for Claude on the computers",
    "templates/SERVER-APPS.md": "the rules for Claude on the computers",
    "templates/agent.ps1": "the agent on the computers (engine checks, parked autostarts)",
    "templates/agent.vbs": "the agent on the computers",
    "templates/join.ps1": "joining a computer (stops old trading engines)",
    "templates/leave.ps1": "leaving Home Cloud",
}
NEVER_GLOBS = [(re.compile(r"^templates/(stignore-[^/]*|stglobalignore)\.txt$", re.I),
                "what is never synced (data and secrets)"),
               # integration 2026-12-10: the owner's simple app (its tabs and its Settings tab with the API keys) is
               # exactly what the owner asked for; only a person changes it.
               (re.compile(r"^web/simple/", re.I), "the owner's app screen and its Settings tab (API keys)"),
               (re.compile(r"^web/dl/", re.I), "the desktop app package that every computer installs")]
# Published build output inside web\: never part of the code set (not in the repository, never compared, copied,
# saved or removed by a self-update). web\dl holds HomeCloud.zip, app.json and install.ps1 (the desktop app).
CODE_EXCLUDE_PREFIXES = ("web/dl/",)
NEVER_NAMES = {"config.json", "gateway.json", "hanko.json", "hub.json", "engine.json", "apps.json", "launcher.py",
               "gateway.py", "addapp.py"}
# Lines (added or removed) that mention any of these make a change "needs a person": security checks, the engine
# fence/lease/claims, the trading apps, the gateway, Claude's tool restrictions, data\ and secrets, bandwidth caps.
GUARD_TOKENS = [
    (re.compile(r"X-HUB", re.I), "the X-HUB security header"),
    (re.compile(r"local_only|from_gateway|gateway", re.I), "the gateway and local-only checks"),
    (re.compile(r"\bOrigin\b|bad host|[\"']Host[\"']"), "the Host and Origin checks"),
    (re.compile(r"0\.0\.0\.0|INADDR_ANY|bind\(\(\s*[\"']{2}"), "listening beyond this computer"),
    (re.compile(r"funnel|tailscale", re.I), "Tailscale"),
    (re.compile(r"\bfence|\blease\b|fence_ok_at", re.I), "the engine fence and lease"),
    (re.compile(r"engine\.json|engine_marker|\bclaim", re.I), "the trading engine marker and claims"),
    (re.compile(r"mass.?delete", re.I), "the mass-delete guard"),
    (re.compile(r"reverse.?trading|hankotrade|\bhanko|trading.?view|\btvc\b|oanda|acttrader", re.I),
     "the trading apps"),
    (re.compile(r"\b(8770|8771|8784|9770|9771|9784)\b"), "the trading apps' ports"),
    (re.compile(r"dangerously|bypassPermissions|permission.?mode|allowed.?tools|disallowed.?tools|--tools\b|"
                r"--restricted", re.I), "Claude's tool restrictions"),
    (re.compile(r"secret|api.?key|password|passwd|\btoken\b|credential", re.I), "secrets"),
    (re.compile(r"[\\/]data[\\/]|data\\\\", re.I), "data folders"),
    (re.compile(r"maxSendKbps|maxRecvKbps|max_kbps", re.I), "the 4000 KiB/s bandwidth caps"),
    (re.compile(r"apps\.json|launcher", re.I), "the launcher"),
    (re.compile(r"os\.system\(|shell\s*=\s*True", re.I), "running shell commands"),
]
# Lines an automatic change may not ADD to code files (hub\, templates\, web\): new powers need a person.
CAPABILITY_TOKENS = [
    (re.compile(r"\b(subprocess|Popen|os\.system|os\.popen|os\.startfile|os\.exec[lv]p?e?|os\.spawn\w*|"
                r"ShellExecute\w*|CreateProcess\w*|Start-Process|Invoke-Expression)\b"), "starting other programs"),
    (re.compile(r"\bimport\s+(socket|requests|httpx|aiohttp|ftplib|smtplib|telnetlib|xmlrpc|websockets?|urllib)\b|"
                r"\bfrom\s+(socket|urllib|http\.client|requests|httpx|aiohttp|xmlrpc)\b|"
                r"\bsocket\.(socket|create_connection)\b|\burllib\.request\b|\burlopen\b|\bhttp\.client\b|"
                r"\brequests\.(get|post|put|delete|Session)\b|\bInvoke-(WebRequest|RestMethod)\b|"
                r"\bNet\.WebClient\b|\bXMLHttpRequest\b|\bnew\s+(WebSocket|EventSource)\b|\bsendBeacon\b"),
     "network connections"),
    (re.compile(r"\b(winreg|_winreg|ctypes|cffi)\b|\bHKLM:|\bHKCU:|Registry::"),
     "Windows internals (registry, system calls)"),
    (re.compile(r"\b(shutil\.(rmtree|move|copy\w*|make_archive|unpack_archive|chown)|"
                r"os\.(remove|unlink|rmdir|removedirs|replace|renames?|open|fdopen|truncate|ftruncate|link|symlink|"
                r"chmod|chown|lchown|mkfifo|write|pwrite|writev)|io\.open|codecs\.open|_io\.|send2trash|fileinput|"
                r"sqlite3|shelve|dbm|FileHandler|"
                r"Remove-Item|Set-Content|Add-Content|Out-File|New-Item|Copy-Item|Move-Item|Rename-Item|"
                r"Clear-Content|WriteAll(Text|Bytes|Lines)|AppendAll(Text|Lines))\b|"
                r"\.(unlink|rmdir|rename|touch|symlink_to|hardlink_to|link_to|chmod|lchmod|extractall)\s*\(|"
                r"\.write_(text|bytes)\s*\("),
     "deleting, moving or writing files"),
    (re.compile(r"(?<![\w.])(eval|exec|compile|__import__)\s*\(|\bimportlib\b|\bimport\s+(pickle|marshal)\b|"
                r"\b(pickle|marshal)\.loads?\(|\bbase64\.\w*decode|\bcodecs\.decode\(|\bzlib\.decompress\(|"
                r"\bnew\s+Function\s*\("),
     "running code that is built at run time"),
    (re.compile(r"(?i)(?<![\w])[a-z]:[\\/]|\\\\\\\\[a-z0-9]|Path\.home\(|expanduser|USERPROFILE|HOMEPATH|HOMEDRIVE|"
                r"LOCALAPPDATA|\bAPPDATA\b|LIVE_HOME"), "fixed folders of this computer or the owner's folders"),
    (re.compile(r"(?i)\b(https?|wss?|ftp)://(?!127\.0\.0\.1[:/]|localhost[:/])"), "addresses on the internet"),
    (re.compile(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|<script\b[^>]*\bsrc=|@import\b", re.I),
     "building page content from text or loading outside content (a security risk)"),
]
# Kept for older callers only. Review 2026-12-10: check() no longer lets ANY new test through (a new test runs in
# the gate with the hub's rights, and a few ".." steps reach the live code), so this narrower list is not used there.
TEST_CAPABILITY_TOKENS = [CAPABILITY_TOKENS[i] for i in (0, 2, 4, 5, 6)]
WHY_WRITE = CAPABILITY_TOKENS[3][1]
WHY_RUNTIME = CAPABILITY_TOKENS[4][1]
# Python lines are also read as code (review 2026-12-10): the line rules above cannot see aliases
# (import os as o; o.remove(p)), write modes (open(p, "w"), Path.open("a")) or names built at run time.
PY_WRITE_CALLS = {
    "os.remove", "os.unlink", "os.rmdir", "os.removedirs", "os.replace", "os.rename", "os.renames", "os.open",
    "os.truncate", "os.ftruncate", "os.link", "os.symlink", "os.chmod", "os.chown", "os.lchown", "os.mkfifo",
    "os.write", "os.pwrite", "os.writev", "shutil.rmtree", "shutil.move", "shutil.copy", "shutil.copy2",
    "shutil.copyfile", "shutil.copytree", "shutil.copyfileobj", "shutil.copymode", "shutil.copystat",
    "shutil.make_archive", "shutil.unpack_archive", "shutil.chown", "send2trash.send2trash", "logging.FileHandler",
    "logging.handlers.RotatingFileHandler", "logging.handlers.TimedRotatingFileHandler",
    "logging.handlers.WatchedFileHandler", "sqlite3.connect", "shelve.open", "dbm.open", "fileinput.input",
    "fileinput.FileInput"}
# open-like calls: the position of their mode argument
PY_OPEN_CALLS = {"open": 1, "io.open": 1, "codecs.open": 1, "os.fdopen": 1, "gzip.open": 1, "gzip.GzipFile": 1,
                 "bz2.open": 1, "bz2.BZ2File": 1, "lzma.open": 1, "lzma.LZMAFile": 1, "tarfile.open": 1,
                 "tarfile.TarFile": 1, "zipfile.ZipFile": 1, "io.FileIO": 1}
PY_WRITE_METHODS = {"unlink", "rmdir", "rename", "touch", "symlink_to", "hardlink_to", "link_to", "chmod", "lchmod",
                    "write_text", "write_bytes", "extractall", "rmtree"}
PY_RUNTIME_NAMES = {"eval", "exec", "compile", "__import__", "globals", "locals", "vars", "breakpoint",
                    "__builtins__", "__loader__", "__spec__"}
PY_RUNTIME_QUAL = {"sys.modules", "importlib", "operator.attrgetter", "operator.methodcaller", "types.FunctionType",
                   "types.CodeType", "pickle.loads", "marshal.loads"}
PY_DUNDERS = {"__builtins__", "__globals__", "__subclasses__", "__code__", "__getattribute__", "__mro__", "__bases__",
              "__base__", "__dict__", "__closure__", "__loader__", "__spec__"}
PY_RISKY_MODULES = {"os", "shutil", "io", "codecs", "gzip", "bz2", "lzma", "tarfile", "zipfile", "sqlite3", "shelve",
                    "dbm", "fileinput", "send2trash", "logging", "logging.handlers"}
MODE_RE = re.compile(r"^[rwaxbtU+]{1,5}$")
TOKEN_LIKE = re.compile(rb"(gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,}|sk-ant-[A-Za-z0-9_-]{20,}|"
                        rb"xox[abpr]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|[0-9a-f]{32}-[0-9a-f]{32})")


class SelfUpdateError(Exception):
    pass


# ---- files ---------------------------------------------------------------------------------------------------------

def sha256_file(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest().upper()


def _norm(p) -> str:
    return os.path.normcase(os.path.abspath(str(p))).rstrip("\\/")


def inside(p, root) -> bool:
    """p is root or below it (case-insensitive, no symlink resolution needed for our checks)."""
    a, b = _norm(p), _norm(root)
    return a == b or a.startswith(b + os.sep)


def _is_link(path: Path) -> bool:
    try:
        return path.is_symlink() or path.is_junction()
    except (OSError, AttributeError):
        return False


def _walk(root: Path, top_filter=None, skip_top=()) -> dict:
    """{rel ("/" separators): sha256} of every file under root, without caches, .git, data\\ and secrets\\ folders,
    reparse points or temp files. top_filter: only these top-level names; skip_top: never these."""
    out = {}
    root = Path(root)
    if not root.is_dir():
        return out
    skip_top_l = {s.lower() for s in skip_top}
    for entry in sorted(os.scandir(root), key=lambda e: e.name):
        name = entry.name
        if top_filter is not None and name not in top_filter:
            continue
        if name.lower() in skip_top_l or name in SKIP_DIRS:
            continue
        p = Path(entry.path)
        if _is_link(p):
            continue
        if entry.is_file():
            if not name.endswith(SKIP_SUFFIXES):
                out[name] = sha256_file(p)
            continue
        if not entry.is_dir() or name.lower() in ("data", "secrets"):
            continue
        for dirpath, dirnames, filenames in os.walk(p):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and d.lower() not in ("data", "secrets")
                                 and not _is_link(Path(dirpath) / d))
            for fn in sorted(filenames):
                if fn.endswith(SKIP_SUFFIXES):
                    continue
                full = Path(dirpath) / fn
                if _is_link(full):
                    continue
                out[full.relative_to(root).as_posix()] = sha256_file(full)
    return out


def code_files(root) -> dict:
    """The live code set of a hub folder (what a self-update may replace): CODE_TOP only, without the published
    build output (CODE_EXCLUDE_PREFIXES)."""
    return {r: h for r, h in _walk(Path(root), top_filter=set(CODE_TOP)).items()
            if not r.lower().startswith(CODE_EXCLUDE_PREFIXES)}


# integration 2026-12-10: the doctor's two SOURCE files live in the code root's doctor\ folder (hub\doctor.py
# ensure_workdir copies them into a home's doctor\), and the v1 suites u5/u11 read them there. They belong to the
# repository and to the gate's workspace (or every gate run fails), but they are never copied live, compared or changed
# by a self-update (doctor\ stays an instance folder; check() refuses any workspace change outside CODE_TOP/TEST_TOP).
REPO_DOCTOR_SOURCES = {"server/doctor/claude.md", "server/doctor/hubtool.py"}


def _repo_rel_kept(rel: str) -> bool:
    """A repository-relative path that belongs to the tree (not an instance folder that a test left under server\\)."""
    if rel.lower() in REPO_DOCTOR_SOURCES:
        return True
    parts = rel.split("/")
    return not (parts[0] == "server" and len(parts) > 1 and parts[1].lower() in INSTANCE_TOP)


def tree_files(root) -> dict:
    """Every file of a workspace / repository copy (without its scratch folders and server\\ instance folders)."""
    return {r: h for r, h in _walk(Path(root), skip_top=WORK_SKIP_TOP).items() if _repo_rel_kept(r)}


def diff_sets(old: dict, new: dict) -> tuple:
    added = sorted(set(new) - set(old))
    removed = sorted(set(old) - set(new))
    changed = sorted(r for r in set(old) & set(new) if old[r] != new[r])
    return added, changed, removed


def digest(files: dict, removed=()) -> str:
    h = hashlib.sha256()
    for rel in sorted(files):
        h.update(f"{rel}\0{files[rel]}\n".encode("utf-8"))
    for rel in sorted(removed):
        h.update(f"-{rel}\n".encode("utf-8"))
    return h.hexdigest()[:20]


def _copy_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f"{dst.name}.{os.getpid()}.su.hubtmp")
    shutil.copy2(src, tmp)
    for n in range(40):
        try:
            os.replace(tmp, dst)
            return
        except PermissionError:
            if n == 39:
                try:
                    tmp.unlink()
                except OSError:
                    pass
                raise
            time.sleep(0.25)


def _unlink(p: Path) -> None:
    for n in range(20):
        try:
            if p.is_file():
                p.unlink()
            return
        except PermissionError:
            if n == 19:
                raise
            time.sleep(0.25)


def copy_tree_filtered(src: Path, dst: Path) -> int:
    """Copy a repository working tree into a fresh workspace (no .git, caches, data\\, secrets\\, built desktop
    binaries or instance folders under server\\). Returns the number of files."""
    files = tree_files(src)
    n = 0
    for rel in files:
        if rel.lower().startswith("desktop/out/"):
            continue
        parts = rel.split("/")
        d = dst.joinpath(*parts)
        d.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src.joinpath(*parts), d)
        n += 1
    return n


# ---- the guard -----------------------------------------------------------------------------------------------------

def never_reason(rel: str) -> str:
    """Why an update may never change this code path automatically ("" = it may)."""
    from .secretscan import secret_name
    r = rel.replace("\\", "/")
    low = r.lower()
    for k, why in NEVER_AUTOMATIC.items():
        if low == k.lower():
            return why
    for rx, why in NEVER_GLOBS:
        if rx.match(r):
            return why
    parts = low.split("/")
    if parts[-1] in NEVER_NAMES:
        return "a configuration or secret file"
    if any(p in ("data", "secrets") for p in parts):
        return "data and secret folders"
    if secret_name(r):
        return "a secret file"
    if parts[0] not in CODE_TOP:
        return "something outside the hub code"
    return ""


def line_problems(rel: str, old: bytes | None, new: bytes | None, capabilities=None) -> list:
    """Problems in the lines a change adds or removes: GUARD_TOKENS on both, `capabilities` (default: CAPABILITY_TOKENS
    for code files, none for documents) on added lines only; binary files; secrets in the new content."""
    from .secretscan import scan_bytes
    out = []
    if new is not None:
        if len(new) > MAX_FILE_BYTES:
            return [f"{rel}: the file is too big for an automatic change"]
        hits = scan_bytes(new)
        if hits or TOKEN_LIKE.search(new):
            out.append(f"{rel}: the new content looks like it holds a secret ({', '.join(hits) or 'token-like text'})")
    as_python = capabilities is None and rel.lower().endswith(".py")
    if capabilities is None:
        capabilities = CAPABILITY_TOKENS if rel.lower().endswith(CODE_SUFFIXES) else []
    try:
        old_s = (old or b"").decode("utf-8")
        new_s = (new or b"").decode("utf-8")
    except UnicodeDecodeError:
        return out + [f"{rel}: a binary file changed (needs a person)"]
    a, b = old_s.splitlines(), new_s.splitlines()
    seen = set()
    for line in difflib.unified_diff(a, b, lineterm="", n=0):
        if line.startswith(("+++", "---", "@@")) or not line[:1] in "+-":
            continue
        text = line[1:]
        rules = GUARD_TOKENS + (capabilities if line[0] == "+" else [])
        for rx, why in rules:
            if why not in seen and rx.search(text):
                seen.add(why)
                out.append(f"{rel}: the change touches {why} (line: {text.strip()[:80]})")
    if as_python and new is not None:
        for why, text in py_problems(old_s, new_s):
            if why not in seen:
                seen.add(why)
                out.append(f"{rel}: the change touches {why} (line: {text.strip()[:80]})")
    return out


def _mode_writes(call, pos: int, unknown_first: bool = False) -> bool:
    """True when an open-like call may open for writing: a write mode, or a mode that cannot be read off the code."""
    if any(isinstance(x, ast.Starred) for x in call.args):
        return True
    for kw in call.keywords:
        if kw.arg is None:                                    # **options: cannot tell
            return True
        if kw.arg == "mode":
            v = kw.value
            return not (isinstance(v, ast.Constant) and isinstance(v.value, str) and MODE_RE.match(v.value)
                        and not set(v.value) & set("wax+"))
    for i, v in enumerate(call.args[:pos + 1]):
        if isinstance(v, ast.Constant) and isinstance(v.value, str) and MODE_RE.match(v.value):
            if set(v.value) & set("wax+"):
                return True
        elif i == pos or (unknown_first and i == 0):
            if not isinstance(v, ast.Constant):
                return True                                   # a mode built at run time
    return False


def py_problems(old: str, new: str) -> list:
    """[(why, line)] for the lines a change adds to a Python file, read as code: write/delete/move calls also through
    aliases ("import os as o", "from shutil import copy as c"), open-like calls with a write mode (or a mode that is not
    written out), and names or attributes that reach code or modules at run time. Not valid Python -> one problem."""
    nl = lambda s: s.replace("\r\n", "\n").replace("\r", "\n").split("\n")   # the parser's own line numbers
    a, b = nl(old), nl(new)
    added = set()
    for tag, _i1, _i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag in ("replace", "insert"):
            added.update(range(j1 + 1, j2 + 1))
    if not added:
        return []
    try:
        tree = ast.parse(new.replace("\r\n", "\n"))
    except (SyntaxError, ValueError) as e:
        return [("Python code that cannot be checked (it is not valid Python)", str(e))]
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for al in node.names:
                aliases[al.asname or al.name.split(".")[0]] = al.name if al.asname else al.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for al in node.names:
                if al.name != "*":
                    aliases[al.asname or al.name] = f"{node.module}.{al.name}"

    def norm(q: str) -> str:
        for x, y in (("nt.", "os."), ("posix.", "os."), ("_io.", "io."), ("builtins.", "")):
            if q.startswith(x):
                return y + q[len(x):]
        return {"nt": "os", "posix": "os", "_io": "io"}.get(q, q)

    def qual(n):
        if isinstance(n, ast.Name):
            return norm(aliases.get(n.id, n.id))
        if isinstance(n, ast.Attribute):
            q = qual(n.value)
            return norm(q + "." + n.attr) if q else None
        return None

    def touches(n) -> bool:
        lo = getattr(n, "lineno", None)
        if lo is None:
            return False
        return any(i in added for i in range(lo, (getattr(n, "end_lineno", None) or lo) + 1))

    called = {id(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)}
    out = []

    def hit(why, n):
        out.append((why, b[n.lineno - 1] if 0 < n.lineno <= len(b) else ""))

    for n in ast.walk(tree):
        if not touches(n):
            continue
        if isinstance(n, ast.Import):
            for al in n.names:
                top = norm(al.name)
                if al.name.split(".")[0] in ("builtins", "nt", "posix", "_io"):
                    hit(WHY_RUNTIME if al.name == "builtins" else WHY_WRITE, n)
                elif top in ("fileinput", "sqlite3", "shelve", "dbm", "send2trash"):
                    hit(WHY_WRITE, n)
        elif isinstance(n, ast.ImportFrom):
            mod = norm(n.module or "")
            if mod == "builtins" or (n.module or "").split(".")[0] in ("builtins", "importlib"):
                hit(WHY_RUNTIME, n)
            for al in n.names:
                q = norm(f"{n.module}.{al.name}") if n.module else al.name
                if al.name == "*" and mod in PY_RISKY_MODULES | {"os", "io"}:
                    hit(WHY_WRITE, n)
                elif q in PY_WRITE_CALLS or q in PY_OPEN_CALLS or al.name in PY_WRITE_METHODS:
                    hit(WHY_WRITE, n)
        elif isinstance(n, ast.Call):
            f = n.func
            q = qual(f) or ""
            if q in PY_WRITE_CALLS:
                hit(WHY_WRITE, n)
            elif q in PY_OPEN_CALLS:
                if _mode_writes(n, PY_OPEN_CALLS[q]):
                    hit(WHY_WRITE, n)
            elif isinstance(f, ast.Attribute):
                if f.attr in PY_WRITE_METHODS:
                    hit(WHY_WRITE, n)
                elif f.attr in ("open", "fdopen") and q.split(".")[0] not in aliases:
                    if _mode_writes(n, 1, unknown_first=True):      # Path.open(mode) / obj.open(name, mode)
                        hit(WHY_WRITE, n)
                elif f.attr == "replace" and len(n.args) == 1 and not n.keywords:
                    hit(WHY_WRITE, n)                                # Path.replace(target) (str.replace takes 2)
            elif isinstance(f, ast.Name) and f.id in ("getattr", "setattr", "delattr"):
                name = n.args[1] if len(n.args) > 1 else None
                if not (isinstance(name, ast.Constant) and isinstance(name.value, str)):
                    hit(WHY_RUNTIME, n)
                elif name.value in PY_WRITE_METHODS | PY_DUNDERS | {"open", "fdopen", "remove", "replace", "system",
                                                                     "popen", "startfile", "copy", "copyfile", "move"}:
                    hit(WHY_WRITE if name.value not in PY_DUNDERS else WHY_RUNTIME, n)
        elif isinstance(n, ast.Name):
            q = norm(aliases.get(n.id, n.id))
            if n.id in PY_RUNTIME_NAMES or q in PY_RUNTIME_NAMES:
                hit(WHY_RUNTIME, n)
            elif id(n) not in called and (q in PY_OPEN_CALLS or q in PY_WRITE_CALLS):
                hit(WHY_WRITE, n)                                    # passed around: open / os.remove as a value
        elif isinstance(n, ast.Attribute):
            q = qual(n) or ""
            if n.attr in PY_DUNDERS:
                hit(WHY_RUNTIME, n)
            elif q in PY_RUNTIME_QUAL or q.split(".")[0] == "importlib":
                hit(WHY_RUNTIME, n)
            elif id(n) not in called and (q in PY_WRITE_CALLS or q in PY_OPEN_CALLS or n.attr in PY_WRITE_METHODS):
                hit(WHY_WRITE, n)
    return out


def options_snapshot(code_root: Path, python: str = PYTHON) -> dict:
    """The Syncthing option values a hub code tree sets (hub.st), read in a separate, isolated python."""
    prog = ("import json,sys; sys.path.insert(0, sys.argv[1]); from hub import st; "
            "print(json.dumps({'server': st.options_31('tcp://127.0.0.1:22000', 4000, False), "
            "'pc': st.options_31('tcp://127.0.0.1:22000', 4000, True), 'folder': dict(st.FOLDER_32)}, "
            "sort_keys=True, default=str))")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("PYTHON")}
    env.update(HUB_STAGING="1", PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")
    # 2026-12-14: a fresh, empty bytecode cache for every read. A stale hub\__pycache__\st.*.pyc with the same size and
    # second as an edited st.py (e.g. "maxConflicts": 10 -> 20) was used instead of the new source, so an option
    # change could go unseen.
    # (-I ignores PYTHON* variables, so the cache place and "write nothing" go on the command line)
    with tempfile.TemporaryDirectory(prefix="hc-opts-") as pyc:
        r = subprocess.run([python, "-I", "-B", "-X", "pycache_prefix=" + pyc, "-c", prog, str(code_root)],
                           capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=90, env=env, stdin=subprocess.DEVNULL,
                           cwd=str(code_root), creationflags=NO_WINDOW)
    if r.returncode != 0:
        raise SelfUpdateError(f"could not read the Syncthing options of {code_root}: {(r.stderr or '')[-300:]}")
    return json.loads(r.stdout.strip().splitlines()[-1])


def options_problems(old: dict, new: dict) -> tuple:
    """(problems, changed option names) between two options_snapshot() results."""
    problems, changed = [], []
    for part in ("server", "pc", "folder"):
        a, b = old.get(part) or {}, new.get(part) or {}
        for k in sorted(set(a) | set(b)):
            if a.get(k) != b.get(k):
                if k not in OPTION_WHITELIST:
                    problems.append(f"the Syncthing option {k} ({part}) is not one an automatic change may touch")
                elif k not in changed:
                    changed.append(k)
    return problems, changed


def local_remote(url: str) -> bool:
    """True for a git remote that is a folder on this computer (what a TEST instance may push to)."""
    u = str(url or "").strip()
    if u.lower().startswith("file://"):
        return True
    if "://" in u or re.match(r"^[^/\\]+@[^:]+:", u):
        return False
    return bool(re.match(r"^([A-Za-z]:[\\/]|\\\\|/)", u))


# ---- the self-update ---------------------------------------------------------------------------------------------

class SelfUpdate:
    """ctx.selfupdate (created by hub.upgrades). See the module text."""

    def __init__(self, ctx, stopper=None, clock=time.time):
        self.ctx = ctx
        self.log = ctx.logger("selfupdate")
        self.clock = clock
        self.stopper = stopper                    # tests: a callable(code) instead of stopping the hub process
        self.dir = Path(ctx.paths.state) / "selfupdate"
        self.pending_file = self.dir / "pending.json"
        self.ready_file = self.dir / "ready.json"
        self.history_dir = self.dir / "history"
        self.stage = Path(ctx.paths.stage) / "selfupdate"
        self.code_root = Path(ctx.paths.code_root)
        self._lock = threading.RLock()
        self.testing = None                       # {"stamp", "suite", "since"} while tests run

    # -- config --
    def cfg(self, key: str, default=None):
        v = self.ctx.conf.get_path(f"selfupdate.{key}", None)
        return default if v is None else v

    def repo(self) -> Path:
        """The repository working tree. Live: hub.json selfupdate.repo or DEFAULT_REPO. A test instance must name its
        own (never the real one, so a test can never commit to or push the owner's repository)."""
        v = str(self.cfg("repo", "") or "").strip()
        if self.ctx.test or os.environ.get("HUB_STAGING") == "1":
            if not v:
                raise SelfUpdateError("this test instance has no repository (hub.json selfupdate.repo)")
            if inside(v, REAL_REPO) or inside(REAL_REPO, v):
                raise SelfUpdateError("a test instance may not use the owner's repository " + REAL_REPO)
        p = Path(v or DEFAULT_REPO)
        if not p.is_absolute():
            raise SelfUpdateError(f"selfupdate.repo must be a full path, not {v!r}")
        return p

    def test_patterns(self) -> list:
        pats = self.cfg("test_patterns", None)
        if isinstance(pats, list) and pats and all(isinstance(p, str) and re.fullmatch(r"[A-Za-z0-9_*?\[\]\-.]+", p)
                                                     for p in pats):
            return pats
        return list(DEFAULT_TEST_PATTERNS)

    def python(self) -> str:
        return str(getattr(self.ctx.paths, "python", "") or PYTHON)

    def tool(self, name: str) -> Path | None:
        v = self.ctx.conf.get_path(f"tools.{name}", None)
        if isinstance(v, str) and v.strip():
            p = Path(v.strip())
            if p.is_absolute() and p.is_file():
                return p
        return None

    # -- small state helpers --
    def pending(self) -> dict | None:
        rec = _state.read_json(self.pending_file, default=None)
        return rec if isinstance(rec, dict) else None

    def ready(self) -> dict | None:
        rec = _state.read_json(self.ready_file, default=None)
        return rec if isinstance(rec, dict) else None

    def history(self, n: int = 20) -> list:
        out = []
        if self.history_dir.is_dir():
            for p in sorted(self.history_dir.glob("*.json"), reverse=True)[:n]:
                rec = _state.read_json(p, default=None)
                if isinstance(rec, dict):
                    out.append(rec)
        return out

    def _chat(self, kind: str, text: str, choices=None) -> dict | None:
        chat = getattr(self.ctx, "chat", None)
        if chat is None:
            self.log.info("(no chat) %s: %s", kind, text)
            return None
        try:
            return chat.post("hub", kind, text, choices=choices)
        except Exception:
            self.log.exception("could not post to the chat")
            return None

    # -- workspace --
    def new_stamp(self) -> str:
        return time.strftime("%Y%m%d-%H%M%S", time.localtime(self.clock())) + "-" + os.urandom(2).hex()

    def prepare_workspace(self, stamp: str) -> Path:
        """A fresh copy of the repository working tree in stage\\selfupdate\\<stamp>\\work (+ base.json)."""
        if not STAMP_RE.match(stamp):
            raise SelfUpdateError(f"bad stamp {stamp!r}")
        repo = self.repo()
        if not (repo / "server" / "hub").is_dir() or not (repo / "server" / "tests").is_dir():
            raise SelfUpdateError(f"the repository {repo} is missing or has no server\\hub and server\\tests; "
                                  "hub-code upgrades need it (H18)")
        top = self.stage / stamp
        work = top / "work"
        if work.exists():
            shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        n = copy_tree_filtered(repo, work)
        _state.write_json_atomic(top / "base.json", {"stamp": stamp, "repo": str(repo), "at": self.clock(),
                                                     "files": tree_files(work)})
        (work / "_upgrade").mkdir(exist_ok=True)
        self.log.info("workspace %s prepared from %s (%d files)", work, repo, n)
        return work

    def base_of(self, work: Path) -> dict:
        rec = _state.read_json(Path(work).parent / "base.json", default=None)
        if not isinstance(rec, dict) or not isinstance(rec.get("files"), dict):
            raise SelfUpdateError(f"{Path(work).parent / 'base.json'} is missing")
        return rec

    # -- check (the guard) --
    def check(self, work) -> dict:
        """What applying this workspace would change, and every reason it may not happen automatically.
        {"added","changed","removed","problems","notes","options_changed","digest","workspace_changes"}"""
        work = Path(work)
        server = work / "server"
        base = self.base_of(work)["files"]
        problems, notes = [], []
        # 1. what was changed in the workspace (Claude's edits) - only hub code; the tests are never touched
        now = tree_files(work)
        w_add, w_chg, w_rem = diff_sets(base, now)
        for rel in w_add + w_chg + w_rem:
            parts = rel.split("/")
            if parts[0] != "server" or len(parts) < 2:
                problems.append(f"{rel}: outside the hub code (only server\\ may change)")
            elif parts[1] in TEST_TOP:
                if rel in w_add:
                    # review 2026-12-10: a new test runs in the gate with the hub's rights (a few ".." steps from the
                    # workspace reach the live code), so no automatic change may bring one
                    problems.append(f"{rel}: a new test was added (new tests run on the server with the hub's rights "
                                    "while the update is tested, so a person must read them first; the test can be "
                                    "described in the report instead)")
                else:
                    problems.append(f"{rel}: an existing test was changed or removed (the tests are the safety gate "
                                    "and are never changed automatically)")
            elif parts[1] not in CODE_TOP:
                problems.append(f"{rel}: outside the hub code")
            elif "/".join(parts[1:]).lower().startswith(CODE_EXCLUDE_PREFIXES):
                problems.append(f"{rel}: published build output (never changed automatically)")
        # 2. the live code may not differ from the repository the workspace came from (both without the build
        # output in CODE_EXCLUDE_PREFIXES, which code_files() leaves out too)
        live = code_files(self.code_root)
        base_code = {r[len("server/"):]: h for r, h in base.items()
                     if r.startswith("server/") and r.split("/")[1] in CODE_TOP
                     and not r[len("server/"):].lower().startswith(CODE_EXCLUDE_PREFIXES)}
        drift = sorted(r for r in set(live) | set(base_code) if live.get(r) != base_code.get(r))
        if drift:
            problems.append(f"the live hub code and the repository differ in {len(drift)} file(s) (for example "
                            f"{', '.join(drift[:3])}); an automatic update needs them to be the same")
        # 3. what would change live
        new = code_files(server)
        added, changed, removed = diff_sets(live, new)
        allc = added + changed + removed
        if len(allc) > MAX_FILES:
            problems.append(f"{len(allc)} files would change; that is too many for an automatic update")
        for rel in allc:
            why = never_reason(rel)
            if why:
                problems.append(f"{rel}: never changed automatically ({why})")
                continue
            old = (self.code_root / rel).read_bytes() if rel in live else None
            nb = (server / rel).read_bytes() if rel in new else None
            problems.extend(line_problems(rel, old, nb))
        # 4. syncthing-options: only whitelisted option values may change
        opt_changed = []
        if "hub/st.py" in changed:
            try:
                opt_p, opt_changed = options_problems(options_snapshot(self.code_root, self.python()),
                                                      options_snapshot(server, self.python()))
                problems.extend(opt_p)
            except (SelfUpdateError, OSError, ValueError, subprocess.SubprocessError) as e:
                problems.append(f"hub/st.py: the Syncthing options could not be compared ({e})")
        if not allc:
            notes.append("nothing in the live code would change")
        return {"added": added, "changed": changed, "removed": removed, "problems": problems, "notes": notes,
                "options_changed": opt_changed, "digest": digest(new, removed),
                "workspace_changes": {"added": w_add, "changed": w_chg, "removed": w_rem}}

    # -- tests --
    def test_env(self, work: Path) -> dict:
        from .doctor import clean_env
        env = clean_env()
        root = Path(work) / "_env"
        for k, sub in (("LOCALAPPDATA", "lad"), ("APPDATA", "ad"), ("TEMP", "t"), ("TMP", "t")):
            d = root / sub
            d.mkdir(parents=True, exist_ok=True)
            env[k] = str(d)
        # USERPROFILE stays: hub.config anchors its live-folder guards (test isolation) on it, so a test can never
        # point a test instance at the real Cloud, ServerHub or OneDrive folders.
        env.update(HUB_STAGING="1", PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")
        for k in ("U5_T5", "PORT", "APP_PORT", "HOST", "PYTHONPATH", "PYTHONHOME", "HUB_TEST_TMP",
                  "HUB_SELFUPDATE_HEALTH_S", "U17_REAL_CLAUDE"):
            env.pop(k, None)
        return env

    def run_tests(self, work, patterns=None, timeout_s: float | None = None) -> dict:
        """Every suite in the workspace, one after the other. {"ok","suites":[...],"seconds","ran"}."""
        from .doctor import _Job, kill_tree
        work = Path(work)
        server = work / "server"
        logs = work.parent / "test-logs"
        logs.mkdir(parents=True, exist_ok=True)
        patterns = list(patterns or self.test_patterns())
        timeout_s = float(timeout_s or self.cfg("test_timeout_s", 1800))
        env = self.test_env(work)
        t_all = time.monotonic()
        suites = []
        for pat in patterns:
            if self.ctx.stopping.is_set():
                suites.append({"pattern": pat, "rc": None, "ok": False, "result": "the hub is stopping"})
                break
            self.testing = {"stamp": work.parent.name, "suite": pat, "since": self.clock()}
            name = re.sub(r"[^A-Za-z0-9_]", "", pat) or "suite"
            logf = logs / f"{name}.txt"
            t0 = time.monotonic()
            with open(logf, "wb") as out:
                job = _Job()
                p = subprocess.Popen([self.python(), "-m", "unittest", "discover", "-s", "tests", "-p", pat, "-v"],
                                     cwd=str(server), env=env, stdin=subprocess.DEVNULL, stdout=out,
                                     stderr=subprocess.STDOUT, creationflags=NO_WINDOW)
                job.assign(p)
                rc, why = None, ""
                while True:
                    try:
                        rc = p.wait(1.0)
                        break
                    except subprocess.TimeoutExpired:
                        if time.monotonic() - t0 > timeout_s:
                            why = f"timed out after {int(timeout_s)} s"
                        elif self.ctx.stopping.is_set():
                            why = "the hub is stopping"
                        else:
                            continue
                        kill_tree(p, job)
                        try:
                            p.wait(15)
                        except subprocess.TimeoutExpired:
                            pass
                        break
                job.close()
            tail = _state.tail_lines(logf, 40)
            ran = None
            for line in tail:
                m = re.match(r"^Ran (\d+) tests? in", line)
                if m:
                    ran = int(m.group(1))
            last = next((ln for ln in reversed(tail) if re.match(r"^(OK|FAILED|NO TESTS RAN)\b", ln)), "")
            if rc == 5 and ran == 0 and not why:              # Python 3.12: a pattern without tests exits 5
                rc, last = 0, "no tests match this pattern"
            ok = rc == 0 and not why
            suites.append({"pattern": pat, "rc": rc, "ok": ok, "ran": ran, "result": why or last or f"exit {rc}",
                           "seconds": round(time.monotonic() - t0, 1), "log": str(logf)})
            self.log.info("tests %s in %s: %s", pat, work, suites[-1]["result"])
            if not ok:
                break
        self.testing = None
        total = sum(int(s.get("ran") or 0) for s in suites)
        ok = bool(suites) and all(s["ok"] for s in suites) and len(suites) == len(patterns) and total > 0
        if suites and all(s["ok"] for s in suites) and total == 0:
            suites.append({"pattern": "(all)", "rc": None, "ok": False, "ran": 0,
                           "result": "no test ran at all, so nothing was proven"})
        return {"ok": ok, "suites": suites, "seconds": round(time.monotonic() - t_all, 1), "ran": total}

    # -- gates --
    def boot_module(self):
        """hub.py (the running bootstrapper, or loaded from the code folder for its restore())."""
        main = sys.modules.get("__main__")
        if callable(getattr(main, "restore", None)) and callable(getattr(main, "guard_serve", None)):
            return main
        spec = importlib.util.spec_from_file_location("homecloud_boot", str(self.code_root / "hub.py"))
        mod = importlib.util.module_from_spec(spec)
        saved = list(sys.path)                       # hub.py puts its own folder first on sys.path: undo that here
        try:
            spec.loader.exec_module(mod)
        finally:
            sys.path[:] = saved
        return mod

    def can_apply(self) -> tuple:
        """(ok, why): this hub may change its own code: the right code folder, and started through the v2 hub.py
        (which checks a new version and rolls it back) - or a test stopper."""
        staged = self.ctx.test or os.environ.get("HUB_STAGING") == "1"
        if staged and (inside(self.code_root, LIVE_HOME) or inside(self.code_root, REAL_LIVE_HOME)):
            return False, "a test instance never changes the live hub code"
        if not staged and _norm(self.code_root) != _norm(self.ctx.paths.home):
            return False, f"the hub code ({self.code_root}) is not its home ({self.ctx.paths.home}); not updated"
        if self.stopper is not None:
            return True, ""
        main = sys.modules.get("__main__")
        if callable(getattr(main, "homecloud_request_exit", None)) and callable(getattr(main, "guard_serve", None)):
            run = _state.read_json(Path(self.ctx.paths.state) / "hub-run.json", default={}) or {}
            if run.get("pid") != os.getpid():
                return False, "this process is not the running hub (hub.py serve)"
            return True, ""
        return False, ("this hub was not started through the v2 hub.py, which checks a new version and rolls it "
                       "back; updates are not applied")

    def claude_busy(self) -> str:
        """A doctor run or an assistant turn that a restart would cut off ("" = none)."""
        doc = getattr(self.ctx, "doctor", None)
        try:
            if doc is not None and (doc.status() or {}).get("running"):
                return "the doctor is working on something"
        except Exception:
            return "the doctor's state could not be read"
        asst = getattr(self.ctx, "assistant", None)
        try:
            fn = getattr(asst, "busy", None)
            if callable(fn) and fn():
                return "Claude is answering in the chat"
            if asst is not None and callable(getattr(asst, "status", None)) and (asst.status() or {}).get("running"):
                return "Claude is answering in the chat"
        except Exception:
            return "the assistant's state could not be read"
        return ""

    def lease_risk(self) -> str:
        """Why a hub restart now could leave Reverse Trading view-only longer than its 120 s lease ("" = it cannot).
        After a start the fence renews the lease only once every PC that shares Files has connected and asus's
        Files folder is in sync (hub\\fence.py); so a restart is safe only while that is already true."""
        fence = getattr(self.ctx, "fence", None)
        try:
            lease = fence.lease_status() if fence is not None else {}
        except Exception:
            lease = {}
        if not lease.get("ok"):
            return ""                         # no lease is being renewed now (no engine here, standby, ...)
        st = getattr(self.ctx, "st", None)
        if st is None or not getattr(st, "enabled", False):
            return ""
        try:
            if not st.health():
                return "Syncthing on this server is not answering"
            my = str(st.my_id() or "")
            folder = next((f for f in st.folders() or [] if isinstance(f, dict) and f.get("id") == "files"), None)
            devs = [str(d.get("deviceID") or "") for d in ((folder or {}).get("devices") or []) if isinstance(d, dict)]
            devs = [d for d in devs if d and d != my]
            if not devs:
                return ""
            names = {str(d.get("deviceID")): str(d.get("name") or "") for d in st.devices() or [] if isinstance(d, dict)}
            conns = (st.connections() or {}).get("connections") or {}
            off = [names.get(d) or d[:7] for d in devs if not (conns.get(d) or {}).get("connected")]
            if off:
                return (f"{', '.join(off)} is offline, and after a restart Reverse Trading would stay view-only "
                        "until it is back")
            db = st.db_status("files") or {}
            if db.get("state") != "idle" or any(int(db.get(k) or 0) for k in ("needTotalItems", "needFiles",
                                                                                 "needDeletes")):
                return "the Files folder is still syncing (the trading lease needs it in sync after a restart)"
        except Exception as e:
            return f"Syncthing could not be asked ({type(e).__name__})"
        return ""

    def busy(self, restart: bool = True) -> str:
        """Why an update may not go live right now ("" = it may). restart=False: for work that does not restart the
        hub (the Syncthing swap)."""
        rec = self.pending()
        if rec is not None:
            return f"the previous update ({rec.get('stamp')}) is still being checked or finished"
        if self.ctx.stopping.is_set():
            return "the hub is stopping"
        dep = getattr(self.ctx, "deploy", None)
        try:
            if dep is not None and dep.busy_deploy_ids():
                return "a deploy is running"
        except Exception:
            return "the deployer's state could not be read"
        if restart:
            why = self.claude_busy() or self.lease_risk()
            if why:
                return why
        return ""

    def baseline(self) -> dict:
        mods = sorted(n for n, m in (self.ctx.modules or {}).items() if (m or {}).get("loaded"))
        try:
            adopted = bool((self.ctx.stproc.status() or {}).get("adopted")) if self.ctx.stproc else False
        except Exception:
            adopted = False
        try:
            fs = (self.ctx.fence.status() or {}) if self.ctx.fence else {}
        except Exception:
            fs = {}
        return {"modules": mods, "syncthing": adopted, "fence": bool(fs.get("checked_at")),
                "lease_ok": bool((fs.get("lease") or {}).get("ok"))}

    def _exit_hub(self, code: int = 3) -> None:
        if self.stopper is not None:
            self.stopper(code)
            return
        main = sys.modules.get("__main__")
        fn = getattr(main, "homecloud_request_exit", None)
        if callable(fn):
            fn(code)
            return
        raise SelfUpdateError("the hub cannot be restarted from here")

    # -- apply --
    def apply(self, work, stamp: str, title: str, source: str = "", commit_message: str = "", keys=(),
              tested_digest: str = "") -> dict:
        """Put a tested workspace live and restart the hub (exit code 3). Returns {"applied", "why", ...}."""
        work = Path(work)
        with self._lock:
            ok, why = self.can_apply()
            if not ok:
                return {"applied": False, "retry": False, "why": why}
            why = self.busy()
            if why:
                return {"applied": False, "retry": True, "why": why}
            chk = self.check(work)
            if chk["problems"]:
                return {"applied": False, "retry": False, "why": "; ".join(chk["problems"][:5]), "check": chk}
            if not (chk["added"] or chk["changed"] or chk["removed"]):
                return {"applied": False, "retry": False, "why": "nothing to change"}
            if not tested_digest or chk["digest"] != tested_digest:
                return {"applied": False, "retry": False,
                        "why": "the code changed after the tests ran; it has to be tested again"}
            server = work / "server"
            prev = self.stage / f"prev-{stamp}"
            if prev.exists():
                shutil.rmtree(prev, ignore_errors=True)
            live = code_files(self.code_root)
            for rel in live:                                     # the complete previous code
                d = prev.joinpath(*rel.split("/"))
                d.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(self.code_root.joinpath(*rel.split("/")), d)
            for rel in chk["changed"] + chk["removed"]:
                if sha256_file(prev.joinpath(*rel.split("/"))) != live[rel]:
                    return {"applied": False, "retry": True, "why": f"{rel} changed while it was being saved"}
            rec = {"schema": 1, "stamp": stamp, "state": "applying", "code_root": str(self.code_root),
                   "home": str(self.ctx.paths.home), "prev_dir": str(prev), "work": str(work),
                   "added": chk["added"], "changed": chk["changed"], "removed": chk["removed"],
                   "baseline": self.baseline(), "title": str(title)[:300], "source": str(source)[:200],
                   "commit_message": str(commit_message or title)[:2000], "keys": [str(k)[:80] for k in keys][:20],
                   "options_changed": chk["options_changed"], "digest": chk["digest"],
                   "applied_at": self.clock(), "applied_pid": os.getpid(), "runs": []}
            _state.write_json_atomic(self.pending_file, rec)
            try:
                for rel in chk["added"] + chk["changed"]:
                    _copy_file(server.joinpath(*rel.split("/")), self.code_root.joinpath(*rel.split("/")))
                for rel in chk["removed"]:
                    _unlink(self.code_root.joinpath(*rel.split("/")))
                shutil.rmtree(self.code_root / "hub" / "__pycache__", ignore_errors=True)
                after = code_files(self.code_root)
                bad = [r for r in chk["added"] + chk["changed"] if after.get(r) != sha256_file(server / r)]
                bad += [r for r in chk["removed"] if r in after]
                if bad:
                    raise SelfUpdateError(f"not copied correctly: {', '.join(bad[:5])}")
            except Exception as e:                                # put the old code back at once, stay running
                self.log.error("self-update %s failed while copying: %s; restoring", stamp, e)
                problems = self.boot_module().restore(rec, str(self.code_root))
                rec.update(state="rolled_back" if not problems else "rollback_failed", rolled_back_at=self.clock(),
                           rollback_reason=f"copying the new version failed: {e}", rollback_problems=problems[:20])
                _state.write_json_atomic(self.pending_file, rec)
                self.finish(here=True)
                return {"applied": False, "retry": False, "why": f"copying failed: {e}"}
            rec["state"] = "applied"
            _state.write_json_atomic(self.pending_file, rec)
            self.log.warning("self-update %s is live (%d added, %d changed, %d removed); restarting the hub",
                             stamp, len(chk["added"]), len(chk["changed"]), len(chk["removed"]))
            try:
                self._exit_hub(3)
            except SelfUpdateError as e:                           # cannot happen after can_apply(); be safe anyway
                self.log.error("%s; restoring the previous code", e)
                problems = self.boot_module().restore(rec, str(self.code_root))
                rec.update(state="rolled_back" if not problems else "rollback_failed", rolled_back_at=self.clock(),
                           rollback_reason=str(e), rollback_problems=problems[:20])
                _state.write_json_atomic(self.pending_file, rec)
                self.finish(here=True)
                return {"applied": False, "retry": False, "why": str(e)}
            return {"applied": True, "stamp": stamp, "added": chk["added"], "changed": chk["changed"],
                    "removed": chk["removed"]}

    # -- ready updates (tested, waiting for a quiet moment or for the owner's OK) --
    def offer(self, work, stamp: str, title: str, source: str, commit_message: str, keys, tested_digest: str,
              needs_ok: bool, keep_h: float) -> dict:
        old = self.ready()
        if old:
            self.drop_ready("a newer tested update replaced it")
        rec = {"stamp": stamp, "work": str(work), "title": title, "source": source, "commit_message": commit_message,
               "keys": list(keys), "digest": tested_digest, "needs_ok": bool(needs_ok), "approved": False,
               "created": self.clock(), "expires": self.clock() + float(keep_h) * 3600, "msg_id": None}
        # review 2026-12-10: no chat question any more (it popped up on every PC as "Home Cloud needs you" and the
        # owner's app cannot answer it). An update that needs the OK is a card on the app's home screen
        # (Upgrades.needs_you) and Claude in the app can answer it (hubtool upgrades do|no ready).
        _state.write_json_atomic(self.ready_file, rec)
        return rec

    def waiting_for_ok(self) -> dict | None:
        """The tested update that waits for the owner's OK (not expired, not yet approved), or None."""
        rec = self.ready()
        if not rec or not rec.get("needs_ok") or rec.get("approved"):
            return None
        if self.clock() > float(rec.get("expires") or 0):
            return None
        return rec

    def answer(self, yes: bool) -> bool:
        """The owner's answer to the update that waits for an OK (app card or Claude in the app). False: none waits."""
        with self._lock:
            rec = self.waiting_for_ok()
            if not rec:
                return False
            if yes:
                rec["approved"] = True
                rec["approved_at"] = self.clock()
                _state.write_json_atomic(self.ready_file, rec)
            else:
                self.drop_ready("the owner said no")
            return True

    def answer_ready(self, msg_id: str, yes: bool) -> bool:
        """An answer to a chat question an older version posted (kept so such a question still works)."""
        rec = self.ready()
        if not rec or not msg_id or rec.get("msg_id") != msg_id:
            return False
        if yes:
            rec["approved"] = True
            _state.write_json_atomic(self.ready_file, rec)
        else:
            self.drop_ready("the owner said no", resolve=False)    # the owner's answer closes the question
        return True

    def drop_ready(self, why: str, resolve: bool = True) -> None:
        rec = self.ready()
        if rec:
            self.log.info("ready update %s dropped: %s", rec.get("stamp"), why)
            chat = getattr(self.ctx, "chat", None)
            if resolve and chat is not None and rec.get("msg_id"):
                try:
                    chat.resolve_question(rec["msg_id"], why)
                except Exception:
                    pass
        try:
            self.ready_file.unlink()
        except FileNotFoundError:
            pass

    def try_ready(self) -> dict | None:
        """Apply the ready update when it may go live now. Returns apply()'s answer, or None when nothing happened."""
        with self._lock:
            rec = self.ready()
            if not rec:
                return None
            if self.clock() > float(rec.get("expires") or 0):
                self.drop_ready("it waited too long")
                self._chat("info", f"The prepared update \"{rec.get('title')}\" could not be put live in time (Home "
                                   f"Cloud was busy: {self.busy() or 'waiting for your OK'}) and was put aside; the "
                                   "next upgrade check looks again.")
                return None
            if rec.get("needs_ok") and not rec.get("approved"):
                return None
            if self.busy():
                return None
            try:
                self.ready_file.unlink()
            except FileNotFoundError:
                pass
            res = self.apply(rec["work"], rec["stamp"], rec.get("title", ""), rec.get("source", ""),
                             rec.get("commit_message", ""), rec.get("keys") or [], rec.get("digest", ""))
            if not res.get("applied"):
                if res.get("retry"):
                    _state.write_json_atomic(self.ready_file, rec)
                else:
                    self._chat("info", f"The prepared update \"{rec.get('title')}\" was not put live: {res.get('why')}.")
            return res

    # -- after a restart --
    def finish(self, here: bool = False) -> dict | None:
        """Finish a self-update that the bootstrapper decided on: healthy -> repository + owner message; rolled back
        -> red card. A rollback is finished by the first hub process that runs the restored code (not by the process
        whose code was just taken away); here=True: the restore happened in this process before any code changed.
        Returns what was done, or None."""
        with self._lock:
            rec = self.pending()
            if not rec:
                return None
            st = rec.get("state")
            if st in ("rolled_back", "rollback_failed") and not here:
                started = float(getattr(self.ctx, "started", 0) or 0)
                if started and float(rec.get("rolled_back_at") or 0) >= started:
                    return None                    # this process runs the code that was rolled back; it ends now
            if st == "healthy":
                res = self.commit(rec)
                rec["commit_result"] = res
                saved = res.get("note") or ""
                self._chat("info", f"Home Cloud updated itself: {rec.get('title') or 'an improvement'}. It restarted, "
                                   f"every check passed and it is running normally. {saved}".strip())
                return self._archive(rec, "healthy")
            if st in ("rolled_back", "rollback_failed"):
                text = (f"An update was undone: {rec.get('title') or 'an improvement'}. "
                        f"{rec.get('rollback_reason') or 'it did not work'}. The previous version is running again; "
                        "nothing else changed.")
                if st == "rollback_failed":
                    text = (f"An update failed and could not be fully undone: {rec.get('title')}. "
                            f"{'; '.join(rec.get('rollback_problems') or [])[:400]}. A person needs to look at "
                            f"{self.code_root} (the previous version is in {rec.get('prev_dir')}).")
                    self.ctx.alarms.raise_("selfupdate-rollback", "red", text[:500])
                self._chat("error", text)
                self._record_failure(rec)
                return self._archive(rec, st)
            return None

    def _record_failure(self, rec: dict) -> None:
        def upd(o):
            o = o if isinstance(o, dict) else {}
            for k in rec.get("keys") or []:
                o[k] = {"at": self.clock(), "stamp": rec.get("stamp"), "why": str(rec.get("rollback_reason", ""))[:300]}
            return o
        _state.update_json(Path(self.ctx.paths.state) / "upgrades" / "failed.json", upd, default={})

    def _archive(self, rec: dict, outcome: str) -> dict:
        rec["finished_at"] = self.clock()
        self.history_dir.mkdir(parents=True, exist_ok=True)
        _state.write_json_atomic(self.history_dir / f"{rec.get('stamp')}.json", rec)
        # the bootstrapper (hub.py) records how its run ends in pending.json under its own lock: take the same lock,
        # so that record cannot bring pending.json back after it was archived
        boot_lock = getattr(sys.modules.get("__main__"), "_LOCK", None)
        if boot_lock is not None and not (hasattr(boot_lock, "acquire") and hasattr(boot_lock, "release")):
            boot_lock = None
        if boot_lock is not None:
            boot_lock.acquire()
        try:
            self.pending_file.unlink()
        except FileNotFoundError:
            pass
        finally:
            if boot_lock is not None:
                boot_lock.release()
        self.cleanup()
        return {"outcome": outcome, "stamp": rec.get("stamp"), "commit": rec.get("commit_result")}

    def cleanup(self) -> None:
        """Keep the newest KEEP_PREV prev-* copies and KEEP_WORK workspaces (never the ones still in use)."""
        if not self.stage.is_dir():
            return
        keep = set()
        for r in (self.pending(), self.ready()):
            if r:
                keep.add(str(r.get("stamp")))
        prevs = sorted([p for p in self.stage.iterdir() if p.is_dir() and p.name.startswith("prev-")], reverse=True)
        works = sorted([p for p in self.stage.iterdir() if p.is_dir() and STAMP_RE.match(p.name)], reverse=True)
        for lst, n, key in ((prevs, KEEP_PREV, lambda p: p.name[5:]), (works, KEEP_WORK, lambda p: p.name)):
            for p in lst[n:]:
                if key(p) not in keep:
                    shutil.rmtree(p, ignore_errors=True)

    # -- the repository (H18) --
    def git_env(self) -> dict:
        from .doctor import clean_env
        env = clean_env()
        env.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never", GIT_ASKPASS="", SSH_ASKPASS="")
        if self.ctx.test or os.environ.get("HUB_STAGING") == "1":   # never the owner's git config in a test
            gh = Path(self.ctx.paths.home) / "_gitenv"
            gh.mkdir(parents=True, exist_ok=True)
            env.update(HOME=str(gh), USERPROFILE=str(gh), XDG_CONFIG_HOME=str(gh), GIT_CONFIG_NOSYSTEM="1",
                       GIT_CONFIG_GLOBAL=str(gh / ".gitconfig"), GH_CONFIG_DIR=str(gh / "gh"))
        return env

    def git(self, args: list, timeout: float = 120) -> tuple:
        g = self.tool("git")
        if g is None:
            return 127, "git is not set up (hub.json tools.git)"
        cmd = ([self.python(), str(g)] if g.suffix.lower() == ".py" else [str(g)]) + list(args)
        try:
            r = subprocess.run(cmd, cwd=str(self.repo()), capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=timeout, env=self.git_env(), stdin=subprocess.DEVNULL,
                               creationflags=NO_WINDOW)
            return r.returncode, ((r.stdout or "") + (r.stderr or "")).strip()
        except (OSError, subprocess.SubprocessError, SelfUpdateError) as e:
            return 1, f"{type(e).__name__}: {e}"

    def scan_files(self, root: Path, rels) -> list:
        """H18: the hub's secret scan + a token grep over the files a commit adds or changes. Returns 'file: rule'
        hits. (The tree as a whole has known, reviewed hits: hub\\secretscan.py's own patterns and fake tokens in two
        U5 tests; the files of the commit are what is new.)"""
        from .secretscan import scan_file
        hits = []
        for rel in rels:
            p = root.joinpath(*rel.split("/"))
            rules = [r for r in scan_file(p, rel) if r != "unreadable"]
            try:
                with open(p, "rb") as f:
                    if TOKEN_LIKE.search(f.read(8 * 1024 * 1024)):
                        rules.append("token-like text")
            except OSError:
                pass
            if rules:
                hits.append(f"{rel}: {', '.join(sorted(set(rules)))}")
        return hits

    def commit(self, rec: dict) -> dict:
        """Copy the change into the repository working tree, commit, push. Never raises; returns
        {"copied","committed","pushed","note"}."""
        out = {"copied": False, "committed": False, "pushed": False, "note": ""}
        try:
            repo = self.repo()
            work = Path(rec.get("work") or "")
            if not (repo / "server").is_dir():
                out["note"] = f"(The repository {repo} is not there, so the change was not saved to it.)"
                return out
            base = self.base_of(work)["files"]
            now = tree_files(work)
            add, chg, rem = diff_sets(base, now)

            def ours(rel):
                p = rel.split("/")
                return p[0] == "server" and len(p) > 1 and p[1] in CODE_TOP + TEST_TOP
            add, chg, rem = [r for r in add if ours(r)], [r for r in chg if ours(r)], [r for r in rem if ours(r)]
            conflicts = []
            for rel in chg + rem:
                p = repo.joinpath(*rel.split("/"))
                if not p.is_file() or sha256_file(p) != base[rel]:
                    conflicts.append(rel)
            for rel in add:
                p = repo.joinpath(*rel.split("/"))
                if p.exists() and sha256_file(p) != now[rel]:
                    conflicts.append(rel)
            if conflicts:
                out["note"] = (f"(The repository was changed meanwhile ({', '.join(conflicts[:3])}), so this change was "
                               "not copied into it; ask Claude in the chat to bring the repository up to date.)")
                return out
            hits = self.scan_files(work, add + chg)
            if hits:
                out["note"] = (f"(NOT saved to the repository: the secret scan found {'; '.join(hits[:3])}.)")
                return out
            for rel in add + chg:
                _copy_file(work.joinpath(*rel.split("/")), repo.joinpath(*rel.split("/")))
            for rel in rem:
                _unlink(repo.joinpath(*rel.split("/")))
            out["copied"] = True
            if self.tool("git") is None:
                out["note"] = "(Saved in the repository folder; git is not set up, so it was not committed.)"
                return out
            if not (repo / ".git").exists():
                out["note"] = "(Saved in the repository folder; it is not a git repository, so nothing was committed.)"
                return out
            paths = sorted(set(add + chg + rem))
            rc, txt = self.git(["add", "-A", "--"] + paths)
            if rc != 0:
                out["note"] = f"(Saved in the repository folder; git add failed: {txt[-200:]})"
                return out
            ident = []
            rc_n, name = self.git(["config", "user.name"])
            if rc_n != 0 or not name.strip():
                ident = ["-c", "user.name=Home Cloud", "-c", "user.email=homecloud@asus.invalid"]
            msg = (rec.get("commit_message") or rec.get("title") or "Home Cloud self-update").strip()
            msg = f"{msg}\n\nApplied by the Home Cloud self-update {rec.get('stamp')} after every hub test passed\n" \
                  f"and the restarted hub was healthy."
            rc, txt = self.git(ident + ["commit", "-m", msg, "--"] + paths)
            if rc != 0:
                out["note"] = f"(Saved in the repository folder; git commit failed: {txt[-200:]})"
                return out
            out["committed"] = True
            rc, head = self.git(["rev-parse", "--short", "HEAD"])
            out["commit"] = head.strip() if rc == 0 else ""
            if self.cfg("push", True) is False:
                out["note"] = f"(Saved in the repository as commit {out['commit']}; uploading to GitHub is off.)"
                return out
            remote = str(self.cfg("remote", "origin") or "origin")
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,60}", remote):
                out["note"] = f"(Saved in the repository as commit {out['commit']}; the remote name is not valid.)"
                return out
            rc, url = self.git(["remote", "get-url", remote])
            if rc != 0:
                out["note"] = (f"(Saved in the repository as commit {out['commit']}; it has no GitHub address "
                               f"({remote}) yet, so it was not uploaded.)")
                return out
            if (self.ctx.test or os.environ.get("HUB_STAGING") == "1") and not local_remote(url):
                out["note"] = (f"(Saved in the repository as commit {out['commit']}; a test instance never uploads "
                               "to the internet.)")
                return out
            push = ["push", remote, "HEAD"]
            gh = self.tool("gh")
            if gh is not None:
                helper = "!'" + str(gh).replace("\\", "/") + "' auth git-credential"
                push = ["-c", "credential.helper=", "-c", f"credential.helper={helper}"] + push
            rc, txt = self.git(push, timeout=180)
            if rc == 0:
                out["pushed"] = True
                out["note"] = f"(Saved to GitHub as commit {out['commit']}.)"
            else:
                out["note"] = (f"(Saved in the repository as commit {out['commit']}; uploading to GitHub failed: "
                               f"{txt.strip().splitlines()[-1][:160] if txt.strip() else 'no answer'}.)")
            return out
        except Exception as e:                                   # a commit problem never undoes a healthy update
            self.log.exception("commit after self-update failed")
            out["note"] = f"(Not saved to the repository: {type(e).__name__}: {e})"
            return out

    # -- status --
    def status(self) -> dict:
        rec = self.pending()
        rd = self.ready()
        return {"pending": None if not rec else {k: rec.get(k) for k in ("stamp", "state", "title", "applied_at",
                                                                         "healthy_at", "rollback_reason")},
                "ready": None if not rd else {k: rd.get(k) for k in ("stamp", "title", "needs_ok", "approved",
                                                                       "expires")},
                "testing": self.testing,
                "can_apply": self.can_apply()[0],
                "history": [{k: h.get(k) for k in ("stamp", "state", "title", "applied_at", "finished_at",
                                                    "rollback_reason")} | {"saved": (h.get("commit_result") or {})
                                                                           .get("note", "")}
                            for h in self.history(10)]}


# ---- CLI (registered by hub.upgrades: hub.py selfupdate status|rollback) -------------------------------------------

def cli(argv: list, ctx) -> int:
    su = SelfUpdate(ctx)
    sub = argv[1] if len(argv) > 1 else "status"
    if sub == "status":
        print(json.dumps(su.status(), indent=1, default=str))
        return 0
    if sub == "rollback":
        rec = su.pending()
        if rec and rec.get("state") in ("applying", "applied"):
            print("an update is being checked right now; hub.py puts the previous version back by itself")
            return 1
        hist = su.history(1)
        if not hist or hist[0].get("state") != "healthy":
            print("there is no healthy update to undo")
            return 1
        h = hist[0]
        cur = code_files(su.code_root)
        prev_files = _walk(Path(h["prev_dir"]), top_filter=set(CODE_TOP))
        if not prev_files:
            print(f"the saved previous version {h.get('prev_dir')} is missing")
            return 1
        work_files = code_files(Path(h["work"]) / "server") if Path(h.get("work", "")).is_dir() else {}
        drift = [r for r in set(cur) | set(work_files) if work_files and cur.get(r) != work_files.get(r)]
        if drift:
            print(f"the live code changed after that update ({', '.join(sorted(drift)[:3])}); not undone")
            return 1
        problems = su.boot_module().restore(h, str(su.code_root))
        h["state"] = "undone"
        h["undone_at"] = time.time()
        _state.write_json_atomic(su.history_dir / f"{h.get('stamp')}.json", h)
        print("restored the version before update " + str(h.get("stamp")) + (": " + "; ".join(problems)
                                                                             if problems else ""))
        print("the hub restarts by itself when its code changes (or restart it through the launcher)")
        return 1 if problems else 0
    print("usage: hub.py selfupdate status|rollback")
    return 2
