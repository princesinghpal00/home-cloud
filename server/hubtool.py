"""hubtool.py - the Home Cloud tool used by the doctor Claude and by the remote Claude (addendum H5).

It only talks HTTP to the hub on 127.0.0.1 (port 8790; a test hub sets HOMECLOUD_HUB_PORT to one of its test ports)
and has no command that writes files on asus, runs programs on asus, touches tailscale, the gateway, scheduled tasks or the trading
apps. Output is plain text. Exit code 0 = done, 1 = failed / not allowed.

  python hubtool.py ping
  python hubtool.py status
  python hubtool.py devices
  python hubtool.py logs hub|syncthing [--lines N]
  python hubtool.py logs deploy <app> [--lines N]
  python hubtool.py logs agent <device> [--lines N]
  python hubtool.py agent <device> diag|ping|rescan [folder]|restart-sync|start-sync|pause-all|resume-all
  python hubtool.py st restart
  python hubtool.py st rescan [folder]
  python hubtool.py app <id> status|hold
  python hubtool.py say "<text>" [--kind info|error|working]
  python hubtool.py ask "<question>" --choice A --choice B
  python hubtool.py resolve "<what fixed it>"
  python hubtool.py cloud list files|apps ["<path>"] [--pc <computer>]
  python hubtool.py cloud pcs [<computer>]
  python hubtool.py cloud vaults
  python hubtool.py cloud deleted files|apps ["<path prefix>"]
  python hubtool.py cloud keep <computer> files|apps "<top-level name>"
  python hubtool.py cloud free <computer> files|apps "<top-level name>"
  python hubtool.py cloud restore files|apps <id> [<id> ...]
  python hubtool.py pc <computer> pause|resume
  python hubtool.py pc <computer> review files|apps server-wins|keep-mine
  python hubtool.py pc <computer> ls "C:\\path"
  python hubtool.py pc <computer> read "C:\\path\\file" [--bytes N]
  python hubtool.py pc <computer> write "C:\\path\\file" --from <file on asus>
  python hubtool.py pc <computer> rm "C:\\path"
  python hubtool.py pc <computer> run "<PowerShell command>" [--timeout S]
  python hubtool.py pc <computer> result <action id>
  python hubtool.py upgrades
  python hubtool.py upgrades report [YYYY-MM-DD]
  python hubtool.py upgrades do|no ready|<idea id>
  python hubtool.py usage [--fresh] [--json]

v2 (integration 2026-12-10): the cloud drive commands (hub\\clouddrive.py routes /api/cloud/...) and pausing a PC's
uploads (/api/simple/pause, the same as the Pause button in the app). The commands that change something on a PC or
in the cloud (cloud keep, cloud free, cloud restore, pc pause/resume) are for the owner's own Claude in the Home Cloud
app only (HOMECLOUD_ASSISTANT_SESSION set by hub\\assistant.py); the automatic doctor (HOMECLOUD_RUN_ID) may only
look (cloud list, pcs, vaults, deleted).
Review 2026-12-10: the nightly upgrade check asks no chat questions any more. `upgrades` shows the last check, a tested
update that waits for the owner's OK and the open ideas from other projects; `upgrades do|no` (owner's Claude in the
app only) answers them through /api/upgrades/answer.
2026-12-15: `usage` prints Claude's plan usage as the hub itself reads it (hub\\usage.py, GET /api/usage): the 5-hour
and the weekly windows as percent used with their reset times. `--fresh` asks the hub for a new reading first (at most
one tiny call a minute), `--json` prints the stored reading. Read-only; `status` shows the same in one line.
"""
from __future__ import annotations

import base64
import http.client
import json
import os
import re
import socket
import sys
import time
import urllib.parse
from pathlib import Path

DEFAULT_PORT = 8790
# the live hub, or a hub test instance (spec 2.2 test ranges, v2 H20 test ranges 19300-19499); never a trading app or
# the gateway
ALLOWED_PORTS = frozenset([DEFAULT_PORT]) | frozenset(range(18800, 19000)) | frozenset(range(19300, 19500))
CLOUD_FOLDERS = ("files", "apps")
CLOUD_LABELS = {"files": "Files", "apps": "Apps"}
DELETED_ID_MAX = 1000
LIST_MAX = 300
RUN_ID_RE = re.compile(r"^r-[0-9]{8}-[0-9]{6}-[0-9a-f]{4,8}$")
APP_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
FOLDER_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
DEVICE_RE = re.compile(r"^[A-Za-z0-9._ -]{1,64}$")
AGENT_ACTIONS = ("diag", "ping", "rescan", "restart-sync", "start-sync", "pause-all", "resume-all")
TEXT_MAX = 4000
QUESTION_MAX = 1000
LINES_MAX = 1000

USAGE = "usage:\n" + "\n".join(ln for ln in (__doc__ or "").splitlines() if ln.startswith("  python hubtool.py"))


class ToolError(Exception):
    """A failure to report to the caller (exit 1)."""


# ---- HTTP ---------------------------------------------------------------------------------------------------------

def hub_port() -> int:
    raw = os.environ.get("HOMECLOUD_HUB_PORT", "").strip()
    if not raw:
        return DEFAULT_PORT
    try:
        port = int(raw)
    except ValueError:
        raise ToolError(f"HOMECLOUD_HUB_PORT is not a port number: {raw[:20]}")
    if port not in ALLOWED_PORTS:
        raise ToolError(f"HOMECLOUD_HUB_PORT {port} is not a Home Cloud hub port")
    return port


def call(method: str, path: str, body=None, timeout: float = 30.0):
    """(status, parsed JSON or text). Raises ToolError when the hub does not answer."""
    port = hub_port()
    headers = {"Host": f"127.0.0.1:{port}", "Accept": "application/json", "User-Agent": "hubtool/1"}
    run_id = os.environ.get("HOMECLOUD_RUN_ID", "")
    if RUN_ID_RE.match(run_id):
        headers["X-HomeCloud-Run"] = run_id
    sid = os.environ.get("HOMECLOUD_ASSISTANT_SESSION", "").strip()
    if re.match(r"^[A-Za-z0-9-]{8,80}$", sid):
        headers["X-HomeCloud-Assistant"] = sid      # the hub checks that this conversation's turn is running
    if os.environ.get("HOMECLOUD_UPGRADE", "").strip():
        headers["X-HomeCloud-Upgrade"] = "1"        # the hub refuses remote actions to the upgrade check
    data = None
    if method == "POST":
        data = json.dumps(body if body is not None else {}, ensure_ascii=False).encode("utf-8")
        headers["X-HUB"] = "1"
        headers["Content-Type"] = "application/json; charset=utf-8"
        headers["Content-Length"] = str(len(data))
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        status = resp.status
    except (ConnectionRefusedError, socket.timeout, TimeoutError, OSError, http.client.HTTPException) as e:
        if isinstance(e, (socket.timeout, TimeoutError)):
            raise ToolError(f"the Home Cloud hub on 127.0.0.1:{port} did not answer in time")
        raise ToolError(f"the Home Cloud hub is not answering on 127.0.0.1:{port} ({type(e).__name__})")
    finally:
        conn.close()
    text = raw.decode("utf-8", "replace")
    try:
        return status, json.loads(text) if text else None
    except ValueError:
        return status, text


