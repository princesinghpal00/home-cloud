"""Engine and app health watcher (spec 7 "Alarms", 9/U4 "apphealth"). Read-only: GET /api/status only.

Every apphealth.interval_s (30 s): GET 127.0.0.1:<port>/api/status (Host 127.0.0.1:<port>) for each app in
hub.json apphealth.apps. Alarms: engine-<id> (red) when status.engine.is_engine is false; unsure-<id> (red) when
status.engine.unsure > 0; app-down-<id> (amber) after down_alarm_s without an answer. Also: engine-marker (red) when
engine.json is missing/garbled/foreign; disk-low (red) when the Cloud drive has less than disk_low_gb free.
A status without an "engine" block is an app that is not guarded yet: no engine alarm.
"""
from __future__ import annotations

import http.client
import json
import logging
import shutil
import time

_log = logging.getLogger("hub.apphealth")
MAX_STATUS = 4 * 1024 * 1024


def fetch_status(port: int, timeout: float = 8.0) -> tuple:
    """(http_status, parsed json or None, error text)."""
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        c.request("GET", "/api/status", headers={"Host": f"127.0.0.1:{port}", "Accept": "application/json"})
        r = c.getresponse()
        raw = r.read(MAX_STATUS + 1)
        if len(raw) > MAX_STATUS:
            return r.status, None, "status too large"
        try:
            return r.status, json.loads(raw.decode("utf-8")), ""
        except (ValueError, UnicodeDecodeError):
            return r.status, None, "status is not JSON"
    except (OSError, http.client.HTTPException) as e:
        return 0, None, f"{type(e).__name__}: {e}"
    finally:
        c.close()


class AppHealth:
    def __init__(self, ctx, fetch=fetch_status, disk_usage=shutil.disk_usage):
        self.ctx = ctx
        self.fetch = fetch
        self.disk_usage = disk_usage
        self.apps: dict = {}
        self.marker = {"ok": None, "why": "", "checked_at": None}
        self.disk = {"free_gb": None, "checked_at": None}

    def _names(self) -> dict:
        names = {}
        for k, v in (self.ctx.conf.get("legacy") or {}).items():
            if isinstance(v, dict) and v.get("name"):
                names[k] = v["name"]
        return names

    def check_app(self, app_id: str, port: int) -> dict:
        now = time.time()
        name = self._names().get(app_id, app_id)
        prev = self.apps.get(app_id) or {}
        code, data, err = self.fetch(port)
        rec = {"port": port, "ok": code == 200 and isinstance(data, dict), "http": code, "checked_at": now,
               "error": err, "engine": None, "down_since": None}
        alarms = self.ctx.alarms
        if rec["ok"]:
            eng = data.get("engine") if isinstance(data.get("engine"), dict) else None
            rec["engine"] = eng
            if eng is not None:
                if eng.get("is_engine") is False:
                    alarms.raise_(f"engine-{app_id}", "red",
                                  f"{name} on asus is not the trading engine ({eng.get('mode', '?')}: "
                                  f"{str(eng.get('why') or '')[:150]}). It sends no orders.")
                else:
                    alarms.clear(f"engine-{app_id}")
                unsure = int(eng.get("unsure") or 0)
                if unsure > 0:
                    alarms.raise_(f"unsure-{app_id}", "red",
                                  f"{name}: {unsure} order(s) may have reached the broker; check them on the page.")
                else:
                    alarms.clear(f"unsure-{app_id}")
            else:
                alarms.clear(f"engine-{app_id}")
                alarms.clear(f"unsure-{app_id}")
            alarms.clear(f"app-down-{app_id}")
        else:
            rec["down_since"] = prev.get("down_since") or now
            limit = float(self.ctx.conf["apphealth"].get("down_alarm_s", 600))
            if now - rec["down_since"] >= limit:
                alarms.raise_(f"app-down-{app_id}", "amber",
                              f"{name} has not answered on port {port} for {int((now - rec['down_since']) // 60)} "
                              "minutes.")
        self.apps[app_id] = rec
        return rec

    def check_marker(self) -> None:
        ok, why = self.ctx.marker.validate()
        self.marker = {"ok": ok, "why": why, "checked_at": time.time()}
        if ok:
            self.ctx.alarms.clear("engine-marker")
        else:
            self.ctx.alarms.raise_("engine-marker", "red",
                                   f"The engine marker is not valid ({why}); no app on asus can trade. "
                                   "Fix: hub.py doctor --fix-marker")

    def check_disk(self) -> None:
        root = self.ctx.paths.cloud_root
        probe = root if root.exists() else root.anchor or self.ctx.paths.home
        try:
            free = self.disk_usage(str(probe)).free / 1024 ** 3
        except OSError:
            return
        self.disk = {"free_gb": round(free, 1), "checked_at": time.time()}
        limit = float(self.ctx.conf["apphealth"].get("disk_low_gb", 3))
        if free < limit:
            self.ctx.alarms.raise_("disk-low", "red", f"Only {free:.1f} GB free on the server disk; deploys pause "
                                                      f"below {limit:g} GB.")
        else:
            self.ctx.alarms.clear("disk-low")

    def check_now(self) -> dict:
        for app_id, port in (self.ctx.conf["apphealth"].get("apps") or {}).items():
            try:
                self.check_app(app_id, int(port))
            except Exception:
                _log.exception("health check of %s failed", app_id)
        if self.ctx.conf["apphealth"].get("apps") or not self.ctx.test:
            self.check_marker()
        self.check_disk()
        return self.status()

    def status(self) -> dict:
        return {"apps": {k: dict(v) for k, v in self.apps.items()}, "marker": dict(self.marker),
                "disk": dict(self.disk)}

    def run_loop(self) -> None:
        self.ctx.every("app-health", float(self.ctx.conf["apphealth"]["interval_s"]), self.check_now,
                       first_delay_s=2)
