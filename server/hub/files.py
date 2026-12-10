"""Home Cloud dashboard Files (U6, spec 7 "Files").

Roots:  files     Cloud Files       (read/write)   paths.files_ws
        apps      Cloud Apps        (read/write)   paths.apps_ws
        downloads Server Downloads  (read/write)   paths.server_downloads (where Taildrop lands)
        live      Live apps         (read-only)    one virtual folder per live app (hub.json legacy + ServerApps\\<id>)
Denied everywhere: the hub's own folder (ServerHub\\), ReverseTradingGateway\\gateway.json, AppData, any config.json
under a data\\ folder, hanko.json, *.pem, *.key, .env*, .git (plus a few more key-file names, see DENY_*).
Live apps: data\\ is denied except data\\server.log and data\\crash-reports\\*.txt. Cloud Apps: data\\ is denied at any
depth (SERVER-APPS.md keeps secrets only in data\\).
Never followed: junctions and symbolic links (any name-surrogate reparse point), alternate data streams, UNC and
drive-relative paths, "..", device names, names Windows would silently change (trailing dot or space).

Routes (POSTs need X-HUB: 1, spec 7 web security):
  GET  /api/files/roots
  GET  /api/files/list?root=&path=
  GET  /api/files/get?root=&path=[&preview=1[&tail=1]]       downloads are capped at 100 MB (413 above)
  GET  /api/files/upload-status?root=&path=&total=[&fmod=]    -> {"have": bytes already received, "exists": bool}
  POST /api/files/upload?root=&path=&offset=&total=[&fmod=][&overwrite=1]   raw body <= 4 MB, appended to
       <name>.hubpart, renamed to <name> when offset+len == total (an existing file goes to the trash first)
  POST /api/files/mkdir   {"root","path"}
  POST /api/files/delete  {"root","path"}         -> moved to ServerHub\\trash\\<id>\\<name> (+ <id>.json)
  GET  /api/files/trash                            -> {"items":[...], "total_bytes"}
  POST /api/files/trash/restore {"id"}             -> back to where it was (refused if something is there now)
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import threading
import time
import urllib.parse
from pathlib import Path

from . import LIVE_HOME
from . import state as _state
from .web import File, HttpError, json_body

MAX_DOWNLOAD = 100 * 1024 * 1024          # spec 7: the gateway buffers whole responses
MAX_CHUNK = 4 * 1024 * 1024               # spec 7: raw upload body <= 4 MB
PREVIEW_TEXT_MAX = 512 * 1024
PREVIEW_IMAGE_MAX = 20 * 1024 * 1024
LIST_MAX = 5000
MAX_REL = 1000
PART_SUFFIX = ".hubpart"
STALE_UPLOAD_S = 3 * 86400
MIN_FREE_AFTER = 3 * 1024 ** 3            # never let an upload leave less than 3 GB free (deploys pause below that)
REPARSE = 0x400                           # FILE_ATTRIBUTE_REPARSE_POINT
NAME_SURROGATE = 0x20000000               # IsReparseTagNameSurrogate: junctions, symlinks, ...
GB = 1024 ** 3

RESERVED_NAMES = ({"con", "prn", "aux", "nul", "conin$", "conout$", "clock$"}
                  | {f"com{i}" for i in range(10)} | {f"lpt{i}" for i in range(10)}
                  | {f"com{c}" for c in "¹²³"} | {f"lpt{c}" for c in "¹²³"})
BAD_CHARS = re.compile(r'[<>:"|?*\x00-\x1f]')
DENY_EXT = (".pem", ".key", ".pfx", ".p12", ".ppk")
DENY_NAMES = {"hanko.json", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519"}
ST_ROOT_INTERNAL = {".stfolder", ".stignore", ".stversions", ".stglobalignore"}
IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
               ".webp": "image/webp", ".bmp": "image/bmp", ".ico": "image/x-icon"}
TRASH_ID = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{6}$")


# ---- path rules (pure) ---------------------------------------------------------------------------------------------

def split_rel(rel) -> list:
    """Validate a root-relative path from the page and return its parts. Raises HttpError(400)."""
    if rel is None:
        return []
    if not isinstance(rel, str):
        raise HttpError(400, "path must be text")
    if len(rel) > MAX_REL:
        raise HttpError(400, "path is too long")
    if rel == "":
        return []
    if rel[0] in "/\\":
        raise HttpError(400, "absolute and network (UNC) paths are not allowed")
    if BAD_CHARS.search(rel):
        raise HttpError(400, "path contains a character that is not allowed (: * ? \" < > | or a control character)")
    parts = rel.replace("\\", "/").split("/")
    if len(parts) > 1 and parts[-1] == "":
        parts.pop()                                   # one trailing slash is fine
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


def deny_name_reason(kind: str, parts: list, write: bool = False) -> str:
    """Name rules for a root-relative path (kind: files|apps|downloads|live; for live, parts are relative to the app
    folder). '' = allowed."""
    low = [p.lower() for p in parts]
    for i, n in enumerate(low):
        if n == ".git":
            return ".git folders are not shown"
        if n.startswith(".env"):
            return ".env files hold secrets and are not shown"
        if n.endswith(DENY_EXT) or n in DENY_NAMES:
            return "key and sign-in files are not shown"
        if n == "config.json" and "data" in low[:i]:
            return "config.json in a data folder holds secrets and is not shown"
        if n == "gateway.json" and i > 0 and low[i - 1] == "reversetradinggateway":
            return "the gateway configuration is not shown"
        if n == "appdata":
            return "AppData is not shown"
        if n == "data":
            if kind == "live":
                if i != 0:
                    return "data folders of live apps are private"
                rest = low[1:]
                ok = (not rest or rest == ["server.log"] or rest == ["crash-reports"]
                      or (len(rest) == 2 and rest[0] == "crash-reports" and rest[1].endswith(".txt")))
                if not ok:
                    return "only server.log and crash-reports\\*.txt are shown from a live app's data folder"
            elif kind == "apps":
                return "data folders hold app secrets and are not shown"
    if write:
        if kind in ("files", "apps") and low and low[0] in ST_ROOT_INTERNAL:
            return "Syncthing's own files can't be changed here"
        for n in low:
            if n.startswith("~syncthing~") or (n.startswith(".syncthing.") and n.endswith(".tmp")):
                return "Syncthing temporary files can't be changed here"
            if n.endswith(PART_SUFFIX) or n.endswith(".hubtmp"):
                return "temporary upload files can't be changed here"
    return ""


def _norm(p) -> str:
    return os.path.normcase(os.path.abspath(str(p))).rstrip("\\/")


def _inside(child: str, parent: str) -> bool:
    return child == parent or child.startswith(parent + os.sep)


def _lstat(p):
    try:
        return os.lstat(p)
    except (FileNotFoundError, NotADirectoryError):
        return None


def is_link(st) -> bool:
    """A junction / symlink / other name-surrogate reparse point (OneDrive placeholders are NOT links)."""
    if st is None:
        return False
    attrs = getattr(st, "st_file_attributes", 0)
    tag = getattr(st, "st_reparse_tag", 0)
    return bool(attrs & REPARSE) and bool(tag & NAME_SURROGATE)


def _disposition(name: str, inline: bool = False) -> str:
    ascii_name = re.sub(r"[^A-Za-z0-9._ ()-]", "_", name).strip() or "download"
    kind = "inline" if inline else "attachment"
    return f"{kind}; filename=\"{ascii_name}\"; filename*=UTF-8''{urllib.parse.quote(name, safe='')}"


class Root:
    def __init__(self, rid: str, label: str, path, rw: bool, kind: str, versions_folder: str | None = None):
        self.id, self.label, self.rw, self.kind = rid, label, rw, kind
        self.path = Path(path) if path else None
        self.versions_folder = versions_folder

    def public(self) -> dict:
        return {"id": self.id, "label": self.label, "rw": self.rw, "kind": self.kind,
                "path": str(self.path) if self.path else "", "versions_folder": self.versions_folder,
                "exists": bool(self.path and self.path.is_dir()) if self.kind != "live" else True}


class Target:
    """A resolved, checked path. parts = root-relative parts as asked; path = full path (long names)."""

    def __init__(self, root: Root, parts: list, path: Path | None, base: Path | None, app: str = ""):
        self.root, self.parts, self.path, self.base, self.app = root, parts, path, base, app
        self.rel = "/".join(parts)
        st = _lstat(path) if path is not None else None
        self.exists = st is not None
        self.is_dir = bool(path is not None and self.exists and path.is_dir())


# ---- the Files object ----------------------------------------------------------------------------------------------

class Files:
    def __init__(self, ctx):
        self.ctx = ctx
        self.log = ctx.logger("files")
        self._locks: dict = {}
        self._locks_guard = threading.Lock()
        self.uploads_dir = ctx.paths.tmp / "uploads"

    # -- roots --
    def roots(self) -> dict:
        p = self.ctx.paths
        return {"files": Root("files", "Cloud Files", p.files_ws, True, "files", "files"),
                "apps": Root("apps", "Cloud Apps", p.apps_ws, True, "apps", "apps"),
                "downloads": Root("downloads", "Server Downloads", p.server_downloads, True, "downloads"),
                "live": Root("live", "Live apps (read-only)", None, False, "live")}

    def live_apps(self) -> dict:
        """{display name: (app id, live folder)} for the live root."""
        ctx = self.ctx
        found: list = []
        for aid, L in (ctx.conf.get("legacy") or {}).items():
            if isinstance(L, dict) and L.get("live"):
                found.append((str(aid), Path(L["live"])))
        nal = ctx.paths.new_apps_live
        if nal.is_dir():
            try:
                for e in sorted(os.scandir(nal), key=lambda e: e.name.lower()):
                    if e.name.startswith((".", "_")) or not e.is_dir(follow_symlinks=False):
                        continue
                    if is_link(_lstat(e.path)):
                        continue
                    found.append((e.name, Path(e.path)))
            except OSError:
                pass
        out: dict = {}
        for aid, path in found:
            if not path.is_dir():
                continue
            name = path.name
            if name.lower() in {k.lower() for k in out}:
                name = f"{path.name} ({aid})"
            out[name] = (aid, path)
        return out

    def private_dirs(self) -> list:
        """Normalised paths that are never shown (the hub's own folder, AppData, gateway.json)."""
        ctx = self.ctx
        p = ctx.paths
        out = [LIVE_HOME, p.code_root]
        if ctx.test:
            # a test home also holds its test Cloud folders, so only the hub's own sub-folders are private
            # (not p.downloads: in a test home it is the same folder as the test "Server Downloads" root)
            out += [p.secrets, p.state, p.syncthing_home, p.syncthing_dir, p.logs, p.trash, p.tmp, p.stage,
                    p.releases, p.retired, p.doctor, p.agent, p.marker, p.conf_file]
        else:
            out.append(p.home)
        prof = Path(os.environ.get("USERPROFILE") or Path.home())
        out.append(prof / "AppData")
        for k in ("LOCALAPPDATA", "APPDATA"):
            v = os.environ.get(k)
            if v:
                out.append(Path(v))
        out.append(prof / "ReverseTradingGateway" / "gateway.json")
        out.append(p.launcher_apps.parent / "gateway.json")
        seen, res = set(), []
        for d in out:
            for form in {_norm(d), _norm(os.path.realpath(str(d)))}:
                if form not in seen:
                    seen.add(form)
                    res.append(form)
        return res

    def _private(self, full) -> bool:
        n = _norm(full)
        return any(_inside(n, d) for d in self.private_dirs())

    # -- resolve --
    def resolve(self, rid, rel, *, write: bool = False) -> Target:
        roots = self.roots()
        root = roots.get(str(rid or ""))
        if root is None:
            raise HttpError(404, "no such root")
        parts = split_rel(rel)
        if write and not root.rw:
            raise HttpError(403, f"{root.label} is read-only")
        app = ""
        if root.kind == "live":
            if not parts:
                return Target(root, [], None, None)
            apps = self.live_apps()
            hit = next((k for k in apps if k.lower() == parts[0].lower()), None)
            if hit is None:
                raise HttpError(404, "no such live app")
            app = hit
            base = apps[hit][1]
            sub = parts[1:]
        else:
            base = root.path
            sub = parts
        if base is None or not base.is_dir():
            raise HttpError(404, f"{root.label} folder does not exist on the server")
        reason = deny_name_reason(root.kind, sub, write)
        if reason:
            raise HttpError(403, reason)
        base_real = os.path.realpath(str(base))
        cur = Path(base_real)
        for i, name in enumerate(sub):
            cur = cur / name
            st = _lstat(cur)
            if st is None:
                break
            if is_link(st):
                raise HttpError(403, "links (junctions and symbolic links) are not followed")
            if i < len(sub) - 1 and not cur.is_dir():
                raise HttpError(404, "not a folder: " + "/".join(parts[:i + 1 + (1 if app else 0)]))
        full = Path(base_real).joinpath(*sub) if sub else Path(base_real)
        real = os.path.realpath(str(full))
        nb, nr = _norm(base_real), _norm(real)
        if not _inside(nr, nb):
            raise HttpError(403, "that path leads outside the folder")
        real_parts = [x for x in os.path.relpath(real, base_real).replace("\\", "/").split("/") if x not in ("", ".")]
        reason = deny_name_reason(root.kind, real_parts, write)
        if reason:
            raise HttpError(403, reason)
        if self._private(real):
            raise HttpError(403, "this folder is private to the server")
        return Target(root, parts, Path(real) if sub else Path(base_real), Path(base_real), app)

    # -- list --
    def list(self, rid, rel) -> dict:
        t = self.resolve(rid, rel)
        root = t.root
        out = {"root": root.id, "path": t.rel, "rw": root.rw, "label": root.label, "entries": [], "truncated": False,
               "versions_folder": root.versions_folder}
        if root.kind == "live" and not t.parts:
            for name, (aid, path) in self.live_apps().items():
                try:
                    mt = int(path.stat().st_mtime)
                except OSError:
                    mt = None
                out["entries"].append({"name": name, "dir": True, "size": None, "mtime": mt, "app_id": aid})
            return out
        if not t.exists:
            raise HttpError(404, "not found")
        if not t.is_dir:
            raise HttpError(400, "not a folder")
        # the real (long-name) parts, so an 8.3 alias of a folder can't dodge the name rules for what is inside it
        sub = [x for x in os.path.relpath(str(t.path), str(t.base)).replace("\\", "/").split("/") if x not in ("", ".")]
        private = self.private_dirs()
        entries = []
        try:
            it = os.scandir(t.path)
        except PermissionError:
            raise HttpError(403, "Windows refused to open that folder")
        with it:
            for e in it:
                name = e.name
                low = name.lower()
                if low.startswith("~syncthing~") or (low.startswith(".syncthing.") and low.endswith(".tmp")):
                    continue
                if not sub and low == ".stfolder":
                    continue
                if deny_name_reason(root.kind, sub + [name]):
                    continue
                n = _norm(e.path)
                if any(_inside(n, d) for d in private):
                    continue
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                rec = {"name": name, "dir": False, "size": None, "mtime": int(st.st_mtime)}
                if is_link(st):
                    rec["link"] = True
                    rec["dir"] = bool(st.st_file_attributes & 0x10)
                elif e.is_dir(follow_symlinks=False):
                    rec["dir"] = True
                else:
                    rec["size"] = st.st_size
                    if low.endswith(PART_SUFFIX):
                        rec["partial"] = True
                entries.append(rec)
                if len(entries) >= LIST_MAX:
                    out["truncated"] = True
                    break
        entries.sort(key=lambda r: (not r["dir"], r["name"].casefold()))
        out["entries"] = entries
        return out

    # -- download --
    def get(self, rid, rel, preview: bool = False, tail: bool = False):
        t = self.resolve(rid, rel)
        if not t.exists or t.path is None:
            raise HttpError(404, "not found")
        if t.is_dir:
            raise HttpError(400, "folders can't be downloaded here; use the Cloud folder on your PC")
        size = t.path.stat().st_size
        name = t.path.name
        sec = {"Content-Security-Policy": "default-src 'none'; sandbox"}
        if preview:
            ext = t.path.suffix.lower()
            if ext in IMAGE_TYPES:
                if size > PREVIEW_IMAGE_MAX:
                    raise HttpError(413, "picture too big to preview", size=size, max=PREVIEW_IMAGE_MAX)
                return 200, File(t.path, IMAGE_TYPES[ext], headers={**sec,
                                                                     "Content-Disposition": _disposition(name, True)})
            with open(t.path, "rb") as fh:
                if tail and size > PREVIEW_TEXT_MAX:
                    fh.seek(size - PREVIEW_TEXT_MAX)
                data = fh.read(PREVIEW_TEXT_MAX)
            if b"\x00" in data[:8192]:
                raise HttpError(415, "this file is not text; download it instead")
            text = data.decode("utf-8", errors="replace")
            hdr = {**sec, "X-Truncated": "1" if size > PREVIEW_TEXT_MAX else "0", "X-Size": str(size)}
            return 200, text, "text/plain; charset=utf-8", hdr
        if size > MAX_DOWNLOAD:
            raise HttpError(413, "This file is bigger than 100 MB. Big files come through the Cloud folder on your PC "
                                 "(Syncthing), not the dashboard.", size=size, max=MAX_DOWNLOAD)
        return 200, File(t.path, "application/octet-stream",
                         headers={**sec, "Content-Disposition": _disposition(name), "X-Size": str(size)})

    # -- upload (chunked, resumable) --
    def _lock_for(self, key: str) -> threading.Lock:
        with self._locks_guard:
            lk = self._locks.get(key)
            if lk is None:
                lk = self._locks[key] = threading.Lock()
            return lk

    def _meta_path(self, t: Target) -> Path:
        key = hashlib.sha1(f"{t.root.id}\n{_norm(t.path)}".encode("utf-8")).hexdigest()
        return self.uploads_dir / f"{key}.json"

    @staticmethod
    def _part(t: Target) -> Path:
        return t.path.with_name(t.path.name + PART_SUFFIX)

    def upload_status(self, rid, rel, total, fmod="") -> dict:
        t = self.resolve(rid, rel, write=True)
        if not t.parts:
            raise HttpError(400, "a file name is required")
        meta = _state.read_json(self._meta_path(t), default=None)
        part = self._part(t)
        have = 0
        if isinstance(meta, dict) and meta.get("total") == total and (not fmod or str(meta.get("fmod") or "") == fmod):
            st = _lstat(part)
            if st is not None and not is_link(st):
                have = min(int(st.st_size), int(total))
        return {"have": have, "exists": t.exists, "is_dir": t.is_dir}

    def upload(self, rid, rel, offset: int, total: int, body: bytes, fmod: str = "", overwrite: bool = False) -> dict:
        t = self.resolve(rid, rel, write=True)
        if not t.parts or (t.root.kind == "live"):
            raise HttpError(400, "a file name is required")
        if offset < 0 or total < 0:
            raise HttpError(400, "offset and total must be >= 0")
        if offset + len(body) > total:
            raise HttpError(400, "this chunk goes past the end of the file")
        if not body and offset < total:
            raise HttpError(400, "empty chunk")
        if t.is_dir:
            raise HttpError(409, "a folder with that name exists")
        part = self._part(t)
        meta_p = self._meta_path(t)
        with self._lock_for(str(meta_p)):
            pst = _lstat(part)
            if pst is not None and (is_link(pst) or part.is_dir()):
                raise HttpError(403, "the temporary upload file is not a plain file")
            if offset == 0:
                if t.exists and not overwrite:
                    raise HttpError(409, "a file with that name exists", exists=True)
                try:
                    free = self.disk_free(t.base)
                except OSError:
                    free = None
                if free is not None and total > max(0, free - MIN_FREE_AFTER):
                    raise HttpError(507, f"not enough free space on the server for this file "
                                         f"({total / GB:.1f} GB; {free / GB:.1f} GB free, 3 GB must stay free)")
                self._make_parents(t)
                _state.write_json_atomic(meta_p, {"root": t.root.id, "path": t.rel, "target": str(t.path),
                                                  "part": str(part), "total": total, "fmod": fmod,
                                                  "started": time.time(), "updated": time.time()})
                with open(part, "wb") as fh:
                    fh.write(body)
                    fh.flush()
                    os.fsync(fh.fileno())
            else:
                meta = _state.read_json(meta_p, default=None)
                have = int(pst.st_size) if pst is not None else 0
                if not isinstance(meta, dict) or meta.get("total") != total \
                        or (fmod and str(meta.get("fmod") or "") not in ("", fmod)):
                    raise HttpError(409, "this upload is not known (any more); start again from 0", have=0)
                if have != offset:
                    raise HttpError(409, f"the server has {have} bytes of this file; continue from there", have=have)
                if offset + len(body) >= total and _lstat(t.path) is not None and not overwrite:
                    # ask before the last chunk is written, so a "Replace" answer simply sends it again
                    raise HttpError(409, "a file with that name exists", exists=True, have=have)
                with open(part, "ab") as fh:
                    fh.write(body)
                    fh.flush()
                    os.fsync(fh.fileno())
                meta["updated"] = time.time()
                _state.write_json_atomic(meta_p, meta)
            have = offset + len(body)
            if have < total:
                return {"ok": True, "done": False, "have": have, "total": total}
            # complete: the old file (if any) goes to the trash, then the part takes its name
            if _lstat(t.path) is not None:
                if not overwrite:
                    raise HttpError(409, "a file with that name exists", exists=True, have=have)
                self.to_trash(t, reason="replaced by an upload")
            self._replace(part, t.path)
            try:
                meta_p.unlink()
            except OSError:
                pass
            self.log.info("upload finished: %s/%s (%d bytes)", t.root.id, t.rel, total)
            return {"ok": True, "done": True, "have": total, "total": total, "path": t.rel}

    @staticmethod
    def disk_free(path) -> int:
        """Free bytes on the drive of `path` (tests patch this)."""
        return shutil.disk_usage(str(path)).free

    def _make_parents(self, t: Target) -> None:
        """Create missing parent folders inside the root (each name was validated by split_rel/deny rules)."""
        parent = t.path.parent
        if parent.is_dir():
            return
        base = _norm(t.base)
        missing = []
        p = parent
        while not p.exists():
            if not _inside(_norm(p), base):
                raise HttpError(403, "that path leads outside the folder")
            missing.append(p)
            p = p.parent
        if is_link(_lstat(p)):
            raise HttpError(403, "links (junctions and symbolic links) are not followed")
        for d in reversed(missing):
            os.mkdir(d)

    @staticmethod
    def _replace(src: Path, dst: Path) -> None:
        end = time.time() + 10
        while True:
            try:
                os.replace(src, dst)
                return
            except PermissionError:
                if time.time() > end:
                    raise HttpError(409, "the file is in use on the server; try again in a moment")
                time.sleep(0.2)

    def cleanup_uploads(self, now: float | None = None) -> int:
        """Remove .hubpart files of uploads that were abandoned more than 3 days ago (only files this module made)."""
        now = time.time() if now is None else now
        n = 0
        if not self.uploads_dir.is_dir():
            return 0
        for m in self.uploads_dir.glob("*.json"):
            meta = _state.read_json(m, default=None)
            if isinstance(meta, dict) and now - float(meta.get("updated") or 0) < STALE_UPLOAD_S:
                continue
            part = Path(str((meta or {}).get("part") or ""))
            if part.name.endswith(PART_SUFFIX):
                st = _lstat(part)
                if st is not None and not is_link(st) and part.is_file():
                    try:
                        part.unlink()
                    except OSError:
                        continue
            try:
                m.unlink()
                n += 1
            except OSError:
                pass
        return n

    # -- mkdir / delete --
    def mkdir(self, rid, rel) -> dict:
        t = self.resolve(rid, rel, write=True)
        if not t.parts:
            raise HttpError(400, "a folder name is required")
        if t.exists:
            raise HttpError(409, "something with that name already exists")
        if not t.path.parent.is_dir():
            raise HttpError(404, "the parent folder does not exist")
        os.mkdir(t.path)
        self.log.info("folder created from the dashboard: %s/%s", t.root.id, t.rel)
        return {"ok": True, "path": t.rel}

    def delete(self, rid, rel) -> dict:
        t = self.resolve(rid, rel, write=True)
        if not t.parts:
            raise HttpError(400, "the top folder can't be deleted")
        if not t.exists:
            raise HttpError(404, "not found")
        item = self.to_trash(t)
        self.log.info("moved to the trash from the dashboard: %s/%s -> %s", t.root.id, t.rel, item["id"])
        return {"ok": True, "trash_id": item["id"], "path": t.rel}

    # -- trash --
    def to_trash(self, t: Target, reason: str = "deleted from the dashboard") -> dict:
        trash = self.ctx.paths.trash
        trash.mkdir(parents=True, exist_ok=True)
        tid = time.strftime("%Y%m%d-%H%M%S") + "-" + os.urandom(3).hex()
        d = trash / tid
        d.mkdir()
        is_dir = t.path.is_dir()
        if is_dir:
            size, files = _dir_size(t.path)
        else:
            size, files = t.path.stat().st_size, 1
        dest = d / t.path.name
        try:
            self._replace(t.path, dest)
        except OSError as e:
            try:
                d.rmdir()
            except OSError:
                pass
            if isinstance(e, PermissionError):
                raise HttpError(409, "the file or folder is in use on the server; try again in a moment")
            raise HttpError(409, f"could not move it to the trash ({type(e).__name__})")
        except HttpError:
            try:
                d.rmdir()
            except OSError:
                pass
            raise
        item = {"id": tid, "root": t.root.id, "path": t.rel, "name": t.path.name, "is_dir": is_dir, "size": size,
                "files": files, "deleted_at": int(time.time()), "reason": reason}
        _state.write_json_atomic(trash / f"{tid}.json", item)
        return item

    def trash_list(self) -> dict:
        trash = self.ctx.paths.trash
        items = []
        if trash.is_dir():
            for m in trash.glob("*.json"):
                if not TRASH_ID.match(m.stem):
                    continue
                rec = _state.read_json(m, default=None)
                if isinstance(rec, dict) and (trash / m.stem).is_dir():
                    items.append({k: rec.get(k) for k in ("id", "root", "path", "name", "is_dir", "size", "files",
                                                          "deleted_at", "reason")})
        items.sort(key=lambda r: str(r.get("id") or ""), reverse=True)
        return {"items": items[:500], "count": len(items),
                "total_bytes": sum(int(r.get("size") or 0) for r in items)}

    def trash_restore(self, tid) -> dict:
        tid = str(tid or "")
        if not TRASH_ID.match(tid):
            raise HttpError(400, "bad trash id")
        trash = self.ctx.paths.trash
        rec = _state.read_json(trash / f"{tid}.json", default=None)
        if not isinstance(rec, dict):
            raise HttpError(404, "not in the trash")
        src = trash / tid / str(rec.get("name") or "")
        if not rec.get("name") or _lstat(src) is None:
            raise HttpError(404, "the trashed item is missing")
        t = self.resolve(rec.get("root"), rec.get("path"), write=True)
        if t.exists:
            raise HttpError(409, "something with that name is there now; rename or delete it first")
        self._make_parents(t)
        self._replace(src, t.path)
        try:
            (trash / tid).rmdir()
        except OSError:
            pass
        try:
            (trash / f"{tid}.json").unlink()
        except OSError:
            pass
        self.log.info("restored from the trash: %s/%s", t.root.id, t.rel)
        return {"ok": True, "root": t.root.id, "path": t.rel}


def _dir_size(root, limit: int = 500_000) -> tuple:
    total = files = seen = 0
    stack = [str(root)]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    seen += 1
                    if seen > limit:
                        return total, files
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if is_link(st):
                        continue
                    if e.is_dir(follow_symlinks=False):
                        stack.append(e.path)
                    else:
                        total += st.st_size
                        files += 1
        except OSError:
            continue
    return total, files


def _int_q(req, name: str, required: bool = True, default: int = 0) -> int:
    v = req.query.get(name)
    if v is None or v == "":
        if required:
            raise HttpError(400, f"{name} is required")
        return default
    if not re.fullmatch(r"\d{1,15}", v):
        raise HttpError(400, f"{name} must be a whole number")
    return int(v)


def _fmod(req) -> str:
    v = str(req.query.get("fmod") or "")
    return v if re.fullmatch(r"\d{0,20}", v) else ""


# ---- routes --------------------------------------------------------------------------------------------------------

def start(ctx):
    f = Files(ctx)
    ctx.files = f
    web = ctx.web

    @web.route("GET", "/api/files/roots")
    def roots(req):
        return 200, {"roots": [r.public() for r in f.roots().values()], "max_download": MAX_DOWNLOAD,
                     "max_chunk": MAX_CHUNK}

    @web.route("GET", "/api/files/list")
    def list_(req):
        return 200, f.list(req.query.get("root"), req.query.get("path") or "")

    @web.route("GET", "/api/files/get")
    def get(req):
        return f.get(req.query.get("root"), req.query.get("path") or "", preview=req.query.get("preview") == "1",
                     tail=req.query.get("tail") == "1")

    @web.route("GET", "/api/files/upload-status")
    def upload_status(req):
        return 200, f.upload_status(req.query.get("root"), req.query.get("path") or "", _int_q(req, "total"),
                                    _fmod(req))

    @web.route("POST", "/api/files/upload", max_body=MAX_CHUNK)
    def upload(req):
        return 200, f.upload(req.query.get("root"), req.query.get("path") or "", _int_q(req, "offset"),
                             _int_q(req, "total"), req.body or b"", _fmod(req), req.query.get("overwrite") == "1")

    @web.route("POST", "/api/files/mkdir", max_body=8192)
    def mkdir(req):
        b = json_body(req)
        return 200, f.mkdir(b.get("root"), b.get("path"))

    @web.route("POST", "/api/files/delete", max_body=8192)
    def delete(req):
        b = json_body(req)
        return 200, f.delete(b.get("root"), b.get("path"))

    @web.route("GET", "/api/files/trash")
    def trash(req):
        return 200, f.trash_list()

    @web.route("POST", "/api/files/trash/restore", max_body=4096)
    def trash_restore(req):
        b = json_body(req)
        return 200, f.trash_restore(b.get("id"))

    # (wrapped: ctx.every would take a returned number as the next delay)
    ctx.every("files-cleanup", 6 * 3600, lambda: (f.cleanup_uploads(), None)[1], first_delay_s=120)
    return f


def stop(ctx):
    return None
