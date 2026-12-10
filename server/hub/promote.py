"""App file trees, releases and the journaled promote (spec 3.3 deploy filter, 4.1, 4.4 gate 13, 4.4 step 17).

- AppTree: which files of an app count (the folder's ignore rules + the deploy filter); the walker never enters an
  ignored directory (so never data\\) or a reparse point (junction/symlink).
- Releases: releases\\<id>\\<rel>\\ (a full copy of the app's files) + state\\manifests\\<id>\\<rel>.json.
- Promoter: writes a release into the live folder, journaled in state\\journal\\<deploy-id>.json before the first write,
  so a hub that dies mid-promote finishes (or rolls back) at its next start.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import stat as _stat
import time
from pathlib import Path

_log = logging.getLogger("hub.promote")

INTERNAL_NAMES = {".stfolder", ".stignore", ".stglobalignore", ".stversions"}
ROOT_ONLY_FILTER = {".deploy-hold", ".deploy-request.json"}
HASH_CHUNK = 1024 * 1024


# ---- the deploy filter and protected paths ------------------------------------------------------------------------

def deploy_filtered(rel: str) -> bool:
    """spec 3.3 "Deploy filter": never copied from the workspace to live."""
    parts = [p for p in str(rel).replace("\\", "/").split("/") if p]
    if not parts:
        return True
    low = [p.lower() for p in parts]
    if low[0] in (".claude", "data-seed"):
        return True
    if len(low) == 1 and low[0] in ROOT_ONLY_FILTER:
        return True
    for p in low:
        if ".sync-conflict-" in p or p in INTERNAL_NAMES or p.startswith("~syncthing~"):
            return True
    return False


def protected(rel: str) -> bool:
    """spec 3.3: never written or deleted in live (data\\ only through deploying.lock / data-seed, which bypass this)."""
    parts = [p.lower() for p in str(rel).replace("\\", "/").split("/") if p]
    if not parts or parts[0] == ".claude":
        return True
    for p in parts:
        if p in ("data", "__pycache__", ".git", "venv") or p.startswith(".venv"):
            return True
    return False


def is_reparse(entry_stat) -> bool:
    return bool(getattr(entry_stat, "st_file_attributes", 0) & 0x400)


class AppTree:
    """The files of one app as the deployer sees them: `matcher` is the ignore matcher of the Syncthing folder the app
    lives in and `prefix` the app's path inside that folder ("Weather Board/" in Cloud\\Apps, "" for a folder root)."""

    def __init__(self, matcher, prefix: str = "", extra_excluded=None):
        self.matcher = matcher
        self.prefix = prefix if not prefix or prefix.endswith("/") else prefix + "/"
        self.extra = extra_excluded

    def excluded(self, rel: str) -> bool:
        if deploy_filtered(rel) or protected_dir_name(rel):
            return True
        if self.matcher is not None and self.matcher.match(self.prefix + rel).ignored:
            return True
        return bool(self.extra and self.extra(rel))

    def walk(self, root):
        """Yield (rel, abs_path, stat) for the files of the app under root ("/" separators)."""
        root = Path(root)
        stack = [("", root)]
        while stack:
            rel_dir, abs_dir = stack.pop()
            try:
                entries = sorted(os.scandir(abs_dir), key=lambda e: e.name)
            except OSError:
                continue
            for e in entries:
                rel = f"{rel_dir}/{e.name}" if rel_dir else e.name
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                reparse = e.is_symlink() or is_reparse(st)
                isdir = _stat.S_ISDIR(st.st_mode)
                if reparse:
                    continue                            # never follow a junction or symlink
                if self.excluded(rel):
                    continue
                if isdir:
                    stack.append((rel, Path(e.path)))
                elif _stat.S_ISREG(st.st_mode):
                    yield rel, Path(e.path), st


def protected_dir_name(rel: str) -> bool:
    """Directories the walker never enters even if no ignore rule names them."""
    parts = [p.lower() for p in str(rel).replace("\\", "/").split("/") if p]
    return any(p in ("data", "__pycache__", ".git") or p.startswith(".venv") for p in parts)


