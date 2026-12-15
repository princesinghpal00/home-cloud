"""Daily upgrade check (homecloud-v2.md H17): once a day (and on demand) Claude looks on GitHub for ways to make the
server faster and more efficient - including projects it has not seen before - and the HUB (not Claude) decides
what happens with each finding.

ctx.upgrades (class Upgrades), ctx.selfupdate (hub.selfupdate.SelfUpdate):
  check_now(who="owner") -> (started, why)      "Check for upgrades now" (Claude section)
  run_check(kind) -> dict                       one check, synchronously (the scheduler runs it in a thread)
  run_proposal(pid) -> dict                     the owner pressed "Do it" on a third-party proposal
  status() -> dict
Routes (POSTs need X-HUB; they work through the gateway like the chat):
  GET  /api/upgrades                 status: running, last check, next check, open proposals, ready update, self-update
  POST /api/upgrades/check           {} -> {"ok","started","why"}
  POST /api/upgrades/stop            {} -> {"ok","stopped"}
  GET  /api/upgrades/report?date=    {"date","markdown","runs"} (the newest report when date is missing)
  GET  /api/upgrades/seen            {"repos":[...]} every GitHub repository seen so far ("new": first seen in the
                                     last check)
  POST /api/upgrades/answer          {"id": <idea id> | "ready", "choice": "do" | "no"} the owner's answer (the app's
                                     home-screen card for a tested update, or Claude in the app through hubtool)
The check never posts chat questions (review 2026-12-10: they popped up on every PC as "Home Cloud needs you" and the
owner's app cannot show or answer them). A tested update that waits for the owner's OK is a card on the app's home
screen (needs_you); ideas from other projects stay in the report and Claude in the app lists and answers them.
What happens to each class (H17.2):
  component          Syncthing: the hub reads the official releases itself, takes the newest release that is not a
                     pre-release, is >= 7 days old and has the same major version, downloads the windows-amd64 zip,
                     checks it against the release's sha256sum.txt(.asc), swaps it through the keeper (old exe kept,
                     automatic rollback) and records the new version/sha256 in hub.json (the agents follow).
                     Other components (Python, Tailscale, claude, WebView2): report only.
  hub-code /         Claude implements it in the self-update workspace (a copy of the repository); the hub checks
  syncthing-options  the never-automatic list in code (hub.selfupdate), runs every hub test suite there, and when all
                     pass puts it live through the self-update (health check, automatic rollback, git commit + push).
  third-party        never installed automatically: an idea in the report; when the owner tells Claude in the app to do
                     it, Claude runs that task under the same guard + tests + self-update gates.
Config hub.json "upgrades" (defaults in DEFAULTS); state in state\\upgrades\\.
"""
from __future__ import annotations

import ctypes
import datetime as _dt
import json
import os
import platform
import re
import secrets as _secrets
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from pathlib import Path

from . import __version__
from . import state as _state
from . import usage as _usage
from .selfupdate import (CAPABILITY_TOKENS, NEVER_AUTOMATIC, OPTION_WHITELIST, SelfUpdate, SelfUpdateError,
                         sha256_file)
from .web import HttpError, json_body

CLASSES = ("component", "hub-code", "syncthing-options", "third-party")
AUTO_CLASSES = ("component", "hub-code", "syncthing-options")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
DEFAULTS = {
    "enabled": None,               # None = on for the live hub, off for test instances unless hub.json says true
    "time": "02:47",
    "window_h": 3,                 # a daily check that could not start within this many hours waits for tomorrow
    "max_minutes": 90,             # the Claude run is stopped (whole process tree) after this
    "model": "opus",
    "effort": "high",
    "auto_apply": list(AUTO_CLASSES),
    "claude": "",                  # path of claude.exe ("" = the winget install / PATH; test instances: none)
    "max_changes": 3,              # hub-code / syncthing-options changes Claude may implement per check
    "proposals_per_run": 3,
    "owner_per_day": 6,            # "Check now" runs per rolling 24 h
    "syncthing_min_age_days": 7,
    "ready_keep_h": 6,             # a tested automatic update waits at most this long for a quiet moment
    "ok_keep_h": 168,              # ... and this long for the owner's OK when it needs one
    "retry_failed_days": 30,       # a change that was rolled back is not tried again automatically for this long
    "proposal_keep_days": 14,      # an unanswered "Do it / No" card is closed after this many days
    "use_assistant": True,         # use ctx.assistant.run_job when hub\assistant.py provides it
    "syncthing_start_s": 90,       # a new Syncthing must answer within this long, else the old one is put back
    "syncthing_api": "",           # TEST INSTANCES ONLY: a local fake release server (http://127.0.0.1:<port>/...)
    "syncthing_download_prefix": "",
    "tick_s": 30,                  # how often the scheduler looks (tests use 1-2 s)
}
SYNCTHING_API = "https://api.github.com/repos/syncthing/syncthing/releases?per_page=30"
SYNCTHING_DL = "https://github.com/syncthing/syncthing/releases/download/"
WEBVIEW2_SDK = "1.0.4370.26"
TAILSCALE_EXE = r"C:\Program Files\Tailscale\tailscale.exe"
# No tool that runs commands: --restricted removes them (and keeps the file tools inside the workspace); the hub runs
# the tests itself. WebSearch + WebFetch for the research (H17.1).
CLAUDE_TOOLS = "Read,Grep,Glob,Edit,Write,WebSearch,WebFetch"
CLAUDE_ALLOWED = "WebSearch,WebFetch,Read,Grep,Glob,Edit,Write"
MODEL_RE = re.compile(r"^[A-Za-z0-9._\[\]-]{1,64}$")
HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
REPO_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}$")
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,59}$")
TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
NO_WINDOW = 0x08000000
OUT_MAX = 16 * 1024 * 1024
ZIP_MAX = 150 * 1024 * 1024
EXE_MAX = 250 * 1024 * 1024
REPORT_DAYS = 120
USER_AGENT = "HomeCloud-hub (stdlib urllib)"
TECHNIQUES = [
    "Syncthing v2 for file sync (asus = server, PCs = clients; 4000 KiB/s caps that protect the trading app's Wi-Fi)",
    "transparent NTFS compression: LZNT1 on new files, LZX nightly 03:30-06:00 (compact.exe)",
    "Python 3.12 standard library only: ThreadingHTTPServer hub on 127.0.0.1:8790 behind a Tailscale gateway "
    "(GET/POST only, 5 MB bodies, buffered + gzip responses, long-polling <= 25 s, no websockets)",
    "PowerShell 5.1 agents on the PCs (status every 2-3 s, upload queue with ranged chunks)",
    "desktop app: C# 5 / .NET Framework 4.8 WinForms + WebView2, UI features swapped live without page reloads",
    "Windows 11 Home server (asus), always on; the launcher restarts the hub",
]


# ---- small helpers -------------------------------------------------------------------------------------------------

def _today(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def _clip(v, n: int = 500) -> str:
    s = "" if v is None else str(v)
    s = "".join(ch for ch in s if ch in "\n\t" or ord(ch) >= 32).strip()
    return s if len(s) <= n else s[: max(0, n - 3)] + "..."


def parse_tag(tag: str):
    m = TAG_RE.match(str(tag or "").strip())
    return tuple(int(x) for x in m.groups()) if m else None


def parse_iso(s: str) -> float | None:
    try:
        d = _dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=_dt.timezone.utc)
        return d.timestamp()
    except (ValueError, TypeError):
        return None


def file_version(path) -> str:
    """The Windows file version of an exe (no process is started), or ""."""
    try:
        from ctypes import wintypes
        ver = ctypes.WinDLL("version")
        ver.GetFileVersionInfoSizeW.argtypes = (wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD))
        ver.GetFileVersionInfoSizeW.restype = wintypes.DWORD
        ver.GetFileVersionInfoW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p)
        ver.GetFileVersionInfoW.restype = wintypes.BOOL
        ver.VerQueryValueW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p),
                                       ctypes.POINTER(wintypes.UINT))
        ver.VerQueryValueW.restype = wintypes.BOOL
        size = ver.GetFileVersionInfoSizeW(str(path), None)
        if not size:
            return ""
        buf = ctypes.create_string_buffer(size)
        if not ver.GetFileVersionInfoW(str(path), 0, size, buf):
            return ""
        p, n = ctypes.c_void_p(), wintypes.UINT()
        if not ver.VerQueryValueW(buf, "\\", ctypes.byref(p), ctypes.byref(n)) or not p.value:
            return ""
        arr = ctypes.cast(p, ctypes.POINTER(wintypes.DWORD * 13)).contents
        ms, ls = arr[2], arr[3]
        return f"{ms >> 16}.{ms & 0xFFFF}.{ls >> 16}.{ls & 0xFFFF}"
    except Exception:
        return ""


def parse_sums(text: str) -> dict:
    """{file name: sha256 (upper)} from a sha256sum.txt or a clear-signed sha256sum.txt.asc."""
    out = {}
    for line in text.splitlines():
        m = re.match(r"^\s*([0-9a-fA-F]{64})\s+\*?(\S+)\s*$", line)
        if m:
            out[m.group(2)] = m.group(1).upper()
    return out


def extract_report(text: str):
    """The last JSON object in Claude's final text (a ```json block first), or None."""
    if not text:
        return None
    blocks = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    for b in reversed(blocks):
        try:
            v = json.loads(b)
            if isinstance(v, dict):
                return v
        except ValueError:
            continue
    dec = json.JSONDecoder()
    found = None
    i = text.find("{")
    while i != -1:
        try:
            v, end = dec.raw_decode(text, i)
            if isinstance(v, dict) and ("candidates" in v or "summary" in v):
                found = v
            i = text.find("{", end)
        except ValueError:
            i = text.find("{", i + 1)
    return found


