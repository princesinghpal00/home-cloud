"""The three legacy apps (Reverse Trading, Hankotrade, Trading View Copy): defaults, matching and the baseline.

DEFAULTS is the spec 4.2 table (hub.config reads it for a live install). Matching (spec 4.2): by fingerprint first
(every "fingerprint" file present and no "not" file), then by folder name. baseline(ctx) (called by "hub.py init")
hashes each live app into its first release ("r-baseline-<stamp>") unless the app already has a release.
"""
from __future__ import annotations

import copy
import json
import time
from pathlib import Path

from . import config as _config

DEFAULTS: dict = json.loads(_config.LEGACY_FALLBACK_JSON)

# Health checks per class (spec 4.3). A legacy entry may list its own "health_checks" (tests do).
CHECKS_TRADING_LIVE = ["status", "started", "loop_age", "prices", "not_stale", "is_engine"]
CHECKS_TRADING_DEMO = ["status", "started", "is_engine"]
CHECKS_READ_ONLY = ["status", "started"]


def defaults() -> dict:
    return copy.deepcopy(DEFAULTS)


def app_class(entry: dict) -> str:
    """trading-live | trading-demo | read-only (spec 4.3)."""
    if entry.get("trades") and entry.get("blackout_ny"):
        return "trading-live"
    if entry.get("trades"):
        return "trading-demo"
    return "read-only"


def health_checks(entry: dict) -> list:
    if isinstance(entry.get("health_checks"), list):
        return [str(x) for x in entry["health_checks"]]
    return {"trading-live": CHECKS_TRADING_LIVE, "trading-demo": CHECKS_TRADING_DEMO}.get(app_class(entry),
                                                                                        CHECKS_READ_ONLY)


def health_window_s(entry: dict) -> float:
    if isinstance(entry.get("health_window_s"), (int, float)):
        return float(entry["health_window_s"])
    return 180.0 if app_class(entry) == "trading-live" else 90.0


def _exists(folder: Path, rel: str) -> bool:
    try:
        return (folder / rel).is_file()
    except OSError:
        return False


def fingerprint_match(folder, entry: dict) -> bool:
    folder = Path(folder)
    fp = entry.get("fingerprint") or []
    if not fp:
        return False
    return all(_exists(folder, f) for f in fp) and not any(_exists(folder, f) for f in entry.get("not") or [])


def match(folder, table: dict) -> str | None:
    """The legacy id a workspace folder is, or None. Fingerprint first (a unique match), then the folder name."""
    folder = Path(folder)
    hits = [k for k, e in (table or {}).items() if isinstance(e, dict) and fingerprint_match(folder, e)]
    if len(hits) == 1:
        return hits[0]
    name = folder.name.casefold()
    for k, e in (table or {}).items():
        if isinstance(e, dict) and str(e.get("name", "")).casefold() == name:
            if not hits or k in hits:
                return k
    return None


def entry_conf(app_id: str, entry: dict, conf: dict) -> dict:
    """The normalized settings the deployer uses for a legacy app."""
    e = copy.deepcopy(entry)
    mode = e.get("deploy", "auto")
    if app_id == "reverse-trading" and mode == "ask" and conf.get("rt_auto_approved"):
        mode = "auto"                                  # spec 4.2: the owner's single yes (L9)
    out = {
        "name": e.get("name") or app_id, "port": e.get("port"), "health": e.get("health", "/api/status"),
        "restart": e.get("restart", "self"), "trades": bool(e.get("trades")), "protected": bool(e.get("protected", True)),
        "deploy": mode, "quiet_s": float(e.get("quiet_s", 60)), "import_check": e.get("import_check"),
        "test": e.get("test"), "test_timeout_s": float(e.get("test_timeout_s", 900)), "guard": e.get("guard") or {},
        "fixer_lock": e.get("fixer_lock") or {}, "blackout_ny": e.get("blackout_ny") or [],
        "env_test": e.get("env_test") or {}, "run": e.get("run"), "headers": e.get("headers") or [],
        "requirements": None, "allow_source_build": False, "health_checks": health_checks(e),
        "health_window_s": health_window_s(e), "engine_check": bool(e.get("engine_check", e.get("trades", False))),
        "class": app_class(e), "entry": "server.py", "live": e.get("live", ""),
    }
    return out


def baseline(ctx) -> dict:
    """spec 4.6: hash each live legacy app; its first release is that baseline. Idempotent: an app that already has a
    release keeps it. Never reads data\\ (the walker never enters it)."""
    from . import promote
    from .registry import legacy_tree_matcher
    out = {}
    table = ctx.conf.get("legacy") or {}
    rel_store = promote.Releases(ctx)
    for app_id, entry in table.items():
        if not isinstance(entry, dict) or not entry.get("live"):
            continue
        live = Path(entry["live"])
        st_path = ctx.paths.apps_state / f"{app_id}.json"
        cur = ctx.state.read_json(st_path, default={}) or {}
        if cur.get("release"):
            out[app_id] = {"skipped": "already has a release", "release": cur["release"]}
            continue
        if not live.is_dir():
            out[app_id] = {"skipped": f"live folder {live} not found"}
            continue
        matcher, prefix = legacy_tree_matcher(ctx, dict(entry, name=entry.get("name") or live.name))
        tree = promote.AppTree(matcher, prefix)
        files = promote.build_manifest(live, tree)
        rel = "r-baseline-" + time.strftime("%Y%m%d-%H%M%S")
        rel_store.create_from(app_id, rel, live, files, kind="baseline", deploy="")
        e = entry_conf(app_id, entry, ctx.conf)

        def upd(obj, rel=rel, e=e, app_id=app_id, live=live):
            obj = obj or {}
            obj.update({"id": app_id, "name": e["name"], "kind": "legacy", "live": str(live), "port": e["port"],
                        "release": rel, "history": (obj.get("history") or []) + [rel],
                        "bootstrap": obj.get("bootstrap") or "pending", "state": obj.get("state") or "live",
                        "baseline_at": time.time()})
            return obj
        ctx.state.update_json(st_path, upd, default={})
        out[app_id] = {"release": rel, "files": len(files)}
    return out