def scan_names(root, predicate, skip_dirs=("data", ".git", "__pycache__")) -> list:
    """Every path under root (any file, ignored or not, except inside data/.git/__pycache__/.venv* and reparse points)
    whose base name satisfies predicate. Used for ~syncthing~*.tmp and *.sync-conflict-* checks."""
    out = []
    root = Path(root)
    stack = [("", root)]
    while stack:
        rel_dir, d = stack.pop()
        try:
            entries = list(os.scandir(d))
        except OSError:
            continue
        for e in entries:
            rel = f"{rel_dir}/{e.name}" if rel_dir else e.name
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            if e.is_symlink() or is_reparse(st):
                continue
            if _stat.S_ISDIR(st.st_mode):
                low = e.name.lower()
                if low in skip_dirs or low.startswith(".venv"):
                    continue
                stack.append((rel, Path(e.path)))
            elif predicate(e.name):
                out.append(rel)
    return sorted(out)


def is_st_tmp(name: str) -> bool:
    low = name.lower()
    return (low.startswith("~syncthing~") or low.startswith(".syncthing.")) and low.endswith(".tmp")


def is_conflict(name: str) -> bool:
    return ".sync-conflict-" in name.lower()


# ---- hashing / manifests ------------------------------------------------------------------------------------------

def file_sha256(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(HASH_CHUNK)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


class HashCache:
    """sha256 by (path, size, mtime_ns): the 5-minute rescans re-hash only what changed."""

    def __init__(self, limit: int = 200_000):
        self._c: dict = {}
        self.limit = limit

    def sha(self, path: Path, st) -> str:
        key = os.path.normcase(str(path))
        sig = (st.st_size, st.st_mtime_ns)
        hit = self._c.get(key)
        if hit and hit[0] == sig:
            return hit[1]
        digest = file_sha256(path)
        if len(self._c) > self.limit:
            self._c.clear()
        self._c[key] = (sig, digest)
        return digest


_default_cache = HashCache()


def build_manifest(root, tree: AppTree, cache: HashCache | None = None) -> dict:
    """{rel: {"sha256", "size", "mtime"}} of every file of the app under root."""
    cache = cache or _default_cache
    out = {}
    for rel, p, st in tree.walk(root):
        try:
            out[rel] = {"sha256": cache.sha(p, st), "size": st.st_size, "mtime": st.st_mtime}
        except OSError:
            continue
    return out


def quick_signature(root, tree: AppTree) -> str:
    h = hashlib.sha256()
    for rel, _p, st in tree.walk(root):
        h.update(f"{rel}\0{st.st_size}\0{st.st_mtime_ns}\n".encode("utf-8", "surrogatepass"))
    return h.hexdigest()


def manifest_hash(files: dict) -> str:
    h = hashlib.sha256()
    for rel in sorted(files, key=lambda r: r.casefold()):
        h.update(f"{rel.casefold()}\0{files[rel]['sha256']}\n".encode("utf-8", "surrogatepass"))
    return h.hexdigest()


def strip_meta(files: dict) -> dict:
    return {k: {"sha256": v["sha256"], "size": v["size"]} for k, v in files.items()}


def diff(old: dict | None, new: dict) -> tuple:
    """(changed_or_added, deleted) relative paths; case-only renames are a change, never a delete+add."""
    old = old or {}
    old_cf = {k.casefold(): k for k in old}
    new_cf = {k.casefold() for k in new}
    changed = []
    for rel, meta in new.items():
        o = old.get(rel) or old.get(old_cf.get(rel.casefold(), ""), None)
        if o is None or o.get("sha256") != meta.get("sha256") or rel not in old:
            changed.append(rel)
    deleted = [k for k in old if k.casefold() not in new_cf]
    return sorted(changed), sorted(deleted)


def classify(changed: list, deleted: list) -> str:
    """'web' (only web/), 'docs' (only tests/ or docs), 'code' (anything else)."""
    allp = list(changed) + list(deleted)
    if not allp:
        return "none"
    if all(p.lower().startswith("web/") for p in allp):
        return "web"
    if all(p.lower().startswith("tests/") or p.lower().endswith((".md", ".txt")) for p in allp):
        return "docs"
    return "code"


# ---- file copy helpers -------------------------------------------------------------------------------------------

def replace_retry(src, dst, retry_s: float = 10.0) -> None:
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


def remove_retry(path, retry_s: float = 10.0) -> None:
    end = time.monotonic() + retry_s
    delay = 0.05
    while True:
        try:
            os.remove(path)
            return
        except FileNotFoundError:
            return
        except PermissionError:
            try:
                os.chmod(path, _stat.S_IWRITE)
            except OSError:
                pass
            if time.monotonic() >= end:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.5)


