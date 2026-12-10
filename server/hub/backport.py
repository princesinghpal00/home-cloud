"""Server edits flow back (spec 4.7): every 30 s, and when a fixer lock disappears.

For each live app, the live code (deploy filter + ignore rules; never data\\ or .venv*) is compared with the current
release manifest. Each difference, once no fixer lock is fresh and the file has been unchanged for 30 s:
  - changed, workspace still equals the release   -> secret scan; clean: live -> workspace (temp in ServerHub\\tmp +
                                                     os.replace) and a back-port pseudo-release (manifest == live)
  - changed, workspace changed too                -> the server version goes to _server\\conflicts\\<id>\\<stamp>\\ +
                                                     NOTE.txt; the PC's version wins at the next deploy
  - changed back to an earlier release's content  -> revert: the current release file is put back in live
  - deleted in live                               -> re-applied from the release (deletions never flow back)
  - new untracked file                            -> copied to the workspace only if it is code (extension list),
                                                     <= 1 MB, not ignored and secret-scan clean; otherwise reported
A secret-scan hit holds the file (nothing is copied) and raises a red alarm secret-<id>.
"""
from __future__ import annotations

import logging
import time
from pathlib import Path

from . import promote, secretscan
from .registry import matcher_for

_log = logging.getLogger("hub.backport")

CODE_EXT = {".py", ".js", ".mjs", ".css", ".html", ".json", ".md", ".txt", ".bat", ".ps1", ".toml", ".cfg", ".ini",
            ".svg"}
NEW_MAX = 1024 * 1024
STATE = "backport.json"