def need_ok(status, body, what: str):
    if status == 200 and not (isinstance(body, dict) and body.get("ok") is False and "error" in body):
        return body
    err = body.get("error") if isinstance(body, dict) else str(body or "")[:300]
    if status == 404 and what.startswith("app"):
        raise ToolError(f"{what}: {err or 'not found'} (is the deployer installed on this hub?)")
    if status == 403:
        raise ToolError(f"{what}: refused by the hub ({err})")
    raise ToolError(f"{what}: {err or 'HTTP ' + str(status)}")


# ---- formatting ---------------------------------------------------------------------------------------------------

def human_bytes(n) -> str:
    try:
        n = float(n or 0)
    except (TypeError, ValueError):
        return "?"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1000.0
    return f"{n:.1f} TB"


def human_secs(s) -> str:
    if s is None:
        return "estimating..."
    try:
        s = int(s)
    except (TypeError, ValueError):
        return "?"
    if s < 60:
        return f"~{s} s"
    if s < 3600:
        return f"~{round(s / 60)} min"
    h, m = divmod(round(s / 60), 60)
    return f"~{h} h {m} min" if m else f"~{h} h"


def ago(ts, now=None) -> str:
    if not ts:
        return "never"
    now = time.time() if now is None else now
    d = max(0, int(now - float(ts)))
    if d < 60:
        return f"{d} s ago"
    if d < 3600:
        return f"{d // 60} min ago"
    if d < 86400:
        return f"{d // 3600} h {d % 3600 // 60} min ago"
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(ts)))


def clock(ts) -> str:
    try:
        return time.strftime("%H:%M", time.localtime(float(ts)))
    except (TypeError, ValueError, OSError):
        return "?"


def bar(pct, width: int = 20) -> str:
    """A text progress bar: [##########----------]."""
    if pct is None:
        return "[" + "?" * width + "]"
    try:
        p = max(0.0, min(100.0, float(pct)))
    except (TypeError, ValueError):
        return "[" + "?" * width + "]"
    n = int(round(width * p / 100.0))
    if p < 100.0:
        n = min(n, width - 1)                      # never look full while something is still pending
    return "[" + "#" * n + "-" * (width - n) + "]"


def pct_text(pct) -> str:
    """' 72%'; rounds down, so 99.7 % reads 99% until it is really done."""
    if pct is None:
        return "  ?%"
    try:
        p = max(0.0, min(100.0, float(pct)))
    except (TypeError, ValueError):
        return "  ?%"
    return "100%" if p >= 100.0 else f"{int(p):3d}%"


def progress_lines(p: dict, indent: str = "    ") -> list:
    """Upload (what the server still needs from this PC) and download lines of an H11 progress block."""
    out = []
    ui, ub = int(p.get("upload_items") or 0), int(p.get("upload_bytes") or 0)
    if ui or ub:
        out.append(f"{indent}upload   {bar(p.get('upload_pct'))} {pct_text(p.get('upload_pct'))}  "
                   f"{ui} files, {human_bytes(ub)} left, {human_secs(p.get('upload_eta_s'))}")
    else:
        out.append(f"{indent}upload   {bar(100)} 100%  up to date")
    di, db = int(p.get("download_items") or 0), int(p.get("download_bytes") or 0)
    if di or db:
        out.append(f"{indent}download {bar(p.get('download_pct'))} {pct_text(p.get('download_pct'))}  "
                   f"{di} files, {human_bytes(db)} left, {human_secs(p.get('download_eta_s'))}")
    else:
        out.append(f"{indent}download {bar(100)} 100%  up to date")
    return out


def folder_progress_line(f: dict, indent: str = "      ") -> str:
    up = f.get("upload") if isinstance(f.get("upload"), dict) else None
    dn = f.get("download") if isinstance(f.get("download"), dict) else None
    parts = [f"{indent}{f.get('id') or '?'}: {f.get('state') or '?'}"]
    if up is not None:
        if int(up.get("need_items") or 0) or int(up.get("need_bytes") or 0):
            parts.append(f"upload {bar(up.get('pct'), 10)} {pct_text(up.get('pct')).strip()} "
                         f"({int(up.get('need_items') or 0)} files, {human_bytes(up.get('need_bytes'))} left)")
        else:
            parts.append("upload done")
    elif f.get("server_completion") is not None:
        parts.append(f"server has {float(f['server_completion']):.0f}%")
    if dn is not None:
        if int(dn.get("need_items") or 0) or int(dn.get("need_bytes") or 0):
            parts.append(f"download {bar(dn.get('pct'), 10)} {pct_text(dn.get('pct')).strip()} "
                         f"({int(dn.get('need_items') or 0)} files, {human_bytes(dn.get('need_bytes'))} left)")
        else:
            parts.append("download done")
    elif int(f.get("need_files") or 0) or int(f.get("need_bytes") or 0):
        parts.append(f"needs {int(f.get('need_files') or 0)} files, {human_bytes(f.get('need_bytes'))}")
    if int(f.get("pull_errors") or 0):
        parts.append(f"{int(f['pull_errors'])} pull errors")
    if f.get("error"):
        parts.append(f"error: {f['error']}")
    return ", ".join(parts)


def total_line(t: dict, label: str = "Files left to upload (all computers)") -> list:
    if not isinstance(t, dict) or not (int(t.get("items") or 0) or int(t.get("bytes") or 0)):
        return [f"{label}: none - everything is on the server"]
    return [f"{label}:",
            f"  {bar(t.get('pct'))} {pct_text(t.get('pct'))}  {int(t.get('items') or 0)} files, "
            f"{human_bytes(t.get('bytes'))} left, {human_secs(t.get('eta_s'))}"
            + (f" ({t.get('devices')} computers)" if int(t.get("devices") or 0) > 1 else "")]