def copy_files(src_root, dst_root, rels) -> int:
    src_root, dst_root = Path(src_root), Path(dst_root)
    n = 0
    for rel in rels:
        s = src_root / rel
        d = dst_root / rel
        d.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(s, d)
        n += 1
    return n


def write_via_tmp(src, dst, tmp_dir, mtime: float | None = None) -> None:
    """Copy src to a temp file in tmp_dir (same volume, outside the destination tree), set its mtime, then
    os.replace it into dst (retried up to 10 s on PermissionError)."""
    tmp_dir = Path(tmp_dir)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp = tmp_dir / f"{Path(dst).name}.{os.getpid()}.{time.monotonic_ns()}.hubpart"
    shutil.copyfile(src, tmp)
    if mtime is not None:
        os.utime(tmp, (mtime, mtime))
    else:
        st = os.stat(src)
        os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
    Path(dst).parent.mkdir(parents=True, exist_ok=True)
    try:
        replace_retry(tmp, dst)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def rmtree(path) -> None:
    def onerr(func, p, _exc):
        try:
            os.chmod(p, _stat.S_IWRITE)
            func(p)
        except OSError:
            pass
    if Path(path).exists():
        shutil.rmtree(path, onerror=onerr)


def tree_size(root) -> int:
    total = 0
    for dirpath, dirnames, filenames in os.walk(root):
        for f in filenames:
            try:
                total += os.stat(os.path.join(dirpath, f)).st_size
            except OSError:
                pass
    return total


def web_version(live) -> float:
    """The live folder's current _web_version: the newest mtime under web/ (0 when there is no web/)."""
    web = Path(live) / "web"
    best = 0.0
    if not web.is_dir():
        return best
    for dirpath, _dirs, files in os.walk(web):
        for f in files:
            try:
                best = max(best, os.stat(os.path.join(dirpath, f)).st_mtime)
            except OSError:
                pass
    return best


# ---- releases -----------------------------------------------------------------------------------------------------

class Releases:
    def __init__(self, ctx):
        self.ctx = ctx
        self.root = Path(ctx.paths.releases)
        self.mroot = Path(ctx.paths.manifests)

    def dir(self, app_id: str, rel: str) -> Path:
        return self.root / app_id / rel

    def manifest_path(self, app_id: str, rel: str) -> Path:
        return self.mroot / app_id / f"{rel}.json"

    def manifest(self, app_id: str, rel: str | None) -> dict | None:
        if not rel:
            return None
        m = self.ctx.state.read_json(self.manifest_path(app_id, rel))
        return m if isinstance(m, dict) else None

    def files(self, app_id: str, rel: str | None) -> dict | None:
        m = self.manifest(app_id, rel)
        return m.get("files") if m else None

    def exists(self, app_id: str, rel: str) -> bool:
        return self.manifest(app_id, rel) is not None and self.dir(app_id, rel).is_dir()

    def save_manifest(self, app_id: str, rel: str, files: dict, kind: str, deploy: str = "") -> dict:
        m = {"release": rel, "app": app_id, "at": time.time(), "kind": kind, "deploy": deploy,
             "files": strip_meta(files), "hash": manifest_hash(files)}
        self.ctx.state.write_json_atomic(self.manifest_path(app_id, rel), m, indent=None)
        return m

    def create_from(self, app_id: str, rel: str, src_root, files: dict, kind: str, deploy: str = "",
                    overlay: dict | None = None) -> Path:
        """Copy `files` from src_root (and `overlay` {rel: abs path} on top) into releases\\<id>\\<rel> through a temp
        folder, then save the manifest. Returns the release folder."""
        final = self.dir(app_id, rel)
        tmp = self.root / app_id / f".{rel}.partial"
        rmtree(tmp)
        tmp.mkdir(parents=True, exist_ok=True)
        src_root = Path(src_root)
        for r in files:
            s = (overlay or {}).get(r) or (src_root / r)
            d = tmp / r
            d.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(s, d)
        rmtree(final)
        os.replace(tmp, final)
        self.save_manifest(app_id, rel, files, kind, deploy)
        return final

    def list(self, app_id: str) -> list:
        d = self.root / app_id
        if not d.is_dir():
            return []
        return sorted((p.name for p in d.iterdir() if p.is_dir() and not p.name.startswith(".")),
                      key=lambda n: (self.dir(app_id, n).stat().st_mtime, n))

    def prune(self, app_id: str, keep_names=(), keep: int = 5) -> list:
        """Keep the newest `keep` releases (plus every name in keep_names). Returns the removed names."""
        names = self.list(app_id)
        keep_set = set(keep_names) | set(names[-keep:])
        removed = []
        for n in names:
            if n not in keep_set:
                rmtree(self.dir(app_id, n))
                try:
                    self.manifest_path(app_id, n).unlink()
                except OSError:
                    pass
                removed.append(n)
        d = self.root / app_id
        for p in d.glob(".*.partial") if d.is_dir() else []:
            rmtree(p)
        return removed


