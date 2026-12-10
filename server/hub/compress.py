"""Space-efficient storage on asus (addendum H6). Transparent NTFS compression only; files stay normal files.

- attribute pass (hub.py init and every pass_every_h): `compact /c /i /q` on every directory (so every new file Syncthing
  writes there is LZNT1-compressed automatically) and on every file not yet compressed, under compress.dirs
  (Cloud incl. .stversions, ServerHub\\releases, ServerHub\\retired). The walk never enters a `data` directory, a
  reparse point (junction/symlink), Syncthing temp files, or any forbidden root (state, logs, Syncthing home, live
  app folders). That is why it passes explicit paths instead of `compact /s` (which would follow neither rule).
- nightly LZX (inside compress.window, default 03:30-06:00 local, BELOW_NORMAL priority): `compact /c /exe:lzx /i /q`
  in batches of lzx_batch on files under the Cloud root unchanged >= lzx_min_age_h, >= min_kb, not already LZX
  (tracked in state\\compress.json by path+size+mtime) and not of an already-compressed type (skip_ext).
  WOF refuses NTFS-compressed files, so those are `compact /u`-ed first; a file LZX then declines is LZNT1-compressed
  again at once. Stops at the window end; continues the next night.
- measure: logical bytes vs GetCompressedFileSizeW -> state\\compress.json -> GET /api/storage + overview block.
"""
from __future__ import annotations

import ctypes
import logging
import os
import shutil
import subprocess
import time
from ctypes import wintypes
from pathlib import Path

_log = logging.getLogger("hub.compress")

FILE_ATTRIBUTE_COMPRESSED = 0x800
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
FILE_ATTRIBUTE_SPARSE = 0x200
FILE_ATTRIBUTE_DIRECTORY = 0x10
BELOW_NORMAL = 0x00004000
NO_WINDOW = 0x08000000
MAX_CMDLINE = 30000
GB = 1024 ** 3

# ---- Win32 helpers -----------------------------------------------------------------------------------------------

_k32 = None
_wof = False


def _long(path: str) -> str:
    p = os.path.abspath(path)
    if len(p) >= 240 and not p.startswith("\\\\?\\"):
        p = "\\\\?\\UNC\\" + p[2:] if p.startswith("\\\\") else "\\\\?\\" + p
    return p


def compressed_size(path) -> int:
    """Bytes the file really takes (GetCompressedFileSizeW); the logical size when it cannot be asked."""
    global _k32
    if os.name != "nt":
        return os.path.getsize(path)
    if _k32 is None:
        _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        _k32.GetCompressedFileSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
        _k32.GetCompressedFileSizeW.restype = wintypes.DWORD
    hi = wintypes.DWORD(0)
    ctypes.set_last_error(0)
    lo = _k32.GetCompressedFileSizeW(_long(str(path)), ctypes.byref(hi))
    if lo == 0xFFFFFFFF and ctypes.get_last_error() != 0:
        try:
            return os.path.getsize(path)
        except OSError:
            return 0
    return (hi.value << 32) + lo


def is_wof_compressed(path) -> bool:
    """True when the file is WOF-compressed (compact /exe: XPRESS/LZX). Uses wofutil.WofIsExternalFile."""
    global _wof
    if os.name != "nt":
        return False
    if _wof is False:
        try:
            dll = ctypes.WinDLL("wofutil")
            fn = dll.WofIsExternalFile
            fn.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.BOOL), ctypes.POINTER(wintypes.ULONG),
                           ctypes.c_void_p, ctypes.POINTER(wintypes.ULONG)]
            fn.restype = ctypes.c_long
            _wof = fn
        except (OSError, AttributeError):
            _wof = None
    if _wof is None:
        return False
    ext = wintypes.BOOL(0)
    prov = wintypes.ULONG(0)
    hr = _wof(_long(str(path)), ctypes.byref(ext), ctypes.byref(prov), None, None)
    return hr == 0 and bool(ext.value) and prov.value == 2          # WOF_PROVIDER_FILE


# ---- time window -------------------------------------------------------------------------------------------------

def _minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def in_window(now: float, window) -> bool:
    lt = time.localtime(now)
    cur = lt.tm_hour * 60 + lt.tm_min
    a, b = _minutes(window[0]), _minutes(window[1])
    return a <= cur < b if a <= b else (cur >= a or cur < b)


def window_end(now: float, window) -> float:
    """Epoch of the end of the window that contains `now` (now itself if outside)."""
    if not in_window(now, window):
        return now
    lt = time.localtime(now)
    cur = lt.tm_hour * 60 + lt.tm_min
    b = _minutes(window[1])
    delta_min = (b - cur) % (24 * 60)
    return float(int(now) - lt.tm_sec + delta_min * 60)


# ---- candidate selection (pure; unit tested with an injected clock and file list) -------------------------------