def device_block(a: dict, now=None) -> list:
    name = a.get("name") or str(a.get("device") or a.get("device_id") or "?")[:7]
    dev = str(a.get("device") or a.get("device_id") or "")
    comp = f" ({a['computer']})" if a.get("computer") and str(a["computer"]).lower() != str(name).lower() else ""
    if not a.get("reported"):
        return [f"{name}{comp} [{dev[:7]}]: no report from its agent yet"]
    state = a.get("state") or "?"
    if a.get("stale"):
        head = f"{name}{comp} [{dev[:7]}]: offline (last report {ago(a.get('last_report_at'), now)})"
    else:
        head = (f"{name}{comp} [{dev[:7]}]: {state} - {a.get('detail') or ''}".rstrip(" -")
                + f"  (report {ago(a.get('last_report_at'), now)}, agent {a.get('agent_version') or '?'})")
    out = [head]
    syn = a.get("syncthing") if isinstance(a.get("syncthing"), dict) else {}
    if syn:
        sc = syn.get("server_connected")
        out.append(f"    syncthing: {'running' if syn.get('running') else 'NOT running'}"
                   + (f" {syn.get('version')}" if syn.get("version") else "")
                   + ("" if sc is None else (", connected to asus" if sc else ", NOT connected to asus")))
    if a.get("error_for_s"):
        out.append(f"    in error for {human_secs(a['error_for_s']).lstrip('~')}")
    if a.get("unreachable_since"):
        out.append(f"    can't reach asus since {clock(a['unreachable_since'])}")
    p = a.get("progress") if isinstance(a.get("progress"), dict) else None
    if p is not None and not a.get("stale"):
        out.extend(progress_lines(p))
    for f in (a.get("folders") or [])[:20]:
        if isinstance(f, dict):
            out.append(folder_progress_line(f))
    for e in (a.get("errors") or [])[:5]:
        out.append(f"    error: {e}")
    if a.get("last_offline") and isinstance(a["last_offline"], dict):
        lo = a["last_offline"]
        out.append(f"    was offline {human_secs(lo.get('s')).lstrip('~')} until {clock(lo.get('to'))}"
                   + (f"; caught up at {clock(a['caught_up_at'])}" if a.get("caught_up_at") else ""))
    return out


def render_status(s: dict) -> str:
    now = s.get("at") or time.time()
    L = []
    hub = s.get("hub") or {}
    L.append(f"Home Cloud hub {hub.get('version') or '?'}{' (TEST instance)' if hub.get('test') else ''}, "
             f"up {human_secs(hub.get('uptime_s')).lstrip('~')} - {s.get('time') or ''}")
    for m, err in (hub.get("modules_failed") or {}).items():
        L.append(f"  module {m} failed: {err}")
    syn = s.get("syncthing") or {}
    if not syn.get("enabled"):
        L.append("Syncthing on asus: not configured on this hub")
    elif syn.get("running") or syn.get("rest_ok"):
        L.append(f"Syncthing on asus: running{(' ' + syn['version']) if syn.get('version') else ''}")
    else:
        bits = []
        if syn.get("down_since"):
            bits.append(f"down since {clock(syn['down_since'])}")
        if syn.get("starts"):
            bits.append(f"{syn['starts']} start attempts")
        if syn.get("last_error"):
            bits.append(f"last error: {syn['last_error']}")
        if syn.get("foreign"):
            bits.append(f"port held by something else: {syn['foreign']}")
        L.append("Syncthing on asus: DOWN" + (" (" + "; ".join(bits) + ")" if bits else ""))
    folders = s.get("folders") or []
    if folders:
        L.append("Folders on asus:")
        for f in folders:
            line = f"  {f.get('id')} ({f.get('label') or ''}): {f.get('state') or '?'}"
            if f.get("paused"):
                line += ", PAUSED"
            if int(f.get("need_files") or 0) or int(f.get("need_bytes") or 0):
                line += f", needs {int(f.get('need_files') or 0)} files / {human_bytes(f.get('need_bytes'))}"
            line += f", shared with {max(0, int(f.get('devices') or 1) - 1)} computers"
            if int(f.get("pull_errors") or 0):
                line += f", {f['pull_errors']} pull errors"
            if f.get("error"):
                line += f", error: {f['error']}"
            L.append(line)
            for e in (f.get("errors") or [])[:5]:
                L.append(f"    {e.get('path')}: {e.get('error')}")
            if int(f.get("errors_total") or 0) > 5:
                L.append(f"    ... {int(f['errors_total']) - 5} more")
    devs = s.get("syncthing_devices") or []
    if devs:
        L.append("Syncthing connections: " + "; ".join(
            f"{d.get('name') or str(d.get('device'))[:7]} {'connected' if d.get('connected') else 'not connected'}"
            + (" (paused)" if d.get("paused") else "") for d in devs))
    agents = s.get("agents") or []
    L.append("Computers (agents):" if agents else "Computers (agents): none joined yet")
    for a in agents:
        L.extend("  " + x for x in device_block(a, now))
    if agents:
        L.extend(total_line(s.get("upload_total") or {}))
    alarms = s.get("alarms") or []
    if alarms:
        L.append("Alarms:")
        for a in alarms:
            L.append(f"  {a.get('level')} {a.get('key')}: {a.get('text')} (since {clock(a.get('since'))})")
    else:
        L.append("Alarms: none")
    apps = s.get("apps") or []
    if apps:
        L.append("Apps: " + "; ".join(
            f"{a.get('id')} {a.get('state') or '?'}" + (" (held)" if a.get("held") else "")
            + (f" port {a['port']}" if a.get("port") else "") for a in apps))
    deploys = s.get("deploys") or []
    if deploys:
        L.append("Recent deploys:")
        for d in deploys[-5:]:
            L.append(f"  {clock(d.get('at'))} {d.get('app')} {d.get('result')}"
                     + (f": {d.get('error')}" if d.get("error") else "") + f" ({d.get('id')})")
    ch = s.get("chat") or {}
    L.append(f"Chat: {int(ch.get('open_questions') or 0)} open question(s)")
    doc = s.get("doctor") or {}
    if doc:
        c = doc.get("counts") or {}
        line = (f"Doctor: {'running: ' + str(doc.get('issue')) if doc.get('running') else 'idle'}; "
                f"{c.get('auto_24h', 0)} automatic and {c.get('owner_24h', 0)} owner runs in the last 24 h")
        if doc.get("queued"):
            line += f"; {len(doc['queued'])} waiting"
        L.append(line)
    if isinstance(s.get("usage"), dict):
        L.append(usage_short(s["usage"]))
    return "\n".join(L)


# ---- Claude's plan usage (hub\usage.py keeps the reading; 2026-12-15) ----------------------------------------------

USAGE_WARN_PCT = 80
USAGE_MAIN = ("five_hour", "seven_day")


def usage_when(ts, now=None) -> str:
    """A reset time: "13:20" today, "Wed 20:00" on another day."""
    try:
        lt = time.localtime(float(ts))
    except (TypeError, ValueError, OSError, OverflowError):
        return "?"
    today = time.localtime(time.time() if now is None else float(now))[:3]
    return time.strftime("%H:%M" if lt[:3] == today else "%a %H:%M", lt)


