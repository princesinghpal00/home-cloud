"""T5 stand-in for app/supervisor.py (Reverse Trading / Hankotrade test copies only).

    python t5_runner.py <app folder> <data folder>

Runs `python server.py --no-browser` in the app folder and keeps it running the way the real supervisor does:
exit code 3 (the server restarts itself into new code) -> started again at once; 0 (asked to stop) or 4 (replaced /
port taken) -> the runner ends; anything else -> counted in <data>/supervisor.json "restarts" (the number the
deployer's crash-loop watch reads) and started again after 3, 6, 9 ... s.

Why not the real supervisor: it re-launches itself DETACHED (outside the test's process tree) when it thinks it is
gone, and in a copy without an account it may end a server whose price job is idle. This runner never detaches, so
stopping the test (taskkill /T on this process) stops everything it started. The environment comes from the caller
(RT_DATA_DIR, RT_PORT, HUB_STAGING, LOCALAPPDATA/APPDATA/TEMP/TMP inside the unit folder, no RT_SUPERVISOR_PID).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path


def _state(path: Path) -> dict:
    try:
        s = json.loads(path.read_text(encoding="utf-8"))
        return s if isinstance(s, dict) else {}
    except (OSError, ValueError):
        return {}


def main(argv: list) -> int:
    app, data = Path(argv[1]), Path(argv[2])
    data.mkdir(parents=True, exist_ok=True)
    state = data / "supervisor.json"
    log = data / "t5-runner.log"
    s = _state(state)
    s.update(pid=os.getpid(), started=time.time(), runner="t5")
    state.write_text(json.dumps(s), encoding="utf-8")
    fails = 0
    while True:
        began = time.time()
        with open(log, "a", encoding="utf-8", errors="replace") as out:
            out.write(f"\n=== t5 runner: starting server.py {time.strftime('%Y-%m-%d %H:%M:%S')} ===\n")
            out.flush()
            code = subprocess.call([sys.executable, "server.py", "--no-browser"], cwd=str(app), stdin=subprocess.DEVNULL,
                                   stdout=out, stderr=out, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if code == 3:
            fails = 0
            continue
        if code in (0, 4):
            return 0
        s = _state(state)
        s.update(restarts=int(s.get("restarts") or 0) + 1, last_stop={"at": time.time(), "code": code})
        state.write_text(json.dumps(s), encoding="utf-8")
        fails = fails + 1 if time.time() - began < 30 else 1
        time.sleep(min(30, 3 * fails))


if __name__ == "__main__":
    sys.exit(main(sys.argv))
