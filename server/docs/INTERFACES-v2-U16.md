# Home Cloud v2 - U16 interfaces: Claude in the application

Spec v2 H16 (all), H19 (the note vaults in the assistant's CLAUDE.md), H15.4 (the SERVER-APPS.md text). Everything
here was built and tested in `C:\Users\princ\ServerBuild\v2\U16\` only.

## 1. Why (the owner's question, in plain words)
The owner: "when i include claude in an application, the claude acts [badly]. when i talk to you, you fully
understand". The apps' Claude was the same model, but it was run as `claude -p --tools ""`: it could not open a file,
it saw only the last 12 messages cut to 1,500 characters and a chart cut to 90,000 characters, it started from nothing
on every message, and it had to answer at once in a strict format. Claude Code in a terminal reads files, checks,
plans and keeps the whole conversation. U16 runs every app-embedded Claude the Claude Code way: with tools, a working
folder with a `CLAUDE.md`, context as files it can open, one session per conversation (`--resume`), effort high, and
the answer taken from the last `result` message.

## 2. Module `hub.assistant` (new: `hub\assistant.py`)
Module contract (`docs\INTERFACES.md`): `init(ctx)` writes the working folder (section 5); `start(ctx)` creates
`ctx.assistant`, writes the CLAUDE.md again and registers the routes; `stop(ctx)` ends running turns (their process
trees are killed; queued turns stay in `queue.json`). CLI: `python hub.py assistant status|claude-md`.
Integration: add `"hub.assistant"` at the end of `MODULE_ORDER` in `hub\__init__.py` (after `hub.pairing`; it reads
`ctx.chat` / `ctx.doctor` and `hub.pairing` only when it answers, and works without them).

### 2.1 `ctx.assistant` (class `Assistant`)
| Call | Returns |
|---|---|
| `send(session, text, attachments=(), app=None, title=None, origin="owner")` | `{"ok", "session", "turn", "queued", "state"}`; `session` None or "" starts a new conversation |
| `poll(session, after=0, wait_s=25)` | `{"ok", "session", "events", "more", "running", "queued", "state", "last_seq", "reset"}`; waits up to `min(wait_s, poll_max_s, 25)` for events with `seq > after` |
| `stop(session)` | `{"ok", "stopped", "dropped"}`; kills the running turn's whole process tree, drops the session's queued turns |
| `rename(session, title)` / `delete(session)` | `{"ok", "session", "title"}` / `{"ok", "deleted"}` (delete stops it first) |
| `sessions()` | `{"ok", "sessions": [...], "running", "queued", "max_running", "claude", "doctor": {"running", "issue", "questions"}, "attention": [...]}` |
| `notifications(now=None)` | `[{"id", "title", "text", "url", "session", "at"}]`: finished answers that end with a question (for the agents' pop-ups, 24 h) |
| `status()` | `{"ok", "enabled", "claude", "model", "effort", "permission_mode", "running", "queued", "max_running", ...}` |

Session row keys: `id`, `title`, `created`, `updated`, `turns`, `state` (`idle`, `queued`, `running`), `app`,
`cost_usd`, `last_status` (`done`, `stopped`, `timeout`, `error`, `interrupted`), `last_text`, `asks`, `origin`,
`renamed`, `queued` (position), `running`.

### 2.2 Routes
POSTs need `X-HUB: 1` and the Host `127.0.0.1:<hub port>` (as every hub POST). Errors are `HttpError` JSON.
| Method and path | Body or query | Errors |
|---|---|---|
| `POST /api/assistant/send` (256 KB) | `{"session", "text", "attachments": [cloud paths], "app", "title", "origin"}` | 400 empty text, bad attachment, unknown app; 404 unknown session; 409 switched off; 413 text over 32,000; 429 queue full |
| `GET /api/assistant/poll` | `?session=<id>&after=<seq>&wait=<s>` | 400, 404 |
| `POST /api/assistant/stop` | `{"session"}` | 400, 404 |
| `GET /api/assistant/sessions` | none | none |
| `POST /api/assistant/rename` | `{"session", "title"}` (at most 80 characters) | 400, 404 |
| `POST /api/assistant/delete` | `{"session"}` | 400, 404 |
| `GET /api/assistant/status` | none | none |

### 2.3 Events (`poll` -> `events`, each with `seq` and `at`)
| `type` | Fields |
|---|---|
| `user` | `turn`, `text`, `attachments`, `app`, `origin` |
| `turn_queued` | `turn`, `position`, `text` |
| `turn_start` | `turn`, `model`, `effort` |
| `status` | `turn`, `text` (`started` with `model`, `thinking`, a summarised conversation, a retry, a usage limit with `limit`) |
| `text` | `turn`, `text` (the answer as it is written; deltas joined per 600 characters or 0.3 s; secrets masked) |
| `tool` | `turn`, `id`, `name`, `summary` (one plain line, for example `Read C:\...\server.py`) |
| `tool_result` | `turn`, `id`, `ok`, `text` (at most 6 lines / 400 characters) |
| `result` | `turn`, `ok`, `text` (the final answer), `subtype`, `turns`, `cost_usd`, `duration_s`, `usage`, `denials` |
| `error` | `turn`, `text` (plain English) |
| `turn_end` | `turn`, `state` (`done`, `stopped`, `timeout`, `error`, `interrupted`), `seconds`, `asks` |

Helper (sub-agent) messages are not shown as the answer. The events of a session are kept as JSONL in
`state\assistant\<session>.jsonl`; the index in `state\assistant\sessions.json`, the queue in
`state\assistant\queue.json`. After a hub restart a turn that was running ends with `turn_end` `interrupted` and
queued turns run again.

### 2.4 Settings (`hub.json` -> `"assistant"`)
| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | `false`: `send` answers 409 |
| `claude` | `""` | path of `claude.exe` (or a `.py` fake for tests); `""` = PATH, then the winget install; a test instance gets none |
| `model` / `effort` | `opus` / `high` | `effort` one of low, medium, high, xhigh, max |
| `permission_mode` | `auto` | one of acceptEdits, auto, manual, default, dontAsk, plan (never bypassPermissions) |
| `permission_prompts` | `none` | nobody can answer a prompt in `-p`: what would ask is refused, nothing hangs |
| `strict_mcp` | `true` | `--strict-mcp-config` (no MCP servers from the CLI's own config) |
| `deny_secrets` | `true` | `--disallowedTools` rules for the secret files (section 3) |
| `add_dirs` | `null` | null = `[paths.cloud_root]` |
| `max_running` / `max_queued` / `max_queued_per_session` | `2` / `20` / `5` | |
| `turn_timeout_s` | `1800` | a turn is killed (whole tree) after 30 minutes |
| `poll_max_s` | `25` | the gateway gives up after 120 s; never more than 25 |
| `status_timeout_s` | `5` | the app's `GET /api/status` in the context block |
| `claude_md_refresh_s` | `60` | how often the CLAUDE.md is written again before a turn |

## 3. The claude command (one turn)
```
claude -p --input-format text --output-format stream-json --verbose --include-partial-messages
       --model opus --effort high --permission-mode auto --permission-prompts none
       (--session-id <uuid> | --resume <uuid>) --strict-mcp-config
       --disallowedTools Read(//**/<live apps>/*/data/**) ... Edit(...) ...
       --add-dir C:\Users\princ\Cloud
```
Working folder `ServerHub\assistant\`; the prompt goes in on stdin (UTF-8); the environment is cleaned of a
surrounding Claude Code session's variables (`CLAUDE*`, `AI_AGENT`; `CLAUDE_CONFIG_DIR` is kept) and gets
`HOMECLOUD_HUB_PORT` and `HOMECLOUD_ASSISTANT_SESSION`. Each process runs in a Windows Job object, so Stop, the time
limit and a hub stop end its whole tree. "already in use" on a new session retries with `--resume`; "No conversation
found" on `--resume` starts a new session with a summary of the last 12 messages.
Every flag was checked against `claude --help` of Claude Code 2.1.334 (`_tmp\argcheck\help.txt`); `--add-dir` and
`--disallowedTools` take lists, so `--add-dir` is last. The one real smoke call (haiku, no tools, tiny prompt, temp
folder) produced the stream in `tests\u16_fakes\real_smoke_stream.jsonl`; the parser is tested on it.

## 4. Context and attachments
- `app` (an app id the hub knows: `state\apps\<id>.json` or a legacy app) adds a `[Home Cloud context]` block: the
  app's name, live folder (never edit), workspace (edit here), its `CLAUDE.md`, its address, its `GET /api/status`
  (at most 4,000 characters; a test instance never reads the live ports), and for trading apps a real-money line.
- `attachments` are cloud paths: `files/<path>` or `apps/<path>` (or `{"folder", "path"}`), checked to stay inside
  the folder. Secret files and an app's `data` folder are refused (400). Claude is told to read them with Read.

## 5. The working folder and its CLAUDE.md
`init` / `start` / every `claude_md_refresh_s` write `ServerHub\assistant\CLAUDE.md` from
`templates\assistant-CLAUDE.md` (only when it changed) and a `hubtool.py` shim that runs `..\hubtool.py`.
Placeholders: `{{HOME}}`, `{{STATE}}`, `{{LOGS}}`, `{{PUBLIC_URL}}`, `{{HUB_PORT}}`, `{{CLOUD_ROOT}}`,
`{{FILES_WS}}`, `{{APPS_WS}}`, `{{RT_WS}}`, `{{LIVE_APPS}}`, `{{NEW_APPS_LIVE}}`, `{{LAUNCHER_APPS}}`, `{{PYTHON}}`,
`{{APPS}}` (a table of the apps: name, marked when it trades real money, id, live folder, workspace, address) and `{{VAULTS}}` (H19: every
top-level folder of the Files and Apps clouds that holds `.obsidian\`). The owner's rules in it: real money, secrets,
ask before restarting live Reverse Trading, never expose an app, stop only own processes, never edit live code, keep
the owner's files safe; plus SERVER-APPS.md rule 16 for app pages.

## 6. Claude inside other apps (SERVER-APPS.md rule 17, the bridge)
An app's SERVER (a page cannot: the gateway passes no CORS headers) calls the hub on the same PC:
`POST http://127.0.0.1:8790/api/assistant/send` with `X-HUB: 1` and `{"session": <id or null>, "text", "app": <id>}`,
keeps the returned `session` with its chat, and reads `GET /api/assistant/poll?session=<id>&after=<seq>&wait=20`
until the `turn_end` of its `turn`. SERVER-APPS.md has a working Python example (tested in `tests\u16_docs.py`
against a test hub). The conversation also shows in the Home Cloud app's Claude section (`origin` tells where from).

## 7. SERVER-APPS.md and APPLICATIONS-CLAUDE.md (H15.4)
Added (nothing earlier changed): rule 16 (a change never reloads the whole page: `livepatch.js` copied into the app,
`/api/ui/manifest`, `/api/ui/wait?since=`, `/app/features/<name>/<hash>/index.js`, `meta` / `mount` / `unmount` /
`handover`, `data-lp-key`, never `location.reload()`, a shell reload only while hidden after `lp.saveAll()`; RT and
TVC keep their `shell.js`), rule 17 (above), and the sections "Changing a page without reloading" and "Claude inside
an app" (the diagnosis in plain words, the bridge example, the events). `APPLICATIONS-CLAUDE.md` is U8's builder output
(`_tools\u16_build_applications_claude.py` runs U8's `build_applications_claude.py` on the U16 templates).

## 8. Trading View Copy's Ask Claude (H16.4, `app\assistant.py` in the U16 copy)
Kept: the JSON change-list contract (`{"reply", "actions"}`, the same ops and checks), `AskError(talk=...)`,
`ask(message, context, job=None, history=None)` blocking by default, `stop(job) -> bool`, `busy()`, `describe()`,
`others()`, `build_prompt()`, `start_code_changes()` (code requests still go to `autofix.request`), the
`TVC_CLAUDE_CMD` test hook (it now gets the real arguments and the prompt on stdin; a script that prints only the
JSON still works).
Changed: the command is
```
claude -p --input-format text --output-format stream-json --verbose --model opus --effort high
       --restricted --tools Read,Grep,Glob --allowedTools Read,Grep,Glob
       --permission-mode dontAsk --permission-prompts none --strict-mcp-config
       (--session-id <uuid> | --resume <uuid>) --disallowedTools Read(./data/**) --add-dir <temp chart folder>
```
run in the app folder (`--restricted`: no code-running tools, no web, project settings ignored, file tools confined
to the app folder and the chart folder). `TVC_CLAUDE_MODEL` / `TVC_CLAUDE_EFFORT` still override model and effort.
- The chart (`chart.json`, every plot of every indicator), `others.json` (other pairs and layouts) and
  `conversation.json` (the whole conversation) are written to a fresh temp folder Claude can read; it is removed after
  the answer. The open chart (with the other pairs and layouts when they fit) is also in the prompt up to 30,000
  characters; a new session's prompt carries the last 40 messages (4,000 characters each).
- Sessions: the page does not send a chat id today, so the session is found by a fingerprint of the conversation (the
  owner's messages and the replies as shown) in `data\claude-sessions.json` (`{"schema": 1, "threads": {key:
  {"session", "at", "messages"}}}`, at most 300, 60 days). The same conversation (also after a page reload or an app
  restart) resumes its session and is told only what the page did since; an edited (Resubmit), stopped or failed
  exchange starts a new session that is given the whole conversation; "No conversation found" starts a new one too.
- The answer is the last `result` message's text (fallback: the last assistant text, then plain output). `is_error`
  or a non-success subtype is a failure (`talk=True`; a usage limit is said in plain words). A change list that cannot
  be used gets ONE repair round in the same session, told why; a second bad one fails.
- `ask(..., wait_s=N)` returns `{"pending": true, "job"}` when the answer is not ready after N seconds;
  `result(job, wait_s=25)` waits again (at most 25 s); the same `job` asked again joins the answer being made (no
  second Claude). Finished answers are kept 15 minutes. The whole answer (repair included) has 600 s.
- New tests: `tests\test_assistant_agent.py` (19); `tests\test_assistant.py` updated (opus, high, the flags).

## 9. Deviations
- TVC's session id is stored by conversation fingerprint in `data\claude-sessions.json`, not inside the chat in
  `chats.json` (H16.4 says "store the session id with the chat"): the page does not send its chat id and `chats.py`
  drops unknown keys, and both are outside U16. Once the page sends `chat`, the same store can key by chat id.
- TVC's long-poll (`wait_s`, `result()`) is ready in `app\assistant.py`; `server.py` and `web\js\assistant.js` are not
  U16's files, so the route and the page change are integration notes.
- The hub adds `--permission-prompts none`, `--strict-mcp-config` and `--disallowedTools` secret rules to the H16.2
  command (safety additions; each can be switched off in `hub.json`).