def usage_windows(u: dict) -> list:
    """[(key, window)] in the hub's order."""
    wins = u.get("windows") if isinstance(u.get("windows"), dict) else {}
    first = [k for k in (u.get("order") or []) if k in wins]
    return [(k, wins[k]) for k in first + sorted(k for k in wins if k not in first) if isinstance(wins[k], dict)]


def usage_pct(w: dict):
    p = w.get("pct")
    return float(p) if isinstance(p, (int, float)) and not isinstance(p, bool) else None


def usage_window(key: str, w: dict, now=None, sep: str = " ") -> str:
    """"5-hour 23% used, resets 13:20" (sep ": " for the extra lines)."""
    name = str(w.get("label") or key)
    p = usage_pct(w)
    reset = w.get("resets_at")
    if p is None:
        if w.get("expired") and reset:
            return f"{name}{sep}no reading since it reset at {usage_when(reset, now)}"
        return f"{name}{sep}no percentage yet" + (f", resets {usage_when(reset, now)}" if reset else "")
    return f"{name}{sep}{p:.0f}% used" + (f", resets {usage_when(reset, now)}" if reset else "")


def render_usage(u: dict) -> str:
    now = u.get("now") or time.time()
    wins = usage_windows(u)
    probe = u.get("probe") if isinstance(u.get("probe"), dict) else {}
    L = []
    if not wins or u.get("read_at") is None:
        L.append("Claude usage: no reading yet (the hub reads it by itself; ask for one now with: "
                 "python hubtool.py usage --fresh)")
        L.extend("  " + usage_window(k, w, now, ": ") for k, w in wins)
    else:
        main = [(k, w) for k, w in wins if k in USAGE_MAIN] or wins[:1]
        L.append(f"Claude usage (read {ago(u.get('read_at'), now)} by {u.get('source') or '?'}): "
                 + "; ".join(usage_window(k, w, now) for k, w in main))
        shown = {k for k, _w in main}
        L.extend("  " + usage_window(k, w, now, ": ") for k, w in wins if k not in shown)
    for k, w in wins:
        name, p = str(w.get("label") or k), usage_pct(w)
        reset = f" (resets {usage_when(w['resets_at'], now)})" if w.get("resets_at") else ""
        if w.get("status") == "rejected" and not w.get("expired"):
            L.append(f"LIMIT REACHED: the {name} limit is used up{reset}.")
        elif p is not None and p >= USAGE_WARN_PCT:
            L.append(f"WARNING: the {name} window is at {p:.0f}% of its limit{reset}.")
    if probe.get("ok") is False and float(probe.get("at") or 0) >= float(u.get("read_at") or 0):
        L.append(f"The last check failed ({ago(probe.get('at'), now)}): {probe.get('error') or 'no reason given'}")
    if u.get("read_at") is not None and u.get("stale"):
        L.append(f"NOTE: this reading is more than an hour old (read {ago(u.get('read_at'), now)}); "
                 "get a new one with: python hubtool.py usage --fresh")
    return "\n".join(L)


def usage_short(u: dict) -> str:
    """The one line in `status`."""
    now = u.get("now") or time.time()
    parts = [f"{w.get('label') or k} {usage_pct(w):.0f}%" for k, w in usage_windows(u) if usage_pct(w) is not None]
    if not parts or u.get("read_at") is None:
        return "Claude usage: no reading yet (python hubtool.py usage --fresh)"
    return (f"Claude usage: {', '.join(parts)} used (read {ago(u.get('read_at'), now)}"
            + ("; older than an hour" if u.get("stale") else "") + "; details: python hubtool.py usage)")


# ---- commands -----------------------------------------------------------------------------------------------------

def split_opts(args: list, opts: dict) -> tuple:
    """Pull `--name value` options (opts: {name: multiple?}) out of args. Returns (positional, {name: value(s)})."""
    pos, found = [], {k: ([] if multi else None) for k, multi in opts.items()}
    i = 0
    while i < len(args):
        a = args[i]
        if a.startswith("--"):
            name, eq, val = a[2:].partition("=")
            if name not in opts:
                raise ToolError(f"unknown option --{name}")
            if not eq:
                if i + 1 >= len(args):
                    raise ToolError(f"--{name} needs a value")
                i += 1
                val = args[i]
            if opts[name]:
                found[name].append(val)
            elif found[name] is not None:
                raise ToolError(f"--{name} given twice")
            else:
                found[name] = val
        else:
            pos.append(a)
        i += 1
    return pos, found


def lines_opt(v) -> int:
    if v is None:
        return 200
    try:
        n = int(v)
    except ValueError:
        raise ToolError("--lines must be a number")
    if not 1 <= n <= LINES_MAX:
        raise ToolError(f"--lines must be 1..{LINES_MAX}")
    return n


def cmd_ping(args):
    if args:
        raise ToolError("usage: ping")
    st, body = call("GET", "/api/ping", timeout=10)
    body = need_ok(st, body, "ping")
    ver = body.get("version") if isinstance(body, dict) else "?"
    test = " (TEST instance)" if isinstance(body, dict) and body.get("test") else ""
    return f"pong - Home Cloud hub {ver}{test} is answering"


def cmd_status(args):
    if args:
        raise ToolError("usage: status")
    st, body = call("GET", "/api/tool/status", timeout=60)
    return render_status(need_ok(st, body, "status"))


def cmd_devices(args):
    if args:
        raise ToolError("usage: devices")
    st, body = call("GET", "/api/agents", timeout=30)
    body = need_ok(st, body, "devices")
    agents = body.get("agents") or []
    if not agents:
        return "No computers have joined Home Cloud yet."
    now = time.time()
    out = []
    for a in agents:
        out.extend(device_block(a, now))
    out.extend(total_line(body.get("upload_total") or {}))
    return "\n".join(out)


def cmd_logs(args):
    pos, o = split_opts(args, {"lines": False})
    n = lines_opt(o["lines"])
    if not pos:
        raise ToolError("usage: logs hub|syncthing|deploy <app>|agent <device> [--lines N]")
    which = pos[0]
    q = {"which": which, "lines": str(n)}
    if which in ("hub", "syncthing"):
        if len(pos) != 1:
            raise ToolError(f"usage: logs {which} [--lines N]")
    elif which == "deploy":
        if len(pos) != 2 or not APP_ID_RE.match(pos[1]):
            raise ToolError("usage: logs deploy <app id> [--lines N]")
        q["app"] = pos[1]
    elif which == "agent":
        if len(pos) < 2:
            raise ToolError("usage: logs agent <device> [--lines N]")
        dev = " ".join(pos[1:])
        if not DEVICE_RE.match(dev):
            raise ToolError("bad device name")
        q["device"] = dev
    else:
        raise ToolError("not allowed")
    st, body = call("GET", "/api/tool/logs?" + urllib.parse.urlencode(q), timeout=30)
    body = need_ok(st, body, "logs")
    lines = body.get("lines") or []
    head = f"--- {which}"
    if body.get("app"):
        head += f" {body['app']}"
    if body.get("device"):
        head += f" {str(body['device'])[:7]}"
    if body.get("file"):
        head += f" ({body['file']})"
    if body.get("at"):
        head += f" (diag of {clock(body['at'])})"
    head += f": last {len(lines)} lines, lines that may hold secrets removed ---"
    out = [head] + [str(x) for x in lines]
    if body.get("note"):
        out.append(str(body["note"]))
    return "\n".join(out)


