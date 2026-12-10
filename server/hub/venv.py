"""Dependencies of new apps (spec 4.5): one venv per requirements.txt + Python version, inside the live folder.

  <live>\\.venv-<sha8(requirements.txt bytes + python version)>   built with `python -m venv`
  <venv>\\Scripts\\python.exe -m pip install --disable-pip-version-check --no-input --only-binary=:all: -r requirements.txt

Without allow_source_build a package that has no wheel blocks the deploy with "package X needs a source build; set
allow_source_build or ask Claude". hub.json deploy.pip_find_links / deploy.pip_no_index add
`--no-index --find-links <dir>` (tests use a local wheel folder; nothing is downloaded). A finished venv holds
`.hub-ok`; a venv without it is rebuilt. The previous venv is kept until the next successful deploy.
"""
from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
from pathlib import Path

OK_MARK = ".hub-ok"
NODE_CMDS = ("node", "node.exe", "npm", "npm.cmd", "npx", "npx.cmd")
_pyver_cache: dict = {}


class VenvError(Exception):
    pass


def python_version(python: str) -> str:
    if python not in _pyver_cache:
        r = subprocess.run([python, "-c", "import sys; print(sys.version)"], capture_output=True, text=True,
                           timeout=60, stdin=subprocess.DEVNULL, creationflags=0x08000000)
        _pyver_cache[python] = (r.stdout or "").strip()
    return _pyver_cache[python]


def dir_name(req_bytes: bytes, pyver: str) -> str:
    return ".venv-" + hashlib.sha256(req_bytes + b"\n" + pyver.encode("utf-8")).hexdigest()[:8]


def venv_python(venv_dir) -> Path:
    return Path(venv_dir) / "Scripts" / "python.exe"


def create_cmd(python: str, venv_dir) -> list:
    return [python, "-m", "venv", str(venv_dir)]


def pip_cmd(venv_dir, req_file, allow_source_build: bool = False, find_links=None, no_index: bool = False) -> list:
    cmd = [str(venv_python(venv_dir)), "-m", "pip", "install", "--disable-pip-version-check", "--no-input"]
    if not allow_source_build:
        cmd.append("--only-binary=:all:")
    if no_index:
        cmd.append("--no-index")
    if find_links:
        cmd += ["--find-links", str(find_links)]
    cmd += ["-r", str(req_file)]
    return cmd


_NO_DIST = re.compile(r"(?:Could not find a version that satisfies the requirement|"
                      r"No matching distribution found for)\s+([A-Za-z0-9_.\-\[\]]+)")


def source_build_package(output: str) -> str | None:
    """The package pip could not install from a wheel, or None."""
    m = _NO_DIST.search(output or "")
    return m.group(1) if m else None


def node_missing(run: list) -> bool:
    return bool(run) and str(run[0]).lower() in NODE_CMDS and shutil.which("node") is None


def ensure(live, req_file, python: str, allow_source_build: bool, deploy_conf: dict, runner, log=None,
           timeout: float = 900) -> dict:
    """Build (or reuse) the venv for req_file under live. runner(cmd, cwd, env_extra, timeout) -> (rc, output,
    timed_out). Returns {"venv": name, "python": path, "created": bool, "output": text}. Raises VenvError."""
    live = Path(live)
    req_file = Path(req_file)
    try:
        data = req_file.read_bytes()
    except OSError as e:
        raise VenvError(f"cannot read {req_file.name}: {e}") from None
    name = dir_name(data, python_version(python))
    vdir = live / name
    if (vdir / OK_MARK).is_file() and venv_python(vdir).is_file():
        return {"venv": name, "python": str(venv_python(vdir)), "created": False, "output": ""}
    if vdir.exists():
        shutil.rmtree(vdir, ignore_errors=True)
    live.mkdir(parents=True, exist_ok=True)
    out = []
    rc, text, timed = runner(create_cmd(python, vdir), str(live), {}, 300)
    out.append(text)
    if rc != 0 or timed:
        raise VenvError("could not create the venv: " + (text.strip().splitlines() or ["python -m venv failed"])[-1])
    cmd = pip_cmd(vdir, req_file, allow_source_build, deploy_conf.get("pip_find_links"),
                  bool(deploy_conf.get("pip_no_index")))
    rc, text, timed = runner(cmd, str(req_file.parent), {"PIP_DISABLE_PIP_VERSION_CHECK": "1", "PIP_NO_INPUT": "1"},
                             timeout)
    out.append(text)
    if timed:
        raise VenvError(f"pip install did not finish within {int(timeout)} s")
    if rc != 0:
        pkg = source_build_package(text)
        if pkg and not allow_source_build:
            raise VenvError(f"package {pkg} needs a source build; set allow_source_build or ask Claude")
        raise VenvError("pip install failed: " + (text.strip().splitlines() or ["(no output)"])[-1][:300])
    (vdir / OK_MARK).write_text("ok\n", encoding="utf-8")
    return {"venv": name, "python": str(venv_python(vdir)), "created": True, "output": "\n".join(out)}


def prune(live, keep_names) -> list:
    """Remove .venv-* folders of live except keep_names (the current and the previous venv)."""
    removed = []
    live = Path(live)
    if not live.is_dir():
        return removed
    keep = {k for k in keep_names if k}
    for p in live.iterdir():
        if p.is_dir() and p.name.startswith(".venv-") and p.name not in keep:
            shutil.rmtree(p, ignore_errors=True)
            removed.append(p.name)
    return removed