# ---- promote ------------------------------------------------------------------------------------------------------

class PromoteError(Exception):
    pass


class Promoter:
    """Journaled promote of a release folder into a live folder (spec 4.4 gate 13)."""

    def __init__(self, ctx, crash_after: int | None = None, before_touch=None):
        self.ctx = ctx
        self.crash_after = crash_after             # tests: raise after this many writes (a hub dying mid-promote)
        self.before_touch = before_touch           # tests: called right before the final web touch

    def begin(self, jid: str, *, app_id: str, live, release: str, release_dir, files: dict, prev_files: dict | None,
              kind: str, prev_release: str | None = None) -> dict:
        data = {"app": app_id, "live": str(live), "release": release, "release_dir": str(release_dir),
                "prev_release": prev_release, "files": strip_meta(files), "prev_files": strip_meta(prev_files or {}),
                "kind": kind, "phase": "begun", "web_mtime": web_version(live)}
        self.ctx.state.journal_begin(jid, data)
        return data

    def apply(self, jid: str) -> dict:
        """Write the journal's release into live (idempotent: a file that already has the right content is skipped).
        Returns {"written", "deleted", "web_touched"}."""
        j = self.ctx.state.journal_get(jid)
        if not isinstance(j, dict):
            raise PromoteError(f"no journal {jid}")
        live = Path(j["live"])
        rdir = Path(j["release_dir"])
        if not rdir.is_dir():
            raise PromoteError(f"release folder {rdir} is missing")
        files = j.get("files") or {}
        prev = j.get("prev_files") or {}
        tmp_dir = Path(self.ctx.paths.tmp) / "promote" / jid
        # before anything is overwritten or deleted: keep a copy of every live file that is NOT what the previous
        # release put there (an edit made on the server - e.g. by the app's own automatic fixer - not copied back yet)
        saved = self.save_server_edits(jid, j, live, files, prev)
        if saved:
            self.ctx.state.journal_update(jid, saved=sorted(set(saved) | set(j.get("saved") or [])))
        self.ctx.state.journal_update(jid, phase="writing")
        live.mkdir(parents=True, exist_ok=True)
        now = time.time()
        web_mtime = float(j.get("web_mtime") or 0.0) or now
        written = []
        order = sorted(files, key=lambda r: (r.lower().startswith("web/"), r.lower()))
        for rel in order:
            if protected(rel):
                raise PromoteError(f"refusing to write protected path {rel}")
            meta = files[rel]
            dst = live / rel
            try:
                if dst.is_file() and os.stat(dst).st_size == meta["size"] and file_sha256(dst) == meta["sha256"]:
                    continue
            except OSError:
                pass
            src = rdir / rel
            mt = web_mtime if rel.lower().startswith("web/") else now
            write_via_tmp(src, dst, tmp_dir, mtime=mt)
            written.append(rel)
            if self.crash_after is not None and len(written) >= self.crash_after:
                raise PromoteError("simulated crash mid-promote (test hook)")
        self.ctx.state.journal_update(jid, phase="deleting", written=written)
        keep_cf = {r.casefold() for r in files}
        deleted = []
        for rel in sorted(prev):
            if rel.casefold() in keep_cf or protected(rel):
                continue
            p = live / rel
            if p.is_file():
                remove_retry(p)
                deleted.append(rel)
                self._prune_empty(live, p.parent)
        touched = False
        all_changed = written + deleted + list(j.get("written") or [])
        if any(r.lower().startswith("web/") for r in all_changed) or j.get("web_changed"):
            self.ctx.state.journal_update(jid, phase="touching", web_changed=True)
            if self.before_touch:
                try:
                    self.before_touch(jid)
                except Exception:
                    _log.exception("before_touch hook failed")
            idx = live / "web" / "index.html"
            if idx.is_file():
                os.utime(idx, None)                     # the very last write: open pages swap once
                touched = True
        self.ctx.state.journal_update(jid, phase="promoted", deleted=deleted, web_touched=touched,
                                      promoted_at=time.time())
        rmtree(tmp_dir)
        return {"written": written, "deleted": deleted, "web_touched": touched, "saved": saved,
                "saved_dir": str(self.saved_dir(j.get("app") or "app", jid)) if saved else ""}

    def saved_dir(self, app_id: str, jid: str) -> Path:
        safe = "".join(c if c.isalnum() or c in "._-" else "_" for c in str(app_id))[:64] or "app"
        return Path(self.ctx.paths.state) / "overwritten" / safe / jid

    def save_server_edits(self, jid: str, j: dict, live: Path, files: dict, prev: dict) -> list:
        """Copy to state\\overwritten\\<app>\\<jid>\\<rel> every live file this promote would overwrite or delete whose
        content is not the previous release's (prev). Raises PromoteError (nothing written yet) if a copy fails."""
        prev_cf = {k.casefold(): v for k, v in prev.items()}
        keep_cf = {r.casefold() for r in files}
        todo = []
        for rel, meta in files.items():                              # overwritten
            if not protected(rel):
                todo.append((rel, meta))
        for rel in prev:                                             # deleted
            if rel.casefold() not in keep_cf and not protected(rel):
                todo.append((rel, None))
        out = []
        dest_root = self.saved_dir(j.get("app") or "app", jid)
        for rel, new_meta in todo:
            p = live / rel
            try:
                if not p.is_file():
                    continue
                size = os.stat(p).st_size
                sha = None
                if new_meta is not None and size == new_meta["size"]:
                    sha = file_sha256(p)
                    if sha == new_meta["sha256"]:
                        continue                                     # already the new content: not touched
                pm = prev_cf.get(rel.casefold())
                if pm is not None and size == pm.get("size"):
                    sha = sha or file_sha256(p)
                    if sha == pm.get("sha256"):
                        continue                                     # the previous release's file: nothing to keep
                dst = dest_root / rel
                if not dst.exists():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(p, dst)
                out.append(rel)
            except OSError as e:
                raise PromoteError(f"could not keep a copy of the server's own version of {rel} before replacing "
                                   f"it ({type(e).__name__}: {e})") from None
        if out:
            _log.warning("promote %s: %d live file(s) changed on the server were saved to %s before being replaced: %s",
                         jid, len(out), dest_root, ", ".join(sorted(out)[:10]))
            try:                                                     # keep the newest 30 per app
                old = sorted((d for d in dest_root.parent.iterdir() if d.is_dir()), key=lambda d: d.name)[:-30]
                for d in old:
                    rmtree(d)
            except OSError:
                pass
        return out

    @staticmethod
    def _prune_empty(live: Path, d: Path) -> None:
        live = live.resolve()
        while True:
            try:
                d = d.resolve()
            except OSError:
                return
            if d == live or live not in d.parents:
                return
            rel = d.relative_to(live).as_posix()
            if protected(rel):
                return
            try:
                d.rmdir()                               # only when empty
            except OSError:
                return
            d = d.parent


def read_json_file(path) -> dict | None:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
