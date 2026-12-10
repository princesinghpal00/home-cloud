"""Syncthing event stream (spec 9/U4 "events"): long-poll /rest/events and fan out to subscribers.

subscribe(fn(raw_event)); on(type, fn(raw_event)); on_item(fn(folder, path, action, device, t)).
on_item fires once per RemoteChangeDetected (device = modifiedBy, the short id of the device that made the change)
and once per LocalChangeDetected (device = "local"). Paths are given with "/" separators.
"""
from __future__ import annotations

import collections
import datetime as _dt
import logging
import threading
import time

from .st import STDown, STError

_log = logging.getLogger("hub.events")

EVENT_TYPES = ("StateChanged", "FolderSummary", "FolderCompletion", "ItemStarted", "ItemFinished",
               "LocalIndexUpdated", "RemoteIndexUpdated", "RemoteChangeDetected", "LocalChangeDetected",
               "DeviceConnected", "DeviceDisconnected", "DevicePaused", "DeviceResumed", "FolderErrors",
               "FolderPaused", "FolderResumed", "FolderScanProgress", "PendingDevicesChanged",
               "PendingFoldersChanged", "ConfigSaved", "StartupComplete", "DownloadProgress", "Failure")
POLL_TIMEOUT = 55
BACKLOG_DELETE_S = 300          # the mass-delete window: older deletes in the backlog cannot trip the guard anyway


def parse_time(s) -> float:
    """Syncthing event time (RFC 3339 with nanoseconds) -> epoch seconds."""
    if not s:
        return time.time()
    try:
        txt = str(s)
        if txt.endswith("Z"):
            txt = txt[:-1] + "+00:00"
        if "." in txt:                                     # trim fractions to microseconds
            head, rest = txt.split(".", 1)
            frac = ""
            i = 0
            while i < len(rest) and rest[i].isdigit():
                frac += rest[i]
                i += 1
            txt = f"{head}.{frac[:6].ljust(6, '0')}{rest[i:]}"
        return _dt.datetime.fromisoformat(txt).timestamp()
    except (ValueError, TypeError):
        return time.time()


class Events:
    def __init__(self, ctx=None, st=None, keep: int = 1000):
        self.ctx = ctx
        self.st = st if st is not None else (ctx.st if ctx is not None else None)
        self._subs: list = []
        self._by_type: dict = collections.defaultdict(list)
        self._items: list = []
        self._lock = threading.RLock()
        self._recent: collections.deque = collections.deque(maxlen=keep)
        self.last_id = 0
        self.last_event_at = None
        self.errors = 0
        self.resyncs = 0
        self.running = False
        self._first = True

    # -- subscription --
    def subscribe(self, fn) -> None:
        with self._lock:
            self._subs.append(fn)

    def on(self, etype: str, fn) -> None:
        with self._lock:
            self._by_type[etype].append(fn)

    def on_item(self, fn) -> None:
        with self._lock:
            self._items.append(fn)

    # -- delivery --
    def dispatch(self, ev: dict) -> None:
        if not isinstance(ev, dict):
            return
        with self._lock:
            subs = list(self._subs)
            typed = list(self._by_type.get(ev.get("type"), ()))
            items = list(self._items)
            self._recent.append(ev)
        self.last_event_at = time.time()
        for fn in subs + typed:
            try:
                fn(ev)
            except Exception:
                _log.exception("event subscriber %r failed on %s", fn, ev.get("type"))
        et = ev.get("type")
        if items and et in ("RemoteChangeDetected", "LocalChangeDetected"):
            d = ev.get("data") or {}
            folder = d.get("folder") or d.get("folderID") or ""
            path = str(d.get("path") or "").replace("\\", "/")
            action = d.get("action") or ""
            device = (d.get("modifiedBy") or "") if et == "RemoteChangeDetected" else "local"
            t = parse_time(ev.get("time"))
            for fn in items:
                try:
                    fn(folder, path, action, device, t)
                except Exception:
                    _log.exception("on_item subscriber %r failed", fn)

    def recent(self, types=None, limit: int = 100) -> list:
        with self._lock:
            evs = list(self._recent)
        if types:
            want = {types} if isinstance(types, str) else set(types)
            evs = [e for e in evs if e.get("type") in want]
        return evs[-limit:] if limit else evs

    def status(self) -> dict:
        return {"running": self.running, "last_id": self.last_id, "last_event_at": self.last_event_at,
                "errors": self.errors, "resyncs": self.resyncs}

    # -- polling --
    def _resync(self) -> None:
        """At hub start: skip Syncthing's backlog (follow only new events; state files cover what happened before),
        except the deletes of the last BACKLOG_DELETE_S: those are replayed so the mass-delete guard still counts
        deletes pulled while the hub was down or before this first look (the same event mask is used, so Syncthing's
        buffer for it survives a hub restart).
        After an error: if ids went backwards, Syncthing restarted: follow the new stream from its start."""
        if self._first:
            backlog = self.st.events(since=0, types=EVENT_TYPES, timeout=0)
            newest = max((int(e.get("id", 0)) for e in backlog if isinstance(e, dict)), default=0)
            self._first = False
            self.last_id = newest
            self._replay_recent_deletes(backlog)
            return
        latest = self.st.events(since=0, types=EVENT_TYPES, timeout=0, limit=1)
        newest = max((int(e.get("id", 0)) for e in latest), default=0)
        if newest < self.last_id:
            _log.info("Syncthing event ids restarted (%s < %s); following the new stream", newest, self.last_id)
            self.last_id = 0
            self.resyncs += 1

    def _replay_recent_deletes(self, backlog: list) -> int:
        now = time.time()
        n = 0
        for ev in backlog:
            if not isinstance(ev, dict):
                continue
            d = ev.get("data") or {}
            et = ev.get("type")
            is_delete = (et == "ItemFinished" and d.get("action") == "delete" and not d.get("error")) or \
                        (et == "RemoteChangeDetected" and d.get("action") == "deleted")
            if is_delete and now - parse_time(ev.get("time")) <= BACKLOG_DELETE_S:
                self.dispatch(ev)
                n += 1
        if n:
            _log.info("replayed %d recent delete event(s) from Syncthing's backlog", n)
        return n

    def poll_once(self, timeout: int = POLL_TIMEOUT) -> int:
        evs = self.st.events(since=self.last_id, types=EVENT_TYPES, timeout=timeout)
        n = 0
        for ev in evs:
            try:
                eid = int(ev.get("id", 0))
            except (TypeError, ValueError):
                continue
            if eid <= self.last_id:
                continue
            self.last_id = eid
            self.dispatch(ev)
            n += 1
        return n

    def loop(self) -> None:
        ctx = self.ctx
        need_resync = True
        self.running = True
        try:
            while not ctx.stopping.is_set():
                keeper = getattr(ctx, "stproc", None)
                if not getattr(self.st, "enabled", True) or (keeper is not None and keeper.enabled
                                                              and not keeper.st_state.get("running")):
                    need_resync = True
                    if ctx.sleep(2):
                        return
                    continue
                try:
                    if need_resync:
                        self._resync()
                        need_resync = False
                    self.poll_once()
                except STDown:
                    need_resync = True
                    if ctx.sleep(3):
                        return
                except STError as e:
                    self.errors += 1
                    need_resync = True
                    _log.warning("event poll failed: %s", e)
                    if ctx.sleep(5):
                        return
        finally:
            self.running = False

    def start(self) -> None:
        self.ctx.spawn("syncthing-events", self.loop)
