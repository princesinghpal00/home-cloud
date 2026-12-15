"""The simple Home Cloud app (the owner, 2026-12-10): browser-style tabs, a fixed first tab with the apps that can be
launched (only Reverse Trading for now, one Launch button), a numbered list of issues that need the owner, a pause
button for the PC that is uploading, a Claude chat and a Settings tab for the trading apps' API keys.

Routes (all work through the gateway, so every PC on the tailnet can use them):
  GET  /app/                    the app's page (web/simple/index.html; the desktop app opens this)
  GET  /api/simple/version      {"version"}: changes when a file under web/simple changes (the page swaps CSS at once
                                and new page code only while the window is hidden - never a visible reload)
  GET  /api/simple/home         {"apps", "needs", "uploads", "sync", "server"} (sync: the top bar's sync icon,
                                {"state": synced|syncing|paused|error, "text", "pcs": [{"name","state","text"}]})
  POST /api/simple/pause        {"device": <Syncthing device id>, "paused": true|false}: pauses / resumes everything
                                between that PC and the server (the server keeps what it already has)
  GET  /api/simple/settings     the trading apps' settings that the owner may change (tokens are never sent back,
                                only whether one is saved)
  POST /api/simple/settings     {"app": "reverse-trading", "live_token"?, "live_account"?, "practice_token"?,
                                "practice_account"?, "clear_live_token"?, "clear_practice_token"?}
  GET  /api/simple/accounts     ?app=reverse-trading&env=live|practice: the OANDA accounts for the saved token
  POST /api/agent/rtbook        a joined PC's agent (action "send-rt-book") sends its Reverse Trading book; it is only
                                STORED in state\\rt-book\\<device>\\<stamp>\\ (store_rt_book), never applied

Reverse Trading's own /api/settings applies a change at once (no restart). Nothing here places, closes or changes a
trade.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import threading
import time
import urllib.parse

from .web import File, HttpError, json_body

APPS = (
    {"id": "reverse-trading", "title": "Reverse Trading", "port": 8770, "public_path": "/",
     "text": "Your live trading app: open positions, charts and orders."},
)
RT_PORT = 8770
DEVICE_RE = re.compile(r"^[A-Z0-9]{7}(-[A-Z0-9]{7}){7}$")
ACCOUNT_RE = re.compile(r"^[A-Za-z0-9._-]{0,64}$")


def _plural(n: int, one: str, many: str) -> str:
    return f"{n:,} {one if n == 1 else many}"


def sync_line(d: dict, paused: bool) -> dict:
    """One PC's line for the sync indicator (the owner, 2026-12-14): {"name", "state", "text"}; state is
    synced | syncing | paused | error | off (a PC that is off is normal, not an error)."""
    name = str(d.get("name") or d.get("computer") or "a PC")
    p = d.get("progress") or {}
    up, down = int(p.get("upload_items") or 0), int(p.get("download_items") or 0)
    if not d.get("online"):
        return {"name": name, "state": "off", "text": "off or not connected"}
    if paused:
        return {"name": name, "state": "paused", "text": "paused"}
    if d.get("state") == "error":
        return {"name": name, "state": "error", "text": str(d.get("detail") or "has a sync error")[:200]}
    if up or down or d.get("state") == "syncing":
        parts = []
        if up:
            parts.append(_plural(up, "file", "files") + " to upload")
        if down:
            parts.append(_plural(down, "file", "files") + " to download")
        return {"name": name, "state": "syncing", "text": ", ".join(parts) or "checking for changes"}
    return {"name": name, "state": "synced", "text": "up to date"}


def sync_summary(pcs: list, server_error: bool = False) -> dict:
    """The app's sync icon: {"state", "text", "pcs"}; error > syncing > paused > synced."""
    states = {p["state"] for p in pcs}
    if server_error or "error" in states:
        state, text = "error", "Sync problem"
    elif "syncing" in states:
        state, text = "syncing", "Syncing"
    elif "paused" in states:
        state, text = "paused", "Sync paused"
    else:
        state, text = "synced", "All synced"
    return {"state": state, "text": text, "server_error": bool(server_error), "pcs": pcs}


