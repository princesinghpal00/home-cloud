"""Engine-claim fence (spec 5.4, 9/U4 "fence").

`python -m app.engine claim` on another PC writes <Files>\\.server\\engine-claim.json; the Files folder syncs it here.
When a claim appears that was not handled yet, asus's engine.json is set enabled:false (standby: every trading app on
asus becomes view-only within 5 s) and a red alarm is raised. "hub.py engine on" re-enables the marker and marks the
current claim handled, so the same claim is never applied twice. While the marker is enabled:false a red
"engine-standby" alarm stays up.

The PC that claimed stays the engine until it is stepped down with `python -m app.engine unclaim` (run in each claimed
app's folder on that PC), which writes "released_at" for the app into the claim file. A claim is RELEASED only when the
file parses and every app it names carries released_at; anything else (garbled, old shape without "apps", one app not
released) counts as still active (fail safe). "hub.py engine on" refuses while the claim is active, unless --force.

Review 2026-12-10 (money-9 part 1): a claim file is acted on only when it looks like one `python -m app.engine claim`
writes (validate_claim: schema 1, a machine_guid that is not asus's own, a non-empty "apps" of known trading app ids,
each with its folder). Anything else raises the red alarm "engine-claim-invalid" and does NOT switch asus to standby;
the engine lease below is not renewed while it is there (Reverse Trading on asus then stays view-only).

The engine lease (money-3): Reverse Trading on asus trades only while engine.json "fence_ok_at" is at most 120 s old.
Each pass renews it (at most every LEASE_RENEW_S) only when ALL of these hold:
  a. engine.json is asus's own, enabled, and not "claimed";
  b. no active claim (no claim file, or every app released, or the claim was handled with "hub.py engine on"), and no
     invalid claim file;
  c. since this hub started, every PC that shares the Files folder (the folder a claim travels in) has connected,
     its index is in (remote state "valid"), and asus's Files folder was idle with nothing left to pull at least
     DEVICE_SETTLE_S after that connection: a claim made there while asus was off has had its chance to arrive. A PC
     that never connects keeps the lease off (amber alarm "engine-lease" names it) until hub.json
     fence.wait_for_pcs_max_s seconds after the hub started (default 300; null = wait forever). The same limit ends
     the wait when asus's own Syncthing does not answer.
When the marker is enabled but the lease is older than LEASE_ALARM_S, the amber alarm "engine-lease" says why.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import threading
import time

from .engine_marker import MarkerError, valid_lease_value

_log = logging.getLogger("hub.fence")
MAX_CLAIM_BYTES = 64 * 1024
CLAIM_APPS = ("reverse-trading", "hankotrade")     # the apps whose app.engine has a claim command
FILES_FOLDER = "files"                             # the Syncthing folder id of <Files> (the claim travels in it)
LEASE_RENEW_S = 30.0                               # renew fence_ok_at at most this often (the apps accept 120 s)
LEASE_ALARM_S = 60.0                               # amber "engine-lease" when the lease is older than this
DEVICE_SETTLE_S = 20.0                             # a PC counts once asus was in sync with it this long after it connected


def validate_claim(raw: bytes, own_guid: str = "") -> str:
    """"" when `raw` looks like a claim file that `python -m app.engine claim` writes; else why not (plain words)."""
    try:
        d = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, UnicodeDecodeError):
        return "it is not readable JSON"
    if not isinstance(d, dict):
        return "it is not a JSON object"
    schema = d.get("schema")
    if isinstance(schema, bool) or not isinstance(schema, int) or schema != 1:
        return "its schema is not 1"
    guid = d.get("machine_guid")
    if not isinstance(guid, str) or not guid.strip():
        return "it names no machine_guid"
    if own_guid and guid.strip().lower() == str(own_guid).strip().lower():
        return "it was written on asus itself (asus's own machine id)"
    apps = d.get("apps")
    if not isinstance(apps, dict) or not apps:
        return "it names no apps"
    for k, v in apps.items():
        if k not in CLAIM_APPS:
            return f"it names an app that cannot be claimed ({str(k)[:40]})"
        root = v if isinstance(v, str) else (v.get("root") if isinstance(v, dict) else None)
        if not isinstance(root, str) or not root.strip():
            return f"it names no folder for {k}"
    return ""


def claim_key(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()[:16]


def describe_claim(raw: bytes) -> str:
    try:
        d = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, UnicodeDecodeError):
        return "an unreadable claim file"
    if not isinstance(d, dict):
        return "a claim file"
    who = str(d.get("machine") or d.get("computer") or d.get("name") or "another PC")[:60]
    what = d.get("app") or d.get("app_id") or ", ".join(map(str, (d.get("apps") or {}).keys()))
    when = d.get("at") or d.get("claimed_at") or d.get("time") or ""
    if isinstance(when, (int, float)):
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(when))
    parts = [f"{who} claimed the trading engine"]
    if what:
        parts.append(f"for {str(what)[:80]}")
    if when:
        parts.append(f"at {str(when)[:40]}")
    return " ".join(parts)


def claim_machine(raw: bytes) -> str:
    try:
        d = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, UnicodeDecodeError):
        return "the PC that claimed"
    if not isinstance(d, dict):
        return "the PC that claimed"
    return str(d.get("name") or d.get("machine") or d.get("computer") or "the PC that claimed")[:60]


def open_apps(raw: bytes) -> list:
    """The app ids of a claim that were NOT released yet. Fail safe: a claim that cannot be read, has no "apps" object,
    or names no app at all counts as one open claim (["?"])."""
    try:
        d = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, UnicodeDecodeError):
        return ["?"]
    apps = d.get("apps") if isinstance(d, dict) else None
    if not isinstance(apps, dict) or not apps:
        return ["?"]
    return sorted(str(k) for k, v in apps.items() if not (isinstance(v, dict) and v.get("released_at")))


def unclaim_text(raw: bytes) -> str:
    who = claim_machine(raw)
    return (f"First step {who} down: on {who}, run 'python -m app.engine unclaim' in the folder of each app it claimed "
            "(that marks the claim released). Then on asus: hub.py engine on.")


class Fence:
    def __init__(self, ctx, clock=time.time):
        self.ctx = ctx
        self.clock = clock
        self.file = ctx.paths.claim_file
        self.state_file = ctx.paths.state / "fence.json"
        self.started = clock()
        self.last = {"claim": None, "checked_at": None, "error": "", "lease": {"ok": False, "why": "not checked yet"}}
        self._lock = threading.RLock()
        self._pcs: dict = {}               # device id -> {"name", "first_connected", "confirmed"} (this hub run)
        self._pcs_known = False            # the Files folder's device list was read at least once
        self._wait_ended_logged = False    # the "stopped waiting" warning is logged once per hub run

    def _state(self) -> dict:
        s = self.ctx.state.read_json(self.state_file, default=None)
        return s if isinstance(s, dict) else {"claims": {}}

    def _read_claim(self):
        try:
            st = self.file.stat()
        except OSError:
            return None
        if st.st_size > MAX_CLAIM_BYTES:
            return b"{}"
        try:
            return self.file.read_bytes()
        except OSError:
            return None

    def _own_guid(self) -> str:
        try:
            return str(self.ctx.marker.read_guid() or "")
        except Exception:
            return ""

    def check(self) -> None:
        with self._lock:                   # the fence loop and the deployer's gate 9 may both call it
            self._check()

    def _check(self) -> None:
        ctx = self.ctx
        now = self.clock()
        self.last["checked_at"] = now
        raw = self._read_claim()
        st = self._state()
        claims = st.setdefault("claims", {})
        marker = ctx.marker.read()
        blocked = ""                       # why the lease may not be renewed now ("" = it may)
        if raw is not None:
            key = claim_key(raw)
            desc = describe_claim(raw)
            invalid = validate_claim(raw, self._own_guid())
            self.last["claim"] = {"key": key, "text": desc}
            if invalid:
                self.last["claim"].update(invalid=invalid, released=False)
                if key not in claims:
                    claims[key] = {"seen_at": now, "text": desc, "invalid": invalid}
                    ctx.state.write_json_atomic(self.state_file, st)
                    _log.warning("engine claim file is not valid (%s); asus is NOT set to standby", invalid)
                ctx.alarms.clear("engine-claim")
                ctx.alarms.raise_(
                    "engine-claim-invalid", "red",
                    f"The engine claim file {self.file} is not one that 'python -m app.engine claim' writes "
                    f"({invalid}), so asus was NOT switched to standby. While it is there the engine fence does not "
                    "confirm, so Reverse Trading on asus is view-only (nothing is sent). If no PC took over the "
                    "trading engine, delete that file; if one did, run the claim on that PC again.")
                blocked = "an engine claim file that is not valid is in the Files folder"
            else:
                ctx.alarms.clear("engine-claim-invalid")
                rec = claims.get(key)
                released = not open_apps(raw)
                self.last["claim"]["released"] = released
                if rec is None:
                    rec = claims[key] = {"seen_at": now, "text": desc}
                    if released:
                        rec["released"] = True
                    ctx.state.write_json_atomic(self.state_file, st)
                    _log.warning("engine claim found: %s%s", desc, " (released by that PC)" if released else "")
                if released:
                    # the PC stepped down (every claimed app has released_at): nothing to fence any more
                    ctx.alarms.clear("engine-claim")
                elif not rec.get("handled_at"):
                    blocked = f"{desc} and that claim is not released"
                    if marker is not None and marker.get("enabled") is not False:
                        try:
                            ctx.marker.set(enabled=False, standby_reason=desc)
                            rec["acted_at"] = now
                            ctx.state.write_json_atomic(self.state_file, st)
                            _log.warning("engine.json set to standby because %s", desc)
                        except MarkerError as e:
                            self.last["error"] = str(e)
                            _log.error("could not set the marker to standby: %s", e)
                    ctx.alarms.raise_("engine-claim", "red",
                                      f"{desc}. asus is on standby (no orders from asus). When asus should trade "
                                      "again: " + unclaim_text(raw))
                else:
                    ctx.alarms.clear("engine-claim")
        else:
            self.last["claim"] = None
            ctx.alarms.clear("engine-claim")
            ctx.alarms.clear("engine-claim-invalid")
        marker = ctx.marker.read()
        if marker is not None and marker.get("enabled") is False:
            why = marker.get("standby_reason") or "engine.json says enabled:false"
            ctx.alarms.raise_("engine-standby", "red", f"The trading engine on asus is on standby: {why}.")
        else:
            ctx.alarms.clear("engine-standby")
        self._lease(marker, blocked, now)

    # ---- the engine lease (money-3) -----------------------------------------------------------------------------
    def _wait_max_s(self):
        v = None
        try:
            v = self.ctx.conf.get_path("fence.wait_for_pcs_max_s", None)
        except Exception:
            v = None
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)) or v < 0:
            return None
        return float(v)

    def pcs_waiting(self, now: float | None = None):
        """The names of the PCs sharing the Files folder that have not been confirmed since this hub started
        (see the module text, c), [] when none, or None when asus's Syncthing cannot tell right now."""
        now = self.clock() if now is None else now
        st = getattr(self.ctx, "st", None)
        if st is None or not getattr(st, "enabled", False):
            return []                      # no Syncthing for this instance: nothing can deliver a claim
        try:
            if not st.health():
                raise RuntimeError("down")
            my_id = str(st.my_id() or "")
            folder = None
            for f in st.folders() or []:
                if isinstance(f, dict) and f.get("id") == FILES_FOLDER:
                    folder = f
                    break
            devs = [str(d.get("deviceID") or "") for d in ((folder or {}).get("devices") or []) if isinstance(d, dict)]
            devs = [d for d in devs if d and d != my_id]
            names = {}
            if devs:
                for d in st.devices() or []:
                    if isinstance(d, dict) and d.get("deviceID") in devs:
                        names[d["deviceID"]] = str(d.get("name") or d["deviceID"][:7])
                conns = (st.connections() or {}).get("connections") or {}
                db = st.db_status(FILES_FOLDER) or {}
                in_sync = (db.get("state") == "idle" and not int(db.get("needTotalItems") or 0)
                           and not int(db.get("needFiles") or 0) and not int(db.get("needDeletes") or 0))
            else:
                conns, in_sync = {}, True
        except Exception:
            unsure = None if not self._pcs_known else [p["name"] for p in self._pcs.values() if not p.get("confirmed")]
            mx = self._wait_max_s()
            if unsure != [] and mx is not None and now - self.started >= mx:
                if not self._wait_ended_logged:
                    self._wait_ended_logged = True
                    _log.warning("engine fence: Syncthing on asus does not answer; stopped waiting after %.0f s "
                                 "(fence.wait_for_pcs_max_s)", mx)
                return []
            return unsure
        self._pcs_known = True
        for d in list(self._pcs):
            if d not in devs:
                self._pcs.pop(d, None)     # no longer shares the Files folder (removed)
        for d in devs:
            p = self._pcs.setdefault(d, {"name": names.get(d) or d[:7], "first_connected": None, "confirmed": False})
            p["name"] = names.get(d) or p["name"]
            if p["confirmed"]:
                continue
            c = conns.get(d) or {}
            if not c.get("connected"):
                continue
            if p["first_connected"] is None:
                p["first_connected"] = now
            if now - p["first_connected"] < DEVICE_SETTLE_S or not in_sync:
                continue
            try:
                remote = str((st.completion(FILES_FOLDER, d) or {}).get("remoteState") or "")
            except Exception:
                remote = ""
            if remote == "valid":
                p["confirmed"] = True
                _log.info("engine fence: %s connected and asus is in sync with it", p["name"])
        waiting = [p["name"] for p in self._pcs.values() if not p.get("confirmed")]
        mx = self._wait_max_s()
        if waiting and mx is not None and now - self.started >= mx:
            if not self._wait_ended_logged:
                self._wait_ended_logged = True
                _log.warning("engine fence: stopped waiting for %s after %.0f s (fence.wait_for_pcs_max_s)",
                             ", ".join(waiting), mx)
            return []
        return waiting

    def _lease(self, marker, blocked: str, now: float) -> None:
        ctx = self.ctx
        why = ""
        ours = isinstance(marker, dict) and bool(self._own_guid()) \
            and str(marker.get("machine_guid", "")).lower() == self._own_guid().lower()
        if marker is None:
            why = "engine.json is missing or not valid"
        elif not ours:
            why = "engine.json is not asus's own"
        elif marker.get("enabled") is False:
            why = "the engine is on standby"
        elif marker.get("claimed") is True:
            why = "engine.json says claimed (asus never runs in claimed mode; hub.py engine on clears it)"
        elif blocked:
            why = blocked
        else:
            waiting = self.pcs_waiting(now)
            if waiting is None:
                why = ("Syncthing on asus does not answer yet, so the fence cannot tell whether a claim from a PC is "
                       "on its way")
            elif waiting:
                why = (f"waiting for {', '.join(sorted(waiting))} to connect to asus once since the hub started (a "
                       "claim made there while asus was off must arrive first)")
        written = False
        if not why:
            cur = marker.get("fence_ok_at")
            fresh = valid_lease_value(cur) and 0 <= now - float(cur) < LEASE_RENEW_S
            if not fresh:
                try:
                    written = ctx.marker.renew_lease(now)
                    if not written:
                        why = "engine.json changed while the lease was written; trying again"
                except MarkerError as e:
                    why = f"the lease could not be written: {e}"
                except OSError as e:
                    why = f"the lease could not be written: {e}"
        self.last["lease"] = {"ok": not why, "why": why, "renewed_at": now if written else
                              (self.last.get("lease") or {}).get("renewed_at")}
        # the alarm: only while the engine is meant to be on (standby has its own red alarm)
        m = ctx.marker.read() if written else marker
        age = None
        if isinstance(m, dict) and valid_lease_value(m.get("fence_ok_at")):
            age = now - float(m["fence_ok_at"])
        meant_on = isinstance(m, dict) and m.get("enabled") is not False
        if meant_on and (age is None or age > LEASE_ALARM_S) and now - self.started >= LEASE_ALARM_S:
            ctx.alarms.raise_("engine-lease", "amber",
                              "Reverse Trading on asus is view-only (it sends nothing): the engine fence has not "
                              f"confirmed - {why or 'is Syncthing connected?'}.")
        else:
            ctx.alarms.clear("engine-lease")

    def lease_status(self) -> dict:
        """{"ok", "why", "renewed_at"} of the last pass (deploy gate 9 and the doctor quote "why")."""
        return dict(self.last.get("lease") or {})

    def blocking_claim(self) -> dict | None:
        """The claim file present now if it is still active (some app not released), else None:
        {"text", "machine", "open": [app ids], "how": what the owner must do first}."""
        raw = self._read_claim()
        if raw is None:
            return None
        still = open_apps(raw)
        if not still:
            return None
        return {"text": describe_claim(raw), "machine": claim_machine(raw), "open": still, "how": unclaim_text(raw),
                "invalid": validate_claim(raw, self._own_guid())}

    def resolve_current(self) -> bool:
        """Mark the claim file currently present as handled (hub.py engine on). True if there was one."""
        raw = self._read_claim()
        if raw is None:
            return False
        st = self._state()
        rec = st.setdefault("claims", {}).setdefault(claim_key(raw), {"seen_at": time.time(),
                                                                       "text": describe_claim(raw)})
        rec["handled_at"] = time.time()
        self.ctx.state.write_json_atomic(self.state_file, st)
        return True

    def status(self) -> dict:
        s = dict(self.last)
        s["file"] = str(self.file)
        return s

    def run_loop(self) -> None:
        self.ctx.every("engine-fence", 10, self.check, first_delay_s=1)
