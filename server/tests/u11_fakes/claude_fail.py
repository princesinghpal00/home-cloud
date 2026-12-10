"""Fake `claude -p` that fails the way the real one does when the usage limit is reached (exit 1, is_error)."""
import json
import sys

sys.stdin.buffer.read()
sys.stderr.write("api error\n")
print(json.dumps({"type": "result", "subtype": "success", "is_error": True, "num_turns": 1,
                  "api_error": "usage_limit_reached", "result": "You've hit your 5-hour limit"}))
sys.exit(1)