class SimpleUI:
    def __init__(self, ctx):
        self.ctx = ctx
        self._ver = ("", 0.0)
        self._lock = threading.Lock()

    # -- page version (for the page's own live update) --
    def version(self) -> str:
        now = time.monotonic()
        with self._lock:
            if now - self._ver[1] < 1.0 and self._ver[0]:
                return self._ver[0]
        root = self.ctx.paths.web / "simple"
        h = hashlib.sha256()
        try:
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames.sort()
                for fn in sorted(filenames):
                    p = os.path.join(dirpath, fn)
                    try:
                        st = os.stat(p)
                    except OSError:
                        continue
                    h.update(f"{os.path.relpath(p, root)}|{st.st_size}|{st.st_mtime_ns}\n".encode("utf-8"))
        except OSError:
            pass
        v = h.hexdigest()[:16]
        with self._lock:
            self._ver = (v, now)
        return v

    # -- home --
    def _overview(self) -> dict:
        views = getattr(self.ctx, "views", None)
        if views is None:
            return {}
        try:
            return views.overview() or {}
        except Exception as e:                      # never break the page because one part failed
            self.ctx.log.warning("simple ui: overview failed: %s", e)
            return {}

    def _device_paused(self, dev_id: str) -> bool:
        try:
            d = self.ctx.st.get(f"/rest/config/devices/{urllib.parse.quote(dev_id, safe='')}", timeout=5) or {}
            return bool(d.get("paused"))
        except Exception:
            return False

    def home(self) -> dict:
        ov = self._overview()
        needs = []
        for c in ov.get("needs_you") or []:
            if not isinstance(c, dict):
                continue
            acts = []
            for a in c.get("actions") or []:
                if isinstance(a, dict) and isinstance(a.get("url"), str) and a["url"].startswith("/api/"):
                    acts.append({"label": str(a.get("label") or "OK"), "url": a["url"], "body": a.get("body") or {},
                                 "style": a.get("style") or "", "confirm": a.get("confirm") or ""})
            needs.append({"key": str(c.get("key") or c.get("title") or len(needs)), "title": str(c.get("title") or ""),
                          "text": str(c.get("text") or ""), "level": c.get("level") or "amber", "actions": acts})
        uploads = []
        pcs = []
        server_error = False
        for d in ov.get("devices") or []:
            if not isinstance(d, dict):
                continue
            if d.get("is_server"):
                server_error = server_error or d.get("state") == "error"
                continue
            dev = str(d.get("device_id") or "")
            if not DEVICE_RE.match(dev):
                continue
            p = d.get("progress") or {}
            paused = self._device_paused(dev)
            pcs.append(sync_line(d, paused))
            left = int(p.get("upload_bytes") or 0)
            if not left and not paused:
                continue
            uploads.append({"device": dev, "name": str(d.get("computer") or d.get("name") or "a PC"),
                            "online": bool(d.get("online")), "paused": paused,
                            "bytes_left": left, "items_left": int(p.get("upload_items") or 0),
                            "pct": p.get("upload_pct"), "rate_bps": p.get("upload_rate_bps") or 0,
                            "eta_s": p.get("upload_eta_s")})
        return {"ok": True, "apps": [{k: a[k] for k in ("id", "title", "text")} for a in APPS], "needs": needs,
                "uploads": uploads, "sync": sync_summary(pcs, server_error),
                "server": str(ov.get("name") or "asus"), "version": self.version()}

    def pause(self, body: dict) -> dict:
        dev = str(body.get("device") or "")
        paused = body.get("paused")
        if not DEVICE_RE.match(dev) or not isinstance(paused, bool):
            raise HttpError(400, "give device (a Syncthing device id) and paused (true or false)")
        known = {str(d.get("device_id")) for d in (self._overview().get("devices") or [])
                 if isinstance(d, dict) and not d.get("is_server")}
        if dev not in known:
            raise HttpError(404, "that PC is not part of Home Cloud")
        self.ctx.st.patch(f"/rest/config/devices/{urllib.parse.quote(dev, safe='')}", {"paused": paused})
        self.ctx.log.info("simple ui: the owner %s syncing with %s", "paused" if paused else "resumed", dev[:7])
        return {"ok": True, "device": dev, "paused": self._device_paused(dev)}

    # -- Reverse Trading settings (its own API on 127.0.0.1; tokens go in, never out) --
    def _rt(self, method: str, path: str, body: dict | None = None, timeout: float = 25.0):
        port = int(self.ctx.conf.get_path("simpleui.rt_port", RT_PORT) or RT_PORT)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        try:
            headers = {"Host": f"127.0.0.1:{port}", "Accept": "application/json"}
            data = None
            if method == "POST":
                data = json.dumps(body or {}).encode("utf-8")
                headers.update({"X-RT": "1", "Content-Type": "application/json", "Content-Length": str(len(data))})
            conn.request(method, path, body=data, headers=headers)
            r = conn.getresponse()
            raw = r.read()
            try:
                obj = json.loads(raw.decode("utf-8") or "{}")
            except ValueError:
                obj = {}
            if r.status >= 400:
                msg = obj.get("error") if isinstance(obj, dict) else None
                raise HttpError(502 if r.status >= 500 else 400, str(msg or f"Reverse Trading answered HTTP {r.status}"))
            return obj
        except (OSError, http.client.HTTPException) as e:
            raise HttpError(503, f"Reverse Trading is not answering right now ({e.__class__.__name__})")
        finally:
            conn.close()

    def settings(self) -> dict:
        try:
            s = self._rt("GET", "/api/settings", timeout=10)
            err = ""
        except HttpError as e:
            s, err = {}, e.message
        rt = {"id": "reverse-trading", "title": "Reverse Trading", "error": err,
              "live_token_set": bool(s.get("live_token_set")), "live_account": str(s.get("live_account") or ""),
              "practice_token_set": bool(s.get("practice_token_set")),
              "practice_account": str(s.get("practice_account") or ""),
              "data_source": str(s.get("data_source") or ""), "simulated": bool(s.get("simulated")),
              "feed_error": str(s.get("feed_error") or "")}
        return {"ok": True, "apps": [rt]}

    def save_settings(self, body: dict) -> dict:
        if body.get("app") != "reverse-trading":
            raise HttpError(400, "unknown app")
        out = {}
        for env in ("live", "practice"):
            tok = body.get(f"{env}_token")
            if tok is not None:
                if not isinstance(tok, str) or len(tok) > 400 or any(ch.isspace() for ch in tok.strip()):
                    raise HttpError(400, f"the {env} token does not look right")
                if tok.strip():
                    out[f"{env}_token"] = tok.strip()
            if f"{env}_account" in body:
                acc = str(body.get(f"{env}_account") or "").strip()
                if not ACCOUNT_RE.match(acc):
                    raise HttpError(400, f"the {env} account does not look right")
                out[f"{env}_account"] = acc
            if body.get(f"clear_{env}_token") is True:
                out[f"clear_{env}_token"] = True
        if not out:
            raise HttpError(400, "nothing to save")
        self._rt("POST", "/api/settings", out)
        self.ctx.log.info("simple ui: the owner saved Reverse Trading settings (%s)",
                          ", ".join(sorted(k for k in out if not k.endswith("_token") or k.startswith("clear_")))
                          + (" + token" if any(k.endswith("_token") and not k.startswith("clear_") for k in out) else ""))
        return self.settings()

    def accounts(self, query: dict) -> dict:
        if query.get("app") != "reverse-trading":
            raise HttpError(400, "unknown app")
        env = query.get("env")
        if env not in ("live", "practice"):
            raise HttpError(400, "env must be live or practice")
        r = self._rt("GET", f"/api/oanda/accounts?env={env}", timeout=30)
        accs = []
        for a in (r.get("accounts") or []) if isinstance(r, dict) else []:
            # integration 2026-12-10: an entry without an id made this route fail (KeyError -> 404); skip it
            if isinstance(a, dict) and a.get("id") and ACCOUNT_RE.match(str(a.get("id"))):
                accs.append({"id": str(a["id"]), "alias": str(a.get("alias") or "")[:80],
                             "currency": str(a.get("currency") or "")[:8]})
        return {"ok": True, "accounts": accs}