def validate_report(obj) -> tuple:
    """(clean report, problems). Unknown or broken entries are dropped, strings are clipped."""
    problems = []
    if not isinstance(obj, dict):
        return None, ["the report is not a JSON object"]
    rep = {"schema": 1, "summary": _clip(obj.get("summary"), 1200), "urgent": bool(obj.get("urgent")),
           "urgent_text": _clip(obj.get("urgent_text"), 300), "repos": [], "candidates": []}
    for r in obj.get("repos") or []:
        if not isinstance(r, dict):
            continue
        name = str(r.get("full_name") or "").strip()
        if not REPO_RE.match(name):
            problems.append(f"repo {name[:60]!r} is not owner/name")
            continue
        try:
            stars = int(r.get("stars") or 0)
        except (TypeError, ValueError):
            stars = 0
        rep["repos"].append({"full_name": name, "url": f"https://github.com/{name}", "stars": max(0, stars),
                             "topic": _clip(r.get("topic"), 120), "why": _clip(r.get("why"), 300)})
    seen_ids = set()
    for c in obj.get("candidates") or []:
        if not isinstance(c, dict):
            continue
        cls = str(c.get("class") or "")
        cid = str(c.get("id") or "").strip().lower()
        if cls not in CLASSES:
            problems.append(f"candidate {cid[:40]!r}: unknown class {cls[:30]!r}")
            continue
        if not ID_RE.match(cid) or cid in seen_ids:
            problems.append(f"candidate id {cid[:40]!r} is not a short unique kebab-case id")
            continue
        seen_ids.add(cid)
        repo = str(c.get("repo") or "").strip()
        out = {"id": cid, "class": cls, "title": _clip(c.get("title"), 160) or cid,
               "plain": _clip(c.get("plain"), 400), "benefit": _clip(c.get("benefit"), 300),
               "risk": str(c.get("risk") or "medium") if str(c.get("risk")) in ("low", "medium", "high") else "medium",
               "repo": repo if REPO_RE.match(repo) else "", "url": _clip(c.get("url"), 300),
               "implemented": bool(c.get("implemented")) and cls in ("hub-code", "syncthing-options"),
               "files": [_clip(f, 200) for f in (c.get("files") or [])[:30] if isinstance(f, str)],
               "component": _clip(c.get("component"), 40).lower(), "version": _clip(c.get("version"), 40),
               "published_at": _clip(c.get("published_at"), 40), "needs_owner": _clip(c.get("needs_owner"), 300)}
        if cls == "third-party" and not out["repo"]:
            problems.append(f"candidate {cid}: a third-party project needs its owner/name")
            continue
        rep["candidates"].append(out)
    return rep, problems


# ---- the Syncthing component update (H17.2) ------------------------------------------------------------------------

