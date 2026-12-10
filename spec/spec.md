# FINAL SPECIFICATION: Server Hub (continuous sync, gated deploys, one trading engine) for asus and home-pc

Base: the judges' overall winner, "Server Hub" (safety). Every judge error is fixed and every graft is either taken or explicitly declined (Appendix A). This was written read-only: nothing was edited, installed, started or POSTed. Line numbers were re-checked against the current asus files on 2026-12-06.

Terms used below:
- **live folder**: the folder a boot task or the launcher runs. These keep their current paths:
  - `C:\Users\princ\OneDrive\Desktop\Reverse Trading APp\Reverse Trading` (Reverse Trading, called RT)
  - `...\Desktop\APPLICATIONS\Hankotrade App` (Hanko)
  - `...\Desktop\APPLICATIONS\Trading View Copy` (TVC)
  - `C:\Users\princ\ServerApps\<id>` (new apps)
- **workspace**: the synced copy on asus, `C:\Users\princ\Cloud\Apps\<App>`. Nothing ever runs from it.
- **marker**: `C:\Users\princ\ServerHub\engine.json`.

---

## 1. Summary for the owner

1. Your PCs and asus share two always-synced folders: APPLICATIONS (your apps) and Cloud (any files). Save or delete on one PC and asus has the change within seconds (big files take longer). There is nothing to send and no button to press.
2. An app you build on home-pc runs on asus by itself. Claude adds a small `server-app.json` file, and about a minute later the app is at `http://asus:<port>/`. Editing the app updates it. Deleting its folder retires it, and its data is kept.
3. asus tests every change before it goes live. A broken change is blocked or rolled back automatically. Reverse Trading also waits until edits have stopped for 2 minutes, never updates between 4:50 and 5:50 pm New York time, and never restarts while an order is being sent.
4. Only asus places orders. Reverse Trading, Hankotrade or Trading View opened on any other PC just shows asus's app: same account, same settings, nothing sent from that PC. Two copies can no longer double an order.
5. Your settings, drawings and notes are stored on asus, so every screen shows the same thing.
6. Setup: paste one line into a normal PowerShell window on home-pc. On asus there are no admin prompts.
7. Things I will ask you once:
   - OK to download Syncthing (about 15 MB, from GitHub).
   - OK to open tailnet port 22000 on asus (only your own devices can reach it).
   - OK for the first Reverse Trading restart, and OK for automatic Reverse Trading updates after that.
   - Please create a new OANDA live token and enter it only in the asus app.
8. Status for everything is at `http://asus:8790/`, and also in `APPLICATIONS\_server\STATUS.md` on every PC.
9. "Send with Tailscale" does exist, but it is hidden under Shift+right-click → "Show more options", works on single files only (no folders), and lands in asus's Downloads. You won't need it anymore.

---

## 2. Architecture

### 2.1 Components and data flow
```
home-pc (and any later PC)                         asus (always on; all tasks S4U, session 0)
--------------------------                         ------------------------------------------------------------
Syncthing 2.1.7 (Startup shortcut, user)  --dials--> tailnet TCP 22000 --(tailscale serve --tcp, tailnet only)-->
  GUI/REST 127.0.0.1:8384, listen 127.0.0.1 only       Syncthing 2.1.7 127.0.0.1:22000 (WMI-detached, adopted by hub)
  APPLICATIONS  <====== folder "apps" =========>       C:\Users\princ\Cloud\Apps        (WORKSPACE, never run)
  %USERPROFILE%\Cloud <== folder "files" =====>        C:\Users\princ\Cloud\Files       ("dynamic cloud")
  (RT outside APPLICATIONS) <== folder "rt" ==>        C:\Users\princ\Cloud\Reverse Trading (only if needed)
Client-mode redirectors (only when start.bat is used): 127.0.0.1:8770/8784/8771 -> 302 to http://asus[...]
Browser -> http://asus/ :8771 :8784 :8790 :88xx -> Tailscale Serve -> gateway 97xx/98xx (owner-only) -> 127.0.0.1 app

Server Hub (launcher extra app, pythonw hub.py serve --port 8790; stdlib only):
  syncthing keeper (WMI start / adopt / health) | event long-poll | deployer (stage->gates->tests->promote->health->rollback)
  | back-porter (live edits -> workspace) | mass-delete guard | engine & app health watcher + alarms | portal + JSON API
  | pairing/join | tailscale-serve reconcile (TCP 22000 + 3 legacy HTTP entries, add-only) | housekeeping
Hub writes ONLY: live folders (promote), <live>\data\deploying.lock, apps.json (via launcherio), engine.json,
  Cloud\Apps\_server\*, back-ported files in the workspace, its own C:\Users\princ\ServerHub\*.
```
- No gateway or launcher change is needed for go-live, no new scheduled task, and no admin prompt.
- The launcher already restarts an app whenever its apps.json `cmd` changes (`launcher.py:128,175`).
- Syncthing is started through WMI (`Win32_Process Create`, the same technique as `supervisor.launch_detached`). Killing the hub therefore does not stop sync; the launcher's `kill_tree` is `taskkill /T`.

### 2.2 Ports
| Port | Use |
|---|---|
| 8770 / 8771 / 8784 | RT / TVC / Hanko, unchanged. Gateway 9770/9771/9784. Tailnet 80/8771/8784. |
| 8790 | Server Hub. Gateway 9790 (already listening; addapp fix in U9). Tailnet 8790. |
| 8791-8799 | **Reserved, never assigned.** 8792/8793 are the RAM watcher's; 8798/8799 are RT's own tests. |
| 8800-8899 | New apps. Gateway = port+1000. Tailnet = same port. |
| 8384 | Syncthing GUI/REST on 127.0.0.1, never published (asus and each PC; a PC uses 8385-8399 if 8384 is taken). |
| 22000 | Syncthing sync on 127.0.0.1. On asus it is also tailnet TCP 22000 through Serve. |
| 9700 | Launcher lock (existing). |
| 18870 / 18884 / 18871 | Deploy-gate test copies of RT / Hanko / TVC (on asus). |
| 18770 / 18784 / 18771 | `--dev` copies of RT / Hanko / TVC on any PC. |
| 18800-18899, 18900-18999, 18384-18386, 18001-18002 | Hub unit tests, rehearsals, and the Syncthing rehearsal GUIs and listeners. |

### 2.3 Folders
**asus**
```
C:\Users\princ\ServerHub\                      never synced, outside AppData
  hub.py, hub\*.py, web\*, templates\*, docs\*, tests\
  hub.json            config (2.4)              engine.json   marker (5.1)
  secrets\            syncthing.json (apikey, GUI user/pw); never served
  syncthing\syncthing.exe                       syncthing-home\ (config.xml, cert.pem, key.pem, index)
  state\ (apps\<id>.json, manifests\<id>\<rel>.json, journal\, deploys.jsonl, devices.json, joins.json, backport.json)
  releases\<id>\<rel>\ (last 5)   stage\<deploy-id>\   tmp\ (same-volume temp for atomic replace)
  retired\<id>-<stamp>\ (never auto-deleted)   trash\ (portal deletes)   logs\ (hub.log, syncthing.log, deploys\<id>\*.txt)
  downloads\ (syncthing zip)
C:\Users\princ\Cloud\Apps\                     folder "apps": .stignore (local), .stglobalignore (synced), .stversions\
  <App>\...   _server\ (hub -> PCs: STATUS.md, status.json, apps\, logs\, suggested\, conflicts\, bootstrap\)
  SERVER-APPS.md, CLAUDE.md (contains "@SERVER-APPS.md")
C:\Users\princ\Cloud\Files\                    folder "files" (also root of the engine-claim fence: .server\engine-claim.json)
C:\Users\princ\Cloud\Reverse Trading\          folder "rt", only if home-pc keeps RT outside APPLICATIONS
C:\Users\princ\Cloud\Extra\<name>\             folders "app-<slug>", only for known apps found outside the apps root
C:\Users\princ\ServerApps\<id>\                live copies of NEW apps (+ .venv-<sha8>\); no sibling "Reverse Trading" junction
Desktop\APPLICATIONS\README - LIVE COPIES.txt  "edit on home-pc or in C:\Users\princ\Cloud\Apps, not here"
```
**home-pc** (detected by join.ps1, 6.2)
```
<detected APPLICATIONS>   folder "apps"          %USERPROFILE%\Cloud   folder "files" (+ Desktop shortcut "Cloud")
%USERPROFILE%\HubClient\  syncthing\syncthing.exe, syncthing-home\, secrets\, client.json, syncthing.log, join.log, leave.ps1
%USERPROFILE%\AppDev\<App>\data\   scratch data for --dev copies
Startup\Server Sync.lnk   Desktop: "Reverse Trading (server)", "Trading View (server)", "Hankotrade (server)", "Server Hub"
```

### 2.4 `hub.json` (defaults written by `hub.py init`; U4 owns loading and validation)
```json
{"schema":1,
 "paths":{"apps_ws":"C:\\Users\\princ\\Cloud\\Apps","files_ws":"C:\\Users\\princ\\Cloud\\Files",
  "rt_ws":"C:\\Users\\princ\\Cloud\\Reverse Trading","extra_ws":"C:\\Users\\princ\\Cloud\\Extra",
  "new_apps_live":"C:\\Users\\princ\\ServerApps","launcher_apps":"C:\\Users\\princ\\ReverseTradingGateway\\apps.json",
  "server_downloads":"C:\\Users\\princ\\Downloads",
  "python":"C:\\Users\\princ\\AppData\\Local\\Programs\\Python\\Python312\\python.exe"},
 "syncthing":{"exe":"C:\\Users\\princ\\ServerHub\\syncthing\\syncthing.exe","home":"C:\\Users\\princ\\ServerHub\\syncthing-home",
  "gui":"127.0.0.1:8384","listen":"tcp://127.0.0.1:22000","max_kbps":4000,
  "zip_sha256":"3CE7DA770F546A8D02B65B2E7EE31F2A3B8B7C3F990EDE045590CCA4172ECFE1"},
 "tailnet":{"tcp_port":22000,"tcp_approved":false,
  "legacy_http":{"80":"http://127.0.0.1:9770","8771":"http://127.0.0.1:9771","8784":"http://127.0.0.1:9784"}},
 "ports":{"hub":8790,"new_min":8800,"new_max":8899,"reserved":[8791,8792,8793,8794,8795,8796,8797,8798,8799]},
 "legacy":{ "...": "see 4.2" },
 "rt_auto_approved":false, "deps_auto_install":true, "alerts":{"push":false}}
```

---

## 3. Sync rules

### 3.1 Syncthing options
These are written into config.xml before the first start, on both sides.
- Off: `globalAnnounceEnabled`, `localAnnounceEnabled`, `relaysEnabled`, `natEnabled`, `crashReportingEnabled`, `startBrowser`, `announceLANAddresses`.
- `urAccepted=-1`, `autoUpgradeIntervalH=0`, `stunKeepaliveStartS=0`, `setLowPriority=true`, `minHomeDiskFree=5%`.
- `maxSendKbps=maxRecvKbps=4000` with `limitBandwidthInLan=true`. Forwarded peers look like 127.0.0.1, and the cap protects the engine's Wi-Fi.
- `listenAddress` has exactly one entry: `tcp://127.0.0.1:22000`.
- GUI: 127.0.0.1 with an `<apikey>` written into config.xml. WMI-started processes get no environment, so the key is never passed through env. A GUI user and password are created by `syncthing generate --gui-user=hub --gui-password=<random>`.
- PCs additionally: `reconnectionIntervalS=10`.

Devices:
- On asus, each PC is added with `addresses=["dynamic"]`, `autoAcceptFolders=false` and `introducer=false`. asus never dials out.
- On a PC, asus is added with `["tcp://asus.taila43958.ts.net:22000","tcp://100.85.250.28:22000"]`, taken live from `tailscale status --json` on asus at pair time.
- Never use `--tls-terminated-tcp` or `--proxy-protocol`. Never set `allowedNetworks` on asus.
- Unknown devices appear under `/rest/cluster/pending/devices` and are never accepted automatically. The portal offers [Ignore].

### 3.2 Folders
| ID | asus path | PC path | Type | asus versioning | PC versioning |
|---|---|---|---|---|---|
| apps | `Cloud\Apps` | detected APPLICATIONS | sendreceive (later PCs start receiveonly, 3.6) | simple, keep 10, cleanoutDays 30 | trashcan, 30 days |
| files | `Cloud\Files` | `%USERPROFILE%\Cloud` | same | simple, keep 5, cleanoutDays 30 | trashcan, 30 days |
| rt (optional) | `Cloud\Reverse Trading` | real RT path | same | simple, keep 10, 30 days | trashcan, 30 days |
| app-<slug> (fallback) | `Cloud\Extra\<name>` | that app's path | same | simple, keep 10, 30 days | trashcan, 30 days |

All folders: `fsWatcherEnabled=true`, `fsWatcherDelayS=2`, `rescanIntervalS=3600`, `maxConflicts=10`, `minDiskFree=5%`, `caseSensitiveFS=false`, `junctionsAsDirs=false` (junctions are never followed).

### 3.3 Ignore files
- Each folder root holds a LOCAL `.stignore` with the mandatory rules. It is never synced, is rewritten by `hub.py init` or join.ps1, and ends with `#include .stglobalignore`.
- `.stglobalignore` is synced and holds only shared extras.
- Both files must exist on both sides **before** the folder is added, because a missing include stops the folder.
- All bytes are UTF-8 without BOM, with LF line endings. The PC side writes the exact bytes served by `GET /ignore/<kind>/<local|shared>.txt`, using `[IO.File]::WriteAllBytes`. This fixes the BOM/CRLF conflict.
- First match wins, so the `!` exceptions come first.
- A plain name matches at any depth, so `data` blocks nested `backend\data` too. No code folder in the three apps is named `data` (checked).

