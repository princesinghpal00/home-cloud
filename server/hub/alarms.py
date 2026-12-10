"""Alarms (spec 7, addendum H7): raise_(key, level, text) / clear(key) / list().

Kept in memory and mirrored to state\\alarms.json, so they survive a hub restart. Whoever raises an alarm clears it.
"""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

from . import state

LEVELS = ("red", "amber")
_log = logging.getLogger("hub.alarms")


class Alarms:
    def __init__(self, file=None, load: bool = True):
        self.file = Path(file) if file else None
        self._lock = threading.RLock()
        self._items: dict = {}
        self._subs: list = []
        if load and self.file is not None:
            data = state.read_json(self.file, default=None)
            if isinstance(data, dict):
                for a in data.get("alarms") or []:
                    if isinstance(a, dict) and a.get("key") and a.get("level") in LEVELS:
                        self._items[str(a["key"])] = {"key": str(a["key"]), "level": a["level"],
                                                      "text": str(a.get("text", "")),
                                                      "since": float(a.get("since") or time.time())}

    def subscribe(self, fn) -> None:
        """fn(event, alarm), event = "raised" | "changed" | "cleared"."""
        with self._lock:
            self._subs.append(fn)

    def _notify(self, event: str, alarm: dict) -> None:
        for fn in list(self._subs):
            try:
                fn(event, dict(alarm))
            except Exception:
                _log.exception("alarm subscriber failed")

    def _save(self) -> None:
        if self.file is None:
            return
        try:
            state.write_json_atomic(self.file, {"alarms": self.list(), "at": time.time()})
        except OSError as e:
            _log.warning("could not write %s: %s", self.file, e)

    def raise_(self, key: str, level: str, text: str) -> dict:
        if level not in LEVELS:
            raise ValueError(f"alarm level must be red or amber, not {level!r}")
        key, text = str(key), str(text)[:1000]
        with self._lock:
            cur = self._items.get(key)
            if cur and cur["level"] == level and cur["text"] == text:
                return dict(cur)
            event = "changed" if cur else "raised"
            a = {"key": key, "level": level, "text": text, "since": cur["since"] if cur else time.time()}
            self._items[key] = a
            self._save()
        (_log.warning if level == "red" else _log.info)("alarm %s %s [%s]: %s", event, key, level, text)
        self._notify(event, a)
        return dict(a)

    def clear(self, key: str) -> bool:
        with self._lock:
            a = self._items.pop(str(key), None)
            if a is None:
                return False
            self._save()
        _log.info("alarm cleared %s", key)
        self._notify("cleared", a)
        return True

    def clear_prefix(self, prefix: str) -> int:
        with self._lock:
            keys = [k for k in self._items if k.startswith(prefix)]
        return sum(1 for k in keys if self.clear(k))

    def get(self, key: str):
        with self._lock:
            a = self._items.get(str(key))
            return dict(a) if a else None

    def list(self) -> list:
        with self._lock:
            items = [dict(a) for a in self._items.values()]
        items.sort(key=lambda a: (0 if a["level"] == "red" else 1, a["since"]))
        return items

    def count(self, level: str | None = None) -> int:
        with self._lock:
            return sum(1 for a in self._items.values() if level is None or a["level"] == level)


def read_file(file) -> list:
    """Alarms as last written by a running hub (for the CLI)."""
    data = state.read_json(file, default=None)
    return list(data.get("alarms") or []) if isinstance(data, dict) else []