def key_of(path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def select_lzx_candidates(entries, now: float, done: dict, cfg: dict, limit: int | None = None) -> list:
    """entries: iterable of dicts {"path","size","mtime","lzx": bool}. done: {key_of(path): [size, mtime]}.
    Returns paths (oldest first) unchanged >= lzx_min_age_h, >= min_kb, not LZX, not skip_ext, not done."""
    min_age = float(cfg.get("lzx_min_age_h", 24)) * 3600
    min_size = float(cfg.get("min_kb", 8)) * 1024
    skip = {str(e).lower().lstrip(".") for e in cfg.get("skip_ext") or ()}
    picked = []
    for e in entries:
        if e.get("lzx"):
            continue
        size, mtime = int(e["size"]), float(e["mtime"])
        if size < min_size or now - mtime < min_age:
            continue
        ext = os.path.splitext(str(e["path"]))[1].lower().lstrip(".")
        if ext in skip:
            continue
        rec = done.get(key_of(e["path"]))
        if rec and int(rec[0]) == size and abs(float(rec[1]) - mtime) < 0.001:
            continue
        picked.append((mtime, str(e["path"])))
    picked.sort()
    out = [p for _, p in picked]
    return out[:limit] if limit else out


# ---- walking -----------------------------------------------------------------------------------------------------

def _is_temp(name: str) -> bool:
    low = name.lower()
    return (low.startswith("~syncthing~") or low.startswith(".syncthing.")) and low.endswith(".tmp")


def walk(root, forbidden=()):
    """Yield (dirpath, dir_attrs, [(filepath, stat_result)]) under root. Never enters `data` directories, reparse
    points or forbidden roots; skips Syncthing temp files."""
    forb = {key_of(f) for f in forbidden}
    stack = [str(root)]
    while stack:
        d = stack.pop()
        if key_of(d) in forb:
            continue
        try:
            dst = os.lstat(d)
            entries = list(os.scandir(d))
        except OSError:
            continue
        files = []
        for e in entries:
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            attrs = getattr(st, "st_file_attributes", 0)
            if e.is_dir(follow_symlinks=False) or attrs & FILE_ATTRIBUTE_DIRECTORY:
                if attrs & FILE_ATTRIBUTE_REPARSE_POINT or e.is_symlink() or \
                        (hasattr(e, "is_junction") and e.is_junction()):
                    continue
                if e.name.lower() == "data":
                    continue
                stack.append(e.path)
            elif not e.is_symlink() and not _is_temp(e.name):
                files.append((e.path, st))
        yield d, getattr(dst, "st_file_attributes", 0), files


def batches(paths, base_len: int, max_items: int | None = None, max_len: int = MAX_CMDLINE):
    cur, length = [], base_len
    for p in paths:
        add = len(p) + 3
        if cur and (length + add > max_len or (max_items and len(cur) >= max_items)):
            yield cur
            cur, length = [], base_len
        cur.append(p)
        length += add
    if cur:
        yield cur


def run_compact(args: list, below_normal: bool = True, timeout: float = 3600) -> tuple:
    flags = NO_WINDOW | (BELOW_NORMAL if below_normal else 0)
    try:
        r = subprocess.run(["compact.exe"] + list(args), capture_output=True, timeout=timeout,
                           stdin=subprocess.DEVNULL, creationflags=flags)
        out = (r.stdout or b"") + (r.stderr or b"")
        try:
            text = out.decode("oem", "replace")
        except LookupError:
            text = out.decode("utf-8", "replace")
        return r.returncode, text
    except (OSError, subprocess.SubprocessError) as e:
        return -1, f"{type(e).__name__}: {e}"


# ---- the module --------------------------------------------------------------------------------------------------

class Compressor:
    def __init__(self, ctx, runner=run_compact, clock=time.time):
        self.ctx = ctx
        self.runner = runner
        self.clock = clock
        self.file = ctx.paths.state / "compress.json"
        self.running = ""
        self._data = None
        self._last_save = 0.0

    @property
    def cfg(self) -> dict:
        return self.ctx.conf["compress"]

    def data(self) -> dict:
        if self._data is None:
            d = self.ctx.state.read_json(self.file, default=None)
            self._data = d if isinstance(d, dict) else {}
            self._data.setdefault("lzx", {})
        return self._data

    def save(self, force: bool = True) -> None:
        now = time.time()
        if not force and now - self._last_save < 30:
            return
        self.ctx.state.write_json_atomic(self.file, self.data(), indent=None)
        self._last_save = now

    def forbidden(self) -> list:
        p = self.ctx.paths
        out = [p.state, p.logs, p.syncthing_home, p.secrets, p.stage, p.tmp, p.new_apps_live, p.live_apps_root,
               p.syncthing_dir]
        for v in (self.ctx.conf.get("legacy") or {}).values():
            if isinstance(v, dict) and v.get("live"):
                out.append(Path(v["live"]))
        return out

    def dirs(self) -> list:
        forb = [key_of(f) for f in self.forbidden()]
        out = []
        for d in self.cfg.get("dirs") or []:
            k = key_of(d)
            if any(k == f or k.startswith(f.rstrip("\\/") + os.sep) for f in forb):
                _log.warning("compress.dirs entry %s is inside a protected folder; skipped", d)
                continue
            if os.path.isdir(d):
                out.append(d)
        return out

    # -- LZNT1 attribute pass --
    def attribute_pass(self) -> dict:
        self.running = "pass"
        stats = {"dirs": 0, "files": 0, "errors": 0, "started": time.time()}
        try:
            forb = self.forbidden()
            for root in self.dirs():
                dirs_todo, files_todo = [], []
                for d, dattrs, files in walk(root, forb):
                    if self.ctx.stopping.is_set():
                        return stats
                    if not dattrs & FILE_ATTRIBUTE_COMPRESSED:
                        dirs_todo.append(d)
                    for fp, st in files:
                        a = getattr(st, "st_file_attributes", 0)
                        if st.st_size == 0 or a & FILE_ATTRIBUTE_COMPRESSED or a & FILE_ATTRIBUTE_SPARSE:
                            continue
                        if is_wof_compressed(fp):
                            continue
                        files_todo.append(fp)
                for group in (dirs_todo, files_todo):
                    for b in batches(group, 40):
                        if self.ctx.stopping.is_set():
                            return stats
                        rc, out = self.runner(["/c", "/i", "/q"] + b)
                        if rc != 0:
                            stats["errors"] += 1
                            _log.warning("compact /c returned %s: %s", rc, out.strip()[-300:])
                stats["dirs"] += len(dirs_todo)
                stats["files"] += len(files_todo)
            d = self.data()
            d["last_pass"] = time.time()
            d["last_pass_stats"] = stats
            self.save()
            _log.info("compression pass: %d folders and %d files marked compressed", stats["dirs"], stats["files"])
            return stats
        finally:
            self.running = ""

    # -- nightly LZX --
    def scan_cloud(self) -> list:
        out = []
        for _d, _a, files in walk(self.ctx.paths.cloud_root, self.forbidden()):
            for fp, st in files:
                out.append({"path": fp, "size": st.st_size, "mtime": st.st_mtime,
                            "attrs": getattr(st, "st_file_attributes", 0), "lzx": False})
        return out

    def lzx_pass(self, until: float | None = None) -> dict:
        cfg = self.cfg
        now = self.clock()
        until = until if until is not None else window_end(now, cfg["window"])
        stats = {"files": 0, "batches": 0, "declined": 0, "started": time.time(), "complete": False}
        if not os.path.isdir(self.ctx.paths.cloud_root):
            stats["complete"] = True
            return stats
        self.running = "lzx"
        try:
            d = self.data()
            done = d.setdefault("lzx", {})
            entries = self.scan_cloud()
            by_path = {e["path"]: e for e in entries}
            # LZX state on disk is the truth: anything already WOF is recorded and skipped.
            cands = select_lzx_candidates(entries, now, done, cfg)
            batch_n = int(cfg.get("lzx_batch", 200))
            for b in batches(cands, 60, max_items=batch_n):
                if self.ctx.stopping.is_set() or self.clock() >= until:
                    break
                todo = []
                for p in b:
                    if is_wof_compressed(p):
                        e = by_path[p]
                        done[key_of(p)] = [e["size"], e["mtime"]]
                    else:
                        todo.append(p)
                if not todo:
                    continue
                lznt1 = [p for p in todo if by_path[p]["attrs"] & FILE_ATTRIBUTE_COMPRESSED]
                if lznt1:
                    self.runner(["/u", "/i", "/q"] + lznt1)
                rc, out = self.runner(["/c", "/exe:lzx", "/i", "/q"] + todo)
                stats["batches"] += 1
                back = []
                for p in todo:
                    e = by_path[p]
                    done[key_of(p)] = [e["size"], e["mtime"]]
                    if is_wof_compressed(p):
                        stats["files"] += 1
                    else:
                        stats["declined"] += 1
                        back.append(p)
                if back:                                       # LZX declined: keep LZNT1 for these
                    self.runner(["/c", "/i", "/q"] + back)
                d["lzx_last_run"] = time.time()
                d["lzx_files_total"] = int(d.get("lzx_files_total", 0)) + stats["files"]
                self.save(force=False)
            else:
                stats["complete"] = True
            d["lzx_last_stats"] = stats
            self.save()
            if stats["batches"]:
                _log.info("nightly LZX: %d files compressed, %d declined, %d batches", stats["files"],
                          stats["declined"], stats["batches"])
            return stats
        finally:
            self.running = ""

    # -- measuring --
    def measure(self) -> dict:
        self.running = self.running or "measure"
        try:
            forb = self.forbidden()
            cloud_key = key_of(self.ctx.paths.cloud_root)
            res = {"dirs": [], "measured_at": time.time()}
            tot = {"logical": 0, "on_disk": 0, "files": 0, "versions": 0}
            seen = set()
            for root in self.dirs():
                logical = on_disk = nfiles = 0
                for d, _a, files in walk(root, forb):
                    in_versions = ".stversions" in Path(d).parts
                    for fp, st in files:
                        size = st.st_size
                        phys = compressed_size(fp) if size else 0
                        logical += size
                        on_disk += phys
                        nfiles += 1
                        seen.add(key_of(fp))
                        if in_versions:
                            tot["versions"] += size
                res["dirs"].append({"path": root, "logical": logical, "on_disk": on_disk, "files": nfiles})
                rk = key_of(root)
                if rk == cloud_key or rk.startswith(cloud_key.rstrip("\\/") + os.sep):
                    tot["logical"] += logical
                    tot["on_disk"] += on_disk
                    tot["files"] += nfiles
            res.update(cloud_logical=tot["logical"], cloud_on_disk=tot["on_disk"], files=tot["files"],
                       versions=tot["versions"])
            d = self.data()
            d["measure"] = res
            lzx = d.setdefault("lzx", {})
            for k in [k for k in lzx if k not in seen]:       # forget files that are gone
                del lzx[k]
            self.save()
            return res
        finally:
            if self.running == "measure":
                self.running = ""

    # -- answers --
    def _disk_free_gb(self) -> float | None:
        root = self.ctx.paths.cloud_root
        probe = str(root) if root.exists() else (root.anchor or str(self.ctx.paths.home))
        try:
            return round(shutil.disk_usage(probe).free / GB, 1)
        except OSError:
            return None

    def overview_block(self) -> dict:
        m = self.data().get("measure") or {}
        if not int(m.get("measured_at", 0) or 0):
            # not measured yet: unknown, not "0 GB, 0 % saved" (the dashboard then says "not measured yet")
            return {"disk_free_gb": self._disk_free_gb(), "cloud_logical_gb": None, "cloud_on_disk_gb": None,
                    "saved_pct": None, "measured_at": None}
        logical, on_disk = int(m.get("cloud_logical", 0)), int(m.get("cloud_on_disk", 0))
        saved = round((1 - on_disk / logical) * 100) if logical > 0 else 0
        return {"disk_free_gb": self._disk_free_gb(), "cloud_logical_gb": round(logical / GB, 2),
                "cloud_on_disk_gb": round(on_disk / GB, 2), "saved_pct": max(0, saved),
                "measured_at": int(m.get("measured_at", 0)) or None}

    def storage(self) -> dict:
        d = self.data()
        m = d.get("measure") or {}
        out = self.overview_block()
        out.update(files=int(m.get("files", 0)), versions_gb=round(int(m.get("versions", 0)) / GB, 2),
                   dirs=[{"path": x["path"], "logical_gb": round(x["logical"] / GB, 2),
                          "on_disk_gb": round(x["on_disk"] / GB, 2), "files": x["files"]} for x in m.get("dirs", [])],
                   lzx={"enabled": bool(self.cfg.get("lzx_nightly")), "window": list(self.cfg["window"]),
                        "files_done": len(d.get("lzx", {})), "last_run": d.get("lzx_last_run"),
                        "running": self.running == "lzx"},
                   last_pass=d.get("last_pass"), enabled=bool(self.cfg.get("enabled")), running=self.running)
        return out

    # -- loop --
    def tick(self) -> None:
        cfg = self.cfg
        if not cfg.get("enabled"):
            return
        now = self.clock()
        d = self.data()
        if now - float(d.get("last_pass") or 0) >= float(cfg["pass_every_h"]) * 3600:
            self.attribute_pass()
            self.measure()
        elif now - float((d.get("measure") or {}).get("measured_at") or 0) >= float(cfg["measure_every_h"]) * 3600:
            self.measure()
        if cfg.get("lzx_nightly") and in_window(now, cfg["window"]):
            until = window_end(now, cfg["window"])
            if d.get("lzx_done_until") == until:
                return                                        # tonight's work is finished
            st = self.lzx_pass(until=until)
            if st["complete"]:
                d["lzx_done_until"] = until
                self.save()
            if st["batches"]:
                self.measure()


def start(ctx):
    comp = Compressor(ctx)
    ctx.compress = comp

    @ctx.web.route("GET", "/api/storage")
    def _storage(req):
        return 200, comp.storage()

    ctx.every("compress", 60, comp.tick, first_delay_s=30)
    return comp
