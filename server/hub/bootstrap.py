"""Bootstrap of Reverse Trading, Hankotrade and Trading View Copy (spec 4.6).

`hub.py init` records each live app as its first release (hub.legacy.baseline). After the first full sync of
"apps" (and "rt" when that folder exists), per legacy app:
  - workspace == live: done, no click;
  - no copy on the PC: the workspace is seeded from live, no click;
  - they differ: "needs_choice" (observe-only: no deploy, no back-port). The owner chooses once:
      [PC copy is newer]  (pc):     the server-only and differing server files are exported to
                                    _server\\bootstrap\\<id>-<stamp>\\server\\, then a normal deploy runs through all gates;
      [Server copy is newer] (server): the PC's differing and PC-only files are exported to
                                    _server\\bootstrap\\<id>-<stamp>\\home\\, then the live code is written into the
                                    workspace (PC-only files are removed there; the PCs keep them in their trashcan).
There is no per-file merge. Exported files pass the secret scan first (a hit is listed, not exported).
"""
from __future__ import annotations

import difflib
import logging
import time
from pathlib import Path

from . import promote, secretscan
from .registry import folder_matcher, legacy_tree_matcher
from .st import STError

_log = logging.getLogger("hub.bootstrap")
DIFF_MAX = 60_000


BUSY_PC_STATES = {"scanning", "scan-waiting", "syncing", "sync-preparing", "sync-waiting", "cleaning",
                  "clean-waiting"}
QUIET_S = 120.0


