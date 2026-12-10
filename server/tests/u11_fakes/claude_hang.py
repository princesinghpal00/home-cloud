"""Fake `claude -p` that hangs: starts a grandchild that sleeps, records both pids, never reads stdin, never ends.
The doctor's timeout must kill the whole tree."""
import os
import subprocess
import sys
import time

cwd = os.getcwd()
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"], creationflags=0x08000000)
with open(os.path.join(cwd, "hang-pids.txt"), "w", encoding="utf-8") as f:
    f.write(f"{os.getpid()} {child.pid}\n")
time.sleep(300)
