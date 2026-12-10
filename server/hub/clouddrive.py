"""Home Cloud v2 cloud drive, hub side (addendum v2 H12, H12.8 routes, H19 hub parts). Unit U12.

The server (asus) holds everything; a PC keeps only what was created on it or what the owner chose to keep there
(H12.2 keep lists, enforced by Syncthing ignores on the PC; proven in tests\\u12_st_keep_real.py and written up in
KEEP-MECHANICS.md). This module is the app's window onto the server copy: it lists the real tree, serves files in
ranges, takes resumable uploads, makes folders, renames, deletes into the 30-day trash (.stversions, the same place
Syncthing's trashcan versioner puts what PCs delete), restores, answers "does the server have everything of this
entry?" (free up space, H12.4) and relays "keep on this PC" requests to that PC's agent (the v1 action channel, new
action "keep").

Routes (POSTs need X-HUB: 1; every route works through the gateway: GET/POST only, POST bodies <= 4 MiB, GET answers
<= 8 MiB, metadata in ETag/Last-Modified because the gateway passes no X-* response header):
  GET  /api/cloud/roots
  GET  /api/cloud/list?folder=apps|files&path=<dir>&device=<id or name, optional>
  GET  /api/cloud/stat?folder=&path=[&hash=1]
  GET  /api/cloud/file?folder=&path=&offset=&length=(<= 8 MiB)
  POST /api/cloud/upload/start   {folder, path, size, sha256, base_sha256|null, device?, mtime?}
  POST /api/cloud/upload/chunk?upload_id=&offset=      raw body <= 4 MiB
  POST /api/cloud/upload/finish  {upload_id}
  GET  /api/cloud/upload/status?upload_id=
  POST /api/cloud/mkdir   {folder, path, device?}
  POST /api/cloud/rename  {folder, path, to}            (to = the new path in the same folder; or {new_name})
  POST /api/cloud/delete  {folder, path, device?}       -> into <root>\\.stversions (30 days)
  GET  /api/cloud/deleted?folder=[&path=<prefix>]
  POST /api/cloud/restore {folder, ids:[...]} (or {folder, id})
  GET  /api/cloud/insync?folder=&path=&device=[&sequence=]
  GET  /api/cloud/keep[?device=]      POST /api/cloud/keep {device, folder, name, keep}
  POST /api/cloud/keep/report {device_id, keep:{apps:[...], files:[...]}}   (an agent whose report would be > 64 KiB)
  GET  /api/cloud/vaults              GET /api/cloud/jobs?id=
ctx.clouddrive is the CloudDrive object (vaults(), list(), insync(), ...). docs\\INTERFACES-v2-U12.md has the details.

Never served or changed: Syncthing's markers (.stfolder .stignore .stkeep .stglobalignore .stversions), everything a
mandatory ignore rule of that folder covers (ignore.mandatory_matcher), any folder named "data", .env files (except
.env.example/.env.sample), keys and sign-in files, .git, Syncthing/hub temp files, junctions and symbolic links, the
hub's engine-claim folder Files\\.server; Apps\\_server and SERVER-APPS.md are read-only (the hub writes them).
"""
from __future__ import annotations

import hashlib
import os
import queue
import re
import secrets as _secrets
import shutil
import threading
import time
from email.utils import formatdate
from pathlib import Path

from . import state as _state
from .ignore import FOLDER_KINDS, MARKERS, always_kept, mandatory_matcher, valid_keep_name
from .st import STError
from .stproc import untag_version_name
from .web import HttpError, json_body

FOLDERS = ("apps", "files")
LABELS = {"files": "Files", "apps": "Apps"}
MiB = 1024 * 1024
MAX_RANGE = 8 * MiB                 # GET /api/cloud/file answers at most this much (gateway buffers whole answers)
MAX_CHUNK = 4 * MiB                 # POST body limit (gateway MAX_BODY is 5 MB)
CHUNK_SIZE = 4 * MiB
SHA_LIST_MAX = 64 * MiB             # list/stat show sha256 for files up to this size (cached, computed off-thread)
SYNC_HASH_MAX = 64 * MiB            # hashed on the request thread at most this much (stat?hash=1, upload finish)
UPLOAD_MAX = 1 << 40                # 1 TiB
MIN_FREE_AFTER = 3 * 1024 ** 3      # an upload never leaves less than 3 GB free (as files.py)
LIST_MAX = 5000
ORIGIN_LOOKUPS_MAX = 300
DELETED_MAX = 2000
VERSIONS_DAYS = 30
MAX_REL = 1000
UPLOAD_STALE_S = 7 * 86400
UPLOAD_DONE_KEEP_S = 86400
SYNC_FINISH_FILES = 2000            # a delete/restore with more files finishes in a background job
KEEP_SYNC_S = 5.0
REQUEST_RETRY_S = 60.0
SENT_NO_ANSWER_S = 900.0            # an agent that took a keep action and did not answer in 15 min is asked again
HASH_QUEUE_MAX = 5000
HASH_CACHE_MAX = 50000
REPARSE = 0x400
NAME_SURROGATE = 0x20000000
DEVICE_ID_RE = re.compile(r"^[A-Z2-7]{7}(-[A-Z2-7]{7}){7}$")
SHA_RE = re.compile(r"^[0-9a-fA-F]{64}$")
UPLOAD_ID_RE = re.compile(r"^[0-9a-f]{24}$")
JOB_ID_RE = re.compile(r"^j-[0-9a-f]{12}$")
REQUEST_ID_RE = re.compile(r"^r-[0-9a-f]{12}$")
BAD_CHARS = re.compile(r'[<>:"|?*\x00-\x1f]')
RESERVED_NAMES = ({"con", "prn", "aux", "nul", "conin$", "conout$", "clock$"}
                  | {f"com{i}" for i in range(10)} | {f"lpt{i}" for i in range(10)}
                  | {f"com{c}" for c in "¹²³"} | {f"lpt{c}" for c in "¹²³"})
DENY_EXT = (".pem", ".key", ".pfx", ".p12", ".ppk", ".kdbx")
DENY_NAMES = {"hanko.json", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "secrets", "secrets.json",
              "credentials.json", "token.json", "tokens.json", "gateway.json"}
HUB_HIDDEN = {"files": {".server"}, "apps": set()}            # the engine-claim channel: never listed or touched
HUB_READONLY = {"files": set(), "apps": {"_server", "server-apps.md"}}
TEMP_SUFFIXES = (".hubpart", ".hubtmp")


# ---- pure helpers ----------------------------------------------------------------------------------------------------

def split_rel(rel) -> list:
    """Validate a folder-relative path (from the app or an agent) and return its parts. Raises HttpError(400)."""
    if rel is None or rel == "":
        return []
    if not isinstance(rel, str):
        raise HttpError(400, "path must be text")
    if len(rel) > MAX_REL:
        raise HttpError(400, "path is too long")
    if rel[0] in "/\\":
        raise HttpError(400, "absolute and network (UNC) paths are not allowed")
    if BAD_CHARS.search(rel):
        raise HttpError(400, "path contains a character that is not allowed (: * ? \" < > | or a control character)")
    parts = rel.replace("\\", "/").split("/")
    if len(parts) > 1 and parts[-1] == "":
        parts.pop()
    for p in parts:
        if p in ("", ".", ".."):
            raise HttpError(400, "empty, '.' and '..' path parts are not allowed")
        if p != p.rstrip(" ."):
            raise HttpError(400, "names may not end with a dot or a space")
        if len(p) > 255:
            raise HttpError(400, "a name is longer than 255 characters")
        if p.split(".")[0].rstrip(" ").lower() in RESERVED_NAMES:
            raise HttpError(400, f"'{p}' is a reserved Windows device name")
    return parts


def deny(kind: str, parts: list, write: bool = False):
    """(http status, reason) when a path may not be listed/served/changed through the cloud API, else (0, "")."""
    if not parts:
        return 0, ""
    low = [p.lower() for p in parts]
    if low[0] in MARKERS:
        return 404, "not found"
    if low[0] in HUB_HIDDEN.get(kind, set()):
        return 403, "this folder belongs to the server itself"
    for n in low:
        if n == "data":
            return 403, "folders named 'data' hold app secrets and account state; they are never shown here"
        if n == ".git":
            return 403, ".git folders are not shown"
        if n.startswith(".env") and n not in (".env.example", ".env.sample"):
            return 403, ".env files hold secrets and are not shown"
        if n.endswith(DENY_EXT) or n in DENY_NAMES or n.startswith(("id_rsa", "id_ed25519")):
            return 403, "key and sign-in files are not shown"
        if n.startswith("~syncthing~") or (n.startswith(".syncthing.") and n.endswith(".tmp")):
            return 403, "Syncthing's temporary files are not shown"
        if n.endswith(TEMP_SUFFIXES):
            return 403, "temporary upload files are not shown"
    m = mandatory_matcher(kind).match("/".join(parts))
    if m.ignored:
        return 403, f"this is never synced (rule {m.pattern})"
    if write and low[0] in HUB_READONLY.get(kind, set()):
        return 403, "this is written by the server only"
    return 0, ""


def norm(p) -> str:
    return os.path.normcase(os.path.abspath(str(p))).rstrip("\\/")


def inside(child: str, parent: str) -> bool:
    return child == parent or child.startswith(parent + os.sep)


def lstat(p):
    try:
        return os.lstat(p)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:
        return None


def is_link(st) -> bool:
    """A junction / symlink / other name-surrogate reparse point."""
    if st is None:
        return False
    return bool(getattr(st, "st_file_attributes", 0) & REPARSE) and bool(getattr(st, "st_reparse_tag", 0)
                                                                         & NAME_SURROGATE)


def is_reparse(st) -> bool:
    return bool(st is not None and getattr(st, "st_file_attributes", 0) & REPARSE)


def safe_label(text: str, limit: int = 40) -> str:
    """A computer name as it may appear inside a file name."""
    s = "".join(ch for ch in str(text or "") if ch >= " " and ch not in '<>:"/\\|?*')
    s = re.sub(r"\s+", " ", s).strip().rstrip(". ")[:limit].rstrip(". ")
    return s or "another computer"


def conflict_name(name: str, pc: str, when: float | None = None) -> str:
    """H12.7: '<name> (conflict from <pc> <yyyy-mm-dd hh.mm>).<ext>'."""
    t = time.localtime(time.time() if when is None else when)
    stamp = time.strftime("%Y-%m-%d %H.%M", t)
    stem, ext = os.path.splitext(name)
    if not stem:                                  # ".bashrc"-like names: the whole name is the stem
        stem, ext = name, ""
    return f"{stem} (conflict from {safe_label(pc)} {stamp}){ext}"


