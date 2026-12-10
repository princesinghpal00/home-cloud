# Home Cloud v2 - addendum (2026-12-10). Overrides spec.md and homecloud-addendum.md wherever they differ.

The owner's new requests (2026-12-10, verbatim intent):
1. "once a day claude scans github repos regarding server efficiency and speed and it integrates those upgrades when need
   be. make sure it looks for new ones too."
2. "make it so all applications can be launched from within the application. do not forget the rule/logic where whenever
   a change is made to any of the applications live it does not refresh that whole application page only that singular
   feature is added/removed without visually disturbing the user interface in any way."
3. "upload this application to my GitHub page."
4. "does it sync the data on all computers? don't do that, instead make this application the interface to the cloud. any
   and all data uploaded to the app gets sent to the server. but the pc where the data was uploaded from does not have to
   wait for data to be uploaded to use."
5. "this app should have its own folder where it can see the files. it should be created when the app is installed on any pc."
6. "with obsidian, i want obsidian to still operate too." (the owner is not technical; we choose)
7. "when i make apps and include claude in the application, the claude acts [badly]. but when i talk to you, you fully
   understand ... solve this issue. include a claude in the application."
8. "make the application dark theme and make sure it is an application; i don't want windows opening up in a web browser."

Current live state (2026-12-10): v1 is installed on asus (C:\Users\princ\ServerHub, launcher app "Server Hub" on 8790,
dashboard http://asus:8790/). home-pc (Syncthing name desktop-ns1ccuh, computer DESKTOP-NS1CCUH) joined with BOTH folders
sendreceive: its "apps" folder is C:\Users\princ\OneDrive\Desktop (its WHOLE Desktop, ~35 GB: the 3 trading apps plus
Books, CME DATA, Oanda historical Data, OBSIDIAN CLAUDE, OBSIDIAN CLAUDE 2, photoshop fonts, ...) and its "files" folder is
C:\Users\princ\Cloud (empty). The first upload home-pc -> asus is running (hours). Reverse Trading's workspace has a
.deploy-hold. The v1 code base for this round is C:\Users\princ\ServerBuild\hub-integrated\ServerHub (== live) and
C:\Users\princ\ServerBuild\apps-integrated; untouched snapshots are in C:\Users\princ\ServerBuild\base-v1\.

Gateway facts (C:\Users\princ\ReverseTradingGateway\gateway.py, NOT to be changed in this round): forwards GET and POST
only (no PUT/DELETE), request body max 5 MB (MAX_BODY), buffers the whole upstream response in memory (r.read()) and
gzips 200 responses > 1 KB when the client accepts gzip, upstream timeout 120 s, only whitelisted headers pass (read it).
So: no SSE/websockets through it; use long-polling (<= 25 s per request); uploads in POST chunks <= 4 MiB; downloads in
ranged GET chunks <= 8 MiB.

## H12. The cloud drive model (replaces "everything syncs to every PC")

Rule: the server (asus) holds everything. A PC keeps only what was created on it or what the owner chose to keep there.
Nothing created on one PC is downloaded to another PC unless asked. Local files are usable at once; uploading happens in
the background (Syncthing, or the agent's upload queue).

H12.1 Linked folders. Each joined PC links the same two cloud roots as before: "apps" (server C:\Users\princ\Cloud\Apps)
and "files" (server C:\Users\princ\Cloud\Files). All folder types stay "sendreceive" on every device (two-way for what a PC
keeps). New default local path for "files": %USERPROFILE%\Home Cloud (the app's own folder, H12.6).

H12.2 Keep list (per PC, per linked folder, top-level granularity). Each top-level entry (folder or file) of a linked
folder is either KEPT on this PC (synced two-way) or CLOUD-ONLY on this PC (not downloaded, not deleted). Mechanism uses
Syncthing's own ignores, on the PC only:
- `<folder>\.stkeep` (local, never synced) holds one `!/<name>` line per kept top-level entry (names escaped for
  Syncthing patterns: backslash-escape `[ ] { } * ? \ !` - verify Syncthing's escaping on Windows; test with spaces).
- The PC's `.stignore` = the mandatory template (as v1) then `#include .stglobalignore` then `#include .stkeep` then a
  final line `/*` (everything else at the top level is ignored on this PC). The server's `.stignore` has no keep part.
- Always kept (template, PC side, before `#include .stkeep`): `!/SERVER-APPS.md` (apps folder; home-pc's CLAUDE.md
  imports it), `!/CLAUDE.md` (apps folder). Never synced: `/.stkeep`, `.obsidian/workspace*.json`, `.obsidian/cache`
  (mandatory, any depth).
- PROVE with the real Syncthing binary (two or three instances, test ports) before relying on it: (a) a kept folder
  syncs two-way; (b) a cloud-only entry from another device is not downloaded; (c) removing `!/X` from .stkeep and then
  deleting local X does NOT delete X on the server (ignored items are announced invalid, the server keeps its copy);
  (d) adding `!/X` downloads X; (e) an identical file written locally into a kept path that the server already has
  creates no .sync-conflict (blocks-equal shortcut); (f) a new local top-level entry is uploaded once kept. If any of
  (a)-(f) does not hold, find the Syncthing-correct way and record it in the unit report.
- Migration of an existing PC (home-pc): when the new agent first runs, .stkeep = every top-level entry present locally
  right now (so nothing that is on the PC changes), then the `/*` rule is added. Server-only entries (e.g. `_server`)
  stay cloud-only.

H12.3 Auto-keep. The agent lists the top level of every linked folder every 5 s; any local entry that is not in
.stkeep, not a mandatory-ignored name and not a Syncthing marker (.stfolder, .stignore, .stkeep, .stglobalignore,
.stversions) is added to .stkeep, then the agent asks Syncthing to rescan that entry. So anything the owner drops into
the folder uploads within seconds. Same-name rule: if the cloud already has an entry of that name from another PC, keeping
it merges the two (documented, shown in the app as "also on <other PC>").

H12.4 Free up space ("keep in cloud only"). Allowed only when the server already has the PC's latest version of
everything under that entry: the agent rescans the entry, waits until the PC's folder is idle with nothing to send for
it, then asks the hub (GET /api/cloud/insync?folder=&path=&device=<pc>) which checks the server's own need list has
nothing under that path. Then: remove the `!/X` line, wait until Syncthing reloads the ignores, move local X to the
Recycle Bin (not a hard delete). Refuse with a plain reason otherwise.

H12.5 Server versioning and Recently deleted. The server's "apps" and "files" folders use Syncthing's "trashcan"
versioner (cleanoutDays 30) so a delete or overwrite that arrives from a PC keeps the old file in `<root>\.stversions\`.
The hub lists and restores them (H12.8). The v1 mass-delete guard stays as is.

H12.6 The app's own folder. Join (new PCs) and the agent (existing PCs) create %USERPROFILE%\Home Cloud and link it as
"files". On a PC whose current "files" folder holds nothing but Syncthing markers (home-pc: C:\Users\princ\Cloud), the
agent re-points the folder to %USERPROFILE%\Home Cloud (pause folder, change path via the PC's Syncthing REST, move the
markers, resume) - never moving or deleting user files. A "Home Cloud" shortcut goes on the Desktop and in Explorer's
Quick access (best effort). The app's Files view shows both roots: "Files" (this folder) and "Apps" (the apps folder).

H12.7 Opening a cloud-only file. The desktop app asks the local agent to fetch it into the cache
%USERPROFILE%\HomeCloudAgent\cache\<folder>\<path> (ranged GETs, resumable, sha256-checked) and opens it with the
default program. The agent watches cached files; a saved change is uploaded with base = the server version it was
fetched from. If the server's file changed since (different sha256), the hub stores the upload next to it as
`<name> (conflict from <pc> <yyyy-mm-dd hh.mm>).<ext>` instead of overwriting. Files dropped into a cloud-only folder in
the app go into the cache first (usable at once) and are uploaded by the agent's queue in the background (survives
restarts; retried with backoff; progress shown).

H12.8 Hub cloud API (new module hub/clouddrive.py; every route works through the gateway; POST bodies <= 4 MiB):
- GET  /api/cloud/list?folder=apps|files&path=<rel dir>&device=<pc device id, optional>
       -> {folder, path, entries:[{name, type:"file"|"dir", size, mtime, sha256?(files <= 64 MiB, cached),
          kept_on:[device names], origin:"<device name>|server", obsidian_vault:bool, deleted:false}], truncated}
       Lists the server's real tree (excluding .st* markers, .stversions, mandatory-ignored names). kept_on comes from the
       keep lists the agents report (H13) and devices.json.
- GET  /api/cloud/file?folder=&path=&offset=&length=<= 8 MiB  -> bytes (Content-Type application/octet-stream, headers
       X-Total-Size, X-SHA256 of the whole file when known)
- POST /api/cloud/upload/start {folder, path, size, sha256, base_sha256|null} -> {upload_id, chunk_size}
- POST /api/cloud/upload/chunk?upload_id=&offset=   body = raw bytes (<= 4 MiB) -> {received}
- POST /api/cloud/upload/finish {upload_id} -> {path_written, conflict:bool}   (atomic: temp file in
       ServerHub\tmp\uploads then rename; sha256 verified; conflict rule of H12.7; uploads resume after a hub restart)
- POST /api/cloud/mkdir, /api/cloud/rename, /api/cloud/delete (delete = move to .stversions-style trash with the
       same 30-day rule, so Recently deleted shows it)
- GET  /api/cloud/deleted?folder=  -> recently deleted/overwritten files (from .stversions); POST /api/cloud/restore
- GET  /api/cloud/insync?folder=&path=&device=  (H12.4)
- GET  /api/cloud/keep?device=  and POST /api/cloud/keep {device, folder, name, keep:true|false}  (the app asks the hub,
       the hub tells that PC's agent through the existing action channel; the agent does the work and reports)
All paths are validated (no .., no drive letters, no reserved names, stay inside the root). Never serve data\ or secret
files (mandatory ignores apply to the API too).

## H13. The agent (templates/agent.ps1) - cloud-drive duties and the desktop app

- Keep-list maintenance (H12.2), migration, auto-keep (H12.3), free up space (H12.4), Home Cloud folder (H12.6),
  cache + upload queue (H12.7), Obsidian (H19), reporting each PC's keep lists in its report (`keep: {apps:[names],
  files:[names]}`) and cache/queue progress (`queue: {items, bytes, pct, eta_s}`) - the dashboard's "Files left to upload"
  includes the queue.
- Local bridge for the desktop app: the agent writes %USERPROFILE%\HomeCloudAgent\state\status.json every 2 s (state,
  text, progress, notifications, hub reachability) and takes commands from %USERPROFILE%\HomeCloudAgent\state\cmd\*.json
  (one file per command: open, keep, free, upload, pause, resume, ...; result written to cmd\<id>.result.json). No
  listening port.
- When the desktop app is installed, the agent runs without its own tray icon (the app owns the tray) but keeps every
  other duty. Without the app (or if it fails), the v1 tray behaviour comes back.
- Installs and updates the desktop app (H14.6) from the hub (sha256-verified), like its own self-update.
- PowerShell 5.1, ASCII-only, CRLF, all v1 rules stand.

## H14. The desktop application "Home Cloud" (Windows; no web browser windows)

H14.1 Tech: C# 5 / .NET Framework 4.8, compiled with C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe (no SDK
install), WinForms host + Microsoft Edge WebView2 (DLLs from the official Microsoft.Web.WebView2 1.0.4370.26 NuGet package,
already downloaded and Microsoft-signed: C:\Users\princ\ServerBuild\_bin\webview2\pkg\lib\net462\Microsoft.Web.WebView2.Core.dll,
...\Microsoft.Web.WebView2.WinForms.dll, ...\runtimes\win-x64\native\WebView2Loader.dll). Runtime: WebView2 Evergreen
(present on Windows 11; if missing, show a clear message). Output: "Home Cloud.exe" + the 3 DLLs + app icon.
H14.2 Window: dark everything (immersive dark title bar via DwmSetWindowAttribute 20, fallback 19; dark background
before the page paints so there is never a white flash), remembers size/position/maximized, min 1000x650, single
instance (mutex Local\HomeCloudApp; a second start brings the window to front and passes its arguments).
H14.3 Content: one WebView2 shows the Home Cloud UI from the hub (http://<server fqdn>:8790/app/, from client.json; on the
server itself http://127.0.0.1:8790/app/). Each server app opened from the UI gets its OWN WebView2 inside the same window
(an in-app tab), kept alive while other tabs are shown (switching never reloads an app). The UI tells the host what to
show via window.chrome.webview.postMessage JSON ({cmd:"openApp", id, url, title}, {cmd:"showApp", id}, {cmd:"closeApp",
id}, {cmd:"contentRect", x, y, w, h}, {cmd:"openFile", ...}, {cmd:"agent", ...}); the host answers with
postMessage events (app tabs open, agent status, results). "Open in its own window" = a second native host window with
that app only. No navigation ever leaves the app: new-window requests open as in-app tabs; external sites open in an
in-app tab too; downloads use the WebView2 download UI with a Save dialog.
H14.4 Tray: the app owns the tray icon (same states/colours/ring as the v1 agent tray, H3/H11), menu: Open Home Cloud,
Show sync progress (opens the Files/progress view), Pause sync / Resume sync, Quit. Closing the window hides it to the
tray; Quit exits. Pop-up notifications for needs-you and Claude questions (from the agent's status.json on PCs; from the
hub API on the server).
H14.5 Offline: if the hub cannot be reached, show a built-in dark page with the local agent status and keep retrying;
switch to the live UI by itself when the hub answers (no flash).
H14.6 Install/update: the hub packages the built app as /download/app/HomeCloud.zip (+ sha256 in agent\version.json and
GET /api/app/version). PCs: the agent installs it into %USERPROFILE%\HomeCloudAgent\app\, creates "Home Cloud" Start-menu
and Desktop shortcuts, and starts it at logon with --tray (minimized to tray). Updates are swapped only while the app is
not running or when it is hidden (the app exits on a "quit-for-update" command file when hidden and is restarted with
--tray) - never while its window is visible. On the server (asus): the hub installs/updates it into
C:\Users\princ\HomeCloudApp\ (NOT under AppData) with Desktop and Start-menu shortcuts, from the hub process itself.
H14.7 Build: desktop\build.ps1 (PowerShell 5.1) compiles to desktop\out\; `--selftest` runs headless-ish checks
(creates the WebView2 environment with a user-data folder under a temp dir, loads a local test page, round-trips a
postMessage, exits 0/1) so tests can prove it on this machine.

## H15. App UI with per-feature live updates (the owner's no-reload rule, for EVERY app)

H15.1 The Home Cloud UI moves to /app/ (the v1 dashboard at / serves the same UI). Dark theme only. Sections (features):
Home, Files, Apps, Claude, Computers, Activity, Storage, Settings. Plain English for a non-technical owner.
H15.2 Shell + features: /app/index.html + /app/shell.js (rarely changes) load feature modules from
/app/features/<name>/<hash>/index.js (+ style.css). Contract per feature module: `export const meta = {title, order,
icon}`, `export function mount(el, api, prevState)`, `export function unmount()`, `export function handover()` (returns
what must survive: scroll positions, inputs, selection, open dialogs). `api` gives fetch helpers, long-poll subscriptions,
the host bridge (desktop app) and navigation.
H15.3 Live update: GET /api/ui/manifest -> {shell:<hash>, features:{name:{hash, title, order, icon}}}; GET
/api/ui/wait?since=<manifest hash> long-polls (<= 25 s) and returns the new manifest when anything under
web/app/ changes (the hub polls mtimes every 1 s; hash = sha256 over the feature folder). The shell then, per feature:
added -> load + mount + nav entry appears; removed -> unmount + nav entry goes (if it was open, Home is shown);
changed -> import the new version, mount it into a hidden container with the old module's handover(), wait for its CSS
to load, then swap the containers in ONE animation frame and unmount the old. A new version that throws is not put in
place (the old one keeps running; an entry goes to Activity). Never location.reload() while the page is visible. A
changed shell is applied only when the window is hidden (desktop app tells the page) or at the next start.
H15.4 The same mechanism as a library for every app: /lib/livepatch.js (+ docs in SERVER-APPS.md and
APPLICATIONS-CLAUDE.md as a MUST rule: "a change to a running app never reloads the whole page; only the changed feature
is swapped, without a visible flash"). Reverse Trading and Trading View Copy already follow this rule with their own
web/js/shell.js (Hankotrade has one too) - keep those as they are and do not break them.
H15.5 Files section: the cloud browser of H12 (roots Files and Apps, breadcrumbs, per-entry status: On this PC / Cloud only
/ Uploading n% / Newer in cloud / Also on <PC>; actions: Open, Keep on this PC, Free up space, Upload (button and
drag-drop), New folder, Rename, Delete, Recently deleted -> Restore; Obsidian vaults get "Open in Obsidian"). In a plain
browser (no desktop app) it still lists, downloads and uploads through the hub API.
H15.6 Apps section: every server app (the 3 legacy apps and manifest apps 8800-8899) with its state; Open = in-app tab
(H14.3), Open in its own window, deploy status/history; the hub's apps API already has state.
H15.7 Claude section: H16. Computers/Activity/Storage keep the v1 content (U6), restyled dark.

## H16. Claude in the application (and why the apps' Claudes were weak)

H16.1 Diagnosis (write it into docs and SERVER-APPS.md in plain words): Trading View Copy's "Ask Claude"
(app/assistant.py) runs `claude -p --tools ""` - NO tools, one shot, must answer with one JSON object, sees only a
12-turn history cut to 1,500 characters per turn, cannot read the code or check anything, and a separate code-changing
Claude does not share the conversation; effort medium. Claude Code works well here because it is an agent: it reads
files, runs checks, keeps the whole conversation, plans and verifies, on the strongest model.
H16.2 Hub module hub/assistant.py - the owner's Claude, same harness as this session: each turn runs
`claude -p --input-format text --output-format stream-json --verbose --include-partial-messages --model opus
--effort high --permission-mode auto (--session-id <new uuid> | --resume <id>) --add-dir C:\Users\princ\Cloud`
(verify every flag against `claude --help` of 2.1.334; drop a flag only if it does not exist and say so), cwd
ServerHub\assistant\ with a CLAUDE.md generated from templates/assistant-CLAUDE.md (what Home Cloud is, where everything
is, hubtool commands, the owner's rules: never place/close/change trades, never print secrets (data\, config.json,
gateway.json, tokens), ask in the chat before restarting the live Reverse Trading engine (post a question and stop),
never expose apps (no Funnel, no 0.0.0.0), stop only processes it started; answer in plain English; do routine things
without asking). Stream events are parsed (text deltas, tool use with a one-line summary, tool results shortened, final
result, usage) and stored as JSONL per session in ServerHub\state\assistant\.
Routes: POST /api/assistant/send {session|null, text, attachments:[cloud paths], app:<app id>|null} -> {session, turn};
GET /api/assistant/poll?session=&after=<seq> (long-poll <= 25 s) -> {events, running}; POST /api/assistant/stop
{session}; GET /api/assistant/sessions; POST /api/assistant/rename|delete. At most 2 turns run at once (others queue);
a turn is killed after 30 minutes. When `app` is given, the turn's prompt starts with a short context block: which app the
owner is looking at, its live folder and workspace, its CLAUDE.md path, and GET /api/status of that app (read-only).
The v1 doctor stays (restricted, automatic); its questions appear in the Claude section too.
H16.3 Bridge for apps: an app on the server includes Claude by calling the same routes on 127.0.0.1:8790 (header X-HUB)
with its app id; SERVER-APPS.md documents this as THE way ("never call Claude without tools, context and the session").
H16.4 Trading View Copy's Ask Claude is upgraded (apps-integrated\Trading View Copy\app\assistant.py and tests): keep its
JSON change-list contract and its TVC_CLAUDE_CMD test hook, but let Claude work as an agent: tools Read, Grep, Glob limited
to the TVC app folder (allowedTools, permission-mode dontAsk, no Edit/Write/shell), the chart context written to a temp
JSON file it can read, the conversation continued with --resume per chat thread (store the session id with the chat),
model opus, effort high, the final JSON taken from the last result message. Code changes still go to its autofix path.

## H17. Daily upgrade scan ("Claude scans GitHub for server efficiency and speed, and integrates upgrades")

H17.1 Hub module hub/upgrades.py, config `upgrades: {enabled: true, time: "02:47", max_minutes: 60, model: "opus",
auto_apply: ["component", "hub-code", "syncthing-options"]}`. Once a day (and on demand from the Claude section: "Check
for upgrades now") it runs Claude (assistant harness, permission-mode auto, WebSearch + WebFetch allowed, cwd = the
self-update workspace H17.3) with templates/upgrades-prompt.md:
1. Inventory: Home Cloud version, Syncthing, Python, WebView2 SDK, claude CLI, Tailscale versions; the techniques in use.
2. Research: official GitHub releases of every component in use; GitHub search for repositories and techniques about file
   sync speed, Syncthing tuning, NTFS compression/dedup, Python HTTP server performance, WebView2/desktop app performance,
   Windows background-service efficiency - INCLUDING repositories not seen before (state\upgrades\seen.json keeps every
   repo seen with first_seen/stars/last_checked so new ones are noticed).
3. Classify each candidate: component update | hub-code improvement | syncthing-options change | new third-party
   project. Output a JSON report (schema in the prompt) + a plain-English summary.
H17.2 What happens to each class (the hub does this, not Claude):
- component (official release on the project's own GitHub, stable for >= 7 days, checksum published): for Syncthing:
  download the windows-amd64 zip from github.com/syncthing/syncthing/releases, verify against the release's
  sha256sum.txt, swap on the server through the keeper (stop/replace/start, keep the old exe for rollback), update
  hub.json syncthing.sha256/version so agents update theirs. Other components: report only (Python, Tailscale, claude
  update themselves or need the owner).
- hub-code / syncthing-options: Claude implements it in the self-update workspace; the hub runs the full hub test suite
  there; if green, the self-update (H17.3) puts it live with a health check and automatic rollback. syncthing-options
  limited to a whitelist of performance options (copiers, hashers, pullerMaxPendingKiB, maxConcurrentIncomingRequestKiB,
  setLowPriority, rescanIntervalS, fsWatcherDelayS, maxFolderConcurrency; NOT the 4000 KiB/s bandwidth caps, which
  protect the trading app's Wi-Fi).
- new third-party project: never installed automatically (supply-chain risk on a real-money server). Posted in the
  Claude section as a proposal card with "Do it" / "No" buttons; "Do it" runs the assistant with that task under the same
  test + self-update gates.
- Never automatic: the trading apps (Reverse Trading, Hankotrade, TVC) and their engine guard, hub\fence.py,
  hub\engine_marker.py, the lease, the mass-delete guard, the gateway, security checks (local_only, X-HUB, Host/Origin),
  the doctor/assistant tool restrictions, data\ or secrets.
- Daily summary in the Claude section ("Upgrade check: 1 applied, 2 proposals, nothing urgent") and
  state\upgrades\reports\<date>.md.
H17.3 Self-update: the canonical source is the git working tree C:\Users\princ\ServerBuild\repo (H18) - the workspace
for H17 is a fresh copy of it under ServerHub\stage\selfupdate\<stamp>\work (tests run there with HUB_STAGING and temp
profile folders). Going live: copy the work tree's server\ code over C:\Users\princ\ServerHub (never state\, secrets\,
logs\, syncthing-home\, syncthing\, releases\, retired\, hub.json, engine.json), keep the previous code in
ServerHub\stage\selfupdate\prev-<stamp>\, write state\selfupdate\pending.json, and exit with code 3 so the launcher
restarts the hub. hub.py itself is a small stable bootstrapper that is NEVER auto-updated: on start it reads
pending.json; if the new code did not mark itself healthy within 120 s of a start, or crashed 3 times in 5 minutes, it
restores prev-<stamp> before importing anything else, and the chat gets a red card. Healthy = every module loaded,
Syncthing adopted, fence lease renewed (when it should be), /api/hub/status answers. After a healthy update: commit to
the repo working tree with a clear message and push to GitHub if git/gh are configured (H18) - a push failure only
notes it. Never self-update while a deploy runs; RT's lease survives a hub restart (120 s).

## H18. GitHub repository

Repository layout (built by the integration in C:\Users\princ\ServerBuild\repo\, a git working tree; the owner signs in
to GitHub; Claude creates a PRIVATE repo named home-cloud and pushes):
- server\ = the live ServerHub code (hub.py, hub\, hubtool.py, templates\, web\, docs\); tests\ + testdata\;
  tools\ (run-tests.ps1, smoke.py and the other _tools); desktop\ (C# source, icon, build.ps1 - binaries and the
  WebView2 DLLs are not committed; build.ps1 fetches the pinned NuGet package and checks its SHA256
  1C0DACAC84B70109B3FD42F90C53A0BA942ABC3A87590D7A4E0CCD86E4A06CF4 when missing); spec\ (spec.md and both addenda);
  README.md (plain English: what it is, how it works, how to install, how to build the app); .gitignore (state, secrets,
  logs, syncthing-home, syncthing binaries, releases, retired, stage, tmp, trash, downloads, hub.json, engine.json,
  data\, *.pyc, __pycache__, desktop\out, _tmp).
- Before any commit: run the hub's secretscan over the tree and a grep for token-like strings; nothing from data\, no
  gateway.json, no hub.json, no Syncthing keys/certs. The trading apps are NOT part of this repo.
- git and gh: portable copies under C:\Users\princ\Tools\ (MinGit, GitHub CLI), NOT on the global PATH (installing Git
  Bash would change how Claude Code runs on this machine); hub.json `tools.git` / `tools.gh` hold their paths.

## H19. Obsidian

- A top-level entry that contains `.obsidian\` is an Obsidian vault. The app shows it with an Obsidian badge and "Open in
  Obsidian" (obsidian://open?path=<absolute path>; if it is cloud-only on this PC, it is kept first).
- On a PC where Obsidian is installed (obsidian.exe in %LOCALAPPDATA%\Programs\Obsidian or %LOCALAPPDATA%\Obsidian, or
  %APPDATA%\obsidian\obsidian.json exists), the agent keeps every vault on that PC by default (so Obsidian works as
  today and notes appear on every PC that has Obsidian). The owner can untick it per vault.
- Per-machine Obsidian files never sync (H12.2 mandatory ignores) so two PCs do not fight over window layout.
- The assistant's CLAUDE.md lists the vaults and their cloud paths so Claude can read and write notes when asked.

## H20. Build rules for this round (as H10, plus)

- Work only in your unit folder under C:\Users\princ\ServerBuild\ (copy hub-integrated\ServerHub and/or apps-integrated
  pieces you need into it first; never edit hub-integrated, apps-integrated, base-v1, repo or anything live).
- File ownership is strict (the integration merges by owner): see the workflow's unit prompts.
- Test ports: U12 19300-19319, U13 19320-19339, U14 19340-19349, U15 19350-19359, U16 19360-19369, U17 19370-19379,
  integration 19380-19399, review 19400-19499. Real Syncthing only from C:\Users\princ\ServerBuild\_bin\syncthing.exe.
- Never start, stop, POST to or change anything live (asus hub on 8790, Syncthing 8384/22000, the trading apps, the
  gateway, the launcher, tailscale, scheduled tasks, Startup folder, registry, Start menu). The desktop app may be
  started only with --selftest and temp user-data folders.
- Claude CLI in tests: use fake scripts (like v1) except one real smoke per unit that needs it, with haiku and a tiny
  prompt, permission-mode default, no tools, in a temp cwd.
