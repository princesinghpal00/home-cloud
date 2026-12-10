"""Fake `claude -p` for the U11 tests: records what it got and answers like claude --output-format json."""
import json
import os
import sys

prompt = sys.stdin.buffer.read().decode("utf-8", "replace")
cwd = os.getcwd()
with open(os.path.join(cwd, "last-prompt.txt"), "w", encoding="utf-8") as f:
    f.write(prompt)
info = {"argv": sys.argv[1:], "cwd": cwd,
        "run_id": os.environ.get("HOMECLOUD_RUN_ID"), "issue": os.environ.get("HOMECLOUD_ISSUE"),
        "hub_port": os.environ.get("HOMECLOUD_HUB_PORT"),
        "path0": os.environ.get("PATH", "").split(os.pathsep)[0],
        "session_vars": sorted(k for k in os.environ if k.upper().startswith("CLAUDE") and k.upper() != "CLAUDE_CONFIG_DIR")}
with open(os.path.join(cwd, "last-run.json"), "w", encoding="utf-8") as f:
    json.dump(info, f)
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "num_turns": 3,
                  "result": "Checked everything: home-pc is fine again.", "total_cost_usd": 0.0012,
                  "permission_denials": []}))
