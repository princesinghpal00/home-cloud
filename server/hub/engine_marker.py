"""The engine marker engine.json (spec 5.1). Only this module writes it. It is never synced.

The apps find it at %USERPROFILE%\\ServerHub\\engine.json (no environment override) and compare machine_guid with
HKLM\\SOFTWARE\\Microsoft\\Cryptography MachineGuid, and apps[<app_id>] with their own folder (realpath, normcase).

"fence_ok_at" (review 2026-12-10, money-3): time.time() of the hub's last engine-fence pass that found no claim by
another PC. Reverse Trading trades on asus only while it is at most 120 s old; only hub\\fence.py renews it
(renew_lease). Enabling or disabling the engine drops it, so it is always earned again by a fresh fence pass. asus
never runs in "claimed" mode (that key is written by `python -m app.engine claim` on a PC): write(), fix() and
set(enabled=True) remove it. Every read-modify-write takes engine.json.lock, so a CLI "hub.py engine off" and the
hub's lease renewal can never overwrite each other's change.
"""
from __future__ import annotations

import contextlib
import json
import math
import os
import time
from pathlib import Path

from . import LIVE_HOME
from .state import write_json_atomic

LIVE_PATH = LIVE_HOME / "engine.json"
SETTABLE = ("enabled", "clientid_lookup_verified", "apps", "standby_reason", "fence_ok_at")
LOCK_WAIT_S = 5.0
LOCK_STALE_S = 30.0


def valid_lease_value(v) -> bool:
    """A usable fence_ok_at: a finite int or float, not a bool."""
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))
DEFAULT_APPS = {
    "reverse-trading": r"C:\Users\princ\OneDrive\Desktop\Reverse Trading APp\Reverse Trading",
    "hankotrade": r"C:\Users\princ\OneDrive\Desktop\APPLICATIONS\Hankotrade App",
    "trading-view-copy": r"C:\Users\princ\OneDrive\Desktop\APPLICATIONS\Trading View Copy",
}


class MarkerError(Exception):
    pass


def read_guid() -> str:
    """MachineGuid from HKLM (KEY_READ | KEY_WOW64_64KEY; no admin needed)."""
    import winreg
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography", 0,
                        winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as k:
        return str(winreg.QueryValueEx(k, "MachineGuid")[0])


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def norm(p) -> str:
    return os.path.normcase(os.path.realpath(str(p)))


def _is_live(path) -> bool:
    return norm(path) == norm(LIVE_PATH)