**`templates/stignore-apps.txt`** (local, folder "apps"):
```
// Server Hub - MANDATORY rules for this Apps folder. LOCAL to this computer, never synced; rewritten by the hub/join script.
// Shared extra rules go in .stglobalignore (included at the end). First match wins.
!.env.example
!.env.sample
// 1 runtime state (tokens, account state, logs, crash reports) - any depth, no (?d): a remote delete never removes it
data
/*/.runtime
/*/logs
// 2 secrets by name, any depth
.env
.env.*
*.pem
*.key
*.pfx
*.p12
*.kdbx
id_rsa*
id_ed25519*
secrets
secrets.json
credentials.json
token.json
tokens.json
hanko.json
// 3 version control (no (?d): a remote delete never removes a repo) and per-machine tool state
.git
.hg
.svn
/.claude/settings.local.json
**/.claude/settings.local.json
/.claude/worktrees
**/.claude/worktrees
// 4 environments and caches (rebuilt per machine)
(?d).venv
(?d).venv-*
(?d)venv
(?d)node_modules
(?d)__pycache__
(?d)*.pyc
(?d)*.pyo
(?d).pytest_cache
(?d).mypy_cache
(?d).ruff_cache
(?d).tox
(?d).coverage
(?d)htmlcov
// 5 temporary, partial and machine-specific
(?d)*.log
(?d)*.tmp
(?d)*.temp
(?d)*.swp
(?d)*.hubtmp
(?d)*.hubpart
(?d)*.ramwatch.tmp
(?d)*.crdownload
(?d)*.part
(?d)~$*
(?d)*.lnk
(?d)Thumbs.db
(?d)desktop.ini
(?d).DS_Store
#include .stglobalignore
```
- On a PC where `APPLICATIONS\Reverse Trading` is a junction, or RT lives outside APPLICATIONS, join.ps1 adds `/Reverse Trading` as the first line.
- **`templates/stignore-single.txt`** (folders "rt" and "app-*"): identical except that `/*/.runtime` and `/*/logs` become `/.runtime` and `/logs`.
- **`templates/stignore-files.txt`** (folder "files"): `(?d)~$*`, `(?d)*.tmp`, `(?d)*.crdownload`, `(?d)*.part`, `(?d)*.hubpart`, `(?d)Thumbs.db`, `(?d)desktop.ini`, `(?d).DS_Store`, `(?d)__pycache__`, `(?d)node_modules`, `(?d).venv`, `.git`, then `#include .stglobalignore`. The Files folder is the owner's own cloud; secrets placed there on purpose do sync.

**`templates/stglobalignore.txt`** (synced; the same text for every folder kind):
```
// Server Hub - SHARED extra ignore rules for this folder (synced to every computer).
// The mandatory rules (data, secrets, .git, caches) live in each computer's local .stignore and cannot be undone here.
// Add one Syncthing pattern per line below; use "/" as the separator.
```

**Deploy filter.** The hub applies this on top of the ignores and never copies these from the workspace to live: `.claude/`, `.deploy-hold`, `.deploy-request.json`, `*.sync-conflict-*`, `.stfolder`, `.stignore`, `.stglobalignore`, `.stversions`, `~syncthing~*`, `data-seed/`. `data-seed/` is copied once into `data/` on an app's first deploy, and only if `data/` is absent.

**Never written or deleted in live:** `data/` (except `data/deploying.lock`), `.venv*`, `__pycache__`, `.git`, `.claude`, and any file not in the previous release manifest. The hub's walker never opens an ignored path, so it never reads `data/config.json`. The only exceptions it may read are `data/supervisor.json`, the tail of `data/server.log`, and `data/crash-reports/fixing.lock`.

### 3.4 Versioning and conflicts
- Syncthing versions what it receives. asus keeps whatever PCs change or delete; PCs keep what asus changes (back-ports, portal edits). The portal restores versions through `/rest/folder/versions`.
- Conflict copies (`*.sync-conflict-*`):
  - They are never deployed.
  - A conflict copy inside an app holds auto-deploy for that app.
  - The portal shows a diff with [Keep PC's] (delete the conflict copy), [Keep server's] (replace the file with it) and [Keep both]. Each choice writes into the workspace, so it syncs.
  - In Files, Syncthing's default applies (the older copy is renamed), and the portal lists them.
- Code conflicts are never merged automatically.

### 3.5 Mass-deletion guard (`hub/massdelete.py`)
- **Trigger:** remote-origin deletes in a 5-minute sliding window, counted from `ItemFinished` events with action delete and the `RemoteChangeDetected.modifiedBy` device. The threshold is more than 50 deletes, or more than 20% of the folder's `globalFiles`.
- **Action:**
  - Pause that folder on asus (`PATCH /rest/config/folders/<id> {"paused":true}`), so the deletes spread no further.
  - Hold all deploys and retires.
  - Show a red banner with two buttons:
    - **[Restore all]** restores every deleted path from asus `.stversions` (`POST /rest/folder/versions`), then unpauses. The restored files flow back to the PCs.
    - **[That was intended]** unpauses and releases the holds.
- If APPLICATIONS itself or its `.stfolder` is deleted, Syncthing stops the folder instead of propagating; the portal shows "folder stopped".
- Live apps never change without passing a deploy.

### 3.6 First PC and later PCs
- **First paired PC:** the asus workspace folders start empty, holding only the ignore files, with sendreceive on both sides, so everything flows home → asus.
- **Any later PC, or a re-join:**
  - The PC's folders are added as `receiveonly`.
  - After the first full sync, join.ps1 reads `/rest/db/localchanged` on that PC.
  - If the list is empty, the folder switches to sendreceive.
  - Otherwise it lists the differing files and asks once (the owner is at that PC): [S]erver copy wins (revert local) or [M]ine win (switch to sendreceive).
  - A stale PC therefore cannot resurrect deleted files that would then be deployed.

---

## 4. Deploy model

### 4.1 Principle
- The workspace is the source of truth for code.
- A live folder is a release copy, written only by the deployer's promote.
- Releases are kept in `ServerHub\releases\<id>\` (the last 5), so a rollback means promoting the previous release.

### 4.2 Registry (`hub/registry.py`, `hub/legacy.py`)
The registry scans:
- the first-level directories of `Cloud\Apps`, skipping names starting with `_` or `.` and reparse points;
- the root of folder "rt";
- each `Cloud\Extra\*`.

Legacy apps are matched by fingerprint, then by name. Final defaults in `hub.json["legacy"]`:
```json
{"reverse-trading":{"name":"Reverse Trading","fingerprint":["app/oanda.py","app/account.py","app/supervisor.py"],"not":["app/hanko.py"],
  "live":"C:\\Users\\princ\\OneDrive\\Desktop\\Reverse Trading APp\\Reverse Trading","port":8770,"health":"/api/status",
  "restart":"self","trades":true,"protected":true,"deploy":"ask","quiet_s":120,"import_check":"server",
  "test":["{python}","-m","unittest","discover","-s","tests"],"test_timeout_s":900,
  "guard":{"files":["app/engine.py","app/clientmode.py","tests/test_engine_guard.py"],
           "regex":{"app/oanda.py":"engine\\.try_begin_send\\([\\s\\S]*?urlopen\\([\\s\\S]*?engine\\.end_send\\(\\)"}},
  "fixer_lock":{"file":"data/crash-reports/fixing.lock","fresh_s":2100},"blackout_ny":[["16:50","17:50"]],
  "env_test":{"RT_DATA_DIR":"{stage_data}","RT_PORT":"18870"}},
 "hankotrade":{"name":"Hankotrade App","fingerprint":["app/hanko.py"],
  "live":"C:\\Users\\princ\\OneDrive\\Desktop\\APPLICATIONS\\Hankotrade App","port":8784,"health":"/api/status",
  "restart":"self","trades":true,"protected":true,"deploy":"auto","quiet_s":60,"import_check":"server",
  "test":["{python}","-m","unittest","discover","-s","tests"],"test_timeout_s":900,
  "guard":{"files":["app/engine.py","app/clientmode.py","tests/test_engine_guard.py"],
           "regex":{"app/hanko.py":"def confirm\\([\\s\\S]*?engine\\.try_begin_send\\(\\)[\\s\\S]*?_tickets\\.pop"}},
  "fixer_lock":{"file":"data/crash-reports/fixing.lock","fresh_s":2100},
  "env_test":{"RT_DATA_DIR":"{stage_data}","RT_PORT":"18884"}},
 "trading-view-copy":{"name":"Trading View Copy","fingerprint":["app/runner.py","app/layouts.py"],
  "live":"C:\\Users\\princ\\OneDrive\\Desktop\\APPLICATIONS\\Trading View Copy","port":8771,"health":"/api/status",
  "restart":"self","trades":false,"protected":true,"deploy":"auto","quiet_s":30,"import_check":"server",
  "test":["{python}","-m","unittest","discover","-s","tests"],"test_timeout_s":900,
  "fixer_lock":{"status_json":"data/autofix/status.json","key":"fixing"},
  "env_test":{"TVC_DATA_DIR":"{stage_data}","TVC_PORT":"18871","TVC_NO_THREADS":"1"}}}
```
- RT moves from `ask` to `auto` when `rt_auto_approved` is set (the owner's single yes, step L9).

**New apps** need `D\server-app.json`. A folder without one is files-only.
- The hub writes a guessed manifest to `_server\suggested\<slug>\server-app.json`.
- SERVER-APPS.md tells Claude Code on the PC to always write the manifest, so in practice no click is needed.
- Manifest schema (validated):
```json
{"schema":1,"id":"weather-board","name":"Weather Board","run":["{python}","server.py","--port","{port}"],
 "port":"auto","health":"/","headers":["X-WB"],"requirements":"requirements.txt","allow_source_build":false,
 "test":["{python}","-m","unittest","discover","-s","tests"],"import_check":null,
 "deploy":"auto","restart":"kill","trades":false,"protected":false}
```
- Field rules:
  - `id` matches `[a-z0-9-]{2,40}`; if absent, it is derived from the folder name and written back into the manifest once the file has been unchanged for 60 s.
  - `name` follows the launcher rule.
  - A fixed `port` must lie in 8800-8899 and be free.
  - `headers` never contains Cookie or Authorization.
  - `deploy` is auto, ask or off.
  - `restart` is kill or self.
  - `trades:true` forces ask mode and requires the guard pattern plus the owner's portal click "Allow this app to trade", which adds its live path to engine.json.

### 4.3 Classes
| Class | Apps | Default mode | Quiet | Gate tests | Restart | Health (all: GET 127.0.0.1:port with Host 127.0.0.1:port) |
|---|---|---|---|---|---|---|
| trading-live | RT | ask → auto after L9 | 120 s | full suite, network-blocked, BELOW_NORMAL | self (code watcher with drain) | 200; `started` after promote; `health.loop_age`<60; `jobs.prices` true; `stale` false; `engine.is_engine` true |
| trading-demo | Hanko | auto | 60 s | full suite | self (watcher with drain + import check) | 200; `started` after promote; `engine.is_engine` true |
| read-only | TVC | auto | 30 s | full suite (`test_practice` skipped under HUB_STAGING) | self | 200; `started` after promote |
| new web app | manifest | manifest (auto) | 20 s | manifest `test` if given | kill (taskkill the pid on the port; the launcher restarts it); a venv change rewrites `cmd` instead | status < 500 within 90 s |
| new trading app | manifest + `trades:true` | ask | 120 s | `test` required, including `tests/test_engine_guard.py` | as manifest | + `engine.is_engine` true |

If only `web/` changed: 200 and a newer `web_version`. If only tests or docs changed: 200.

### 4.4 Pipeline (`hub/deploy.py`; one deploy at a time, FIFO; each gate re-checked every 5 s; an unmet gate shows "waiting (reason)")
**Trigger:**
- `ItemFinished`, `LocalIndexUpdated` or `RemoteChangeDetected` for "apps", "rt" or "app-*". The first path component names the app, which is marked dirty with a time.
- A hash rescan every 5 minutes.
- The portal or CLI "Deploy now" (skips gate 2 only).

**Gates, in order:**
1. **Hold:**
   - no `D\.deploy-hold`. It is never auto-removed; after 12 h it shows amber "stale hold".
   - no portal hold; mode is not off; mode ask waits for the button.
   - app not in bootstrap observe-only; no mass-delete hold.
2. **Quiet:** no change for `quiet_s`. The quiet period is skipped if `D\.deploy-request.json` exists with an mtime later than every other file change in D (Claude's optional "change finished" signal).
3. **Sync complete:**
   - the folder state is idle;
   - `GET /rest/db/status?folder=` shows `needFiles==0`, `needDeletes==0` and `pullErrors==0`;
   - there are no `~syncthing~*.tmp` files under D;
   - the device that made the last change (`modifiedBy`) is connected, or has been disconnected for more than 10 minutes.
4. **No conflicts:** no `*.sync-conflict-*` under D.
5. **Snapshot:**
   - Record the folder `sequence`.
   - Copy D (ignore matcher plus deploy filter) to `stage\<deploy-id>\<D>`. That parent holds nothing else, so no sibling junction exists and no key can be borrowed.
   - Re-read `sequence`. If it changed, discard the stage and go back to gate 2.
   - sha256 every file into a candidate manifest. If it equals the current release manifest, stop: nothing to do.
6. **Mass-change guard ("needs your OK"):** the deploy is held if any of these is true:
   - it would delete more than 25% of the release's files, or more than 50 files;
   - the entry point (`server.py` or the `run` target) is missing;
   - for `trades:true` apps, a `guard.files` entry is missing or a `guard.regex` does not match.
7. **Fixer and back-port:**
   - Wait while the fixer lock is fresh.
   - If the live code differs from the release manifest, run the back-port (4.7) first and restart from gate 2.
8. **Static checks:**
   - `python -m compileall -q -j 0` on the stage.
   - If `import_check` is set: `python -c "import server"` in the stage with the test environment.
9. **Engine pre-check** (`trades:true`):
   - In the stage directory, with a CLEAN environment (no RT_*/TVC_*/HUB_STAGING), run `python -m app.engine check --root "<live>"`.
   - stdout must be JSON with `"mode":"engine"`. This proves that the live app, started by an S4U task, will find the marker.
10. **Tests:**
    - First write `<live>\data\deploying.lock` = `{"by":"server-hub","deploy":"<id>","pid":<n>,"at":<epoch>}` and touch it every 30 s until gate 13 ends. Crashfix and autofix do not start while it is fresh, and code watchers wait for it.
    - Environment: `HUB_STAGING=1`, the app's `env_test` (`{stage_data}` = `stage\<id>\_data`), and `LOCALAPPDATA`, `APPDATA`, `TEMP` and `TMP` pointing at `stage\<id>\_localappdata`, `_appdata` and `_tmp`.
    - Network block: `HTTP_PROXY=HTTPS_PROXY=http://127.0.0.1:9`, `NO_PROXY=127.0.0.1,localhost`. This is best-effort (it blocks urllib only). The real protection is that no token and no `data/` exist in the stage, the copy is in test mode, and the guard holds.
    - Process: `creationflags = BELOW_NORMAL_PRIORITY_CLASS (0x4000) | CREATE_NO_WINDOW`; timeout `test_timeout_s`; on timeout, kill the process tree.
    - If the tests fail while a fixer or ramwatch run overlapped (RT tests bind 8798/8799), retry once.
11. **Disk:** at least 3 GB free and more than 3× the app's size.
12. **Blackout:** RT is never promoted 16:50-17:50 New York time. `hub/nytime.py` implements the US DST rule (second Sunday of March 02:00 to first Sunday of November 02:00); Windows Python has no tzdata.
13. **Promote** (journaled in `state\journal\<deploy-id>.json` before the first write; on hub start, unfinished journals are completed or rolled back):
    1. Copy the stage to `releases\<id>\<rel>`.
    2. For each new or changed file, write it to `ServerHub\tmp\promote\<deploy-id>\...` (same volume C:, **outside the live tree**).
       - Set its mtime: files under `web/` get the live folder's current `_web_version` (the max mtime under `web/`); all others get now.
       - Then `os.replace` it into live, retrying up to 10 s on PermissionError.
    3. Delete only paths that are in the previous release manifest and not in the new one, and never protected paths.
    4. If anything under `web/` changed or was deleted, `os.utime(web/index.html)` as the very last write. Open pages swap once, after everything is in place.
    5. Restart:
       - `self`: nothing. The app's own watcher restarts it after its quiet time, compile/import check, deploying.lock and drain.
       - `kill`: `taskkill /T /F` the pid listening on the port (netstat). The launcher restarts it within about 5-10 s.
       - venv changed: rewrite the apps.json `cmd`.