def cmd_agent(args):
    if len(args) < 2:
        raise ToolError("usage: agent <device> diag|ping|rescan [folder]|restart-sync|start-sync|pause-all|resume-all")
    dev, action, rest = args[0], args[1], args[2:]
    if not DEVICE_RE.match(dev):
        raise ToolError("bad device name")
    if action not in AGENT_ACTIONS:
        raise ToolError("not allowed")
    body = {"device": dev, "action": action, "args": {}}
    if action == "rescan" and rest:
        if len(rest) != 1 or not FOLDER_ID_RE.match(rest[0]):
            raise ToolError("usage: agent <device> rescan [folder id]")
        body["args"]["folder"] = rest[0]
    elif rest:
        raise ToolError(f"usage: agent <device> {action}")
    st, res = call("POST", "/api/tool/agent", body, timeout=90)
    if st != 200:
        need_ok(st, res, f"agent {action}")
    if not isinstance(res, dict):
        raise ToolError("agent: unexpected answer from the hub")
    out = str(res.get("output") or "").rstrip()
    if res.get("pending"):
        raise ToolError(out or "no answer from the computer in time")
    if not res.get("ok"):
        raise ToolError(f"{action} on {dev} failed: {out or 'no details'}")
    return out or f"{action} on {dev}: done"


def cmd_st(args):
    if not args or args[0] not in ("restart", "rescan"):
        raise ToolError("not allowed")
    body = {"op": args[0]}
    if args[0] == "restart":
        if len(args) != 1:
            raise ToolError("usage: st restart")
    else:
        if len(args) > 2:
            raise ToolError("usage: st rescan [folder]")
        if len(args) == 2:
            if not FOLDER_ID_RE.match(args[1]):
                raise ToolError("bad folder id")
            body["folder"] = args[1]
    st, res = call("POST", "/api/tool/st", body, timeout=30)
    res = need_ok(st, res, f"st {args[0]}")
    return str(res.get("output") or "done")


APP_OPS = ("status", "hold")      # deploy / resume / rollback stay the owner's decisions (dashboard or hub.py)


def cmd_app(args):
    if len(args) != 2 or args[1] not in APP_OPS:
        if len(args) == 2:
            raise ToolError("not allowed")
        raise ToolError("usage: app <id> status|hold")
    app, op = args
    if not APP_ID_RE.match(app):
        raise ToolError("bad app id")
    q = urllib.parse.quote(app, safe="")
    if op == "status":
        st, res = call("GET", f"/api/apps/{q}", timeout=30)
        res = need_ok(st, res, f"app {app}")
        if not isinstance(res, dict):
            return str(res)
        a = res.get("app") if isinstance(res.get("app"), dict) else res
        keys = ("id", "name", "state", "reason", "mode", "held", "port", "release", "live", "workspace")
        out = [f"{k}: {a.get(k)}" for k in keys if a.get(k) not in (None, "")]
        last = a.get("last_deploy") or res.get("last_deploy")
        if isinstance(last, dict):
            out.append("last deploy: " + ", ".join(f"{k}={v}" for k, v in last.items() if k in
                                                   ("id", "result", "error", "at", "release", "tests")))
        return "\n".join(out) or json.dumps(res, ensure_ascii=False)[:2000]
    st, res = call("POST", f"/api/apps/{q}/{op}", {}, timeout=60)
    res = need_ok(st, res, f"app {app} {op}")
    msg = res.get("message") or res.get("state") or res.get("result") if isinstance(res, dict) else None
    return f"{op} {app}: {msg or 'done'}"


def _text_arg(pos: list, limit: int, what: str) -> str:
    text = " ".join(pos).strip()
    if not text:
        raise ToolError(f"usage: {what} \"<text>\"")
    if len(text) > limit:
        raise ToolError(f"{what}: at most {limit} characters")
    return text


def cmd_say(args):
    pos, o = split_opts(args, {"kind": False})
    kind = o["kind"] or "info"
    if kind not in ("info", "error", "working"):
        raise ToolError("--kind must be info, error or working")
    text = _text_arg(pos, TEXT_MAX, "say")
    st, res = call("POST", "/api/tool/say", {"text": text, "kind": kind})
    need_ok(st, res, "say")
    return "posted to the Home Cloud chat"


def cmd_ask(args):
    pos, o = split_opts(args, {"choice": True})
    text = _text_arg(pos, QUESTION_MAX, "ask")
    choices = [c.strip() for c in o["choice"] if c.strip()]
    if len(choices) > 5:
        raise ToolError("ask: at most 5 choices")
    if any(len(c) > 60 for c in choices):
        raise ToolError("ask: a choice can have at most 60 characters")
    st, res = call("POST", "/api/tool/ask", {"text": text, "choices": choices})
    need_ok(st, res, "ask")
    return ("question posted; the owner sees it in the chat and as a pop-up on every computer. "
            "Their answer starts a new run.")


def cmd_resolve(args):
    pos, _o = split_opts(args, {})
    text = _text_arg(pos, TEXT_MAX, "resolve")
    st, res = call("POST", "/api/tool/resolve", {"text": text})
    need_ok(st, res, "resolve")
    return "marked as fixed in the Home Cloud chat"


# ---- v2: the cloud drive and pausing a PC (integration 2026-12-10) ---------------------------------------------------

def owner_assistant_only(what: str) -> None:
    """Changes on a PC or in the cloud happen only when the owner asked Claude in the Home Cloud app (hub\\assistant.py
    sets HOMECLOUD_ASSISTANT_SESSION for its turns); never from the automatic doctor (HOMECLOUD_RUN_ID)."""
    # 2026-12-15 (owner: "seamless"): any Claude the owner talks to (in the app or a remote session on asus) may do
    # this; only the unattended runs may not
    if os.environ.get("HOMECLOUD_RUN_ID", "").strip():
        raise ToolError(f"{what}: not allowed for the automatic doctor (the owner asks for this in the Home Cloud app)")
    if os.environ.get("HOMECLOUD_UPGRADE", "").strip():
        raise ToolError(f"{what}: not allowed for the upgrade check")