def start(ctx):
    s = SimpleUI(ctx)
    ctx.simpleui = s
    web = ctx.web

    @web.route("GET", "/app/")
    def page(req):
        p = ctx.paths.web / "simple" / "index.html"
        if not p.is_file():
            raise HttpError(404, "the app page is missing")
        return 200, File(p, "text/html; charset=utf-8", headers={"Cache-Control": "no-cache"})

    @web.route("GET", "/api/simple/version")
    def version(req):
        return 200, {"ok": True, "version": s.version()}

    @web.route("GET", "/api/simple/home")
    def home(req):
        return 200, s.home()

    @web.route("POST", "/api/simple/pause", max_body=4096)
    def pause(req):
        return 200, s.pause(json_body(req))

    @web.route("GET", "/api/simple/settings")
    def settings(req):
        return 200, s.settings()

    @web.route("POST", "/api/simple/settings", max_body=8192)
    def save(req):
        return 200, s.save_settings(json_body(req))

    @web.route("GET", "/api/simple/accounts")
    def accounts(req):
        q = {k: (v if isinstance(v, str) else (v[0] if v else "")) for k, v in (req.get("query") or {}).items()}
        return 200, s.accounts(q)

    # 2026-12-10: a joined PC's agent (1.0.2, action "send-rt-book") uploads its Reverse Trading book here. Stored
    # only (state\rt-book\<device>\<stamp>\), never applied: moving it into the live app is a separate, owner-approved step.
    @web.route("POST", "/api/agent/rtbook", max_body=5 * 1024 * 1024)
    def rtbook(req):
        return 200, store_rt_book(ctx, json_body(req))


