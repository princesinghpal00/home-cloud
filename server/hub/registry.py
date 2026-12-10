"""Which apps exist in the synced workspace (spec 4.2 "Registry").

Scans the first-level directories of Cloud\\Apps (skipping names starting with "_" or ".", reparse points and ignored
names), the root of folder "rt", and each Cloud\\Extra\\*. A directory is a legacy app (matched by fingerprint, then by
name), a new app (it has server-app.json), or files-only (a guessed manifest is offered under _server\\suggested).
"""
from __future__ import annotations

import os
import stat as _stat
from dataclasses import dataclass, field
from pathlib import Path

from . import legacy as _legacy
from . import manifest as _manifest
from .ignore import IgnoreError, Matcher, read_template


@dataclass
class AppInfo:
    id: str
    name: str
    kind: str                      # "legacy" | "new"
    folder_id: str                 # "apps" | "rt" | "app-<slug>"
    rel: str                       # the app's directory inside the Syncthing folder ("" = the folder root)
    workspace: Path
    ws_root: Path
    ignore_kind: str               # "apps" | "single"
    live: Path
    conf: dict
    manifest: dict | None = None
    errors: list = field(default_factory=list)
    legacy_id: str | None = None

    @property
    def prefix(self) -> str:
        return f"{self.rel}/" if self.rel else ""

    def as_dict(self) -> dict:
        return {"id": self.id, "name": self.name, "kind": self.kind, "folder": self.folder_id, "rel": self.rel,
                "workspace": str(self.workspace), "live": str(self.live), "errors": list(self.errors)}


def _template_matcher(kind: str, base_dir=None) -> Matcher:
    """The template's local rules with the shared (.stglobalignore) rules in place of its #include line."""
    local = read_template(kind, "local").decode("utf-8-sig")
    shared = read_template(kind, "shared").decode("utf-8-sig")
    out = []
    for line in local.splitlines():
        if line.strip().startswith("#include"):
            out.extend(x for x in shared.splitlines() if not x.strip().startswith(("#include", "#escape")))
        else:
            out.append(line)
    return Matcher.from_text("\n".join(out), base_dir=base_dir)


def legacy_tree_matcher(ctx, entry: dict):
    """(matcher, prefix) for a legacy app before the registry has seen its workspace: folder "rt" when the RT
    workspace holds this app, else Cloud\\Apps\\<name>."""
    rt = Path(ctx.paths.rt_ws)
    if rt.is_dir() and _legacy.fingerprint_match(rt, entry):
        return folder_matcher(rt, "single"), ""
    return folder_matcher(ctx.paths.apps_ws, "apps"), str(entry.get("name") or "") + "/"


def folder_matcher(root, kind: str) -> Matcher:
    """The ignore matcher of a Syncthing folder root: its own .stignore (with the shared include), or the template
    rules when the folder has none yet."""
    p = Path(root) / ".stignore"
    if p.is_file():
        try:
            return Matcher(p)
        except IgnoreError:
            pass
    return _template_matcher(kind, base_dir=root)


def apps_matcher(ctx) -> Matcher:
    return folder_matcher(ctx.paths.apps_ws, "apps")