14. **Health** (window 180 s for RT, 90 s for others; RT/Hanko/TVC are never force-restarted):
    - "Waiting for the app to take the new code" (busy, fixer or in-flight) is not a failure. It alerts after 15 minutes.
    - Then remove `deploying.lock`. It is removed immediately for apps with `restart:self`, because their watchers wait on it; the health window starts at removal.
15. **Crash-loop watch** (10 minutes after a successful health check): roll back if `data/supervisor.json.restarts` rises by 3 or more, or the app does not answer for more than 120 s.
16. **Rollback:**
    - Promote the previous release by the same procedure and record `rolled_back` with the test output and the app log tail.
    - Auto-deploy for that app is then held until the workspace changes again.
    - A new app with no previous release is set `enabled:false` in apps.json after 3 failed starts.
    - If the rollback is also unhealthy: all deploys are held and a red alarm is shown.
17. **Record:**
    - Append to `state\deploys.jsonl`; update `state\apps\<id>.json` and `state\manifests\<id>\<rel>.json`.
    - Write `logs\deploys\<id>\<deploy-id>.txt`.
    - Write `_server\apps\<id>.json`, `_server\logs\<id>-last.txt` (≤200 KB, gates and test output only, never app logs or `data/`), `_server\status.json` and `_server\STATUS.md`.
    - Delete the stage; keep 5 releases.

Deploy record:
```json
{"id":"20261206-141500-ab12","app":"reverse-trading","trigger":"sync|manual|backport|bootstrap|rollback","at":1765030500,
 "changed":["app/core.py"],"deleted":[],"steps":[{"name":"compile","ok":true,"s":1.1},{"name":"tests","ok":true,"s":83.4}],
 "result":"deployed|blocked|held|rolled_back|waiting","error":"","release":"r-20261206-141500-ab12"}
```

### 4.5 New apps: first deploy, ports, dependencies, apps.json
- **Live folder:** `C:\Users\princ\ServerApps\<id>\`. It is created on the first deploy and kept across renames.
- **Port:** the manifest port, or the first port in 8800-8899 that is not reserved, not used by another app, and where both port and port+1000 are free.
  - A gateway listener already on port+1000 counts as free when its pid equals the pid listening on 9770; that is the gateway's own leftover listener.
  - The port is stored once in `state\apps\<id>.json`.
- **Dependencies** (`deps_auto_install=true`; the rulebook already treats asking for an app as covering its dependencies):
  - venv: `<live>\.venv-<sha8(requirements.txt + python version)>` built with `python -m venv`.
  - Install: `.venv-x\Scripts\python.exe -m pip install --disable-pip-version-check --no-input --only-binary=:all: -r requirements.txt`, with a 900 s timeout; output goes to the deploy log.
  - Without `allow_source_build` a missing wheel blocks with "package X needs a source build; set allow_source_build or ask Claude".
  - The venv is built before the tests, and the tests use it.
  - The previous venv is kept until the next successful deploy.
  - Node apps: "needs Node.js on the server (one-time install, your OK)".
- **apps.json** (`hub/launcherio.py`): atomic replace (temp file in the same directory + `os.replace`, no BOM); re-read immediately before the write; other entries are preserved; verified after the write.
  ```json
  {"name":"Weather Board","folder":"C:\\Users\\princ\\ServerApps\\weather-board","port":8800,
   "cmd":["C:\\Users\\princ\\ServerApps\\weather-board\\.venv-3f2a9c1d\\Scripts\\python.exe","server.py","--port","{port}"],
   "headers":["X-WB"],"enabled":true,"managed_by":"server-hub","app_id":"weather-board"}
  ```
  - The gateway opens 9800 within 5 s; the launcher starts the app within about 5 s and publishes `http://asus:8800/` within 60 s.
- **Delete or rename:**
  - When the folder disappears, the app is "missing" for 10 minutes.
  - If a folder with the same manifest `id` appears, it was a rename: keep the port and live folder and update the name.
  - Otherwise retire it: remove the apps.json entry (the launcher stops and unpublishes it), wait 30 s, then move the live folder (with `data` and the venv) to `ServerHub\retired\<id>-<stamp>`.
  - Retired folders are **never auto-deleted**. The portal shows their size and offers [Restore] and [Delete permanently] (the owner's click is the consent).
  - Never for `protected` apps, RT, Hanko or TVC (those show "missing on PC, still running"), and never during a mass-delete hold.

### 4.6 Bootstrap of RT, Hanko and TVC (`hub/bootstrap.py`)
- `hub.py init` hashes each live app: the baseline.
- After the first full sync of "apps" (or "rt"), per legacy app:
  - **workspace == live:** done, no click.
  - **no copy on the PC:** seed the workspace from live, no click.
  - **they differ:** state `needs_choice`, and the app is observe-only (no deploy, no back-port). The portal lists files only-server, only-PC and differing (with diffs), and suggests the newer side by mtime. The owner chooses once per app:
    - **[PC copy is newer]:** export the server-only and differing server files to `_server\bootstrap\<id>-<stamp>\server\` (synced, so Claude on home-pc can merge any needed server fixes), then run a normal deploy through all gates.
    - **[Server copy is newer]:** export the PC's differing files to `_server\bootstrap\<id>-<stamp>\home\`, then write the live code into the workspace; the PC's old copies go to its trashcan.
  - The choice can also be made with the CLI: `hub.py bootstrap <id> pc|server`.
- There is **no per-file merge**.
- The guarded code (U1-U3) is applied only AFTER this choice, onto the winning code (L7).

### 4.7 Server edits flow back (`hub/backport.py`; every 30 s, and when a fixer lock disappears)
For each live app, compare the live code (deploy exclusions, plus `data/` and `.venv*`) with the current release manifest. For each difference, after no fixer lock has been fresh and the file has been unchanged for 30 s:

| Live state | Action |
|---|---|
| Changed; the workspace file still equals the release version | Run the secret scan. If clean: write live → workspace (temp in `ServerHub\tmp` + `os.replace`), and make a back-port pseudo-release, so the manifest equals live and nothing redeploys. |
| Changed; the workspace changed too | Copy the server version to `_server\conflicts\<id>\<stamp>\<relpath>` plus `NOTE.txt`, and show it on the portal. The PC's version wins at the next deploy. SERVER-APPS.md tells Claude to merge from `_server\conflicts`. |
| Changed back to the content of an earlier release (a fixer `restore()`) | Revert: re-apply the current release file to live. Never sent back. |
| Deleted in live | Re-apply from the release. **Deletions never flow back.** |
| New untracked file | Copied to the workspace only if all of these hold: code extension (`.py .js .mjs .css .html .json .md .txt .bat .ps1 .toml .cfg .ini .svg`), ≤1 MB, not ignored, secret scan clean. Otherwise it is only reported. |

- **Secret scan** (`hub/secretscan.py`). The file is held and an alarm raised, and nothing is copied, if it matches `[0-9a-f]{32}-[0-9a-f]{32}`, `-----BEGIN`, `Bearer [A-Za-z0-9._~+/=-]{20,}`, `sk-[A-Za-z0-9_-]{20,}`, `xox[abpr]-[A-Za-z0-9-]{10,}`, `AKIA[0-9A-Z]{16}` or `"(access|refresh)_token"\s*:\s*"[^"]{16,}"`, or if its name is in the mandatory secret list.
- **Covers:** RT crashfix (`claude -p`), RT ramwatch `apply()`, TVC autofix and chat "code" actions, and hand edits by the remote Claude. The rulebook (U8) tells the remote Claude to edit `C:\Users\princ\Cloud\Apps\<App>`, never live.

### 4.8 Status files in the synced tree (`hub/statusout.py`)
- `_server\status.json`: all apps, Syncthing state, alarms.
- `_server\STATUS.md`: plain text, newest first.
- `_server\apps\<id>.json`:
```json
{"app":"weather-board","name":"Weather Board","state":"live|waiting|testing|blocked|held|rolled_back|needs_manifest|needs_choice|missing|retired",
 "reason":"","release":"r-...","at":"2026-12-06 14:15:02","url":"http://asus:8800/",
 "last_deploy":{"result":"deployed","changed":3,"tests":"14 passed","log":"_server/logs/weather-board-last.txt"}}
```

---

## 5. Single engine, client mode, shared preferences

### 5.1 Marker and modes
`engine.json` is written by `hub.py init`. Only U4's `engine_marker.py` writes it. It is never synced.
```json
{"schema":1,"enabled":true,"machine":"asus","machine_guid":"<HKLM\\SOFTWARE\\Microsoft\\Cryptography MachineGuid>",
 "apps":{"reverse-trading":"C:\\Users\\princ\\OneDrive\\Desktop\\Reverse Trading APp\\Reverse Trading",
         "hankotrade":"C:\\Users\\princ\\OneDrive\\Desktop\\APPLICATIONS\\Hankotrade App",
         "trading-view-copy":"C:\\Users\\princ\\OneDrive\\Desktop\\APPLICATIONS\\Trading View Copy"},
 "clientid_lookup_verified":false,"created":"2026-12-..","enabled_at":"2026-12-.."}
```
- The marker is found at `Path(os.environ.get("USERPROFILE") or Path.home())/"ServerHub"/"engine.json"`. There is no environment override.
- The GUID is read with winreg `KEY_READ|KEY_WOW64_64KEY`, which needs no admin. It survives renames; the Windows name is DESKTOP-J138BD5.
- Paths are compared with `os.path.normcase(os.path.realpath(...))`, so junctions resolve.
- A PC's client file, written by join.ps1, is `%USERPROFILE%\HubClient\client.json` = `{"schema":1,"server":"asus","server_fqdn":"asus.taila43958.ts.net","hub":"http://asus:8790/","files_root":"C:\\Users\\<u>\\Cloud"}`.