def _folder_arg(v: str) -> str:
    f = str(v or "").strip().lower()
    if f not in CLOUD_FOLDERS:
        raise ToolError("the cloud folder must be files or apps")
    return f


def _cloud_path(v: str) -> str:
    p = str(v or "").strip().replace("\\", "/").strip("/")
    if len(p) > 1000 or any(ch in p for ch in '<>"|?*:') or any(ord(ch) < 32 for ch in p) \
            or any(seg in ("..", ".") for seg in p.split("/") if seg):
        raise ToolError("bad cloud path")
    return p


def _computer(v: str) -> str:
    v = str(v or "").strip()
    if not DEVICE_RE.match(v):
        raise ToolError("bad computer name")
    return v


def _top_name(v: str) -> str:
    n = str(v or "").strip()
    if not n or "/" in n or "\\" in n or n in (".", "..") or len(n) > 255 or any(ch in n for ch in '<>"|?*:') \
            or any(ord(ch) < 32 for ch in n):
        raise ToolError("give ONE top-level name of the folder (a folder or file directly in Files or Apps)")
    return n


def _when(ts) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(ts)))
    except (TypeError, ValueError, OSError, OverflowError):
        return "?"


def cloud_list(pos: list, pc) -> str:
    if not 1 <= len(pos) <= 2:
        raise ToolError('usage: cloud list files|apps ["<path>"] [--pc <computer>]')
    folder = _folder_arg(pos[0])
    path = _cloud_path(pos[1]) if len(pos) == 2 else ""
    q = {"folder": folder, "path": path}
    if pc:
        q["device"] = _computer(pc)
    st, res = call("GET", "/api/cloud/list?" + urllib.parse.urlencode(q), timeout=60)
    res = need_ok(st, res, "cloud list")
    entries = res.get("entries") or []
    where = f"{CLOUD_LABELS[folder]}/{path}" if path else CLOUD_LABELS[folder]
    out = [f"--- {where}: {len(entries)} entr{'y' if len(entries) == 1 else 'ies'}"
           f"{' (cut)' if res.get('truncated') else ''} ---"]
    for e in entries[:LIST_MAX]:
        kind = "folder" if e.get("type") == "dir" else human_bytes(e.get("size") or 0)
        bits = [kind]
        if e.get("obsidian_vault"):
            bits.append("Obsidian vault")
        if e.get("kept_on"):
            bits.append("kept on " + ", ".join(str(x) for x in e["kept_on"]))
        else:
            bits.append("in the cloud only")
        if pc and "kept_here" in e:
            bits.append(("on " if e.get("kept_here") else "NOT on ") + pc)
        if e.get("origin"):
            bits.append(f"last changed on {e['origin']}")
        out.append(f"{e.get('name')}  ({'; '.join(bits)})")
    if len(entries) > LIST_MAX:
        out.append(f"... and {len(entries) - LIST_MAX} more")
    return "\n".join(out)


def cloud_pcs(pos: list) -> str:
    if len(pos) > 1:
        raise ToolError("usage: cloud pcs [<computer>]")
    q = "?" + urllib.parse.urlencode({"device": _computer(pos[0])}) if pos else ""
    st, res = call("GET", "/api/cloud/keep" + q, timeout=30)
    res = need_ok(st, res, "cloud pcs")
    devs = res.get("devices") or []
    if not devs:
        return "No computers have joined Home Cloud yet."
    out = []
    for d in devs:
        out.append(f"{d.get('name')} ({str(d.get('device') or '')[:7]})")
        for f, info in sorted((d.get("folders") or {}).items()):
            if info.get("mode") == "all":
                out.append(f"  {CLOUD_LABELS.get(f, f)}: keeps everything (older helper on that PC)")
            else:
                names = info.get("names") or []
                out.append(f"  {CLOUD_LABELS.get(f, f)}: keeps {len(names)}: " + (", ".join(names[:40]) or "-")
                           + (" ..." if len(names) > 40 else ""))
        for r in (d.get("requests") or [])[-8:]:
            verb = "keep" if r.get("keep") else "free up"
            out.append(f"  request {r.get('id')}: {verb} {r.get('folder')}/{r.get('name')} -> {r.get('state')}"
                       + (f" ({str(r.get('output'))[:200]})" if r.get("output") else ""))
    return "\n".join(out)


def cloud_vaults(pos: list) -> str:
    if pos:
        raise ToolError("usage: cloud vaults")
    st, res = call("GET", "/api/cloud/vaults", timeout=30)
    res = need_ok(st, res, "cloud vaults")
    vs = res.get("vaults") or []
    if not vs:
        return "No Obsidian vaults in the cloud yet."
    return "\n".join(f"{v.get('name')}: {CLOUD_LABELS.get(v.get('folder'), v.get('folder'))}/{v.get('path')} "
                     f"(on asus: {v.get('server_path')})" for v in vs)


def cloud_deleted(pos: list) -> str:
    if not 1 <= len(pos) <= 2:
        raise ToolError('usage: cloud deleted files|apps ["<path prefix>"]')
    folder = _folder_arg(pos[0])
    q = {"folder": folder}
    if len(pos) == 2:
        q["path"] = _cloud_path(pos[1])
    st, res = call("GET", "/api/cloud/deleted?" + urllib.parse.urlencode(q), timeout=60)
    res = need_ok(st, res, "cloud deleted")
    items = res.get("items") or []
    if not items:
        return f"Nothing was deleted or replaced in {CLOUD_LABELS[folder]} in the last {res.get('days') or 30} days."
    out = [f"--- recently deleted in {CLOUD_LABELS[folder]}: {res.get('count', len(items))} "
           f"(kept {res.get('days') or 30} days; newest first) ---"]
    for it in items[:LIST_MAX]:
        what = "replaced by a newer version" if it.get("kind") == "replaced" else "deleted"
        out.append(f"{it.get('path')}  ({human_bytes(it.get('size') or 0)}, {what} {_when(it.get('deleted_at'))}, "
                   f"{it.get('days_left')} days left)  id: {it.get('id')}")
    if len(items) > LIST_MAX or res.get("truncated"):
        out.append("... more; give a path prefix to narrow it down")
    return "\n".join(out)


def cloud_keep(pos: list, keep: bool) -> str:
    verb = "keep" if keep else "free"
    if len(pos) != 3:
        raise ToolError(f'usage: cloud {verb} <computer> files|apps "<top-level name>"')
    owner_assistant_only(f"cloud {verb}")
    body = {"device": _computer(pos[0]), "folder": _folder_arg(pos[1]), "name": _top_name(pos[2]), "keep": keep}
    st, res = call("POST", "/api/cloud/keep", body, timeout=30)
    res = need_ok(st, res, f"cloud {verb}")
    return (f"{res.get('text') or 'asked'} (request {res.get('request_id')}; follow it with: "
            f"python hubtool.py cloud pcs {pos[0]})")


