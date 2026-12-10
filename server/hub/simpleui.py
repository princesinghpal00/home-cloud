"""The simple Home Cloud app (the owner, 2026-12-10): browser-style tabs, a fixed first tab with the apps that can be
launched (only Reverse Trading for now, one Launch button), a numbered list of issues that need the owner, a pause
button for the PC that is uploading, a Claude chat and a Settings tab for the trading apps' API keys.

Routes (all work through the gateway, so every PC on the tailnet can use them):
  GET  /app/                    the app's page (web/simple/index.html; the desktop app opens this)
  GET  /api/simple/version      {"version"}: changes when a file under web/simple changes (the page swaps CSS at once
                                and new page code only while the window is hidden - never a visible reload)
  GET  /api/simple/home         {"apps", "needs", "uploads", "server"}
  POST /api/simple/pause        {"device": <Syncthing device id>, "paused": true|false}: pauses / resumes everything
                                between that PC and the server (the server keeps what it already has)
  GET  /api/simple/settings     the trading apps' settings that the owner may change (tokens are never sent back,
                                only whether one is saved)
  POST /api/simple/settings     {"app": "reverse-trading", "live_token"?, "live_account"?, "practice_token"?,
                                "practice_account"?, "clear_live_token"?, "clear_practice_token"?}
  GET  /api/simple/accounts     ?app=reverse-trading&env=live|practice: the OANDA accounts for the saved token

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
        for d in ov.get("devices") or []:
            if not isinstance(d, dict) or d.get("is_server"):
                continue
            dev = str(d.get("device_id") or "")
            if not DEVICE_RE.match(dev):
                continue
            p = d.get("progress") or {}
            paused = self._device_paused(dev)
            left = int(p.get("upload_bytes") or 0)
            if not left and not paused:
                continue
            uploads.append({"device": dev, "name": str(d.get("computer") or d.get("name") or "a PC"),
                            "online": bool(d.get("online")), "paused": paused,
                            "bytes_left": left, "items_left": int(p.get("upload_items") or 0),
                            "pct": p.get("upload_pct"), "rate_bps": p.get("upload_rate_bps") or 0,
                            "eta_s": p.get("upload_eta_s")})
        return {"ok": True, "apps": [{k: a[k] for k in ("id", "title", "text")} for a in APPS], "needs": needs,
                "uploads": uploads, "server": str(ov.get("name") or "asus"), "version": self.version()}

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
        for a in (r.get("accounts") or []):
            if isinstance(a, dict) and ACCOUNT_RE.match(str(a.get("id") or "")):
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


def stop(ctx):
    pass
