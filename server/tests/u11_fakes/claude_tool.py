"""Fake `claude -p` that works like the real doctor: it uses `python hubtool.py ...` (the doctor\\hubtool.py shim in
its cwd) to talk to the hub. First run: say + ask. Follow-up run (the prompt carries the owner's answer): resolve."""
import json
import os
import subprocess
import sys

prompt = sys.stdin.buffer.read().decode("utf-8", "replace")
cwd = os.getcwd()
with open(os.path.join(cwd, "last-prompt.txt"), "w", encoding="utf-8") as f:
    f.write(prompt)


def tool(*args):
    p = subprocess.run(["python", "hubtool.py", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                       timeout=60)
    with open(os.path.join(cwd, "tool-calls.txt"), "a", encoding="utf-8") as f:
        f.write(json.dumps({"args": list(args), "rc": p.returncode, "out": p.stdout.strip()}) + "\n")
    return p.returncode, p.stdout


tool("ping")
tool("status")
if "The owner's answer:" in prompt:
    tool("resolve", "Restarted sync on home-pc; it is syncing again.")
else:
    tool("say", "Looked at home-pc; its sync was stuck.")
    tool("ask", "Restart sync on home-pc now?", "--choice", "Yes", "--choice", "No")
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "num_turns": 5,
                  "result": "done (this text must not be posted: the run posted itself)", "total_cost_usd": 0.002}))
