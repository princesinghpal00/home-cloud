"""A fake `claude -p --output-format stream-json --verbose --include-partial-messages` for the U16 tests.

It writes the same event shapes the real Claude Code 2.1.334 wrote in the one real smoke call (system/init,
system/status, stream_event message_start / content_block_start / content_block_delta text_delta /
content_block_stop / message_delta / message_stop with api_message_id, assistant, rate_limit_event, result), plus
tool_use / tool_result / thinking blocks in the documented shapes.

Environment:
  U16_FAKE_DIR   folder for sessions\\<id>.json (what --session-id / --resume check) and calls.jsonl (one line per
                 call: argv, cwd, prompt, pid, env markers)
What it does depends on words in the prompt (the last line wins for the answer text):
  (default)      answers "You said: <last line>. This is message <n> of our conversation."
  TOOL           uses the Read tool on a file (tool_use + tool_result), then answers
  ASK            ends the answer with a question
  THINK          a thinking block first
  HELPER         a helper's (subagent's) events, which must not show
  SECRET         the answer contains an OANDA-style token and an sk- key
  GARBAGE        writes lines that are not JSON in between
  LONGTEXT       a long answer in many small deltas
  SLOW <n>       waits n seconds (after the init event) before answering
  HANG           starts a grandchild that sleeps, records both pids in hang-pids.txt (cwd), never ends
  LIMIT          the usage-limit failure: result is_error, exit 1
  CRASH          writes to stderr and exits 3 without a result
  NOINIT_FAIL    exits 1 at once with "Error: something broke" on stderr
"""
import json
import os
import subprocess
import sys
import time
import uuid

argv = sys.argv[1:]


def opt(name, default=None):
    if name in argv:
        i = argv.index(name)
        if i + 1 < len(argv):
            return argv[i + 1]
    return default


