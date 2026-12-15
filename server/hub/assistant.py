"""The owner's Claude inside Home Cloud (v2 H16.2): ctx.assistant.

Why (H16.1, in plain words): the apps' old "Ask Claude" boxes ran Claude with no tools, one question at a time, with a
short cut-down history and a forced one-object answer, so it could not look at anything or remember properly. Claude
Code works well because it is an agent: it reads files, runs checks, keeps the whole conversation and plans. So every
turn here runs Claude Code exactly like the owner's own sessions:

    claude -p --input-format text --output-format stream-json --verbose --include-partial-messages
           --model opus --effort high --permission-mode auto --permission-prompts none
           (--session-id <new uuid> | --resume <id>) --add-dir C:\\Users\\princ\\Cloud
           [--strict-mcp-config] [--disallowedTools <secret files>]

(every flag checked against `claude --help` of 2.1.334; --permission-prompts none, --strict-mcp-config and the deny
rules are additions, see docs\\INTERFACES-v2-U16.md). The working folder is ServerHub\\assistant\\ with a CLAUDE.md
generated from templates\\assistant-CLAUDE.md (where everything is, the owner's rules, the Obsidian vaults); the prompt
goes in on stdin. The stream is parsed into events (text, tool one-liners, shortened tool results, the final result
with usage, errors) and kept per session as JSONL in ServerHub\\state\\assistant\\<session>.jsonl.

ctx.assistant (class Assistant):
  send(session, text, attachments=(), app=None, title=None, origin="owner") -> {"session","turn","queued","state"}
  poll(session, after=0, wait_s=25) -> {"session","events","more","running","queued","state","last_seq","reset"}
  stop(session) -> {"stopped","dropped"}           kills the running turn's whole process tree, drops queued turns
  sessions() -> {"sessions":[...], "running", "queued", "doctor": {...}, "attention": [...]}
  rename(session, title), delete(session)
  notifications(now=None) -> [{"id","title","text","url"}]   Claude's open questions (for the agents' pop-ups)
  status() -> dict
Routes: POST /api/assistant/send, GET /api/assistant/poll, POST /api/assistant/stop, GET /api/assistant/sessions,
        POST /api/assistant/rename, POST /api/assistant/delete, GET /api/assistant/status.
At most `max_running` (2) turns run at once, the others wait in a queue (kept in state\\assistant\\queue.json, so a hub
restart does not lose them); one session never runs two turns at once; a turn is killed after `turn_timeout_s` (1800).
"""
from __future__ import annotations

import http.client
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path

from . import log as _hublog
from . import state as _state
from . import usage as _usage
from .web import HttpError, json_body

CLAUDE_WINGET = (r"C:\Users\princ\AppData\Local\Microsoft\WinGet\Packages"
                 r"\Anthropic.ClaudeCode_Microsoft.Winget.Source_8wekyb3d8bbwe\claude.exe")

DEFAULTS = {
    "enabled": True,
    "claude": "",                 # path of claude.exe or a .py fake ("" = the winget install / PATH; test: none)
    "model": "opus",
    "effort": "high",
    "permission_mode": "auto",
    "permission_prompts": "none",  # nobody can answer a prompt in -p: anything that would ask is denied, never hangs
    "strict_mcp": True,           # only built-in tools (no MCP servers from the CLI's own config)
    "deny_secrets": True,         # --disallowedTools rules for the secret files (defence in depth, see SECRET_RULES)
    "add_dirs": None,             # None = [paths.cloud_root]
    "max_running": 2,
    "max_queued": 20,
    "max_queued_per_session": 5,
    "turn_timeout_s": 1800,
    "poll_max_s": 25,
    "status_timeout_s": 5,
    "claude_md_refresh_s": 60,
}
SESSION_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
APP_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
MODEL_RE = re.compile(r"^[A-Za-z0-9._\[\]-]{1,64}$")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
PERMISSION_MODES = ("acceptEdits", "auto", "manual", "default", "dontAsk", "plan")   # never bypassPermissions
TEXT_MAX = 32000                  # the owner's message (pasted logs fit)
TITLE_MAX = 80
ATTACH_MAX = 20
EVENTS_PER_POLL = 500
RESULT_TEXT_MAX = 20000
TOOL_LINE_MAX = 200
TOOL_RESULT_MAX = 400
FLUSH_CHARS = 600                 # text deltas are joined into one event per ~600 characters or 0.3 s
FLUSH_S = 0.3
STDERR_KEEP = 64 * 1024
STATUS_MAX = 4000                 # the app's /api/status in the context block
NOTIFY_TEXT_MAX = 240
ATTENTION_MAX_AGE_S = 86400.0
# Ports a TEST instance never reads /api/status from (the live apps, the hub, the gateways).
LIVE_PORTS = set([8770, 8771, 8784]) | set(range(8790, 8900)) | set(range(9700, 10000))
# Built from the mandatory ignore rules (H12.8: never serve data\ or secret files): attachments matching these are
# refused (an app's data folder only under apps/; the owner's own folders named "data" under files/ are fine).
ATTACH_REFUSED_RULES = """!.env.example
!.env.sample
.env
.env.*
*.pem
*.key
*.pfx
*.p12
*.kdbx
id_rsa*
id_ed25519*
secrets
secrets.json
credentials.json
token.json
tokens.json
hanko.json
gateway.json
.stfolder
.stignore
"""
_SESSION_ENV_RE = re.compile(r"^(CLAUDE.*|AI_AGENT)$", re.I)
_EXTRA_SECRET_RES = (
    re.compile(r"\b[0-9a-f]{32}-[0-9a-f]{32}\b", re.I),                  # OANDA-style token
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),                                  # API keys (sk-..., sk-ant-...)
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(-----END [A-Z ]*PRIVATE KEY-----|$)"),
)


# ---- small helpers -------------------------------------------------------------------------------------------------

def mask(text) -> str:
    """Secret-looking values masked (the hub log filter + OANDA tokens, API keys, private keys). Keeps whitespace, so
    streamed text chunks still join up."""
    s = "" if text is None else str(text)
    s = _hublog.mask(s)
    for rx in _EXTRA_SECRET_RES:
        s = rx.sub("[hidden]", s)
    return s


def clean_env(base=None) -> dict:
    """The environment without the variables of a surrounding Claude Code session (CLAUDECODE, CLAUDE_CODE_*, ...);
    CLAUDE_CONFIG_DIR is kept because it says where the sign-in lives."""
    base = os.environ if base is None else base
    return {k: v for k, v in base.items() if not _SESSION_ENV_RE.match(k) or k.upper() == "CLAUDE_CONFIG_DIR"}


def build_command(prog: list, *, session_id: str, resume: bool, model: str, effort: str | None,
                  permission_mode: str, add_dirs=(), tools: str | None = None, strict_mcp: bool = True,
                  permission_prompts: str | None = "none", deny=(), extra=()) -> list:
    """The claude command line of one turn (H16.2). `prog` is [claude.exe] or [python, fake.py]."""
    cmd = list(prog) + ["-p", "--input-format", "text", "--output-format", "stream-json", "--verbose",
                        "--include-partial-messages", "--model", model]
    if effort:
        cmd += ["--effort", effort]
    cmd += ["--permission-mode", permission_mode]
    if permission_prompts:
        cmd += ["--permission-prompts", permission_prompts]
    cmd += (["--resume", session_id] if resume else ["--session-id", session_id])
    if tools is not None:
        cmd += ["--tools", tools]
    if strict_mcp:
        cmd += ["--strict-mcp-config"]
    if deny:
        cmd += ["--disallowedTools"] + [str(d) for d in deny]
    cmd += [str(x) for x in extra]
    for d in add_dirs or ():                 # variadic option last: nothing after it can be taken as a directory
        cmd += ["--add-dir", str(d)]
    return cmd


