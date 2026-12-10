"""Status files in the synced tree (spec 4.8): Cloud\\Apps\\_server\\ -> every PC with the Apps folder.

  _server\\status.json        all apps, Syncthing state, alarms
  _server\\STATUS.md          plain text, newest first
  _server\\apps\\<id>.json      one app (spec 4.8 shape)
  _server\\logs\\<id>-last.txt  gates and test output of the last deploy (<= 200 KB; never app logs or data/)

A file is written only when its content changes (every write is a Syncthing transfer to every PC).
"""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

LAST_LOG_MAX = 200 * 1024


def _content_hash(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def app_record(st: dict) -> dict:
    """The spec 4.8 record for one app from its state dict."""
    last = st.get("last_deploy") or {}
    port = st.get("port")
    if port == 8770:
        url = "http://asus/"                       # Reverse Trading is published on tailnet port 80
    elif isinstance(port, int) and not isinstance(port, bool) and port > 0:
        url = f"http://asus:{port}/"
    else:
        url = ""
    at = st.get("state_at") or st.get("updated")
    rec = {"app": st.get("id"), "name": st.get("name") or st.get("id"), "state": st.get("state") or "waiting",
           "reason": st.get("reason") or "", "release": st.get("release") or "",
           "at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(at)) if at else "",
           "url": url,
           "last_deploy": {"result": last.get("result", ""), "changed": len(last.get("changed") or []),
                           "tests": last.get("tests", ""),
                           "log": f"_server/logs/{st.get('id')}-last.txt" if last else ""} if last else {}}
    return rec


class StatusOut:
    def __init__(self, ctx):
        self.ctx = ctx
        self._last: dict = {}

    @property
    def root(self) -> Path:
        return Path(self.ctx.paths.server_dir)

    def _write_json(self, path: Path, obj, key: str) -> bool:
        h = _content_hash(obj)
        if self._last.get(key) == h and path.is_file():
            return False
        cur = self.ctx.state.read_json(path)
        if isinstance(cur, dict):
            c2 = dict(cur)
            c2.pop("updated", None)
            if _content_hash(c2) == h:
                self._last[key] = h
                return False
        out = dict(obj) if isinstance(obj, dict) else obj
        if isinstance(out, dict):
            out["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
        self.ctx.state.write_json_atomic(path, out)
        self._last[key] = h
        return True

    def write_app(self, st: dict) -> bool:
        rec = app_record(st)
        return self._write_json(self.root / "apps" / f"{st['id']}.json", rec, "app:" + st["id"])

    def remove_app(self, app_id: str) -> None:
        p = self.root / "apps" / f"{app_id}.json"
        try:
            p.unlink()
        except OSError:
            pass
        self._last.pop("app:" + app_id, None)

    def write_last_log(self, app_id: str, text: str) -> None:
        data = text.encode("utf-8", "replace")
        if len(data) > LAST_LOG_MAX:
            data = b"...(start cut)...\n" + data[-(LAST_LOG_MAX - 32):]
        self.ctx.state.write_bytes_atomic(self.root / "logs" / f"{app_id}-last.txt", data)

    def write_all(self, apps: list, deploys: list) -> dict:
        """apps: state dicts; deploys: recent deploy records (oldest first). Returns what was written."""
        ctx = self.ctx
        wrote = {"apps": 0, "status": False, "md": False}
        for st in apps:
            if st.get("id") and self.write_app(st):
                wrote["apps"] += 1
        try:
            stp = ctx.stproc.status() if ctx.stproc is not None else {}
        except Exception:
            stp = {}
        alarms = [{"key": a["key"], "level": a["level"], "text": a["text"]} for a in ctx.alarms.list()]
        status = {"apps": [app_record(s) for s in apps if s.get("id")],
                  "syncthing": {"running": bool(stp.get("running")), "version": stp.get("version") or ""},
                  "alarms": alarms}
        wrote["status"] = self._write_json(self.root / "status.json", status, "status")
        md = self.render_md(apps, deploys, alarms, bool(stp.get("running")))
        p = self.root / "STATUS.md"
        h = hashlib.sha256(md.encode("utf-8")).hexdigest()
        if self._last.get("md") != h or not p.is_file():
            try:
                cur = p.read_bytes().decode("utf-8", "replace")
            except OSError:
                cur = None
            if cur != md:
                ctx.state.write_text_atomic(p, md)
                wrote["md"] = True
            self._last["md"] = h
        return wrote

    @staticmethod
    def render_md(apps: list, deploys: list, alarms: list, st_running: bool) -> str:
        lines = ["# Home Cloud - server status", "",
                 "Written by the server (asus). Do not edit; it is replaced automatically.", ""]
        if alarms:
            lines.append("## Problems")
            for a in alarms:
                lines.append(f"- [{a['level'].upper()}] {a['text']}")
            lines.append("")
        lines.append(f"Sync (Syncthing) on asus: {'running' if st_running else 'NOT running'}")
        lines.append("")
        lines.append("## Apps")
        for s in sorted(apps, key=lambda x: str(x.get("name") or x.get("id")).lower()):
            r = app_record(s)
            extra = f" - {r['reason']}" if r["reason"] else ""
            url = f" {r['url']}" if r["url"] else ""
            lines.append(f"- {r['name']}: {r['state']}{extra}{url}")
        lines.append("")
        lines.append("## Recent deploys (newest first)")
        for d in list(reversed(deploys))[:30]:
            at = time.strftime("%Y-%m-%d %H:%M", time.localtime(d.get("at") or 0))
            err = f" - {d['error']}" if d.get("error") else ""
            lines.append(f"- {at} {d.get('app')}: {d.get('result')} ({d.get('trigger')}, "
                         f"{len(d.get('changed') or [])} changed){err}")
        lines.append("")
        return "\n".join(lines)
