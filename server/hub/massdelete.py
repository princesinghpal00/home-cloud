"""Mass-deletion guard (spec 3.5).

Trigger: remote-origin deletes in a 5-minute sliding window per folder, counted from ItemFinished events with action
delete (and RemoteChangeDetected "deleted" items, which name the device that made the change: modifiedBy). More than
50 deletes, or more than 20 % of the folder's files (and at least `pct_min` deletes, so deleting 2 of 8 files is not
a "mass" delete), trips the guard:
  - the folder is paused on asus (PATCH /rest/config/folders/<id> {"paused": true}), so the deletes spread no further,
  - all deploys and retires are held (ctx.massdelete.holding()),
  - a red alarm massdelete-<folder> with [Restore all] / [That was intended] (POST /api/massdelete/restore|accept).
[Restore all] copies every deleted path back from asus .stversions on disk while the folder is still paused (the REST
versions API refuses paused folders), then unpauses; if any copy fails the folder stays paused (retry).
A folder Syncthing stopped itself (its .stfolder marker was deleted) shows the red alarm folder-stopped-<id>.
"""
from __future__ import annotations

import collections
import logging
import os
import re
import shutil
import threading
import time

from .st import STError
from .web import HttpError, json_body

_log = logging.getLogger("hub.massdelete")
STATE = "massdelete.json"
TAG_RE = re.compile(r"~(\d{8}-\d{6})")


# ---- reading a folder's .stversions on disk (the folder is paused: the REST versions API is not available) ----------

def versions_dir(cfg: dict) -> str:
    """The folder's versions directory: versioning.fsPath (absolute, or relative to the folder) or <folder>\\.stversions."""
    root = str(cfg.get("path") or "")
    fs = str(((cfg.get("versioning") or {}).get("fsPath")) or "").strip()
    if fs:
        return fs if os.path.isabs(fs) else os.path.join(root, fs)
    return os.path.join(root, ".stversions")


def safe_rel(p: str):
    """A Syncthing folder-relative path as path parts, or None when it could leave the folder / is internal."""
    parts = [x for x in str(p or "").replace("\\", "/").split("/") if x not in ("", ".")]
    if not parts or any(x == ".." or ":" in x for x in parts):
        return None
    if parts[0].lower() in (".stversions", ".stfolder", ".stignore", ".stglobalignore"):
        return None
    return parts


def go_ext(name: str) -> str:
    """Go's filepath.Ext: from the last dot of the name ("a.tar.gz" -> ".gz", ".hidden" -> ".hidden", "x" -> "")."""
    i = name.rfind(".")
    return name[i:] if i >= 0 else ""


def newest_version(vroot: str, rel: list, listing: dict):
    """Path of the newest old version of folder file `rel` in vroot, or None.
    Simple/staggered versioning: <dir>\\<stem>~YYYYMMDD-HHMMSS<ext>; trashcan: <dir>\\<name> (untagged)."""
    d = os.path.join(vroot, *rel[:-1])
    if d not in listing:
        try:
            listing[d] = {e.name: e for e in os.scandir(d) if e.is_file(follow_symlinks=False)}
        except OSError:
            listing[d] = {}
    names = listing[d]
    base = rel[-1]
    ext = go_ext(base)
    stem = base[: len(base) - len(ext)]
    best, best_tag = None, ""
    want_pre, want_ext = (stem + "~").casefold(), ext.casefold()
    for n in names:
        if not n.casefold().startswith(want_pre) or not n.casefold().endswith(want_ext):
            continue
        tag = n[len(stem): len(n) - len(ext)] if ext else n[len(stem):]
        m = TAG_RE.fullmatch(tag)
        if m and m.group(1) > best_tag:
            best, best_tag = n, m.group(1)
    if best is not None:
        return os.path.join(d, best)
    for n in names:                                   # trashcan versioning keeps the plain name
        if n.casefold() == base.casefold():
            return os.path.join(d, n)
    return None


def copy_back(src: str, target: str) -> None:
    """Copy src to target through a Syncthing temp name (~syncthing~<name>.tmp: never picked up half-written)."""
    os.makedirs(os.path.dirname(target), exist_ok=True)
    tmp = os.path.join(os.path.dirname(target), "~syncthing~" + os.path.basename(target) + ".tmp")
    try:
        shutil.copy2(src, tmp)
        os.replace(tmp, target)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