def sha256_file(path, stop: threading.Event | None = None) -> str | None:
    """sha256 (lower-case hex) of a file, or None when it changed while being read / the hub is stopping."""
    try:
        st1 = os.stat(path)
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            while True:
                if stop is not None and stop.is_set():
                    return None
                b = fh.read(MiB)
                if not b:
                    break
                h.update(b)
        st2 = os.stat(path)
    except OSError:
        return None
    if (st1.st_size, st1.st_mtime_ns) != (st2.st_size, st2.st_mtime_ns):
        return None
    return h.hexdigest()


def etag_for(size: int, mtime_ns: int, sha: str | None) -> str:
    """Strong ETag carrying the metadata the gateway would otherwise drop:
    '"sha256-<hex>-<size>"' when the sha256 is known, else '"size-<size>-<mtime_ns>"'."""
    return f'"sha256-{sha}-{size}"' if sha else f'"size-{size}-{mtime_ns}"'


def _now() -> float:
    return time.time()


class Target:
    """A resolved, checked path inside a cloud folder."""

    def __init__(self, folder: str, kind: str, parts: list, path: Path, base: Path):
        self.folder, self.kind, self.parts, self.path, self.base = folder, kind, parts, path, base
        self.rel = "/".join(parts)
        st = lstat(path)
        self.st = st
        self.exists = st is not None
        self.is_dir = bool(self.exists and path.is_dir())

    @property
    def top(self) -> str:
        return self.parts[0] if self.parts else ""


# ---- sha256 cache ------------------------------------------------------------------------------------------------

class HashCache:
    """sha256 per file, valid while (size, mtime_ns) are unchanged. Kept in state\\clouddrive\\sha256.json."""

    def __init__(self, file: Path):
        self.file = Path(file)
        self._d: dict = {}
        self._lock = threading.Lock()
        self.dirty = False
        data = _state.read_json(self.file, default={}) or {}
        ent = data.get("entries") if isinstance(data, dict) else None
        if isinstance(ent, dict):
            for k, v in list(ent.items())[-HASH_CACHE_MAX:]:
                if isinstance(v, list) and len(v) == 3 and SHA_RE.match(str(v[2])):
                    self._d[k] = (int(v[0]), int(v[1]), str(v[2]).lower())

    def get(self, path, st) -> str | None:
        with self._lock:
            v = self._d.get(norm(path))
        if v and st is not None and v[0] == st.st_size and v[1] == st.st_mtime_ns:
            return v[2]
        return None

    def put(self, path, st, sha: str) -> None:
        with self._lock:
            self._d[norm(path)] = (int(st.st_size), int(st.st_mtime_ns), sha.lower())
            if len(self._d) > HASH_CACHE_MAX:
                for k in list(self._d)[:len(self._d) - HASH_CACHE_MAX]:
                    self._d.pop(k, None)
            self.dirty = True

    def save(self) -> None:
        with self._lock:
            if not self.dirty:
                return
            data = {"schema": 1, "entries": {k: list(v) for k, v in self._d.items()}}
            self.dirty = False
        _state.write_json_atomic(self.file, data, indent=None)


# ---- the cloud drive ---------------------------------------------------------------------------------------------