def cloud_restore(pos: list) -> str:
    if len(pos) < 2:
        raise ToolError("usage: cloud restore files|apps <id> [<id> ...]")
    owner_assistant_only("cloud restore")
    folder = _folder_arg(pos[0])
    ids = [str(x) for x in pos[1:]]
    if len(ids) > DELETED_ID_MAX or any(not x or len(x) > 2000 for x in ids):
        raise ToolError("bad ids (copy them from: python hubtool.py cloud deleted ...)")
    st, res = call("POST", "/api/cloud/restore", {"folder": folder, "ids": ids}, timeout=120)
    res = need_ok(st, res, "cloud restore")
    if res.get("state") == "restoring":
        return f"restoring many files in the background (job {res.get('job')}); they reappear within minutes"
    out = [f"restored {res.get('restored_count', len(res.get('restored') or []))} file(s) in {CLOUD_LABELS[folder]}"]
    for p in (res.get("restored") or [])[:50]:
        out.append(f"  {p if isinstance(p, str) else p.get('path', p)}")
    for s in (res.get("skipped") or [])[:20]:
        if isinstance(s, dict):
            out.append(f"  skipped {s.get('path')}: {s.get('why')}")
    for e in (res.get("errors") or [])[:20]:
        if isinstance(e, dict):
            out.append(f"  could not restore {e.get('path')}: {e.get('why')}")
    return "\n".join(out)


def cmd_cloud(args):
    pos, o = split_opts(args, {"pc": False})
    if not pos:
        raise ToolError("usage: cloud list|pcs|vaults|deleted|keep|free|restore ...")
    sub, rest = pos[0], pos[1:]
    if o["pc"] is not None and sub != "list":
        raise ToolError("--pc goes with cloud list only")
    if sub == "list":
        return cloud_list(rest, o["pc"])
    if sub == "pcs":
        return cloud_pcs(rest)
    if sub == "vaults":
        return cloud_vaults(rest)
    if sub == "deleted":
        return cloud_deleted(rest)
    if sub in ("keep", "free"):
        return cloud_keep(rest, sub == "keep")
    if sub == "restore":
        return cloud_restore(rest)
    raise ToolError("not allowed")


def _device_id_of(name: str) -> tuple:
    """(Syncthing device id, display name) of a joined computer, by name, computer name or id (prefix of 7+)."""
    st, res = call("GET", "/api/agents", timeout=30)
    res = need_ok(st, res, "pc")
    low = name.lower()
    for a in res.get("agents") or []:
        dev = str(a.get("device_id") or "")
        names = {str(a.get("name") or "").lower(), str(a.get("computer") or "").lower()}
        if low in names or dev.upper() == name.upper() or (len(name) >= 7 and dev.upper().startswith(name.upper())):
            return dev, str(a.get("computer") or a.get("name") or dev[:7])
    raise ToolError(f"no joined computer called {name} (see: python hubtool.py devices)")


PC_REMOTE = ("review", "ls", "read", "write", "rm", "run", "result")
PC_USAGE = ("usage: pc <computer> pause|resume\n"
            "       pc <computer> review files|apps server-wins|keep-mine\n"
            "       pc <computer> ls \"C:\\path\"\n"
            "       pc <computer> read \"C:\\path\\file\" [--bytes N]   (a binary file comes back as base64)\n"
            "       pc <computer> write \"C:\\path\\file\" --from <file on asus>   (the old file goes to the Recycle Bin)\n"
            "       pc <computer> rm \"C:\\path\"   (to the Recycle Bin, never a permanent delete)\n"
            "       pc <computer> run \"<PowerShell command>\" [--timeout S]   (S 1-600, default 60)\n"
            "       pc <computer> result <action id>   (the answer of a run that took longer than 60 s)")


def _remote_call(dev: str, shown: str, action: str, args: dict, wait_s: float = 60) -> dict:
    st, res = call("POST", "/api/tool/agent", {"device": dev, "action": action, "args": args, "wait_s": wait_s},
                   timeout=wait_s + 30)
    if st != 200:
        need_ok(st, res, f"pc {shown} {action}")
    if not isinstance(res, dict):
        raise ToolError(f"pc {action}: unexpected answer from the hub")
    if res.get("pending"):
        raise ToolError(f"{shown} has not answered yet (action {res.get('id')}). It may be off, asleep or still "
                        f"working; ask again with: python hubtool.py pc {shown} result {res.get('id')}")
    if not res.get("ok"):
        raise ToolError(f"{action} on {shown} refused or failed: {str(res.get('output') or 'no details').rstrip()}")
    return res


def cmd_pc_remote(args) -> str:
    """2026-12-14: remote access to a PC (any Claude the owner talks to; never the doctor or upgrade check)."""
    sub = args[1]
    owner_assistant_only(f"pc {sub}")
    pos, o = split_opts(args[2:], {"bytes": False, "from": False, "timeout": False})
    dev, shown = _device_id_of(_computer(args[0]))
    if sub == "review":
        if len(pos) != 2 or pos[0] not in CLOUD_FOLDERS or pos[1] not in ("server-wins", "keep-mine"):
            raise ToolError(PC_USAGE)
        res = _remote_call(dev, shown, "review", {"folder": pos[0], "choice": pos[1]})
        return f"{shown}: {str(res.get('output') or 'done').strip()}"
    if sub == "result":
        if len(pos) != 1 or not re.match(r"^a-[0-9a-f]{12}$", pos[0]):
            raise ToolError(PC_USAGE)
        st, res = call("GET", "/api/tool/agent/result?" + urllib.parse.urlencode({"id": pos[0]}), timeout=60)
        res = need_ok(st, res, "pc result")
        if res.get("pending"):
            raise ToolError(f"{pos[0]}: {res.get('output')}")
        return ("" if res.get("ok") else "FAILED: ") + str(res.get("output") or "").rstrip()
    if len(pos) != 1:
        raise ToolError(PC_USAGE)
    target = pos[0]
    if sub == "ls":
        return str(_remote_call(dev, shown, "fs-list", {"path": target}).get("output") or "").rstrip()
    if sub == "rm":
        return str(_remote_call(dev, shown, "fs-delete", {"path": target}).get("output") or "").rstrip()
    if sub == "read":
        a = {"path": target}
        if o["bytes"]:
            try:
                a["max_bytes"] = int(o["bytes"])
            except ValueError:
                raise ToolError("--bytes must be a number")
        res = _remote_call(dev, shown, "fs-read", a)
        try:
            d = json.loads(str(res.get("output") or ""))
        except ValueError:
            raise ToolError("read: the computer's answer is not readable")
        head = (f"{d.get('path')} ({d.get('size')} bytes{', first ' + str(d.get('returned')) + ' bytes only' if d.get('truncated') else ''}"
                f", {d.get('encoding')})")
        if d.get("encoding") == "base64":
            return head + "\nbinary file, base64 follows:\n" + str(d.get("content") or "")
        return head + "\n" + str(d.get("content") or "")
    if sub == "write":
        if not o["from"]:
            raise ToolError(PC_USAGE)
        src = Path(o["from"])
        if not src.is_file():
            raise ToolError(f"--from: no such file on asus: {src}")
        raw = src.read_bytes()
        try:
            a = {"path": target, "content": raw.decode("utf-8"), "encoding": "text"}
        except UnicodeDecodeError:
            a = {"path": target, "content": base64.b64encode(raw).decode("ascii"), "encoding": "base64"}
        return str(_remote_call(dev, shown, "fs-write", a).get("output") or "").rstrip()
    if sub == "run":
        t = 60
        if o["timeout"]:
            try:
                t = int(o["timeout"])
            except ValueError:
                raise ToolError("--timeout must be a number of seconds (1-600)")
        res = _remote_call(dev, shown, "run", {"command": target, "timeout_s": t}, wait_s=min(60, t + 20))
        return str(res.get("output") or "").rstrip()
    raise ToolError(PC_USAGE)