class Marker:
    def __init__(self, path=None, guid_fn=read_guid, allow_live_write: bool = True):
        self.path = Path(path) if path else LIVE_PATH
        self.guid_fn = guid_fn
        self.allow_live_write = allow_live_write

    def read_guid(self) -> str:
        return self.guid_fn()

    def read(self):
        """The marker dict, or None when missing or garbled."""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def exists(self) -> bool:
        return self.path.exists()

    def _guard(self) -> None:
        if _is_live(self.path) and (not self.allow_live_write or os.environ.get("HUB_STAGING") == "1"):
            raise MarkerError(f"refusing to write the live marker {self.path} from a test or staging run")

    @contextlib.contextmanager
    def _locked(self):
        """engine.json.lock (O_EXCL) around a read-modify-write, across processes. A lock older than LOCK_STALE_S
        (a crashed writer) is taken over. Call _guard() first."""
        lock = self.path.with_name(self.path.name + ".lock")
        lock.parent.mkdir(parents=True, exist_ok=True)
        end = time.monotonic() + LOCK_WAIT_S
        while True:
            try:
                fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                break
            except (FileExistsError, PermissionError):
                try:
                    if time.time() - lock.stat().st_mtime > LOCK_STALE_S:
                        os.unlink(lock)
                        continue
                except OSError:
                    pass
                if time.monotonic() >= end:
                    raise MarkerError(f"{lock} is held by another process; try again") from None
                time.sleep(0.05)
        try:
            try:
                os.write(fd, str(os.getpid()).encode("ascii"))
            finally:
                os.close(fd)
            yield
        finally:
            try:
                os.unlink(lock)
            except OSError:
                pass

    def lease_age(self, now: float | None = None):
        """Seconds since the last fence_ok_at, or None when there is none (or the marker is unreadable)."""
        m = self.read()
        v = (m or {}).get("fence_ok_at")
        if not valid_lease_value(v):
            return None
        return (time.time() if now is None else now) - float(v)

    def renew_lease(self, now: float | None = None) -> bool:
        """Write fence_ok_at = now (hub\\fence.py, after a pass that found no claim). Only into our own marker that is
        enabled and not "claimed"; re-checked under the lock. True when written."""
        self._guard()
        now = time.time() if now is None else float(now)
        if not valid_lease_value(now):
            raise MarkerError("fence_ok_at must be a finite number")
        with self._locked():
            cur = self.read()
            if cur is None or str(cur.get("machine_guid", "")).lower() != self.read_guid().lower():
                return False
            if cur.get("enabled") is False or cur.get("claimed") is True:
                return False
            cur["fence_ok_at"] = now
            write_json_atomic(self.path, cur)
            return True

    def validate(self) -> tuple:
        """(ok, why): exists, parses, our GUID, has apps."""
        if not self.path.exists():
            return False, f"{self.path} is missing"
        m = self.read()
        if m is None:
            return False, f"{self.path} is not valid JSON"
        try:
            guid = self.read_guid()
        except OSError as e:
            return False, f"cannot read MachineGuid: {e}"
        if str(m.get("machine_guid", "")).lower() != guid.lower():
            return False, "machine_guid does not match this computer"
        if not isinstance(m.get("apps"), dict) or not m["apps"]:
            return False, "no apps in the marker"
        if m.get("enabled") is False:
            return True, "standby (enabled:false)"
        return True, "ok"

    def write(self, apps: dict) -> dict:
        """Create the marker, or update `apps` of our own marker. Refuses a foreign or garbled one."""
        self._guard()
        guid = self.read_guid()
        apps = {str(k): str(v) for k, v in (apps or {}).items()}
        with self._locked():
            if self.path.exists():
                cur = self.read()
                if cur is None:
                    raise MarkerError(f"{self.path} exists but is not valid JSON; use hub.py doctor --fix-marker")
                if str(cur.get("machine_guid", "")).lower() != guid.lower():
                    raise MarkerError(f"{self.path} belongs to another computer (machine_guid differs); not overwritten")
                if cur.get("apps") != apps or "claimed" in cur:
                    cur["apps"] = apps
                    cur.pop("claimed", None)            # asus never runs in claimed mode
                    write_json_atomic(self.path, cur)
                return cur
            now = _now()
            m = {"schema": 1, "enabled": True, "machine": "asus", "machine_guid": guid, "apps": apps,
                 "clientid_lookup_verified": False, "created": now, "enabled_at": now}
            write_json_atomic(self.path, m)
            return m

    def set(self, **kw) -> dict:
        self._guard()
        bad = [k for k in kw if k not in SETTABLE]
        if bad:
            raise MarkerError(f"cannot set {', '.join(bad)} in the marker")
        if "fence_ok_at" in kw and kw["fence_ok_at"] is not None and not valid_lease_value(kw["fence_ok_at"]):
            raise MarkerError("fence_ok_at must be a finite number (time.time())")
        with self._locked():
            cur = self.read()
            if cur is None:
                raise MarkerError(f"{self.path} is missing or garbled; use hub.py doctor --fix-marker")
            if str(cur.get("machine_guid", "")).lower() != self.read_guid().lower():
                raise MarkerError(f"{self.path} belongs to another computer; not changed")
            if "enabled" in kw:
                on = bool(kw["enabled"])
                if on and cur.get("enabled") is False:
                    cur["enabled_at"] = _now()
                    cur.pop("standby_reason", None)
                elif not on and cur.get("enabled") is not False:
                    cur["disabled_at"] = _now()
                if on != (cur.get("enabled") is not False):
                    cur.pop("fence_ok_at", None)        # the lease is earned again by a fresh fence pass
                if on:
                    cur.pop("claimed", None)            # asus never runs in claimed mode
                cur["enabled"] = on
            if "clientid_lookup_verified" in kw:
                cur["clientid_lookup_verified"] = bool(kw["clientid_lookup_verified"])
            if "apps" in kw:
                cur["apps"] = {str(k): str(v) for k, v in (kw["apps"] or {}).items()}
            if "standby_reason" in kw:
                if kw["standby_reason"]:
                    cur["standby_reason"] = str(kw["standby_reason"])[:300]
                else:
                    cur.pop("standby_reason", None)
            if "fence_ok_at" in kw:
                if kw["fence_ok_at"] is None:
                    cur.pop("fence_ok_at", None)
                else:
                    cur["fence_ok_at"] = float(kw["fence_ok_at"])
            write_json_atomic(self.path, cur)
            return cur

    def fix(self, apps: dict) -> dict:
        """Rewrite a missing / garbled / foreign marker (hub.py doctor --fix-marker). Keeps a backup and, when the
        old marker was ours, its enabled / clientid_lookup_verified values. Never carries "claimed" or an old
        "fence_ok_at" over (the lease is earned again by the hub's fence)."""
        self._guard()
        with self._locked():
            return self._fix(apps)

    def _fix(self, apps: dict) -> dict:
        guid = self.read_guid()
        old = self.read()
        if self.path.exists():
            backup = self.path.with_name(f"engine.json.bak-{time.strftime('%Y%m%d-%H%M%S')}")
            try:
                backup.write_bytes(self.path.read_bytes())
            except OSError:
                pass
        ours = isinstance(old, dict) and str(old.get("machine_guid", "")).lower() == guid.lower()
        now = _now()
        m = {"schema": 1, "enabled": bool(old.get("enabled", True)) if ours else True, "machine": "asus",
             "machine_guid": guid, "apps": {str(k): str(v) for k, v in (apps or {}).items()},
             "clientid_lookup_verified": bool(old.get("clientid_lookup_verified", False)) if ours else False,
             "created": (old.get("created") if ours else None) or now,
             "enabled_at": (old.get("enabled_at") if ours else None) or now}
        if ours and old.get("disabled_at"):
            m["disabled_at"] = old["disabled_at"]
        if ours and old.get("enabled") is False and old.get("standby_reason"):
            m["standby_reason"] = old["standby_reason"]
        write_json_atomic(self.path, m)
        return m


def apps_from_conf(conf: dict, test: bool) -> dict:
    """The live paths for the marker: every legacy app's "live"; built-in defaults on a live install without one."""
    apps = {k: v["live"] for k, v in (conf.get("legacy") or {}).items() if isinstance(v, dict) and v.get("live")}
    if not apps and not test:
        apps = dict(DEFAULT_APPS)
    return apps


# Module-level API (spec 9/U4: engine_marker.read_guid(), write(apps), set(**kw)).
def default_marker(path=None) -> Marker:
    return Marker(path or LIVE_PATH)


def write(apps: dict, path=None) -> dict:
    return default_marker(path).write(apps)


def set(path=None, **kw) -> dict:          # noqa: A001 - the spec names it set()
    return default_marker(path).set(**kw)


def read(path=None):
    return default_marker(path).read()