class MassDelete:
    def __init__(self, ctx, now=time.time):
        self.ctx = ctx
        self.now = now
        self._lock = threading.RLock()
        self._win: dict = collections.defaultdict(collections.OrderedDict)   # fid -> {path: (t, device)}
        self._global_files: dict = {}                                        # fid -> (t, n)
        self._pending_check: set = set()

    def conf(self, key, default):
        return (self.ctx.conf.get("deploy") or {}).get(key, default)

    # ---- state ----------------------------------------------------------------------------------------------------
    def active(self) -> dict:
        return (self.ctx.state.read_json(STATE, default={}) or {}).get("active") or {}

    def holding(self) -> bool:
        return bool(self.active())

    def status(self) -> dict:
        with self._lock:
            win = {fid: len(v) for fid, v in self._win.items() if v}
        return {"active": self.active(), "window": win}

    # ---- events ---------------------------------------------------------------------------------------------------
    def on_event(self, ev: dict) -> None:
        et = ev.get("type")
        d = ev.get("data") or {}
        if et == "ItemFinished" and d.get("action") == "delete" and not d.get("error"):
            self.count(d.get("folder") or "", str(d.get("item") or ""), "")
        elif et == "RemoteChangeDetected" and d.get("action") == "deleted":
            self.count(d.get("folder") or d.get("folderID") or "", str(d.get("path") or ""), d.get("modifiedBy") or "")

    def count(self, fid: str, path: str, device: str, t: float | None = None) -> None:
        if not fid or not path:
            return
        path = path.replace("\\", "/")
        t = self.now() if t is None else t
        with self._lock:
            w = self._win[fid]
            prev = w.pop(path, None)
            w[path] = (t, device or (prev[1] if prev else ""))
            self._prune(fid, t)
            self._pending_check.add(fid)

    def _prune(self, fid: str, t: float) -> None:
        win = float(self.conf("massdelete_window_s", 300))
        w = self._win[fid]
        while w:
            k, (ts, _dev) = next(iter(w.items()))
            if t - ts <= win:
                break
            w.popitem(last=False)

    def _folder_files(self, fid: str) -> int:
        t, n = self._global_files.get(fid, (0.0, None))
        if n is None or self.now() - t > 60:
            try:
                s = self.ctx.st.db_status(fid)
                n = int(s.get("globalFiles") or 0)
            except STError:
                n = n or 0
            self._global_files[fid] = (self.now(), n)
        return n

    def check(self) -> list:
        """Trip the guard where the window passed the threshold. Returns the folders that tripped."""
        tripped = []
        with self._lock:
            fids = list(self._pending_check)
            self._pending_check.clear()
        for fid in fids:
            with self._lock:
                self._prune(fid, self.now())
                items = dict(self._win[fid])
            n = len(items)
            if not n or fid in self.active():
                continue
            files = self._folder_files(fid)
            base = files + n                                 # the folder's size before these deletes
            pct_min = int(self.conf("massdelete_pct_min", 10))
            if n > int(self.conf("massdelete_max", 50)) or (n >= pct_min and base and n > 0.2 * base):
                self.trip(fid, items, files)
                tripped.append(fid)
        return tripped

    def trip(self, fid: str, items: dict, files: int) -> None:
        devices = sorted({dev for _t, dev in items.values() if dev})
        try:
            self.ctx.st.pause_folder(fid, True)
            paused = True
        except STError as e:
            paused = False
            _log.error("could not pause folder %s: %s", fid, e)
        rec = {"folder": fid, "since": self.now(), "count": len(items), "files_before": files + len(items),
               "devices": devices, "paths": sorted(items)[:20000], "paused": paused}

        def upd(s):
            s = s or {}
            s.setdefault("active", {})[fid] = rec
            return s
        self.ctx.state.update_json(STATE, upd, default={})
        who = f" by {', '.join(devices)}" if devices else ""
        text = (f"{len(items)} files were deleted in the {fid} folder within 5 minutes{who}. Sync of that folder is "
                "paused on the server and deploys are held. Choose [Restore all] or [That was intended] on the "
                "dashboard.")
        self.ctx.alarms.raise_(f"massdelete-{fid}", "red", text)
        _log.warning("mass delete in %s: %d paths%s; folder paused=%s", fid, len(items), who, paused)
        chat = getattr(self.ctx, "chat", None)
        if chat is not None:
            try:
                chat.post("hub", "error", text)
            except Exception:
                _log.exception("chat note failed")
        with self._lock:
            self._win[fid].clear()

    # ---- the owner's choices ----------------------------------------------------------------------------------------
    def restore(self, fid: str) -> dict:
        """[Restore all]: copy the newest old version of every deleted path from the folder's .stversions back into
        the folder WHILE IT IS STILL PAUSED (Syncthing refuses /rest/folder/versions for a paused folder, and
        restoring on disk first means the folder's first scan after unpausing sees the files as new local versions,
        which win over the deletes on every PC). Only then unpause. If a file could not be put back, the folder stays
        paused and the hold stays, so the owner can retry (nothing spreads)."""
        act = self.active().get(fid)
        if not act:
            raise KeyError(f"no mass delete is held for {fid}")
        st = self.ctx.st
        try:
            cfg = st.folder(fid) or {}
        except STError as e:
            raise RuntimeError(f"could not read the {fid} folder settings from Syncthing ({e}); try again") from None
        root = str(cfg.get("path") or "")
        if not root or not os.path.isdir(root):
            raise RuntimeError(f"the {fid} folder ({root or 'no path'}) is not there on the server; nothing restored")
        vroot = versions_dir(cfg)
        listing: dict = {}
        restored, already, missing, refused, errors = [], [], [], [], {}
        for p in act.get("paths") or []:
            rel = safe_rel(p)
            if rel is None:
                refused.append(p)                     # never written: it would leave the folder (or is internal)
                continue
            target = os.path.join(root, *rel)
            if os.path.lexists(target):
                already.append(p)                     # a newer copy arrived meanwhile (or it was never gone): keep it
                continue
            src = newest_version(vroot, rel, listing)
            if src is None:
                missing.append(p)
                continue
            try:
                copy_back(src, target)
                restored.append(p)
            except OSError as e:
                errors[p] = f"{type(e).__name__}: {e}"[:300]
        _log.info("mass delete in %s: restored %d paths from %s (%d already there, %d errors, %d without a version)",
                  fid, len(restored), vroot, len(already), len(errors), len(missing))
        if errors:
            # keep the folder paused and the hold: unpausing now would spread the deletes of the files not restored
            return {"ok": False, "folder": fid, "restored": len(restored), "already_there": len(already),
                    "errors": dict(list(errors.items())[:200]), "without_version": missing[:200],
                    "refused": refused[:200],
                    "message": f"{len(errors)} file(s) could not be restored; the folder stays paused. Try again."}
        self._release(fid)
        try:
            st.scan(fid)
        except STError:
            pass                                       # unpausing starts a full scan anyway
        return {"ok": True, "folder": fid, "restored": len(restored), "already_there": len(already), "errors": {},
                "without_version": missing[:200], "refused": refused[:200]}

    def accept(self, fid: str) -> dict:
        if not self.active().get(fid):
            raise KeyError(f"no mass delete is held for {fid}")
        self._release(fid)
        return {"ok": True, "folder": fid}

    def _release(self, fid: str) -> None:
        try:
            self.ctx.st.pause_folder(fid, False)
        except STError as e:
            _log.error("could not unpause folder %s: %s", fid, e)

        def upd(s):
            s = s or {}
            (s.setdefault("active", {})).pop(fid, None)
            s.setdefault("history", []).append({"folder": fid, "released": self.now()})
            s["history"] = s["history"][-50:]
            return s
        self.ctx.state.update_json(STATE, upd, default={})
        self.ctx.alarms.clear(f"massdelete-{fid}")
        d = getattr(self.ctx, "deploy", None)
        if d is not None:
            d.wake()

    # ---- stopped folders ------------------------------------------------------------------------------------------
    def check_stopped(self) -> None:
        try:
            folders = [f.get("id") for f in self.ctx.st.folders()]
        except STError:
            return
        for fid in folders:
            try:
                s = self.ctx.st.db_status(fid)
            except STError:
                continue
            err = str(s.get("error") or "")
            if s.get("state") == "error" and (".stfolder" in err or "marker" in err.lower()
                                              or "missing" in err.lower()):
                self.ctx.alarms.raise_(f"folder-stopped-{fid}", "red",
                                       f"Sync stopped the {fid} folder: {err[:200]}. Nothing was deleted on the "
                                       "server; check that the folder still exists on the PC.")
            else:
                self.ctx.alarms.clear(f"folder-stopped-{fid}")

    def tick(self):
        self.check()

    def routes(self) -> None:
        web = self.ctx.web
        if web is None:
            return

        @web.route("POST", "/api/massdelete/restore", max_body=4096)
        def r_restore(req):
            fid = str(json_body(req).get("folder") or "")
            res = self.restore(fid)
            if not res.get("ok"):
                first = next(iter((res.get("errors") or {}).items()), None)
                raise HttpError(409, res.get("message", "not restored") +
                                (f" First problem: {first[0]}: {first[1]}" if first else ""))
            return 200, res

        @web.route("POST", "/api/massdelete/accept", max_body=4096)
        def r_accept(req):
            fid = str(json_body(req).get("folder") or "")
            return 200, self.accept(fid)

        @web.route("GET", "/api/massdelete")
        def r_status(req):
            return 200, self.status()


def start(ctx):
    md = MassDelete(ctx)
    ctx.massdelete = md
    ctx.events.on("ItemFinished", md.on_event)
    ctx.events.on("RemoteChangeDetected", md.on_event)
    md.routes()
    if (ctx.conf.get("deploy") or {}).get("autorun", True):
        ctx.every("massdelete", 2, md.tick, first_delay_s=2)
        ctx.every("folder-stopped", 30, md.check_stopped, first_delay_s=15)
    return md
