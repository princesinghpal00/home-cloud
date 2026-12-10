"""apps.json of the launcher (spec 4.5): atomic replace, re-read immediately before the write, other entries
preserved, verified after the write. Same format as addapp.py: json indent 2 + newline, UTF-8 without BOM.

The hub only adds, changes or removes entries it manages ("managed_by": "server-hub" with its "app_id"); an entry the
owner made with addapp.py is never touched, and a managed entry may not take its name or port.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

MANAGED_BY = "server-hub"
_lock = threading.Lock()


class LauncherIOError(Exception):
    pass


def read(path) -> dict:
    """{"apps": [...]}; a missing file is an empty list; a garbled file raises (never overwritten)."""
    p = Path(path)
    try:
        raw = p.read_bytes()
    except FileNotFoundError:
        return {"apps": []}
    except OSError as e:
        raise LauncherIOError(f"cannot read {p}: {e}") from None
    try:
        data = json.loads(raw.decode("utf-8-sig")) if raw.strip() else {"apps": []}
    except (ValueError, UnicodeDecodeError) as e:
        raise LauncherIOError(f"{p} is damaged ({e}); not changing it") from None
    if not isinstance(data, dict) or not isinstance(data.get("apps", []), list):
        raise LauncherIOError(f"{p} does not hold {{\"apps\": [...]}}; not changing it")
    data.setdefault("apps", [])
    return data


def _write(path, data: dict) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.{os.getpid()}.{time.monotonic_ns()}.hubtmp")
    try:
        tmp.write_bytes((json.dumps(data, indent=2) + "\n").encode("utf-8"))
        end = time.monotonic() + 10
        while True:
            try:
                os.replace(tmp, p)
                break
            except PermissionError:
                if time.monotonic() > end:
                    raise
                time.sleep(0.1)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _is_ours(a: dict, app_id: str) -> bool:
    return isinstance(a, dict) and a.get("managed_by") == MANAGED_BY and a.get("app_id") == app_id


def get(path, app_id: str) -> dict | None:
    for a in read(path)["apps"]:
        if _is_ours(a, app_id):
            return dict(a)
    return None


def entry(app_id: str, name: str, folder, port: int, cmd: list, headers=(), enabled: bool = True) -> dict:
    return {"name": name, "folder": str(folder), "port": int(port), "cmd": list(cmd), "headers": list(headers),
            "enabled": bool(enabled), "managed_by": MANAGED_BY, "app_id": app_id}


def upsert(path, new: dict) -> bool:
    """Add or replace our entry for new["app_id"]. Returns True when the file changed."""
    app_id = new["app_id"]
    with _lock:
        data = read(path)
        for a in data["apps"]:
            if _is_ours(a, app_id) or not isinstance(a, dict):
                continue
            if str(a.get("name", "")).strip().lower() == new["name"].lower():
                raise LauncherIOError(f"apps.json already has another app named {new['name']!r}")
            if a.get("port") == new["port"]:
                raise LauncherIOError(f"apps.json already gives port {new['port']} to {a.get('name')!r}")
        out, found, changed = [], False, False
        for a in data["apps"]:
            if _is_ours(a, app_id):
                if found:
                    changed = True                  # a duplicate of ours: drop it
                    continue
                found = True
                if a != new:
                    changed = True
                out.append(dict(new))
            else:
                out.append(a)
        if not found:
            out.append(dict(new))
            changed = True
        if not changed:
            return False
        data["apps"] = out
        _write(path, data)
        if get(path, app_id) != new:
            raise LauncherIOError("apps.json did not keep the new entry (verify after write failed)")
        return True


def remove(path, app_id: str) -> bool:
    with _lock:
        data = read(path)
        out = [a for a in data["apps"] if not _is_ours(a, app_id)]
        if len(out) == len(data["apps"]):
            return False
        data["apps"] = out
        _write(path, data)
        if get(path, app_id) is not None:
            raise LauncherIOError("apps.json still lists the app after removal (verify failed)")
        return True


def set_enabled(path, app_id: str, enabled: bool) -> bool:
    cur = get(path, app_id)
    if cur is None or bool(cur.get("enabled", True)) == bool(enabled):
        return False
    cur["enabled"] = bool(enabled)
    return upsert(path, cur)
