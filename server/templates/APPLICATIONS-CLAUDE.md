@SERVER-APPS.md

# Apps folder (synced by Home Cloud)

This folder is synced by Home Cloud with the server asus (`C:\Users\princ\Cloud\Apps` there). Apps here with a
`server-app.json` run on asus at `http://asus:<port>/`. The first line imports SERVER-APPS.md (full rules, the manifest
schema, an example app). If that import did not load, follow the fallback copy of the rules below; where the two ever
differ, SERVER-APPS.md wins. An app's own CLAUDE.md adds rules for that app. This file comes from the Home Cloud server
and may be replaced by it: do not edit it here.

<!-- rules:begin -->
## Rules for apps in this folder (Claude Code: always follow these)
1. **Manifest.** Every app that should run on the server has `server-app.json` in its top folder (schema in
   SERVER-APPS.md, section "The manifest"). Always write it when you create a web app here; a folder without one is
   files-only (the server only suggests one in `_server\suggested\<slug>\server-app.json`). Never add one to Reverse
   Trading, Hankotrade App or Trading View Copy: the server already knows them.
2. **Address and port.** Listen on `127.0.0.1` only (never `0.0.0.0`, never a LAN address) on the port the server gives
   the app: `{port}` in the manifest `run` command (for example `--port {port}`), or the `PORT` environment variable
   (`APP_PORT` is the same; `HOST` is `127.0.0.1`). Never hard-code a port in the code; a fixed manifest port must be in
   8800-8899. The app is opened at `http://asus:<port>/`.
3. **What the gateway lets through.** The owner-only gateway in front of every app forwards only GET and POST (other
   methods, CORS preflights and websockets are refused), request bodies up to 5 MB, no cookies and no Authorization
   header (so no logins or sessions), and only the request headers Content-Type, Accept, If-None-Match,
   If-Modified-Since, User-Agent, X-RT, X-TVC plus the names in the manifest `headers`. It returns only Content-Type,
   Cache-Control, X-Content-Type-Options, ETag and Last-Modified (no Set-Cookie, no Location: do not rely on redirects),
   buffers every whole response (no streaming; keep downloads small) and gives up after 120 s.
4. **Protect writes with a header.** Every POST must require a custom header (for example `X-WB: 1`) and get 403
   without it; list that header in the manifest `headers` (never Cookie or Authorization). Accept only the Host
   `127.0.0.1:<port>` or `localhost:<port>`, and if an Origin header is present it must be `http://127.0.0.1:<port>` or
   `http://localhost:<port>`. The page sends the header with `fetch(url, {method: "POST", headers: {"X-WB": "1"}})`.
5. **`data/` is for runtime state only.** Everything the app writes while running (settings, databases, logs, caches,
   uploads, tokens) goes under the app's `data/` folder. A folder named `data` at ANY depth is never synced, never
   deployed and never overwritten, and it is kept when the app is retired. Never write next to the code: on the server
   that counts as a code edit. Files that must ship as a starting point go in `data-seed/`; it is copied into `data/`
   once, on the first deploy, only if `data/` does not exist yet.
6. **Secrets only in `data/`** (for example `data/config.json`): never in code, manifests, tests, `data-seed/`, docs,
   commit messages or chat. These never sync anywhere: `.env`, `.env.*` (except `.env.example` and `.env.sample`),
   `*.pem`, `*.key`, `*.pfx`, `*.p12`, `*.kdbx`, `id_rsa*`, `id_ed25519*`, `secrets`, `secrets.json`,
   `credentials.json`, `token.json`, `tokens.json`, `hanko.json`. A file that looks like a key or token is held by the
   server's secret scan and raises an alarm.
7. **Pinned requirements with wheels.** Prefer the Python standard library (the server has Python 3.12, 64-bit, and no
   other packages). If the app needs packages, list them in `requirements.txt` with exact pins (`name==1.2.3`) and
   choose packages that ship Windows wheels for Python 3.12: the server installs into a private venv with
   `--only-binary=:all:`, so a package that needs a compiler blocks the deploy unless the manifest says
   `"allow_source_build": true`. Node apps need Node.js on the server first (the owner must OK that install).
8. **Tests with unittest, without network.** Give the manifest a `test` command, normally
   `["{python}", "-m", "unittest", "discover", "-s", "tests"]`. Tests run on the server with `HUB_STAGING=1`, the network
   blocked, no `data/` and no secrets, at low priority, for at most 900 s; they must not need the internet, a real
   account, a fixed port or anything outside the app folder. A failing test blocks the deploy.
9. **Hold and finish.** Before a change that takes several steps, create an empty file `.deploy-hold` in the app's top
   folder, and delete it when you are done (it is never removed automatically and turns amber after 12 h). When a change
   is complete, write `.deploy-request.json` (for example `{"by": "claude", "note": "what changed"}`) in the app's top
   folder as the LAST file you save: it skips the quiet wait.