def _is_reparse(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return True
    return bool(getattr(st, "st_file_attributes", 0) & 0x400) or _stat.S_ISLNK(st.st_mode)


def _has_content(root: Path) -> bool:
    try:
        for e in os.scandir(root):
            if e.name.lower() not in (".stfolder", ".stignore", ".stglobalignore", ".stversions"):
                return True
    except OSError:
        return False
    return False


def new_app_conf(m: dict, conf: dict) -> dict:
    trades = bool(m.get("trades"))
    checks = ["status_lt_500"] + (["is_engine"] if trades else [])
    env_test = {k: str(v) for k, v in (m.get("env_test") or {}).items()
                if isinstance(m.get("env_test"), dict) and isinstance(k, str)}
    return {
        "name": m["name"], "port": m.get("port", "auto"), "health": m.get("health", "/"),
        "restart": m.get("restart", "kill"), "trades": trades, "protected": bool(m.get("protected")),
        "deploy": "ask" if trades and m.get("deploy") == "auto" else m.get("deploy", "auto"),
        "quiet_s": float(120 if trades else m.get("quiet_s", 20)), "import_check": m.get("import_check"),
        "test": m.get("test"), "test_timeout_s": float(m.get("test_timeout_s", 900)), "guard": m.get("guard") or {},
        "fixer_lock": {}, "blackout_ny": [], "env_test": env_test, "run": m.get("run"),
        "headers": list(m.get("headers") or []), "requirements": m.get("requirements"),
        "allow_source_build": bool(m.get("allow_source_build")), "health_checks": checks,
        "health_window_s": 90.0, "engine_check": trades,
        "class": "new trading app" if trades else "new web app", "entry": _manifest.entry_point(m.get("run") or []),
    }


class ScanResult:
    def __init__(self):
        self.apps: dict = {}             # id -> AppInfo
        self.files_only: list = []       # [(folder_id, rel, path)]
        self.suggested: dict = {}        # slug -> {"folder", "rel", "manifest"}
        self.problems: list = []         # [{"folder", "rel", "path", "error"}]
        self.by_dir: dict = {}           # (folder_id, rel.casefold()) -> id


def scan(ctx, known: dict | None = None) -> ScanResult:
    """known: {app_id: state dict} so a renamed new app keeps its live folder."""
    known = known or {}
    res = ScanResult()
    table = ctx.conf.get("legacy") or {}
    p = ctx.paths

    def consider(folder_id: str, rel: str, path: Path, ws_root: Path, ignore_kind: str):
        lid = _legacy.match(path, table)
        if lid:
            entry = table[lid]
            c = _legacy.entry_conf(lid, entry, ctx.conf)
            info = AppInfo(lid, c["name"], "legacy", folder_id, rel, path, ws_root, ignore_kind,
                           Path(entry.get("live") or ""), c, None, [], lid)
        else:
            m, errs = _manifest.load(path, ctx.conf)
            if m is None and not errs:
                res.files_only.append((folder_id, rel, str(path)))
                sug = _manifest.suggest(path)
                if sug:
                    res.suggested[sug["id"]] = {"folder": folder_id, "rel": rel, "path": str(path), "manifest": sug}
                return
            if m is None or not _manifest.ID_RE.match(str(m.get("id") or "")):
                res.problems.append({"folder": folder_id, "rel": rel, "path": str(path),
                                     "error": "; ".join(errs) or "server-app.json has no usable id"})
                return
            c = new_app_conf(m, ctx.conf)
            prev = known.get(m["id"]) or {}
            live = Path(prev["live"]) if prev.get("live") and prev.get("kind") == "new" else p.new_apps_live / m["id"]
            info = AppInfo(m["id"], c["name"], "new", folder_id, rel, path, ws_root, ignore_kind, live, c, m,
                           list(errs), None)
        if info.id in res.apps:
            other = res.apps[info.id]
            res.problems.append({"folder": folder_id, "rel": rel, "path": str(path),
                                 "error": f"app id {info.id!r} is already used by {other.workspace}"})
            return
        res.apps[info.id] = info
        res.by_dir[(folder_id, rel.casefold())] = info.id

    # Cloud\Apps\<D>
    apps_ws = Path(p.apps_ws)
    if apps_ws.is_dir():
        m = folder_matcher(apps_ws, "apps")
        try:
            entries = sorted(os.scandir(apps_ws), key=lambda e: e.name.casefold())
        except OSError:
            entries = []
        for e in entries:
            if e.name.startswith(("_", ".")):
                continue
            path = Path(e.path)
            try:
                if not e.is_dir(follow_symlinks=False) or _is_reparse(path):
                    continue
            except OSError:
                continue
            if m.match(e.name).ignored:
                continue
            consider("apps", e.name, path, apps_ws, "apps")
    # folder "rt" (root)
    rt = Path(p.rt_ws)
    if rt.is_dir() and not _is_reparse(rt) and _has_content(rt):
        consider("rt", "", rt, rt, "single")
    # Cloud\Extra\<name> (folders "app-<slug>")
    extra = Path(p.extra_ws)
    if extra.is_dir():
        try:
            entries = sorted(os.scandir(extra), key=lambda e: e.name.casefold())
        except OSError:
            entries = []
        for e in entries:
            path = Path(e.path)
            try:
                if not e.is_dir(follow_symlinks=False) or _is_reparse(path) or e.name.startswith((".", "_")):
                    continue
            except OSError:
                continue
            if _has_content(path):
                consider("app-" + _manifest.slug(e.name), "", path, path, "single")
    return res


def matcher_for(info: AppInfo) -> Matcher:
    return folder_matcher(info.ws_root, info.ignore_kind)
