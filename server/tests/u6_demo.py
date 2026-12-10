"""U6 demo: a test hub with fake data on 127.0.0.1:18981 for looking at the dashboard in a browser.

    (staging env: HUB_STAGING=1, LOCALAPPDATA/APPDATA/TEMP/TMP inside the unit folder)
    python tests\\u6_demo.py [--port 18981] [--minutes 30]

Everything is fake: FakeST, the H5 fakes (agents, chat, doctor, compress) and the H8/U7 routes. A background thread
moves the numbers so the progress bars animate: home-pc uploads through its agent (H11 agent view), laptop is shown
from the server's view, work-pc is offline. Stop it with Ctrl+C, after --minutes, or POST /api/test/stop.
The test discovery (pattern u6_*.py) imports this file too; it defines no tests and does nothing on import.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import u6_support as S  # noqa: E402
from hub.testkit import FakeST, TestHub  # noqa: E402
from hub.views import plural  # noqa: E402

MB = 1024 * 1024


def seed(ctx, fakes, st) -> None:
    S.cluster(st, ctx)
    st.db["files"]["globalBytes"] = 2_400_000_000          # a realistic 2.4 GB Files folder
    for dev in (S.HOME_PC, S.LAPTOP, S.WORK_PC):
        if ("files", dev) in st.completions:
            st.completions[("files", dev)]["globalBytes"] = 2_400_000_000
    p = ctx.paths
    docs = p.files_ws / "Documents"
    docs.mkdir(parents=True, exist_ok=True)
    (docs / "Shopping list.txt").write_bytes(b"milk\nbread\ncoffee\n")
    (docs / "Bericht € 2026.txt").write_bytes("Umsatz: 1.234 €\n".encode("utf-8"))
    (docs / "notes.sync-conflict-20261209-101010-HOMEPC2.txt").write_bytes(b"conflict copy\n")
    (p.files_ws / "Photos").mkdir(exist_ok=True)
    (p.files_ws / "big-video.mp4").write_bytes(b"\x00" * 2048)
    (p.apps_ws / "notes-app").mkdir(parents=True, exist_ok=True)
    (p.apps_ws / "notes-app" / "main.py").write_bytes(b"print('notes')\n")
    p.apps_state.mkdir(parents=True, exist_ok=True)
    (p.apps_state / "notes-app.json").write_text(json.dumps(
        {"id": "notes-app", "name": "Notes App", "kind": "new", "port": 18987, "mode": "auto", "state": "live",
         "reason": "", "release": "20261209-1410-ab12cd34"}), encoding="utf-8")
    (p.apps_state / "photo-sorter.json").write_text(json.dumps(
        {"id": "photo-sorter", "name": "Photo Sorter", "kind": "new", "port": 18988, "mode": "ask",
         "state": "needs_choice", "reason": ""}), encoding="utf-8")
    deploys = p.deploys_jsonl
    deploys.parent.mkdir(parents=True, exist_ok=True)
    deploys.write_text(json.dumps({"at": int(time.time()) - 3600, "app": "notes-app", "result": "ok",
                                   "trigger": "auto", "changed": ["main.py"],
                                   "steps": [{"name": "tests", "ok": True, "s": 3.2}]}) + "\n", encoding="utf-8")
    st.pending[S.UNKNOWN] = {"name": "DESKTOP-XYZ", "address": "100.64.0.99:22000", "time": "2026-12-10T09:00:00Z"}
    ctx.alarms.raise_("disk-low-demo", "amber", "Demo warning: the backup disk is 91% full")
    chat = fakes["chat"]
    chat.post("hub", "info", "home-pc was offline 3 h; caught up at 14:02")
    chat.post("claude", "info", "I looked at the slow upload from home-pc: it is a 40 MB video, nothing is wrong.")
    chat.post("hub", "question", "Photo Sorter: which copy is newer, the one on your PC or the one on the server?",
              ["PC copy", "Server copy"])


def animate(ctx, fakes, st, stop: threading.Event) -> None:
    """home-pc uploads a 40 MB batch at ~1.5 MB/s (agent view); asus receives a 24 MB batch for 'files' (server view
    for laptop); laptop downloads 8 MB. Each batch restarts 15 s after it finished."""
    agents = fakes["agents"]
    up_total, up_left = 40 * MB, 40 * MB
    asus_left = 24 * MB
    lap_left = 8 * MB
    pause_until = 0.0
    while not stop.wait(1.0):
        now = time.time()
        if now < pause_until:
            continue
        up_left = max(0, up_left - int(1.5 * MB))
        asus_left = max(0, asus_left - int(0.9 * MB))
        lap_left = max(0, lap_left - int(0.25 * MB))
        items = (up_left + 10 * MB - 1) // (10 * MB)
        prog = {"upload_items": items, "upload_bytes": up_left,
                "upload_pct": min(99.9, round(100 * (1 - up_left / 2_400_000_000), 1)) if up_left else 100.0,
                "upload_rate_bps": int(1.5 * MB) if up_left else 0, "upload_eta_s": int(up_left / (1.5 * MB)) if up_left
                else None,
                "download_items": 0, "download_bytes": 0, "download_pct": 100.0, "download_rate_bps": 0,
                "download_eta_s": None}
        folders = [{"id": "files", "state": "syncing" if up_left else "idle", "server_completion": prog["upload_pct"],
                    "need_files": 0, "need_bytes": 0,
                    "upload": {"need_items": items, "need_bytes": up_left, "need_deletes": 0,
                               "pct": prog["upload_pct"]},
                    "download": {"need_items": 0, "need_bytes": 0, "pct": 100.0}}]
        agents.set(S.HOME_PC, S.agent_report("home-pc", "syncing" if up_left else "idle",
                                             f"Uploading {plural(items, 'file')}" if up_left else "All synced", prog,
                                             folders),
                   age_s=1)
        st.db["files"].update(needBytes=asus_left, needFiles=(asus_left + 8 * MB - 1) // (8 * MB),
                              state="syncing" if asus_left else "idle")
        st.completions[("files", S.LAPTOP)] = S.completion(round(100 * (1 - lap_left / 2_400_000_000), 1)
                                                           if lap_left else 100.0, lap_left,
                                                           (lap_left + 2 * MB - 1) // (2 * MB), 2_400_000_000)
        if not up_left and not asus_left and not lap_left:
            pause_until = now + 15
            up_left, asus_left, lap_left = up_total, 24 * MB, 8 * MB


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=18981)
    ap.add_argument("--minutes", type=float, default=30)
    a = ap.parse_args(argv)
    if a.port not in S.U6_PORTS:
        print("use a U6 test port (18980-18989)")
        return 2
    S.quiet_logging()
    home = S.fresh_dir("demo")
    st = FakeST(my_id=S.ASUS)
    hub = TestHub(home, a.port, st=st, modules=["u6_support", "hub.views", "hub.files"])
    ctx = hub.ctx
    hub.start()
    fakes = ctx.u6
    seed(ctx, fakes, st)
    stop = threading.Event()
    threading.Thread(target=animate, args=(ctx, fakes, st, stop), daemon=True).start()
    (S.tmp_base() / "demo.pid").write_text(str(os.getpid()), encoding="utf-8")
    print(f"Home Cloud demo on {hub.url}/ (pid {os.getpid()}, home {home})", flush=True)
    end = time.time() + a.minutes * 60
    try:
        while time.time() < end and not ctx.stopping.wait(0.5):
            pass
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        hub.stop()
        S.remove_dir(home)
        print("demo stopped", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