10. **Read `_server\`, never write it.** The server writes `_server\` at the top of this folder: `STATUS.md`,
    `status.json`, `apps\<id>.json` (state, reason, address), `logs\<id>-last.txt` (check and test output),
    `suggested\`, `bootstrap\`, `conflicts\`. After a change, wait until `_server\apps\<id>.json` says `live` (or read why
    it is `waiting`, `blocked`, `held` or `rolled_back`) before telling the owner it is done.
11. **Merge conflicts by hand.** A `*.sync-conflict-*` file inside an app holds that app's deploys: merge the two
    versions into the real file, then delete the conflict copy. When a fix made on the server clashed with your change,
    the server's version is saved in `_server\conflicts\<id>\<stamp>\` with a `NOTE.txt`: merge whatever is still
    needed into the app (your version is the one that deploys). Never resolve by "newest file wins".
12. **Try changes in a `--dev` copy, never in a second live copy.** `python server.py --dev`, `dev.bat` or Claude's
    preview (`.claude/launch.json`) run a test copy of Reverse Trading (port 18770), Hankotrade App (18784) or Trading
    View Copy (18771) with its own data in `%USERPROFILE%\AppDev\<App>\data`; dev copies refuse every order. Run a new
    app locally on a free port in 18700-18769 with a scratch data folder. On a PC the three trading apps are screens of
    asus (`start.bat` opens `http://asus/`); never start one any other way.
13. **`trades: true` needs the guard.** An app that can place, change or close orders must set `"trades": true` in its
    manifest, send every order through a one-engine guard like Reverse Trading's `app/engine.py`
    (`engine.try_begin_send()` before anything is sent, `engine.end_send()` in `finally`), and ship
    `tests/test_engine_guard.py`. It deploys only after the owner clicks "Allow this app to trade", and each update
    waits for the owner's OK. Never edit or remove the guard in Reverse Trading or Hankotrade App (`app/engine.py`,
    `app/clientmode.py`, `tests/test_engine_guard.py`, the guarded send in `app/oanda.py` / `app/hanko.py`): a deploy
    without it is held. Never place, close or change a real trade while testing.
14. **One app per top folder.** Keep an app's manifest `id` forever: renaming the folder keeps its address and data.
    Deleting an app folder retires the app after 10 minutes (its data is kept on asus, nothing is deleted). Folders
    whose names start with `_` or `.` are never apps. Big files that are not code belong in the Cloud (Files) folder.
15. **Leave the sync files alone.** Never touch `.stfolder`, `.stignore`, `.stversions`, `~syncthing~*` files, `_server\`
    or any `data\` folder. To ignore more files on every computer, add Syncthing patterns to `.stglobalignore` in the top
    of this folder. `.git`, `.venv`, `node_modules`, `__pycache__`, `*.log`, `*.tmp` and `*.lnk` never sync, so each PC
    keeps its own git history and environments.
16. **A change never reloads the whole page.** When a running app changes, the owner must not see a reload or a flash,
    and must not lose what they typed or where they scrolled: only the changed part of the page is swapped. Build a page
    as a small shell plus features and use Home Cloud's `livepatch.js`: copy `http://asus:8790/web/lib/livepatch.js` into
    the app's own folder (for example `web\lib\livepatch.js`; the gateway sends no CORS headers, so a page cannot load it
    from the hub). The app serves `GET /api/ui/manifest`, `GET /api/ui/wait?since=<hash>` (answers as soon as the
    manifest changes, else after at most 25 s) and each feature version at `/app/features/<name>/<hash>/index.js`, which
    exports `meta`, `mount(el, api, prevState)`, `unmount()` and `handover()`. Mark inputs and scroll boxes with
    `data-lp-key`. Never call `location.reload()` (or load the same page again) in app code; a changed page shell may
    reload only while the page is hidden, after `lp.saveAll()`. Reverse Trading and Trading View Copy keep their own
    `shell.js`, which follows the same rule. Details: section "Changing a page without reloading" below.
17. **Claude inside an app uses Home Cloud's Claude.** Never call `claude -p` with no tools, a few lines of text and no
    memory: Claude then cannot look at anything, forgets what was said and has to guess (that is why a Claude inside an
    app can seem much worse than Claude Code). The app's server (not the page) sends the owner's message to
    `http://127.0.0.1:8790/api/assistant/send` (POST, header `X-HUB: 1`, body with `session`, `text` and `app`, the
    app's manifest `id`), keeps the returned `session` with that chat and sends it with every later message, and reads
    the answer with `GET http://127.0.0.1:8790/api/assistant/poll?session=<id>&after=<seq>&wait=20`. Claude then works
    as it does in a terminal: it reads the app's files and status and remembers the whole conversation. An app that
    must get a fixed answer format may run Claude Code itself, but only the same way: read tools, the app folder and a
    `CLAUDE.md`, the context as files it can open, `--resume` with the same session for the whole chat, effort high, the
    answer from the last `result` message, checked. Details: section "Claude inside an app" below.
<!-- rules:end -->

## Manifest example (`server-app.json`, fallback copy)
```json
{"schema": 1, "id": "weather-board", "name": "Weather Board",
 "run": ["{python}", "server.py", "--port", "{port}"],
 "port": "auto", "health": "/", "headers": ["X-WB"],
 "requirements": "requirements.txt", "allow_source_build": false,
 "test": ["{python}", "-m", "unittest", "discover", "-s", "tests"], "import_check": null,
 "deploy": "auto", "restart": "kill", "trades": false, "protected": false}
```