RT_DEV_RE = re.compile(r"^[A-Z0-9]{7}(-[A-Z0-9]{7}){7}$")
RT_FILE_RE = re.compile(r"^[A-Za-z0-9._ \-]{1,80}(/[A-Za-z0-9._ \-]{1,80}){0,2}$")
RT_SECRET_RE = re.compile(r"(?i)(^|/)config\.json$|token|secret|password|passwd|apikey|api-key|api_key|credential|"
                          r"\.log$|\.env$|\.pem$|\.key$|\.pfx$")
RT_RESERVED_RE = re.compile(r"(?i)^(con|prn|aux|nul|com[0-9]|lpt[0-9])(\.|$)")
RT_MAX_FILES = 400


def _rt_name_ok(rel: str) -> bool:
    """A relative name the book may hold: 1-3 plain segments, no '..', no Windows device names, nothing that
    looks like a secret (config.json, tokens, keys, passwords, logs)."""
    if not RT_FILE_RE.match(rel) or RT_SECRET_RE.search(rel):
        return False
    for seg in rel.split("/"):
        if seg in (".", "..") or ".." in seg or seg.endswith((".", " ")) or seg.startswith(" ") \
                or RT_RESERVED_RE.match(seg):
            return False
    return True


def store_rt_book(ctx, body: dict) -> dict:
    """POST /api/agent/rtbook (agent 1.0.2+, action "send-rt-book"): a joined PC sends its Reverse Trading book
    ({"device_id", "files": {rel: base64}, "folder", "found", "running", "agent_version", "account_json_time"}).
    STORED ONLY, in state\\rt-book\\<device 7>\\<stamp>\\ - never applied to the live app (that is a separate,
    owner-approved step). Every name and every file is checked BEFORE anything is written, so a refused book leaves
    nothing behind. 403 unknown device; 400 bad or secret-looking name, bad base64, nothing to store."""
    import base64
    import binascii
    dev = str(body.get("device_id") or "").strip().upper()
    ag = getattr(ctx, "agents", None)
    if ag is None or not RT_DEV_RE.match(dev) or dev not in ag.devices():
        raise HttpError(403, "unknown device")
    files = body.get("files")
    if not isinstance(files, dict) or not files or len(files) > RT_MAX_FILES:
        raise HttpError(400, "files missing")
    clean, seen = [], set()
    for rel, b64 in files.items():
        rel = str(rel).replace("\\", "/")
        if not _rt_name_ok(rel):
            raise HttpError(400, f"file name not allowed: {rel[:80]}")
        if rel.lower() in seen:
            raise HttpError(400, f"file name given twice: {rel[:80]}")
        seen.add(rel.lower())
        if not isinstance(b64, str):
            raise HttpError(400, f"file {rel[:80]} is not base64 text")
        try:
            data = base64.b64decode(b64, validate=True)
        except (binascii.Error, ValueError):
            raise HttpError(400, f"file {rel[:80]} is not valid base64") from None
        clean.append((rel, data))
    base = os.path.join(str(ctx.paths.state), "rt-book", dev[:7])
    stamp = time.strftime("%Y%m%d-%H%M%S")
    root, k = os.path.join(base, stamp), 1
    while os.path.exists(root):                     # two books in the same second never mix
        k += 1
        root = os.path.join(base, f"{stamp}-{k}")
    os.makedirs(root)
    for rel, data in clean:
        dst = os.path.join(root, *rel.split("/"))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(dst, "xb") as f:                  # never overwrite
            f.write(data)
    meta = {k2: body.get(k2) for k2 in ("folder", "running", "found", "agent_version", "account_json_time")
            if k2 in body}
    with open(os.path.join(root, "_from.json"), "w", encoding="utf-8") as f:
        f.write(json.dumps(dict(meta, device_id=dev, files=len(clean), at=time.time()), indent=1))
    ctx.log.info("simple ui: stored a Reverse Trading book from %s (%d files) in %s; not applied", dev[:7],
                 len(clean), root)
    return {"ok": True, "stored": len(clean), "dir": root}


def stop(ctx):
    pass
