"""Shared helpers for the U17 tests (daily upgrade check + safe self-update). No tests in here.

Run from the ServerHub folder with the staging environment (run-tests.ps1 -Pattern "u17_*.py" -TempProfile):
    python -m unittest discover -s tests -p "u17_*.py" -v
Ports 19370-19379 only: 19370 in-process hub, 19371 end-to-end subprocess hub, 19372 bootstrapper subprocess hubs,
19373/19374 real Syncthing (GUI/listen), 19375 fake release server, 19376 swap test hub.
Nothing here contacts the internet, GitHub, the live hub or the owner's repository: Claude is a fake script, the
Syncthing releases come from a local fake server, git pushes go to a local bare repository with a temp HOME.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

HERE = Path(__file__).resolve().parent
CODE_ROOT = HERE.parent
if str(CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(CODE_ROOT))
os.environ.setdefault("HUB_STAGING", "1")

from u4_support import PYTHON, SYNCTHING, fresh_dir, make_ctx, port_free, quiet_logging, wait_until  # noqa: E402,F401
from u4_support import remove_dir as _remove_dir  # noqa: E402


def remove_dir(d) -> None:
    """u4_support.remove_dir, after making read-only files (git keeps its objects read-only) writable again."""
    d = Path(d)
    if d.is_dir():
        for dp, _dns, fns in os.walk(d):
            for fn in fns:
                p = os.path.join(dp, fn)
                try:
                    if not os.access(p, os.W_OK):
                        os.chmod(p, 0o666)
                except OSError:
                    pass
    _remove_dir(d)


GIT =Path(r"C:\Users\princ\Tools\git\cmd\git.exe")
CSC = Path(r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe")
PORT_HUB = 19370
PORT_E2E = 19371
PORT_BOOT = 19372
PORT_ST_GUI = 19373
PORT_ST_LISTEN = 19374
PORT_RELEASES = 19375
PORT_SWAP_HUB = 19376
CODE_TOP = ("hub", "hubtool.py", "templates", "web", "docs")
NO_WINDOW = 0x08000000


def ignore_caches(_dir, names):
    return [n for n in names if n in ("__pycache__", ".pytest_cache") or n.endswith((".pyc", ".hubtmp"))]


def copy_code(dst: Path, with_boot: bool = True) -> Path:
    """A copy of this unit's hub code (hub.py + CODE_TOP) in dst."""
    dst = Path(dst)
    dst.mkdir(parents=True, exist_ok=True)
    if with_boot:
        shutil.copy2(CODE_ROOT / "hub.py", dst / "hub.py")
    for name in CODE_TOP:
        src = CODE_ROOT / name
        if src.is_dir():
            shutil.copytree(src, dst / name, ignore=ignore_caches)
        elif src.is_file():
            shutil.copy2(src, dst / name)
    return dst


DUMMY_TEST = textwrap.dedent('''\
    """A tiny test suite for the U17 self-update tests (the gate runs it in the workspace)."""
    import sys
    import unittest
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


    class DummyTest(unittest.TestCase):
        def test_hub_package_imports(self):
            import hub
            self.assertTrue(hub.MODULE_ORDER)


    if __name__ == "__main__":
        unittest.main()
    ''')


def make_repo(root: Path, code_from: Path | None = None, extra_tests: dict | None = None) -> Path:
    """A repository working tree in H18 layout: root\\server\\<code> + root\\server\\tests\\u17_e2e_dummy_test.py."""
    root = Path(root)
    server = root / "server"
    if code_from is None:
        copy_code(server)
    else:
        shutil.copytree(code_from, server, ignore=lambda d, n: [x for x in n if x in (
            "__pycache__", "state", "logs", "stage", "secrets", "tmp", "trash", "retired", "releases", "syncthing",
            "syncthing-home", "hub.json", "engine.json", "_gitenv", "Cloud", "doctor", "agent", "assistant",
            "downloads", "Downloads", "launcher", "APPLICATIONS", "ServerApps", "serve-stdout.txt")])
    (server / "tests").mkdir(parents=True, exist_ok=True)
    (server / "tests" / "u17_e2e_dummy_test.py").write_text(DUMMY_TEST, encoding="utf-8")
    for name, text in (extra_tests or {}).items():
        (server / "tests" / name).write_text(text, encoding="utf-8")
    (root / "README.md").write_text("Home Cloud test repository (U17)\n", encoding="utf-8")
    return root


def git_env(base: Path) -> dict:
    """An environment for git that never sees the owner's git or GitHub configuration."""
    gh = Path(base) / "_gitenv-test"
    gh.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("GIT_", "GH_"))}
    env.update(HOME=str(gh), USERPROFILE=str(gh), XDG_CONFIG_HOME=str(gh), GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL=str(gh / ".gitconfig"), GH_CONFIG_DIR=str(gh / "gh"), GIT_TERMINAL_PROMPT="0")
    return env


def git(args: list, cwd: Path, base: Path) -> str:
    r = subprocess.run([str(GIT)] + list(args), cwd=str(cwd), capture_output=True, text=True, encoding="utf-8",
                       errors="replace", env=git_env(base), stdin=subprocess.DEVNULL, timeout=120,
                       creationflags=NO_WINDOW)
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {r.stdout}{r.stderr}")
    return (r.stdout or "").strip()


