"""Atomic JSON state files, JSON-lines logs and the promote journal (spec 9/U4 "state").

All files are UTF-8 without BOM, LF line endings. Writes go to a temp file in the same folder (".hubtmp", which every
ignore template drops), are flushed and fsynced, then os.replace()d over the target with retries, because on Windows a
reader (Syncthing hashing, an editor, antivirus) can briefly hold the target open.
"""
from __future__ import annotations

import itertools
import json
import logging
import os
import threading
import time
from pathlib import Path

_log = logging.getLogger("hub.state")
_counter = itertools.count(1)
_locks: dict = {}
_locks_guard = threading.Lock()
_garbled_seen: set = set()


def _lock_for(path) -> threading.RLock:
    key = os.path.normcase(os.path.abspath(str(path)))
    with _locks_guard:
        lk = _locks.get(key)
        if lk is None:
            lk = _locks[key] = threading.RLock()
        return lk


def _replace(src: str, dst: str, retry_s: float) -> None:
    end = time.monotonic() + retry_s
    delay = 0.05
    while True:
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if time.monotonic() >= end:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.5)


def write_bytes_atomic(path, data: bytes, retry_s: float = 10.0) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{next(_counter)}.hubtmp")
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        _replace(str(tmp), str(path), retry_s)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
    return path


def write_text_atomic(path, text: str, retry_s: float = 10.0) -> Path:
    return write_bytes_atomic(path, text.replace("\r\n", "\n").encode("utf-8"), retry_s)


def write_json_atomic(path, obj, indent: int | None = 1, retry_s: float = 10.0) -> Path:
    text = json.dumps(obj, ensure_ascii=False, indent=indent)
    return write_bytes_atomic(path, (text + "\n").encode("utf-8"), retry_s)


def read_json(path, default=None):
    """The parsed file, or `default` when it is missing, empty or garbled (garbled files are logged once)."""
    try:
        raw = Path(path).read_bytes()
    except (FileNotFoundError, NotADirectoryError):
        return default
    except OSError as e:
        _log.warning("cannot read %s: %s", path, e)
        return default
    if not raw.strip():
        return default
    try:
        return json.loads(raw.decode("utf-8-sig"))
    except (ValueError, UnicodeDecodeError) as e:
        key = str(path)
        if key not in _garbled_seen:
            _garbled_seen.add(key)
            _log.warning("garbled JSON in %s: %s", path, e)
        return default


def update_json(path, fn, default=None):
    """Read-modify-write under a per-path lock. fn(obj) returns the new object, or mutates obj and returns None."""
    with _lock_for(path):
        obj = read_json(path, default=None)
        if obj is None:
            obj = json.loads(json.dumps(default)) if default is not None else None
        new = fn(obj)
        if new is None:
            new = obj
        write_json_atomic(path, new)
        return new


def append_jsonl(path, obj) -> None:
    path = Path(path)
    line = json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n"
    with _lock_for(path):
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "ab") as f:
            f.write(line.encode("utf-8"))


def read_jsonl(path, limit: int | None = None) -> list:
    """Every parseable line (bad lines skipped); `limit` keeps only the last N."""
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return []
    out = []
    for raw in data.split(b"\n"):
        raw = raw.strip()
        if not raw:
            continue
        try:
            out.append(json.loads(raw.decode("utf-8")))
        except (ValueError, UnicodeDecodeError):
            continue
    return out[-limit:] if limit else out


def tail_lines(path, n: int = 200, max_bytes: int = 2_000_000) -> list:
    """The last n text lines of a (possibly big) file, decoded as UTF-8 with replacement."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read()
    except OSError:
        return []
    lines = data.decode("utf-8", "replace").splitlines()
    if size > max_bytes and lines:
        lines = lines[1:]           # first line is probably cut
    return lines[-n:] if n else lines


# ---- promote journal (state\journal\<id>.json) -------------------------------------------------------------------

def _jpath(root, jid: str) -> Path:
    if not jid or any(c in jid for c in '\\/:*?"<>|') or jid in (".", ".."):
        raise ValueError(f"bad journal id {jid!r}")
    return Path(root) / "journal" / f"{jid}.json"


def journal_begin(root, jid: str, data: dict | None = None) -> Path:
    rec = {"id": jid, "state": "begun", "at": time.time()}
    rec.update(data or {})
    return write_json_atomic(_jpath(root, jid), rec)


def journal_update(root, jid: str, **fields) -> dict:
    p = _jpath(root, jid)

    def upd(obj):
        if not isinstance(obj, dict):
            raise FileNotFoundError(f"no journal {jid}")
        obj.update(fields)
        obj["updated"] = time.time()
        return obj
    return update_json(p, upd)


def journal_get(root, jid: str):
    return read_json(_jpath(root, jid))


def journal_done(root, jid: str) -> None:
    p = _jpath(root, jid)
    with _lock_for(p):
        try:
            p.unlink()
        except FileNotFoundError:
            pass


def journal_pending(root) -> list:
    d = Path(root) / "journal"
    out = []
    for p in sorted(d.glob("*.json")) if d.is_dir() else []:
        rec = read_json(p)
        if isinstance(rec, dict):
            out.append(rec)
        else:
            out.append({"id": p.stem, "state": "garbled", "at": p.stat().st_mtime, "file": str(p)})
    out.sort(key=lambda r: r.get("at") or 0)
    return out


class State:
    """ctx.state: the module functions, with relative paths resolved against the state folder."""

    def __init__(self, root):
        self.root = Path(root)

    def path(self, *parts) -> Path:
        p = Path(*parts)
        return p if p.is_absolute() else self.root / p

    def read_json(self, path, default=None):
        return read_json(self.path(path), default)

    def write_json_atomic(self, path, obj, indent: int | None = 1) -> Path:
        return write_json_atomic(self.path(path), obj, indent)

    def write_text_atomic(self, path, text: str) -> Path:
        return write_text_atomic(self.path(path), text)

    def write_bytes_atomic(self, path, data: bytes) -> Path:
        return write_bytes_atomic(self.path(path), data)

    def update_json(self, path, fn, default=None):
        return update_json(self.path(path), fn, default)

    def append_jsonl(self, path, obj) -> None:
        append_jsonl(self.path(path), obj)

    def read_jsonl(self, path, limit: int | None = None) -> list:
        return read_jsonl(self.path(path), limit)

    def tail_lines(self, path, n: int = 200, max_bytes: int = 2_000_000) -> list:
        return tail_lines(self.path(path), n, max_bytes)

    def journal_begin(self, jid: str, data: dict | None = None) -> Path:
        return journal_begin(self.root, jid, data)

    def journal_update(self, jid: str, **fields) -> dict:
        return journal_update(self.root, jid, **fields)

    def journal_get(self, jid: str):
        return journal_get(self.root, jid)

    def journal_done(self, jid: str) -> None:
        journal_done(self.root, jid)

    def journal_pending(self) -> list:
        return journal_pending(self.root)