class Bootstrap:
    def __init__(self, deployer, clock=time.time):
        self.d = deployer
        self.ctx = deployer.ctx
        self.clock = clock
        self._cand: dict = {}            # fid -> (signature, since): the synced look must hold, unchanged, quiet_s

    # ---- first full sync ----------------------------------------------------------------------------------------
    def _pc_busy(self, fid: str, remote: list) -> bool:
        """A fresh agent report says the PC is still scanning / sending this folder (its index is not complete)."""
        ag = getattr(self.ctx, "agents", None)
        if ag is None or not callable(getattr(ag, "get", None)):
            return False
        for dev in remote:
            try:
                v = ag.get(dev)
            except Exception:
                v = None
            if not isinstance(v, dict) or v.get("stale", True):
                continue
            for f in v.get("folders") or []:
                if not isinstance(f, dict) or f.get("id") != fid:
                    continue
                up = f.get("upload") if isinstance(f.get("upload"), dict) else {}
                if str(f.get("state") or "") in BUSY_PC_STATES or (up.get("need_items") or 0) > 0 \
                        or (up.get("need_bytes") or 0) > 0:
                    return True
        return False

    def _sync_signature(self, fid: str):
        """None while the folder is not synced with a connected PC; otherwise what is known of both indexes (asus's
        sequence and file count, each connected PC's sequence and item count). The latch needs this to stay the same
        for quiet_s: remoteState "valid" comes from the PC's cluster config, BEFORE its index (in batches) arrives."""
        st = self.ctx.st
        try:
            cfg = st.folder(fid)
            my = st.my_id()
            remote = [x.get("deviceID") for x in cfg.get("devices") or [] if x.get("deviceID") != my]
            if not remote:
                return None
            s = st.db_status(fid)
            if s.get("state") != "idle" or s.get("needFiles") or s.get("needDeletes"):
                return None
            conns = (st.connections() or {}).get("connections") or {}
            valid = []
            for dev in remote:
                c = st.completion(fid, dev) or {}
                if (conns.get(dev) or {}).get("connected") and c.get("remoteState") == "valid":
                    valid.append((dev, c.get("sequence"), c.get("globalItems"), c.get("globalBytes")))
            if not valid or self._pc_busy(fid, [v[0] for v in valid]):
                return None
            return (s.get("sequence"), s.get("globalFiles"), s.get("globalBytes"), tuple(sorted(valid, key=str)))
        except STError:
            return None

    def _folder_synced(self, fid: str) -> bool:
        return self._sync_signature(fid) is not None

    def first_sync_done(self) -> bool:
        """True once "apps" (and "rt" when Syncthing has that folder) finished their first full sync. Remembered.
        "Finished": asus idle with nothing to pull, a PC connected with a valid share, no fresh agent report saying
        the PC is still scanning/sending, and all of that unchanged (same index sequences) for deploy.bootstrap_quiet_s
        (default 120 s)."""
        conf = self.ctx.conf.get("deploy") or {}
        mode = conf.get("bootstrap", "auto")
        if mode == "assume-synced":
            return True
        try:
            quiet = max(0.0, float(conf.get("bootstrap_quiet_s", QUIET_S)))
        except (TypeError, ValueError):
            quiet = QUIET_S
        ds = self.d.dstate()
        done = ds.get("first_sync") or {}
        try:
            fids = {f.get("id") for f in self.ctx.st.folders()}
        except STError:
            return False
        want = ["apps"] + (["rt"] if "rt" in fids else [])
        changed = False
        now = self.clock()
        for fid in want:
            if fid in done:
                continue
            sig = self._sync_signature(fid) if fid in fids else None
            if sig is None:
                self._cand.pop(fid, None)
                continue
            prev = self._cand.get(fid)
            if prev is None or prev[0] != sig:
                self._cand[fid] = (sig, now)          # (re)start the quiet period: something still arrives
                if quiet > 0:
                    continue
            elif now - prev[1] < quiet:
                continue
            done[fid] = now
            self._cand.pop(fid, None)
            changed = True
        if changed:
            self.d.update_dstate(lambda s: s.update(first_sync=done))
        return all(fid in done for fid in want)

    def pc_has_app(self, app_id: str) -> str:
        """The name of a joined PC whose join reported this app in its apps folder (devices.json detect), or ''.
        Such a PC sends its own copy: the workspace must not be seeded from the server meanwhile."""
        entry = (self.ctx.conf.get("legacy") or {}).get(app_id) or {}
        name = str(entry.get("name") or app_id).casefold()
        try:
            data = self.ctx.state.read_json(self.ctx.paths.devices_json, default=None)
        except Exception:
            data = None
        devs = (data or {}).get("devices") if isinstance(data, dict) else None
        if not isinstance(devs, dict):
            return ""
        for dev, rec in devs.items():
            if not isinstance(rec, dict):
                continue
            det = rec.get("detect") if isinstance(rec.get("detect"), dict) else {}
            found = {str(x).casefold() for x in (det.get("apps_found") or []) if isinstance(x, str)}
            has = name in found
            if not has and name == "reverse trading":
                has = str(det.get("rt_mode") or "") in ("inside", "separate")
            if has:
                return str(rec.get("name") or rec.get("computer") or str(dev)[:7])
        return ""

    # ---- compare --------------------------------------------------------------------------------------------------
    def _trees(self, app_id: str):
        entry = (self.ctx.conf.get("legacy") or {}).get(app_id) or {}
        info = self.d.apps.get(app_id)
        live = Path(entry.get("live") or "")
        if info is not None:
            matcher = folder_matcher(info.ws_root, info.ignore_kind)
            tree = promote.AppTree(matcher, info.prefix)
            return info, live, tree
        matcher, prefix = legacy_tree_matcher(self.ctx, dict(entry, name=entry.get("name") or app_id))
        return None, live, promote.AppTree(matcher, prefix)

    def compare(self, app_id: str, with_diffs: bool = False) -> dict:
        info, live, tree = self._trees(app_id)
        lf = promote.build_manifest(live, tree) if live.is_dir() else {}
        if info is None:
            return {"workspace": None, "only_server": sorted(lf), "only_pc": [], "differ": [], "suggest": "server",
                    "equal": False}
        wf = promote.build_manifest(info.workspace, tree)
        lcf = {k.casefold(): k for k in lf}
        wcf = {k.casefold(): k for k in wf}
        only_server = sorted(k for k in lf if k.casefold() not in wcf)
        only_pc = sorted(k for k in wf if k.casefold() not in lcf)
        differ = []
        newest_server = newest_pc = 0.0
        for k, meta in wf.items():
            lk = lcf.get(k.casefold())
            if lk is None:
                newest_pc = max(newest_pc, meta["mtime"])
                continue
            if lf[lk]["sha256"] != meta["sha256"]:
                item = {"path": k, "server_mtime": lf[lk]["mtime"], "pc_mtime": meta["mtime"]}
                if with_diffs:
                    item["diff"] = text_diff(live / lk, info.workspace / k, f"server/{lk}", f"pc/{k}")
                differ.append(item)
                newest_server = max(newest_server, lf[lk]["mtime"])
                newest_pc = max(newest_pc, meta["mtime"])
        for k in only_server:
            newest_server = max(newest_server, lf[k]["mtime"])
        return {"workspace": str(info.workspace), "only_server": only_server, "only_pc": only_pc, "differ": differ,
                "suggest": "pc" if newest_pc >= newest_server else "server",
                "equal": not (only_server or only_pc or differ)}

    # ---- the automatic part -----------------------------------------------------------------------------------------
    def check(self) -> list:
        """Settle every legacy app whose bootstrap is pending. Returns [(app_id, outcome)]."""
        out = []
        table = self.ctx.conf.get("legacy") or {}
        pending = [k for k in table if (self.d.get_state(k) or {}).get("bootstrap") == "pending"]
        if not pending or not self.first_sync_done():
            return out
        for app_id in pending:
            entry = table[app_id]
            live = Path(entry.get("live") or "")
            if not live.is_dir():
                continue
            cmp_ = self.compare(app_id)
            if cmp_["workspace"] is None:
                pc = self.pc_has_app(app_id)
                if pc:
                    # the PC said at join that it has this app: its copy is still on the way. Seeding now would put
                    # the live code beside it (conflict copies, and the owner's pc/server choice skipped). Wait.
                    why = f"waiting for {pc} to send its copy of {entry.get('name', app_id)}"
                    if (self.d.get_state(app_id) or {}).get("reason") != why:
                        self.d.set_app(app_id, reason=why)
                    out.append((app_id, "waiting"))
                    continue
                self.seed(app_id)
                outcome = "seeded"
            elif cmp_["equal"]:
                outcome = "equal"
            else:
                self.d.set_app(app_id, bootstrap="needs_choice", state="needs_choice",
                               reason="the PC and the server have different versions: choose which is newer",
                               bootstrap_diff={"only_server": len(cmp_["only_server"]),
                                               "only_pc": len(cmp_["only_pc"]), "differ": len(cmp_["differ"]),
                                               "suggest": cmp_["suggest"]})
                self.d.note_needs_you(f"bootstrap-{app_id}",
                                      f"{entry.get('name', app_id)}: the copy on your PC and the one on the server "
                                      "differ. Choose which one is newer on the Apps page.")
                out.append((app_id, "needs_choice"))
                continue
            self.d.set_app(app_id, bootstrap="done", state="live", reason="")
            out.append((app_id, outcome))
            _log.info("bootstrap %s: %s", app_id, outcome)
        return out

    def seed(self, app_id: str) -> int:
        """Write the live code into the workspace (Cloud\\Apps\\<name>) for an app the PC does not have."""
        entry = (self.ctx.conf.get("legacy") or {}).get(app_id) or {}
        live = Path(entry["live"])
        ws = Path(self.ctx.paths.apps_ws) / str(entry.get("name") or app_id)
        tree = promote.AppTree(folder_matcher(self.ctx.paths.apps_ws, "apps"), ws.name + "/")
        n = 0
        tmp = Path(self.ctx.paths.tmp) / "bootstrap"
        for rel, p, _st in tree.walk(live):
            promote.write_via_tmp(p, ws / rel, tmp)
            n += 1
        return n

    # ---- the owner's choice -----------------------------------------------------------------------------------------
    def choose(self, app_id: str, choice: str) -> dict:
        if choice not in ("pc", "server"):
            raise ValueError("choice must be pc or server")
        table = self.ctx.conf.get("legacy") or {}
        if app_id not in table:
            raise KeyError(f"{app_id} is not one of the bootstrapped apps")
        st = self.d.get_state(app_id) or {}
        if st.get("bootstrap") not in ("needs_choice", "pending"):
            raise RuntimeError(f"{app_id} needs no bootstrap choice (it is {st.get('bootstrap') or 'done'})")
        info, live, tree = self._trees(app_id)
        if info is None:
            raise RuntimeError("the workspace has no copy of this app yet; wait for the first sync")
        cmp_ = self.compare(app_id)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        out_dir = Path(self.ctx.paths.server_dir) / "bootstrap" / f"{app_id}-{stamp}"
        # files that look like they hold a secret are not exported into the synced _server folder; they are KEPT on
        # the server only (ServerHub\state\bootstrap\...), because the choice overwrites or removes them right after
        keep_dir = Path(self.ctx.paths.state) / "bootstrap" / f"{app_id}-{stamp}"
        exported, skipped = [], []
        tmp = Path(self.ctx.paths.tmp) / "bootstrap"

        def keep(src: Path, side: str, rel: str, hits: list) -> None:
            dst = keep_dir / side / rel
            promote.write_via_tmp(src, dst, tmp)          # an OSError stops the choice before anything is overwritten
            skipped.append({"path": rel, "why": ", ".join(hits), "kept": str(dst)})

        if choice == "pc":
            rels = list(cmp_["only_server"]) + [x["path"] for x in cmp_["differ"]]
            lcf = {}
            for rel, p, _s in tree.walk(live):
                lcf[rel.casefold()] = p
            for rel in rels:
                src = lcf.get(rel.casefold())
                if src is None:
                    continue
                hits = secretscan.scan_file(src, rel)
                if hits:
                    keep(src, "server", rel, hits)
                    continue
                promote.write_via_tmp(src, out_dir / "server" / rel, tmp)
                exported.append(rel)
            self._note(out_dir, choice, exported, skipped)
            self.d.set_app(app_id, bootstrap="done", state="waiting", reason="the PC copy goes through the deploy gates")
            self.d.mark_dirty(app_id, trigger="bootstrap")
        else:
            wcf = {}
            for rel, p, _s in tree.walk(info.workspace):
                wcf[rel.casefold()] = (rel, p)
            for rel in list(cmp_["only_pc"]) + [x["path"] for x in cmp_["differ"]]:
                hit = wcf.get(rel.casefold())
                if hit is None:
                    continue
                hits = secretscan.scan_file(hit[1], rel)
                if hits:
                    keep(hit[1], "home", rel, hits)
                    continue
                promote.write_via_tmp(hit[1], out_dir / "home" / rel, tmp)
                exported.append(rel)
            self._note(out_dir, choice, exported, skipped)
            live_rels = set()
            for rel, p, _s in tree.walk(live):
                live_rels.add(rel.casefold())
                promote.write_via_tmp(p, info.workspace / rel, tmp)
            for rel in cmp_["only_pc"]:
                if rel.casefold() not in live_rels and not promote.protected(rel):
                    promote.remove_retry(info.workspace / rel)
            self.d.set_app(app_id, bootstrap="done", state="live", reason="")
        self.d.clear_needs_you(f"bootstrap-{app_id}")
        _log.info("bootstrap %s: owner chose %s (%d files exported to %s)", app_id, choice, len(exported), out_dir)
        return {"ok": True, "app": app_id, "choice": choice, "exported": len(exported), "skipped": skipped,
                "folder": str(out_dir)}

    @staticmethod
    def _note(out_dir: Path, choice: str, exported: list, skipped: list) -> None:
        side = "server" if choice == "pc" else "home"
        lines = [f"Home Cloud bootstrap export ({time.strftime('%Y-%m-%d %H:%M:%S')})", "",
                 ("The owner chose: the PC copy is newer. These are the server's own files that differed or existed "
                  "only on the server, so any server fixes can be merged by hand.") if choice == "pc" else
                 ("The owner chose: the server copy is newer. These are the PC's files that differed or existed only "
                  "on the PC (the PC's old copies also went to its trashcan)."),
                 "", f"Files in {side}\\: {len(exported)}"]
        if skipped:
            lines += ["", "Not exported here because they look like they contain a secret. They are kept on the server "
                          "only (not synced), in the hub's state folder:"]
            lines += [f"- {s['path']} ({s['why']})" + (f" -> {s['kept']}" if s.get("kept") else "") for s in skipped]
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "NOTE.txt").write_bytes(("\r\n".join(lines) + "\r\n").encode("utf-8"))


def text_diff(a: Path, b: Path, la: str, lb: str) -> str:
    try:
        da, db = a.read_bytes(), b.read_bytes()
    except OSError as e:
        return f"(cannot read: {e})"
    if b"\0" in da[:8192] or b"\0" in db[:8192]:
        return f"(binary file: {len(da)} bytes on the server, {len(db)} bytes on the PC)"
    out = "".join(difflib.unified_diff(da.decode("utf-8", "replace").splitlines(True),
                                       db.decode("utf-8", "replace").splitlines(True), la, lb))
    return out[:DIFF_MAX] + ("\n...(diff cut)...\n" if len(out) > DIFF_MAX else "")