def _first_line(s, limit: int) -> str:
    s = " ".join(str(s or "").split())
    return s if len(s) <= limit else s[: limit - 1] + "\u2026"


def summarize_tool(name: str, inp) -> str:
    """One plain line for a tool use: what Claude is doing."""
    inp = inp if isinstance(inp, dict) else {}
    name = str(name or "tool")
    path = inp.get("file_path") or inp.get("notebook_path") or inp.get("path") or ""
    if name == "Read":
        line = f"Read {path}"
        if inp.get("offset"):
            line += f" (from line {inp.get('offset')})"
    elif name in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        line = f"{'Wrote' if name == 'Write' else 'Edited'} {path}"
    elif name == "Glob":
        line = f"Looked for {inp.get('pattern', '')}" + (f" in {path}" if path else "")
    elif name == "Grep":
        line = f"Searched for '{inp.get('pattern', '')}'" + (f" in {path}" if path else "")
    elif name in ("Bash", "PowerShell"):
        cmd = inp.get("command") or ""
        desc = inp.get("description") or ""
        line = f"{name}: {_first_line(cmd, 150)}" + (f"  ({_first_line(desc, 60)})" if desc else "")
    elif name == "WebFetch":
        line = f"Opened {inp.get('url', '')}"
    elif name == "WebSearch":
        line = f"Searched the web for '{inp.get('query', '')}'"
    elif name in ("Task", "Agent"):
        line = f"Started a helper: {inp.get('description') or inp.get('subagent_type') or ''}"
    elif name == "TodoWrite":
        todos = inp.get("todos") if isinstance(inp.get("todos"), list) else []
        line = f"Updated its to-do list ({len(todos)} items)"
    elif name.startswith("mcp__"):
        parts = name.split("__")
        line = f"{parts[1] if len(parts) > 1 else 'mcp'}: {parts[-1]}"
    else:
        first = next((v for v in inp.values() if isinstance(v, str) and v.strip()), "")
        line = f"{name} {first}".strip()
    return mask(_first_line(line, TOOL_LINE_MAX))


def shorten_result(content) -> str:
    """A tool result cut to a short preview (plain text, secrets masked)."""
    if isinstance(content, list):
        parts = []
        for c in content:
            if isinstance(c, dict):
                if c.get("type") == "text":
                    parts.append(str(c.get("text") or ""))
                elif c.get("type") == "image":
                    parts.append("[image]")
                else:
                    parts.append(f"[{c.get('type') or 'data'}]")
            else:
                parts.append(str(c))
        text = "\n".join(parts)
    elif isinstance(content, dict):
        text = json.dumps(content, ensure_ascii=False)[:2000]
    else:
        text = "" if content is None else str(content)
    lines = text.strip().splitlines()
    head = "\n".join(lines[:6])
    if len(head) > TOOL_RESULT_MAX:
        head = head[: TOOL_RESULT_MAX - 1] + "\u2026"
    if len(lines) > 6:
        head += f"\n\u2026 ({len(lines)} lines)"
    return mask(head)


# ---- stream-json parser --------------------------------------------------------------------------------------------

