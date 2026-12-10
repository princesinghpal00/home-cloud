# SERVER-APPS.md - how the apps in this folder run on the Home Cloud server

This folder is synced by **Home Cloud**: it is `APPLICATIONS` on the owner's PCs and `C:\Users\princ\Cloud\Apps` on the
server **asus**. Every app folder in it that has a `server-app.json` runs on asus and opens at `http://asus:<port>/` from
any of the owner's devices. Nothing is sent by hand and nothing has to be clicked: save, and about a minute later the new
version is live. Other PCs never download or install the apps; they just open the address.

This file comes from the Home Cloud server and may be replaced by it: do not edit it here.
Claude Code: the rules below apply to every app you create or change in this folder.

## How a change goes live
1. You save files in `<this folder>\<App>\` on any PC. Home Cloud syncs them to asus within seconds (big files take
   longer). The round coloured Home Cloud icon by the clock (green/blue/red/amber; a blue ring fills while uploading)
   is blue while syncing and green when everything is synced. Windows usually hides new icons: click the ^ arrow next
   to the clock and drag the round Home Cloud icon onto the taskbar.
2. When the app has had no changes for its quiet time (new apps 20 s, Trading View Copy 30 s, Hankotrade App 60 s,
   Reverse Trading 120 s) and the sync is complete, the server copies the app to a stage and checks it: no hold, no
   conflict copies, compile, optional import check, dependencies, tests.
3. Only if every check passes does the server replace the live copy and restart the app. Live copies of new apps are in
   `C:\Users\princ\ServerApps\<id>\` on asus; nothing ever runs from this synced folder.
4. A change that fails a check is **blocked** (the old version keeps running). A change that starts but is unhealthy or
   crash-loops within 10 minutes is **rolled back** to the previous version automatically. The reason is always in
   `_server\STATUS.md`, `_server\apps\<id>.json` and on the dashboard `http://asus:8790/` (Apps tab).
5. Reverse Trading (real money) is extra careful: it updates only after 2 quiet minutes, never between 16:50 and 17:50
   New York time, never while an order is being sent, and only with the owner's approval (a click on the dashboard, or
   the owner's one-time standing OK for automatic updates).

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
<!-- rules:end -->

## The manifest `server-app.json`
```json
{"schema": 1, "id": "weather-board", "name": "Weather Board",
 "run": ["{python}", "server.py", "--port", "{port}"],
 "port": "auto", "health": "/", "headers": ["X-WB"],
 "requirements": "requirements.txt", "allow_source_build": false,
 "test": ["{python}", "-m", "unittest", "discover", "-s", "tests"], "import_check": null,
 "deploy": "auto", "restart": "kill", "trades": false, "protected": false}
```
| Field | Meaning |
|---|---|
| `schema` | Always `1`. |
| `id` | `[a-z0-9-]{2,40}`, never changes. Port, live folder and data follow the id. If it is missing, the server derives it from the folder name and writes it in once the file has been unchanged for 60 s. |
| `name` | Shown on the dashboard: letters, digits, space, `_`, `.`, `-`, at most 40, starting with a letter or digit. |
| `run` | The start command as a list (no shell), run inside the live folder (so relative paths work). `{python}` is the app's own venv Python (or Python 3.12 when there is no `requirements.txt`) and `{port}` its port. |
| `port` | `"auto"` (recommended: the first free port in 8800-8899, kept forever) or a fixed free port in 8800-8899. |
| `health` | Path the server GETs after each restart (Host `127.0.0.1:<port>`); it must answer with a status below 500 within 90 s. |
| `headers` | The extra request headers the gateway forwards, such as the write header. Never Cookie or Authorization. |
| `requirements` | `"requirements.txt"` or `null`. |
| `allow_source_build` | `false` unless a package truly has no wheel (the owner should know). |
| `test` | The test command, or `null` (then only the compile check runs). |
| `import_check` | `null`, or a module name the server imports as a quick check (only if importing it does not start the app). |
| `deploy` | `"auto"` (default), `"ask"` (waits for the owner's click) or `"off"`. |
| `restart` | `"kill"` (the server stops the old process; the new version starts within about 10 s) or `"self"` (only for apps that watch and restart themselves). |
| `trades` | `false`. `true` only with the guard (rule 13); it forces `"ask"`. |
| `protected` | `true` keeps the app running even if its folder disappears from this synced folder. |

## A minimal app that follows the rules
`server.py` (Python standard library only):
```python
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = int(sys.argv[sys.argv.index("--port") + 1]) if "--port" in sys.argv else int(os.environ.get("PORT", "18700"))
DATA = Path(__file__).resolve().parent / "data"          # runtime state only (rule 5)
LOCAL = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
PAGE = b"""<!doctype html><meta charset="utf-8"><title>Hello</title><h1>Hello from asus</h1>
<script>fetch("/api/save", {method: "POST", headers: {"X-HELLO": "1", "Content-Type": "application/json"},
  body: JSON.stringify({seen: Date.now()})});</script>"""


class Handler(BaseHTTPRequestHandler):
    def reply(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.headers.get("Host") not in LOCAL:
            return self.reply(403, {"error": "forbidden"})
        if self.path == "/":
            return self.reply(200, PAGE, "text/html; charset=utf-8")
        self.reply(404, {"error": "not found"})

    def do_POST(self):
        origin = self.headers.get("Origin")
        if (self.headers.get("Host") not in LOCAL or self.headers.get("X-HELLO") != "1"
                or (origin and origin.split("//", 1)[-1] not in LOCAL)):
            return self.reply(403, {"error": "forbidden"})
        n = int(self.headers.get("Content-Length") or 0)
        if n > 5 * 1024 * 1024:
            return self.reply(413, {"error": "too large"})
        if self.path != "/api/save":
            return self.reply(404, {"error": "not found"})
        DATA.mkdir(exist_ok=True)
        (DATA / "last.json").write_bytes(self.rfile.read(n))
        self.reply(200, {"ok": True})


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
```
`server-app.json`: `{"schema": 1, "id": "hello", "name": "Hello", "run": ["{python}", "server.py", "--port", "{port}"], "port": "auto", "health": "/", "headers": ["X-HELLO"], "requirements": null, "test": null, "deploy": "auto", "restart": "kill", "trades": false, "protected": false}`

## Where to look when something is wrong
- `_server\STATUS.md` (plain text, newest first) and `_server\apps\<id>.json`.
- `_server\logs\<id>-last.txt`: the checks and test output of the last deploy (never app data).
- The dashboard `http://asus:8790/`: Apps (state, deploy log, last 200 lines of the app log, buttons), Chat (ask Home
  Cloud "why is my app blocked?").