def cmd_pc(args):
    if len(args) >= 2 and args[1] in PC_REMOTE:
        return cmd_pc_remote(args)
    if len(args) != 2 or args[1] not in ("pause", "resume"):
        if len(args) == 2:
            raise ToolError("not allowed")
        raise ToolError(PC_USAGE)
    owner_assistant_only(f"pc {args[1]}")
    dev, shown = _device_id_of(_computer(args[0]))
    paused = args[1] == "pause"
    st, res = call("POST", "/api/simple/pause", {"device": dev, "paused": paused}, timeout=30)
    res = need_ok(st, res, f"pc {args[1]}")
    if paused:
        return (f"Paused uploading between {shown} and the server (the server keeps everything it already has; "
                f"{shown} keeps working on its own files). Resume with: python hubtool.py pc {args[0]} resume")
    return f"Resumed: {shown} sends and receives with the server again."


# ---- the nightly upgrade check (review 2026-12-10: it asks no chat questions; the owner asks Claude in the app) ---

IDEA_RE = re.compile(r"^p-[a-z0-9-]{1,80}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def upgrades_status() -> str:
    st, res = call("GET", "/api/upgrades", timeout=30)
    res = need_ok(st, res, "upgrades")
    out = []
    last = res.get("last_run") or {}
    if last:
        out.append(f"Last check: {_when(last.get('finished') or last.get('started'))} - {last.get('summary_line') or ''}")
    else:
        out.append("No upgrade check has run yet.")
    if res.get("running"):
        out.append(f"A check is running now ({(res['running'] or {}).get('phase') or 'working'}).")
    if res.get("next_run"):
        out.append(f"Next check: {_when(res['next_run'])}")
    w = res.get("waiting_for_ok")
    if w:
        out.append(f"Waiting for the owner's OK (every test passed): {w.get('title')} "
                   f"(until {_when(w.get('expires'))}). Answer: python hubtool.py upgrades do ready | "
                   "python hubtool.py upgrades no ready")
    props = res.get("proposals") or []
    if props:
        out.append(f"Ideas from other projects ({len(props)}; nothing is installed unless the owner says do it):")
        for p in props[:20]:
            out.append(f"  {p.get('id')}: {p.get('title')} - from {p.get('repo')} ({p.get('url')}). "
                       f"{str(p.get('plain') or '')[:300]} Risk: {p.get('risk')}.")
    else:
        out.append("No open ideas from other projects.")
    if res.get("reports"):
        out.append("Reports: " + ", ".join(res["reports"][:10]) + " (python hubtool.py upgrades report [date])")
    return "\n".join(out)


def upgrades_report(pos: list) -> str:
    if len(pos) > 1 or (pos and not DATE_RE.match(pos[0])):
        raise ToolError("usage: upgrades report [YYYY-MM-DD]")
    q = "?" + urllib.parse.urlencode({"date": pos[0]}) if pos else ""
    st, res = call("GET", "/api/upgrades/report" + q, timeout=30)
    res = need_ok(st, res, "upgrades report")
    md = str(res.get("markdown") or "")
    return md if len(md) <= 20000 else md[-20000:]


def upgrades_answer(pos: list, choice: str) -> str:
    if len(pos) != 1 or not (pos[0] == "ready" or IDEA_RE.match(pos[0])):
        raise ToolError(f"usage: upgrades {choice} ready|<idea id> (the ids are in: python hubtool.py upgrades)")
    owner_assistant_only(f"upgrades {choice}")
    st, res = call("POST", "/api/upgrades/answer", {"id": pos[0], "choice": choice}, timeout=30)
    res = need_ok(st, res, f"upgrades {choice}")
    return str(res.get("text") or "done")


def cmd_upgrades(args):
    pos, _o = split_opts(args, {})
    if not pos:
        return upgrades_status()
    sub, rest = pos[0], pos[1:]
    if sub == "report":
        return upgrades_report(rest)
    if sub in ("do", "no"):
        return upgrades_answer(rest, sub)
    raise ToolError("not allowed")


def cmd_usage(args):
    if len(set(args)) != len(args) or set(args) - {"--fresh", "--json"}:
        raise ToolError("usage: usage [--fresh] [--json]")
    fresh = "--fresh" in args
    st, body = call("GET", "/api/usage" + ("?fresh=1" if fresh else ""), timeout=150 if fresh else 30)
    u = need_ok(st, body, "usage")
    if not isinstance(u, dict):
        raise ToolError("usage: the hub gave no reading")
    if "--json" in args:
        return json.dumps({k: v for k, v in u.items() if k != "ok"}, ensure_ascii=False, indent=1)
    return render_usage(u)


COMMANDS = {"ping": cmd_ping, "status": cmd_status, "devices": cmd_devices, "logs": cmd_logs, "agent": cmd_agent,
            "st": cmd_st, "app": cmd_app, "say": cmd_say, "ask": cmd_ask, "resolve": cmd_resolve,
            "cloud": cmd_cloud, "pc": cmd_pc, "upgrades": cmd_upgrades, "usage": cmd_usage}


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    if not argv:
        print(USAGE.rstrip())
        return 1
    if argv[0] in ("help", "-h", "--help") and len(argv) == 1:
        print(USAGE.rstrip())
        return 0
    fn = COMMANDS.get(argv[0])
    if fn is None:
        print("not allowed")
        return 1
    try:
        out = fn(argv[1:])
    except ToolError as e:
        print(str(e))
        return 1
    print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