class CloudDrive:
    def __init__(self, ctx):
        self.ctx = ctx
        self.log = ctx.logger("clouddrive")
        self.dir = Path(ctx.paths.state) / "clouddrive"
        self.uploads = Path(ctx.paths.tmp) / "uploads" / "cloud"
        self.staging = Path(ctx.paths.tmp) / "clouddrive"
        self.hashes = HashCache(self.dir / "sha256.json")
        self._hashq: queue.Queue = queue.Queue(maxsize=HASH_QUEUE_MAX)
        self._queued: set = set()
        self._locks: dict = {}
        self._guard = threading.Lock()
        self._jobs: dict = {}
        self._hashers: dict = {}             # upload id -> (hashlib object, bytes hashed)
        self._origin_cache: dict = {}
        self._names_cache = (0.0, {})
        self._vdir_cache: dict = {}
        self._origins_lock = threading.Lock()
        self._private_cache = None

    # -- small infrastructure --
    def lock(self, key: str) -> threading.RLock:
        with self._guard:
            lk = self._locks.get(key)
            if lk is None:
                lk = self._locks[key] = threading.RLock()
            return lk

    def root(self, folder) -> Path:
        if folder not in FOLDERS:
            raise HttpError(404, "no such cloud folder (use apps or files)")
        p = Path(self.ctx.paths.apps_ws if folder == "apps" else self.ctx.paths.files_ws)
        if not p.is_dir():
            raise HttpError(404, f"the cloud folder {LABELS[folder]} does not exist on the server yet")
        return Path(os.path.realpath(str(p)))

    def resolve(self, folder, rel, *, write: bool = False) -> Target:
        if folder not in FOLDERS:
            raise HttpError(404, "no such cloud folder (use apps or files)")
        kind = FOLDER_KINDS[folder]
        parts = split_rel(rel)
        code, why = deny(kind, parts, write)
        if code:
            raise HttpError(code, why)
        base = self.root(folder)
        cur = base
        for i, name in enumerate(parts):
            cur = cur / name
            st = lstat(cur)
            if st is None:
                break
            if is_reparse(st):
                raise HttpError(403, "links (junctions and symbolic links) are not followed")
            if i < len(parts) - 1 and not cur.is_dir():
                raise HttpError(404, "not a folder: " + "/".join(parts[:i + 1]))
        full = base.joinpath(*parts) if parts else base
        real = os.path.realpath(str(full))
        if not inside(norm(real), norm(base)):
            raise HttpError(403, "that path leads outside the folder")
        real_parts = [x for x in os.path.relpath(real, str(base)).replace("\\", "/").split("/") if x not in ("", ".")]
        if len(real_parts) != len(parts):
            raise HttpError(400, "that path can't be used")
        if [x.lower() for x in real_parts] != [x.lower() for x in parts]:
            code, why = deny(kind, real_parts, write)          # an 8.3 alias must not dodge the name rules
            if code:
                raise HttpError(code, why)
        if parts:
            # the names as they are on disk (8.3 aliases resolved); the last name keeps the caller's spelling when it
            # differs only in upper/lower case (a case-only rename)
            last = parts[-1] if parts[-1].lower() == real_parts[-1].lower() else real_parts[-1]
            parts = real_parts[:-1] + [last]
        if self.is_private(real):
            raise HttpError(403, "this folder is private to the server")
        return Target(folder, kind, parts, base.joinpath(*parts) if parts else base, base)

    def private_dirs(self) -> list:
        """The hub's own folders, AppData and gateway.json, as hub.files defines them (normalised; cached 60 s)."""
        c = self._private_cache
        if c and _now() - c[0] < 60:
            return c[1]
        try:
            from . import files as _files
            dirs = _files.Files.private_dirs(self)
        except Exception:                               # hub.files is another unit's module: fall back to the basics
            p = self.ctx.paths
            dirs = [norm(x) for x in (p.secrets, p.state, p.tmp, p.logs, p.trash)]
            for k in ("LOCALAPPDATA", "APPDATA"):
                if os.environ.get(k):
                    dirs.append(norm(os.environ[k]))
        self._private_cache = (_now(), dirs)
        return dirs

    def is_private(self, full) -> bool:
        n = norm(full)
        return any(inside(n, d) for d in self.private_dirs())

    def versions_dir(self, folder) -> Path:
        """<root>\\.stversions, or the folder's versioning fsPath when Syncthing has one configured."""
        base = self.root(folder)
        c = self._vdir_cache.get(folder)
        if c and _now() - c[0] < 60:
            return c[1]
        p = base / ".stversions"
        st = getattr(self.ctx, "st", None)
        if st is not None and getattr(st, "enabled", True):
            try:
                cfg = st.folder(folder) or {}
                fs_path = str((cfg.get("versioning") or {}).get("fsPath") or "")
                if fs_path:
                    q = Path(fs_path)
                    p = q if q.is_absolute() else base / q
            except (STError, OSError, ValueError):
                pass
        self._vdir_cache[folder] = (_now(), p)
        return p

    def _staging_for(self, base: Path, tag: str) -> Path:
        """A staging folder on the same volume as `base` (so every move is an atomic rename): ServerHub\\tmp\\clouddrive
        normally; inside the cloud root as '.hub-<tag>.hubtmp' (ignored by every template) when tmp is elsewhere."""
        s = self.staging / tag
        s.mkdir(parents=True, exist_ok=True)
        try:
            if os.stat(s).st_dev == os.stat(base).st_dev:
                return s
        except OSError:
            pass
        try:
            s.rmdir()
        except OSError:
            pass
        s = base / f".hub-{tag}.hubtmp"
        s.mkdir(parents=True, exist_ok=True)
        return s

    @staticmethod
    def _replace(src, dst, wait_s: float = 5.0) -> None:
        end = _now() + wait_s
        while True:
            try:
                os.replace(src, dst)
                return
            except PermissionError:
                if _now() > end:
                    raise HttpError(409, "the file or folder is in use on the server; try again in a moment")
                time.sleep(0.2)

    def _make_parents(self, t: Target) -> None:
        parent = t.path.parent
        if parent.is_dir():
            return
        base = norm(t.base)
        missing = []
        p = parent
        while lstat(p) is None:
            if not inside(norm(p), base):
                raise HttpError(403, "that path leads outside the folder")
            missing.append(p)
            p = p.parent
        if is_reparse(lstat(p)):
            raise HttpError(403, "links (junctions and symbolic links) are not followed")
        if not p.is_dir():
            raise HttpError(409, "a file is in the way of that folder path")
        for d in reversed(missing):
            os.mkdir(d)

    # -- devices, keep lists, names --
    def _devices(self) -> dict:
        pg = getattr(self.ctx, "pairing", None)
        if pg is not None:
            try:
                return pg.devices()
            except Exception:                                   # pairing is another module: never fail a listing
                self.log.exception("pairing.devices failed")
        d = self.ctx.state.read_json(self.ctx.paths.devices_json, default={}) or {}
        devs = d.get("devices") if isinstance(d, dict) else None
        return {k: v for k, v in (devs or {}).items() if isinstance(v, dict) and DEVICE_ID_RE.match(str(k))}

    def resolve_device(self, ref, devs: dict | None = None) -> str | None:
        ref = str(ref or "").strip()
        if not ref:
            return None
        devs = devs if devs is not None else self._devices()
        up = ref.upper()
        if up in devs:
            return up
        for dev, rec in devs.items():
            if str(rec.get("name") or "").lower() == ref.lower() or str(rec.get("computer") or "").lower() == ref.lower():
                return dev
        return None

    @staticmethod
    def shares(rec: dict, folder: str) -> bool:
        f = rec.get("folders")
        if isinstance(f, dict):
            return bool(f.get(folder))
        if isinstance(f, list):
            return folder in f
        return False

    @staticmethod
    def keep_of(rec: dict, folder: str):
        """(mode, lowercase names): mode "list" (a v2 agent's keep list) or "all" (no list known: a v1 PC, which
        syncs everything)."""
        k = rec.get("keep") if isinstance(rec.get("keep"), dict) else {}
        lst = k.get(folder)
        if isinstance(lst, list):
            return "list", {str(x).lower() for x in lst if isinstance(x, str)}
        return "all", set()

    def kept_on(self, folder: str, top: str, devs: dict | None = None) -> list:
        """Names of the PCs that keep top-level entry `top` of `folder`."""
        devs = devs if devs is not None else self._devices()
        always = {x.lower() for x in always_kept(FOLDER_KINDS[folder])}
        out = []
        for dev, rec in devs.items():
            if not self.shares(rec, folder):
                continue
            mode, names = self.keep_of(rec, folder)
            if mode == "all" or top.lower() in names or top.lower() in always:
                out.append(str(rec.get("name") or dev[:7]))
        return sorted(out, key=str.lower)

    def short_names(self) -> dict:
        """{7-char device id: name} for every known device, our own as "server" (cached 30 s)."""
        t, m = self._names_cache
        if _now() - t < 30 and m:
            return m
        m = {}
        st = getattr(self.ctx, "st", None)
        try:
            if st is not None and getattr(st, "enabled", True):
                for d in st.devices() or []:
                    did = str(d.get("deviceID") or "")
                    if did:
                        m[did[:7]] = str(d.get("name") or did[:7])
                m[str(st.my_id())[:7]] = "server"
        except (STError, OSError):
            pass
        for dev, rec in self._devices().items():
            m[dev[:7]] = str(rec.get("name") or dev[:7])
        self._names_cache = (_now(), m)
        return m

    # -- origins --
    def _origins(self) -> dict:
        d = self.ctx.state.read_json(self.dir / "origins.json", default={}) or {}
        return d if isinstance(d, dict) else {}

    def set_origin(self, folder: str, top: str, who: str, only_if_new: bool = True) -> None:
        if not top or folder not in FOLDERS:
            return
        key = top.lower()

        def f(d):
            d = d if isinstance(d, dict) else {}
            m = d.setdefault(folder, {})
            if only_if_new and key in m:
                return d
            m[key] = {"name": top, "origin": str(who)[:64], "at": int(_now())}
            if len(m) > 20000:
                for k in list(m)[:len(m) - 20000]:
                    m.pop(k, None)
            return d
        with self._origins_lock:
            self.ctx.state.update_json(self.dir / "origins.json", f, default={})

    def move_origin(self, folder: str, old_top: str, new_top: str) -> None:
        def f(d):
            d = d if isinstance(d, dict) else {}
            m = d.setdefault(folder, {})
            rec = m.pop(old_top.lower(), None)
            if rec is not None:
                rec["name"] = new_top
                m[new_top.lower()] = rec
            return d
        with self._origins_lock:
            self.ctx.state.update_json(self.dir / "origins.json", f, default={})

    def on_item(self, folder, path, action, device, t) -> None:
        """Syncthing change events: the first time a top-level entry appears, remember which computer made it."""
        if folder not in FOLDERS or action == "deleted" or not path:
            return
        top = str(path).replace("\\", "/").split("/")[0]
        if not top or top.lower() in MARKERS:
            return
        known = self._origins().get(folder) or {}
        if top.lower() in known:
            return
        who = "server" if device == "local" else self.short_names().get(str(device)[:7], str(device)[:7])
        self.set_origin(folder, top, who)

    def origin_of(self, folder: str, rel: str, st, budget: list, registry: dict) -> str | None:
        parts = rel.split("/")
        if len(parts) == 1:
            rec = registry.get(parts[0].lower())
            if isinstance(rec, dict) and rec.get("origin"):
                return str(rec["origin"])
        key = (folder, rel.lower(), getattr(st, "st_mtime_ns", 0), getattr(st, "st_size", 0))
        if key in self._origin_cache:
            return self._origin_cache[key]
        if budget[0] <= 0:
            return None
        budget[0] -= 1
        stc = getattr(self.ctx, "st", None)
        if stc is None or not getattr(stc, "enabled", True):
            return None
        try:
            info = stc.get("/rest/db/file", {"folder": folder, "file": rel}) or {}
        except (STError, OSError):
            return None
        g = info.get("global") if isinstance(info, dict) else None
        by = str((g or {}).get("modifiedBy") or "")
        name = self.short_names().get(by[:7]) if by else None
        if len(self._origin_cache) > 20000:
            self._origin_cache.clear()
        self._origin_cache[key] = name
        return name

    # -- hashing --
    def known_sha(self, path, st) -> str | None:
        return self.hashes.get(path, st)

    def want_sha(self, path) -> None:
        k = norm(path)
        if k in self._queued:
            return
        try:
            self._hashq.put_nowait(str(path))
            self._queued.add(k)
        except queue.Full:
            pass

    def sha_now(self, path) -> str | None:
        """sha256 from the cache, else computed now (callers keep this to files <= SYNC_HASH_MAX or background
        threads)."""
        st = lstat(path)
        if st is None:
            return None
        sha = self.hashes.get(path, st)
        if sha:
            return sha
        sha = sha256_file(path, self.ctx.stopping)
        if sha:
            st2 = lstat(path)
            if st2 is not None and (st2.st_size, st2.st_mtime_ns) == (st.st_size, st.st_mtime_ns):
                self.hashes.put(path, st2, sha)
        return sha

    def hash_loop(self) -> None:
        while not self.ctx.stopping.is_set():
            try:
                p = self._hashq.get(timeout=1.0)
            except queue.Empty:
                continue
            self._queued.discard(norm(p))
            try:
                if Path(p).is_file():
                    self.sha_now(p)
            except Exception:
                self.log.exception("hashing %s failed", p)

    # -- roots / list / stat --
    def roots(self) -> dict:
        out = []
        for f in ("files", "apps"):
            p = Path(self.ctx.paths.files_ws if f == "files" else self.ctx.paths.apps_ws)
            out.append({"id": f, "label": LABELS[f], "exists": p.is_dir(), "kind": FOLDER_KINDS[f]})
        return {"roots": out, "max_range": MAX_RANGE, "chunk_size": CHUNK_SIZE, "versions_days": VERSIONS_DAYS}

    def _entry(self, t_folder: str, rel: str, name: str, path: Path, st, devs, budget, registry, top_kept) -> dict:
        is_dir = bool(st is not None and (st.st_mode & 0o170000) == 0o040000)
        rec = {"name": name, "type": "dir" if is_dir else "file", "size": None if is_dir else int(st.st_size),
               "mtime": int(st.st_mtime), "deleted": False, "obsidian_vault": False}
        if is_dir:
            ob = lstat(path / ".obsidian")
            rec["obsidian_vault"] = bool(ob is not None and not is_reparse(ob) and (path / ".obsidian").is_dir())
        else:
            sha = self.known_sha(path, st) if st.st_size <= SHA_LIST_MAX else None
            if sha:
                rec["sha256"] = sha
            elif st.st_size <= SHA_LIST_MAX:
                self.want_sha(path)
        rec["kept_on"] = top_kept if top_kept is not None else self.kept_on(t_folder, name, devs)
        rec["origin"] = self.origin_of(t_folder, rel, st, budget, registry)
        return rec

    def list(self, folder, rel, device=None) -> dict:
        t = self.resolve(folder, rel)
        if not t.exists:
            raise HttpError(404, "not found")
        if not t.is_dir:
            raise HttpError(400, "not a folder")
        devs = self._devices()
        dev = self.resolve_device(device, devs) if device else None
        if device and dev is None:
            raise HttpError(404, "unknown computer")
        registry = self._origins().get(folder) or {}
        budget = [ORIGIN_LOOKUPS_MAX]
        top_kept = self.kept_on(folder, t.top, devs) if t.parts else None
        entries, truncated = [], False
        try:
            it = os.scandir(t.path)
        except PermissionError:
            raise HttpError(403, "Windows refused to open that folder")
        priv = self.private_dirs()
        with it:
            for e in it:
                parts = t.parts + [e.name]
                if deny(t.kind, parts)[0]:
                    continue
                n = norm(e.path)
                if any(inside(n, d) for d in priv):
                    continue
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                if is_reparse(st):
                    continue
                if len(entries) >= LIST_MAX:
                    truncated = True
                    break
                entries.append(self._entry(folder, "/".join(parts), e.name, Path(e.path), st, devs, budget, registry,
                                           top_kept))
        entries.sort(key=lambda r: (r["type"] != "dir", r["name"].casefold()))
        out = {"folder": folder, "path": t.rel, "entries": entries, "truncated": truncated,
               "kept_on": top_kept, "label": LABELS[folder]}
        if dev:
            rec = devs.get(dev) or {}
            mode, names = self.keep_of(rec, folder)
            always = {x.lower() for x in always_kept(FOLDER_KINDS[folder])}
            name = str(rec.get("name") or dev[:7])
            for r in entries:
                top = t.top or r["name"]
                r["kept_here"] = bool(self.shares(rec, folder) and (mode == "all" or top.lower() in names
                                                                    or top.lower() in always))
            out["device"] = {"id": dev, "name": name, "shares": self.shares(rec, folder), "keep_mode": mode,
                             "kept": (None if not t.parts else bool(self.shares(rec, folder) and (
                                 mode == "all" or t.top.lower() in names or t.top.lower() in always)))}
        return out

    def stat(self, folder, rel, want_hash: bool = False) -> dict:
        t = self.resolve(folder, rel)
        if not t.exists:
            raise HttpError(404, "not found")
        st = t.st
        out = {"folder": folder, "path": t.rel, "type": "dir" if t.is_dir else "file",
               "size": None if t.is_dir else int(st.st_size), "mtime": int(st.st_mtime),
               "mtime_ns": int(st.st_mtime_ns), "kept_on": self.kept_on(folder, t.top) if t.parts else [],
               "obsidian_vault": bool(t.is_dir and (t.path / ".obsidian").is_dir()), "sha256": None,
               "sha256_pending": False}
        if not t.is_dir:
            sha = self.known_sha(t.path, st)
            if not sha and want_hash and st.st_size <= SYNC_HASH_MAX:
                sha = self.sha_now(t.path)
            if not sha and want_hash:
                self.want_sha(t.path)
                out["sha256_pending"] = True
            out["sha256"] = sha
            out["etag"] = etag_for(int(st.st_size), int(st.st_mtime_ns), sha)
        return out

    # -- download (ranges) --
    def read_range(self, folder, rel, offset, length):
        t = self.resolve(folder, rel)
        if not t.exists:
            raise HttpError(404, "not found")
        if t.is_dir:
            raise HttpError(400, "that is a folder")
        size = int(t.st.st_size)
        if offset < 0 or offset > size:
            raise HttpError(416, "offset is past the end of the file", size=size)
        if length is None:
            length = min(MAX_RANGE, size - offset)
        if length < 0:
            raise HttpError(400, "length must be >= 0")
        if length > MAX_RANGE:
            raise HttpError(400, f"length may be at most {MAX_RANGE} bytes (8 MiB); ask in parts", max=MAX_RANGE)
        length = min(length, size - offset)
        try:
            with open(t.path, "rb") as fh:
                fh.seek(offset)
                data = fh.read(length)
        except PermissionError:
            raise HttpError(409, "the file is in use on the server; try again in a moment")
        st2 = lstat(t.path)
        if st2 is None or (st2.st_size, st2.st_mtime_ns) != (t.st.st_size, t.st.st_mtime_ns):
            raise HttpError(409, "the file changed on the server while it was read; start again", changed=True)
        sha = self.known_sha(t.path, st2)
        if not sha:
            self.want_sha(t.path)
        hdr = {"ETag": etag_for(size, int(st2.st_mtime_ns), sha),
               "Last-Modified": formatdate(st2.st_mtime, usegmt=True),
               "X-Total-Size": str(size), "X-Offset": str(offset), "X-Length": str(len(data))}
        if sha:
            hdr["X-SHA256"] = sha
        return 200, data, "application/octet-stream", hdr

    # -- uploads --
    def _meta_path(self, uid: str) -> Path:
        return self.uploads / f"{uid}.json"

    def _part_path(self, uid: str) -> Path:
        return self.uploads / f"{uid}.hubpart"

    def _read_meta(self, uid) -> dict:
        uid = str(uid or "")
        if not UPLOAD_ID_RE.match(uid):
            raise HttpError(400, "bad upload_id")
        m = _state.read_json(self._meta_path(uid), default=None)
        if not isinstance(m, dict):
            raise HttpError(404, "this upload is not known (any more); start it again")
        return m

    def device_label(self, device) -> tuple:
        """(device id or None, a name for conflict copies and origins)."""
        if not device:
            return None, "browser"
        devs = self._devices()
        dev = self.resolve_device(device, devs)
        if dev is None:
            raise HttpError(404, "unknown computer")
        return dev, str(devs[dev].get("name") or dev[:7])

    def upload_start(self, body: dict) -> dict:
        folder = body.get("folder")
        t = self.resolve(folder, body.get("path"), write=True)
        if not t.parts:
            raise HttpError(400, "a file name is required")
        if t.is_dir:
            raise HttpError(409, "a folder with that name exists")
        size = body.get("size")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0 or size > UPLOAD_MAX:
            raise HttpError(400, "size must be a whole number of bytes")
        sha = str(body.get("sha256") or "")
        if not SHA_RE.match(sha):
            raise HttpError(400, "sha256 must be 64 hex characters")
        base = body.get("base_sha256")
        if base is not None and (not isinstance(base, str) or not SHA_RE.match(base)):
            raise HttpError(400, "base_sha256 must be 64 hex characters or null")
        mtime = body.get("mtime")
        if mtime is not None:
            if not isinstance(mtime, (int, float)) or isinstance(mtime, bool) or not (315532800 <= mtime <= _now() + 86400):
                raise HttpError(400, "mtime must be seconds since 1970 (1980 or later, not in the future)")
        dev, pc = self.device_label(body.get("device"))
        # resume: the same file to the same place again -> the same upload
        if self.uploads.is_dir():
            for m in self.uploads.glob("*.json"):
                old = _state.read_json(m, default=None)
                if (isinstance(old, dict) and old.get("state") == "receiving" and old.get("folder") == folder
                        and str(old.get("path", "")).lower() == t.rel.lower() and old.get("size") == size
                        and old.get("sha256") == sha.lower() and old.get("base_sha256") == (base.lower() if base else None)
                        and old.get("device") == dev):
                    part = self._part_path(old["id"])
                    pst = lstat(part)
                    if pst is None:
                        with open(part, "wb"):
                            pass
                        self._hashers[old["id"]] = (hashlib.sha256(), 0)
                    have = int(pst.st_size) if pst is not None else 0
                    if have != int(old.get("received") or 0):
                        old["received"] = have
                        _state.write_json_atomic(m, old)
                    return {"ok": True, "upload_id": old["id"], "chunk_size": CHUNK_SIZE, "received": have,
                            "resumed": True}
        try:
            free = shutil.disk_usage(str(t.base)).free
        except OSError:
            free = None
        if free is not None and size > max(0, free - MIN_FREE_AFTER):
            raise HttpError(507, f"not enough free space on the server for this file ({size / 1024 ** 3:.1f} GB; "
                                 f"{free / 1024 ** 3:.1f} GB free, 3 GB must stay free)")
        uid = _secrets.token_hex(12)
        self.uploads.mkdir(parents=True, exist_ok=True)
        meta = {"id": uid, "state": "receiving", "folder": folder, "path": t.rel, "size": size, "sha256": sha.lower(),
                "base_sha256": base.lower() if base else None, "device": dev, "pc": pc, "mtime": mtime,
                "received": 0, "created": _now(), "updated": _now()}
        with open(self._part_path(uid), "wb"):
            pass
        _state.write_json_atomic(self._meta_path(uid), meta)
        self._hashers[uid] = (hashlib.sha256(), 0)
        self.log.info("upload %s started: %s/%s (%d bytes) from %s", uid, folder, t.rel, size, pc)
        return {"ok": True, "upload_id": uid, "chunk_size": CHUNK_SIZE, "received": 0, "resumed": False}

    def upload_chunk(self, uid, offset: int, data: bytes) -> dict:
        with self.lock("upload:" + str(uid)):
            meta = self._read_meta(uid)
            if meta.get("state") != "receiving":
                raise HttpError(409, "this upload is already finished", state=meta.get("state"))
            part = self._part_path(meta["id"])
            pst = lstat(part)
            have = int(pst.st_size) if pst is not None else 0
            if pst is None:
                raise HttpError(409, "the server lost the partial upload; start it again", received=0)
            if offset != have:
                raise HttpError(409, f"the server has {have} bytes of this upload; continue from there", received=have)
            if not data:
                raise HttpError(400, "empty chunk")
            if len(data) > MAX_CHUNK:
                raise HttpError(413, "a chunk may be at most 4 MiB")
            if have + len(data) > int(meta["size"]):
                raise HttpError(400, "this chunk goes past the announced size")
            with open(part, "ab") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            h = self._hashers.get(meta["id"])
            if h is not None and h[1] == have:
                h[0].update(data)
                self._hashers[meta["id"]] = (h[0], have + len(data))
            else:
                self._hashers.pop(meta["id"], None)          # resumed after a restart: verified from the file
            meta["received"] = have + len(data)
            meta["updated"] = _now()
            _state.write_json_atomic(self._meta_path(meta["id"]), meta)
            return {"ok": True, "received": meta["received"], "size": meta["size"]}

    def upload_status(self, uid) -> dict:
        meta = self._read_meta(uid)
        out = {k: meta.get(k) for k in ("id", "state", "folder", "path", "size", "received", "result", "error")}
        out["upload_id"] = out.pop("id")
        return out

    def upload_finish(self, uid) -> tuple:
        with self.lock("upload:" + str(uid)):
            meta = self._read_meta(uid)
            st = meta.get("state")
            if st == "done":
                return 200, dict(meta.get("result") or {}, ok=True)
            if st == "failed":
                raise HttpError(409, str(meta.get("error") or "the upload failed"), state="failed")
            if st == "verifying":
                return 202, {"ok": True, "state": "verifying", "upload_id": meta["id"]}
            part = self._part_path(meta["id"])
            pst = lstat(part)
            have = int(pst.st_size) if pst is not None else -1
            if have != int(meta["size"]):
                raise HttpError(409, f"the upload is not complete ({max(have, 0)} of {meta['size']} bytes)",
                                received=max(have, 0))
            h = self._hashers.get(meta["id"])
            in_step = h is not None and h[1] == have
            if (not in_step and have > SYNC_HASH_MAX) or self._dest_needs_hashing(meta):
                meta["state"] = "verifying"
                _state.write_json_atomic(self._meta_path(meta["id"]), meta)
                self.ctx.spawn(f"clouddrive-verify-{meta['id'][:6]}", self._finish_bg, meta["id"])
                return 202, {"ok": True, "state": "verifying", "upload_id": meta["id"]}
            sha = h[0].hexdigest() if in_step else sha256_file(part)
            return 200, self._place(meta, sha)

    def _dest_needs_hashing(self, meta: dict) -> bool:
        """True when the file the upload lands on is big and its sha256 is not known yet (hashed off the request)."""
        try:
            t = self.resolve(meta["folder"], meta["path"], write=True)
        except HttpError:
            return False
        return bool(t.exists and not t.is_dir and t.st.st_size > SYNC_HASH_MAX and not self.known_sha(t.path, t.st))

    def _finish_bg(self, uid: str) -> None:
        with self.lock("upload:" + uid):
            meta = _state.read_json(self._meta_path(uid), default=None)
            if not isinstance(meta, dict) or meta.get("state") != "verifying":
                return
            h = self._hashers.get(uid)
            try:
                if h is not None and h[1] == int(meta["size"]):
                    sha = h[0].hexdigest()
                else:
                    sha = sha256_file(self._part_path(uid), self.ctx.stopping)
                self._place(meta, sha)
            except HttpError as e:
                self.log.warning("upload %s could not be finished: %s", uid, e.message)
            except Exception:
                self.log.exception("upload %s could not be finished", uid)

    def _fail(self, meta: dict, text: str, status: int = 409):
        meta["state"] = "failed"
        meta["error"] = text
        meta["updated"] = _now()
        _state.write_json_atomic(self._meta_path(meta["id"]), meta)
        try:
            self._part_path(meta["id"]).unlink()
        except OSError:
            pass
        self._hashers.pop(meta["id"], None)
        raise HttpError(status, text, state="failed")

    def _place(self, meta: dict, sha: str | None) -> dict:
        """Verify, then put the upload in place (H12.7 conflict rule). Called with the upload lock held."""
        uid = meta["id"]
        part = self._part_path(uid)
        if sha is None:
            meta["state"] = "receiving"
            _state.write_json_atomic(self._meta_path(uid), meta)
            raise HttpError(409, "the partial upload changed while it was checked; finish it again")
        if sha != meta["sha256"]:
            self._fail(meta, "the uploaded bytes do not match their sha256; nothing was written (send it again)")
        folder = meta["folder"]
        with self.lock("folder:" + folder):
            t = self.resolve(folder, meta["path"], write=True)
            conflict, identical, archived = False, False, False
            dest = t
            if t.is_dir:
                conflict = True
            elif t.exists:
                cur = self.sha_now(t.path)
                if cur == sha:
                    identical = True
                elif meta.get("base_sha256") and cur == meta["base_sha256"]:
                    archived = True
                else:
                    conflict = True
            if conflict:
                name = conflict_name(t.parts[-1], meta.get("pc") or "browser")
                parent = t.parts[:-1]
                cand, n = name, 2
                while True:
                    dest = self.resolve(folder, "/".join(parent + [cand]), write=True)
                    if not dest.exists:
                        break
                    stem, ext = os.path.splitext(name)
                    cand, n = f"{stem} {n}{ext}", n + 1
            if identical:
                try:
                    part.unlink()
                except OSError:
                    pass
            else:
                self._make_parents(dest)
                if archived:
                    self.archive(folder, dest.parts, dest.path, reason="replaced by an upload")
                self._move_in(part, dest)
                if meta.get("mtime"):
                    try:
                        os.utime(dest.path, (float(meta["mtime"]), float(meta["mtime"])))
                    except OSError:
                        pass
                st = lstat(dest.path)
                if st is not None:
                    self.hashes.put(dest.path, st, sha)
                self.set_origin(folder, dest.top, meta.get("pc") if meta.get("device") else "server")
        res = {"path_written": dest.rel, "conflict": conflict, "identical": identical, "replaced": archived,
               "sha256": sha, "size": meta["size"]}
        meta.update(state="done", result=res, updated=_now())
        _state.write_json_atomic(self._meta_path(uid), meta)
        self._hashers.pop(uid, None)
        self.log.info("upload %s finished: %s/%s%s", uid, folder, dest.rel,
                      " (conflict copy)" if conflict else " (identical, nothing written)" if identical else "")
        return dict(res, ok=True)

    def _move_in(self, src: Path, dest: Target) -> None:
        """Atomic: rename when on the same volume; else copy to a .hubtmp next to the target, then rename."""
        try:
            self._replace(src, dest.path)
            return
        except OSError as e:
            if getattr(e, "winerror", None) != 17 and getattr(e, "errno", None) != 18:
                raise
        tmp = dest.path.with_name(f".{dest.path.name}.{_secrets.token_hex(4)}.hubtmp")
        shutil.copyfile(src, tmp)
        self._replace(tmp, dest.path)
        try:
            os.unlink(src)
        except OSError:
            pass

    # -- trash (.stversions) --
    def archive(self, folder: str, parts: list, path: Path, reason: str = "") -> dict:
        """Move a file or folder out of the cloud folder into <root>\\.stversions\\<path> (the 30-day trash). Steps:
        rename into a staging folder on the same volume (Syncthing sees a delete at once), give every file in it the
        current time (the trashcan cleaner deletes by file time), then merge into .stversions (an older trashed copy
        of the same file is replaced, as Syncthing's trashcan does). A journal in state\\clouddrive\\pending makes a
        hub restart finish the job."""
        base = self.root(folder)
        did = time.strftime("%Y%m%d-%H%M%S") + "-" + _secrets.token_hex(4)
        stage = self._staging_for(base, "del-" + did)
        held = stage / path.name
        dest = self.versions_dir(folder).joinpath(*parts)
        jpath = self.dir / "pending" / f"{did}.json"
        _state.write_json_atomic(jpath, {"id": did, "folder": folder, "rel": "/".join(parts), "held": str(held),
                                         "dest": str(dest), "stage": str(stage), "at": _now(), "reason": reason})
        kept_back = 0
        try:
            st = lstat(path)
            hidden = (st is not None and not is_reparse(st) and path.is_dir()
                      and self._has_hidden(FOLDER_KINDS[folder], parts, path))
            if hidden:
                # never-synced content (app data, secrets, caches) stays where it is, as Syncthing leaves ignored
                # files when a PC deletes their folder; only what the app can see goes to the trash
                kept_back = self._move_visible(FOLDER_KINDS[folder], parts, path, held)
            else:
                self._replace(path, held)
        except BaseException:
            try:
                if lstat(held) is None:
                    jpath.unlink()
                    stage.rmdir()
            except OSError:
                pass
            raise
        files = self._count(held) if lstat(held) is not None else 0
        out = {"files": files, "kept_back": kept_back}
        if files > SYNC_FINISH_FILES:
            job = self.new_job("delete", {"folder": folder, "path": "/".join(parts)})
            self.ctx.spawn(f"clouddrive-trash-{did[-8:]}", self._run_job, job, self._finish_archive, jpath)
            return dict(out, state="finishing", job=job)
        self._finish_archive(jpath)
        return dict(out, state="done")

    @staticmethod
    def _walk(top: Path, rel: list):
        """(dir path, dir rel parts, [(entry, is_dir, is_reparse)]) top-down, never entering links."""
        stack = [(top, rel)]
        while stack:
            d, r = stack.pop()
            try:
                with os.scandir(d) as it:
                    ents = list(it)
            except OSError:
                continue
            items = []
            for e in ents:
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                rp = is_reparse(st)
                isdir = (st.st_mode & 0o170000) == 0o040000
                items.append((e, isdir, rp))
            yield d, r, items
            for e, isdir, rp in items:
                if isdir and not rp:
                    stack.append((Path(e.path), r + [e.name]))

    def _has_hidden(self, kind: str, parts: list, path: Path) -> bool:
        for _d, r, items in self._walk(path, parts):
            for e, _isdir, _rp in items:
                if deny(kind, r + [e.name])[0]:
                    return True
        return False

    def _move_visible(self, kind: str, parts: list, path: Path, held: Path) -> int:
        """Move every entry the API may see from `path` into `held` (same layout); leave the rest. Returns the number
        of top-most entries left behind."""
        kept, dirs = 0, []
        held.mkdir(parents=True, exist_ok=True)
        stack = [(path, parts, held)]
        while stack:
            d, r, h = stack.pop()
            try:
                with os.scandir(d) as it:
                    ents = list(it)
            except OSError:
                continue
            dirs.append(d)
            for e in ents:
                rel = r + [e.name]
                if deny(kind, rel)[0]:
                    kept += 1
                    continue
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                if (st.st_mode & 0o170000) == 0o040000 and not is_reparse(st) and self._has_hidden(kind, rel,
                                                                                                    Path(e.path)):
                    (h / e.name).mkdir(exist_ok=True)
                    stack.append((Path(e.path), rel, h / e.name))
                else:
                    self._replace(e.path, h / e.name)
        for d in sorted(dirs, key=lambda p: len(str(p)), reverse=True):
            try:
                os.rmdir(d)                          # only empty folders go; a folder still holding hidden items stays
            except OSError:
                pass
        return kept

    def _count(self, p: Path) -> int:
        st = lstat(p)
        if st is None or is_reparse(st) or not p.is_dir():
            return 1
        n = 0
        for _d, _r, items in self._walk(p, []):
            n += sum(1 for _e, isdir, rp in items if not isdir or rp)
        return n

    def _finish_archive(self, jpath: Path) -> dict:
        j = _state.read_json(jpath, default=None)
        if not isinstance(j, dict):
            return {}
        held, dest, stage = Path(j["held"]), Path(j["dest"]), Path(j["stage"])
        now = _now()
        hst = lstat(held)
        if hst is not None:
            if held.is_dir() and not is_reparse(hst):
                for _d, _r, items in self._walk(held, []):
                    for e, isdir, rp in items:
                        if not isdir and not rp:
                            try:
                                os.utime(e.path, (now, now))
                            except OSError:
                                pass
            elif not is_reparse(hst):
                os.utime(held, (now, now))
            self._merge(held, dest)
        for p in (held, stage):                     # empty leftovers only; never a tree that still holds files
            try:
                p.rmdir()
            except OSError:
                pass
        try:
            jpath.unlink()
        except OSError:
            pass
        return {"path": j.get("rel")}

    def _merge(self, src: Path, dst: Path) -> None:
        dst.parent.mkdir(parents=True, exist_ok=True)
        dl = lstat(dst)
        if dl is None:
            self._replace(src, dst, wait_s=30)
            return
        sl = lstat(src)
        src_dir = sl is not None and not is_reparse(sl) and (sl.st_mode & 0o170000) == 0o040000
        dst_dir = not is_reparse(dl) and (dl.st_mode & 0o170000) == 0o040000
        if src_dir and dst_dir:
            with os.scandir(src) as it:
                ents = list(it)
            for e in ents:
                self._merge(Path(e.path), dst / e.name)
            try:
                src.rmdir()
            except OSError:
                pass
            return
        if not src_dir and not dst_dir and not is_reparse(dl):
            self._replace(src, dst, wait_s=30)              # trashcan keeps the newest old copy of a path
            return
        # a file where a folder was trashed before (or the other way round): keep both, the older one tagged
        stem, ext = os.path.splitext(dst.name)
        tag = time.strftime('%Y%m%d-%H%M%S')
        old = dst.with_name(f"{stem}~{tag}{ext}")
        n = 2
        while lstat(old) is not None:
            old = dst.with_name(f"{stem} {n}~{tag}{ext}")
            n += 1
        self._replace(dst, old, wait_s=30)
        self._replace(src, dst, wait_s=30)

    def recover(self) -> int:
        """Finish trash moves a stopped hub left half-done."""
        n = 0
        pdir = self.dir / "pending"
        if not pdir.is_dir():
            return 0
        for jp in sorted(pdir.glob("*.json")):
            try:
                self._finish_archive(jp)
                n += 1
            except Exception:
                self.log.exception("could not finish the trash move %s", jp.name)
        return n

    def delete(self, folder, rel, device=None) -> dict:
        t = self.resolve(folder, rel, write=True)
        if not t.parts:
            raise HttpError(400, "the top folder can't be deleted")
        if not t.exists:
            raise HttpError(404, "not found")
        _dev, who = self.device_label(device)
        with self.lock("folder:" + folder):
            t = self.resolve(folder, rel, write=True)
            if not t.exists:
                raise HttpError(404, "not found")
            r = self.archive(folder, t.parts, t.path, reason=f"deleted in the app ({who})")
        self.log.info("deleted into the 30-day trash: %s/%s (%s files)", folder, t.rel, r.get("files"))
        return dict(r, ok=True, path=t.rel, days=VERSIONS_DAYS)

    def deleted(self, folder, prefix: str = "") -> dict:
        kind = FOLDER_KINDS.get(folder) if folder in FOLDERS else None
        if kind is None:
            raise HttpError(404, "no such cloud folder (use apps or files)")
        pre = split_rel(prefix)
        vdir = self.versions_dir(folder)
        base = self.root(folder)
        items, now = [], _now()
        if vdir.is_dir():
            stack = [(vdir, [])]
            while stack:
                d, rp = stack.pop()
                try:
                    with os.scandir(d) as it:
                        ents = list(it)
                except OSError:
                    continue
                for e in ents:
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if is_reparse(st) or e.name.lower().endswith(TEMP_SUFFIXES):
                        continue
                    if e.is_dir(follow_symlinks=False):
                        stack.append((Path(e.path), rp + [e.name]))
                        continue
                    orig, tag_t = untag_version_name(e.name)
                    oparts = rp + [orig]
                    if pre and [x.lower() for x in oparts[:len(pre)]] != [x.lower() for x in pre]:
                        continue
                    if deny(kind, oparts)[0] in (403,) or (oparts and oparts[0].lower() in MARKERS):
                        continue
                    at = tag_t if tag_t is not None else st.st_mtime
                    cur = lstat(base.joinpath(*oparts))
                    items.append({"id": "/".join(rp + [e.name]), "path": "/".join(oparts), "name": orig,
                                  "size": int(st.st_size), "deleted_at": int(at),
                                  "days_left": max(0, int((at + VERSIONS_DAYS * 86400 - now) // 86400)),
                                  "kind": "replaced" if cur is not None else "deleted", "top": oparts[0]})
        items.sort(key=lambda r: (-r["deleted_at"], r["path"].lower()))
        total = len(items)
        return {"folder": folder, "items": items[:DELETED_MAX], "count": total, "truncated": total > DELETED_MAX,
                "total_bytes": sum(r["size"] for r in items), "days": VERSIONS_DAYS}

    def restore(self, folder, ids) -> dict:
        if folder not in FOLDERS:
            raise HttpError(404, "no such cloud folder (use apps or files)")
        if isinstance(ids, str):
            ids = [ids]
        if not isinstance(ids, list) or not ids or len(ids) > 100000:
            raise HttpError(400, "ids must be a list of items from Recently deleted")
        kind = FOLDER_KINDS[folder]
        vdir = self.versions_dir(folder)
        picks: dict = {}                       # original rel (lower) -> (version path, orig parts, time)
        for vid in ids:
            vparts = split_rel(vid)
            if not vparts:
                raise HttpError(400, "bad id")
            vp = vdir.joinpath(*vparts)
            vst = lstat(vp)
            if vst is None:
                raise HttpError(404, f"not in Recently deleted (any more): {vid}")
            if is_reparse(vst):
                raise HttpError(403, "links are not followed")
            if not inside(norm(os.path.realpath(vp)), norm(vdir)):
                raise HttpError(403, "that path leads outside the trash")
            files = []
            if vp.is_dir():
                for _d, r, items in self._walk(vp, list(vparts)):
                    files.extend(r + [e.name] for e, isdir, rp in items if not isdir and not rp)
            else:
                files.append(vparts)
            for fp in files:
                orig, tag_t = untag_version_name(fp[-1])
                oparts = fp[:-1] + [orig]
                if deny(kind, oparts, write=True)[0]:
                    continue
                full = vdir.joinpath(*fp)
                at = tag_t if tag_t is not None else os.stat(full).st_mtime
                key = "/".join(oparts).lower()
                if key not in picks or at > picks[key][2]:
                    picks[key] = (full, oparts, at)
        if not picks:
            raise HttpError(404, "nothing to restore")
        if len(picks) > SYNC_FINISH_FILES:
            job = self.new_job("restore", {"folder": folder, "files": len(picks)})
            self.ctx.spawn(f"clouddrive-restore-{job[-6:]}", self._run_job, job, self._restore_all, folder, picks)
            return {"ok": True, "state": "restoring", "job": job, "files": len(picks)}
        r = self._restore_all(folder, picks)
        return dict(r, ok=True, state="done")

    def _restore_all(self, folder: str, picks: dict) -> dict:
        restored, skipped, errors = [], [], []
        with self.lock("folder:" + folder):
            base = self.root(folder)
            for _key, (vpath, oparts, _at) in sorted(picks.items()):
                try:
                    t = self.resolve(folder, "/".join(oparts), write=True)
                    if t.is_dir:
                        skipped.append({"path": t.rel, "why": "a folder with that name is there now"})
                        continue
                    if t.exists:
                        cur = self.sha_now(t.path)
                        if cur and cur == sha256_file(vpath):
                            skipped.append({"path": t.rel, "why": "the file there now is the same"})
                            continue
                        stage = self._staging_for(base, "res-" + _secrets.token_hex(4))
                        held = stage / vpath.name
                        self._replace(vpath, held)
                        self.archive(folder, t.parts, t.path, reason="replaced by a restore")
                        self._replace(held, t.path)
                        try:
                            stage.rmdir()
                        except OSError:
                            pass
                    else:
                        self._make_parents(t)
                        self._replace(vpath, t.path)
                    restored.append(t.rel)
                except HttpError as e:
                    errors.append({"path": "/".join(oparts), "why": e.message})
                except OSError as e:
                    errors.append({"path": "/".join(oparts), "why": f"{type(e).__name__}"})
            self._prune_empty(self.versions_dir(folder))
        if restored:
            self.log.info("restored %d file(s) in %s from Recently deleted", len(restored), folder)
        return {"restored": restored[:1000], "restored_count": len(restored), "skipped": skipped[:200],
                "errors": errors[:200]}

    @staticmethod
    def _prune_empty(vdir: Path) -> None:
        """Remove empty folders left in the trash (never entering links; rmdir never removes content)."""
        if not vdir.is_dir():
            return
        dirs = [d for d, _r, _items in CloudDrive._walk(vdir, []) if d != vdir]
        for d in sorted(dirs, key=lambda p: len(str(p)), reverse=True):
            try:
                os.rmdir(d)
            except OSError:
                pass

    # -- mkdir / rename --
    def mkdir(self, folder, rel, device=None) -> dict:
        t = self.resolve(folder, rel, write=True)
        if not t.parts:
            raise HttpError(400, "a folder name is required")
        if t.exists:
            raise HttpError(409, "something with that name already exists")
        if not t.path.parent.is_dir():
            raise HttpError(404, "the parent folder does not exist")
        dev, who = self.device_label(device)
        os.mkdir(t.path)
        if len(t.parts) == 1:
            self.set_origin(folder, t.top, who if dev else "server")
        return {"ok": True, "path": t.rel}

    def rename(self, folder, rel, to=None, new_name=None) -> dict:
        t = self.resolve(folder, rel, write=True)
        if not t.parts:
            raise HttpError(400, "the top folder can't be renamed")
        if not t.exists:
            raise HttpError(404, "not found")
        if to is None:
            if not isinstance(new_name, str) or not new_name:
                raise HttpError(400, "give the new name (new_name) or the new path (to)")
            to = "/".join(t.parts[:-1] + [new_name])
        d = self.resolve(folder, to, write=True)
        if not d.parts:
            raise HttpError(400, "bad new path")
        same = [x.lower() for x in d.parts] == [x.lower() for x in t.parts]
        if same and d.parts == t.parts:
            return {"ok": True, "path": t.rel, "to": d.rel, "changed": False}
        if d.exists and not same:
            raise HttpError(409, "something with the new name already exists")
        if t.is_dir and [x.lower() for x in d.parts[:len(t.parts)]] == [x.lower() for x in t.parts] and not same:
            raise HttpError(400, "a folder can't be moved into itself")
        if not d.path.parent.is_dir():
            raise HttpError(404, "the new parent folder does not exist")
        with self.lock("folder:" + folder):
            self._replace(t.path, d.path)
        follow = []
        if len(t.parts) == 1 and len(d.parts) == 1 and not same:
            self.move_origin(folder, t.top, d.top)
            follow = self._follow_rename(folder, t.top, d.top)
        self.log.info("renamed %s/%s -> %s", folder, t.rel, d.rel)
        return {"ok": True, "path": t.rel, "to": d.rel, "changed": True, "keep_requests": follow}

    def _follow_rename(self, folder: str, old: str, new: str) -> list:
        """A renamed top-level entry would turn cloud-only on every PC that kept it (proven: the PC deletes the old
        name and does not download the new one). Ask each of those PCs to keep the new name."""
        out = []
        for dev, rec in self._devices().items():
            if not self.shares(rec, folder):
                continue
            mode, names = self.keep_of(rec, folder)
            if mode == "list" and old.lower() in names:
                try:
                    r = self.request_keep(dev, folder, new, True, rename_from=old, check_exists=False)
                    out.append({"device": dev, "request_id": r["request_id"]})
                except HttpError as e:
                    self.log.warning("could not ask %s to keep %s after the rename: %s", dev[:7], new, e.message)
        return out

    # -- jobs --
    def new_job(self, kind: str, info: dict) -> str:
        jid = "j-" + _secrets.token_hex(6)
        self._jobs[jid] = {"id": jid, "kind": kind, "state": "running", "info": info, "started": _now(),
                           "finished": None, "result": None, "error": ""}
        if len(self._jobs) > 200:
            for k in sorted(self._jobs, key=lambda k: self._jobs[k]["started"])[:len(self._jobs) - 200]:
                if self._jobs[k]["state"] != "running":
                    self._jobs.pop(k, None)
        return jid

    def _run_job(self, jid: str, fn, *args) -> None:
        try:
            res = fn(*args)
            self._jobs[jid].update(state="done", result=res, finished=_now())
        except HttpError as e:
            self._jobs[jid].update(state="failed", error=e.message, finished=_now())
        except Exception as e:
            self.log.exception("job %s failed", jid)
            self._jobs[jid].update(state="failed", error=type(e).__name__, finished=_now())

    def job(self, jid) -> dict:
        if not JOB_ID_RE.match(str(jid or "")):
            raise HttpError(400, "bad job id")
        j = self._jobs.get(jid)
        if j is None:
            raise HttpError(404, "no such job (the hub may have restarted; the work was finished at its start)")
        return dict(j)

    # -- insync (H12.4) --
    def insync(self, folder, rel, device, sequence=None) -> dict:
        if folder not in FOLDERS:
            raise HttpError(404, "no such cloud folder (use apps or files)")
        parts = split_rel(rel)
        if not parts:
            raise HttpError(400, "path is required (the entry to free up)")
        devs = self._devices()
        dev = self.resolve_device(device, devs)
        if dev is None:
            raise HttpError(404, "unknown computer")
        rec = devs[dev]
        name = str(rec.get("name") or dev[:7])
        rel = "/".join(parts)
        out = {"folder": folder, "path": rel, "device": dev, "in_sync": False, "reason": "",
               "checked": {"sequence_pc": None, "sequence_server": None, "need_items": None,
                           "server_has_path": None, "folder_state": None}}

        def no(why):
            out["reason"] = why
            return out
        if not self.shares(rec, folder):
            return no(f"{name} does not link the {LABELS[folder]} folder")
        code, why = deny(FOLDER_KINDS[folder], parts)
        if code:
            return no("this is never synced, so the server has no copy of it: " + why)
        st = getattr(self.ctx, "st", None)
        if st is None or not getattr(st, "enabled", True) or not st.health():
            return no("sync is not running on the server right now")
        if sequence is None:
            sequence = self._reported_sequence(dev, folder)
        if sequence is None:
            return no("the computer did not say how far its own index is (sequence); nothing is freed without it")
        try:
            status = st.db_status(folder) or {}
            out["checked"]["folder_state"] = str(status.get("state") or "")
            if status.get("state") == "error" or status.get("error"):
                return no("the server's copy of this folder has a problem right now")
            comp = st.completion(folder, dev) or {}
            srv_seq = int(comp.get("sequence") or 0)
            out["checked"]["sequence_pc"] = int(sequence)
            out["checked"]["sequence_server"] = srv_seq
            if srv_seq < int(sequence):
                return no(f"the server has not seen all of {name}'s latest changes yet")
            pending = self._need_under(st, folder, rel)
            out["checked"]["need_items"] = pending
            if pending:
                return no(f"the server is still receiving {pending} file(s) from there")
            if self._errors_under(st, folder, rel):
                return no("the server could not save some files from there")
            try:
                info = st.get("/rest/db/file", {"folder": folder, "file": rel}) or {}
            except STError as e:
                if e.status == 404:
                    out["checked"]["server_has_path"] = False
                    return no("the server does not have this entry (it was never uploaded)")
                raise
            loc, glob = info.get("local") or {}, info.get("global") or {}
            on_disk = lstat(self.root(folder).joinpath(*parts)) is not None
            ok = (bool(loc) and not loc.get("deleted") and not loc.get("ignored") and not loc.get("invalid")
                  and loc.get("version") == glob.get("version") and on_disk)
            out["checked"]["server_has_path"] = ok
            if not ok:
                return no("the server's copy of this entry is not complete yet")
        except STError as e:
            return no(f"could not ask the server's sync ({e})")
        out["in_sync"] = True
        out["reason"] = "the server has everything of this entry"
        return out

    def _reported_sequence(self, dev: str, folder: str):
        agents = getattr(self.ctx, "agents", None)
        if agents is None:
            return None
        try:
            v = agents.get(dev) or {}
        except Exception:
            return None
        if v.get("stale"):
            return None
        for f in (v.get("folders") or []):
            if isinstance(f, dict) and f.get("id") == folder and isinstance(f.get("sequence"), int):
                return f["sequence"]
        return None

    @staticmethod
    def _need_under(st, folder: str, rel: str, max_pages: int = 200) -> int:
        low = rel.lower()
        n = 0
        page = 1
        while page <= max_pages:
            r = st.need(folder, page=page, perpage=1000) or {}
            items = [x for k in ("progress", "queued", "rest") for x in (r.get(k) or [])]
            for x in items:
                nm = str((x or {}).get("name") or "").replace("\\", "/").lower()
                if nm == low or nm.startswith(low + "/"):
                    n += 1
            if len(items) < 1000:
                break
            page += 1
        return n

    @staticmethod
    def _errors_under(st, folder: str, rel: str) -> int:
        try:
            r = st.folder_errors(folder) or {}
        except STError:
            return 0
        low = rel.lower()
        n = 0
        for e in (r.get("errors") or []):
            p = str((e or {}).get("path") or "").replace("\\", "/").lower()
            if p == low or p.startswith(low + "/"):
                n += 1
        return n

    # -- keep (H12.2 / H12.4 through the agent action channel) --
    def keep_view(self, device=None) -> dict:
        devs = self._devices()
        if device:
            dev = self.resolve_device(device, devs)
            if dev is None:
                raise HttpError(404, "unknown computer")
            sel = {dev: devs[dev]}
        else:
            sel = devs
        out = []
        for dev, rec in sorted(sel.items(), key=lambda kv: str(kv[1].get("name") or "").lower()):
            k = rec.get("keep") if isinstance(rec.get("keep"), dict) else {}
            fo = {}
            for f in FOLDERS:
                if not self.shares(rec, f):
                    continue
                lst = k.get(f)
                fo[f] = {"mode": "list" if isinstance(lst, list) else "all",
                         "names": list(lst) if isinstance(lst, list) else None,
                         "always": always_kept(FOLDER_KINDS[f])}
            out.append({"device": dev, "name": rec.get("name") or dev[:7], "folders": fo,
                        "reported_at": k.get("at"), "source": k.get("source"),
                        "requests": [r for r in (rec.get("keep_requests") or []) if isinstance(r, dict)][-50:]})
        return {"devices": out}

    def request_keep(self, device, folder, name, keep, rename_from=None, check_exists=True) -> dict:
        if folder not in FOLDERS:
            raise HttpError(404, "no such cloud folder (use apps or files)")
        if not isinstance(keep, bool):
            raise HttpError(400, "keep must be true or false")
        if not valid_keep_name(name):
            raise HttpError(400, "name must be one top-level entry of the folder")
        code, why = deny(FOLDER_KINDS[folder], [name])
        if code:
            raise HttpError(403 if code != 404 else 400, why if code != 404 else "that name can't be kept")
        if name.lower() in {x.lower() for x in always_kept(FOLDER_KINDS[folder])}:
            raise HttpError(409, f"{name} is always kept on every computer")
        devs = self._devices()
        dev = self.resolve_device(device, devs)
        if dev is None:
            raise HttpError(404, "unknown computer")
        rec = devs[dev]
        pc = str(rec.get("name") or dev[:7])
        if not self.shares(rec, folder):
            raise HttpError(409, f"{pc} does not link the {LABELS[folder]} folder")
        if keep and check_exists and lstat(self.root(folder) / name) is None:
            raise HttpError(404, f"there is nothing called {name} in the cloud")
        agents = getattr(self.ctx, "agents", None)
        pg = getattr(self.ctx, "pairing", None)
        if agents is None or pg is None:
            raise HttpError(503, "the hub's computer channel is not running")
        rid = "r-" + _secrets.token_hex(6)
        args = {"folder": folder, "name": name, "keep": keep, "request_id": rid}
        if rename_from:
            args["rename_from"] = rename_from
        try:
            aid = agents.queue(dev, "keep", args)
        except (ValueError, KeyError) as e:
            raise HttpError(409, f"could not ask {pc}: {e}")
        req = {"id": rid, "folder": folder, "name": name, "keep": keep, "at": _now(), "action_id": aid,
               "queued_at": _now(), "state": "queued", "tries": 1, "output": ""}
        if rename_from:
            req["rename_from"] = rename_from

        def add(reqs):
            # a newer request for the same entry replaces an older open one
            for r in reqs:
                if (r.get("state") in ("queued", "sent") and r.get("folder") == folder
                        and str(r.get("name", "")).lower() == name.lower()):
                    r["state"] = "replaced"
            reqs.append(req)
        pg.update_keep_requests(dev, add)
        verb = "keep" if keep else "free up space for"
        self.log.info("asked %s to %s %s/%s (%s)", pc, verb, folder, name, rid)
        return {"ok": True, "request_id": rid, "action_id": aid, "state": "queued", "device": dev,
                "text": (f"Asked {pc} to keep {name}. It starts downloading within a few seconds while it is on."
                         if keep else f"Asked {pc} to free up the space of {name}. It checks first that the server "
                                      f"has all of it.")}

    def report_keep(self, body: dict) -> dict:
        """POST /api/cloud/keep/report {device_id, keep: {apps: [names]|null, files: [names]|null}}: an agent whose
        keep lists make its normal report too big (> 64 KiB) sends them here instead."""
        dev = str((body or {}).get("device_id") or "").strip().upper()
        devs = self._devices()
        if not DEVICE_ID_RE.match(dev) or dev not in devs:
            raise HttpError(403, "unknown computer")
        keep = body.get("keep")
        if not isinstance(keep, dict) or not any(f in keep for f in FOLDERS):
            raise HttpError(400, "keep must be {apps: [...], files: [...]}")
        for f in FOLDERS:
            if f in keep and keep[f] is not None and not isinstance(keep[f], list):
                raise HttpError(400, f"keep.{f} must be a list of names or null")
        pg = getattr(self.ctx, "pairing", None)
        if pg is None:
            raise HttpError(503, "the hub's pairing module is not running")
        changed = pg.set_keep_lists(dev, {f: keep[f] for f in FOLDERS if f in keep}, "agent")
        lists = pg.keep_lists(dev)
        return {"ok": True, "changed": changed,
                "counts": {f: (None if lists.get(f) is None else len(lists[f])) for f in FOLDERS}}

    def keep_sync(self) -> None:
        """Every 5 s: copy each PC's reported keep lists into devices.json and settle the keep requests (done when the
        agent answered or its keep list shows the wish; re-asked when the action expired, e.g. the PC was off)."""
        pg = getattr(self.ctx, "pairing", None)
        agents = getattr(self.ctx, "agents", None)
        if pg is None or agents is None:
            return
        now = _now()
        for dev, rec in self._devices().items():
            try:
                view = agents.get(dev) or {}
            except Exception:
                view = {}
            rep = view.get("report") if isinstance(view.get("report"), dict) else {}
            keep = rep.get("keep") if isinstance(rep, dict) else None
            if isinstance(keep, dict) and view.get("reported"):
                lists = {f: keep.get(f) for f in FOLDERS if f in keep}
                try:
                    if pg.set_keep_lists(dev, lists, "agent"):
                        rec = pg.devices().get(dev) or rec
                except KeyError:
                    continue
            open_ = [r for r in (rec.get("keep_requests") or []) if isinstance(r, dict)
                     and r.get("state") in ("queued", "sent")]
            if not open_:
                continue
            updates = {}
            for r in open_:
                upd = self._settle(dev, rec, r, agents, now)
                if upd:
                    updates[r["id"]] = upd
            if updates:
                def apply(reqs):
                    for r in reqs:
                        if r.get("id") in updates:
                            r.update(updates[r["id"]])
                try:
                    pg.update_keep_requests(dev, apply)
                except KeyError:
                    pass

    def _settle(self, dev: str, rec: dict, r: dict, agents, now: float) -> dict | None:
        mode, names = self.keep_of(rec, r.get("folder"))
        wish_seen = mode == "list" and ((str(r.get("name", "")).lower() in names) == bool(r.get("keep")))
        a = None
        try:
            a = agents.action(r.get("action_id")) if r.get("action_id") else None
        except Exception:
            a = None
        res = (a or {}).get("result")
        if res is not None and not res.get("expired"):
            ok = bool(res.get("ok"))
            return {"state": "done" if ok else "failed", "finished_at": now,
                    "output": str(res.get("output") or "")[:2000]}
        if wish_seen and r.get("tries", 1) >= 1 and (res is not None or a is None):
            return {"state": "done", "finished_at": now, "output": "the computer's keep list shows it"}
        if a is not None and res is None:
            sent = a.get("sent_at")
            if sent and now - float(sent) > SENT_NO_ANSWER_S:
                pass                                # taken but never answered (agent restarted): ask again below
            elif sent and r.get("state") != "sent":
                return {"state": "sent", "sent_at": sent}
            else:
                return None
        # the action expired (computer off) or the hub restarted: ask again, at most once a minute
        if now - float(r.get("queued_at") or 0) < REQUEST_RETRY_S:
            return None
        if wish_seen:
            return {"state": "done", "finished_at": now, "output": "the computer's keep list shows it"}
        args = {"folder": r.get("folder"), "name": r.get("name"), "keep": bool(r.get("keep")), "request_id": r["id"]}
        if r.get("rename_from"):
            args["rename_from"] = r["rename_from"]
        try:
            aid = agents.queue(dev, "keep", args)
        except (ValueError, KeyError):
            return None
        return {"state": "queued", "action_id": aid, "queued_at": now, "tries": int(r.get("tries") or 1) + 1}

    # -- vaults (H19) --
    def vaults(self) -> list:
        """Every Obsidian vault at the top level of the cloud folders: [{"folder","name","path","server_path"}]."""
        out = []
        for folder in ("files", "apps"):
            try:
                base = self.root(folder)
            except HttpError:
                continue
            try:
                ents = sorted(os.scandir(base), key=lambda e: e.name.lower())
            except OSError:
                continue
            for e in ents:
                if deny(FOLDER_KINDS[folder], [e.name])[0] or self.is_private(e.path):
                    continue
                st = lstat(e.path)
                if st is None or is_reparse(st) or not e.is_dir(follow_symlinks=False):
                    continue
                ob = Path(e.path) / ".obsidian"
                obs = lstat(ob)
                if obs is not None and not is_reparse(obs) and ob.is_dir():
                    out.append({"folder": folder, "name": e.name, "path": e.name, "server_path": e.path})
        return out

    # -- housekeeping --
    def cleanup(self, now: float | None = None) -> dict:
        now = _now() if now is None else now
        n_up = 0
        if self.uploads.is_dir():
            for m in self.uploads.glob("*.json"):
                meta = _state.read_json(m, default=None)
                if not isinstance(meta, dict) or not UPLOAD_ID_RE.match(str(meta.get("id") or "")):
                    continue
                age = now - float(meta.get("updated") or 0)
                if (meta.get("state") in ("done", "failed") and age > UPLOAD_DONE_KEEP_S) or age > UPLOAD_STALE_S:
                    with self.lock("upload:" + meta["id"]):
                        for p in (self._part_path(meta["id"]), m):
                            try:
                                p.unlink()
                            except OSError:
                                pass
                        self._hashers.pop(meta["id"], None)
                    n_up += 1
        self.hashes.save()
        return {"uploads_removed": n_up}


# ---- the agent action "keep" (hub side of the whitelist) ---------------------------------------------------------

def clean_keep_args(args) -> dict:
    """Arguments of the agent action "keep": {"folder": "apps"|"files", "name": <top-level name>, "keep": bool,
    "request_id": "r-<12 hex>"?, "rename_from": <top-level name>?}. ValueError otherwise."""
    args = args if isinstance(args, dict) else {}
    folder = args.get("folder")
    if folder not in FOLDERS:
        raise ValueError("bad folder (apps or files)")
    name = args.get("name")
    if not valid_keep_name(name):
        raise ValueError("bad name")
    keep = args.get("keep")
    if not isinstance(keep, bool):
        raise ValueError("keep must be true or false")
    out = {"folder": folder, "name": name, "keep": keep}
    rid = args.get("request_id")
    if rid is not None:
        if not REQUEST_ID_RE.match(str(rid)):
            raise ValueError("bad request_id")
        out["request_id"] = rid
    rf = args.get("rename_from")
    if rf is not None:
        if not valid_keep_name(rf):
            raise ValueError("bad rename_from")
        out["rename_from"] = rf
    return out


def register_agent_action() -> bool:
    """Add "keep" to hub.agents' action whitelist (ACTIONS + clean_args) unless agents.py already has it. Idempotent.
    Integration: once agents.py lists "keep" itself and calls clean_keep_args, this is a no-op."""
    try:
        from . import agents as A
    except Exception:
        return False
    if "keep" not in tuple(getattr(A, "ACTIONS", ())):
        A.ACTIONS = tuple(A.ACTIONS) + ("keep",)
    cls = getattr(A, "Agents", None)
    if cls is None:
        return False
    try:
        native = cls.clean_args("keep", {"folder": "files", "name": "x", "keep": True})
    except Exception:
        native = None
    if native and native.get("name") == "x":
        return True
    orig = cls.clean_args
    if getattr(orig, "_u12_keep", False):
        return True

    def clean_args(action, args, _orig=orig):
        if action == "keep":
            return clean_keep_args(args)
        return _orig(action, args)
    clean_args._u12_keep = True
    cls.clean_args = staticmethod(clean_args)
    return True


# ---- routes ------------------------------------------------------------------------------------------------------

def _int_q(req, name: str, required: bool = True, default=None):
    v = req.query.get(name)
    if v is None or v == "":
        if required:
            raise HttpError(400, f"{name} is required")
        return default
    if not re.fullmatch(r"\d{1,15}", v):
        raise HttpError(400, f"{name} must be a whole number")
    return int(v)


def register(ctx, cd: CloudDrive) -> None:
    web = ctx.web

    @web.route("GET", "/api/cloud/roots")
    def roots(req):
        return 200, cd.roots()

    @web.route("GET", "/api/cloud/list")
    def list_(req):
        q = req.query
        return 200, cd.list(q.get("folder"), q.get("path") or "", q.get("device") or None)

    @web.route("GET", "/api/cloud/stat")
    def stat_(req):
        q = req.query
        return 200, cd.stat(q.get("folder"), q.get("path") or "", q.get("hash") == "1")

    @web.route("GET", "/api/cloud/file")
    def file_(req):
        q = req.query
        return cd.read_range(q.get("folder"), q.get("path") or "", _int_q(req, "offset", False, 0),
                             _int_q(req, "length", False, None))

    @web.route("POST", "/api/cloud/upload/start", max_body=64 * 1024)
    def up_start(req):
        return 200, cd.upload_start(json_body(req))

    @web.route("POST", "/api/cloud/upload/chunk", max_body=MAX_CHUNK)
    def up_chunk(req):
        return 200, cd.upload_chunk(req.query.get("upload_id"), _int_q(req, "offset"), req.body or b"")

    @web.route("POST", "/api/cloud/upload/finish", max_body=8192)
    def up_finish(req):
        return cd.upload_finish(json_body(req).get("upload_id"))

    @web.route("GET", "/api/cloud/upload/status")
    def up_status(req):
        return 200, cd.upload_status(req.query.get("upload_id"))

    @web.route("POST", "/api/cloud/mkdir", max_body=8192)
    def mkdir(req):
        b = json_body(req)
        return 200, cd.mkdir(b.get("folder"), b.get("path"), b.get("device"))

    @web.route("POST", "/api/cloud/rename", max_body=8192)
    def rename(req):
        b = json_body(req)
        return 200, cd.rename(b.get("folder"), b.get("path"), b.get("to"), b.get("new_name"))

    @web.route("POST", "/api/cloud/delete", max_body=8192)
    def delete(req):
        b = json_body(req)
        return 200, cd.delete(b.get("folder"), b.get("path"), b.get("device"))

    @web.route("GET", "/api/cloud/deleted")
    def deleted(req):
        return 200, cd.deleted(req.query.get("folder"), req.query.get("path") or "")

    @web.route("POST", "/api/cloud/restore", max_body=1024 * 1024)
    def restore(req):
        b = json_body(req)
        return 200, cd.restore(b.get("folder"), b.get("ids") if "ids" in b else b.get("id"))

    @web.route("GET", "/api/cloud/insync")
    def insync(req):
        q = req.query
        return 200, cd.insync(q.get("folder"), q.get("path") or "", q.get("device"),
                              _int_q(req, "sequence", False, None))

    @web.route("GET", "/api/cloud/keep")
    def keep_get(req):
        return 200, cd.keep_view(req.query.get("device") or None)

    @web.route("POST", "/api/cloud/keep", max_body=8192)
    def keep_set(req):
        b = json_body(req)
        return 200, cd.request_keep(b.get("device"), b.get("folder"), b.get("name"), b.get("keep"))

    @web.route("POST", "/api/cloud/keep/report", max_body=MAX_CHUNK)
    def keep_report(req):
        return 200, cd.report_keep(json_body(req))

    @web.route("GET", "/api/cloud/vaults")
    def vaults(req):
        return 200, {"vaults": cd.vaults()}

    @web.route("GET", "/api/cloud/jobs")
    def jobs(req):
        return 200, cd.job(req.query.get("id"))


# ---- module contract ---------------------------------------------------------------------------------------------

def start(ctx):
    cd = CloudDrive(ctx)
    ctx.clouddrive = cd
    register_agent_action()
    n = cd.recover()
    if n:
        cd.log.info("finished %d trash move(s) a stopped hub had left", n)
    if getattr(ctx, "web", None) is not None:
        register(ctx, cd)
    ev = getattr(ctx, "events", None)
    if ev is not None and hasattr(ev, "on_item"):
        ev.on_item(cd.on_item)
    ctx.spawn("clouddrive-hash", cd.hash_loop)
    ctx.every("clouddrive-keep", KEEP_SYNC_S, lambda: (cd.keep_sync(), None)[1], first_delay_s=2.0)
    ctx.every("clouddrive-cleanup", 3600, lambda: (cd.cleanup(), None)[1], first_delay_s=300)
    return cd


def stop(ctx):
    cd = getattr(ctx, "clouddrive", None)
    if cd is not None:
        try:
            cd.hashes.save()
        except OSError:
            pass
