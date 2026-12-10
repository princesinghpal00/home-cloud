"""Housekeeping for the deployer (spec 4.4 step 17, 4.5, 8 "Disk full"): hourly, and after each deploy.

- keep the newest 5 releases per app (never the current or the previous one), and their manifests;
- delete stage folders of finished deploys and leftover promote temp folders without a journal;
- keep the last 50 deploy logs per app;
- a .deploy-hold older than 12 h -> amber alarm deploy-hold-<id> ("stale hold"); it is never removed automatically;
- retired folders are NEVER deleted here.
"""
from __future__ import annotations

import logging
import time
from pathlib import Path

from . import promote

_log = logging.getLogger("hub.housekeeping")


def run(d) -> dict:
    ctx = d.ctx
    out = {"releases": 0, "stages": 0, "tmp": 0, "logs": 0}
    keep = int(d.conf("keep_releases", 5))
    rels = promote.Releases(ctx)
    for app_id in list(d.all_state_ids()):
        st = d.get_state(app_id) or {}
        hist = st.get("history") or []
        must = {st.get("release")} | ({hist[-2]} if len(hist) >= 2 else set())
        removed = rels.prune(app_id, keep_names={x for x in must if x}, keep=keep)
        if removed:
            out["releases"] += len(removed)
            d.set_app(app_id, history=[h for h in hist if h not in removed])
    busy = d.busy_deploy_ids()
    stage = Path(ctx.paths.stage)
    if stage.is_dir():
        for p in stage.iterdir():
            if p.is_dir() and p.name not in busy:
                promote.rmtree(p)
                out["stages"] += 1
    pending = {j.get("id") for j in ctx.state.journal_pending()}
    ptmp = Path(ctx.paths.tmp) / "promote"
    if ptmp.is_dir():
        for p in ptmp.iterdir():
            if p.is_dir() and p.name not in pending and p.name not in busy:
                promote.rmtree(p)
                out["tmp"] += 1
    logs = Path(ctx.paths.deploy_logs)
    if logs.is_dir():
        for appdir in logs.iterdir():
            if not appdir.is_dir():
                continue
            files = sorted(appdir.glob("*.txt"), key=lambda f: f.stat().st_mtime)
            for f in files[:-50]:
                try:
                    f.unlink()
                    out["logs"] += 1
                except OSError:
                    pass
    stale_hold(d)
    return out


def stale_hold(d) -> None:
    hours = float(d.conf("stale_hold_h", 12))
    now = d.now()
    for app_id, info in list(d.apps.items()):
        f = Path(info.workspace) / ".deploy-hold"
        key = f"deploy-hold-{app_id}"
        try:
            age = now - f.stat().st_mtime
        except OSError:
            d.ctx.alarms.clear(key)
            continue
        if age >= hours * 3600:
            d.ctx.alarms.raise_(key, "amber", f"{info.name} has had a .deploy-hold file for "
                                              f"{int(age // 3600)} hours, so it does not update. Delete the file "
                                              "when the change is finished.")
        else:
            d.ctx.alarms.clear(key)


def disk_free_gb(path) -> float:
    import shutil
    p = Path(path)
    while not p.exists() and p.parent != p:
        p = p.parent
    return shutil.disk_usage(str(p)).free / 1024 ** 3


def stamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S")