class _HttpsOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.lower().startswith("https://"):
            raise urllib.error.HTTPError(newurl, code, "refused a redirect that is not https", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class SyncthingUpdate:
    def __init__(self, up: "Upgrades"):
        self.up = up
        self.ctx = up.ctx
        self.log = up.log

    def sources(self) -> tuple:
        """(releases API url, allowed download prefix). Fixed to GitHub for the live hub; a test instance may use a
        local fake server on 127.0.0.1."""
        api, pre = SYNCTHING_API, SYNCTHING_DL
        if self.ctx.test:
            a, p = str(self.up.cfg("syncthing_api") or ""), str(self.up.cfg("syncthing_download_prefix") or "")
            if a or p:
                if not (a.startswith("http://127.0.0.1:") and p.startswith("http://127.0.0.1:")):
                    raise ValueError("test instances may only use a release server on http://127.0.0.1")
                api, pre = a, p
            else:
                raise ValueError("a test instance never contacts GitHub (set upgrades.syncthing_api)")
        return api, pre

    def _open(self, url: str, accept: str, timeout: float = 60):
        handlers = [_HttpsOnly()] if url.startswith("https://") else [urllib.request.ProxyHandler({})]
        opener = urllib.request.build_opener(*handlers)
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": accept})
        return opener.open(req, timeout=timeout)

    def fetch(self, url: str, limit: int, dest: Path | None = None, accept: str = "application/octet-stream"):
        with self._open(url, accept) as r:
            total = 0
            chunks = []
            f = open(dest, "wb") if dest else None
            try:
                while True:
                    b = r.read(1024 * 1024)
                    if not b:
                        break
                    total += len(b)
                    if total > limit:
                        raise ValueError(f"{url} is bigger than {limit // (1024 * 1024)} MB")
                    if f:
                        f.write(b)
                    else:
                        chunks.append(b)
            finally:
                if f:
                    f.close()
        return None if dest else b"".join(chunks)

    def current(self) -> dict:
        k = self.ctx.stproc
        info = k.exe_info() if k is not None else {}
        return {"version": info.get("version") or "", "sha256": info.get("sha256") or "", "exe": str(k.exe) if k else ""}

    def pick(self, releases: list, current_tag: str, now: float) -> dict:
        """The release to install, or {"none": why}: newest stable, >= min age, newer, same major, not failed."""
        cur = parse_tag(current_tag)
        if cur is None:
            return {"none": f"the installed Syncthing version {current_tag!r} is not known"}
        min_age = float(self.up.cfg("syncthing_min_age_days")) * 86400
        failed = self.up.failed()
        best, newer_major, too_new = None, None, None
        for r in releases if isinstance(releases, list) else []:
            if not isinstance(r, dict) or r.get("draft") or r.get("prerelease"):
                continue
            tag = str(r.get("tag_name") or "")
            v = parse_tag(tag)
            if v is None or v <= cur:
                continue
            pub = parse_iso(r.get("published_at") or "")
            if pub is None:
                continue
            if v[0] != cur[0]:
                newer_major = tag if newer_major is None or v > parse_tag(newer_major) else newer_major
                continue
            if now - pub < min_age:
                too_new = tag
                continue
            if f"syncthing-{tag}" in failed:
                continue
            if best is None or v > parse_tag(best["tag_name"]):
                best = r
        if best is not None:
            return best
        if too_new:
            return {"none": f"Syncthing {too_new} is out but younger than "
                            f"{int(self.up.cfg('syncthing_min_age_days'))} days; it is installed once it has proved "
                            "stable"}
        if newer_major:
            return {"none": f"Syncthing {newer_major} is a new major version; it needs the owner", "major": newer_major}
        return {"none": f"Syncthing {current_tag} is the newest stable version"}

    def check(self, apply: bool) -> dict:
        """One component pass. Returns {"state": "updated"|"up-to-date"|"waiting"|"report"|"failed"|"skipped",
        "text": plain English, ...}."""
        k = self.ctx.stproc
        if k is None or not k.enabled:
            return {"state": "skipped", "text": "Syncthing is not managed by this hub instance"}
        home = os.path.normcase(os.path.abspath(str(self.ctx.paths.home)))
        exe = os.path.normcase(os.path.abspath(str(k.exe)))
        if not exe.startswith(home.rstrip("\\/") + os.sep):
            return {"state": "skipped", "text": f"Syncthing ({k.exe}) is not inside this hub's folder, so it is not "
                                                "updated from here"}
        cur = self.current()
        try:
            api, prefix = self.sources()
            raw = self.fetch(api, 4 * 1024 * 1024, accept="application/vnd.github+json")
            releases = json.loads(raw.decode("utf-8"))
        except (OSError, ValueError, urllib.error.URLError) as e:
            return {"state": "failed", "text": f"could not read the Syncthing releases: {e}"}
        pick = self.pick(releases, cur["version"], time.time())
        if "none" in pick:
            st = "report" if pick.get("major") else "up-to-date"
            return {"state": st, "text": pick["none"], "current": cur["version"]}
        tag = pick["tag_name"]
        if not apply:
            return {"state": "report", "text": f"Syncthing {tag} is available (automatic component updates are off)",
                    "version": tag, "current": cur["version"]}
        why = self.up.su.busy(restart=False)       # the hub keeps running; the fence keeps its confirmed PCs
        if why:
            return {"state": "waiting", "text": f"Syncthing {tag} is ready to install, but {why}; next check",
                    "version": tag}
        return self.install(pick, prefix, cur)

    def install(self, rel: dict, prefix: str, cur: dict) -> dict:
        tag = rel["tag_name"]
        assets = {str(a.get("name")): str(a.get("browser_download_url") or "")
                  for a in rel.get("assets") or [] if isinstance(a, dict)}
        zname = f"syncthing-windows-amd64-{tag}.zip"
        sname = "sha256sum.txt.asc" if "sha256sum.txt.asc" in assets else "sha256sum.txt"
        zurl, surl = assets.get(zname, ""), assets.get(sname, "")
        if not zurl or not surl:
            return {"state": "failed", "text": f"Syncthing {tag}: the release has no {zname} or no {sname}"}
        if not (zurl.startswith(prefix) and surl.startswith(prefix)):
            return {"state": "failed", "text": f"Syncthing {tag}: the download is not on the official release page"}
        d = Path(self.ctx.paths.stage) / "selfupdate" / f"syncthing-{tag}"
        shutil.rmtree(d, ignore_errors=True)
        d.mkdir(parents=True)
        try:
            sums = parse_sums(self.fetch(surl, 1024 * 1024).decode("utf-8", "replace"))
            want = sums.get(zname)
            if not want:
                raise ValueError(f"{sname} does not list {zname}")
            zpath = d / zname
            self.fetch(zurl, ZIP_MAX, dest=zpath)
            got = sha256_file(zpath)
            if got != want:
                raise ValueError(f"the download's checksum {got[:12]}... does not match {sname} ({want[:12]}...)")
            with zipfile.ZipFile(zpath) as z:
                members = [m for m in z.infolist() if m.filename.replace("\\", "/").lower().endswith("/syncthing.exe")
                           and m.filename.count("/") == 1]
                if len(members) != 1:
                    raise ValueError("the zip does not hold exactly one syncthing.exe")
                m = members[0]
                if m.file_size > EXE_MAX:
                    raise ValueError("syncthing.exe in the zip is too big")
                new_exe = d / "syncthing.exe"
                with z.open(m) as src, open(new_exe, "wb") as dst:
                    shutil.copyfileobj(src, dst, 1024 * 1024)
            from .stproc import exe_version
            v = exe_version(new_exe)
            if v != tag:
                raise ValueError(f"the new syncthing.exe says it is {v or 'nothing'}, not {tag}")
        except (OSError, ValueError, zipfile.BadZipFile, urllib.error.URLError) as e:
            self.up.record_failure(f"syncthing-{tag}", str(e))
            return {"state": "failed", "text": f"Syncthing {tag} was not installed: {e}", "version": tag}
        return self.swap(new_exe, tag, cur)

    @staticmethod
    def free_exe(exe: Path, timeout_s: float = 30.0) -> bool:
        """Wait until no process runs from exactly this file (ending such processes: an exe inside this hub's own
        folder is ours by definition). True when the file is free."""
        from .stproc import image_path, kill_pid, process_table, same_file
        end = time.time() + timeout_s
        while True:
            ours = [pid for pid, (_pp, name) in process_table().items()
                    if str(name).lower() == exe.name.lower() and same_file(image_path(pid), exe)]
            if not ours:
                return True
            if time.time() >= end:
                return False
            for pid in ours:
                kill_pid(pid)
            time.sleep(0.5)

    @staticmethod
    def _replace(src: Path, dst: Path, timeout_s: float = 30.0) -> None:
        end = time.time() + timeout_s
        while True:
            try:
                os.replace(src, dst)
                return
            except PermissionError:
                if time.time() >= end:
                    raise
                time.sleep(0.5)

    def swap(self, new_exe: Path, tag: str, cur: dict) -> dict:
        k = self.ctx.stproc
        old_exe = Path(k.exe)
        old_ver = cur["version"] or "old"
        backup = old_exe.with_name(f"syncthing.exe.prev-{old_ver}")
        new_sha = sha256_file(new_exe)
        was_manage = k.manage
        k.manage = False                              # the keeper must not start the old exe in between
        try:
            if not k.stop(timeout_s=30) or not self.free_exe(old_exe):
                return {"state": "failed", "text": f"Syncthing {tag} was not installed: Syncthing could not be "
                                                   "stopped", "version": tag}
            if old_exe.exists():
                self._replace(old_exe, backup)
            shutil.copy2(new_exe, old_exe)
            ok = self._start_and_adopt(k)
            if ok:
                def upd(c):
                    c["syncthing"]["version"] = tag
                    c["syncthing"]["sha256"] = new_sha
                self.ctx.conf.update_and_save(upd)
                for old in sorted(old_exe.parent.glob("syncthing.exe.prev-*"), key=lambda p: p.stat().st_mtime,
                                  reverse=True)[2:]:
                    try:
                        old.unlink()
                    except OSError:
                        pass
                self.log.warning("Syncthing updated from %s to %s", old_ver, tag)
                return {"state": "updated", "text": f"Syncthing was updated from {old_ver} to {tag} (official "
                                                    "release, checksum verified); the computers follow by themselves",
                        "version": tag, "from": old_ver}
            # rollback
            self.log.error("Syncthing %s did not start; putting %s back", tag, old_ver)
            k.stop(timeout_s=30)
            self.free_exe(old_exe)
            if backup.exists():
                self._replace(backup, old_exe)
            back = self._start_and_adopt(k)
            self.up.record_failure(f"syncthing-{tag}", "it did not start")
            text = (f"Syncthing {tag} did not start on the server, so {old_ver} was put back"
                    + ("" if back else " - but it is not answering yet either; the hub keeps trying to start it")
                    + ". Nothing else changed.")
            self.up.chat("error", f"Upgrade undone: {text}")
            return {"state": "failed", "text": text, "version": tag, "rolled_back": True, "restored": back}
        except OSError as e:
            self.log.exception("Syncthing swap failed")
            try:
                if backup.exists():
                    if old_exe.exists() and sha256_file(old_exe) == new_sha:
                        self.free_exe(old_exe)
                        self._replace(backup, old_exe)
                    elif not old_exe.exists():
                        self._replace(backup, old_exe)
            except OSError:
                pass
            self._start_and_adopt(k)
            self.up.record_failure(f"syncthing-{tag}", str(e))
            return {"state": "failed", "text": f"Syncthing {tag} was not installed: {e}", "version": tag}
        finally:
            k.manage = was_manage

    def _start_and_adopt(self, k, wait_s: float | None = None) -> bool:
        wait_s = float(wait_s if wait_s is not None else self.up.cfg("syncthing_start_s"))
        try:
            k.start(wait_s=min(wait_s, 60))
        except Exception as e:
            self.log.error("Syncthing start failed: %s", e)
            return False
        end = time.time() + wait_s
        while time.time() < end:
            try:
                if k.adopt():
                    return True
            except Exception:
                pass
            time.sleep(1.0)
        return False


# ---- the module ----------------------------------------------------------------------------------------------------

class Upgrades:
    def __init__(self, ctx, clock=time.time, stopper=None):
        self.ctx = ctx
        self.clock = clock
        self.log = ctx.logger("upgrades")
        self.dir = Path(ctx.paths.state) / "upgrades"
        self.reports = self.dir / "reports"
        self.runs_dir = self.dir / "runs"
        self.su = SelfUpdate(ctx, stopper=stopper, clock=clock)
        self.st = SyncthingUpdate(self)
        self._lock = threading.RLock()
        self.running = None                    # {"id","kind","since","phase"}
        self._popen = None
        self._job = None
        self._stop_reason = ""
        self._subscribed = False

    # -- config --
    def cfg(self, key: str):
        d = DEFAULTS.get(key)
        v = self.ctx.conf.get_path(f"upgrades.{key}", None)
        if key == "enabled":
            return (not self.ctx.test) if v is None else bool(v)
        if v is None:
            return d
        if key == "time":
            return v if isinstance(v, str) and HHMM_RE.match(v) else d
        if key == "model":
            return v if isinstance(v, str) and MODEL_RE.match(v) else d
        if key == "effort":
            return v if v in EFFORTS else d
        if key == "auto_apply":
            return [c for c in v if c in AUTO_CLASSES] if isinstance(v, list) else d
        if isinstance(d, bool):
            return bool(v)
        if isinstance(d, (int, float)) and not isinstance(d, bool):
            try:
                x = float(v)
            except (TypeError, ValueError):
                return d
            lim = {"max_minutes": (5, 240), "window_h": (0.25, 23), "max_changes": (0, 5),
                   "proposals_per_run": (0, 10), "owner_per_day": (0, 50), "syncthing_min_age_days": (7, 365),
                   "ready_keep_h": (0.5, 72), "ok_keep_h": (1, 720), "retry_failed_days": (1, 365),
                   "proposal_keep_days": (1, 90), "syncthing_start_s": (10, 600), "tick_s": (1, 600)}.get(key)
            if lim:
                x = max(lim[0], min(lim[1], x))
            return type(d)(x)
        return v

    # -- small state --
    def _read(self, name: str, default):
        v = _state.read_json(self.dir / name, default=None)
        return v if isinstance(v, type(default)) else default

    def status_file(self) -> dict:
        return self._read("status.json", {})

    def _set_status(self, **kw) -> None:
        _state.update_json(self.dir / "status.json", lambda o: {**(o or {}), **kw}, default={})

    def failed(self) -> dict:
        d = self._read("failed.json", {})
        keep = float(self.cfg("retry_failed_days")) * 86400
        now = self.clock()
        return {k: v for k, v in d.items() if isinstance(v, dict) and now - float(v.get("at") or 0) < keep}

    def record_failure(self, key: str, why: str) -> None:
        _state.update_json(self.dir / "failed.json",
                           lambda o: {**(o or {}), key: {"at": self.clock(), "why": _clip(why, 300)}}, default={})

    def chat(self, kind: str, text: str, choices=None) -> dict | None:
        chat = getattr(self.ctx, "chat", None)
        if chat is None:
            self.log.info("(no chat) %s: %s", kind, text)
            return None
        try:
            return chat.post("hub", kind, text, choices=choices)
        except Exception:
            self.log.exception("could not post to the chat")
            return None

    # -- schedule --
    def slot(self, now: float) -> float:
        """Today's check time (epoch, local time)."""
        h, m = (int(x) for x in self.cfg("time").split(":"))
        lt = time.localtime(now)
        return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, h, m, 0, 0, 0, -1))

    def due(self, now: float | None = None) -> bool:
        now = self.clock() if now is None else now
        if not self.cfg("enabled") or self.running is not None:
            return False
        s = self.slot(now)
        if not (s <= now < s + float(self.cfg("window_h")) * 3600):
            return False
        return self.status_file().get("last_daily_date") != _today(now)

    def next_run(self, now: float | None = None) -> float | None:
        now = self.clock() if now is None else now
        if not self.cfg("enabled"):
            return None
        s = self.slot(now)
        if self.status_file().get("last_daily_date") == _today(now) or now >= s + float(self.cfg("window_h")) * 3600:
            s = self.slot(now + 86400)
        return max(s, now)

    def tick(self):
        if not self._subscribed:
            self.subscribe()
        try:
            self.su.finish()
        except Exception:
            self.log.exception("finishing a self-update failed")
        try:
            self.su.try_ready()
        except Exception:
            self.log.exception("applying a ready update failed")
        try:
            self.expire_proposals()
        except Exception:
            self.log.exception("closing old proposals failed")
        if self.due():
            self._set_status(last_daily_date=_today(self.clock()))
            self.ctx.spawn("upgrade-check", self.run_check, "daily")

    def check_now(self, who: str = "owner") -> tuple:
        with self._lock:
            if self.running is not None:
                return False, "a check is already running"
            now = self.clock()
            recent = [t for t in self.status_file().get("owner_runs") or [] if now - float(t) < 86400]
            if len(recent) >= int(self.cfg("owner_per_day")):
                return False, f"at most {int(self.cfg('owner_per_day'))} checks a day; try again later"
            self._set_status(owner_runs=recent + [now])
            self.running = {"id": "", "kind": who, "since": now, "phase": "starting"}
        self.ctx.spawn("upgrade-check", self.run_check, who, True)
        return True, ""

    def stop_run(self, why: str = "stopped by the owner") -> bool:
        with self._lock:
            if self.running is None:
                return False
            self._stop_reason = why
            p, job = self._popen, self._job
        if p is not None:
            from .doctor import kill_tree
            kill_tree(p, job)
        return True

    # -- inventory --
    def inventory(self) -> dict:
        inv = {"home_cloud_version": __version__, "python": platform.python_version(),
               "os": platform.platform(), "webview2_sdk": WEBVIEW2_SDK, "webview2_runtime": "Evergreen (updates itself)"}
        try:
            inv["syncthing"] = self.st.current()["version"] or "unknown"
        except Exception:
            inv["syncthing"] = "unknown"
        inv["tailscale"] = (file_version(TAILSCALE_EXE) or "unknown") if not self.ctx.test else "(test instance)"
        prog = self.claude_program()
        inv["claude_cli"] = "unknown"
        if prog:
            try:
                r = subprocess.run(prog + ["--version"], capture_output=True, text=True, encoding="utf-8",
                                   errors="replace", timeout=30, stdin=subprocess.DEVNULL, env=self.child_env(),
                                   creationflags=NO_WINDOW)
                inv["claude_cli"] = (r.stdout or r.stderr).strip().splitlines()[0][:80] if (r.stdout or r.stderr) \
                    else "unknown"
            except (OSError, subprocess.SubprocessError, IndexError):
                pass
        inv["modules"] = sorted(n for n, m in (self.ctx.modules or {}).items() if (m or {}).get("loaded"))
        try:
            from .st import FOLDER_32, options_31
            inv["syncthing_options"] = {"server": options_31(self.ctx.conf["syncthing"]["listen"] or
                                                             "tcp://127.0.0.1:22000"), "folder": dict(FOLDER_32)}
        except Exception:
            pass
        inv["techniques"] = TECHNIQUES
        return inv

    # -- how sync really ran (2026-12-13: the check also learns from Home Cloud's own logs, not only from GitHub) --
    def sync_health(self, hours: int = 24) -> str:
        """A short, secret-scrubbed digest of the last `hours` of hub.log and syncthing.log plus the open alarms:
        repeated problems are grouped (numbers folded) with a count, newest example kept. Never raises."""
        try:
            from .agents import scrub_lines
        except Exception:
            return "(not available)"
        cutoff = (_dt.datetime.now() - _dt.timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
        out = []

        def digest(path, pick, limit, max_bytes):
            groups = {}
            try:
                lines = _state.tail_lines(path, 200000, max_bytes)
            except Exception:
                return ["- (log not readable)"]
            for ln in lines:
                if len(ln) < 20 or ln[:19] < cutoff or not pick(ln):
                    continue
                body = re.sub(r'file\.name=("[^"]*"|\S+)|path=("[^"]*"|\S+)|address=\S+', "", ln[20:])
                key = re.sub(r"\d+", "#", body)[:160]
                g = groups.setdefault(key, [0, ""])
                g[0] += 1
                g[1] = ln[:300]
            top = sorted(groups.values(), key=lambda g: -g[0])[:limit]
            return scrub_lines(f"- {n} x, last: {ex}" for n, ex in top) or ["- (nothing)"]

        def section(title, fn):
            out.append(f"\n### {title}")
            try:
                out.extend(scrub_lines(fn()) or ["- (nothing)"])
            except Exception as e:
                out.append(f"- (not available: {type(e).__name__})")

        p = self.ctx.paths
        web_err = re.compile(r"hub\.web: \S+ \S+ -> [45]\d\d ")
        out.append(f"## A. Problems in the last {hours} h")
        section("Hub log: warnings, errors and refused requests (grouped)",
                lambda: digest(p.hub_log, lambda ln: " WARNING " in ln or " ERROR " in ln or " CRITICAL " in ln
                               or bool(web_err.search(ln)), 40, 4_000_000))
        section("Syncthing log on asus: warnings and errors (grouped)",
                lambda: digest(p.syncthing_log, lambda ln: " WRN " in ln or " ERR " in ln, 30, 6_000_000))
        section("Open alarms",
                lambda: [f"- {a.get('level')} {a.get('key')}: {a.get('text')}" for a in (self.ctx.alarms.list() or [])])
        out.append(f"\n## B. Normal activity and speed in the last {hours} h")
        section("Hub web requests: busiest and slowest (route, count, average ms, max ms)",
                lambda: self._web_stats(p.hub_log, cutoff))
        section("Hub log: busiest normal messages (grouped)",
                lambda: digest(p.hub_log, lambda ln: " INFO " in ln and "hub.web:" not in ln, 25, 4_000_000))
        section("Syncthing on asus: what it did (grouped by kind and folder, with bytes)",
                lambda: self._sync_activity(p.syncthing_log, cutoff))
        out.append("\n## C. Resources right now")
        section("Processes, disk and folder sizes", self._resources)
        section("Syncthing folders on asus", self._folder_stats)
        out.append("\n## D. The other computers")
        section("Their latest reports and their own status check (diag: agent, Syncthing, folders, log)",
                self._computers)
        return "\n".join(out)[:60000]

    def _web_stats(self, path, cutoff) -> list:
        rx = re.compile(r"hub\.web: (\S+) (\S+) -> (\d{3}) \((\d+) ms\)")
        st = {}
        for ln in _state.tail_lines(path, 400000, 8_000_000):
            if ln[:19] < cutoff:
                continue
            m = rx.search(ln)
            if not m:
                continue
            route = re.sub(r"/[0-9a-f]{8,}|/\d+", "/<id>", m.group(2).split("?")[0])
            k = f"{m.group(1)} {route} -> {m.group(3)}"
            s = st.setdefault(k, [0, 0, 0])
            ms = int(m.group(4))
            s[0] += 1
            s[1] += ms
            s[2] = max(s[2], ms)
        rows = lambda items: [f"- {k}: {n} x, avg {tot // max(n, 1)} ms, max {mx} ms" for k, (n, tot, mx) in items]
        busy = sorted(st.items(), key=lambda kv: -kv[1][0])[:20]
        slow = sorted(st.items(), key=lambda kv: -kv[1][2])[:10]
        return ["busiest:"] + rows(busy) + ["slowest:"] + rows(slow)

    def _sync_activity(self, path, cutoff) -> list:
        rx = re.compile(r" INF ([A-Z][a-z]+(?: [a-z]+){0,3}) \(.*?folder\.id=(\S+)")
        size_rx = re.compile(r"file\.size=(\d+)")
        st = {}
        for ln in _state.tail_lines(path, 400000, 8_000_000):
            if ln[:19] < cutoff:
                continue
            m = rx.search(ln)
            if not m:
                continue
            s = st.setdefault(f"{m.group(1)} [{m.group(2)}]", [0, 0])
            s[0] += 1
            sz = size_rx.search(ln)
            s[1] += int(sz.group(1)) if sz else 0
        return [f"- {k}: {n} x, {b / 1048576:.1f} MB" for k, (n, b) in sorted(st.items(), key=lambda kv: -kv[1][0])][:30]

    def _resources(self) -> list:
        out = []
        t = os.times()
        out.append(f"- hub process: cpu {t.user + t.system:.0f} s since start, memory {self._own_memory_mb()} MB, "
                   f"threads {threading.active_count()}")
        try:
            s = self.ctx.st.status()
            keep = {k: s.get(k) for k in ("alloc", "sys", "goroutines", "cpuPercent", "uptime", "numCPU") if k in s}
            for k in ("alloc", "sys"):
                if isinstance(keep.get(k), (int, float)):
                    keep[k] = f"{keep[k] / 1048576:.0f} MB"
            out.append(f"- syncthing on asus: {keep}")
        except Exception as e:
            out.append(f"- syncthing status: not available ({type(e).__name__})")
        p = self.ctx.paths
        home = Path(p.hub_log).parent.parent
        for label, d in (("cloud drive", Path(r"C:\Users\princ\Cloud")), ("hub folder", home)):
            try:
                u = shutil.disk_usage(d)
                out.append(f"- disk of {label}: {u.free / 1073741824:.1f} GB free of {u.total / 1073741824:.0f} GB")
                break
            except OSError:
                continue
        for sub in ("logs", "state", "stage", "tmp", "trash", "downloads", "releases", "retired", "doctor"):
            d = home / sub
            if d.is_dir():
                n, b = 0, 0
                for f in d.rglob("*"):
                    try:
                        if f.is_file():
                            n += 1
                            b += f.stat().st_size
                    except OSError:
                        pass
                    if n > 200000:
                        break
                out.append(f"- hub {sub}\\: {n} files, {b / 1048576:.0f} MB")
        return out

    @staticmethod
    def _own_memory_mb() -> str:
        try:
            class PMC(ctypes.Structure):
                _fields_ = [("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong),
                            ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                            ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]
            c = PMC()
            c.cb = ctypes.sizeof(PMC)
            k32 = ctypes.WinDLL("kernel32")
            k32.GetCurrentProcess.restype = ctypes.c_void_p
            ok = ctypes.WinDLL("psapi").GetProcessMemoryInfo(ctypes.c_void_p(k32.GetCurrentProcess()),
                                                            ctypes.byref(c), c.cb)
            return f"{c.WorkingSetSize / 1048576:.0f} (peak {c.PeakWorkingSetSize / 1048576:.0f})" if ok else "?"
        except Exception:
            return "?"

    def _folder_stats(self) -> list:
        out = []
        for f in self.ctx.st.folders():
            fid = f.get("id")
            d = self.ctx.st.db_status(fid)
            keep = {k: d.get(k) for k in ("state", "globalFiles", "globalBytes", "localFiles", "localBytes",
                                          "needFiles", "needBytes", "pullErrors", "errors", "sequence") if k in d}
            for k in ("globalBytes", "localBytes", "needBytes"):
                if isinstance(keep.get(k), (int, float)):
                    keep[k] = f"{keep[k] / 1073741824:.2f} GB"
            out.append(f"- {fid} ({f.get('label')}): {keep}; rescan every {f.get('rescanIntervalS')} s, "
                       f"watcher {f.get('fsWatcherEnabled')}")
        return out

    def _computers(self) -> list:
        ag = getattr(self.ctx, "agents", None)
        if ag is None:
            return ["- (the agent registry is not running)"]
        out = []
        for v in ag.list():
            dev = v.get("device_id", "")
            keep = {k: v.get(k) for k in ("name", "state", "detail", "agent_version", "report_age_s", "stale",
                                          "error_for_s", "last_offline", "caught_up_at", "folders", "errors",
                                          "progress") if k in v}
            out.append(f"- {json.dumps(keep, default=str)[:3000]}")
            res = ag.last_result(dev, "diag")
            if res:
                out.append(f"  status check from {res.get('at')} (last 80 lines):")
                out += ["    " + ln for ln in str(res.get("output") or "").splitlines()[-80:]]
            else:
                out.append("  no status check from this computer (it was off or did not answer)")
        return out or ["- (no computers joined)"]

    def fresh_diags(self, wait_s: float = 90) -> None:
        """Ask every computer that reported in the last few minutes for a status check (the read-only diag action),
        and wait up to wait_s for the answers so the nightly digest sees today's state. Never raises."""
        ag = getattr(self.ctx, "agents", None)
        if ag is None or self.ctx.test:
            return
        try:
            asked = []
            for v in ag.list():
                age = v.get("report_age_s")
                if isinstance(age, (int, float)) and age <= 300:
                    asked.append((v["device_id"], ag.queue(v["device_id"], "diag"), self.clock()))
            end = time.monotonic() + wait_s
            while asked and time.monotonic() < end and not self.ctx.stopping.is_set():
                asked = [a for a in asked if not ((ag.last_result(a[0], "diag") or {}).get("at") or 0) >= a[2]]
                if asked:
                    self.ctx.stopping.wait(3)
        except Exception:
            pass

    # -- claude --
    def claude_program(self) -> list | None:
        from .doctor import CLAUDE_WINGET
        c = str(self.cfg("claude") or "").strip()
        if not c:
            if self.ctx.test:
                return None
            found = (CLAUDE_WINGET if Path(CLAUDE_WINGET).is_file() else None) or shutil.which("claude.exe")
            return [found] if found else None
        p = Path(c)
        if not p.is_file():
            return None
        if p.suffix.lower() == ".py":
            return [str(self.ctx.paths.python), str(p)]
        return [str(p)]

    def claude_args(self, session_id: str, label: str) -> list:
        # verified against `claude --help` of 2.1.334 (UNIT-REPORT.md): --restricted keeps the file tools inside the
        # workspace and removes every tool that runs commands; the hub runs the tests itself.
        return ["-p", "--input-format", "text", "--output-format", "stream-json", "--verbose",
                "--model", str(self.cfg("model")), "--effort", str(self.cfg("effort")),
                "--permission-mode", "auto", "--permission-prompts", "none",
                "--restricted", "--tools", CLAUDE_TOOLS, "--allowedTools", CLAUDE_ALLOWED,
                "--strict-mcp-config", "--session-id", session_id, "--name", label]

    def child_env(self) -> dict:
        from .doctor import clean_env
        env = clean_env()
        env.update(PYTHONIOENCODING="utf-8", PYTHONUTF8="1", HOMECLOUD_UPGRADE="1")
        py = str(Path(self.ctx.paths.python).parent)
        env["PATH"] = py + os.pathsep + env.get("PATH", "")
        return env

    def run_claude(self, prompt: str, cwd: Path, rid: str, label: str) -> dict:
        """One Claude run. {"ok","result","is_error","error","session_id","cost_usd","turns","seconds","tools",
        "denials"} - through ctx.assistant.run_job when hub\\assistant.py offers it, else the internal runner."""
        timeout = float(self.cfg("max_minutes")) * 60
        asst = getattr(self.ctx, "assistant", None)
        fn = getattr(asst, "run_job", None)
        if callable(fn) and self.cfg("use_assistant"):
            try:
                r = fn(prompt=prompt, cwd=str(cwd), model=str(self.cfg("model")), effort=str(self.cfg("effort")),
                       tools=CLAUDE_TOOLS, allowed_tools=CLAUDE_ALLOWED, permission_mode="auto", restricted=True,
                       timeout_s=timeout, label=label)
                if isinstance(r, dict):
                    return {"ok": bool(r.get("ok")), "result": str(r.get("result") or ""),
                            "is_error": bool(r.get("is_error")), "error": str(r.get("error") or ""),
                            "session_id": str(r.get("session_id") or ""), "cost_usd": r.get("cost_usd"),
                            "turns": r.get("turns"), "seconds": r.get("seconds"), "tools": r.get("tools") or [],
                            "denials": r.get("denials") or []}
            except Exception as e:
                self.log.exception("ctx.assistant.run_job failed; using the internal runner")
                if self.ctx.stopping.is_set():
                    return {"ok": False, "error": f"the assistant failed: {e}", "result": ""}
        return self._run_internal(prompt, cwd, rid, label, timeout)

    def _run_internal(self, prompt: str, cwd: Path, rid: str, label: str, timeout: float) -> dict:
        from .doctor import _Job, kill_tree
        prog = self.claude_program()
        if prog is None:
            return {"ok": False, "error": "Claude Code (claude.exe) was not found on this server", "result": ""}
        sid = str(uuid.uuid4())
        cmd = prog + self.claude_args(sid, label)
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        evlog = self.runs_dir / f"{rid}.jsonl"
        t0 = time.monotonic()
        job = _Job()
        try:
            p = subprocess.Popen(cmd, cwd=str(cwd), env=self.child_env(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, creationflags=NO_WINDOW)
        except OSError as e:
            return {"ok": False, "error": f"Claude could not be started: {e}", "result": ""}
        job.assign(p)
        with self._lock:
            self._popen, self._job = p, job
        res = {"ok": False, "result": "", "is_error": False, "error": "", "session_id": sid, "cost_usd": None,
               "turns": None, "seconds": None, "tools": [], "denials": []}
        err_chunks = []

        def writer():
            try:
                p.stdin.write(prompt.encode("utf-8"))
            except (OSError, ValueError):
                pass
            finally:
                try:
                    p.stdin.close()
                except (OSError, ValueError):
                    pass

        def err_reader():
            try:
                while True:
                    b = p.stderr.read(65536)
                    if not b:
                        break
                    if sum(len(x) for x in err_chunks) < 256 * 1024:
                        err_chunks.append(b)
            except (OSError, ValueError):
                pass

        def out_reader():
            total = 0
            try:
                for raw in iter(p.stdout.readline, b""):
                    total += len(raw)
                    if total > OUT_MAX:
                        continue
                    try:
                        ev = json.loads(raw.decode("utf-8", "replace"))
                    except ValueError:
                        continue
                    if isinstance(ev, dict):
                        self._event(ev, res, evlog)
            except (OSError, ValueError):
                pass

        threads = [threading.Thread(target=out_reader, daemon=True), threading.Thread(target=err_reader, daemon=True),
                   threading.Thread(target=writer, daemon=True)]
        for t in threads:
            t.start()
        end = time.monotonic() + timeout
        why = ""
        while p.poll() is None:
            if time.monotonic() >= end:
                why = f"it ran longer than {int(timeout // 60)} minutes and was stopped"
                break
            if self.ctx.stopping.is_set():
                why = "the hub is stopping"
                break
            if self._stop_reason:
                why = self._stop_reason
                break
            time.sleep(0.25)
        if p.poll() is None:
            kill_tree(p, job)
        try:
            p.wait(15)
        except subprocess.TimeoutExpired:
            pass
        for t in threads[:2]:
            t.join(5)
        for f in (p.stdout, p.stderr, p.stdin):
            try:
                f.close()
            except (OSError, ValueError):
                pass
        job.close()
        with self._lock:
            self._popen, self._job = None, None
        res["seconds"] = round(time.monotonic() - t0, 1)
        res["exit_code"] = p.returncode
        if why:
            res["ok"] = False
            res["error"] = why
        elif p.returncode != 0 or res["is_error"]:
            err = b"".join(err_chunks).decode("utf-8", "replace").strip()
            res["ok"] = False
            res["error"] = res["error"] or _clip(res["result"] or err or f"exit code {p.returncode}", 400)
        else:
            res["ok"] = True
        return res

    def _event(self, ev: dict, res: dict, evlog: Path) -> None:
        """Parse one stream-json event; keep a short line of it in runs\\<id>.jsonl."""
        t = ev.get("type")
        line = {"at": round(self.clock(), 3), "type": t}
        if t == "system":
            res["session_id"] = str(ev.get("session_id") or res["session_id"])
            line["subtype"] = ev.get("subtype")
        elif t == "assistant":
            for c in ((ev.get("message") or {}).get("content") or []):
                if not isinstance(c, dict):
                    continue
                if c.get("type") == "text":
                    line.setdefault("text", _clip(c.get("text"), 400))
                elif c.get("type") == "tool_use":
                    inp = c.get("input") or {}
                    what = inp.get("url") or inp.get("query") or inp.get("file_path") or inp.get("pattern") or ""
                    s = f"{c.get('name')}: {_clip(what, 160)}"
                    res["tools"].append(s)
                    line.setdefault("tools", []).append(s)
        elif t == "user":
            line["tool_results"] = sum(1 for c in ((ev.get("message") or {}).get("content") or [])
                                       if isinstance(c, dict) and c.get("type") == "tool_result")
        elif t == "result":
            res["result"] = str(ev.get("result") or "")
            res["is_error"] = bool(ev.get("is_error"))
            res["cost_usd"] = ev.get("total_cost_usd")
            res["turns"] = ev.get("num_turns")
            res["denials"] = [_clip(json.dumps(d, default=str), 200) for d in (ev.get("permission_denials") or [])][:20]
            line.update(result=_clip(res["result"], 2000), is_error=res["is_error"], cost_usd=res["cost_usd"],
                        turns=res["turns"])
        elif t == "rate_limit_event":
            _usage.note(ev.get("rate_limit_info"), "upgrades")     # the hub's usage reading; never raises
            return
        else:
            return
        try:
            from .agents import scrub_text
            line = json.loads(scrub_text(json.dumps(line, ensure_ascii=False)))
        except Exception:
            pass
        try:
            _state.append_jsonl(evlog, line)
        except OSError:
            pass

    # -- the prompt --
    def render_prompt(self, mode: str, inv: dict, work: Path | None, cwd: Path, date: str,
                      proposal: dict | None = None, note: str = "") -> str:
        tpl = Path(self.ctx.paths.templates) / "upgrades-prompt.md"
        text = tpl.read_text(encoding="utf-8")
        seen = self.seen()["repos"]
        known = sorted(seen, key=lambda n: -int((seen[n] or {}).get("stars") or 0))[:400]
        failed = self.failed()
        if mode == "proposal" and proposal:
            mode_block = (f"MODE: PROPOSAL. The owner said \"Do it\" to this third-party idea:\n"
                          f"- {proposal.get('title')} ({proposal.get('repo')}, {proposal.get('url')})\n"
                          f"- {proposal.get('plain')}\n"
                          "Do NOT research anything else. Bring the technique into the hub code in the workspace "
                          "(standard library Python only; never vendor, download or install the project itself or any "
                          "binary). Do not add or change any test (the existing tests are the gate; describe the test "
                          "a person should add in the candidate's \"plain\" text), then write the report with ONE "
                          "candidate of class \"hub-code\" (implemented true) - or implemented false with needs_owner "
                          "saying why it cannot be done safely that way.")
        else:
            mode_block = ("MODE: DAILY CHECK. Do steps 1-3 below. Implement at most "
                          f"{int(self.cfg('max_changes'))} hub-code or syncthing-options improvement(s) in the "
                          "workspace, only ones that are clearly worth it and safe; everything else is report only.")
        if work is None:
            mode_block += ("\nNO WORKSPACE: " + (note or "the repository is not available") +
                           ". Research and report only; implement nothing (implemented must be false).")
        repl = {
            "date": date,
            "mode_block": mode_block,
            "inventory_json": json.dumps(inv, indent=1, ensure_ascii=False, default=str),
            "sync_health": self.sync_health() if mode != "proposal" else "(not used for a proposal run)",
            "known_repos": "\n".join(f"- {n}" for n in known) or "- (none yet: this is the first check)",
            "known_count": str(len(seen)),
            "workspace": str(work) if work else "(none)",
            "report_path": str(cwd / "_upgrade" / "report.json"),
            "auto_apply": ", ".join(self.cfg("auto_apply")) or "(none)",
            "max_changes": str(int(self.cfg("max_changes"))),
            "option_whitelist": ", ".join(sorted(OPTION_WHITELIST)),
            "never_list": "\n".join(f"- {k}: {v}" for k, v in NEVER_AUTOMATIC.items()),
            "capabilities": "\n".join(f"- {why}" for _rx, why in CAPABILITY_TOKENS),
            "failed": "\n".join(f"- {k}: {(v or {}).get('why', '')}" for k, v in failed.items()) or "- (none)",
        }
        for k, v in repl.items():
            text = text.replace("{{" + k + "}}", v)
        return text

    # -- report --
    def parse_report(self, cwd: Path, res: dict) -> tuple:
        f = cwd / "_upgrade" / "report.json"
        obj = None
        problems = []
        if f.is_file():
            obj = _state.read_json(f, default=None)
            if obj is None:
                problems.append("_upgrade\\report.json is not valid JSON")
        if obj is None:
            obj = extract_report(res.get("result") or "")
        if obj is None:
            return None, problems + ["Claude did not produce a report"]
        rep, p2 = validate_report(obj)
        return rep, problems + p2

    def seen(self) -> dict:
        d = self._read("seen.json", {})
        d.setdefault("repos", {})
        if not isinstance(d["repos"], dict):
            d["repos"] = {}
        return d

    def update_seen(self, rep: dict, date: str, rid: str = "") -> list:
        """Record every repository of the report (and candidates' repos); returns the ones not seen before."""
        new = []
        names = {r["full_name"]: r for r in rep.get("repos") or []}
        for c in rep.get("candidates") or []:
            if c.get("repo") and c["repo"] not in names:
                names[c["repo"]] = {"full_name": c["repo"], "url": f"https://github.com/{c['repo']}", "stars": 0,
                                    "topic": c.get("class", ""), "why": c.get("title", "")}

        def upd(d):
            d = d if isinstance(d, dict) else {}
            repos = d.setdefault("repos", {})
            low = {k.lower(): k for k in repos}
            for name, r in names.items():
                key = low.get(name.lower())
                if key is None:
                    repos[name] = {"url": r["url"], "first_seen": date, "last_checked": date, "stars": r["stars"],
                                   "topic": r.get("topic", ""), "why": r.get("why", ""), "first_run": rid}
                    new.append(name)
                else:
                    e = repos[key]
                    e["last_checked"] = date
                    if r.get("stars"):
                        e["stars"] = r["stars"]
            d["updated"] = self.clock()
            return d
        _state.update_json(self.dir / "seen.json", upd, default={"repos": {}})
        return new

    def write_report(self, run: dict) -> str:
        """state\\upgrades\\reports\\<date>.md (+ .json with every run of that day). Returns the markdown."""
        date = run["date"]
        lines = [f"## Upgrade check {time.strftime('%Y-%m-%d %H:%M', time.localtime(run['started']))} "
                 f"({'daily' if run['kind'] == 'daily' else 'asked for: ' + run['kind']})", ""]
        lines.append(f"**Summary:** {run.get('summary_line', '')}")
        if run.get("claude_summary"):
            lines += ["", run["claude_summary"]]
        for title, key in (("Put live", "applied"),
                           ("Put live now (Home Cloud restarts for a moment and goes back to the previous version by "
                            "itself if anything is wrong)", "ready"), ("Waiting for your OK", "waiting"),
                           ("Ideas from other projects (nothing is installed unless you press Do it)", "proposals"),
                           ("Needs a person (never done automatically)", "needs_person"),
                           ("For your information", "report_only"), ("Problems", "problems")):
            items = run.get(key) or []
            if items:
                lines += ["", f"### {title}"] + [f"- {_clip(i, 600)}" for i in items]
        if run.get("new_repos"):
            lines += ["", "### Projects found for the first time"] + [f"- https://github.com/{n}"
                                                                     for n in run["new_repos"]]
        c = run.get("claude") or {}
        lines += ["", "### Details", f"- Claude: {'finished' if c.get('ok') else 'did not finish: ' + str(c.get('error'))}"
                  f"; {c.get('turns') or 0} turns, {round(float(c.get('seconds') or 0) / 60, 1)} min"
                  + (f", ${float(c['cost_usd']):.2f}" if isinstance(c.get("cost_usd"), (int, float)) else "")]
        t = run.get("tests")
        if t:
            lines.append("- Tests: " + ("all passed" if t.get("ok") else "FAILED") + " - " +
                         "; ".join(f"{s['pattern']}: {s['result']}" for s in t.get("suites") or []))
        lines.append(f"- Run id {run['id']}")
        md = "\n".join(lines) + "\n\n"
        self.reports.mkdir(parents=True, exist_ok=True)
        mdf = self.reports / f"{date}.md"
        old = mdf.read_text(encoding="utf-8") if mdf.is_file() else f"# Home Cloud upgrade checks - {date}\n\n"
        _state.write_text_atomic(mdf, old + md)

        def upd(d):
            d = d if isinstance(d, dict) else {"date": date, "runs": []}
            d.setdefault("runs", []).append({k: v for k, v in run.items() if k != "report"} |
                                            {"report": run.get("report")})
            return d
        _state.update_json(self.reports / f"{date}.json", upd, default={"date": date, "runs": []})
        cutoff = self.clock() - REPORT_DAYS * 86400
        for p in self.reports.glob("*.*"):
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink()
            except OSError:
                pass
        return md

    # -- the check --
    def run_check(self, kind: str = "daily", announce: bool = False) -> dict:
        with self._lock:
            if self.running is not None and self.running.get("id"):
                return {"ok": False, "why": "a check is already running"}
            rid = time.strftime("u-%Y%m%d-%H%M%S-", time.localtime(self.clock())) + _secrets.token_hex(2)
            self.running = {"id": rid, "kind": kind, "since": self.clock(), "phase": "preparing"}
            self._stop_reason = ""
        run = {"id": rid, "kind": kind, "started": self.clock(), "date": _today(self.clock()), "applied": [],
               "ready": [], "waiting": [], "proposals": [], "needs_person": [], "report_only": [], "problems": [],
               "new_repos": [], "urgent": False}
        apply_after = False
        try:
            if announce:
                self.chat("working", "Checking GitHub for ways to make Home Cloud faster and more efficient. This "
                                     "can take a while; the result appears here.")
            stamp = self.su.new_stamp()
            work, note = None, ""
            try:
                work = self.su.prepare_workspace(stamp)
                cwd = work
            except (SelfUpdateError, OSError) as e:
                note = str(e)
                cwd = Path(self.ctx.paths.stage) / "selfupdate" / stamp / "research"
                (cwd / "_upgrade").mkdir(parents=True, exist_ok=True)
                run["report_only"].append(f"Hub-code improvements are not possible right now: {note}")
            run["stamp"] = stamp
            self.running["phase"] = "asking the computers for a status check"
            self.fresh_diags()
            self.running["phase"] = "asking Claude"
            inv = self.inventory()
            prompt = self.render_prompt("daily", inv, work, cwd, run["date"], note=note)
            res = self.run_claude(prompt, cwd, rid, f"Home Cloud upgrade check {run['date']}")
            run["claude"] = {k: res.get(k) for k in ("ok", "error", "turns", "seconds", "cost_usd", "session_id")}
            rep, rprob = self.parse_report(cwd, res) if res.get("ok") or (cwd / "_upgrade" / "report.json").is_file() \
                else (None, [])
            if not res.get("ok"):
                run["problems"].append(f"Claude did not finish: {res.get('error') or 'unknown error'}"
                                       + ("; its half-done changes were not used" if work is not None else ""))
            run["problems"] += rprob[:10]
            run["report"] = rep
            if rep:
                run["claude_summary"] = rep["summary"]
                run["urgent"] = rep["urgent"]
                run["new_repos"] = self.update_seen(rep, run["date"], rid)
            # component: Syncthing (the hub reads the releases itself, whatever Claude found)
            self.running["phase"] = "checking Syncthing"
            comp = self.st.check(apply="component" in self.cfg("auto_apply"))
            run["syncthing"] = comp
            (run["applied"] if comp["state"] == "updated" else
             run["problems"] if comp["state"] == "failed" else run["report_only"]).append(comp["text"])
            for c in (rep or {}).get("candidates") or []:
                if c["class"] == "component" and c.get("component") != "syncthing":
                    run["report_only"].append(f"{c['title']}: {c['plain'] or c['benefit']}"
                                              + (" (installs itself or needs the owner)"))
            # hub-code / syncthing-options (only when Claude finished: a cut-off run may have left half an edit)
            if work is not None and res.get("ok"):
                self.running["phase"] = "checking Claude's changes"
                code = self.handle_code(work, stamp, rep or {"candidates": []}, run, source=f"upgrade check {run['date']}",
                                        owner_ok=False)
                apply_after = code.get("state") == "ready"
                if apply_after:
                    run["ready"].append(f"{code.get('title')} (every test passed)")
            # third-party proposals
            if rep:
                self.handle_third_party(rep, run)
        except Exception as e:
            self.log.exception("upgrade check %s failed", rid)
            run["problems"].append(f"the check stopped with an error: {type(e).__name__}: {e}")
        finally:
            run["finished"] = self.clock()
            run["summary_line"] = self.summary_line(run, apply_after)
            try:
                self.write_report(run)
            except Exception:
                self.log.exception("could not write the upgrade report")
            self._set_status(last_run={k: run.get(k) for k in ("id", "kind", "started", "finished", "summary_line",
                                                                "date")})
            self.chat("info", run["summary_line"] + " Details: ask Claude in the app (\"what did the upgrade check "
                                                    "find?\").")
            with self._lock:
                self.running = None
        if apply_after:
            self.su.try_ready()                    # puts it live and restarts the hub, unless something is busy
        return run

    def summary_line(self, run: dict, apply_after: bool) -> str:
        n_app = len(run["applied"]) + len(run.get("ready") or [])
        parts = [f"{n_app} applied" if n_app != 1 else "1 applied",
                 f"{len(run['proposals'])} proposal{'s' if len(run['proposals']) != 1 else ''}"]
        if run["waiting"]:
            parts.append(f"{len(run['waiting'])} waiting for your OK")
        if run["needs_person"]:
            parts.append(f"{len(run['needs_person'])} needing a person")
        urgent = "URGENT: " + (((run.get("report") or {}).get("urgent_text")) or "see the report") \
            if run.get("urgent") else "nothing urgent"
        text = f"Upgrade check: {', '.join(parts)}, {urgent}."
        if run["new_repos"]:
            text += f" {len(run['new_repos'])} project(s) seen for the first time."
        if apply_after:
            text += " Home Cloud restarts for a moment to put the update live."
        if run["problems"] and not run.get("report"):
            text += f" Problem: {run['problems'][0][:200]}"
        return text

    def handle_code(self, work: Path, stamp: str, rep: dict, run: dict, source: str, owner_ok: bool) -> dict:
        """Guard + tests + ready/offer for the changes Claude made in the workspace."""
        chk = self.su.check(work)
        wc = chk["workspace_changes"]
        if not (chk["added"] or chk["changed"] or chk["removed"] or wc["added"] or wc["changed"] or wc["removed"]):
            for c in rep.get("candidates") or []:
                if c["class"] in ("hub-code", "syncthing-options"):
                    run["report_only"].append(f"{c['title']}: {c['plain'] or c['benefit']}"
                                              + (f" (needs: {c['needs_owner']})" if c.get("needs_owner") else ""))
            return {"state": "none"}
        impl = [c for c in rep.get("candidates") or [] if c.get("implemented")]
        title = "; ".join(c["title"] for c in impl)[:280] or "an improvement Claude made"
        keys = [c["id"] for c in impl] or [f"change-{chk['digest']}"]
        classes = {c["class"] for c in impl} or {"hub-code"}
        if chk["changed"] == ["hub/st.py"] and not chk["added"] and not chk["removed"]:
            classes = {"syncthing-options"}
        elif "syncthing-options" in classes and "hub/st.py" not in chk["changed"]:
            classes = (classes - {"syncthing-options"}) | {"hub-code"}
        tried = [k for k in keys if k in self.failed()]
        probs = list(chk["problems"])
        if not impl:
            probs.append("Claude changed files but did not say which improvement they are (no candidate is marked "
                         "implemented)")
        if not owner_ok and len(impl) > int(self.cfg("max_changes")):
            probs.append(f"Claude made {len(impl)} changes; at most {int(self.cfg('max_changes'))} may go live "
                         "automatically in one check")
        if tried:
            probs.append(f"{', '.join(tried)} was tried before and undone")
        if probs:
            run["needs_person"].append(f"{title} - not done automatically: " + "; ".join(probs[:4]))
            return {"state": "refused", "problems": probs}
        self.running["phase"] = "running the hub tests"
        tests = self.su.run_tests(work)
        run["tests"] = tests
        if not tests["ok"]:
            bad = next((s for s in tests["suites"] if not s["ok"]), {})
            run["problems"].append(f"{title} - not put live: the tests failed ({bad.get('pattern')}: "
                                   f"{bad.get('result')})")
            return {"state": "tests-failed"}
        chk2 = self.su.check(work)
        if chk2["digest"] != chk["digest"] or chk2["problems"]:
            run["problems"].append(f"{title} - not put live: the workspace changed while the tests ran")
            return {"state": "refused"}
        auto = set(self.cfg("auto_apply"))
        needs_ok = not owner_ok and not classes <= auto
        msg = "Home Cloud upgrade: " + title
        if impl:
            msg += "\n\n" + "\n".join(f"- {c['title']}: {c['plain'] or c['benefit']}" for c in impl)
        self.su.offer(work, stamp, title, source, msg, keys, chk["digest"], needs_ok,
                      self.cfg("ok_keep_h") if needs_ok else self.cfg("ready_keep_h"))
        if needs_ok:
            run["waiting"].append(f"{title} (all tests passed; automatic updates are off for "
                                  f"{', '.join(sorted(classes - auto))})")
            return {"state": "waiting"}
        return {"state": "ready", "title": title}

    def handle_third_party(self, rep: dict, run: dict) -> None:
        seen = self.seen()["repos"]
        low = {k.lower(): v for k, v in seen.items()}
        props = self.proposals()
        open_repos = {p["repo"].lower() for p in props.values() if p.get("state") == "open"}
        n = 0
        for c in rep.get("candidates") or []:
            if c["class"] != "third-party":
                continue
            if n >= int(self.cfg("proposals_per_run")):
                run["report_only"].append(f"Another idea, not proposed today: {c['title']} ({c['repo']})")
                continue
            e = low.get(c["repo"].lower()) or {}
            if e.get("declined") or c["repo"].lower() in open_repos:
                continue
            # review 2026-12-10: no chat question (it popped up on every PC and the app cannot answer it); the idea
            # stays in the report and Claude in the app lists and answers it (hubtool upgrades / upgrades do|no <id>)
            pid = f"p-{c['id']}-{_secrets.token_hex(2)}"
            props[pid] = {"id": pid, "msg_id": None, "repo": c["repo"], "title": c["title"],
                          "plain": c["plain"] or c["benefit"], "url": c.get("url") or f"https://github.com/{c['repo']}",
                          "risk": c["risk"], "stars": e.get("stars"), "created": self.clock(), "state": "open",
                          "candidate": c["id"]}
            open_repos.add(c["repo"].lower())
            run["proposals"].append(f"{c['title']} ({c['repo']}) - idea {pid}")
            n += 1
        _state.write_json_atomic(self.dir / "proposals.json", props)

    def proposals(self) -> dict:
        return self._read("proposals.json", {})

    def expire_proposals(self) -> list:
        """Put aside the ideas nobody answered within proposal_keep_days (and close an older version's chat question
        of one). Returns their ids."""
        keep = float(self.cfg("proposal_keep_days")) * 86400
        now = self.clock()
        props = self.proposals()
        gone = [pid for pid, p in props.items() if isinstance(p, dict) and p.get("state") == "open"
                and now - float(p.get("created") or 0) > keep]
        if not gone:
            return []
        chat = getattr(self.ctx, "chat", None)
        for pid in gone:
            props[pid]["state"] = "expired"
            props[pid]["answered_at"] = now
            if chat is not None and props[pid].get("msg_id"):
                try:
                    chat.resolve_question(props[pid]["msg_id"], "not answered in time; the idea was put aside")
                except Exception:
                    pass
        _state.write_json_atomic(self.dir / "proposals.json", props)
        return gone

    # -- the owner's answers --
    def subscribe(self) -> None:
        chat = getattr(self.ctx, "chat", None)
        if chat is None or self._subscribed:
            return
        chat.subscribe(self.on_chat)
        self._subscribed = True

    def on_chat(self, msg: dict) -> None:
        """Answers to chat questions an older version posted (this version posts none)."""
        if msg.get("kind") != "answer" or not msg.get("reply_to"):
            return
        qid, ans = msg["reply_to"], str(msg.get("text") or "").strip()
        yes = ans.lower() in ("do it", "yes")
        if self.su.answer_ready(qid, yes):
            if yes:
                self.ctx.spawn("selfupdate-ready", self.su.try_ready)
            return
        props = self.proposals()
        for pid, p in props.items():
            if p.get("msg_id") == qid and p.get("state") == "open":
                self._decide(pid, yes, resolve=False)
                return

    def _decide(self, pid: str, yes: bool, resolve: bool = True) -> bool:
        """The owner's answer to an open idea: Do it -> Claude builds it (run_proposal); No -> never proposed again."""
        with self._lock:
            props = self.proposals()
            p = props.get(pid)
            if not isinstance(p, dict) or p.get("state") != "open":
                return False
            p["state"] = "accepted" if yes else "declined"
            p["answered_at"] = self.clock()
            _state.write_json_atomic(self.dir / "proposals.json", props)
        chat = getattr(self.ctx, "chat", None)
        if resolve and chat is not None and p.get("msg_id"):
            try:
                chat.resolve_question(p["msg_id"], "answered in the app")
            except Exception:
                pass
        if yes:
            self.ctx.spawn("upgrade-proposal", self.run_proposal, pid)
        else:
            def upd(d):
                d = d if isinstance(d, dict) else {"repos": {}}
                e = d.setdefault("repos", {}).setdefault(p["repo"], {"first_seen": _today(self.clock())})
                e["declined"] = True
                return d
            _state.update_json(self.dir / "seen.json", upd, default={"repos": {}})
        return True

    def answer(self, which: str, choice: str) -> dict:
        """POST /api/upgrades/answer: which = an idea id (p-...) or "ready" (the tested update that waits for the
        owner's OK); choice = "do" or "no"."""
        which, choice = str(which or "").strip(), str(choice or "").strip().lower()
        if choice not in ("do", "no"):
            raise HttpError(400, "choice must be \"do\" or \"no\"")
        yes = choice == "do"
        if which == "ready":
            if not self.su.answer(yes):
                raise HttpError(404, "no tested update is waiting for your OK")
            if yes:
                self.ctx.spawn("selfupdate-ready", self.su.try_ready)
            self.log.info("the owner said %s to the waiting update", choice)
            return {"ok": True, "id": "ready", "choice": choice,
                    "text": "It goes live at the next quiet moment (Home Cloud restarts for a moment)." if yes
                    else "The update was put aside."}
        if not re.fullmatch(r"p-[a-z0-9-]{1,80}", which):
            raise HttpError(400, "id must be \"ready\" or an idea id like p-...")
        if not self._decide(which, yes):
            raise HttpError(404, "no open idea with that id")
        self.log.info("the owner said %s to the idea %s", choice, which)
        return {"ok": True, "id": which, "choice": choice,
                "text": "Claude builds it now; it goes live only if every test passes." if yes
                else "The idea was put aside and is not proposed again."}

    def needs_you(self) -> list:
        """Cards for the owner's home screen (views.needs -> the app): only a tested update that waits for the owner's
        OK (auto_apply narrowed in hub.json). Ideas from other projects are not cards: they are optional."""
        rec = self.su.waiting_for_ok()
        if not rec:
            return []
        return [{"key": "upgrade-ready", "kind": "upgrade", "level": "amber", "link": None,
                 "title": "A tested Home Cloud update waits for your OK",
                 "text": (f"{rec.get('title') or 'An improvement'}. Every test passed. Home Cloud restarts for a "
                          "moment when it goes live and goes back to the previous version by itself if anything is "
                          "wrong."),
                 "actions": [{"label": "Put it live", "url": "/api/upgrades/answer",
                              "body": {"id": "ready", "choice": "do"}, "style": "primary",
                              "confirm": "Put this update live now? Home Cloud restarts for a moment."},
                             {"label": "No", "url": "/api/upgrades/answer", "body": {"id": "ready", "choice": "no"},
                              "style": "", "confirm": "Put this update aside?"}]}]

    def run_proposal(self, pid: str) -> dict:
        props = self.proposals()
        p = props.get(pid)
        if not p:
            return {"ok": False, "why": "no such proposal"}
        for _ in range(240):                                    # wait (up to 2 h) for a running check to end
            with self._lock:
                if self.running is None:
                    rid = time.strftime("u-%Y%m%d-%H%M%S-", time.localtime(self.clock())) + _secrets.token_hex(2)
                    self.running = {"id": rid, "kind": "proposal", "since": self.clock(), "phase": "preparing"}
                    self._stop_reason = ""
                    break
            if self.ctx.sleep(30):
                return {"ok": False, "why": "the hub is stopping"}
        else:
            self.chat("info", f"\"{p['title']}\" could not start because another check kept running; ask Claude in "
                              "the app to try this idea again later.")
            return {"ok": False, "why": "busy"}
        run = {"id": rid, "kind": f"proposal {p['repo']}", "started": self.clock(), "date": _today(self.clock()),
               "applied": [], "ready": [], "waiting": [], "proposals": [], "needs_person": [], "report_only": [],
               "problems": [], "new_repos": [], "urgent": False}
        apply_after = False
        try:
            self.chat("working", f"Claude is building \"{p['title']}\" into Home Cloud. It goes live only if every "
                                 "test passes.")
            stamp = self.su.new_stamp()
            work = self.su.prepare_workspace(stamp)
            run["stamp"] = stamp
            self.running["phase"] = "asking Claude"
            prompt = self.render_prompt("proposal", self.inventory(), work, work, run["date"], proposal=p)
            res = self.run_claude(prompt, work, rid, f"Home Cloud: {p['title'][:60]}")
            run["claude"] = {k: res.get(k) for k in ("ok", "error", "turns", "seconds", "cost_usd", "session_id")}
            rep, rprob = self.parse_report(work, res)
            run["report"] = rep
            run["problems"] += rprob[:10]
            if not res.get("ok"):
                run["problems"].append(f"Claude did not finish: {res.get('error') or 'unknown error'}")
            else:
                rep = rep or {"candidates": []}
                for c in rep["candidates"]:
                    c["class"] = "hub-code" if c["class"] == "third-party" else c["class"]
                code = self.handle_code(work, stamp, rep, run, source=f"proposal {p['repo']}", owner_ok=True)
                apply_after = code.get("state") == "ready"
                if apply_after:
                    run["ready"].append(f"{code.get('title')} (every test passed)")
                if code.get("state") == "none":
                    why = next((c.get("needs_owner") for c in rep["candidates"] if c.get("needs_owner")), "")
                    run["needs_person"].append(f"{p['title']}: Claude did not change anything"
                                               + (f" ({why})" if why else ""))
        except Exception as e:
            self.log.exception("proposal run %s failed", rid)
            run["problems"].append(f"stopped with an error: {type(e).__name__}: {e}")
        finally:
            run["finished"] = self.clock()
            props = self.proposals()
            if pid in props:
                props[pid]["state"] = "done" if apply_after else "not-done"
                _state.write_json_atomic(self.dir / "proposals.json", props)
            if apply_after:
                line = f"\"{p['title']}\": every test passed; Home Cloud restarts for a moment to put it live."
            else:
                why = (run["needs_person"] + run["problems"] + ["nothing was changed"])[0]
                line = f"\"{p['title']}\" was not put live: {why[:300]}"
            run["summary_line"] = line
            try:
                self.write_report(run)
            except Exception:
                self.log.exception("could not write the upgrade report")
            self.chat("info", line)
            with self._lock:
                self.running = None
        if apply_after:
            self.su.try_ready()
        return run

    # -- status / routes --
    def status(self) -> dict:
        s = self.status_file()
        nr = self.next_run()
        props = [p for p in self.proposals().values() if p.get("state") == "open"]
        reports = sorted((p.stem for p in self.reports.glob("*.md")), reverse=True)[:30] if self.reports.is_dir() \
            else []
        return {"enabled": self.cfg("enabled"), "time": self.cfg("time"), "auto_apply": self.cfg("auto_apply"),
                "running": dict(self.running) if self.running else None, "last_run": s.get("last_run"),
                "next_run": nr, "proposals": props, "reports": reports, "selfupdate": self.su.status(),
                "seen_count": len(self.seen()["repos"]),
                "waiting_for_ok": {k: w.get(k) for k in ("title", "source", "created", "expires")}
                if (w := self.su.waiting_for_ok()) else None}

    def register(self, web) -> None:
        @web.route("GET", "/api/upgrades")
        def get_status(req):
            return 200, self.status()

        @web.route("POST", "/api/upgrades/check", max_body=4096)
        def post_check(req):
            started, why = self.check_now("owner")
            return 200, {"ok": True, "started": started, "why": why}

        @web.route("POST", "/api/upgrades/stop", max_body=4096)
        def post_stop(req):
            return 200, {"ok": True, "stopped": self.stop_run()}

        @web.route("GET", "/api/upgrades/report")
        def get_report(req):
            date = str(req["query"].get("date") or "")
            if date and not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
                raise HttpError(400, "date must be YYYY-MM-DD")
            if not date:
                names = sorted((p.stem for p in self.reports.glob("*.md")), reverse=True) if self.reports.is_dir() \
                    else []
                if not names:
                    raise HttpError(404, "no upgrade report yet")
                date = names[0]
            md = self.reports / f"{date}.md"
            if not md.is_file():
                raise HttpError(404, f"no upgrade report for {date}")
            js = _state.read_json(self.reports / f"{date}.json", default={}) or {}
            return 200, {"date": date, "markdown": md.read_text(encoding="utf-8"),
                         "runs": [{k: r.get(k) for k in ("id", "kind", "started", "finished", "summary_line",
                                                          "applied", "ready", "waiting", "proposals", "needs_person",
                                                          "report_only", "problems", "new_repos")}
                                  for r in js.get("runs") or []]}

        @web.route("POST", "/api/upgrades/answer", max_body=4096)
        def post_answer(req):
            body = json_body(req)
            if not isinstance(body, dict):
                raise HttpError(400, "send {\"id\": ..., \"choice\": \"do\" or \"no\"}")
            return 200, self.answer(body.get("id"), body.get("choice"))

        @web.route("GET", "/api/upgrades/seen")
        def get_seen(req):
            d = self.seen()
            last = str((self.status_file().get("last_run") or {}).get("id") or "")
            return 200, {"repos": [{"full_name": k, **{x: v.get(x) for x in ("url", "first_seen", "last_checked",
                                                                              "stars", "topic", "why", "declined")},
                                    "new": bool(last) and v.get("first_run") == last}
                                   for k, v in sorted(d["repos"].items()) if isinstance(v, dict)],
                         "updated": d.get("updated"), "last_run": last}


def cli_upgrades(argv: list, ctx) -> int:
    up = Upgrades(ctx)
    sub = argv[1] if len(argv) > 1 else "status"
    if sub == "status":
        print(json.dumps(up.status(), indent=1, default=str))
        return 0
    if sub == "seen":
        for k, v in sorted(up.seen()["repos"].items()):
            print(f"{k}  first seen {v.get('first_seen')}  stars {v.get('stars')}")
        return 0
    if sub == "report":
        d = argv[2] if len(argv) > 2 else ""
        names = sorted((p.stem for p in up.reports.glob("*.md")), reverse=True) if up.reports.is_dir() else []
        d = d or (names[0] if names else "")
        p = up.reports / f"{d}.md"
        if not d or not p.is_file():
            print("no report")
            return 1
        print(p.read_text(encoding="utf-8"))
        return 0
    print("usage: hub.py upgrades status|seen|report [YYYY-MM-DD]")
    return 2


def _cli_selfupdate(argv: list, ctx) -> int:
    from .selfupdate import cli
    return cli(argv, ctx)


CLI = {"upgrades": cli_upgrades, "selfupdate": _cli_selfupdate}


def start(ctx):
    up = Upgrades(ctx)
    ctx.upgrades = up
    ctx.selfupdate = up.su
    if getattr(ctx, "web", None) is not None:
        up.register(ctx.web)
    up.subscribe()
    ctx.spawn("selfupdate-finish", up.su.finish)            # a self-update that just became healthy or rolled back
    tick = float(up.cfg("tick_s"))
    ctx.every("upgrades", tick, up.tick, first_delay_s=min(20.0, tick))
    return up


def stop(ctx):
    up = getattr(ctx, "upgrades", None)
    if up is not None:
        up.stop_run("the hub is stopping")