class StreamParser:
    """Turns the lines of `claude -p --output-format stream-json --verbose --include-partial-messages` into Home Cloud
    events (dicts without seq/at):
      {"type":"status","text":...}                       started (model), thinking, retrying, compacted
      {"type":"text","text":...}                          the answer as it is written (deltas joined)
      {"type":"tool","id","name","summary"}              one line per tool use
      {"type":"tool_result","id","ok","text"}            shortened
      {"type":"result","ok","text","turns","cost_usd","duration_s","usage","denials","subtype"}
    Events of helpers (parent_tool_use_id set) are left out. Unknown lines are ignored (kept in `noise`)."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.session_id = ""
        self.model = ""
        self._pending = ""
        self._pending_since = 0.0
        self._delta_msgs: set = set()
        self._thinking_msgs: set = set()
        self._msg_id = ""
        self._result = None
        self._limits_told: set = set()
        self.noise: list = []
        self.text_parts: list = []
        self.tools = 0

    # text buffer
    def _flush(self) -> list:
        if not self._pending:
            return []
        t, self._pending = self._pending, ""
        return [{"type": "text", "text": mask(t)}]

    def _add_text(self, t: str) -> list:
        if not t:
            return []
        if not self._pending:
            self._pending_since = self.clock()
        self._pending += t
        self.text_parts.append(t)
        if len(self._pending) >= FLUSH_CHARS or self.clock() - self._pending_since >= FLUSH_S:
            return self._flush()
        return []

    def flush(self) -> list:
        return self._flush()

    def feed_line(self, line) -> list:
        if isinstance(line, bytes):
            line = line.decode("utf-8", "replace")
        line = line.strip()
        if not line:
            return []
        try:
            ev = json.loads(line)
        except ValueError:
            self.noise = (self.noise + [line[:500]])[-20:]
            return []
        if not isinstance(ev, dict):
            return []
        return self.feed(ev)

    def feed(self, ev: dict) -> list:
        out: list = []
        sid = ev.get("session_id")
        if isinstance(sid, str) and sid:
            self.session_id = sid
        if ev.get("parent_tool_use_id"):
            return out                                   # a helper's own messages: not the answer
        kind = ev.get("type")
        if kind == "stream_event":
            e = ev.get("event") if isinstance(ev.get("event"), dict) else {}
            et = e.get("type")
            if isinstance(ev.get("api_message_id"), str) and ev["api_message_id"]:
                self._msg_id = ev["api_message_id"]          # 2.1.334 puts it on every stream event
            if et == "message_start":
                msg = e.get("message") if isinstance(e.get("message"), dict) else {}
                self._msg_id = str(msg.get("id") or self._msg_id)
            elif et == "content_block_start":
                cb = e.get("content_block") if isinstance(e.get("content_block"), dict) else {}
                if cb.get("type") in ("thinking", "redacted_thinking") and self._msg_id not in self._thinking_msgs:
                    self._thinking_msgs.add(self._msg_id)
                    out += self._flush()
                    out.append({"type": "status", "text": "thinking"})
            elif et == "content_block_delta":
                d = e.get("delta") if isinstance(e.get("delta"), dict) else {}
                if d.get("type") == "text_delta":
                    self._delta_msgs.add(self._msg_id)
                    out += self._add_text(str(d.get("text") or ""))
            elif et in ("content_block_stop", "message_stop"):
                out += self._flush()
            return out
        out += self._flush()
        if kind == "system":
            sub = ev.get("subtype")
            if sub == "init":
                self.model = str(ev.get("model") or "")
                out.append({"type": "status", "text": "started", "model": self.model})
            elif sub == "compact_boundary":
                out.append({"type": "status", "text": "the conversation was long, so Claude summarised the older part"})
            elif sub == "api_retry":
                out.append({"type": "status", "text": "Claude's service is busy; trying again"})
        elif kind == "rate_limit_event":
            info = ev.get("rate_limit_info") if isinstance(ev.get("rate_limit_info"), dict) else {}
            _usage.note(info, "assistant")               # the hub's own usage reading (hub\usage.py); never raises
            st = str(info.get("status") or "")
            if st and st != "allowed" and st not in self._limits_told:
                self._limits_told.add(st)
                window = {"five_hour": "5-hour", "seven_day": "weekly"}.get(str(info.get("rateLimitType") or ""),
                                                                            "usage")
                if st == "rejected":
                    text = f"Claude's {window} usage limit is reached"
                    if isinstance(info.get("resetsAt"), (int, float)):
                        text += " until " + time.strftime("%a %H:%M", time.localtime(float(info["resetsAt"])))
                else:
                    text = f"Claude's {window} usage limit is close"
                out.append({"type": "status", "text": text, "limit": st})
        elif kind == "assistant":
            msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
            mid = str(msg.get("id") or ev.get("api_message_id") or "")
            for block in msg.get("content") or []:
                if not isinstance(block, dict):
                    continue
                bt = block.get("type")
                if bt == "text" and mid not in self._delta_msgs:
                    t = str(block.get("text") or "")
                    if t:
                        self.text_parts.append(t)
                        out.append({"type": "text", "text": mask(t)})
                elif bt == "tool_use":
                    self.tools += 1
                    out.append({"type": "tool", "id": str(block.get("id") or ""), "name": str(block.get("name") or ""),
                                "summary": summarize_tool(block.get("name"), block.get("input"))})
        elif kind == "user":
            msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
            content = msg.get("content")
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    out.append({"type": "tool_result", "id": str(block.get("tool_use_id") or ""),
                                "ok": not bool(block.get("is_error")), "text": shorten_result(block.get("content"))})
        elif kind == "result":
            self._result = ev
            out.append(self.result_event())
        return out

    def saw_result(self) -> bool:
        return self._result is not None

    def result_event(self) -> dict:
        r = self._result or {}
        usage = r.get("usage") if isinstance(r.get("usage"), dict) else {}
        u = {k: usage.get(k) for k in ("input_tokens", "output_tokens", "cache_read_input_tokens",
                                       "cache_creation_input_tokens") if isinstance(usage.get(k), (int, float))}
        text = r.get("result")
        if not isinstance(text, str):
            text = ""
        dur = r.get("duration_ms")
        return {"type": "result", "ok": not bool(r.get("is_error")) and r.get("subtype", "success") == "success",
                "text": mask(text)[:RESULT_TEXT_MAX], "subtype": str(r.get("subtype") or ""),
                "turns": r.get("num_turns") if isinstance(r.get("num_turns"), int) else None,
                "cost_usd": r.get("total_cost_usd") if isinstance(r.get("total_cost_usd"), (int, float)) else None,
                "duration_s": round(dur / 1000.0, 1) if isinstance(dur, (int, float)) else None,
                "usage": u, "denials": len(r.get("permission_denials") or []) if isinstance(
                    r.get("permission_denials"), list) else 0}

    def final(self) -> dict:
        """{"ok","text","session_id","saw_result",...}: the last result message, or what was written when there was
        none."""
        if self._result is not None:
            ev = self.result_event()
            ev.update(saw_result=True, session_id=self.session_id)
            if not ev["text"]:
                ev["text"] = mask("".join(self.text_parts))[:RESULT_TEXT_MAX]
            return ev
        return {"type": "result", "ok": False, "saw_result": False, "session_id": self.session_id,
                "text": mask("".join(self.text_parts))[:RESULT_TEXT_MAX], "subtype": "", "turns": None,
                "cost_usd": None, "duration_s": None, "usage": {}, "denials": 0}


# ---- process tree control ------------------------------------------------------------------------------------------

def _job():
    from .doctor import _Job                   # the doctor's Job object (KILL_ON_JOB_CLOSE + taskkill fallback)
    return _Job()


def kill_tree(popen, job=None) -> None:
    from .doctor import kill_tree as _kt
    _kt(popen, job)


# ---- the app context block, attachments ----------------------------------------------------------------------------

def app_info(ctx, app_id: str) -> dict | None:
    """What the hub knows about an app: {"id","name","kind","live","workspace","port","trades","claude_md"}."""
    if not APP_ID_RE.match(str(app_id or "")):
        return None
    st = ctx.state.read_json(f"apps/{app_id}.json", default=None)
    st = st if isinstance(st, dict) else {}
    legacy = (ctx.conf.get("legacy") or {}).get(app_id)
    legacy = legacy if isinstance(legacy, dict) else {}
    if not st and not legacy:
        return None
    name = str(st.get("name") or legacy.get("name") or app_id)
    live = str(st.get("live") or legacy.get("live") or "")
    ws = str(st.get("workspace") or "")
    if not ws and legacy:
        rt = Path(ctx.paths.rt_ws)
        if app_id == "reverse-trading" and rt.is_dir():
            ws = str(rt)
        else:
            ws = str(Path(ctx.paths.apps_ws) / name)
    port = st.get("port") if isinstance(st.get("port"), int) else legacy.get("port")
    trades = bool(legacy.get("trades")) or bool(st.get("trades"))
    claude_md = ""
    for base in (ws, live):
        if base:
            p = Path(base) / "CLAUDE.md"
            try:
                if p.is_file():
                    claude_md = str(p)
                    break
            except OSError:
                pass
    return {"id": app_id, "name": name, "kind": str(st.get("kind") or ("legacy" if legacy else "new")),
            "live": live, "workspace": ws, "port": port if isinstance(port, int) else None, "trades": trades,
            "claude_md": claude_md, "state": st.get("state")}


def server_host(ctx) -> str:
    """asus's MagicDNS name (never runs tailscale)."""
    try:
        from .pairing import server_fqdn
        return server_fqdn(ctx) or "asus"
    except Exception:
        return "asus"


def app_status(ctx, port, timeout: float = 5.0) -> str:
    """GET 127.0.0.1:<port>/api/status (read-only), secret-masked, as compact JSON text (cut)."""
    if not isinstance(port, int) or not 1 <= port <= 65535:
        return "(no port known)"
    if ctx.test and port in LIVE_PORTS:
        return "(not read: a test instance never reads a live app)"
    from .doctor import _scrub_obj
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        c.putrequest("GET", "/api/status", skip_host=True, skip_accept_encoding=True)
        c.putheader("Host", f"127.0.0.1:{port}")
        c.putheader("Accept", "application/json")
        c.endheaders()
        r = c.getresponse()
        raw = r.read(1024 * 1024 + 1)
        if r.status != 200:
            return f"(HTTP {r.status})"
        try:
            obj = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            return "(the answer was not JSON)"
        text = json.dumps(_scrub_obj(obj), ensure_ascii=False, separators=(",", ":"), default=str)
        text = mask(text)
        return text if len(text) <= STATUS_MAX else text[:STATUS_MAX] + "... (cut)"
    except (OSError, http.client.HTTPException) as e:
        return f"(not answering: {type(e).__name__})"
    finally:
        c.close()


def app_context_block(ctx, info: dict, timeout: float = 5.0) -> str:
    lines = [f"[Home Cloud context] The owner is looking at the app \"{info['name']}\" (id {info['id']}).",
             f"- Live folder on asus (what runs; never edit it): {info['live'] or '(unknown)'}",
             f"- Workspace (edit the code here; Home Cloud tests and deploys it): {info['workspace'] or '(unknown)'}",
             f"- Its CLAUDE.md: {info['claude_md'] or '(none)'}" + (" (read it before changing the app)"
                                                                     if info["claude_md"] else ""),
             (f"- Address: http://{server_host(ctx)}:{info['port']}/ (on asus itself http://127.0.0.1:{info['port']}/)"
              if info.get("port") else "- Address: (no port known)")]
    if info.get("trades"):
        lines.append("- This app trades REAL money: never place, close or change a trade, never POST to it; "
                     "ask the owner in this chat before restarting it.")
    lines.append(f"- Its status right now (GET /api/status, read-only): {app_status(ctx, info.get('port'), timeout)}")
    return "\n".join(lines)


_ATTACH_MATCHERS: dict = {}


def _attach_matcher(folder: str):
    m = _ATTACH_MATCHERS.get(folder)
    if m is None:
        from .ignore import Matcher
        m = Matcher.from_text(ATTACH_REFUSED_RULES + ("data\n" if folder == "apps" else ""))
        _ATTACH_MATCHERS[folder] = m
    return m


