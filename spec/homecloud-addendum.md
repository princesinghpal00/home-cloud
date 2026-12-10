# HOME CLOUD ADDENDUM (overrides spec.md wherever they differ)

Base spec: `C:\Users\princ\ServerBuild\_spec\spec.md` ("Server Hub"). This addendum turns it into ONE product the owner
calls **Home Cloud**: a server dashboard + continuous sync + auto-deploy + one trading engine + a small agent on every
other computer (tray indicator, auto-resume, pop-up messages) + a Claude "doctor" that diagnoses problems and talks to
the owner in a chat panel. Written 2026-12-06. When this file and spec.md disagree, THIS FILE WINS.

Owner's own words that drive it (quote them in docs where useful):
- "create a cloud application to have all of these features and functionality and i can sync it with any machines i want
  to add to this server in the future"
- "starts up automatically and it sees if there are any files that have not been synced and ... picks up where it left off
  automatically; also include an indicator when it is doing nothing, syncing, or if it encounters an error; if it does,
  have it start up claude and communicate with other machines to see what the issue is and if it needs my input have the
  message pop up in the chat of the application"
- "when files are sent to the server they are compressed ... so it takes up less space ... i want organization on my
  other computers to stay the same"
- "i dont want to wait for the application to download on another machine ... access it as soon as the server has it"
- "i dont want anything to ask for my approval" (so: no prompts beyond what real-money safety needs)

## H0. Naming and what changed from spec.md
- Owner-visible name everywhere: **Home Cloud** (dashboard title, tray, shortcuts, docs, chat). Internal names stay:
  asus folder `C:\Users\princ\ServerHub\`, `hub.py`, python package `hub`.
- Client folder on every other PC: `%USERPROFILE%\HomeCloudAgent\` (REPLACES `%USERPROFILE%\HubClient\` everywhere,
  including `client.json` lookups in the apps' `app/engine.py`).
- **Dropped completely:** every "create a new OANDA live token / rotate token / revoke token" step, warning, advice or
  printed text (spec 1.7, 5.4 claim text, 6.2 step 10, L10, section 11). The owner declined; never nag. The engine-claim
  file stays as the fence. Also drop the "sign out of Hankotrade on this PC" warning. `python -m app.engine claim`
  prints only: "This PC now runs <app>. When asus comes back it switches itself to standby." (no token text).
- **Syncthing binary:** NOT the GitHub zip. Syncthing v2.1.7 was installed on asus with winget on 2026-12-06 and copied to
  `C:\Users\princ\ServerBuild\_bin\syncthing.exe` (34,802,944 bytes,
  SHA256 `CD9AEA20AFDA2B9BDBA5AFF2E6AC964ED5C2E741ED4CEB48AD9E1BE096CA7891`). At live install it is copied to
  `C:\Users\princ\ServerHub\syncthing\syncthing.exe`. `hub.json` `syncthing` drops `zip_sha256` and gains
  `"version"` and `"sha256"` (computed by `hub.py init` from the exe: `syncthing.exe --version` and SHA256 of the bytes).
  The hub serves the exe at `GET /download/syncthing.exe`; join.ps1 is rendered with the sha256 and refuses a mismatch.
  The route `/download/syncthing-windows-amd64-v2.1.7.zip` is removed.
- Ports: unchanged from spec 2.2 (hub 8790; 8791-8799 reserved; new apps 8800-8899). Extra test port blocks for the new
  units: U10 agent tests 18960-18969, U11 doctor/chat tests 18970-18979, U6 dashboard tests 18980-18989. U4's optional real
  Syncthing run uses GUI 18383 / listen 18000 (NOT 18384/18001, which U7 uses).
- `claude` CLI on asus: `C:\Users\princ\AppData\Local\Microsoft\WinGet\Packages\Anthropic.ClaudeCode_Microsoft.Winget.Source_8wekyb3d8bbwe\claude.exe`
  v2.1.334 (on PATH as `claude`). There is NO Git / Git Bash on asus, so Claude Code's shell tool here is **PowerShell**,
  not Bash. `--max-turns` does NOT exist in this version. Useful flags that DO exist: `-p`, `--restricted`,
  `--tools`, `--allowedTools`, `--disallowedTools`, `--permission-mode dontAsk`, `--permission-prompts none`,
  `--strict-mcp-config`, `--no-session-persistence`, `--output-format json`, `--model`, `--append-system-prompt`.

## H1. Folders
asus additions (to spec 2.3):
```
C:\Users\princ\ServerHub\
  hubtool.py                 CLI used by the doctor Claude and by the remote Claude (H5); talks HTTP to 127.0.0.1:8790
  doctor\                    working folder of every doctor run: CLAUDE.md (doctor rules), hubtool.py (3-line shim that
                             runs ..\hubtool.py with the same argv), runs\<run-id>.json (prompt, exit, result, seconds)
  agent\                     agent.ps1, agent.vbs, version.json {"version","sha256"}  (served to PCs, H3)
  syncthing\syncthing.exe    copied from the winget install (H0)
  state\agents.json          latest report per device (+ last_report_at)      state\chat.jsonl   chat log (H5)
  state\doctor.json          run history, per-issue cooldowns, daily counters   state\compress.json  (H6)
