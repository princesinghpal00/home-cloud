"""server-app.json: loading, validation and guessing (spec 4.2 "New apps").

load(folder, conf) -> (manifest or None, errors). A folder without server-app.json is files-only.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

NAME = "server-app.json"
ID_RE = re.compile(r"^[a-z0-9-]{2,40}$")
LAUNCHER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.-]{0,39}$")     # launcher.py load_apps()
HEADER_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")
FORBIDDEN_HEADERS = {"cookie", "authorization", "proxy-authorization", "host", "origin", "set-cookie"}
MODULE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")
ID_WRITE_BACK_AFTER_S = 60

DEFAULTS = {"schema": 1, "port": "auto", "health": "/", "headers": [], "requirements": None,
            "allow_source_build": False, "test": None, "import_check": None, "deploy": "auto", "restart": "kill",
            "trades": False, "protected": False, "quiet_s": 20, "test_timeout_s": 900}


def slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", str(name).lower()).strip("-")
    s = re.sub(r"-{2,}", "-", s)[:40].strip("-")
    if len(s) < 2:
        s = (s + "-app")[:40] if s else "app"
    return s


def launcher_name(name: str) -> str:
    """A name the launcher accepts (letters, digits, space, _ . -; starts with a letter/digit; max 40)."""
    s = re.sub(r"[^A-Za-z0-9 _.-]+", " ", str(name)).strip()
    s = re.sub(r"\s{2,}", " ", s)
    s = re.sub(r"^[^A-Za-z0-9]+", "", s)[:40].rstrip()
    return s or "App"


def _rel_ok(rel) -> bool:
    if not isinstance(rel, str) or not rel or len(rel) > 200:
        return False
    p = rel.replace("\\", "/")
    if p.startswith("/") or re.match(r"^[A-Za-z]:", p) or ":" in p:
        return False
    return all(part not in ("", ".", "..") for part in p.split("/"))


def entry_point(run: list) -> str | None:
    """The file the run command starts, relative to the app folder: server.py for ["{python}","server.py",...];
    for "-m pkg.mod" -> pkg/mod.py or pkg/mod/__main__.py (returned as "pkg/mod"); None if it cannot be told."""
    if not isinstance(run, list) or not run:
        return None
    args = list(run[1:]) if str(run[0]).lower() in ("{python}", "{pythonw}") or str(run[0]).lower().endswith(
        ("python.exe", "pythonw.exe", "python")) else list(run)
    i = 0
    while i < len(args):
        a = str(args[i])
        if a == "-m" and i + 1 < len(args):
            return "-m:" + str(args[i + 1])
        if a.startswith("-"):
            i += 1
            continue
        if "{" in a:
            i += 1
            continue
        return a.replace("\\", "/")
    return None


def entry_exists(root: Path, run: list, files=None) -> bool:
    """Is the run target present? `files` (a set of relative paths, "/" separated, lower-case) checks a manifest
    instead of the disk."""
    ep = entry_point(run)
    if ep is None:
        return True                      # an exe or unusual command: nothing to check
    if ep.startswith("-m:"):
        mod = ep[3:].replace(".", "/")
        cands = [f"{mod}.py", f"{mod}/__main__.py", f"{mod}/__init__.py"]
    else:
        cands = [ep]
    if files is not None:
        return any(c.lower() in files for c in cands)
    return any((root / c).is_file() for c in cands)


def validate(raw, folder_name: str, conf: dict | None = None) -> tuple:
    """(normalized manifest, [errors])."""
    errs = []
    if not isinstance(raw, dict):
        return None, ["server-app.json must hold a JSON object"]
    m = dict(DEFAULTS)
    m.update(raw)
    if m.get("schema") != 1:
        errs.append("schema must be 1")
    mid = raw.get("id")
    m["id_derived"] = mid is None
    if mid is None:
        mid = slug(folder_name)
    if not isinstance(mid, str) or not ID_RE.match(mid):
        errs.append("id must be 2-40 characters of a-z, 0-9 and -")
    m["id"] = mid
    name = raw.get("name") or folder_name
    if not isinstance(name, str) or not LAUNCHER_NAME_RE.match(name):
        name = launcher_name(name if isinstance(name, str) else folder_name)
    m["name"] = name
    run = m.get("run")
    if not isinstance(run, list) or not run or not all(isinstance(x, str) and x for x in run):
        errs.append('run must be a non-empty list of strings, e.g. ["{python}","server.py","--port","{port}"]')
    ports = (conf or {}).get("ports") or {}
    lo, hi = int(ports.get("new_min", 8800)), int(ports.get("new_max", 8899))
    reserved = set(ports.get("reserved") or [])
    port = m.get("port")
    if port != "auto":
        if isinstance(port, bool) or not isinstance(port, int) or not lo <= port <= hi or port in reserved:
            errs.append(f'port must be "auto" or a free port in {lo}-{hi} (not {sorted(reserved)[:1] and "reserved"})'
                        if reserved else f'port must be "auto" or a port in {lo}-{hi}')
    h = m.get("health")
    if not isinstance(h, str) or not h.startswith("/") or len(h) > 200 or any(c in h for c in "\r\n "):
        errs.append('health must be a path starting with "/"')
    hdrs = m.get("headers") or []
    if not isinstance(hdrs, list) or not all(isinstance(x, str) and HEADER_RE.match(x) for x in hdrs):
        errs.append("headers must be a list of header names")
    elif any(x.lower() in FORBIDDEN_HEADERS or x.lower().startswith(("x-forwarded", "tailscale-")) for x in hdrs):
        errs.append("headers may not contain Cookie, Authorization, Host, Origin, X-Forwarded-* or Tailscale-*")
    m["headers"] = list(hdrs) if isinstance(hdrs, list) else []
    req = m.get("requirements")
    if req is not None and not _rel_ok(req):
        errs.append("requirements must be a relative path inside the app folder")
    t = m.get("test")
    if t is not None and (not isinstance(t, list) or not t or not all(isinstance(x, str) and x for x in t)):
        errs.append("test must be null or a non-empty list of strings")
    ic = m.get("import_check")
    if ic is not None and (not isinstance(ic, str) or not MODULE_RE.match(ic)):
        errs.append("import_check must be null or a module name")
    if m.get("deploy") not in ("auto", "ask", "off"):
        errs.append("deploy must be auto, ask or off")
    if m.get("restart") not in ("kill", "self"):
        errs.append("restart must be kill or self")
    for b in ("trades", "protected", "allow_source_build"):
        if not isinstance(m.get(b), bool):
            errs.append(f"{b} must be true or false")
    q = m.get("quiet_s")
    if isinstance(q, bool) or not isinstance(q, (int, float)) or not 0 <= q <= 3600:
        errs.append("quiet_s must be a number of seconds (0-3600)")
    tt = m.get("test_timeout_s")
    if isinstance(tt, bool) or not isinstance(tt, (int, float)) or not 10 <= tt <= 3600:
        errs.append("test_timeout_s must be 10-3600")
    if m.get("trades"):
        if not m.get("test"):
            errs.append("trades:true needs a test command (including tests/test_engine_guard.py)")
        g = m.get("guard")
        if not isinstance(g, dict):
            m["guard"] = {"files": ["app/engine.py", "tests/test_engine_guard.py"], "regex": {}}
        else:
            gf, gr = g.get("files", []), g.get("regex", {})
            if not isinstance(gf, list) or not all(_rel_ok(x) for x in gf) or not isinstance(gr, dict):
                errs.append("guard must be {\"files\": [relative paths], \"regex\": {file: pattern}}")
            else:
                for k, v in gr.items():
                    try:
                        re.compile(str(v))
                    except re.error:
                        errs.append(f"guard.regex for {k} is not a valid pattern")
        if "tests/test_engine_guard.py" not in m["guard"].get("files", []):
            m["guard"]["files"] = list(m["guard"].get("files", [])) + ["tests/test_engine_guard.py"]
    return m, errs


def load(folder, conf: dict | None = None) -> tuple:
    """(manifest or None, errors). None + [] = no manifest (files-only folder)."""
    folder = Path(folder)
    p = folder / NAME
    try:
        raw = p.read_bytes()
    except FileNotFoundError:
        return None, []
    except OSError as e:
        return None, [f"cannot read {NAME}: {e}"]
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, UnicodeDecodeError) as e:
        return None, [f"{NAME} is not valid JSON: {e}"]
    m, errs = validate(data, folder.name, conf)
    return (m if m is not None else None), errs


def maybe_write_back_id(folder, manifest: dict, now: float | None = None) -> bool:
    """Spec 4.2: an absent id is written back into the manifest once the file has been unchanged for 60 s."""
    if not manifest or not manifest.get("id_derived"):
        return False
    p = Path(folder) / NAME
    now = time.time() if now is None else now
    try:
        st = p.stat()
        if now - st.st_mtime < ID_WRITE_BACK_AFTER_S:
            return False
        raw = json.loads(p.read_bytes().decode("utf-8-sig"))
    except (OSError, ValueError, UnicodeDecodeError):
        return False
    if not isinstance(raw, dict) or "id" in raw:
        return False
    out = {}
    for k, v in raw.items():
        out[k] = v
        if k == "schema":
            out["id"] = manifest["id"]
    if "id" not in out:
        out = {"id": manifest["id"], **raw}
    from .state import write_text_atomic
    write_text_atomic(p, json.dumps(out, indent=2, ensure_ascii=False) + "\n")
    return True


def looks_like_app(folder) -> bool:
    folder = Path(folder)
    return any((folder / n).is_file() for n in ("server.py", "app.py", "main.py", "package.json"))


def suggest(folder) -> dict | None:
    """A guessed manifest for an app-like folder without one (written to _server\\suggested\\<slug>)."""
    folder = Path(folder)
    if not looks_like_app(folder):
        return None
    if (folder / "package.json").is_file() and not any((folder / n).is_file() for n in ("server.py", "app.py",
                                                                                       "main.py")):
        run = ["node", "server.js"]
    else:
        main = next(n for n in ("server.py", "app.py", "main.py") if (folder / n).is_file())
        run = ["{python}", main, "--port", "{port}"]
    m = {"schema": 1, "id": slug(folder.name), "name": launcher_name(folder.name), "run": run, "port": "auto",
         "health": "/", "headers": [], "requirements": "requirements.txt" if (folder / "requirements.txt").is_file()
         else None, "allow_source_build": False,
         "test": ["{python}", "-m", "unittest", "discover", "-s", "tests"] if (folder / "tests").is_dir() else None,
         "import_check": None, "deploy": "auto", "restart": "kill", "trades": False, "protected": False}
    return m


def substitute(cmd: list, python: str, port=None, folder=None) -> list:
    out = []
    for c in cmd:
        c = c.replace("{python}", python).replace("{pythonw}", python.replace("python.exe", "pythonw.exe"))
        if port is not None:
            c = c.replace("{port}", str(port))
        if folder is not None:
            c = c.replace("{folder}", str(folder))
        out.append(c)
    return out


def env_flag(name: str) -> bool:
    return os.environ.get(name, "") not in ("", "0")