_RESERVED = re.compile(r"^(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?$", re.I)


def resolve_attachment(ctx, item) -> dict:
    """A cloud path ("files/Reports/x.pdf", "apps/My App/a.py" or {"folder","path"}) -> {"cloud","path","exists",
    "size"}. Raises ValueError with a plain reason."""
    if isinstance(item, dict):
        folder, rel = str(item.get("folder") or ""), str(item.get("path") or "")
    elif isinstance(item, str):
        s = item.replace("\\", "/").lstrip("/")
        folder, _, rel = s.partition("/")
    else:
        raise ValueError("an attachment must be a cloud path such as files/Reports/x.pdf")
    roots = {"apps": Path(ctx.paths.apps_ws), "files": Path(ctx.paths.files_ws)}
    if folder not in roots:
        raise ValueError(f"attachments must be under files/ or apps/ (got {folder or 'nothing'!r})")
    rel = rel.replace("\\", "/").strip("/")
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if not parts:
        raise ValueError("an attachment needs a file name")
    for p in parts:
        if p == ".." or ":" in p or _RESERVED.match(p) or p.endswith((" ", ".")) or any(ord(ch) < 32 for ch in p):
            raise ValueError(f"not a valid path: {rel}")
    rel = "/".join(parts)
    if _attach_matcher(folder).match(rel).ignored:
        raise ValueError(f"{folder}/{rel} is never shared (app data or a secret file)")
    root = roots[folder].resolve()
    path = (roots[folder] / Path(*parts)).resolve()
    if path != root and root not in path.parents:
        raise ValueError(f"not a valid path: {rel}")
    try:
        exists = path.exists()
        size = path.stat().st_size if path.is_file() else None
    except OSError:
        exists, size = False, None
    return {"cloud": f"{folder}/{rel}", "path": str(path), "exists": exists, "size": size}


def attachments_block(items: list) -> str:
    lines = ["[Home Cloud] The owner attached these files (read them with the Read tool):"]
    for a in items:
        if not a["exists"]:
            note = " (not on asus yet: it may still be uploading)"
        elif a["size"] is None:
            note = " (a folder)"
        else:
            note = f" ({a['size']:,} bytes)"
        lines.append(f"- {a['path']}  [cloud path {a['cloud']}]{note}")
    return "\n".join(lines)


# ---- the generated CLAUDE.md ----------------------------------------------------------------------------------------

def find_vaults(ctx) -> list:
    """Obsidian vaults (H19): top-level entries of the Cloud roots that contain .obsidian\\."""
    out = []
    for folder, root in (("files", Path(ctx.paths.files_ws)), ("apps", Path(ctx.paths.apps_ws))):
        try:
            entries = sorted(os.scandir(root), key=lambda e: e.name.casefold())
        except OSError:
            continue
        for e in entries:
            try:
                if e.name.startswith(".") or not e.is_dir(follow_symlinks=False):
                    continue
                if (Path(e.path) / ".obsidian").is_dir():
                    out.append({"name": e.name, "folder": folder, "cloud": f"{folder}/{e.name}", "path": e.path})
            except OSError:
                continue
    return out


def list_apps(ctx) -> list:
    ids = set()
    try:
        for p in Path(ctx.paths.apps_state).glob("*.json"):
            ids.add(p.stem)
    except OSError:
        pass
    ids |= set((ctx.conf.get("legacy") or {}).keys())
    out = []
    for i in sorted(ids):
        info = app_info(ctx, i)
        if info:
            out.append(info)
    return out


def render_claude_md(ctx) -> str:
    tpl_file = Path(ctx.paths.templates) / "assistant-CLAUDE.md"
    try:
        tpl = tpl_file.read_text(encoding="utf-8-sig")
    except OSError:
        tpl = "# Home Cloud assistant\n\n{{VAULTS}}\n\n{{APPS}}\n"
    p = ctx.paths
    vaults = find_vaults(ctx)
    if vaults:
        vtext = "\n".join(f"- **{v['name']}**: `{v['path']}` (cloud path `{v['cloud']}`)" for v in vaults)
    else:
        vtext = "- (none found yet: a vault is a top-level folder of Files or Apps that has a `.obsidian` folder)"
    apps = list_apps(ctx)
    if apps:
        rows = ["| App | id | Live folder (runs; never edit) | Workspace (edit here) | Address |",
                "|---|---|---|---|---|"]
        host = server_host(ctx)
        for a in apps:
            addr = f"http://{host}:{a['port']}/" if a.get("port") else "-"
            name = a["name"].replace("|", "/") + (" (trades real money)" if a.get("trades") else "")
            live = (a["live"] or "-").replace("|", "/")
            ws = (a["workspace"] or "-").replace("|", "/")
            rows.append(f"| {name} | `{a['id']}` | `{live}` | `{ws}` | {addr} |")
        atext = "\n".join(rows)
    else:
        atext = "(no apps known yet)"
    try:
        from .pairing import public_url
        pub = public_url(ctx)
    except Exception:
        pub = "http://asus:8790/"
    web = getattr(ctx, "web", None)
    port = getattr(web, "port", None) or ctx.conf.get_path("ports.hub", 8790) or 8790
    rep = {"{{HOME}}": str(p.home), "{{CODE_ROOT}}": str(p.code_root), "{{CLOUD_ROOT}}": str(p.cloud_root),
           "{{APPS_WS}}": str(p.apps_ws), "{{FILES_WS}}": str(p.files_ws), "{{RT_WS}}": str(p.rt_ws),
           "{{LIVE_APPS}}": str(p.live_apps_root), "{{NEW_APPS_LIVE}}": str(p.new_apps_live),
           "{{LAUNCHER_APPS}}": str(p.launcher_apps), "{{STATE}}": str(p.state), "{{LOGS}}": str(p.logs),
           "{{PYTHON}}": str(p.python), "{{PUBLIC_URL}}": pub, "{{HUB_PORT}}": str(port),
           "{{VAULTS}}": vtext, "{{APPS}}": atext}
    text = tpl
    for k, v in rep.items():
        text = text.replace(k, v)
    return text


SHIM = ('import os, runpy, sys  # Home Cloud assistant shim: runs ..\\hubtool.py with the same arguments\n'
        'sys.argv[0] = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hubtool.py")\n'
        'runpy.run_path(sys.argv[0], run_name="__main__")\n')


def workdir(ctx) -> Path:
    return Path(ctx.paths.home) / "assistant"


def ensure_workdir(ctx) -> list:
    """ServerHub\\assistant\\CLAUDE.md (rendered) and hubtool.py (shim); <home>\\hubtool.py in a test home. Writes
    only what changed. Returns the files written."""
    d = workdir(ctx)
    d.mkdir(parents=True, exist_ok=True)
    written = []
    for name, data in (("CLAUDE.md", render_claude_md(ctx).encode("utf-8")), ("hubtool.py", SHIM.encode("ascii"))):
        f = d / name
        try:
            cur = f.read_bytes()
        except OSError:
            cur = None
        if cur != data:
            _state.write_bytes_atomic(f, data)
            written.append(str(f))
    root_tool = Path(ctx.paths.code_root) / "hubtool.py"
    home_tool = Path(ctx.paths.home) / "hubtool.py"
    if root_tool.is_file():
        try:
            same = root_tool.resolve() == home_tool.resolve()
        except OSError:
            same = False
        if not same:
            data = root_tool.read_bytes()
            try:
                cur = home_tool.read_bytes()
            except OSError:
                cur = None
            if cur != data:
                _state.write_bytes_atomic(home_tool, data)
                written.append(str(home_tool))
    return written