```
Every other PC:
```
%USERPROFILE%\HomeCloudAgent\
  agent.ps1  agent.vbs  client.json  state.json  agent.log(+.1)  join.log  leave.ps1
  syncthing\syncthing.exe   syncthing-home\   syncthing.log   secrets\apikey.txt
Startup\Home Cloud.lnk  -> wscript.exe "%USERPROFILE%\HomeCloudAgent\agent.vbs"   (NO "Server Sync.lnk")
Desktop: "Home Cloud" (internet shortcut to http://asus:8790/), "Cloud" (folder), plus the spec's app shortcuts
```
`client.json` (written by join.ps1; read by the agent and by the apps' `app/engine.py`):
```json
{"schema":1,"name":"home-pc","server":"asus","server_fqdn":"asus.taila43958.ts.net","hub":"http://asus:8790/",
 "files_root":"C:\\Users\\x\\Cloud","apps_root":"C:\\Users\\x\\Desktop\\APPLICATIONS",
 "folders":{"apps":"C:\\...\\APPLICATIONS","files":"C:\\Users\\x\\Cloud","rt":null,"extra":{}},
 "device_id":"<own Syncthing id>","server_device_id":"<asus Syncthing id>","gui":"127.0.0.1:8384",
 "agent_version":"1.0.0"}
```
(`apps_root`/`folders.apps` are null on a PC that only syncs Files.)

## H2. Home Cloud dashboard (U6 owns the UI and `hub/views.py`; extends spec 7)
Single page `http://asus:8790/` (no external assets, works offline, light/dark via prefers-color-scheme, phone-width ok).
Top bar: big **indicator** (same 4 states as the tray) + text, e.g. "Everything is synced", "Syncing - 38 files,
120 MB left (home-pc)", "Problem: home-pc can't reach asus - Claude is looking into it", "Home Cloud needs you".
Tabs:
1. **Home**: indicator, one row per computer (asus + each joined PC): dot (green idle / blue syncing / red error /
   grey offline-normal / amber needs-you), name, "last seen", what it is doing (agent detail), per-folder completion %
   and bytes left, agent version. Open "Needs you" items (spec 7) as cards. Alarms as red banners.
2. **Computers**: same rows with more detail + **[Add a computer]**: tick "Files" (default on) and "Apps" (default on only
   when no PC has Apps yet), optional apps-folder path -> calls `POST /api/join/new-code` -> shows the ONE line
   `irm http://asus:8790/join/K7Q2-M9XD.ps1 | iex` with a Copy button, "valid 30 minutes, once", and plain steps:
   "On the new computer: install Tailscale and sign in with your account, open PowerShell (not as admin), paste."
   Also [Remove] per computer (confirm dialog; calls the spec's remove route).
3. **Apps**: spec 7 Apps view; every app has an **Open** link `http://asus:<port>/` (apps run on the server, other PCs
   never download them).
4. **Files**: spec 7 Files.
5. **Chat**: the conversation with Home Cloud (H5). Messages from `hub` (system notes), `claude` (doctor), `owner`.
   Questions show their choices as buttons plus a free-text reply box. A text box at the bottom lets the owner ask
   anything ("why is home-pc red?"). Render every message as TEXT (textContent), never HTML. When a new question
   arrives while the page is open: open the Chat tab automatically, show an in-page pop-up card, and prefix the tab
   title with "(n) ". (Browser Notification API is unavailable on plain http; do not use it.)
6. **Activity**: deploys, versions, recent events.
7. **Storage**: disk free, Cloud logical size vs size on disk ("saved 31%"), versions kept, retired apps (spec).
Polls `/api/overview` and `/api/chat?since=` every 3 s. Every POST sends `X-HUB: 1`.
`GET /api/overview` (views.py) returns spec 7 overview PLUS:
```json
{"indicator":{"state":"idle|syncing|error|needs_you","text":"...","since":1765030400},
 "devices":[{"name":"home-pc","device_id":"...","is_server":false,"connected":true,"last_seen":1765030499,
   "agent":{"state":"idle","detail":"All synced","version":"1.0.0","report_age_s":7},
   "completion_pct":100.0,"need_bytes":0,"folders":[{"id":"files","state":"idle","completion_pct":100.0,"need_bytes":0}]}],
 "storage":{"disk_free_gb":181.2,"cloud_logical_gb":12.4,"cloud_on_disk_gb":8.5,"saved_pct":31,"measured_at":1765030000},
 "chat":{"open_questions":1,"last_seq":12},"doctor":{"running":false,"issue":"","since":0}}
```
Indicator rule (asus side, evaluated every 3 s): `needs_you` if `ctx.chat.open_questions()>0` or any spec "Needs you"
item; else `error` if Syncthing down, any alarm with level red, any folder with pull errors / folder error, or any
CONNECTED device's agent reporting `error` for > 60 s; else `syncing` if any folder on asus is scanning/syncing or has
need_bytes>0, or any connected device has completion < 100 or its agent says `syncing`; else `idle`. A PC that is simply
switched off is NOT an error (grey "offline" row, overall can still be idle).

## H3. Home Cloud agent (NEW unit U10) - `ServerHub\agent\agent.ps1` + `agent.vbs`
PowerShell 5.1 only, no modules to install, one file (+ the 3-line VBS launcher). Runs in the owner's normal session.
- **Start:** `agent.vbs` = `CreateObject("WScript.Shell").Run "powershell.exe -NoProfile -STA -ExecutionPolicy Bypass -WindowStyle Hidden -File ""<dir>\agent.ps1""", 0, False`
  (no console flash). Single instance: named mutex `Local\HomeCloudAgent` (a second copy exits silently).
- **Keeps Syncthing running (auto-resume):** every 10 s GET `http://<gui>/rest/noauth/health`. If not OK, start
  `syncthing\syncthing.exe serve --home="<dir>\syncthing-home" --no-browser --no-upgrade --log-file="<dir>\syncthing.log" --log-max-size=10485760 --log-max-old-files=3`
  hidden (`Start-Process -WindowStyle Hidden`), backoff 10 s, 30 s, 60 s, then every 5 min; show `error` after 3
  failed starts. (Syncthing itself resumes partial transfers and catches up whatever changed while the PC was off.)
  The agent never stops Syncthing on exit.
- **State** every 3 s from local Syncthing REST (header `X-API-Key` from `secrets\apikey.txt`; GUI address from
  client.json `gui`): `/rest/system/connections` (server device connected?), `/rest/db/status?folder=<id>` for each
  folder in client.json (state, needFiles, needBytes, pullErrors, error), `/rest/db/completion?folder=<id>&device=<server id>`
  (how much of OUR data the server has), `/rest/folder/errors?folder=<id>`, `/rest/system/error`.
  - `paused` (grey): owner paused via the menu.
  - `error` (red ✕): Syncthing down after 3 start attempts; any pullErrors / folder error / system error; or server
    not connected for > 120 s (text: "Can't reach the server (asus). Your changes are kept and will sync when it is
    back."); or hub unreachable for > 120 s while Syncthing is connected.
  - `syncing` (blue ↻): any folder scanning/syncing/sync-preparing, needBytes > 0, or server completion < 100.
    Text: "Syncing - 12 files, 38 MB left" / "Sending to server - 120 MB left".
  - `idle` (green ✓): "All synced" (server connected, everything 100 %, no errors).
  - `needs_you` (amber !): the hub reply says `open_questions > 0` (overrides idle/syncing, not error-with-Syncthing-down).
  Icons are drawn at runtime with System.Drawing (16x16 circle + glyph); no icon files. Tooltip <= 63 chars.
- **Menu:** status line (disabled), Open Home Cloud (dashboard), Open my Cloud folder, Open Apps folder (if any),
  Messages (n) -> `http://asus:8790/#chat`, Sync now (POST `/rest/db/scan` per folder), Pause syncing / Resume syncing
  (`/rest/system/pause` / `/rest/system/resume` for the server device), Restart sync (`/rest/system/restart`),
  Quit Home Cloud agent (agent only; Syncthing keeps running).
- **Report** every 15 s: `POST <hub>api/agent/report` with header `X-HUB: 1`, JSON body exactly:
```json
{"device_id":"...","name":"home-pc","computer":"HOME-PC","agent_version":"1.0.0","at":1765030500,
 "state":"idle|syncing|error|paused|needs_you|starting","detail":"All synced","since":1765030400,
 "syncthing":{"running":true,"version":"v2.1.7","uptime_s":3600,"server_connected":true},
 "folders":[{"id":"files","state":"idle","need_files":0,"need_bytes":0,"server_completion":100.0,"pull_errors":0,"error":""}],
 "errors":["<= 10 short texts, <= 300 chars each, never file contents"],"disk_free_gb":{"C:":120.5}}
```
  Reply (200): `{"ok":true,"open_questions":1,"notify":[{"id":"m-..","title":"Home Cloud needs you","text":"...","url":"http://asus:8790/#chat"}],"actions":[{"id":"a-..","action":"diag","args":{}}],"agent":{"version":"1.0.1","sha256":"..."}}`.
  403 `unknown device` -> show error "This computer is not joined to Home Cloud (run the join line again)".
- **Pop-ups:** each new `notify` id -> `NotifyIcon.ShowBalloonTip(15000, title, text, Info)`; clicking the balloon opens
  the url. Shown ids kept in `state.json` (last 200) so nothing repeats after restarts.
- **Safe actions (fixed whitelist; anything else -> result `{"ok":false,"output":"action not allowed"}`):**
  `ping`; `diag` (Syncthing health/version/uptime, connections summary, folder statuses + folder errors, last 200 lines
  of syncthing.log and 100 of agent.log with any line matching `(?i)apikey|api-key|password|token|secret` removed, disk
  free, local time + time zone, `tailscale status --json` reduced to Self.Online/Self.HostName and the server peer's
  Online/LastSeen if `C:\Program Files\Tailscale\tailscale.exe` exists); `rescan` (args.folder or all); `restart-sync`;
  `pause-all`; `resume-all`; `start-sync` (same as the keeper). Each result is POSTed to `<hub>api/agent/result`
  `{"device_id","id","ok","output"}` (output <= 256 KB). No arbitrary command, file read, file write or delete exists.
- **Self-update:** when the report reply's `agent.version` is newer than ours, download `<hub>agent/agent.ps1`, check its
  SHA256 equals `agent.sha256`, check it parses (`[System.Management.Automation.Language.Parser]::ParseInput`), write it
  over agent.ps1 (keep `agent.ps1.prev`), start a new copy via agent.vbs, exit (the mutex is released first).
- **Log:** `agent.log`, rotate at 1 MB (keep 1). Never log the API key.
- **Test hooks:** params `-ClientHome <dir>` (default `%USERPROFILE%\HomeCloudAgent`), `-Once` (one state+report cycle,
  print the computed state JSON to stdout, exit 0), `-NoTray`, `-NoSyncthingStart`. Pure functions (state computation,
  report building, action dispatch, log filtering) are in clearly named functions so tests can dot-source the script
  with `-Library` (defines functions, runs nothing).

## H4. Auto-resume (everywhere)
- asus: boot -> launcher task -> Home Cloud hub (launcher extra app) -> hub starts or adopts Syncthing -> Syncthing
  rescans and continues; the hub re-queues dirty apps from `state\apps\*.json` and finishes or rolls back unfinished promote
  journals (spec). Nothing needs a sign-in.
- PCs: sign-in -> Startup `Home Cloud.lnk` -> agent -> starts Syncthing if not running -> catches up. Agent restarts
  Syncthing whenever it dies. If the agent itself dies, the next sign-in starts it; the hub shows the PC's report as stale.
- The hub keeps `state\agents.json` so the dashboard can say "home-pc was offline 3 h; caught up at 14:02".

## H5. Chat + doctor + agent registry (NEW unit U11): `hub\agents.py`, `hub\chat.py`, `hub\doctor.py`, `hubtool.py`,
`doctor\CLAUDE.md`, `doctor\hubtool.py` (shim), `templates\doctor-prompt.md`, `tests\u11_*.py`.
Each module has `start(ctx)` (U4 loads them, see H7) and puts an object on ctx:
- `ctx.agents`: `list() -> [dict]` (latest report per device + `report_age_s`), `get(device_id)`,
  `queue(device_id, action, args=None) -> action_id`, `wait_result(action_id, timeout_s) -> dict|None`.
- `ctx.chat`: `post(sender, kind, text, choices=None, reply_to=None) -> dict`, `since(seq) -> list`,
  `open_questions() -> int`, `answer(msg_id, choice=None, text=None) -> dict`.
- `ctx.doctor`: `trigger(issue_key, summary, context: dict) -> bool` (False if capped/cooling), `status() -> dict`.
Routes (all POSTs need `X-HUB: 1`, spec web security applies):
- `POST /api/agent/report` (H3 shapes; unknown device_id -> 403; body <= 64 KB), `POST /api/agent/result`,
  `GET /api/agents`, `GET /agent/agent.ps1`, `GET /agent/agent.vbs`, `GET /agent/version`.
- `GET /api/chat?since=<seq>` -> `{"messages":[{"seq":12,"id":"m-..","at":1765030500,"from":"owner|claude|hub",
  "kind":"info|question|answer|working|fixed|error","text":"...","choices":["Yes","No"],"answered":false,"reply_to":null}],
  "open_questions":1,"last_seq":12,"doctor":{"running":true,"issue":"...","since":1765030400}}`
- `POST /api/chat/send {"text"}` (<= 4000 chars) -> `{"ok":true,"seq":13,"started":true,"why":""}`: stores the owner
  message and starts an owner-initiated doctor run (subject to caps; if capped, a hub message says when it can run).
- `POST /api/chat/answer {"id","choice"}` or `{"id","text"}`: marks the question answered, stores the owner's answer,
  starts a follow-up doctor run that receives the question + answer.
- Tool routes for hubtool (localhost only - refuse if the request came through the gateway, i.e. if any
  `X-Forwarded-*`/`Tailscale-*` header is present or Host is not exactly 127.0.0.1:8790/localhost:8790):
  `GET /api/tool/status`, `GET /api/tool/logs?which=hub|syncthing|deploy|agent&app=&device=&lines=` (filtered by the
  secret scan + the `apikey|password|token|secret` line filter), `POST /api/tool/agent {"device","action","args"}`
  (queues a whitelisted H3 action and waits <= 60 s), `POST /api/tool/st {"op":"restart|rescan","folder"}`,
  `POST /api/tool/say {"text"}`, `POST /api/tool/ask {"text","choices":[]}`, `POST /api/tool/resolve {"text"}`.
**Notifications:** when a question is posted (by the doctor via `ask`, or by the hub for a spec "Needs you" item), every
device's next report reply carries it in `notify` (once per device). Doctor `say` messages of kind `fixed`/`error` are
also sent as `notify` (title "Home Cloud").
**Doctor triggers** (`hub\doctor.py`, checked every 30 s from `ctx.alarms.list()`, `ctx.agents.list()`, Syncthing state,
deploy results): Syncthing down and not recovered by the keeper for 3 min; any folder pull errors / folder error for
5 min; a CONNECTED device's agent in `error` for 5 min (or its report says Syncthing won't start); a device whose agent
reports "can't reach the server" while asus is up, for 5 min; deploy `blocked`/`rolled_back` (immediately, once per
deploy id); any red alarm for 2 min. NOT triggers: a PC that is simply off; `syncing`; `needs_you`.
On trigger: post hub message "Found a problem: <summary>. Claude is looking into it." (kind `working`), then run.
**Caps:** one run at a time (others queue, max 3 queued, de-duplicated by issue key); per issue key at most 1 automatic
run per 60 min; at most 8 automatic + 20 owner-initiated runs per rolling 24 h; each run killed (process tree) after
10 min; when a cap blocks a run, post ONE hub message saying when checks resume. All counters persist in
`state\doctor.json` (survive hub restarts).
**Run** (cwd `C:\Users\princ\ServerHub\doctor`, prompt on stdin, PATH prefixed with the Python312 folder, env
`HOMECLOUD_RUN_ID`, `HOMECLOUD_ISSUE`):
```
claude -p --restricted --tools "PowerShell,Read,Grep,Glob" --allowedTools "PowerShell(python hubtool.py *)"
       --permission-mode dontAsk --strict-mcp-config --no-session-persistence --output-format json --model <hub.json doctor.model, default "sonnet">
```
U11 MUST verify these flags for real on asus with 3-4 tiny throwaway prompts in a temp folder containing a fake
hubtool.py (use `--model haiku` for the tests to keep usage small), and adapt (documenting the exact working form) if a
flag or the rule syntax differs: (a) `python hubtool.py ping` runs; (b) `Get-ChildItem C:\` is refused; (c) a chained
`python hubtool.py ping; Get-ChildItem C:\` is refused or runs only the allowed part; (d) Read of a file outside the
cwd is refused. Record the outputs in the unit report. If `--restricted` blocks OAuth auth, drop it and instead use
`--setting-sources project` with a `doctor\.claude\settings.json` that has an empty permissions block.
Prompt = `templates\doctor-prompt.md` filled with: the issue summary + context JSON, `/api/tool/status` snapshot, the
last 20 chat messages, and (follow-ups) the question + the owner's answer. Doctor rules (also in `doctor\CLAUDE.md`):
never place/close/change trades or POST to any app's trading routes; never print secrets; use only `python hubtool.py`;
prefer the safe actions (diag first, then rescan/restart-sync); never delete or overwrite the owner's files; ask the owner
(`hubtool.py ask`) only when a decision is really theirs or something must be done at a computer, in one plain sentence
with 2-3 choices; finish with `hubtool.py say` (kind info) or `hubtool.py resolve "<what fixed it>"` (kind fixed);
be short (the owner reads on a phone). The JSON result text is posted as a `claude` message only if the run posted
nothing itself. Each run is logged to `doctor\runs\<run-id>.json` (no secrets; prompt truncated to 20 KB).
`hubtool.py` commands (exit 0/1, plain text output): `ping`, `status`, `devices`, `logs hub|syncthing|deploy <app>|agent <device> [--lines N]`,
`agent <device> diag|ping|rescan [folder]|restart-sync|start-sync|pause-all|resume-all`, `st restart|rescan <folder>`,
`app <id> status|deploy|hold|resume` (U5 routes), `say "<text>"`, `ask "<question>" --choice A --choice B`,
`resolve "<text>"`. Anything else -> "not allowed", exit 1. hubtool has no command that writes files, runs programs,
touches tailscale, the gateway, scheduled tasks or the trading apps' POST routes.

## H6. Space-efficient storage on asus (U4: `hub\compress.py`)
- Transparent NTFS compression only. Files stay normal files to Syncthing, apps and the dashboard; other computers keep
  their own layout untouched (each maps its own paths). NO format conversion on asus (two-way sync would push converted
  files back over the originals).
- `hub.py init` and the daily pass run `compact.exe /c /s:"<dir>" /i /q` on: `C:\Users\princ\Cloud` (all synced
  folders, including `.stversions`), `ServerHub\releases`, `ServerHub\retired`. The directories get the compressed
  attribute, so every new file Syncthing writes there is compressed automatically (LZNT1).
- Nightly between 03:30 and 06:00 local, BELOW_NORMAL priority: `compact.exe /c /exe:lzx /i /q` (stronger) in batches of
  200 on files under `C:\Users\princ\Cloud` that are unchanged for >= 24 h, >= 8 KB, not already LZX (tracked in
  `state\compress.json` by path+size+mtime), and not already-compressed types (`zip 7z rar gz bz2 xz zst jpg jpeg png gif
  webp heic mp3 mp4 m4a mkv mov avi webm pdf docx xlsx pptx` etc.). Stop at 06:00 and continue next night.
- Never compress live app folders, any `data\`, Syncthing's home/database, `ServerHub\state` or logs.
- Measure in the same pass: logical bytes vs `GetCompressedFileSizeW` (ctypes) -> `state\compress.json` ->
  `GET /api/storage` and the overview `storage` block.
- Config `hub.json` `"compress":{"enabled":true,"dirs":[...],"lzx_nightly":true,"window":["03:30","06:00"],"min_kb":8,"skip_ext":[...]}`.

## H7. Hub core changes (U4)
- `serve` loads, in this order, each module's `start(ctx)` if importable (missing = logged and skipped):
  `hub.agents, hub.chat, hub.doctor, hub.compress, hub.deploy, hub.backport, hub.massdelete, hub.views, hub.files, hub.pairing`.
  Modules look up each other lazily via `getattr(ctx, "...", None)` at call time, never at import time.
- `ctx` gets `ctx.alarms`, and later modules add `ctx.agents`, `ctx.chat`, `ctx.doctor`.
- alarms API: `raise_(key, level, text)`, `clear(key)`, `list() -> [{"key","level":"red|amber","text","since"}]`.
- `GET /download/syncthing.exe` (H0) and `GET /api/storage` (H6) are U4 routes.
- `hub.py init` also creates `doctor\`, `agent\` (copies agent.ps1/agent.vbs from `templates\` if present and writes
  `version.json`), and records the Syncthing version/sha256.
- Python 3.12 stdlib only (asus has no pip packages for this).

## H8. Join changes (U7, on top of spec 6)
- The dashboard's [Add a computer] calls `POST /api/join/new-code {"files":true,"apps":false,"apps_path":""}` ->
  `{"code":"K7Q2-M9XD","line":"irm http://asus:8790/join/K7Q2-M9XD.ps1 | iex","expires_at":...}`.
- join.ps1 installs into `%USERPROFILE%\HomeCloudAgent` (H1): downloads `/download/syncthing.exe` (sha256 rendered into
  the script) and `/agent/agent.ps1` + `/agent/agent.vbs` (sha256 from `/agent/version`), writes client.json, the
  ignore files and config, pairs, then creates `Startup\Home Cloud.lnk` and the Desktop shortcuts and STARTS THE AGENT
  (the agent starts Syncthing). It does not create `Server Sync.lnk` and does not start Syncthing itself except to read
  the device id. Spec 6.2 steps 0 (stop old engines), 1 (detect), 3-6 stay. Step 10 warnings are removed.
- The last lines printed: "Home Cloud is set up on <name>. Look for the cloud icon next to the clock: green = all synced,
  blue = syncing, red = problem, amber = Home Cloud needs you. Dashboard: http://asus:8790/".
- leave.ps1 also stops the agent (by mutex owner process) and removes `Home Cloud.lnk`.
- `pairing.py` stores the device in `state\devices.json` (`name`, `computer`, `device_id`, `folders`, `seed`,
  `paired_at`); `hub\agents.py` accepts reports only from devices in that file.

## H9. Apps etiquette (U8)
`Cloud\Apps\SERVER-APPS.md` + `Cloud\Apps\CLAUDE.md` (`@SERVER-APPS.md` + fallback copy) sync to every PC that has the
Apps folder, so Claude Code on home-pc follows the rules automatically. Keep spec U8 content, and add a short "How Home
Cloud works for you" section to `docs\owner-guide.md`: save -> synced -> tested -> live at http://asus:<port>/; indicator
colours; chat; Add a computer; what is compressed on asus. Rulebook patch (ServerAdmin\CLAUDE.md) additionally names the
dashboard, `hubtool.py` (the remote Claude may use it too), the doctor and its caps. No token-rotation text anywhere.

## H11. Progress bars for files left to upload (owner asked 2026-12-09: "add a progress bar for files left to be uploaded")
Data (agent, every 3 s, from local Syncthing REST):
- **Upload** = what the SERVER still needs from this PC, per folder: `GET /rest/db/completion?folder=<id>&device=<server id>`
  -> `needItems` (files left), `needBytes`, `needDeletes`, `globalBytes`, `completion` (%).
- **Download** = what this PC still needs: `GET /rest/db/status?folder=<id>` -> `needFiles`, `needBytes`, `globalBytes`.
- **Speed / time left:** keep the last 60 s of (time, upload need_bytes, download need_bytes); rate = bytes cleared per second
  over that window (fallback: `/rest/system/connections` total outBytesTotal/inBytesTotal deltas); `eta_s` = need_bytes /
  rate, null when rate is 0 or unknown ("estimating...").
- The agent report gains, per folder, `"upload":{"need_items":12,"need_bytes":38000000,"need_deletes":0,"pct":72.4}` and
  `"download":{"need_items":0,"need_bytes":0,"pct":100.0}`, and at top level
  `"progress":{"upload_items":12,"upload_bytes":38000000,"upload_pct":72.4,"upload_rate_bps":2500000,"upload_eta_s":15,
  "download_items":0,"download_bytes":0,"download_pct":100.0,"download_rate_bps":0,"download_eta_s":null}`.
  (`*_pct` = byte-weighted across folders: 100 * (1 - need_bytes / global_bytes), 100 when nothing is needed.)
  The hub stores reports as-is (unknown extra fields are kept, never rejected).
Tray agent (U10):
- While uploading or downloading, the tray icon is a blue ring that fills clockwise with the upload % (download % when only
  downloading); tooltip "Uploading 12 files - 38 MB left - 72% - ~15 s".
- **Left-click on the icon (and menu item "Show sync progress") opens a small "Home Cloud - sync progress" window**
  (WinForms, always on top, normal-size font, closes with Esc/X, does not steal focus when it refreshes): for each folder a
  row with the folder name, an **upload ProgressBar** (0-100) + "12 files, 38 MB left, ~15 s" (or "Up to date"), and a
  thinner download bar + text; at the top a total upload bar. Refreshes every 2 s while open. When everything reaches
  100 % it shows "All synced" in green and stays open until closed.
- When a large upload (> 50 files or > 200 MB) finishes, one balloon "Upload finished - everything is on the server".
Dashboard (U6):
- Top of the page under the indicator: a **total "Files left to upload" progress bar** across all PCs (items + MB + % +
  time left), hidden when nothing is pending.
- Every computer row (Home and Computers tabs): an upload progress bar with "12 files, 38 MB left, 72%, ~15 s" and a
  thin download bar; for a PC without a fresh agent report, fall back to asus's own view (asus `/rest/db/status` need
  for folders shared with that PC, and `/rest/db/completion?device=<pc>` for what the PC still needs), marked "(server view)".
- Bars are plain `<progress>`/CSS (no external assets) and animate smoothly between polls.
Overview API: each device gains `"progress"` (the agent's block, or the server-view fallback with `"source":"server"`), and
the top level gains `"upload_total":{"items","bytes","pct","eta_s"}`.

## H10. Build rules for every unit (in addition to spec 9)
- Stage ONLY under `C:\Users\princ\ServerBuild\<unit>\`. Never write to live folders, `C:\Users\princ\ReverseTradingGateway`,
  `C:\Users\princ\ServerHub` (does not exist yet; do not create it), the Startup folder, the registry or scheduled tasks.
- When copying an app for staging use robocopy with `/XD data .git __pycache__ .venv venv node_modules .pytest_cache /XF *.pyc`
  and never open, read or print any `data\` file or `config.json` with tokens.
- Never POST to 127.0.0.1:8770/8771/8784/9770/9771/9784/8790 or any live app; never run `tailscale serve`/`set`/`up`;
  never stop/start scheduled tasks or the apps; tests mock tailscale.
- Bind test servers to 127.0.0.1 only, on the unit's test ports. Kill every process you start (Syncthing, test servers,
  PowerShell agents) before finishing; leave nothing running.
- Real Syncthing tests use `C:\Users\princ\ServerBuild\_bin\syncthing.exe` with temp homes inside the unit folder,
  discovery/relays/NAT off, listen on 127.0.0.1 only.
- Python 3.12 stdlib only (`C:\Users\princ\AppData\Local\Programs\Python\Python312\python.exe`); PowerShell 5.1 only.
- Each unit writes `C:\Users\princ\ServerBuild\<unit>\UNIT-REPORT.md`: files, how to run its tests, results, every
  deviation from spec/addendum and why, integration notes for other units.