**Pure evaluator** (identical logic in each app's `app/engine.py`; `TEST_VARS` is `("RT_DATA_DIR","RT_PORT","HUB_STAGING")` for RT and Hanko, `("TVC_DATA_DIR","TVC_PORT","HUB_STAGING")` for TVC):
```python
def evaluate(marker, guid, root, env, app_id, client) -> tuple[str, str]:
    if any(env.get(v) for v in TEST_VARS):
        return "test", "test or development copy (its own data folder or port)"
    m = marker if isinstance(marker, dict) else None
    if m and guid and str(m.get("machine_guid", "")).lower() == guid.lower():
        want = (m.get("apps") or {}).get(app_id)
        if not want or _norm(want) != _norm(root):
            return "other-copy", "this folder is not the live copy on the server"
        if m.get("enabled") is False:
            return "standby", "the engine is switched off in engine.json"
        return "engine", "engine"
    if isinstance(client, dict):
        return "client", f"this PC is a screen; the engine runs on {client.get('server') or 'asus'}"
    return "unknown", "no valid engine marker on this computer"
```

| Mode | Where it arises | Behaviour |
|---|---|---|
| engine | the live folder on asus | full app; may send |
| standby | asus, marker `enabled:false` (engine move) | full app, view-only, alarm |
| other-copy | asus, another folder (workspace, release, rehearsal) | refuses to start (exit 0, stop flag); never binds or replaces the port |
| client | any PC with client.json | local redirector only (5.4); no `data/`, no engine |
| unknown | no marker match and no client.json (for example a broken marker on asus) | full app, **view-only**, loud alarm, **no redirect** (this fixes the redirect loop); re-evaluated every 5 s, so it heals itself when the marker reads again |
| test | test, dev and staging copies | full app; sends refused except the practice host with `RT_ALLOW_PRACTICE_WRITES=1` |

Note: `mode()` is cached for 5 s, is re-read when the marker or client file mtime changes, and returns "unknown" on any exception (fail closed).

**`app/engine.py` API** (RT and Hanko; TVC keeps only the mode functions). It imports nothing from `app.*`.
```
APP_ID, TEST_VARS, ROOT
marker_path(), client_path(), evaluate(...), mode(), status() -> {"is_engine","mode","why","machine","app_id","inflight","draining"}
is_engine(), blocks_writes() (mode in {"unknown","standby"}), refusal_text(), other_copy_text()
may_send(practice=False): not draining and not drain_requested() and (mode=="engine" or (mode=="test" and practice and RT_ALLOW_PRACTICE_WRITES=="1"))
try_begin_send(practice=False) -> bool (atomic: check + inflight += 1 under one lock); end_send(); inflight()
begin_drain(); end_drain(); wait_idle(timeout) -> bool; drain_requested() (<data>/drain-requested exists; stat cached 1 s); clear_drain_flag()
server_url(suffix) from client.json (default "http://asus"), lookup_verified() (marker "clientid_lookup_verified" is True)
CLI: python -m app.engine status | check --root <dir> | claim --i-checked-asus-is-off
```
The data directory is `Path(os.environ.get("RT_DATA_DIR") or ROOT/"data")` (TVC: `TVC_DATA_DIR`).

**Fail-closed is NOT harmless, so these skip semantics are mandatory:**
- the guard raises `SendRefused`;
- every automatic writer is gated on `may_send()` and treats a refusal as "skip, keep state, do not count";
- a runtime marker failure raises the hub alarm and (with U9) stops the gateway heartbeat.

### 5.2 Reverse Trading patches (U1)
All are against the current asus files.

**`app/oanda.py`**
- After line 13: `from . import engine`
- In `class OandaError` (57): add the class attribute `unsure = False   # True: a write may have reached OANDA`.
- After line 61:
```python
class SendRefused(OandaError):
    """The one-engine guard (app/engine.py) refused: nothing was sent. Automatic senders skip and keep their state."""
    def __init__(self, why: str):
        super().__init__(0, why)


def _net_error(reason) -> OandaError:
    """A write that failed on the way. It may have reached OANDA unless the connection was refused or the host unknown."""
    import socket
    err = OandaError(0, f"network error: {reason}")
    err.unsure = not isinstance(reason, (ConnectionRefusedError, socket.gaierror))
    return err
```
- Replace lines 80-89 (everything after the GET return at 79):
```python
        if not engine.try_begin_send(practice=self.env == "practice"):   # one engine (app/engine.py): before anything is sent
            raise SendRefused(engine.refusal_text())
        try:
            url = HOSTS[self.env] + path
            data = json.dumps(body).encode() if body is not None else None
            req = urllib.request.Request(url, data=data, method=method, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    return json.loads(resp.read() or b"{}")
            except urllib.error.HTTPError as e:
                raise OandaError(e.code, _error_text(e.read())) from None
            except urllib.error.URLError as e:
                raise _net_error(e.reason) from None
            except (OSError, http.client.HTTPException, ValueError) as e:   # timeout / cut mid-reply: may have arrived
                raise _net_error(e) from None
        finally:
            engine.end_send()
```
- Build check: `_get` (91+) raises `OandaError` with status 404 for an unknown trade. `_check_unsure` relies on it.

**`app/account.py`**
- After line 22: `from . import engine` and `from .oanda import OandaError, SendRefused`.
- In `__init__`, after 251: `self._unsure_checked = 0.0` and `self._refused_said: dict[str, float] = {}`.
- `fire_held`:
  - after line 747 (`return` while in rollover), insert `self._check_unsure()`;
  - line 752 becomes `if not o.get("held") or o.get("paused") or o.get("firing") or o.get("unsure"):`.
- `_fire`: replace the except block at lines 799-809 with:
```python
        except Exception as e:
            refused = isinstance(e, SendRefused)                                   # not the engine / restarting: nothing sent
            unsure = getattr(e, "unsure", False) and logic.on("unsure_orders")     # it may have opened at OANDA
            with self.lock:
                o.pop("firing", None)
                if unsure:
                    o["unsure"] = time.time()
                elif not refused:
                    o["fire_errors"] = o.get("fire_errors", 0) + 1
                give_up = not refused and not unsure and o.get("fire_errors", 0) >= FIRE_TRIES
                if give_up and o in self.s["orders"]:
                    self.s["orders"].remove(o)
                self.save()
            if refused:
                if time.time() - self._refused_said.get(o["id"], 0) > 600:
                    self._refused_said[o["id"]] = time.time()
                    self.log("warn", f"order #{o['id']} {inst}: the candle reached it but {e.message}; it keeps waiting", o["id"])
                return
            self.log("error", f"order #{o['id']} {inst}: the candle reached it but the trade could not be opened: {e}"
                     + (" - it may have opened at OANDA, so it is not sent again; the app is asking OANDA" if unsure
                        else " - the order was removed" if give_up else " - trying again"), o["id"])
            return
```
- New method after line 820 (end of `_fire`):
```python
    def _check_unsure(self) -> None:
        """Orders whose send may have reached OANDA (_fire): ask OANDA (a read) whether their trade opened."""
        now = time.time()
        if now - self._unsure_checked < 10:
            return
        self._unsure_checked = now
        c = self.client_fn()
        if c is None:
            return
        for o in [o for o in list(self.s["orders"]) if o.get("unsure")]:
            try:
                tr = c.get_trade("@" + client_id(o["id"]))
            except OandaError as e:
                if e.status == 404 and engine.lookup_verified() and now - o["unsure"] >= 60:
                    with self.lock:
                        o.pop("unsure", None)
                        self.save()
                    self.log("info", f"order #{o['id']}: OANDA has no trade for it, so it did not open; it waits for "
                                     "the candle again", o["id"])
                continue
            except Exception:
                continue
            with self.lock:
                if o not in self.s["orders"]:
                    continue
                self.s["orders"].remove(o)
                self.save()
            self._add_trade(o["id"], o["instrument"], o["units"], float(tr["price"]), _f(tr.get("openTime")) or now,
                            tr["id"], tp=o.get("tp"), sl=o.get("sl"), sl_live=o.get("sl_live"), mode=mode_of(o))
            self.log("info", f"order #{o['id']}: OANDA confirms its trade opened (live trade {tr['id']}); recorded", o["id"])
            self._cancel_siblings(o)

    def unsure_count(self) -> int:
        return sum(1 for o in self.s["orders"] if o.get("unsure"))
```
- `poll`, line 483: `for o in (exits if engine.may_send() else []):`
- `_pause`, after 847: `if not engine.may_send(): return` (the pause is retried next second; nothing is half-paused).
- `_resume`, after 869: `if not engine.may_send(): return   # stay paused and in the rollover; retried every second`.
- `confirm`, replace lines 918-920 with:
```python
        o = self.order(app_id)
        if o is not None and o.get("unsure"):          # you checked OANDA and put it back (My logic: unsure_orders)
            with self.lock:
                o.pop("unsure", None)
                self.save()
            self.log("info", f"order #{app_id}: you put it back; it waits for the candle again", app_id)
            return
        if o is None or not o.get("paused"):
            raise AccountError(f"order #{app_id} is not paused")
```

**`app/core.py`** (add `from . import engine` next to the existing package imports)
- Before line 122 (start of `update_settings`):
```python
        if (body.get("live_token") or body.get("live_account")) and engine.blocks_writes():
            raise RuntimeError("this copy is not the trading engine: the live token is saved only on the server")
```
- `_loop`:
  - after line 172, insert `w = engine.may_send()                 # one engine: a copy that may not send skips every automatic write`;
  - lines 180-183 are wrapped in `if w:`;
  - line 184 becomes `if fresh and w:`; line 191 becomes `if fresh and w:`;
  - line 200 becomes `if (w and not logic.on("outside_trades") and self.account.ready`.
- `busy` (285): `return getattr(self, "_acting", 0) > 0 or engine.inflight() > 0`.

**`app/supervisor.py`** (add `engine` to the top `from app import ...` line)
- New constant and function after `_adopt` (after 237):
```python
DRAIN_FLAG = "drain-requested"   # app/engine.py: while it exists the server starts no new order


def _drain_child(wait: float) -> None:
    """Before ending the server: ask it to start no new order, and wait (at most `wait` s) until none is being sent."""
    try:
        (store.data_dir() / DRAIN_FLAG).write_text(str(time.time()), encoding="utf-8")
    except OSError:
        return
    end = time.time() + wait
    while time.time() < end:
        s = _status(3)
        if s is None or not int((s.get("engine") or {}).get("inflight") or 0):
            return
        time.sleep(0.5)
```
- `run()`, before 242: `if engine.mode() in ("client", "other-copy"): return 0`.
- Before the `taskkill` at 278: `_drain_child(15)`. Before the `taskkill` at 286: `_drain_child(5)`.
- Line 314 becomes:
```python
    if int(state().get("pid") or 0) == os.getpid():
        _write_state(pid=0, child=0, stopped=time.time())
    else:                                       # a newer supervisor took over: leave its pid and child alone
        _write_state(stopped_other=time.time())
```
- `start()`, before 320 (so client mode never creates `data/`):
```python
    mode = engine.mode()
    if mode == "other-copy":
        print(engine.other_copy_text())
        return 0
    if mode == "client":
        from app import clientmode
        return clientmode.start_from_supervisor(open_browser)
```
- `start()`, after 320:
```python
    if not running_pid() and _answering(3):     # already running (maybe in session 0, which this shell cannot see)
        print(f"Reverse Trading is already running at {url()}")
        if open_browser:
            webbrowser.open(url())
        return 0
```
- `stop()`, before 351: `if engine.mode() == "client": from app import clientmode; return clientmode.stop_local()`.
- Note: on asus the supervisor processes started at boot keep their old code in memory until the next reboot. That is acceptable, because all the server-side protections live in the server process.

**`server.py`**
- Before line 78:
```python
if "--dev" in sys.argv:          # a safe development copy: own data folder and port; never the engine (app/engine.py)
    os.environ.setdefault("RT_DATA_DIR", str(Path(os.environ.get("USERPROFILE") or Path.home()) / "AppDev" / "Reverse Trading" / "data"))
    os.environ.setdefault("RT_PORT", "18770")
```
- Line 81: `from app import crashfix, engine, instruments, logic, news, panels, prefs, ramwatch, sections, store  # noqa: E402`.
- After line 108: the helpers `_deploying()` (true while `<data>/deploying.lock` is under 600 s old), `_stop_flag_if_data()` (writes `<data>/stop-requested` only if the data directory already exists), and the order de-duplication:
```python
_ONCE: dict = {}                 # client_key -> (time, result | _PENDING | ("unsure", message))
_ONCE_LOCK = threading.Lock()
_PENDING = object()


def _once(b: dict, fn):
    """One send per client_key (the page sends one per order click): a double click or a retry is not a second order."""
    key = str(b.get("client_key") or "")[:64]
    if not key:
        return fn()
    now = time.time()
    with _ONCE_LOCK:
        for k in [k for k, (t, _) in _ONCE.items() if now - t > 120]:
            del _ONCE[k]
        if key in _ONCE:
            res = _ONCE[key][1]
            if res is _PENDING:
                raise RuntimeError("this order is already being sent")
            if isinstance(res, tuple) and res and res[0] == "unsure":
                raise RuntimeError(f"the first try may have reached OANDA ({res[1]}); check the Positions tab first")
            return res
        _ONCE[key] = (now, _PENDING)
    try:
        res = fn()
    except Exception as e:
        with _ONCE_LOCK:
            if getattr(e, "unsure", False):
                _ONCE[key] = (now, ("unsure", str(e)))
            else:
                _ONCE.pop(key, None)
        raise
    with _ONCE_LOCK:
        _ONCE[key] = (now, res)
    return res
```
- `_watch_code_loop`, after 245 (after the `crashfix.fixing()` check):
```python
        if _deploying():                             # Server Hub is putting a new version in place: wait for it
            continue
        engine.begin_drain()                         # from here no new order may start (they wait; nothing is lost)
        if not engine.wait_idle(30):
            engine.end_drain()                       # still sending after 30 s: try again on the next round
            continue
```
- `route`: before 341, insert `r = prefs.handle(method, path, q, b)` then `if r is not None: return r`.
- The status dict at 342-346 gains (two lines, in this order):
```python
                    "engine": dict(engine.status(), unsure=app.account.unsure_count()),
                    "stamps": prefs.stamps(q, notes_file=_notes_file)}
```
- Before 398 (the first POST route):
```python
    if logic.on("one_engine") and engine.blocks_writes() and (
            path.startswith("/api/demo/") or path in ("/api/settings", "/api/logic", "/api/bypair/reset")):
        raise RuntimeError(f"{engine.refusal_text()} (view-only copy)")
```
- Line 411: `res = _once(b, lambda: app.demo_action(app.account.place, ...same args...))`.
- Line 418: `new_id = _once(b, lambda: app.demo_action(app.account.reverse, tid, app.quotes()))`.
- `_main`, before 578:
```python
    mode = engine.mode()
    if mode == "other-copy":                     # e.g. the Server Hub workspace on the server: never a second engine
        print(engine.other_copy_text())
        _stop_flag_if_data()
        sys.stdout.flush()
        os._exit(0)
    if mode == "client":                         # another PC: a small local page that sends you to the server's copy
        from app import clientmode
        code = clientmode.serve(replace=_replace_running_copy)
        sys.stdout.flush()
        os._exit(code)
```
- In the bind-failure branch, before line 583:
```python
        if mode == "engine" and not os.environ.get("RT_SUPERVISOR_PID"):
            print(f"Reverse Trading already runs on this server: {url}. Nothing was started.")
            os._exit(0)
```
- After 588 (`SRV = srv`): `engine.clear_drain_flag()`.
- **No exit code 5 exists anywhere.** This is the fix for the old-supervisor crash loop.

**`app/logic.py`**
- Line 24: the `live` tuple becomes `("outside_trades", "ask_first", "one_engine", "unsure_orders")`.
- Append to ITEMS (before its closing `]` above `IDS` at 296):
```python
    _r("safety", "one_engine", "2026-12-06", "Only the server places orders",
       "Orders, closes and TP/SL changes are sent to OANDA only by the copy of this app on the home server (asus). A copy "
       "opened on any other computer is a screen for the server: it shows the same account and settings but sends "
       "nothing. This rule has no switch, because turning it off would let two copies place every order twice."),
    _r("safety", "unsure_orders", "2026-12-06", "An order that may have been sent is never sent twice",
       "If the connection drops while a waiting order is being opened, the app cannot know whether the trade opened, so "
       "it marks the order unsure and does not send it again. It asks OANDA every 10 seconds and records the trade if it "
       "opened; Put back lets it wait for the candle again. This rule has no switch, because sending it again could "
       "open the trade twice."),
```
- After 296: `LOCKED = {"one_engine", "unsure_orders"}   # safety rules with no switch (they stop double orders)`.
- `on` (318): `if rule in LOCKED: return True`.
- `set_on`, after 324: `if rule in LOCKED: raise ValueError(f"\"{title(rule)}\" is a locked safety rule: it has no switch")`.
- `payload` (341): `items.append(dict(it, on=True if it["id"] in LOCKED else value, locked=it["id"] in LOCKED))`.
- **Owner item:** these two locked items are the only rules without a working switch (the owner's My-logic rule asks for switches).

**`app/crashfix.py`** (import `engine`)
- `enabled` (55): `... and logic.on("autofix") and engine.is_engine()`.
- Line 111: `if not enabled() or fixing() or _deploying():`, with `_deploying()` defined as in `server.py`.
- PROMPT, after line 150: `- Never change app/engine.py, app/clientmode.py, the engine lines in app/oanda.py (engine.try_begin_send / engine.end_send) or the SendRefused / unsure handling in app/account.py.`
- `run_fix`, right after `try:` at 214: `if not engine.is_engine(): result["outcome"] = "not run: this copy is not the trading engine"; return result`. This covers a fixer process launched by an old in-memory supervisor on a PC.
- After 239, insert `broken = _guard_broken(changed)`; line 242 becomes `elif ok and not broken:`; in the else-branch the outcome text is `"fix undone: it changed the one-engine guard"` when `broken`. The new helper:
```python
GUARD_FILES = ("app/engine.py", "app/clientmode.py")


def _guard_broken(changed: list[str]) -> bool:
    if any(c in GUARD_FILES for c in changed):
        return True
    src = (ROOT / "app" / "oanda.py").read_text(encoding="utf-8")
    return "engine.try_begin_send(" not in src or "engine.end_send()" not in src
```

**`app/ramwatch.py`**
- Line 71: add `"web/js/prefs.js"` to `WEB_JS_NEVER`.
- Line 102: `return logic.on("ram_watch") and engine.is_engine()`.
- The `ALLOWED` allowlist (68-69) already excludes `engine.py`, `oanda.py` and `account.py`.

**New `app/clientmode.py`** (constants at the top: `APP_ID="reverse-trading"`, `DEFAULT_PORT=8770`, `PORT_ENV="RT_CLIENT_PORT"`, `WRITE_HEADER="X-RT"`, `SUFFIX=""`, `CALLBACK=None`):
- `serve(port=None, replace=None) -> int`: bind 127.0.0.1:port with `SO_EXCLUSIVEADDRUSE`.
  - If the port is busy and the holder's `/api/status` has `"mirror"` but no `"client_mode"` (an old full engine on this PC), call `replace(url)` and retry. If it still fails, call `_stop_flag_if_data()` and return 0.
  - `GET /api/status` →
    ```json
    {"mirror":{},"client_mode":true,
     "engine":{"is_engine":false,"mode":"client","why":"...","inflight":0},
     "health":{"loop_age":0,"jobs":{"prices":true,"news":true}},
     "started":<t>,"server_url":"http://asus/","server_reachable":<bool>}
    ```
    This keeps OLD in-memory supervisors satisfied, so they neither crash-loop nor start `claude -p`.
  - Other `GET`s → 302 to `server_url + path + query` when the server is reachable (checked every 10 s through `<server>/api/status`, 3 s timeout); otherwise a local page: "The server (asus) can't be reached. Only the server places orders; nothing runs here. Open trades keep their TP/SL at OANDA. Retrying…" with a 10 s auto-refresh.
  - `POST /api/shutdown` with `WRITE_HEADER: 1` and a local Host → exit 0 (used by stop.bat and `_replace_running_copy`).
  - Every other `POST` → `409 {"error":"This PC is not the trading server; nothing was sent. Open <server_url>"}`.
- `start_from_supervisor(open_browser) -> int`:
  - prints "This PC is a screen for Reverse Trading; orders are placed only by <server>";
  - if 127.0.0.1:port is not answering, `supervisor.launch_detached("app.clientmode", "serve")` (lazy import);
  - opens `server_url` (or the local page if the server is unreachable) unless `--no-browser`;
  - returns 0. Nothing in `data/` is created.
- `stop_local()` POSTs `/api/shutdown` to the local redirector.
- `main()` handles `python -m app.clientmode serve`.
- The redirector binds the port from `PORT_ENV` or `DEFAULT_PORT`; `RT_PORT` would make the copy a test copy.

**Other RT files**
- `.claude/launch.json` becomes `{"version":"0.0.1","configurations":[{"name":"Reverse Trading (dev copy)","runtimeExecutable":"python","runtimeArgs":["server.py","--dev","--no-browser"],"port":18770}]}`.
- New `dev.bat`: `@echo off` / `cd /d "%~dp0"` / `python server.py --dev`.
- `CLAUDE.md` adds a section "One engine and the Server Hub" covering: edit in the workspace or on home-pc; dev copies via `--dev`; never touch the guard; the locked items.

### 5.3 Hankotrade and TVC patches (U2)
**Hanko**
- `app/engine.py`: same API as RT, with `APP_ID="hankotrade"`. It must not contain "8770" or "ReverseTrading" (`tests/test_separate.py:47-50`).
- `app/clientmode.py`: `DEFAULT_PORT=8784`, `PORT_ENV="HANKO_CLIENT_PORT"`, `SUFFIX=":8784"`, and `CALLBACK="/hanko/callback"`: `GET /hanko/callback?<q>` → 302 to `http://<server>:8784/hanko/callback?<q>`. ActTrader's fixed `127.0.0.1` return address therefore finishes on asus. This is unverified, with a fallback (11).
- `app/hanko.py`:
  - `_orders_on` (435): `if not engine.is_engine() and engine.mode() != "test": raise HankoError(engine.refusal_text())`.
  - `confirm`: right after 535 `_orders_on()`, insert `if not engine.try_begin_send(): raise HankoError(engine.refusal_text())` and wrap lines 536-563 in `try: ... finally: engine.end_send()`. The ticket is therefore not used up when the send is refused.
  - `connect` (573) and `finish` (591): `if not engine.is_engine(): raise HankoError(engine.refusal_text())` (finish returns the text).
- `app/core.py`: line 68 starts `hanko.watch` only `if engine.is_engine()`; `busy` (272-274) adds `or engine.inflight() > 0`.
- `server.py`:
  - `--dev` block (RT_PORT 18784, AppDev\Hankotrade App\data) before the `__main__` log start;
  - imports `engine, prefs`;
  - `_watch_code_loop` 242-246: add TVC's `_load_error` (a copy of TVC `server.py:80-88`), plus the `_deploying()` wait and drain, exactly as in RT;
  - `route` 346: prefs hook; 347-351 status adds `"engine"` and `"stamps"`;
  - after 402:
    ```python
    if logic.on("one_engine") and engine.blocks_writes() and (path.startswith("/api/hanko/") or path in ("/api/demo/mode", "/api/demo/stopout", "/api/logic", "/api/bypair/reset")):
        raise PermissionError(engine.refusal_text())
    ```
  - before 498: `if getattr(app.feed, "simulated", False): raise ValueError("Prices are simulated (the OANDA key was not found), so no order is offered. Nothing was sent.")`;
  - `_main`, before 602: the same other-copy/client switch as RT, plus the "already runs" guard in the bind-failure branch; `engine.clear_drain_flag()` after 612.
- `app/supervisor.py`: identical patches to RT (same lines 237/242/278/286/314/320/351).
- `app/logic.py`: add the ITEMS entry `one_engine` (Hanko text: "Only the server sends orders to Hankotrade…", 3 sentences); `LOCKED={"one_engine"}` after 315; `on` (346): `if rule in LOCKED: return True`; `set_on` refuses; payload gets `locked`.
- `dev.bat`, `.claude/launch.json` (port 18784), `CLAUDE.md` note.

**TVC**
- `app/engine.py`: modes only, `APP_ID="trading-view-copy"`, test vars `TVC_DATA_DIR`/`TVC_PORT`/`HUB_STAGING`.
- `app/clientmode.py`: `DEFAULT_PORT=8771`, `PORT_ENV="TVC_CLIENT_PORT"`, `WRITE_HEADER="X-TVC"`, `SUFFIX=":8771"`.
- `app/runner.py`, before 17:
  ```python
  m = engine.mode()
  if m == "other-copy": print(engine.other_copy_text()); return
  if m == "client": clientmode.serve(); return
  ```
  No `data/` is created in either case.
- `server.py`:
  - `main()` before 339: the same switch (exit 0);
  - `_watch_code` line 107: `if assistant.busy() or autofix.fixing() or _deploying():`;
  - status (205-207) adds `"engine": engine.status()`.
- `app/autofix.py`:
  - `report` (after 113) and `request` (after 137): return `{"started": False, "why": "the server is putting in a new version"}` while `_deploying()`, and `{"started": False, "why": "this copy is not the server's"}` unless `engine.is_engine()`;
  - `restore(root, saved, before, since=0.0)` (188): delete an unknown file only if `f.stat().st_ctime >= since`; the fix runner passes the `started` time it wrote to `status.json`.
- `start.bat`: remove lines 5-6 (the old hard-coded path).
- `tests/test_practice.py`: `@unittest.skipIf(os.environ.get("HUB_STAGING"), "network test")` on the class.
- `dev.bat` sets `TVC_DATA_DIR=%USERPROFILE%\AppDev\Trading View Copy\data`, `TVC_PORT=18771`, then runs `python server.py --browser`.

### 5.4 How client mode plays out
- **home-pc after join:**
  - start.bat → `supervisor.start()` (new code) → client → redirector on 127.0.0.1:8770 → the browser opens `http://asus/`.
  - `python server.py` → client → redirector.
  - Bookmarks to 127.0.0.1 still work, because they redirect.
- **Old processes on a PC:**
  - join.ps1 stops them first (6.2, step 0).
  - If one survives, the redirector satisfies its `"mirror"`/health checks; if the redirector cannot bind, it writes the stop flag, so an old supervisor breaks with "stopped as asked".
  - crashfix and ramwatch refuse to run on non-engines.
- **Development:** `python server.py --dev`, `dev.bat` or Claude's preview (`.claude/launch.json`) runs a full test copy on 187xx with simulated prices and no tokens. Every write is refused.
- **Emergency engine move** (manual and rare):
  1. Check that asus is off or unreachable.
  2. On the new PC run `python -m app.engine claim --i-checked-asus-is-off`. It refuses while `http://asus/api/status` (and the fqdn) answers with `engine.is_engine:true`. It writes that PC's own marker with only that app's live path, and writes `<files_root>\.server\engine-claim.json` (the Files folder syncs it to asus).
  3. It prints the mandatory step: "Create a new OANDA live token now and enter it only in this PC's app."
  - When asus returns, its hub sees the claim file and sets asus's `engine.json` `enabled:false` (standby, with alarm). The revoked token also means asus could not trade even before the claim file syncs (the credential fence).
  - Querying other PCs' `/api/status` is not possible (their apps listen on 127.0.0.1 only), so the credential fence plus the claim file replace the judges' peer query.

### 5.5 The same settings on every screen (U3)
**Server (`app/prefs.py` in RT and Hanko; no `server.py` edits beyond U1/U2's two hook lines):**
- `handle(method, path, q, b)` returns a dict, or None when the path is not its own.
- `GET /api/prefs` → `{"v":1,"keys":{...},"at":{...}}` from `data/prefs.json`.
- `POST /api/prefs {"set":{k:v},"del":[k]}` merges per key, last writer wins.
  - Keys must match `^(rt|tvc)\.[A-Za-z0-9_.-]{1,100}$`; values are strings ≤64 KB; the file is ≤1 MB.
- `POST /api/drawings {"symbol"(q),"base":m,"put":[d],"del":[ids]}` → 409 (`RuntimeError`) if the file mtime is later than `base`. Drawings without an id get one. A body without `base` keeps the legacy whole-list write.
- `POST /api/notes {"symbol","text","base"}` → 409 if stale.
- `stamps(q, notes_file)` → `{"prefs":m,"logic":m,"sections":m,"layout":m}`, plus `drawings_at`/`notes_at` with `?pair=`.

**Page (RT and Hanko):**
- New `web/js/prefs.js` loads `/api/prefs` with a top-level await and is imported first by `main.js`.
- `util.js:67-68` `lsGet`/`lsSet` work through an in-memory map plus localStorage (offline fallback), with a debounced POST for shared keys.
- `state.js:7` and `layout.js:8` read after prefs load.
- `watchlist.js` (RT 9-11/26-33, Hanko 8-32) moves to `lsGet`/`lsSet`.
- `pollStatus` (RT `main.js:218-230`, Hanko 224-236) re-fetches prefs, logic and sections when a stamp moves, and re-fetches the current pair's drawings/notes on its stamps.
- It also shows a "VIEW ONLY: <why>" bar when `status.engine.is_engine===false` and an "N unsure order(s): check OANDA" note.
- `bottom.js:533-577` (My logic tab) shows a lock and no switch for `locked` items.
- `ticket.js` sends `client_key: crypto.randomUUID()` once per submit and reuses it on retry; the same applies to the hold-to-reverse caller.
- The callers of POST `/api/drawings` and `/api/notes` send `base` and on 409 reload with the notice "changed on another screen".
- Migration: the first screen uploads its `rt.*` keys when the server has none.
- Follow RT CLAUDE.md: relative imports, no `shell.js` change, `keepPlace()`.

**Shared keys:** `rt.tf.*`, `rt.hidden.*`, `rt.colors.*`, `rt.rulerMargin`, `rt.drawColor`, `rt.rdAllPairs`, `rt.rangeDetector*`, `rt.avwapBands`, `rt.kvoBand*`, `rt.legendFold.*`, `rt.size*`, `rt.stars`, `rt.wlBiCollapsed`, `rt.wlLocked`, and for Hanko also `rt.orderTo`.

**Per screen:** `rt.keep` (unsaved TP/SL), `rt.layout`, `rt.dailypl`, `rt.symbol`, `rt.wlTab`.

**TVC (page only):** `rt.rulerMargin`, `rt.drawColor`, `tvc.arrowColors` and `rt.wl*` move into layout extras (`state.layouts.extra()/setExtra()`). `tvc.sizes`, `tvc.keep`, `tvc.fixShown` and `tvc.drawClip` stay per screen.

---

## 6. Home-pc one-time setup

### 6.1 Owner flow
1. On home-pc, open `http://asus:8790/join` (the "Set up a PC" page). Optional: type the apps-folder path, and tick folders (Apps and Files for the first PC; Files only by default for later PCs).
2. Copy the one line shown and paste it into a **normal** PowerShell window (not admin, and not through Claude):
   `irm http://asus:8790/join/K7Q2-M9XD.ps1 | iex`
   The code is valid for 30 minutes and works once.

### 6.2 `templates/join.ps1` (PowerShell 5.1; rendered per code; idempotent, so re-running repairs; log in `%USERPROFILE%\HubClient\join.log`)
0. **Refuse and pre-check:**
   - Stop if `$env:CLAUDECODE` is set or any parent process is `claude.exe`. Under the Claude app, the Startup and AppData writes would be virtualized.
   - Check that Tailscale is up and that `GET http://asus:8790/api/ping` answers.
   - **Stop old engines first:** for each fingerprinted app folder, if `127.0.0.1:<8770|8784|8771>/api/status` answers with `"mirror"` and without `"client_mode"`, ask "Reverse Trading is running on this PC; two copies would trade one account. Stop it now? [Y/n]" (default Y).
     - Y runs `python -m app.supervisor stop` in that folder (TVC: its stop.bat).
     - Then it stops leftover `python*.exe` processes whose CommandLine contains that folder and `app.supervisor`, `app.ramwatch`, `app.runner` or `server.py` (`Get-CimInstance Win32_Process` | `Stop-Process`).
   - List scheduled tasks matching `Reverse Trading|Hankotrade|Trading View` (read-only) and print them. With the new code they run client mode, which is harmless.
1. **Detect the layout:**
   - Desktop = `[Environment]::GetFolderPath('Desktop')` (handles OneDrive).
   - APPLICATIONS candidates, in order: the typed path; `<Desktop>\APPLICATIONS`; `%USERPROFILE%\APPLICATIONS`; `%USERPROFILE%\Documents\APPLICATIONS`; `%USERPROFILE%\OneDrive\Desktop\APPLICATIONS`; otherwise a 3-level search under Desktop, Documents and USERPROFILE (skipping AppData, .git, node_modules) for fingerprints. The folder with the most apps wins. If none is found, create `<Desktop>\APPLICATIONS`.
   - Fingerprints:
     - RT: `app\oanda.py`, `app\account.py` and `app\supervisor.py`, without `app\hanko.py`.
     - Hanko: `app\hanko.py`.
     - TVC: `app\runner.py` and `app\layouts.py`.
   - RT location:
     - `inside`: a real directory in APPLICATIONS.
     - `separate`: a junction, or found at `<Desktop>\Reverse Trading APp\Reverse Trading` or `<Desktop>\Reverse Trading`. Folder "rt" is used plus the local ignore line `/Reverse Trading`.
     - `missing`: seeded from the server.
   - Known apps outside the root each become `app-<slug>`.
   - OneDrive: if it is running and APPLICATIONS is under it, warn about two sync engines and that `data\` folders (tokens) upload to OneDrive, then run `attrib +P /S /D "<APPLICATIONS>"`.
2. **Get Syncthing:**
   - Download `http://asus:8790/download/syncthing-windows-amd64-v2.1.7.zip` (served by the hub over the tailnet).
   - Verify the **zip's** SHA256 `3CE7DA770F546A8D02B65B2E7EE31F2A3B8B7C3F990EDE045590CCA4172ECFE1`.
   - `Expand-Archive` it to `%USERPROFILE%\HubClient\syncthing\`.
3. **Identity:**
   - `syncthing.exe generate --home=%USERPROFILE%\HubClient\syncthing-home --gui-user=hub --gui-password=<random> --no-port-probing`.
   - The device ID comes from `syncthing device-id --home=...`; the fallback is `myID` from `/rest/system/status` after the first start.
4. **Edit config.xml offline** (`[xml]`): the 3.1 options, the GUI on 127.0.0.1:8384 (or the next free port up to 8399), a random `<apikey>` stored in `HubClient\secrets\apikey.txt`, and `reconnectionIntervalS=10`.
5. **Folder roots:**
   - Write the ignore files as the exact bytes from `/ignore/<apps|single|files>/local.txt` and `/shared.txt`, adding `/Reverse Trading` if needed. An existing `.stignore` is renamed to `.stignore.before-hub` and its non-mandatory lines are appended to `.stglobalignore`, after showing them.
   - Create or append `<APPLICATIONS>\CLAUDE.md` with the line `@SERVER-APPS.md`, and say so.
6. **Pair:** `POST http://asus:8790/api/pair` with header `X-HUB: 1`:
```json
{"code":"K7Q2-M9XD","device_id":"ABCDEFG-...","name":"home-pc","computer":"<COMPUTERNAME>",
 "folders":{"apps":"C:\\Users\\..\\Desktop\\APPLICATIONS","files":"C:\\Users\\..\\Cloud","rt":null,"extra":{}},
 "detect":{"apps_found":["Hankotrade App","Trading View Copy","Reverse Trading"],"rt_mode":"inside",
           "onedrive_desktop":false,"local_engines_stopped":["Reverse Trading"]}}
```
   - Reply:
   ```json
   {"ok":true,"server_device_id":"WXYZ...","server_name":"asus",
    "addresses":["tcp://asus.taila43958.ts.net:22000","tcp://100.85.250.28:22000"],
    "folders":[{"id":"apps","label":"Apps","pc_type":"sendreceive|receiveonly"},{"id":"files","label":"Files","pc_type":"..."}],
    "seed":true}
   ```
   - No device IDs are copied by hand.
7. Add asus and the folders (same IDs, `pc_type`, trashcan 30 days) to config.xml, then start Syncthing hidden: `serve --home=... --no-browser --no-console --no-upgrade --log-file=%USERPROFILE%\HubClient\syncthing.log --log-max-size=10485760 --log-max-old-files=3`.
8. **Autostart:** `Startup\Server Sync.lnk` with the same command (normal user, no admin). Then write `client.json` and the Desktop shortcuts (2.3).
9. **Progress:** poll `GET /api/pair/status?device=<id>` and print, for example, "connected, sending 38 MB… done". For `receiveonly` folders, run the 3.6 review once the first sync completes.
10. **Warnings:**
    - "Reverse Trading\data\config.json on this PC holds a live token" (only key presence is checked; nothing printed). Advise the new OANDA token (L10).
    - Hankotrade sign-in present (`%LOCALAPPDATA%\HankotradeApp\hanko.json` exists): "sign out of Hankotrade on this PC".
- **`templates/leave.ps1`:** stop Syncthing (REST `POST /rest/system/shutdown`), remove the Startup shortcut, `POST /api/devices/<id>/remove`. Files stay.

### 6.3 Hub side (`hub/pairing.py`)
- Codes: 30 minutes, single use, stored in `state\joins.json`.
- The `device_id` must match `^[A-Z2-7]{7}(-[A-Z2-7]{7}){7}$`.
- For a new PC: add the device; create "rt" or "app-*" folders on asus with the ignore files pre-created; share them.
- Record `{"name","computer","folders","seed":bool,"paired_at"}` in `state\devices.json`. `seed=true` only for the first PC.

---

## 7. Status and visibility
- **Portal** `http://asus:8790/` (owner-only through the gateway; no external assets; polls every 3 s):
  - **Overview:** Syncthing up or down; devices (connected, last seen, bytes); folders (state, completion %, need items/bytes, pull errors, conflicts); free disk space; alarms as red banners.
  - **Apps:** state (4.8), pending changes, last deploys with step timings, test output, deploy log, the last 200 lines of the app log, address, and buttons [Deploy now] [Hold/Resume] [Rollback] [Auto/Ask/Off] [Retire/Restore] [Use suggested manifest] [Allow this app to trade].
  - **Needs you:** bootstrap choices, mass-delete holds, conflicts (diff + resolve), secret-scan holds, unknown devices ([Ignore]), stale `.deploy-hold`, "RT auto-deploy approval", unsure orders count.
  - **Versions:** browse and restore through `/rest/folder/versions`.
  - **Files:**
    - Roots: Cloud Files (rw), Cloud Apps (rw), Server Downloads `C:\Users\princ\Downloads` (rw, where Taildrop lands), Live apps (read-only; `data\` denied except `server.log` and `crash-reports\*.txt`).
    - Denied everywhere: `ServerHub\`, `ReverseTradingGateway\gateway.json`, AppData, any `config.json` under a `data\`, `hanko.json`, `*.pem`, `*.key`, `.env*`, `.git`.
    - Downloads are capped at **100 MB**, because the gateway buffers whole responses; Syncthing is for bigger files.
    - Uploads: `POST /api/files/upload?root=&path=&offset=&total=`, raw body ≤4 MB, appended to `<name>.hubpart` and renamed when complete.
    - Delete moves to `ServerHub\trash` after a confirm dialog.
  - **Engine:** each trading app's `/api/status.engine` and whether the marker is valid.
  - **Set up a PC** (6.1) and **Help** (`docs\owner-guide.md`).
- **JSON API** (`hub/web.py`): POST requires `X-HUB: 1`, Host `127.0.0.1:8790` or `localhost:8790`, and no Origin or one matching `^http://(127\.0\.0\.1|localhost):\d+$`.
  - **U4:** `GET /api/ping`, `/api/alarms`.
  - **U5:** `GET /api/apps`, `/api/apps/<id>`, `/api/apps/<id>/log?which=deploy|app`, `/api/deploys?app=`, `/api/conflicts`; `POST /api/apps/<id>/{deploy,hold,resume,rollback,mode,retire,restore,bootstrap,use-suggested,allow-trading}`, `/api/conflicts/resolve`, `/api/massdelete/{restore,accept}`.
  - **U6:** `GET /`, `/web/*`, `/api/overview`, `/api/sync`, `/api/versions?folder=&path=`, `/api/files/{list,get}`, `/api/engine`; `POST /api/versions/restore`, `/api/files/{upload,mkdir,delete}`.
  - **U7:** `GET /join`, `/join/<code>.ps1`, `/download/syncthing-windows-amd64-v2.1.7.zip`, `/ignore/<kind>/<local|shared>.txt`, `/api/pair/status`; `POST /api/join/new-code`, `/api/pair`, `/api/devices/<id>/remove`.
- **CLI** (for the remote Claude): `python C:\Users\princ\ServerHub\hub.py status | doctor [--fix-marker] | deploy|hold|resume|rollback <id> | mode <id> auto|ask|off | bootstrap <id> pc|server | serve-tcp on|off|status | engine status|on|off|lookup-verified | join-code`.
- **Logs:** `ServerHub\logs\hub.log` (2 MB × 3), `logs\syncthing.log` (10 MB × 3), `logs\deploys\<id>\*.txt`, the existing `launcher.log`, `apps\<name>.log`, and each app's `data\server.log`.
- **Alarms:**
  - Raised for: engine marker invalid or `is_engine:false` on asus (checked every 30 s); Syncthing down for more than 10 minutes; a deploy failed or rolled back; mass delete; secret hold; any unsure order; disk under 3 GB; standby; an engine-claim file present.
  - Shown as a portal banner and in `_server\STATUS.md`.
  - Phone push only if `alerts.push=true` and `ntfy_topic` is set in gateway.json. It is off by default, because the owner doesn't want phone alerts.
  - The gateway heartbeat (U9) stops when RT reports `is_engine:false`, but only if `heartbeat_url` is configured.

---

## 8. Failure modes
| Failure | What happens |
|---|---|
| home-pc off or asleep | asus keeps running the last good releases. home-pc redials within 10 s of waking; changes flow and deploy through the gates. |
| asus off | PCs keep editing; Syncthing retries. start.bat on a PC shows "server not reachable"; nothing trades anywhere; TP/SL stay at OANDA. At boot: tasks → launcher → hub → Syncthing (adopted or started) → queued changes → gates. |
| Wi-Fi drop mid-sync | Partial files stay `~syncthing~*.tmp`. Gates 2-5 (quiet, `needFiles==0`, no tmp files, sequence re-check, sender connected or gone >10 min) prevent a half-set deploy; tests and health are the backstop. |
| Conflicting edits | Conflict copies are never deployed; the app is held until resolved. Server fixes that clash go to `_server\conflicts`, and the PC version wins. |
| Mass deletion on a PC | The folder is paused on asus, deploys and retires are held, banner [Restore all] / [That was intended]. Live apps are unchanged. |
| Broken code | Compile, import or test failure → blocked, with the reason in portal and `_server`. Passes tests but unhealthy or crash-looping → automatic rollback. A hub crash mid-promote → the journal completes or rolls back. |
| Engine marker missing, garbled or mismatched on asus at runtime | Mode unknown or other-copy → no OANDA or ActTrader writes. Held orders keep waiting; paused orders stay paused; nothing is deleted or counted (skip semantics). Red alarm; heartbeat stops (U9); self-heals within 5 s once the marker reads again. Fix: `hub.py doctor --fix-marker`. |
| Marker unreadable at deploy time | Gate 9 blocks the deploy before promote. The health check also requires `is_engine` → rollback. |
| Code restart while an order is sending | The watcher waits for deploying.lock, then drains (no new sends; waits for in-flight to reach 0, up to 30 s) before `SRV.shutdown()`. Supervisor kills drain first (15 s or 5 s). |
| Timeout or connection cut while firing a held order | The order is marked unsure and never re-sent blindly. `get_trade("@rta-<id>")` every 10 s records the trade if it opened. On 404 it stays unsure until T10 has verified the lookup (then auto-unfreezes after 60 s); until then [Put back] clears it. |
| Old supervisor still in memory on a PC | join.ps1 stops it. Otherwise the redirector satisfies it; if it cannot bind, the stop flag ends it. crashfix and ramwatch refuse on non-engines. |
| Someone runs a second RT on asus (workspace copy, start.bat from the desktop, Claude preview) | Workspace copy → other-copy, exits without binding. start.bat in the live folder → `_answering` → just opens the page. `python server.py` in the live folder without a supervisor → "already runs", exit 0. Preview → `--dev` test copy on 18770. |
| Fixer and deployer at the same time | Mutual locks. The deployer writes deploying.lock and then re-checks the fixer lock; crashfix and autofix check deploying.lock first. Back-port runs before promote. |
| Port clash | The allocator reserves 8791-8799, checks port and port+1000 (allowing the gateway's own leftover listener), and blocks a clashing fixed manifest port. |
| Syncthing down | The hub restarts it with backoff (health every 15 s; after 60 s silent, kill the tree via the pid on 8384 and start again). Deploys wait; apps are unaffected. |
| Hub down | The launcher restarts it. Syncthing keeps running (WMI-detached) and is adopted. |
| Disk full | Syncthing's 5% `minDiskFree` stops pulls. Deploys pause below 3 GB. Housekeeping keeps 5 releases and deletes stages. Retired folders are kept (portal shows sizes). |
| asus renamed in Tailscale | HTTP Serve keeps working (gateway `self_hosts`). The hub re-adds TCP 22000 if missing. PCs also have the IP address; re-running the join line refreshes the name. |
| `tailscale serve reset` by someone | Within 60 s the hub re-adds TCP 22000 (once approved) and the three legacy HTTP entries; the launcher re-adds the extra apps. The hub never runs `reset` itself. |
| Unknown device dials 22000 | It goes to pending, is never accepted, and the portal offers [Ignore]. |
| Stale or forgotten `.deploy-hold` | Never auto-removed; amber after 12 h; the portal shows it. |
| Two hubs | The second cannot bind 127.0.0.1:8790 (SO_EXCLUSIVEADDRUSE) and exits. |
| Old unguarded RT copy on some PC with a live token | Cannot be stopped by code. It is fenced by the new OANDA token (L10); join warns. |

---

## 9. Build units
Rules for every unit:
- Stage everything in `C:\Users\princ\ServerBuild\<unit>\`. Use only Python standard library and PowerShell 5.1.
- Never use a real token. Never send an order. Never POST to a live app. Use only the test ports in 2.2.
- Units are parallel and own disjoint files.
- App units (U1-U3) work on copies of the current live code without `data/`, and also deliver a per-file change note. At L7 the patches are re-applied onto whichever copy won the bootstrap.

### U1 rt-engine (`ServerBuild\U1-rt-engine\Reverse Trading\`)
- **Files** (final live path `...\Reverse Trading APp\Reverse Trading\`, applied via the workspace):
  - NEW: `app/engine.py`, `app/clientmode.py`, `dev.bat`, `tests/test_engine_guard.py`, `tests/test_send_refused.py`, `tests/test_client_mode.py`, `tests/test_supervisor_state.py`, `tests/test_order_dedupe.py`, `tests/test_logic_locked.py`.
  - CHG: `app/oanda.py`, `app/account.py`, `app/core.py`, `app/supervisor.py`, `server.py`, `app/logic.py`, `app/crashfix.py`, `app/ramwatch.py`, `.claude/launch.json`, `CLAUDE.md` (all as in 5.2).
- **Contracts:**
  - `/api/status.engine` = `{"is_engine","mode","why","machine","app_id","inflight","draining","unsure"}`.
  - `python -m app.engine check --root <dir>` prints JSON `{"mode","why"}` and exits 0 only when the mode is engine.
  - Files read or written: `<data>/deploying.lock` (read), `<data>/drain-requested`, `<data>/stop-requested`.
  - Request body `client_key` (≤64 chars).
  - Env: `RT_CLIENT_PORT`, `RT_ALLOW_PRACTICE_WRITES`, `HUB_STAGING`.
  - The client.json and engine.json shapes in 5.1.
  - Hook calls `prefs.handle(method,path,q,b)` and `prefs.stamps(q, notes_file=)`. U1 stages against this stub, which it does NOT deliver:
    `def handle(method, path, q, b): return None` / `def stamps(q, notes_file=None): return {}`.
- **Acceptance (offline):** `python -m unittest discover -s tests` passes, including every existing test (`test_logic` 2-4 sentences and the `logic.on("...")` pattern), plus:
  - **evaluate() matrix:** no marker / garbled / GUID mismatch with client.json → client; without → unknown; path mismatch → other-copy; equal through a junction → engine; `enabled:false` → standby; test vars → test.
  - **Every `OandaClient` write method** (`place_order`, `replace_order`, `cancel_order`, `market_order`, `set_trade_orders`, `close_trade`) raises `SendRefused` in each non-engine mode, with `urllib.request.urlopen` patched to fail the test if called.
    - In engine mode with urlopen mocked: called exactly once, and inflight returns to 0 after success and after an exception.
    - Drain → refused.
    - Practice is allowed only for test mode with the env flag; the live host is never allowed in test mode.
  - **Error classification:** timeout / reset / bad JSON → `unsure=True`; refused / gaierror → False.
  - **Static checks:** `api-fxtrade` and `api-fxpractice` appear only in `app/oanda.py`; in `_req`, `try_begin_send` comes before `urlopen` and `end_send` is in `finally`; no other module opens OANDA hosts.
  - **Account with a fake client:**
    - `SendRefused` in `_fire` five times → the order is still held, `fire_errors` unchanged.
    - `_resume` with `may_send` False → orders stay paused and the rollover stays.
    - One `_loop` iteration with `may_send` False calls no writer.
    - An unsure error → the order is unsure and not fired on the next cross.
    - `_check_unsure`: trade found → recorded once; 404 and not verified → still unsure; 404, verified and 60 s → held again.
    - `confirm` clears unsure.
  - **Supervisor:** the 314 ownership test (scratch `RT_DATA_DIR`); `start()` in client mode with `launch_detached` monkeypatched → returns 0 and creates no `data/`.
  - **Client mode:** subprocess `python server.py --no-browser` in a fresh copy with `USERPROFILE` set to a temp folder containing `HubClient\client.json {"server":"127.0.0.1:1"}` and `RT_CLIENT_PORT=18890`:
    - `/api/status` has `mirror` and `client_mode`;
    - `GET /` serves the offline page;
    - a POST gets 409;
    - `POST /api/shutdown` with `X-RT` → exit 0;
    - no `data/` is created.
  - **Dedupe:** the same `client_key` twice → one `place` call; an unsure error → the retry raises and does not call `place` again.
  - **Locked items:** `on()` stays True; `set_on` raises; payload has `locked`.
- **Non-goals:** web/js (U3), `prefs.py` (U3), any hub code, the outbox file, ramwatch git handling.

### U2 siblings-engine (`ServerBuild\U2-siblings\Hankotrade App\`, `...\Trading View Copy\`)
- **Files:**
  - Hanko NEW: `app/engine.py`, `app/clientmode.py`, `dev.bat`, `tests/test_engine_guard.py`, `tests/test_client_mode.py`, `tests/test_sim_preview.py`, `tests/test_supervisor_state.py`.
  - Hanko CHG: `app/hanko.py`, `app/core.py`, `server.py`, `app/supervisor.py`, `app/logic.py`, `.claude/launch.json` (if present), `CLAUDE.md`.
  - TVC NEW: `app/engine.py`, `app/clientmode.py`, `dev.bat`, `tests/test_client_mode.py`, `tests/test_autofix_lock.py`.
  - TVC CHG: `app/runner.py`, `server.py`, `app/autofix.py`, `start.bat`, `tests/test_practice.py`, `CLAUDE.md`.
- **Contracts:** the same status `engine` block and `check` CLI as U1; `HANKO_CLIENT_PORT` and `TVC_CLIENT_PORT`; the callback forward `GET /hanko/callback?<q>` → 302 `http://<server>:8784/hanko/callback?<q>`; the prefs hook stub as in U1 (Hanko).
- **Acceptance (offline, `HUB_STAGING=1`):**
  - Both suites pass, including `test_separate.py` (no "8770" or "ReverseTrading" in Hanko's `engine.py`).
  - Hanko:
    - `confirm()` on a non-engine raises before the ticket is used (the ticket is still in `_tickets`; `ask(SEND)` patched to fail if called);
    - `_orders_on`, `connect` and `finish` refuse;
    - `core` does not start `hanko.watch`;
    - a preview is refused while `feed.simulated`;
    - redirector 302 on the callback.
  - TVC:
    - the runner in client mode creates no `data/` and serves the redirector;
    - autofix `report`/`request` refuse while deploying.lock is fresh;
    - `restore()` deletes only files with ctime ≥ `since`;
    - `test_practice` is skipped under `HUB_STAGING`.
- **Non-goals:** web/js and `prefs.py` (U3); ActTrader origin-based `connect()` (declined, Appendix A).

### U3 prefs-and-page (`ServerBuild\U3-prefs\Reverse Trading\`, `...\Hankotrade App\`, `...\Trading View Copy\`)
- **Files:**
  - RT and Hanko NEW: `app/prefs.py`, `web/js/prefs.js`, `tests/test_prefs.py`, `tests/test_drawings_conflict.py` (JS tests skip without node).
  - RT and Hanko CHG: `web/js/util.js`, `state.js`, `layout.js`, `watchlist.js`, `main.js`, `bottom.js`, `ticket.js`, and the drawings and notes page modules (the callers of `/api/drawings` and `/api/notes`).
  - TVC CHG: the web/js modules that read `rt.rulerMargin`, `rt.drawColor`, `tvc.arrowColors`, `rt.wl*`.
- **Contracts:** 5.5. `prefs.handle` / `prefs.stamps` exactly as hooked by U1 and U2. It raises `RuntimeError` for 409 and `ValueError` for 400. The page sends `client_key`.
- **Acceptance:**
  - `test_prefs`: key regex, 64 KB and 1 MB caps, set/del merge, stamps move on write, drawings 409 on a stale `base`, put/del by id, notes 409, legacy no-base writes still work.
  - A manual two-tab check on a rehearsal copy (test mode, port 18900): a timeframe change and a logic switch reach the other tab within 4 s; locked items show a lock; the VIEW ONLY bar shows under a fake status.
  - `tests/test_shell.py` passes.
- **Non-goals:** any `.py` file other than `app/prefs.py` and tests; `shell.js`; `vendor/`.

### U4 hub-core (`ServerBuild\U4-hub-core\ServerHub\`, final `C:\Users\princ\ServerHub\`)
- **Files:** `hub.py`, `hub\__init__.py`, `config.py`, `log.py`, `state.py`, `st.py`, `stproc.py`, `events.py`, `tsserve.py`, `web.py`, `engine_marker.py`, `ignore.py`, `apphealth.py`, `alarms.py`, `fence.py`, `templates\stignore-apps.txt`, `stignore-single.txt`, `stignore-files.txt`, `stglobalignore.txt`, `tests\u4_*.py`.
- **Contracts:**
  - `hub.py`:
    - `init` (idempotent): creates the 2.3 tree; `hub.json`; `engine.json` (refuses if one exists with another GUID); the Syncthing home via `generate`, plus the config.xml edits; `Cloud\Apps|Files` with ignore files, `_server\`, `SERVER-APPS.md` and `CLAUDE.md` (from U8 templates); the README in APPLICATIONS; baseline manifests (calls `hub.legacy.baseline()` if present).
    - `serve --port N`: starts web, keeper, events, tsserve, apphealth and fence, then `start(ctx)` for `hub.deploy`, `hub.backport`, `hub.massdelete`, `hub.views`, `hub.files`, `hub.pairing`. A missing module is logged and skipped. It exits 0 when its own `.py` files change and compile; the launcher restarts it.
    - Also `status`, `doctor [--fix-marker]`, `serve-tcp on|off|status` (`on` sets `tcp_approved` and runs `tailscale serve --bg --yes --tcp=22000 tcp://127.0.0.1:22000`; `off` runs `tailscale serve --tcp=22000 off`; never `reset`), `engine status|on|off|lookup-verified`, and dispatch of deploy-family subcommands to `hub.deploy.cli(argv)`.
  - `ctx` = `SimpleNamespace(conf, st, events, web, state, log, alarms, marker, paths)`.
  - `ST` (REST on 127.0.0.1:8384, X-API-Key): `get/post/put/patch/delete`, `health()`, `my_id()`, `add_device(id,name,addresses)`, `add_folder(fid,path,label,ftype,versioning,devices)`, `share(fid,dev)`, `set_folder_type`, `pause_folder(fid,bool)`, `db_status(fid)`, `completion(fid,dev)`, `connections()`, `events(since,types,timeout)`, `localchanged(fid)`, `versions(fid)`, `restore_versions(fid,{path:time})`, `scan(fid,sub)`, `pending_devices()`, `ignore_device(id)`.
  - `stproc`: `start()` (WMI `Win32_Process Create` via PowerShell `Invoke-CimMethod`, CommandLine passed through the PowerShell env exactly like `supervisor.launch_detached`), `adopt()` (`/rest/noauth/health`), `stop()` (`POST /rest/system/shutdown`, else taskkill the pid on 8384).
  - `events.subscribe(fn(raw_event))`, `events.on_item(fn(folder,path,action,device,t))`.
  - `web.route(method, pattern)(handler(req)->(status, obj|bytes, ctype))` with `req = {method,path,query,body,headers}`.
  - `state.read_json`, `write_json_atomic`, `append_jsonl`, `journal_begin/done/pending`.
  - `ignore.Matcher(local_path)` handles the subset: plain any-depth names, `/` anchors, `*`, `**`, `?`, `[..]`, `!`, `(?d)`, `(?i)`, `//` comments, `#include`.
  - `alarms.raise_(key, level, text)` / `clear(key)` / `list()`.
  - `apphealth` polls `127.0.0.1:{8770,8784,8771}/api/status` every 30 s.
  - `fence` watches `Cloud\Files\.server\engine-claim.json` and sets the marker `enabled:false` plus an alarm.
  - `engine_marker.read_guid()`, `write(apps)`, `set(**kw)`.
  - tsserve reconcile is add-only for TCP 22000 (only when `tcp_approved`) and the 3 legacy HTTP entries.
- **Acceptance (offline):**
  - the ignore matcher against a fixture table: `data` at depth 3; the `!.env.example` order; `(?d)`; `/*/logs` versus nested logs;
  - web security: no `X-HUB` → 403; bad Host → 403; foreign Origin → 403;
  - tsserve parse of fixture JSON with `TCP` and `Web` maps;
  - engine_marker with a mocked GUID, including refusing to overwrite a foreign GUID;
  - state atomicity and the journal;
  - apphealth with a fake status server on 18890 (`is_engine:false` → alarm);
  - fence;
  - `st` config edits produce the exact 3.1 options. A real Syncthing run on GUI 18384 / listen 18001 with a temp home happens only if the binary is present (otherwise skipped).
  - Templates are byte-exact (UTF-8, no BOM, LF).
- **Non-goals:** deploy logic, portal UI, the join script.

### U5 deployer (`ServerBuild\U5-deployer\ServerHub\hub\`)
- **Files:** `registry.py`, `legacy.py` (defaults of 4.2 + `baseline()`), `manifest.py`, `ports.py`, `deploy.py` (gates, stage, checks, engine pre-check, tests, promote with journal, health, crash-loop watch, rollback, records, routes, `cli`), `promote.py`, `backport.py`, `bootstrap.py`, `venv.py`, `launcherio.py`, `statusout.py`, `nytime.py`, `secretscan.py`, `massdelete.py`, `housekeeping.py`, `tests\u5_*.py`, `testdata\`.
- **Contracts:** the U4 `ctx`; apps.json entry shape (4.5); deploy record (4.4); `_server` files (4.8); `state\apps\<id>.json` = `{"id","name","kind","workspace","live","port","mode","state","reason","release","venv","held","missing_since","bootstrap"}`; deploying.lock shape; routes as listed in 7.
- **Acceptance (offline):**
  - **T4** uses a private launcher: copy `launcher.py` to a temp folder, rewrite its constants line to `PORT_MIN, PORT_MAX, GW_OFFSET = 18800, 18899, 1000`, run it with `--no-serve --lock-port 9701` and its own apps.json. Dummy apps on 18800-18809, temp workspace and live roots, a fake `ST`/event source. Cases:
    - a new app with a manifest goes live; an edit redeploys;
    - a syntax error and failing tests are blocked;
    - an unhealthy start and a crash loop roll back;
    - a missing folder retires after a shortened grace and is never deleted;
    - a rename by id keeps the port;
    - a mass delete is held; a conflict copy is held; `.deploy-hold` is respected; the `.deploy-request.json` accelerator works;
    - a sequence change re-queues;
    - back-port: clean, conflict, revert, delete re-applied, new file, secret hold;
    - a hub killed mid-promote is resumed from the journal;
    - low disk pauses;
    - venv: pip only against a local wheel directory with `--no-index --find-links`;
    - the port allocator skips 18791-18799-equivalent reserved ports in the test config and treats the leftover-gateway case as free;
    - blackout with an injected clock (DST edges).
  - **T5 rehearsal:** copies of RT, Hanko and TVC code (no `data/`) in `testdata\live\` and `testdata\ws\`, run as test copies on 18910 / 18911 / 18912, with a test legacy table:
    - a web-only change → no restart, `web_version` moves only after the final touch;
    - an `app/*.py` change → the watcher restarts after deploying.lock is removed;
    - compiles but fails tests → blocked;
    - passes tests but crashes → rolled back;
    - deploying.lock holds the watcher;
    - the guard regex missing → "needs your OK".
- **Non-goals:** portal HTML, pairing, Syncthing process management.

### U6 portal (`ServerBuild\U6-portal\ServerHub\`)
- **Files:** `web\index.html`, `web\hub.js`, `web\hub.css`, `hub\views.py`, `hub\files.py`, `tests\u6_*.py`.
- **Contracts:** 7 (pages, routes, roots, deny list, 100 MB cap, 4 MB chunks, trash). The page sends `X-HUB: 1` on POST.
- **Acceptance:** path-escape and deny tests (`..`, junctions, ADS `file:stream`, UNC, the drive-relative `C:x`); chunked upload assembly and resume; 100 MB cap → 413; delete-to-trash; views aggregate from fake `ST`/state.
- **Non-goals:** any write to live folders; showing secrets.

### U7 join (`ServerBuild\U7-join\ServerHub\`)
- **Files:** `hub\pairing.py`, `templates\join.ps1`, `templates\leave.ps1`, `templates\join.html`, `tests\u7_*.py`, `tests\t7_dry_run.ps1`.
- **Contracts:** 6.2-6.3. join.ps1 parameters for testing: `-ClientHome <dir> -NoAutostart -NoShortcuts -Server 127.0.0.1:<port> -DirectAddress tcp://127.0.0.1:18001`.
- **Acceptance:**
  - **T7:** a hub test instance on 18895 with its own Syncthing (GUI 18385, listen 18001) pairs a second local Syncthing (GUI 18386, listen 18002).
  - A re-run is idempotent.
  - The ignore files on both sides are byte-identical to the hub templates.
  - The later-PC receiveonly review path works.
  - It refuses when `CLAUDECODE` is set.
  - A code is single use and expires.
- **Non-goals:** auto-accepting devices; the Files UI.

### U8 docs (`ServerBuild\U8-docs\`)
- **Files:**
  - `ServerHub\templates\SERVER-APPS.md`:
    - the manifest; 127.0.0.1 + `$PORT`; a POST header, no cookies, bodies ≤5 MB;
    - `data/` is runtime-only at any depth, `data-seed/`, secrets only in `data/`;
    - pinned requirements with wheels; unittest without network;
    - `.deploy-hold` / `.deploy-request.json`; read `_server`; merge `_server\conflicts`;
    - `--dev` copies; `trades:true` needs the guard.
  - `ServerHub\templates\APPLICATIONS-CLAUDE.md` (the line `@SERVER-APPS.md` plus a fallback copy of the rules).
  - `ServerHub\docs\owner-guide.md` (one page).
  - A patch for `C:\Users\princ\OneDrive\Desktop\Reverse Trading APp\ServerAdmin\CLAUDE.md`:
    - the hub row in "What runs here";
    - "edit code in `C:\Users\princ\Cloud\Apps`, never in live folders";
    - "deploys via `hub.py`";
    - "Adding a new app = a folder with `server-app.json` (addapp/Taildrop stay for manual cases)";
    - "never `tailscale serve reset`; the hub re-adds TCP 22000 + legacy HTTP";
    - "engine.json: never copy or delete; moving the engine = `claim` + new OANDA token";
    - "standing approval: RT auto-deploy and dependency installs for manifest apps (from L9)".
- **Acceptance:** a checklist that every rule above is present; the markdown renders; no secrets.
- **Non-goals:** code.

### U9 gateway-tools (`ServerBuild\U9-gateway-tools\`)
- **Files:** `C:\Users\princ\ReverseTradingGateway\addapp.py`, `gateway.py`, and `tests\u9_*.py` kept in the staging folder.
- **Patches:**
  - `addapp.py` 58-59:
```python
RESERVED = set(range(8791, 8800))   # 8792/8793 RAM watcher, 8798/8799 Reverse Trading tests; never handed out


def _pid_on(port: int):
    out = subprocess.run(["netstat", "-ano", "-p", "tcp"], capture_output=True, text=True, timeout=10,
                         stdin=subprocess.DEVNULL, creationflags=0x08000000).stdout
    for line in out.splitlines():
        p = line.split()
        if len(p) >= 5 and p[0] == "TCP" and p[3] == "LISTENING" and p[1] == f"127.0.0.1:{port}" and p[4].isdigit():
            return int(p[4])
    return None


def free(port: int) -> bool:
    """Port and its gateway port free. A gateway listener left from a removed app (same pid as the gateway's own 9770)
    counts as free: the gateway reuses it for the new app."""
    if port in RESERVED or listening(port):
        return False
    if not listening(port + GW_OFFSET):
        return True
    gw = _pid_on(9770)
    return gw is not None and _pid_on(port + GW_OFFSET) == gw
```
  - `gateway.py` `app_ok()` (346-355): read the body; `ok = status == 200 and (eng is None or eng.get("is_engine") is True)`, where `eng = json.loads(body).get("engine")`; also catch `ValueError` and `AttributeError`. It takes effect at the next natural gateway start (reboot). No restart is forced.
- **Acceptance:** `free()` with monkeypatched `listening`/`_pid_on` (gateway-owned → free; foreign → not; reserved → not); `app_ok` with a patched `HTTPConnection` (no engine key → True; `is_engine` false → False; 500 → False).
- **Non-goals:** any other gateway behaviour (routes, checks, headers untouched).

**Integration order:**
1. U4, then U5, U6 and U7 merged into one `ServerBuild\hub-integrated\ServerHub\`; run all hub tests.
2. U9 and U8 in parallel.
3. U1, U2 and U3 merged per app (U3's real `prefs.py` replaces the stub) and run on rehearsal copies. They are applied live at L7, after the bootstrap.

---

## 10. Live integration steps
**Admin pastes: 0** (1 only in fallback F1). Steps marked **[OK]** need the owner's yes under the rulebook. **[$]** restarts the real-money engine.

| # | Step |
|---|---|
| L0 [OK: download] | Syncthing v2.1.7 zip from `https://github.com/syncthing/syncthing/releases/download/v2.1.7/syncthing-windows-amd64-v2.1.7.zip` (report the exact size when asking, about 15 MB) to `C:\Users\princ\ServerHub\downloads\`. Verify SHA256 `3CE7DA77…ECFE1`. Extract `syncthing.exe` to `ServerHub\syncthing\`. Never winget (it installs under AppData). |
| L1 | Apply U9's `addapp.py` patch (a tool file, nothing running). Apply the `gateway.py` heartbeat patch only if the owner OKs it; it activates at the next reboot and only matters if `heartbeat_url` is set (check the key name only, never print values). |
| L2 | Copy `hub-integrated` to `C:\Users\princ\ServerHub\`. `python C:\Users\princ\ServerHub\hub.py init`, then `hub.py doctor`. This is the marker's first write; doctor shows `is_engine` for the 3 live paths via `check`. |
| L3 | `python C:\Users\princ\ReverseTradingGateway\addapp.py add "Server Hub" "C:\Users\princ\ServerHub" --port 8790 --header X-HUB -- {pythonw} hub.py serve --port {port}`. Within about 10 s the launcher starts it and it starts or adopts Syncthing; within 60 s `http://asus:8790/` is published. Check with `addapp.py status` and `hub.py status`. |
| L4 [OK: Tailscale setting] | `hub.py serve-tcp on`. Verify that `tailscale serve status --json` shows `TCP["22000"]`, and from home-pc that `Test-NetConnection asus -Port 22000` succeeds. Undo only with `serve-tcp off`. **F1 fallback (the one admin paste)**, only if non-admin `--tcp` is refused: set the asus Syncthing listen address to `tcp://100.85.250.28:22000` and paste `New-NetFirewallRule -DisplayName "Server Hub Syncthing (tailnet only)" -Direction Inbound -Program "C:\Users\princ\ServerHub\syncthing\syncthing.exe" -Protocol TCP -LocalPort 22000 -LocalAddress 100.85.250.28 -RemoteAddress 100.64.0.0/10 -Action Allow`. |
| L5 (owner at home-pc) | Paste the join line (6.1). Answer Y to stopping local engines. Wait for "first sync done". |
| L6 (owner) | Bootstrap: equal or missing apps finish by themselves. For each `needs_choice`, click once (or tell the remote Claude `hub.py bootstrap <id> pc|server`). |
| L7 | Apply U1/U2/U3 onto the winning workspace code (`C:\Users\princ\Cloud\Apps\...`, or by Claude on home-pc). Create `.deploy-hold` in each app first and delete it at the end. The guarded code reaches home-pc at once, which makes it client-mode. Then: |
| L7a | TVC and Hanko deploy automatically through the gates (Hanko is a demo account; its restart is via its watcher). |
| L7b [OK][$] | RT's first guarded deploy. The **running** RT still has the old watcher (no drain, no lock wait), so deploy only while the market is closed (Fri 17:00 → Sun 16:50 NY), or with zero held, paused or unsure orders confirmed on the page, and outside 16:50-17:50. Then `hub.py deploy reverse-trading`. Gate 9 proves the marker; health requires `engine.is_engine:true` or rolls back. |
| L8 | Verify (read-only GETs only): `127.0.0.1:8770`, `8784` and `8771` `/api/status.engine.is_engine == true`; portal green; home-pc start.bat opens `http://asus/`; on home-pc `python -m app.engine status` says client. Supervisor changes on asus take effect at the next reboot (no forced restart). |
| L9 [OK] | Standing approvals: RT auto-deploy (`hub.py mode reverse-trading auto`, which sets `rt_auto_approved`), and automatic dependency installs for manifest apps. Every later RT deploy restarts the engine through its own watcher with lock and drain [$]. |
| L10 (owner, at OANDA) | Create a new live API token on OANDA's site, revoke the old one, and enter the new token only in asus's app (Settings on `http://asus/`). The owner types it; Claude never handles it. Sign out of Hankotrade on home-pc. |
| L11 | Install the U8 rulebook into `ServerAdmin\CLAUDE.md`; put `SERVER-APPS.md` and `CLAUDE.md` into `Cloud\Apps` (init did) so they sync to home-pc. |
| L12 (optional, owner) | T10 on the **practice** account in a rehearsal test copy (the owner types the practice token; `RT_ALLOW_PRACTICE_WRITES=1`). Check that `get_trade("@rta-<id>")` finds open and closed trades and returns 404 for unknown ones, and how OANDA treats a reused client ID. If it passes: `hub.py engine lookup-verified` (enables unsure auto-unfreeze). |
| L13 (optional) | More PCs: the same join line (they start receiveonly). T9 acceptance: a "Hello Hub" app made on home-pc is live at `http://asus:8800/` in about a minute; an edit redeploys; a deliberate break is blocked; deleting the folder retires it; a Files item appears or disappears on asus within about 10 s; two screens show the same prefs. **Nobody clicks Send/Confirm during tests.** |

No gateway or launcher restart. No new scheduled task. The hub never runs `tailscale serve reset`.

---

## 11. Open risks and owner items
**Owner decisions or actions:**
- L0 download OK; L4 Tailscale TCP OK; L7b first RT restart OK and timing; L9 standing approvals; L10 new OANDA token and Hankotrade sign-out on home-pc; L6 bootstrap choices.
- Accept the two **locked** My-logic items ("Only the server places orders", "An order that may have been sent is never sent twice"). They have no switch, by design.
- Unsure orders stay frozen until T10 is done or you press Put back. This is rare: it needs a timeout while a held order fires.

**Unverified; checked during build or rollout, each with a fallback:**
- Non-admin `tailscale serve --tcp` on 1.106.4 (fallback F1).
- The S4U boot environment has `USERPROFILE=C:\Users\princ` (proven by gate 9 before promote).
- `syncthing generate` / `device-id` output (fallback: REST `myID`) and the `--no-console` flag in v2 (U4 test reads `serve --help`; drop the flag if absent).
- No firewall prompt for loopback-only Syncthing.
- How Syncthing treats patterns containing `/` without a leading slash (U4/T6 rehearsal; both forms are listed).
- ActTrader sign-in through the home-pc redirector forward (fallback: sign in in a browser on asus at `127.0.0.1:8784`).
- The OANDA `@clientID` lookup and duplicate client-ID behaviour (T10). The design never relies on OANDA rejecting duplicates.
- `_get` raising `OandaError` with status 404.
- Claude Code `@import` in `APPLICATIONS\CLAUDE.md` (the fallback copy of the rules is inside).
- RT suite duration (gate timeout 900 s).
- RAM-watcher `apply()` behaviour without git on asus (unchanged by this build; review separately).

**Known limits:**
- The network block in staging is best-effort.
- An old unguarded RT copy elsewhere with a valid token can only be fenced by the token change (L10).
- Node apps need a Node install (your OK).
- Only web apps with a port are run automatically.
- OneDrive on home-pc: if it is running, APPLICATIONS and `data\` folders also go to OneDrive (join warns and pins the files).
- Taildrop: "Send with Tailscale" is under Shift+right-click → "Show more options", files only, received in asus Downloads (visible on the portal Files page). It is not needed anymore.

---

## Appendix A: Resolution log
**Judge errors → fixes:**
1. addapp `--port 8790` refused because 9790 is held → U9 `free()` counts the gateway's own leftover listener as free (L1 before L3).
2. Ports 8792/8793 handed out → 8791-8799 reserved in addapp and the hub; new apps use 8800-8899.
3. Exit-5 client mode crash-loops old supervisors → no exit 5. Instead: the redirector answers `"mirror"` + health; a stop flag when it cannot bind; join stops old processes; crashfix and ramwatch are engine-only.
4. GUID-only markers → GUID + live-path binding; other-copy mode never binds or replaces the port.
5. RT 10 s quiet → 120 s + `.deploy-hold` + optional `.deploy-request.json` + gates.
6. Back-flow without a secret scan, and missing `token.json`/`credentials.json`/`*.pem`/`*.key` → mandatory secret names and a content scan with hold + alarm.
7. Mandatory ignores in the synced file → local `.stignore` before the include.
8. Back-port of deletions → never; re-apply instead.
9. `.hubtmp` inside `web/` → temp files outside the live tree; web mtime kept, then a final touch.
10. 30-day purge of retired folders → never auto-deleted.
11. Per-file mtime merge ("adopt" / "newest wins") → whole-app choice + export of the losing side.
12. Outbox rewriting `_fire` with an unverified lookup → minimal unsure freeze; resolution only by GET; auto-unfreeze only after T10.
13. Exe checked against the zip SHA → the zip is served and verified.
14. `.claude` synced including worktrees → `settings.local.json` and `worktrees` ignored; `.claude/` never deployed; `launch.json` → dev copy.
15. `autoAcceptFolders=true` → false.
16. A commit-hook script in a synced folder → no hooks; plain marker files only.
17. Fail-closed destroying held or paused orders → `SendRefused` skip semantics + loop gating + runtime alarms.
18. Busy-check restart race → drain gate in the watcher and supervisor.
19. Timeout double-fire → unsure.
20. BOM/CRLF in ignore files → raw bytes from the hub.
21. `/*/data` top level only → `data` at any depth.
22. 512 MB download cap → 100 MB.
23. Redirect loop when the marker is missing on asus → unknown = view-only, no redirect.
24. Failover with no fence → `claim` refuses while asus is the engine; credential fence; synced claim file → asus standby.
25. Practice-write label bypass → the practice host only, test mode only, with an explicit env flag.
26. Non-manifest auto-run → manifest required (suggested manifest + Claude writes it).
27. Deps auto-install off → on, `--only-binary`.
28. Launcher change and restart → none (a `cmd` change restarts).
29. `.env` only at the root → any depth.
30. Split blackout → a single 16:50-17:50 NY window.
31. Gate test ports clashing with 8798/8799 → 188xx, plus a retry on fixer overlap.
32. Missing static guard check, health without `is_engine`, a missing guard test passing → guard files and regex gate; engine pre-check; health requires `is_engine`.
33. Guard installed before pairing → applied after the bootstrap onto the winning code.
34. "Keys inert" claim → false; the token rotation is an owner step.
35. Seamless RT junction on home-pc → detection plus folder "rt" plus `/Reverse Trading` ignore.
36. Ask-mode friction → Hanko and TVC auto; RT auto after one yes; bootstraps auto when equal or missing.
37. Simple's immediate disable on folder loss → 10-minute grace.
38. Syncthing GUI without a password → `generate --gui-user/--gui-password`.
39. Simple's HKCU Run-key claim → join refuses under Claude; Startup shortcut from a normal shell.

**Disagreements resolved:**
- **RT deploy trigger** (ask / commit / auto): auto with 120 s quiet + hold + optional request file, after the owner's one-time approval. This is the closest to "no prompts" while keeping the real-money gate.
- **Outbox** (mandatory vs optional): mandatory only in its safe form, which never sends anything extra. T10 gates auto-unfreeze, not go-live, because nothing relies on OANDA rejecting duplicates.
- **Client mode** (exit vs redirector): redirector, which handles old supervisors, the callback forward and bookmarks.
- **"Newest file wins" offered** (judge 3) vs forbidden (judges 1-2): not offered.
- **Inferred auto-run when the entry point reads PORT** (judge 3): declined in favour of manifest-required, which costs no clicks because Claude writes the manifest.
- **Peer `/api/status` fencing** (judge 2): infeasible (PC apps are loopback-only), so it is replaced by the credential fence + claim file.
- **Gateway heartbeat graft:** taken, but activated only at the next natural gateway start (no forced restart of the only remote-access path).
- **Hanko origin-based `connect()`:** declined in favour of the redirector callback forward (needs no ActTrader acceptance of a new return URL).
- **New-app live root:** `C:\Users\princ\ServerApps` (no sibling RT junction, so no key borrowing).