def git_init(repo: Path, base: Path, bare_remote: Path | None = None) -> None:
    git(["init", "-q", "-b", "main"], repo, base)
    git(["-c", "user.name=U17 test", "-c", "user.email=u17@test.invalid", "add", "-A"], repo, base)
    git(["-c", "user.name=U17 test", "-c", "user.email=u17@test.invalid", "commit", "-q", "-m", "initial"], repo, base)
    if bare_remote is not None:
        git(["init", "-q", "--bare", "-b", "main", str(bare_remote)], base, base)
        git(["remote", "add", "origin", str(bare_remote)], repo, base)
        git(["push", "-q", "origin", "HEAD"], repo, base)


# ---- the fake Claude --------------------------------------------------------------------------------------------

FAKE_CLAUDE = textwrap.dedent(r'''
    """Fake `claude` for the U17 tests. Reads the prompt on stdin, records argv + prompt, applies the edits of the
    plan (env U17_FAKE_CLAUDE_PLAN, a JSON file) inside its working directory, writes _upgrade\report.json and prints
    stream-json events like `claude -p --output-format stream-json --verbose`."""
    import json, os, sys, time
    from pathlib import Path

    if "--version" in sys.argv[1:]:
        print("2.1.334 (Claude Code, U17 fake)")
        sys.exit(0)
    if not (Path.cwd() / "_upgrade").is_dir():
        sys.stderr.write("fake claude: not started in an upgrade workspace; refusing to touch anything\n")
        sys.exit(9)
    prompt = sys.stdin.buffer.read().decode("utf-8", "replace")
    plan_file = os.environ.get("U17_FAKE_CLAUDE_PLAN", "")
    plan = json.loads(Path(plan_file).read_text(encoding="utf-8")) if plan_file else {}
    cwd = Path.cwd()
    log = plan.get("log") or (str(Path(plan_file).with_suffix(".calls.jsonl")) if plan_file else "")
    if log:
        with open(log, "a", encoding="utf-8") as f:
            f.write(json.dumps({"argv": sys.argv[1:], "cwd": str(cwd), "prompt": prompt,
                                "env_upgrade": os.environ.get("HOMECLOUD_UPGRADE", "")}) + "\n")

    def out(obj):
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()

    out({"type": "system", "subtype": "init", "session_id": "fake-session", "tools": ["Read", "Edit"]})
    for e in plan.get("edits") or []:
        p = cwd.joinpath(*e["path"].split("/"))
        if "write" in e:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(e["write"].encode("utf-8"))
        elif "replace" in e:
            raw = p.read_bytes().decode("utf-8")
            old, new = e["replace"]
            if "\r\n" in raw:
                old, new = old.replace("\n", "\r\n"), new.replace("\n", "\r\n")
            if old not in raw:
                sys.stderr.write("fake claude: text to replace not found in " + e["path"] + "\n")
                sys.exit(7)
            p.write_bytes(raw.replace(old, new, 1).encode("utf-8"))
        elif e.get("delete"):
            p.unlink()
        out({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Edit", "input": {"file_path": str(p)}}]}})
    out({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "WebSearch", "input": {"query": "syncthing performance windows"}},
        {"type": "text", "text": "Looking at GitHub."}]}})
    out({"type": "user", "message": {"content": [{"type": "tool_result", "content": "..."}]}})
    if plan.get("sleep"):
        time.sleep(float(plan["sleep"]))
    report = plan.get("report")
    text = plan.get("result_text") or "Done."
    if report is not None:
        if not plan.get("no_report_file"):
            (cwd / "_upgrade").mkdir(exist_ok=True)
            (cwd / "_upgrade" / "report.json").write_text(json.dumps(report), encoding="utf-8")
        if plan.get("report_in_text", True):
            text += "\n\n```json\n" + json.dumps(report) + "\n```"
    out({"type": "result", "subtype": "success", "is_error": bool(plan.get("is_error")), "result": text,
         "total_cost_usd": 0.01, "num_turns": 3, "session_id": "fake-session",
         "permission_denials": plan.get("denials") or []})
    sys.exit(int(plan.get("exit", 0)))
    ''').lstrip()


def write_fake_claude(d: Path) -> Path:
    d = Path(d)
    d.mkdir(parents=True, exist_ok=True)
    p = d / "fake_claude.py"
    p.write_text(FAKE_CLAUDE, encoding="utf-8")
    return p


def write_plan(path: Path, plan: dict) -> Path:
    Path(path).write_text(json.dumps(plan, indent=1), encoding="utf-8")
    return Path(path)


def report(candidates=(), repos=(), summary="Checked GitHub.", urgent=False) -> dict:
    return {"schema": 1, "summary": summary, "urgent": urgent, "urgent_text": "", "repos": list(repos),
            "candidates": list(candidates)}


def calls(plan_path: Path) -> list:
    p = Path(plan_path).with_suffix(".calls.jsonl")
    if not p.is_file():
        return []
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]


# Edits used by several tests ------------------------------------------------------------------------------------

CHAT_ROUTE_EDIT = {"path": "server/hub/chat.py", "replace": [
    "    def register(self, web) -> None:\n",
    "    def register(self, web) -> None:\n"
    "        @web.route(\"GET\", \"/api/chat/e2e\")\n"
    "        def chat_e2e(req):\n"
    "            return 200, {\"ok\": True, \"e2e\": \"u17\"}\n\n"]}
CHAT_BROKEN_EDIT = {"path": "server/hub/chat.py", "replace": [
    "from __future__ import annotations\n",
    "from __future__ import annotations\n\nimport nonexistent_module_u17  # noqa: F401\n"]}