class Backport:
    def __init__(self, ctx):
        self.ctx = ctx
        self.last_run = 0.0
        self.fixer_was: dict = {}
        self.results: dict = {}

    def deployer(self):
        return getattr(self.ctx, "deploy", None)

    def conf(self, key, default):
        return (self.ctx.conf.get("deploy") or {}).get(key, default)

    # ---- state ----------------------------------------------------------------------------------------------------
    def _state(self) -> dict:
        s = self.ctx.state.read_json(STATE, default={}) or {}
        for k in ("handled", "holds", "reported"):
            s.setdefault(k, {})
        s.setdefault("conflicts", [])
        return s

    def _save(self, s: dict) -> None:
        s["conflicts"] = s["conflicts"][-500:]
        self.ctx.state.write_json_atomic(STATE, s)

    def holds(self) -> dict:
        return self._state()["holds"]

    def conflicts(self) -> list:
        return [c for c in self._state()["conflicts"] if not c.get("resolved")]

    def resolve_conflict(self, cid: str) -> bool:
        s = self._state()
        hit = False
        for c in s["conflicts"]:
            if c.get("id") == cid and not c.get("resolved"):
                c["resolved"] = time.time()
                hit = True
                folder = Path(c.get("folder") or "")
                if folder.is_dir() and Path(self.ctx.paths.server_dir) in folder.parents:
                    promote.rmtree(folder)
        if hit:
            self._save(s)
        return hit

    # ---- loop -----------------------------------------------------------------------------------------------------
    def tick(self):
        """Every 5 s: a full pass every backport_every_s (30 s), or at once when a fixer lock disappears."""
        d = self.deployer()
        if d is None:
            return
        now = time.time()
        due = now - self.last_run >= float(self.conf("backport_every_s", 30))
        for app_id, info in list(d.apps.items()):
            fresh = d.fixer_fresh(info)
            if self.fixer_was.get(app_id) and not fresh:
                due = True                                   # a fixer just finished
            self.fixer_was[app_id] = fresh
        if not due:
            return
        self.last_run = now
        for app_id in list(d.apps):
            try:
                self.run_app(app_id)
            except Exception:
                _log.exception("back-port of %s failed", app_id)

    def run_app(self, app_id: str, now: float | None = None, for_deploy: bool = False) -> dict:
        """One back-port pass for one app. Result keys: changed (workspace or live written, or a new conflict),
        pending (a difference is still settling or a fixer works), skipped (why)."""
        d = self.deployer()
        res = {"changed": False, "pending": False, "accepted": [], "reverted": [], "reapplied": [], "conflicts": [],
               "held": [], "reported": [], "skipped": ""}
        if d is None:
            res["skipped"] = "no deployer"
            return res
        info = d.apps.get(app_id)
        st = d.get_state(app_id) or {}
        if info is None or not st.get("release"):
            res["skipped"] = "no release"
            return res
        if st.get("bootstrap") in ("pending", "needs_choice"):
            res["skipped"] = "bootstrap observe-only"
            return res
        if not Path(info.live).is_dir():
            res["skipped"] = "no live folder"
            return res
        if d.fixer_fresh(info):
            res["pending"] = True
            res["skipped"] = "the automatic fixer is working"
            return res
        lock = d.app_lock(app_id)
        if not lock.acquire(blocking=for_deploy, timeout=-1 if not for_deploy else 60):
            res["skipped"] = "a deploy is running"
            return res
        try:
            return self._run(d, info, st, res, now if now is not None else time.time())
        finally:
            lock.release()

    def _run(self, d, info, st, res, now) -> dict:
        app_id = info.id
        rels = promote.Releases(self.ctx)
        cur = st["release"]
        rfiles = rels.files(app_id, cur)
        rdir = rels.dir(app_id, cur)
        if rfiles is None or not rdir.is_dir():
            res["skipped"] = "release files missing"
            return res
        tree = promote.AppTree(matcher_for(info), info.prefix)
        live = Path(info.live)
        lf = promote.build_manifest(live, tree)
        wf = promote.build_manifest(info.workspace, tree) if Path(info.workspace).is_dir() else {}
        changed, deleted = promote.diff(rfiles, lf)
        if not changed and not deleted:
            self._clear_holds(app_id)
            return res
        quiet = float(self.conf("backport_quiet_s", 30))
        s = self._state()
        handled = s["handled"].setdefault(app_id, {})
        holds = s["holds"].setdefault(app_id, {})
        reported = s["reported"].setdefault(app_id, {})
        rcf = {k.casefold(): k for k in rfiles}
        wcf = {k.casefold(): k for k in wf}
        older = self._older_shas(rels, app_id, cur, st)
        accepted, overlay = {}, {}
        tmp = Path(self.ctx.paths.tmp) / "backport"
        for rel in changed:
            meta = lf[rel]
            if now - meta["mtime"] < quiet:
                res["pending"] = True
                continue
            rk = rcf.get(rel.casefold())
            if rk is None:                                       # a new untracked file
                why = self._new_file_problem(live / rel, rel, meta)
                if why:
                    if reported.get(rel) != meta["sha256"]:
                        reported[rel] = meta["sha256"]
                        res["reported"].append({"path": rel, "why": why})
                        _log.info("back-port %s: new server file %s only reported (%s)", app_id, rel, why)
                    continue
                accepted[rel] = meta
                overlay[rel] = live / rel
                continue
            rmeta = rfiles[rk]
            if meta["sha256"] in older.get(rk.casefold(), set()):  # a fixer restore(): put the current release back
                promote.write_via_tmp(rdir / rk, live / rk, tmp, mtime=time.time())
                res["reverted"].append(rk)
                continue
            wk = wcf.get(rel.casefold())
            ws_same = wk is not None and wf[wk]["sha256"] == rmeta["sha256"]
            if ws_same:
                hits = secretscan.scan_file(live / rel, rel)
                if hits:
                    if holds.get(rel) != meta["sha256"]:
                        holds[rel] = meta["sha256"]
                        res["held"].append({"path": rel, "why": ", ".join(hits)})
                    continue
                holds.pop(rel, None)
                accepted[rel] = meta
                overlay[rel] = live / rel
            else:
                if handled.get(rel) == meta["sha256"]:
                    continue
                handled[rel] = meta["sha256"]
                c = self._conflict(app_id, info, rel, live / rel)
                res["conflicts"].append(c)
                s["conflicts"].append(c)
                res["changed"] = True
        for rel in deleted:                                       # deletions never flow back: re-apply
            if promote.protected(rel):
                continue
            promote.write_via_tmp(rdir / rel, live / rel, tmp, mtime=time.time())
            res["reapplied"].append(rel)
        if accepted:
            for rel, meta in accepted.items():
                dst = info.workspace / (wcf.get(rel.casefold()) or rel)
                promote.write_via_tmp(live / rel, dst, tmp)
            files = {k: v for k, v in rfiles.items()}
            for rel, meta in accepted.items():
                rk = rcf.get(rel.casefold())
                if rk and rk != rel:
                    files.pop(rk, None)
                files[rel] = {"sha256": meta["sha256"], "size": meta["size"]}
            new_rel = "r-" + time.strftime("%Y%m%d-%H%M%S") + "-bp"
            rels.create_from(app_id, new_rel, rdir, files, kind="backport", deploy="", overlay=overlay)
            d.set_release(app_id, new_rel, kind="backport")
            res["accepted"] = sorted(accepted)
            d.record_event(app_id, "backport", f"{len(accepted)} server edit(s) copied back to the workspace: "
                           + ", ".join(sorted(accepted)[:10]))
        if res["reverted"] or res["reapplied"]:
            d.record_event(app_id, "backport", "put back from the release: "
                           + ", ".join((res["reverted"] + res["reapplied"])[:10]))
        if accepted or res["reverted"] or res["reapplied"]:
            res["changed"] = True
        self._save(s)
        self._update_secret_alarm(app_id, holds, info.name)
        if res["reported"]:
            d.record_event(app_id, "backport", "new server files not copied back: "
                           + ", ".join(f"{x['path']} ({x['why']})" for x in res["reported"][:10]))
        self.results[app_id] = {"at": now, **{k: v for k, v in res.items() if k != "conflicts"},
                                "conflicts": len(res["conflicts"])}
        return res

    # ---- helpers --------------------------------------------------------------------------------------------------
    @staticmethod
    def _new_file_problem(path: Path, rel: str, meta: dict) -> str:
        if Path(rel).suffix.lower() not in CODE_EXT:
            return "not a code file"
        if meta["size"] > NEW_MAX:
            return "bigger than 1 MB"
        hits = secretscan.scan_file(path, rel)
        if hits:
            return "looks like a secret: " + ", ".join(hits)
        return ""

    @staticmethod
    def _older_shas(rels, app_id: str, cur: str, st: dict) -> dict:
        """{rel.casefold(): {sha256 of that file in every kept release other than the current one}}."""
        out: dict = {}
        cur_files = rels.files(app_id, cur) or {}
        for name in st.get("history") or []:
            if name == cur:
                continue
            files = rels.files(app_id, name) or {}
            for rel, meta in files.items():
                c = cur_files.get(rel)
                if c is not None and c.get("sha256") == meta.get("sha256"):
                    continue
                out.setdefault(rel.casefold(), set()).add(meta.get("sha256"))
        return out

    def _conflict(self, app_id: str, info, rel: str, src: Path) -> dict:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        folder = Path(self.ctx.paths.server_dir) / "conflicts" / app_id / stamp
        hits = secretscan.scan_file(src, rel)
        if not hits:
            promote.write_via_tmp(src, folder / rel, Path(self.ctx.paths.tmp) / "backport")
        note = [f"Home Cloud: {info.name} was changed on the server AND on a PC ({time.strftime('%Y-%m-%d %H:%M')}).",
                "", f"File: {rel}",
                "The server's version is next to this note. The PC's version wins at the next deploy;",
                "merge anything needed from the server's version into the PC's copy (Claude on the PC can do it)."]
        if hits:
            note += ["", "The server's version was NOT copied here: it looks like it contains a secret."]
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "NOTE.txt").write_bytes(("\r\n".join(note) + "\r\n").encode("utf-8"))
        _log.info("back-port %s: conflict on %s (server copy in %s)", app_id, rel, folder)
        d = self.deployer()
        if d is not None:
            d.record_event(app_id, "conflict", f"{rel} changed on the server and on a PC; the PC's version wins")
        return {"id": f"bp-{app_id}-{stamp}-{abs(hash(rel)) % 100000}", "kind": "backport", "app": app_id,
                "path": rel, "folder": str(folder), "at": time.time()}

    def _clear_holds(self, app_id: str) -> None:
        s = self._state()
        if s["holds"].get(app_id):
            s["holds"][app_id] = {}
            self._save(s)
        self.ctx.alarms.clear(f"secret-{app_id}")

    def _update_secret_alarm(self, app_id: str, holds: dict, name: str) -> None:
        if holds:
            self.ctx.alarms.raise_(f"secret-{app_id}", "red",
                                   f"{name}: {len(holds)} file(s) changed on the server look like they contain a "
                                   "secret, so they were not copied back: " + ", ".join(sorted(holds)[:5]))
        else:
            self.ctx.alarms.clear(f"secret-{app_id}")


def start(ctx):
    bp = Backport(ctx)
    ctx.backport = bp
    if (ctx.conf.get("deploy") or {}).get("autorun", True):
        ctx.every("backport", 5, bp.tick, first_delay_s=10)
    return bp
