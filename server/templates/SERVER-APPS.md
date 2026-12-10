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

## Changing a page without reloading
The owner keeps an app open while Claude changes it. With `livepatch.js` (rule 16) the page swaps a changed feature in
place: the new version is loaded next to the old one, gets the old one's `handover()` (and the `data-lp-key` fields
and scroll positions), and replaces it in one frame. A new version that fails to load or mount is not put in place: the
old one keeps running and `onProblem` reports it. When a deploy restarts the app, the page keeps running and picks up
the new manifest as soon as the app answers again.

What the app's server provides:
- `GET /api/ui/manifest`: `{"hash": "<all>", "shell": "<shell hash>", "features": {"<name>": {"hash": "<hash>", "title": "Forecast", "order": 10}}}`.
  Each feature's `hash` is a hash of its files, so it changes only when that feature changes; `shell` is the hash of
  the page shell (the HTML, `livepatch.js` and the shared CSS).
- `GET /api/ui/wait?since=<hash>`: the same manifest, as soon as its `hash` differs from `since`, or after at most 25 s.
- `GET /app/features/<name>/<hash>/index.js` (and `style.css` next to it): that feature's files.

The page shell (`web\index.html` loads it as `<script type="module">`):
```js
import {LivePatch} from './lib/livepatch.js';
const lp = new LivePatch({
  stage: document.getElementById('stage'),
  createApi: (name) => ({post: (url, body) => fetch(url, {method: 'POST', headers: {'X-WB': '1'}, body: JSON.stringify(body)})}),
  onNav: (list) => drawMenu(list),
  onProblem: (p) => console.warn('not updated:', p.feature, p.stage)});
await lp.start();
lp.activate('forecast');
```
A feature (`web\features\forecast\index.js`):
```js
export const meta = {title: 'Forecast', order: 10};
let out = null;
export function mount(el, api, prevState) {
  el.innerHTML = '<input data-lp-key="city" placeholder="City"><button>Show</button><div class="out"></div>';
  out = el.querySelector('.out');
  out.textContent = (prevState && prevState.text) || '';
  el.querySelector('button').onclick = async () => {
    const r = await api.post('/api/forecast', {city: el.querySelector('input').value});
    out.textContent = (await r.json()).text;
  };
}
export function unmount() { out = null; }
export function handover() { return {text: out ? out.textContent : ''}; }
```
The city typed in the box (`data-lp-key="city"`) and the text shown (`handover()`) stay when a new version of the
feature replaces this one.

## Claude inside an app
Why a Claude inside an app can act badly while Claude Code in a terminal understands everything: it is the same model,
but it is given much less.
- **No tools.** Claude Code opens files, searches and checks before it answers. Run with no tools, Claude can only
  guess from the few lines it was sent.
- **No memory.** Each message started a new Claude that saw only the last few messages, cut short. Claude Code keeps
  the whole conversation.
- **Too little context.** A large block of data cut at a fixed length, with no way to look at the rest.
- **One shot in a strict format.** It had to answer at once in a fixed shape, with no time to look or plan, and was
  never told when its answer could not be used.
- **No notes about the app.** No `CLAUDE.md`, low effort.

The fix is to give it the same things: Home Cloud's Claude (rule 17) has its tools, the app's folders and status, the
owner's rules in its `CLAUDE.md`, and one session per chat that remembers everything. The conversation also appears in
the Claude section of the Home Cloud app.

From the app's server (Python standard library):
```python
import json
import urllib.parse
import urllib.request

HUB = "http://127.0.0.1:8790"          # Home Cloud on the same PC (asus); a page cannot reach it, its server can


def hub(method, path, body=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(HUB + path, data=data, method=method,
                                 headers={"X-HUB": "1", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


def ask_claude(text, session=None, app_id=None):
    """Sends one message. Returns (session, turn): keep the session with the chat and send it with the next message."""
    r = hub("POST", "/api/assistant/send", {"session": session, "text": text, "app": app_id})
    return r["session"], r["turn"]


def read_answer(session, turn, after=0):
    """Waits up to 20 s for news. Returns (events, last seq seen, finished, final text)."""
    q = urllib.parse.urlencode({"session": session, "after": after, "wait": 20})
    r = hub("GET", "/api/assistant/poll?" + q)
    events = r["events"]
    last = events[-1]["seq"] if events else after
    final = "".join(e.get("text", "") for e in events if e["type"] == "result" and e.get("turn") == turn)
    finished = any(e["type"] == "turn_end" and e.get("turn") == turn for e in events)
    return events, last, finished, final
```
- The page asks its own server for news (each request at most 25 s: the gateway gives up after 120 s and an answer can
  take minutes), and its server calls `read_answer` with the last `seq` it has seen.
- Events: `text` (the answer as it is being written), `tool` (one line on what Claude is doing, for example reading a
  file), `result` (the final answer in `text`), `error`, and `turn_end` with `state` `done`, `stopped`, `timeout` or
  `error`. A `turn_end` with `asks` true means Claude asked the owner a question.
- Stop an answer: POST `/api/assistant/stop` with `{"session": "<id>"}`. Keep the session ids in the app's `data/`.
- Claude never trades, never reads secrets and asks before restarting a live trading app: those rules are in its
  `CLAUDE.md`. Do not put secrets or account data into the text you send.

## Where to look when something is wrong
- `_server\STATUS.md` (plain text, newest first) and `_server\apps\<id>.json`.
- `_server\logs\<id>-last.txt`: the checks and test output of the last deploy (never app data).
- The dashboard `http://asus:8790/`: Apps (state, deploy log, last 200 lines of the app log, buttons), Chat (ask Home
  Cloud "why is my app blocked?").