def out(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


base = os.environ.get("U16_FAKE_DIR") or os.getcwd()
sess_dir = os.path.join(base, "sessions")
os.makedirs(sess_dir, exist_ok=True)
prompt = sys.stdin.buffer.read().decode("utf-8", "replace")
resume = opt("--resume")
sid = resume or opt("--session-id") or str(uuid.uuid4())
model = opt("--model", "opus")
sfile = os.path.join(sess_dir, sid + ".json")

with open(os.path.join(base, "calls.jsonl"), "a", encoding="utf-8") as f:
    f.write(json.dumps({"argv": argv, "cwd": os.getcwd(), "prompt": prompt, "pid": os.getpid(), "at": time.time(),
                        "env_claudecode": os.environ.get("CLAUDECODE"),
                        "env_port": os.environ.get("HOMECLOUD_HUB_PORT"),
                        "env_session": os.environ.get("HOMECLOUD_ASSISTANT_SESSION")}) + "\n")

if "NOINIT_FAIL" in prompt:
    sys.stderr.write("Error: something broke\n")
    sys.exit(1)
if resume:
    if not os.path.isfile(sfile):
        sys.stderr.write(f"No conversation found with session ID: {sid}\n")
        sys.exit(1)
    with open(sfile, encoding="utf-8") as f:
        history = json.load(f)
else:
    if os.path.isfile(sfile):
        sys.stderr.write(f"Error: Session ID {sid} is already in use.\n")
        sys.exit(1)
    history = []
history.append(prompt)
with open(sfile, "w", encoding="utf-8") as f:
    json.dump(history, f)

out({"type": "system", "subtype": "init", "cwd": os.getcwd(), "session_id": sid, "tools": ["Read", "Grep"],
     "mcp_servers": [], "model": "claude-" + model + "-fake", "permissionMode": opt("--permission-mode", "default"),
     "apiKeySource": "none", "claude_code_version": "2.1.334", "uuid": str(uuid.uuid4()),
     "additional_directories": [argv[i + 1] for i, a in enumerate(argv) if a == "--add-dir" and i + 1 < len(argv)]})
out({"type": "system", "subtype": "status", "status": "requesting", "session_id": sid, "uuid": str(uuid.uuid4())})

if "HANG" in prompt:
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"], creationflags=0x08000000)
    with open(os.path.join(os.getcwd(), "hang-pids.txt"), "w", encoding="utf-8") as f:
        f.write(f"{os.getpid()} {child.pid}\n")
    time.sleep(300)
    sys.exit(0)

if "CRASH" in prompt:
    sys.stderr.write("Traceback: the fake crashed\nRuntimeError: fake crash\n")
    sys.exit(3)

words = prompt.split()
if "SLOW" in words:
    try:
        time.sleep(float(words[words.index("SLOW") + 1]))
    except (IndexError, ValueError):
        time.sleep(2)

n_msg = [0]


def message(blocks, stop_reason="end_turn", parent=None):
    """One API message: stream events for text (deltas) and thinking, then the assistant event(s)."""
    n_msg[0] += 1
    mid = f"msg_fake{n_msg[0]:04d}{uuid.uuid4().hex[:8]}"
    common = {"session_id": sid, "parent_tool_use_id": parent, "uuid": str(uuid.uuid4()), "api_message_id": mid}
    out(dict(common, type="stream_event", event={"type": "message_start", "message": {
        "model": "claude-fake", "id": mid, "type": "message", "role": "assistant", "content": [],
        "usage": {"input_tokens": 5, "output_tokens": 1}}}))
    for i, b in enumerate(blocks):
        if b["type"] == "text":
            out(dict(common, type="stream_event", event={"type": "content_block_start", "index": i,
                                                          "content_block": {"type": "text", "text": ""}}))
            text = b["text"]
            step = b.get("step", 7)
            for k in range(0, len(text), step):
                out(dict(common, type="stream_event", event={"type": "content_block_delta", "index": i,
                                                              "delta": {"type": "text_delta",
                                                                        "text": text[k:k + step]}}))
                if "GARBAGE" in prompt and k == 0:
                    sys.stdout.write("this line is not json\n")
                    sys.stdout.flush()
        elif b["type"] == "thinking":
            out(dict(common, type="stream_event", event={"type": "content_block_start", "index": i,
                                                          "content_block": {"type": "thinking", "thinking": ""}}))
            out(dict(common, type="stream_event", event={"type": "content_block_delta", "index": i,
                                                          "delta": {"type": "thinking_delta",
                                                                    "thinking": b["thinking"]}}))
        elif b["type"] == "tool_use":
            out(dict(common, type="stream_event", event={"type": "content_block_start", "index": i,
                                                          "content_block": {"type": "tool_use", "id": b["id"],
                                                                            "name": b["name"], "input": {}}}))
            out(dict(common, type="stream_event", event={"type": "content_block_delta", "index": i,
                                                          "delta": {"type": "input_json_delta",
                                                                    "partial_json": json.dumps(b["input"])}}))
        # the CLI writes the assistant event for a block before its content_block_stop
        out({"type": "assistant", "message": {"model": "claude-fake", "id": mid, "type": "message",
                                              "role": "assistant", "content": [b], "stop_reason": None,
                                              "usage": {"input_tokens": 5, "output_tokens": 3}},
             "parent_tool_use_id": parent, "session_id": sid, "uuid": str(uuid.uuid4())})
        out(dict(common, type="stream_event", event={"type": "content_block_stop", "index": i}))
    out(dict(common, type="stream_event", event={"type": "message_delta", "delta": {"stop_reason": stop_reason},
                                                  "usage": {"output_tokens": 9}}))
    out(dict(common, type="stream_event", event={"type": "message_stop"}))


turns = 1
if "THINK" in prompt:
    message([{"type": "thinking", "thinking": "Let me think about this.", "signature": "x"}], "end_turn")
if "TOOL" in prompt or "HELPER" in prompt:
    tid = "toolu_fake" + uuid.uuid4().hex[:10]
    name = "Task" if "HELPER" in prompt else "Read"
    inp = ({"description": "look around", "prompt": "check", "subagent_type": "general-purpose"} if name == "Task"
           else {"file_path": r"C:\Users\princ\Cloud\files\notes.md"})
    message([{"type": "text", "text": "Let me look."},
             {"type": "tool_use", "id": tid, "name": name, "input": inp}], "tool_use")
    if "HELPER" in prompt:
        message([{"type": "text", "text": "HELPER TEXT MUST NOT SHOW"}], "end_turn", parent=tid)
    out({"type": "user", "message": {"role": "user", "content": [
        {"tool_use_id": tid, "type": "tool_result",
         "content": "line one of the file\nline two\nline three\nline four\nline five\nline six\nline seven"}]},
        "parent_tool_use_id": None, "session_id": sid, "uuid": str(uuid.uuid4()),
        "tool_use_result": {"type": "text"}})
    turns = 2

if "LIMIT" in prompt:
    out({"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": int(time.time()) + 3600,
                                                         "rateLimitType": "five_hour"},
         "uuid": str(uuid.uuid4()), "session_id": sid})
    out({"type": "result", "subtype": "success", "is_error": True, "duration_ms": 120, "num_turns": 1,
         "result": "Claude AI usage limit reached|1765100000", "session_id": sid, "total_cost_usd": 0,
         "usage": {"input_tokens": 0, "output_tokens": 0}, "permission_denials": []})
    sys.exit(1)

last = [ln for ln in prompt.strip().splitlines() if ln.strip()][-1] if prompt.strip() else ""
answer = f"You said: {last}. This is message {len(history)} of our conversation."
if "SECRET" in prompt:
    answer += (" The token is 0123456789abcdef0123456789abcdef-0123456789abcdef0123456789abcdef and the key is "
               "sk-ant-api03-AAAAAAAAAAAAAAAAAAAAAAAAAAAA.")
if "LONGTEXT" in prompt:
    answer += " " + " ".join(f"word{i}" for i in range(400))
if "ASK" in prompt:
    answer += " Shall I restart Reverse Trading now?"
message([{"type": "text", "text": answer, "step": 3 if "LONGTEXT" in prompt else 7}])
out({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "rateLimitType": "five_hour"},
     "uuid": str(uuid.uuid4()), "session_id": sid})
out({"type": "result", "subtype": "success", "is_error": False, "duration_ms": 2345, "duration_api_ms": 2000,
     "num_turns": turns, "result": answer, "stop_reason": "end_turn", "session_id": sid, "total_cost_usd": 0.0123,
     "usage": {"input_tokens": 120, "cache_read_input_tokens": 600, "cache_creation_input_tokens": 50,
               "output_tokens": 42, "service_tier": "standard"},
     "permission_denials": [], "terminal_reason": "completed", "uuid": str(uuid.uuid4())})
sys.exit(0)