# ---- the assistant -------------------------------------------------------------------------------------------------

class Turn:
    def __init__(self, session: str, n: int, text: str, attachments: list, app: str | None, origin: str,
                 queued_at: float):
        self.session = session
        self.n = n
        self.text = text
        self.attachments = attachments
        self.app = app
        self.origin = origin
        self.queued_at = queued_at
        self.started = 0.0
        self.stop_reason = ""
        self.popen = None
        self.job = None

    def persist(self) -> dict:
        return {"session": self.session, "n": self.n, "text": self.text, "attachments": self.attachments,
                "app": self.app, "origin": self.origin, "queued_at": self.queued_at}


class Assistant:
    def __init__(self, ctx, clock=time.time):
        self.ctx = ctx
        self.clock = clock
        self.log = ctx.logger("assistant")
        self.dir = Path(ctx.paths.state) / "assistant"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.index_file = self.dir / "sessions.json"
        self.queue_file = self.dir / "queue.json"
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._events: dict = {}               # session -> [events] (loaded lazily from the JSONL)
        self._queue: list = []                # [Turn]
        self._running: dict = {}              # session -> Turn
        self._threads: list = []
        self._md_at = 0.0
        self.index = self._load_index()
        self._recover()

    # ---- config ----
    def cfg(self, key):
        v = self.ctx.conf.get_path(f"assistant.{key}", None)
        d = DEFAULTS[key]
        if v is None:
            return d
        if isinstance(d, bool):
            return bool(v)
        if isinstance(d, (int, float)) and not isinstance(d, bool):
            try:
                return type(d)(v)
            except (TypeError, ValueError):
                return d
        return v

    def model(self) -> str:
        m = str(self.cfg("model") or "opus")
        return m if MODEL_RE.match(m) else "opus"

    def effort(self) -> str | None:
        e = str(self.cfg("effort") or "")
        return e if e in EFFORTS else None

    def permission_mode(self) -> str:
        m = str(self.cfg("permission_mode") or "auto")
        return m if m in PERMISSION_MODES else "auto"

    def add_dirs(self) -> list:
        v = self.cfg("add_dirs")
        if isinstance(v, list):
            return [str(x) for x in v if isinstance(x, str) and x.strip()]
        return [str(self.ctx.paths.cloud_root)]

    def deny_rules(self) -> list:
        """--disallowedTools rules for the files that hold secrets (defence in depth: the CLAUDE.md rules and the
        output masking are the main protection; a rule the CLI cannot parse is skipped by it with a warning)."""
        if not self.cfg("deny_secrets"):
            return []
        p = self.ctx.paths
        names = {
            "live": Path(p.live_apps_root).name, "new": Path(p.new_apps_live).name, "home": Path(p.home).name,
        }
        rules = []
        for tool in ("Read", "Edit"):
            rules += [f"{tool}(//**/{names['live']}/*/data/**)", f"{tool}(//**/{names['new']}/*/data/**)",
                      f"{tool}(//**/{names['home']}/secrets/**)", f"{tool}(//**/{names['home']}/syncthing-home/**)",
                      f"{tool}(//**/gateway.json)", f"{tool}(//**/hanko.json)", f"{tool}(//**/.env)",
                      f"{tool}(//**/*.pem)", f"{tool}(//**/*.key)"]
        return rules

    def claude_program(self) -> list | None:
        c = str(self.cfg("claude") or "").strip()
        if not c:
            if self.ctx.test:
                return None                       # test instances never run the real claude unless told to
            found = (CLAUDE_WINGET if Path(CLAUDE_WINGET).is_file() else None) or shutil.which("claude.exe")
            return [found] if found else None
        p = Path(c)
        if not p.is_file():
            return None
        if p.suffix.lower() == ".py":
            return [str(self.ctx.paths.python), str(p)]
        return [str(p)]

    # ---- persistence ----
    def _load_index(self) -> dict:
        d = _state.read_json(self.index_file, default=None)
        if not isinstance(d, dict) or not isinstance(d.get("sessions"), dict):
            d = {"schema": 1, "sessions": {}}
        clean = {}
        for sid, s in d["sessions"].items():
            if SESSION_RE.match(str(sid)) and isinstance(s, dict):
                clean[sid] = s
        d["sessions"] = clean
        return d

    def _save_index(self) -> None:
        with self._lock:
            _state.write_json_atomic(self.index_file, self.index)

    def _save_queue(self) -> None:
        with self._lock:
            _state.write_json_atomic(self.queue_file, {"schema": 1, "turns": [t.persist() for t in self._queue]})

    def _file(self, sid: str) -> Path:
        return self.dir / f"{sid}.jsonl"

    def _events_of(self, sid: str) -> list:
        with self._lock:
            evs = self._events.get(sid)
            if evs is None:
                evs = [e for e in _state.read_jsonl(self._file(sid)) if isinstance(e, dict)
                       and isinstance(e.get("seq"), int)]
                evs.sort(key=lambda e: e["seq"])
                self._events[sid] = evs
                s = self.index["sessions"].get(sid)
                if s is not None and evs:
                    s["last_seq"] = max(int(s.get("last_seq") or 0), evs[-1]["seq"])
            return evs

    def _emit(self, sid: str, ev: dict) -> dict:
        with self._cond:
            s = self.index["sessions"].get(sid)
            if s is None:
                return ev
            evs = self._events_of(sid)
            seq = max(int(s.get("last_seq") or 0), evs[-1]["seq"] if evs else 0) + 1
            rec = dict(ev)
            rec["seq"] = seq
            rec["at"] = round(self.clock(), 3)
            s["last_seq"] = seq
            evs.append(rec)
            try:
                _state.append_jsonl(self._file(sid), rec)
            except OSError as e:
                self.log.warning("could not write the session log %s: %s", sid, e)
            self._cond.notify_all()
            return rec

    def _recover(self) -> None:
        """After a hub (re)start: a turn that was running is reported as interrupted; queued turns are queued again."""
        changed = False
        for sid, s in self.index["sessions"].items():
            if s.get("state") == "running":
                self._emit(sid, {"type": "error", "turn": s.get("turns"),
                                 "text": "Home Cloud restarted while Claude was working, so this answer stopped. "
                                         "Send your message again to continue (Claude remembers the conversation)."})
                self._emit(sid, {"type": "turn_end", "turn": s.get("turns"), "state": "interrupted", "seconds": None,
                                 "asks": False})
                s["state"] = "idle"
                s["last_status"] = "interrupted"
                changed = True
            elif s.get("state") == "queued":
                s["state"] = "idle"
                changed = True
        q = _state.read_json(self.queue_file, default=None)
        turns = q.get("turns") if isinstance(q, dict) and isinstance(q.get("turns"), list) else []
        for t in turns:
            try:
                sid = str(t["session"])
                if sid not in self.index["sessions"]:
                    continue
                self._queue.append(Turn(sid, int(t["n"]), str(t["text"]), list(t.get("attachments") or []),
                                        t.get("app"), str(t.get("origin") or "owner"), float(t.get("queued_at") or 0)))
                self.index["sessions"][sid]["state"] = "queued"
                changed = True
            except (KeyError, TypeError, ValueError):
                continue
        if changed:
            self._save_index()

    # ---- public API ----
    def _session(self, sid) -> dict:
        if not isinstance(sid, str) or not SESSION_RE.match(sid):
            raise HttpError(400, "session must be a session id")
        s = self.index["sessions"].get(sid)
        if s is None:
            raise HttpError(404, "no such conversation")
        return s

    def send(self, session, text, attachments=(), app=None, title=None, origin: str = "owner") -> dict:
        if not self.cfg("enabled"):
            raise HttpError(409, "Claude is switched off in Home Cloud's settings")
        if not isinstance(text, str) or not text.strip():
            raise HttpError(400, "write a message first")
        if len(text) > TEXT_MAX:
            raise HttpError(413, f"a message can have at most {TEXT_MAX} characters")
        if attachments is None:
            attachments = []
        if not isinstance(attachments, (list, tuple)):
            raise HttpError(400, "attachments must be a list of cloud paths")
        if len(attachments) > ATTACH_MAX:
            raise HttpError(400, f"at most {ATTACH_MAX} attachments")
        resolved = []
        for a in attachments:
            try:
                resolved.append(resolve_attachment(self.ctx, a))
            except ValueError as e:
                raise HttpError(400, str(e))
        if app not in (None, ""):
            if not isinstance(app, str) or app_info(self.ctx, app) is None:
                raise HttpError(400, "unknown app")
        else:
            app = None
        if title is not None and not isinstance(title, str):
            raise HttpError(400, "title must be text")
        origin = re.sub(r"[^a-z0-9-]", "", str(origin or "owner").lower())[:20] or "owner"
        now = self.clock()
        with self._cond:
            if session in (None, ""):
                sid = str(uuid.uuid4())
                first = " ".join(text.split())
                self.index["sessions"][sid] = {
                    "id": sid, "title": (title or first)[:TITLE_MAX].strip() or "New conversation",
                    "created": now, "updated": now, "turns": 0, "last_seq": 0, "state": "idle", "app": app,
                    "claude_session": sid, "claude_started": False, "cost_usd": 0.0, "last_status": "",
                    "last_text": "", "asks": False, "origin": origin}
            else:
                sid = session
                self._session(sid)
            s = self.index["sessions"][sid]
            waiting = sum(1 for t in self._queue if t.session == sid)
            if waiting >= int(self.cfg("max_queued_per_session")):
                raise HttpError(429, "Claude already has several messages of this conversation waiting")
            if len(self._queue) >= int(self.cfg("max_queued")):
                raise HttpError(429, "Claude has too many messages waiting; please try again in a few minutes")
            n = int(s.get("turns") or 0) + 1
            s["turns"] = n
            s["updated"] = now
            s["app"] = app or s.get("app")
            s["asks"] = False
            turn = Turn(sid, n, text, [a["cloud"] for a in resolved], app, origin, now)
            self._emit(sid, {"type": "user", "turn": n, "text": text, "attachments": [a["cloud"] for a in resolved],
                             "app": app, "origin": origin})
            self._queue.append(turn)
            self._save_queue()
            s["state"] = "queued"
            self._save_index()
            started = self._schedule()
            queued = 0 if turn in started else self._position(turn)
            if queued:
                self._emit(sid, {"type": "turn_queued", "turn": n, "position": queued,
                                 "text": "waiting for Claude to finish another task" if sid not in self._running
                                 else "waiting for the answer before it"})
            return {"ok": True, "session": sid, "turn": n, "queued": queued, "state": s["state"]}

    def _position(self, turn) -> int:
        try:
            return self._queue.index(turn) + 1
        except ValueError:
            return 0

    def _schedule(self) -> list:
        """Start queued turns while fewer than max_running run (one turn per session at a time)."""
        started = []
        with self._cond:
            if self.ctx.stopping.is_set():
                return started
            limit = max(1, int(self.cfg("max_running")))
            i = 0
            while len(self._running) < limit and i < len(self._queue):
                t = self._queue[i]
                if t.session in self._running:
                    i += 1
                    continue
                self._queue.pop(i)
                self._running[t.session] = t
                t.started = self.clock()
                s = self.index["sessions"].get(t.session)
                if s is not None:
                    s["state"] = "running"
                started.append(t)
                th = threading.Thread(target=self._run_turn, args=(t,), daemon=True,
                                      name=f"hub-assistant-turn-{t.session[:8]}")
                self._threads = [x for x in self._threads if x.is_alive()] + [th]
                th.start()
            if started:
                self._save_queue()
                self._save_index()
        return started

    def poll(self, session, after=0, wait_s: float = 25.0) -> dict:
        s = self._session(session)
        try:
            after = int(after or 0)
        except (TypeError, ValueError):
            raise HttpError(400, "after must be a number")
        try:
            wait_s = float(wait_s)
        except (TypeError, ValueError):
            wait_s = 25.0
        wait_s = max(0.0, min(wait_s, float(self.cfg("poll_max_s")), 25.0))
        end = time.monotonic() + wait_s
        reset = False
        with self._cond:
            while True:
                if session not in self.index["sessions"]:
                    raise HttpError(404, "no such conversation")
                evs = self._events_of(session)
                last = evs[-1]["seq"] if evs else 0
                if after > last:
                    after, reset = 0, True
                new = [e for e in evs if e["seq"] > after]
                left = end - time.monotonic()
                if new or left <= 0 or self.ctx.stopping.is_set():
                    break
                self._cond.wait(min(left, 1.0))
            out = new[:EVENTS_PER_POLL]
            return {"ok": True, "session": session, "events": out, "more": len(new) > len(out),
                    "running": session in self._running,
                    "queued": next((self._position(t) for t in self._queue if t.session == session), 0),
                    "state": s.get("state", "idle"), "last_seq": last, "reset": reset}

    def stop(self, session) -> dict:
        self._session(session)
        with self._cond:
            dropped = [t for t in self._queue if t.session == session]
            self._queue = [t for t in self._queue if t.session != session]
            for t in dropped:
                self._emit(session, {"type": "turn_end", "turn": t.n, "state": "stopped", "seconds": 0,
                                     "asks": False, "text": "Stopped before Claude started on it."})
            if dropped:
                self._save_queue()
            cur = self._running.get(session)
            if cur is not None:
                cur.stop_reason = "stopped by the owner"
            elif dropped:
                self.index["sessions"][session]["state"] = "idle"
                self.index["sessions"][session]["last_status"] = "stopped"
                self._save_index()
        return {"ok": True, "stopped": cur is not None, "dropped": len(dropped)}

    def rename(self, session, title) -> dict:
        s = self._session(session)
        if not isinstance(title, str) or not title.strip():
            raise HttpError(400, "give the conversation a name")
        title = " ".join(title.split())[:TITLE_MAX]
        with self._lock:
            s["title"] = title
            s["renamed"] = True
            self._save_index()
        return {"ok": True, "session": session, "title": title}

    def delete(self, session) -> dict:
        self._session(session)
        with self._cond:
            if session in self._running or any(t.session == session for t in self._queue):
                self.stop(session)
            cur = self._running.get(session)
            if cur is not None:
                cur.stop_reason = cur.stop_reason or "the conversation was deleted"
            del self.index["sessions"][session]
            self._events.pop(session, None)
            self._save_index()
            self._cond.notify_all()
        try:
            self._file(session).unlink()
        except OSError:
            pass
        return {"ok": True, "deleted": session}

    def _session_view(self, s: dict) -> dict:
        keys = ("id", "title", "created", "updated", "turns", "state", "app", "cost_usd", "last_status", "last_text",
                "asks", "origin", "renamed")
        v = {k: s.get(k) for k in keys}
        v["queued"] = next((self._position(t) for t in self._queue if t.session == s["id"]), 0)
        v["running"] = s["id"] in self._running
        return v

    def sessions(self) -> dict:
        with self._lock:
            rows = [self._session_view(s) for s in self.index["sessions"].values()]
        rows.sort(key=lambda r: float(r.get("updated") or 0), reverse=True)
        return {"ok": True, "sessions": rows, "running": len(self._running), "queued": len(self._queue),
                "max_running": int(self.cfg("max_running")), "claude": bool(self.claude_program()),
                "doctor": self.doctor_block(), "attention": self.notifications()}

    def doctor_block(self) -> dict:
        """The v1 doctor's state and its open questions, so they show in the Claude section too (H16.2)."""
        out = {"running": False, "issue": "", "questions": []}
        doc = getattr(self.ctx, "doctor", None)
        if doc is not None:
            try:
                st = doc.status()
                out.update(running=bool(st.get("running")), issue=str(st.get("issue") or ""))
            except Exception:
                pass
        ch = getattr(self.ctx, "chat", None)
        if ch is not None and hasattr(ch, "open_question_list"):
            try:
                for m in ch.open_question_list():
                    out["questions"].append({k: m.get(k) for k in ("id", "seq", "at", "from", "text", "choices")})
            except Exception:
                self.log.exception("chat.open_question_list failed")
        return out

    def notifications(self, now=None) -> list:
        """Claude's open questions to the owner (a finished turn whose answer ends with a question), newest first."""
        now = self.clock() if now is None else float(now)
        try:
            from .pairing import public_url
            url = public_url(self.ctx) + "#claude"
        except Exception:
            url = "#claude"
        out = []
        with self._lock:
            for s in self.index["sessions"].values():
                if not s.get("asks") or now - float(s.get("updated") or 0) > ATTENTION_MAX_AGE_S:
                    continue
                text = " ".join(str(s.get("last_text") or "").split())
                if len(text) > NOTIFY_TEXT_MAX:
                    text = "\u2026" + text[-(NOTIFY_TEXT_MAX - 1):]
                out.append({"id": f"assistant-{s['id']}-{s.get('turns')}", "title": "Claude has a question",
                            "text": text, "url": url, "session": s["id"], "at": s.get("updated")})
        out.sort(key=lambda x: float(x.get("at") or 0), reverse=True)
        return out

    def is_running(self, session: str) -> bool:
        """True while a turn of this conversation runs (hubtool's remote-access commands are accepted only then)."""
        s = str(session or "")
        return bool(s) and s in self._running

    def status(self) -> dict:
        return {"ok": True, "enabled": bool(self.cfg("enabled")), "claude": bool(self.claude_program()),
                "model": self.model(), "effort": self.effort(), "permission_mode": self.permission_mode(),
                "running": [{"session": t.session, "turn": t.n, "since": t.started} for t in self._running.values()],
                "queued": len(self._queue), "max_running": int(self.cfg("max_running")),
                "turn_timeout_s": int(self.cfg("turn_timeout_s")), "sessions": len(self.index["sessions"])}

    # ---- one turn ----
    def build_prompt(self, turn: Turn) -> str:
        parts = []
        if turn.app:
            info = app_info(self.ctx, turn.app)
            if info:
                parts.append(app_context_block(self.ctx, info, float(self.cfg("status_timeout_s"))))
        if turn.attachments:
            items = []
            for a in turn.attachments:
                try:
                    items.append(resolve_attachment(self.ctx, a))
                except ValueError:
                    continue
            if items:
                parts.append(attachments_block(items))
        parts.append(turn.text)
        return "\n\n".join(parts)

    def child_env(self, turn: Turn) -> dict:
        env = clean_env()
        pydir = str(Path(str(self.ctx.paths.python)).parent)
        env["PATH"] = pydir + os.pathsep + env.get("PATH", "")
        web = getattr(self.ctx, "web", None)
        env["HOMECLOUD_HUB_PORT"] = str(getattr(web, "port", None) or self.ctx.conf.get_path("ports.hub", 8790))
        env["HOMECLOUD_ASSISTANT_SESSION"] = turn.session
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        return env

    def refresh_claude_md(self, force: bool = False) -> None:
        now = time.monotonic()
        if force or now - self._md_at >= float(self.cfg("claude_md_refresh_s")):
            try:
                ensure_workdir(self.ctx)
                self._md_at = now
            except OSError as e:
                self.log.warning("could not write %s: %s", workdir(self.ctx), e)

    def _end(self, turn: Turn, state: str, asks: bool = False, error: str = "", result: dict | None = None) -> None:
        secs = round(self.clock() - turn.started, 1) if turn.started else None
        with self._cond:
            self._running.pop(turn.session, None)
            s = self.index["sessions"].get(turn.session)
            if s is not None:
                if error:
                    self._emit(turn.session, {"type": "error", "turn": turn.n, "text": error})
                self._emit(turn.session, {"type": "turn_end", "turn": turn.n, "state": state, "seconds": secs,
                                          "asks": bool(asks)})
                s["state"] = "queued" if any(t.session == turn.session for t in self._queue) else "idle"
                s["last_status"] = state
                s["updated"] = self.clock()
                s["asks"] = bool(asks) and state == "done"
                if result is not None:
                    if isinstance(result.get("cost_usd"), (int, float)):
                        s["cost_usd"] = round(float(s.get("cost_usd") or 0) + float(result["cost_usd"]), 4)
                    if result.get("text"):
                        s["last_text"] = str(result["text"])[-600:]
                elif error:
                    s["last_text"] = error[:600]
                self._save_index()
        self._schedule()

    def _run_turn(self, turn: Turn) -> None:
        sid = turn.session
        try:
            self._emit(sid, {"type": "turn_start", "turn": turn.n, "model": self.model(), "effort": self.effort()})
            prog = self.claude_program()
            if prog is None:
                self._end(turn, "error", error="Claude is not set up on this server (the claude program was not "
                                               "found), so nobody could answer.")
                return
            self.refresh_claude_md()
            prompt = self.build_prompt(turn)
            s = self.index["sessions"].get(sid) or {}
            claude_sid = str(s.get("claude_session") or sid)
            resume = bool(s.get("claude_started"))
            rc, parser, err, why = self._spawn(turn, prog, prompt, claude_sid, resume)
            if why == "" and not resume and not parser.saw_result() and "already in use" in (err or "").lower():
                # Claude already has this conversation (an earlier turn was cut off before the hub noted it)
                resume = True
                rc, parser, err, why = self._spawn(turn, prog, prompt, claude_sid, True)
            if (why == "" and resume and not parser.saw_result() and "no conversation found" in (err or "").lower()):
                # Claude's own copy of the conversation is gone (another Windows account, a cleaned profile):
                # start a new one with a short summary of what was said
                self._emit(sid, {"type": "status", "turn": turn.n,
                                 "text": "Claude could not open its earlier copy of this conversation, so it starts "
                                         "a new one with a summary of the last messages."})
                new_sid = str(uuid.uuid4())
                with self._lock:
                    if sid in self.index["sessions"]:
                        self.index["sessions"][sid].update(claude_session=new_sid, claude_started=False)
                        self._save_index()
                prompt = self.summary(sid, turn.n) + "\n\n" + prompt
                rc, parser, err, why = self._spawn(turn, prog, prompt, new_sid, False)
                claude_sid = new_sid
            for ev in parser.flush():
                self._emit(sid, dict(ev, turn=turn.n))
            fin = parser.final()
            if parser.session_id or parser.saw_result():
                with self._lock:
                    if sid in self.index["sessions"]:
                        self.index["sessions"][sid].update(claude_session=parser.session_id or claude_sid,
                                                           claude_started=True)
            if why == "timeout":
                secs = float(self.cfg("turn_timeout_s"))
                limit = f"{int(round(secs / 60))} minutes" if secs >= 120 else f"{int(secs)} seconds"
                self._end(turn, "timeout", error=f"Claude did not finish within {limit}, so it was stopped. "
                                                 "Claude remembers the conversation: ask it to continue.",
                          result=fin if fin.get("saw_result") else None)
            elif why == "stopping":
                self._end(turn, "interrupted", error="Home Cloud is restarting, so this answer stopped.")
            elif why:
                self._end(turn, "stopped", result=fin if fin.get("saw_result") else None)
            elif fin.get("saw_result") and fin.get("ok"):
                text = str(fin.get("text") or "").rstrip()
                self._end(turn, "done", asks=text.endswith("?"), result=fin)
            else:
                why_text = ""
                if fin.get("saw_result"):
                    why_text = str(fin.get("text") or "").strip()
                if not why_text:
                    lines = [ln for ln in (err or "").strip().splitlines() if ln.strip()]
                    why_text = lines[-1] if lines else (parser.noise[-1] if parser.noise else f"exit code {rc}")
                self._end(turn, "error", error="Claude could not finish: " + mask(why_text)[:500],
                          result=fin if fin.get("saw_result") else None)
        except Exception as e:
            self.log.exception("assistant turn %s/%s failed", sid, turn.n)
            self._end(turn, "error", error=f"Claude could not be started ({type(e).__name__}).")

    def _spawn(self, turn: Turn, prog: list, prompt: str, claude_sid: str, resume: bool) -> tuple:
        """Runs one claude process; streams its events into the session. Returns (rc, parser, stderr text, why)
        where why is "" (it ended by itself), "timeout", "stopping" (the hub stops) or the stop reason."""
        cmd = build_command(prog, session_id=claude_sid, resume=resume, model=self.model(), effort=self.effort(),
                            permission_mode=self.permission_mode(), add_dirs=self.add_dirs(),
                            strict_mcp=bool(self.cfg("strict_mcp")),
                            permission_prompts=(str(self.cfg("permission_prompts") or "") or None),
                            deny=self.deny_rules())
        wd = workdir(self.ctx)
        wd.mkdir(parents=True, exist_ok=True)
        parser = StreamParser()
        job = _job()
        p = subprocess.Popen(cmd, cwd=str(wd), env=self.child_env(turn), stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=0x08000000)
        job.assign(p)
        turn.popen, turn.job = p, job
        sid = turn.session
        err_chunks: list = []

        def read_out():
            try:
                for raw in iter(p.stdout.readline, b""):
                    for ev in parser.feed_line(raw):
                        self._emit(sid, dict(ev, turn=turn.n))
            except (OSError, ValueError):
                pass
            except Exception:
                self.log.exception("assistant stream reader failed")

        def read_err():
            total = 0
            try:
                while True:
                    b = p.stderr.read(4096)
                    if not b:
                        break
                    err_chunks.append(b)
                    total += len(b)
                    while total > STDERR_KEEP and len(err_chunks) > 1:
                        total -= len(err_chunks.pop(0))
            except (OSError, ValueError):
                pass

        def write_in():
            try:
                p.stdin.write(prompt.encode("utf-8"))
            except (OSError, ValueError):
                pass
            finally:
                try:
                    p.stdin.close()
                except (OSError, ValueError):
                    pass

        t_out = threading.Thread(target=read_out, daemon=True, name="assistant-out")
        t_err = threading.Thread(target=read_err, daemon=True, name="assistant-err")
        t_out.start()
        t_err.start()
        threading.Thread(target=write_in, daemon=True, name="assistant-in").start()
        deadline = time.monotonic() + float(self.cfg("turn_timeout_s"))
        why = ""
        while p.poll() is None:
            if time.monotonic() >= deadline:
                why = "timeout"
                break
            if self.ctx.stopping.is_set():
                why = "stopping"
                break
            if turn.stop_reason:
                why = turn.stop_reason
                break
            time.sleep(0.2)
        if p.poll() is None:
            self.log.warning("assistant turn %s/%s: killing claude (%s)", sid[:8], turn.n, why)
            kill_tree(p, job)
        try:
            p.wait(15)
        except subprocess.TimeoutExpired:
            pass
        job.close()                                  # anything still in the job ends here
        t_out.join(10)
        t_err.join(5)
        for st in (p.stdout, p.stderr):
            try:
                st.close()
            except (OSError, ValueError):
                pass
        turn.popen = turn.job = None
        err = b"".join(err_chunks).decode("utf-8", "replace")
        return p.returncode, parser, err, why

    def summary(self, sid: str, upto: int) -> str:
        """The last owner messages and answers of a session (for a restart without Claude's own copy)."""
        lines = ["[Home Cloud] Your earlier copy of this conversation could not be opened. The last messages were:"]
        pairs = []
        for e in self._events_of(sid):
            if e.get("turn") == upto:
                break
            if e.get("type") == "user":
                pairs.append(("Owner", str(e.get("text") or "")))
            elif e.get("type") == "result" and e.get("text"):
                pairs.append(("You", str(e.get("text") or "")))
        for who, text in pairs[-12:]:
            text = " ".join(text.split())
            lines.append(f"- {who}: {text[:1500]}")
        if len(lines) == 1:
            lines.append("- (nothing recorded)")
        return "\n".join(lines)

    def shutdown(self, wait_s: float = 20.0) -> None:
        """The hub stops: running turns end (their process trees are killed), queued turns stay in queue.json."""
        with self._cond:
            self._cond.notify_all()
            threads = list(self._threads)
        end = time.monotonic() + wait_s
        for th in threads:
            th.join(max(0.0, end - time.monotonic()))

    # ---- routes ----
    def register(self, web) -> None:
        @web.route("POST", "/api/assistant/send", max_body=256 * 1024)
        def a_send(req):
            body = json_body(req)
            return 200, self.send(body.get("session"), body.get("text"), body.get("attachments") or [],
                                  body.get("app"), body.get("title"), body.get("origin") or "owner")

        @web.route("GET", "/api/assistant/poll")
        def a_poll(req):
            q = req["query"]
            return 200, self.poll(q.get("session"), q.get("after", 0), q.get("wait", 25))

        @web.route("POST", "/api/assistant/stop", max_body=16 * 1024)
        def a_stop(req):
            body = json_body(req)
            return 200, self.stop(body.get("session"))

        @web.route("GET", "/api/assistant/sessions")
        def a_sessions(req):
            return 200, self.sessions()

        @web.route("POST", "/api/assistant/rename", max_body=16 * 1024)
        def a_rename(req):
            body = json_body(req)
            return 200, self.rename(body.get("session"), body.get("title"))

        @web.route("POST", "/api/assistant/delete", max_body=16 * 1024)
        def a_delete(req):
            body = json_body(req)
            return 200, self.delete(body.get("session"))

        @web.route("GET", "/api/assistant/status")
        def a_status(req):
            return 200, self.status()


# ---- module contract -----------------------------------------------------------------------------------------------

def init(ctx) -> None:
    ensure_workdir(ctx)


def start(ctx):
    a = Assistant(ctx)
    ctx.assistant = a
    a.refresh_claude_md(force=True)
    if getattr(ctx, "web", None) is not None:
        a.register(ctx.web)
    if a._queue:
        a._schedule()
    return a


def stop(ctx):
    a = getattr(ctx, "assistant", None)
    if a is not None:
        a.shutdown()


def _cli(argv, ctx) -> int:
    sub = argv[1] if len(argv) > 1 else "status"
    if sub == "claude-md":
        written = ensure_workdir(ctx)
        print("written: " + ", ".join(written) if written else "CLAUDE.md is up to date")
        return 0
    if sub == "status":
        d = _state.read_json(Path(ctx.paths.state) / "assistant" / "sessions.json", default={}) or {}
        n = len(d.get("sessions") or {})
        print(f"conversations: {n}; working folder: {workdir(ctx)}")
        return 0
    print("usage: hub.py assistant status|claude-md")
    return 2


CLI = {"assistant": _cli}
