"""hubtool.py - the Home Cloud tool used by the doctor Claude and by the remote Claude (addendum H5).

It only talks HTTP to the hub on 127.0.0.1 (port 8790; a test hub sets HOMECLOUD_HUB_PORT to one of its test ports)
and has no command that writes files, runs programs, touches tailscale, the gateway, scheduled tasks or the trading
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
"""
from __future__ import annotations

import http.client
import json
import os
import re
import socket
import sys
import time
import urllib.parse

DEFAULT_PORT = 8790
# the live hub, or a hub test instance (spec 2.2 test ranges); never a trading app or the gateway
ALLOWED_PORTS = frozenset([DEFAULT_PORT]) | frozenset(range(18800, 19000))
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
    return "\n".join(L)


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


COMMANDS = {"ping": cmd_ping, "status": cmd_status, "devices": cmd_devices, "logs": cmd_logs, "agent": cmd_agent,
            "st": cmd_st, "app": cmd_app, "say": cmd_say, "ask": cmd_ask, "resolve": cmd_resolve}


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
