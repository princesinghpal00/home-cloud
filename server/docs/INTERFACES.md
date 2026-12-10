# Home Cloud hub core (U4): interfaces for the other units

This is the contract that U5 (deployer), U6 (dashboard), U7 (join) and U11 (chat/doctor/agents) build against.
It describes the code in this folder exactly; if the code and this file ever disagree, the code is wrong.
Everything is Python 3.12 standard library only (`C:\Users\princ\AppData\Local\Programs\Python\Python312\python.exe`).

Owner-visible name: **Home Cloud**. Internal names: folder `C:\Users\princ\ServerHub\`, `hub.py`, package `hub`.

Contents
1. Layout and process model
2. `ctx`: the object every module gets
3. Module contract (start/stop/init/CLI, background threads, load order)
4. `ctx.web`: routes, requests, responses, security, static files
5. `ctx.st`: Syncthing REST client (+ offline config.xml edits)
6. `ctx.stproc`: Syncthing process keeper
7. `ctx.events`: Syncthing event stream
8. `ctx.state`: JSON state helpers and the promote journal
9. `ctx.alarms`
10. `ctx.conf`: hub.json
11. `ctx.paths`
12. Logging
13. `ctx.marker` (engine.json), `ctx.fence`, `ctx.apphealth`, `ctx.tsserve`, `ctx.compress`
14. `hub.ignore.Matcher`
15. Routes owned by U4
16. CLI
17. Test instances (subprocess and in-process), `hub.testkit`, `FakeST`
18. Syncthing v2.1.7 facts (verified against the real binary)
19. Rules for every module

---

## 1. Layout and process model

```
ServerHub\                       code root (ctx.paths.code_root) - and, on asus, also the home (ctx.paths.home)
  hub.py                         CLI + "serve" entry point (puts its own folder first on sys.path)
  hub\__init__.py                __version__, NAME, LIVE_HOME, MODULE_ORDER, CORE_SERVICES
  hub\core.py                    HubContext, build_ctx(), Hub (start/stop services, load modules), reload watcher
  hub\cli.py                     the commands of section 16
  hub\config.py  log.py  state.py  alarms.py  web.py  st.py  stproc.py  events.py  tsserve.py
  hub\engine_marker.py  fence.py  apphealth.py  ignore.py  compress.py  testkit.py
  templates\stignore-apps.txt stignore-single.txt stignore-files.txt stglobalignore.txt   (UTF-8, no BOM, LF)
  web\index.html                 placeholder (U6 replaces web\*)
  docs\INTERFACES.md             this file
  tests\u4_*.py                  U4 tests (tests\u4_support.py = shared helpers, no tests)
  hub.json  engine.json  secrets\  syncthing\  syncthing-home\  state\  releases\  stage\  tmp\  retired\  trash\
  logs\  downloads\  doctor\  agent\                       (home content, created by "hub.py init")
```
`--home DIR` moves everything in the last two lines (the instance data) to DIR; the code (hub\, web\, templates\, docs\,
tests\) is always taken from the folder that holds hub.py.

`hub.py serve --port 8790` runs one process (started by the launcher as an extra app, `pythonw hub.py serve --port {port}`):
1. builds `ctx` (config, paths, logging, state, alarms, marker, st client, keeper, events, tsserve, apphealth, fence),
2. binds `127.0.0.1:<port>` with `SO_EXCLUSIVEADDRUSE` (a second hub cannot bind: `serve` exits with code 4),
3. registers the U4 routes (section 15),
4. starts the core services in this order: keeper (`ctx.stproc`), events (`ctx.events`), tsserve (`ctx.tsserve`),
   apphealth (`ctx.apphealth`), fence (`ctx.fence`),
5. imports and starts the modules in `hub.MODULE_ORDER` (addendum H7):
   `hub.agents, hub.chat, hub.doctor, hub.compress, hub.deploy, hub.backport, hub.massdelete, hub.views, hub.files, hub.pairing`
   A module that does not exist is logged ("module hub.x not present; skipped") and skipped (`error: "absent"`).
   A module whose import fails for another reason (e.g. it imports something missing) is logged with its traceback
   (`error: "import failed: ..."`). A module whose `start(ctx)` raises is logged and marked
   (`error: "start failed: <Type>: <text>"`). A module without `start` gets `error: "no start(ctx)"`. The hub keeps running.
6. starts answering HTTP (every route registered in steps 3-5 is live before the first request is served),
7. if `hub.reload` is true (live default; `--no-reload` turns it off): every 5 s it checks `hub.py` and `hub\*.py`; when
   they changed, then stayed unchanged for 5 s and all compile, the hub stops cleanly and exits 0 (the launcher starts it
   again with the new code). A change that does not compile is logged once and the running version stays.

Syncthing is started through WMI (`Win32_Process Create`), so killing the hub never stops sync.

## 2. `ctx`

`ctx` is a `hub.core.HubContext` (a `types.SimpleNamespace` subclass). Fields:

| field | type | what |
|---|---|---|
| `ctx.conf` | `hub.config.Config` (a `dict`) | hub.json, defaults filled in, validated (section 10) |
| `ctx.paths` | `hub.config.Paths` | every path (section 11) |
| `ctx.log` | `logging.Logger` "hub" | use `ctx.logger("deploy")` for a child logger "hub.deploy" |
| `ctx.state` | `hub.state.State` | JSON state helpers rooted at `paths.state` (section 8) |
| `ctx.alarms` | `hub.alarms.Alarms` | section 9 |
| `ctx.marker` | `hub.engine_marker.Marker` | engine.json of THIS instance (section 13) |
| `ctx.st` | `hub.st.ST` | Syncthing REST client (section 5); a `testkit.FakeST` in in-process tests |
| `ctx.stproc` | `hub.stproc.Keeper` | Syncthing process keeper (section 6) |
| `ctx.events` | `hub.events.Events` | Syncthing event stream (section 7) |
| `ctx.web` | `hub.web.Web` | HTTP server + router (section 4); `None` in a CLI ctx |
| `ctx.tsserve` | `hub.tsserve.TsServe` | tailnet Serve reconcile (section 13) |
| `ctx.apphealth` | `hub.apphealth.AppHealth` | legacy app /api/status watcher (section 13) |
| `ctx.fence` | `hub.fence.Fence` | engine-claim fence (section 13) |
| `ctx.compress` | `hub.compress.Compressor` or None | set by the module `hub.compress` when it starts (section 13) |
| `ctx.test` | `bool` | True for every instance whose home is not `C:\Users\princ\ServerHub` |
| `ctx.offline` | `bool` | True in the CLI ctx (no server, alarms not written to disk) |
| `ctx.home` | `pathlib.Path` | = `ctx.paths.home` |
| `ctx.version` | `str` | hub version (`hub.__version__`) |
| `ctx.started` | `float` | epoch seconds when the ctx was built |
| `ctx.stopping` | `threading.Event` | set when the hub shuts down; every loop must end when it is set |
| `ctx.modules` | `dict` | `{"hub.deploy": {"loaded": bool, "error": str, "obj": <start() return>, "module": <module>}, ...}` (`obj`/`module` only when loaded) |
| `ctx.agents`, `ctx.chat`, `ctx.doctor`, ... | set by other units' modules | look them up lazily: `getattr(ctx, "chat", None)` |

Methods:
- `ctx.logger(name) -> logging.Logger` (child of "hub").
- `ctx.spawn(name, fn, *args, **kw) -> threading.Thread`: daemon thread named `hub-<name>`; an exception is logged with
  its traceback and ends that thread; tracked for shutdown.
- `ctx.every(name, interval_s, fn, first_delay_s=0.0) -> threading.Thread`: waits `first_delay_s`, then calls `fn()`
  repeatedly until `ctx.stopping` is set; exceptions are logged and the loop continues. If `fn` returns a number >= 0
  that number is the delay before the next call (only that once); otherwise `interval_s`.
- `ctx.on_stop(fn)`: `fn()` is called at shutdown (reverse registration order, each guarded by try/except).
- `ctx.sleep(seconds) -> bool`: waits on `ctx.stopping`; returns True when the hub is stopping (`if ctx.sleep(5): return`).
- `ctx.hub_status() -> dict` (served at `GET /api/hub/status`): `{"ok","name","version","test","pid","started",
  "uptime_s","port","modules":{name:{"loaded","error"}},"syncthing":<stproc.status()>,"events":<events.status()>,
  "tsserve":<tsserve.status()>,"apphealth":<apphealth.status()>,"fence":<fence.status()>,
  "compress":{"running"}|null,"alarms":{"red":n,"amber":n}}`.

Modules must look each other up lazily at call time: `chat = getattr(ctx, "chat", None); if chat: chat.post(...)`.
Never at import time, never in `start()` for something loaded later in the order.

## 3. Module contract

A module is `hub\<name>.py` in the package `hub`. The hub calls, when present:

```python
def start(ctx) -> object | None:     # REQUIRED. Register routes, set ctx.<name>, spawn threads. Return quickly.
def stop(ctx) -> None:               # optional; called at shutdown in reverse load order (after ctx.stopping is set),
                                     #   only for modules whose start() succeeded
def init(ctx) -> None:               # optional; called by "hub.py init" after the core init, in load order, with the
                                     #   CLI ctx. Must be idempotent (e.g. U11 creates doctor\CLAUDE.md here).
CLI = {"cmd-name": fn}               # optional; "hub.py cmd-name a b" calls fn(["cmd-name", "a", "b"], ctx) -> int
                                     #   (or fn(argv) if fn takes one parameter); the return value is the exit code
```

Background work: use `ctx.every(...)` or `ctx.spawn(...)`; loops wait with `ctx.sleep(s)` / `ctx.stopping.wait(s)`, so
shutdown is immediate. Threads are daemon threads; the hub joins them for at most 5 s at shutdown.
Routes: register in `start(ctx)` with `ctx.web.route(...)` (section 4). A (method, path) may be registered only once
(a duplicate raises `ValueError` at registration).
Stopping order: `ctx.stopping` is set, then `stop(ctx)` of each started module (reverse order), then `ctx.on_stop`
callbacks, then the HTTP server closes, then threads are joined (5 s). Nothing else is needed from a module.

CLI dispatch (`hub.py <cmd>`): built-in commands first (section 16); `deploy|hold|resume|rollback|mode|bootstrap` go to
`hub.deploy.cli(argv, ctx)` and `join-code` to `hub.pairing.cli(argv, ctx)`; anything else is looked up in the `CLI`
dicts of `MODULE_ORDER` + `hub.legacy`, first match wins. In every case `argv` starts with the command name, e.g.
`hub.py deploy weather-board` -> `hub.deploy.cli(["deploy", "weather-board"], ctx)`. A missing module/function prints
"<module> is not installed here" and exits 1.
`hub.py init` calls `hub.legacy.baseline(ctx)` (or `baseline()` if it takes no parameter) when `hub.legacy` exists.
The CLI `ctx` is built by `build_ctx(home, config, offline=True)`: config, paths, state, alarms (in memory only; never
overwrites the running hub's `state\alarms.json`), marker, st, keeper, tsserve... but no web server and no threads.

U5: on a LIVE install, `hub.json["legacy"]` is filled (when missing/empty) from `hub.legacy.DEFAULTS` (dict) or
`hub.legacy.defaults()`; without `hub.legacy` the spec 4.2 table built into `hub.config.LEGACY_FALLBACK_JSON` is used.
In a TEST instance `legacy` defaults to `{}`: list your legacy entries (pointing at temp copies) in the test hub.json;
every `legacy.<id>.live` is checked by the test-isolation rules (section 17).

## 4. `ctx.web`

```python
from hub import web
@ctx.web.route("GET", "/api/apps/<id>")                 # decorator form
def app_detail(req):
    return 200, {"ok": True, "id": req["params"]["id"]}
ctx.web.route("POST", "/api/apps/<id>/deploy", max_body=64*1024)(handler)
ctx.web.add_route("GET", "/api/tool/x", handler, local_only=True)    # same thing, non-decorator
```

Signature: `ctx.web.route(method, pattern, *, max_body=1_048_576, local_only=False)` returns a decorator;
`ctx.web.add_route(method, pattern, handler, *, max_body=..., local_only=...)`.
- `method`: "GET" or "POST" (anything else raises `ValueError`; the gateway forwards only these). A GET route also
  answers HEAD (same headers, no body).
- `pattern`: starts with `/`; an exact path, or with placeholders `<name>` (one segment, `[^/]+`) and `<name:path>`
  (the rest, may contain `/`). Matching uses the percent-decoded path without the query string. Exact routes first,
  then patterns in registration order. Unknown path -> 404; known path with another method -> 405 with `Allow`.
- `max_body`: bytes; a larger Content-Length gets 413 before the body is read. POST without Content-Length -> 411;
  `Transfer-Encoding` (chunked) -> 411; bad Content-Length -> 400.
- `local_only=True`: 403 when `web.from_gateway(req)` is true (below). Use it for the U11 `/api/tool/*` routes.

`req` is a `hub.web.Request` (a `dict` subclass; keys also readable as attributes: `req.path`):
| key | value |
|---|---|
| `method` | "GET", "HEAD", "POST" |
| `path` | URL path, percent-decoded, without query |
| `query` | `{name: first value}` (str) |
| `query_all` | `{name: [values]}` |
| `body` | `bytes` (b"" for GET) |
| `headers` | `{lower-case name: value}` |
| `params` | `{placeholder: value}` from the pattern |
| `json` | parsed JSON body (dict/list; UTF-8, a BOM is accepted) or None when the body is empty or not JSON |
| `json_error` | parse error text or "" |
| `client` | `("127.0.0.1", port)` |
| `ctx` | the hub ctx |
(`_server_port`, `_web`, `_peer_pid` are internal.)

Helpers in `hub.web`:
- `web.json_body(req) -> dict`: the JSON object body, or raises `HttpError(400)`.
- `web.HttpError(status, message, **extra)`: raise from a handler -> that status, body `{"ok": false, "error": message, **extra}`.
- `web.File(path, ctype=None, filename=None, headers=None)`: return as body to stream a file (64 KB chunks);
  `filename` adds `Content-Disposition: attachment`.
- `web.from_gateway(req) -> bool`: True when any `x-forwarded-*` / `forwarded` / `tailscale-*` header is present, or the
  Host is not exactly `127.0.0.1:<port>` / `localhost:<port>`, or the request's TCP peer is the gateway process (the
  pid listening on 127.0.0.1:9770, found with `GetExtendedTcpTable`, cached 30 s; `ctx.web.gateway_ports` = `(9770,)`).
  The real gateway strips Tailscale/forwarded headers and rewrites Host, so only the peer-pid test can see it.
- `web.peer_pid(req) -> int | None`, `web.pid_listening(port) -> int | None`, `web.tcp_table()`.

Handler return value: `(status, body)` or `(status, body, ctype)` or `(status, body, ctype, headers_dict)`; a bare
`dict`/`list` means `(200, it)`; `None` means 204 with an empty body.
- `dict`/`list` body -> JSON (`application/json; charset=utf-8`), `ensure_ascii=False`, `default=str`.
- `str` -> `text/plain; charset=utf-8` unless `ctype` is given. `bytes` -> `ctype` or `application/octet-stream`.
- `web.File(...)` -> streamed. `None` body -> empty.
Exceptions from a handler: `HttpError` -> its status; `ValueError` -> 400; `PermissionError` -> 403;
`FileNotFoundError`/`KeyError` -> 404; `RuntimeError` -> 409; `TimeoutError` -> 504; anything else -> 500 (traceback
logged; the client sees only `{"ok":false,"error":"internal error"}`). Every error body is `{"ok": false, "error": "..."}`.

Security (applied before routing, on every request, static files included):
- Host must be `127.0.0.1:<port>` or `localhost:<port>` (the gateway rewrites Host to that) -> else 403 `bad host`.
- Methods other than GET/HEAD/POST -> 405. A NUL in the path -> 400.
- POST: header `X-HUB: 1` exactly -> else 403 `missing X-HUB header`; `Origin` absent or matching
  `^http://(127\.0\.0\.1|localhost):\d+$` -> else 403 `bad origin` (`null` is refused).
- Every response: `X-Content-Type-Options: nosniff`, `Cache-Control: no-store` (static files: `no-cache`),
  `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`.
- Only POSTs and errors (status >= 400) are logged (the dashboard polls every 3 s).

Static files: `GET /` serves `web\index.html`; `GET /web/<path>` serves files under `web\` (no empty, `.` or `..`
segment, no drive, no `:`, no backslash, must resolve inside `web\`; anything else 404). Types: html, js/mjs
(text/javascript), css, svg, png, ico, json, txt, woff2, map, webmanifest. The folder is `ctx.paths.web` (code root).
U6 replaces `web\index.html` and adds its own files.

Other: `ctx.web.port` (int), `ctx.web.url(path="/")` -> `"http://127.0.0.1:<port>" + path`, `ctx.web.routes()` -> list of
`(method, pattern)` in registration order.

## 5. `ctx.st` (Syncthing REST)

`hub.st.ST(gui, apikey_fn=None, timeout=15.0, listen="", max_kbps=4000)`. Every call sends `X-API-Key` (from
`apikey_fn()`, which reads `secrets\syncthing.json`), talks to `http://<gui>` directly (never through a proxy), and raises:
- `hub.st.STDown` (subclass of `STError` and `ConnectionError`): Syncthing not reachable, Syncthing disabled for this
  instance (`gui` = ""), or `st.blocked` is set (the keeper found something else on the port).
- `hub.st.STAuthError` (subclass of `STError`): 401/403 (wrong key, i.e. not our Syncthing).
- `hub.st.STError(status, text)`: any other non-2xx answer (`.status`, `.text`); status 0 = refused locally.
Results are the parsed JSON (dict/list), `None` for an empty body, or `str` for a text answer.

Raw: `get(path, params=None, timeout=None)`, `post(path, body=None, params=None, timeout=None)`, `put(...)`, `patch(...)`,
`delete(path, params=None, timeout=None)`. `path` starts with `/rest/`; `params` values of None are dropped.

| method | REST |
|---|---|
| `health() -> bool` | GET /rest/noauth/health == {"status":"OK"} (no key; never raises) |
| `ping() -> bool` | GET /rest/system/ping (never raises) |
| `status() -> dict` | GET /rest/system/status |
| `version() -> dict` | GET /rest/system/version (`{"version":"v2.1.7",...}`) |
| `my_id() -> str` | status()["myID"] |
| `connections() -> dict` | GET /rest/system/connections (`{"connections":{id:{connected,address,...}},"total":{...}}`) |
| `system_error() -> dict` | GET /rest/system/error |
| `restart()` / `shutdown()` | POST /rest/system/restart / shutdown |
| `config() -> dict`, `put_config(cfg)` | GET/PUT /rest/config |
| `options() -> dict`, `patch_options(d)` | GET/PATCH /rest/config/options |
| `gui_config() -> dict` | GET /rest/config/gui |
| `apply_options(pc=False, listen=None) -> list` | if any spec 3.1 value differs, PATCH all of them (`options_31(listen or st.listen, st.max_kbps, pc)`); returns the mismatches it fixed ([] = nothing to do) |
| `check_options(pc=False, listen=None) -> list[str]` | mismatches against 3.1 ([] = all good) |
| `restart_required() -> bool` | GET /rest/config/restart-required |
| `folders() -> list`, `folder(fid) -> dict` | GET /rest/config/folders[/fid] |
| `devices() -> list`, `device(id) -> dict` | GET /rest/config/devices[/id] |
| `add_device(id, name, addresses=("dynamic",), **extra)` | defaults/device template + autoAcceptFolders=false, introducer=false; POST /rest/config/devices |
| `remove_device(id)` | DELETE /rest/config/devices/id |
| `add_folder(fid, path, label, ftype="sendreceive", versioning=None, devices=(), require_ignores=True, **extra)` | defaults/folder template + spec 3.2 options (`hub.st.FOLDER_32`: fsWatcherEnabled, fsWatcherDelayS=2, rescanIntervalS=3600, maxConflicts=10, minDiskFree 5 %, caseSensitiveFS=false, junctionsAsDirs=false); our own device is always included; raises `STError(0, ...)` BEFORE calling Syncthing if `.stignore` or `.stglobalignore` is missing in `path` (spec 3.3; write them first with `hub.ignore.write_folder_ignores`); POST /rest/config/folders |
| `remove_folder(fid)` | DELETE /rest/config/folders/fid |
| `share(fid, dev)` / `unshare(fid, dev)` | PATCH the folder's device list (share is a no-op if present) |
| `set_folder_type(fid, ftype)` | PATCH {"type"} (sendreceive/sendonly/receiveonly/receiveencrypted, else ValueError) |
| `pause_folder(fid, paused=True)` | PATCH {"paused"} |
| `db_status(fid) -> dict` | GET /rest/db/status?folder= |
| `completion(fid=None, dev=None) -> dict` | GET /rest/db/completion |
| `need(fid, page=None, perpage=None)` | GET /rest/db/need |
| `localchanged(fid, page=None, perpage=None) -> dict` | GET /rest/db/localchanged |
| `revert(fid)` / `override(fid)` | POST /rest/db/revert / override |
| `scan(fid=None, sub=None)` | POST /rest/db/scan (returns when the scan is done; timeout 120 s) |
| `ignores(fid) -> dict`, `set_ignores(fid, lines)` | GET/POST /rest/db/ignores (`{"ignore":[lines of .stignore],"expanded":[...]}`) |
| `folder_errors(fid) -> dict` | GET /rest/folder/errors |
| `versions(fid) -> dict` | GET /rest/folder/versions?folder= (`{path: [{"versionTime","modTime","size"}]}`) |
| `restore_versions(fid, {path: versionTime})` -> dict of errors | POST /rest/folder/versions?folder= |
| `pending_devices() -> dict`, `pending_folders() -> dict` | GET /rest/cluster/pending/devices / folders |
| `dismiss_pending_device(id)` | DELETE /rest/cluster/pending/devices?device= (404 ignored) |
| `ignore_device(id, name="", address="")` | adds to config `remoteIgnoredDevices` (GET + PUT /rest/config) and dismisses the pending entry |
| `events(since=0, types=None, timeout=60, limit=None) -> list` | GET /rest/events (long poll; see section 18 for the subscription behaviour) |

Helpers: `hub.st.versioning_simple(keep, days)`, `hub.st.versioning_trashcan(days)` -> versioning dicts;
`hub.st.options_31(listen, max_kbps=4000, pc=False) -> dict` (the exact 3.1 option values, REST names; `pc=True` adds
`reconnectionIntervalS=10`); `hub.st.check_options_dict(opts, listen, max_kbps, pc)`;
`hub.st.apply_options_xml(config_xml, gui, listen, apikey, max_kbps=4000, pc=False) -> list` (offline edit while
Syncthing is stopped: 3.1 options, `<gui enabled="true" tls="false">`, address, apikey; keeps CRLF; atomic);
`hub.st.read_xml_apikey(path)`, `hub.st.read_xml_gui(path)`, `hub.st.new_apikey()`, `hub.st.new_password()`.
`ctx.st.gui` is the address; `ctx.st.enabled` is False when this instance has no Syncthing.

## 6. `ctx.stproc` (keeper)

`hub.stproc.Keeper(ctx)`; `ensure()` runs every 15 s in the hub (service "keeper").
- `status() -> dict`: `{"enabled","manage","gui","listen","device_id","running","adopted","pid","since","down_since",
  "starts","last_start","next_start","last_error","version","foreign"}` (`running`/`adopted` = REST health OK and
  verified as our own Syncthing; `foreign` = why the process on the port is not ours, or "").
- `init_home() -> dict`: (used by `hub.py init`) creates `secrets\syncthing.json` (`{"apikey","gui_user":"hub",
  "gui_password"}`) if missing, runs `syncthing generate --home=<home> --gui-user=hub --gui-password=- --no-port-probing`
  with the password on stdin when the home is new, then `apply_options_xml`. If our Syncthing is already running it is
  adopted and the options are applied through REST instead. Returns `{"generated","changes","running","device_id"}`
  or `{"skipped": why}` (no GUI configured / exe missing).
- `prepare_config() -> list`: re-applies the 3.1 options to config.xml (only while Syncthing is stopped).
- `start(wait_s=0) -> int|None`: refuses (`STError`) if anything listens on the GUI port; `prepare_config()`; then starts
  `"<exe>" serve --home=<home> --no-browser --no-console --no-upgrade --log-file=<logs\syncthing.log> --log-max-size=10485760 --log-max-old-files=3`
  through `powershell Invoke-CimMethod -ClassName Win32_Process -MethodName Create` with the command line in env vars
  (`HUB_ST_CMD`, `HUB_ST_DIR`), like RT's `supervisor.launch_detached`. Returns the WMI process id (the v2 monitor
  process; it starts the real Syncthing as its child). `wait_s` waits for REST health. Same path in test instances.
- `adopt() -> bool`: health OK, the API key works and `myID` equals our device id (from `syncthing device-id`) ->
  adopted; then, once per adoption, the 3.1 options are checked through REST and patched if they differ, and
  `ensure_base_folders()` runs. Something else on the port -> `st.blocked` is set, red alarm `syncthing-foreign`,
  and it is never touched (not even sent our API key again while it holds the port).
- `ensure_base_folders() -> list`: adds the asus folders that are missing (spec 3.2): `apps` (label Apps,
  `paths.apps_ws`, simple versioning keep 10 / 30 days) and `files` (label Files, `paths.files_ws`, keep 5 / 30 days),
  sendreceive, our device only, after writing their ignore files. Returns the ids added. Sharing with PCs is U7's job.
- `stop(timeout_s=20) -> bool`: True when nothing listens on the GUI port afterwards. `POST /rest/system/shutdown`; if
  still listening after the timeout, `taskkill /T /F` the pid listening on the GUI port and its parent if that is our
  syncthing.exe too (the monitor). Only processes whose image path is OUR configured `syncthing.exe` are killed;
  anything else -> returns False without touching it.
- `ensure()`: one keeper tick: adopt; or, when nothing listens and `manage` is true, start with backoff
  15/30/60/120/300 s (alarm `syncthing-init` amber if config.xml is missing); if OUR process holds the GUI port but REST
  has not answered for 90 s (counted from the first such tick and from the last start), kill it and start again.
  Alarm `syncthing-down`: amber after 60 s down, red after 10 min; cleared on adoption.
- `device_id(refresh=False) -> str` (cached; also saved in `state\syncthing.json`), `exe_info() -> {"version","sha256",
  "size","exists"}` (sha256 upper-case hex, cached by size+mtime), `secrets()`, `apikey()`, `ensure_secrets()`,
  `command_line()`, `exe`, `home`, `gui`, `gui_port`, `listen`, `enabled`, `manage`, `stop_on_exit`.
Live hub: the keeper never stops Syncthing at exit. Test instance: `syncthing.stop_on_exit` (default true in test
instances) stops it when `serve` ends.

## 7. `ctx.events`

Long-polls `GET /rest/events?since=<last>&timeout=55&events=<mask>` while our Syncthing is up (service "events").
Mask (`hub.events.EVENT_TYPES`): StateChanged, FolderSummary, FolderCompletion, ItemStarted, ItemFinished,
LocalIndexUpdated, RemoteIndexUpdated, RemoteChangeDetected, LocalChangeDetected, DeviceConnected,
DeviceDisconnected, DevicePaused, DeviceResumed, FolderErrors, FolderPaused, FolderResumed, FolderScanProgress,
PendingDevicesChanged, PendingFoldersChanged, ConfigSaved, StartupComplete, DownloadProgress, Failure.
- `subscribe(fn)`: `fn(raw_event)` for every event (dict with `id, globalID, time, type, data`).
- `on(type, fn)`: `fn(raw_event)` for one event type.
- `on_item(fn)`: `fn(folder, path, action, device, t)` once per `RemoteChangeDetected` (device = `data.modifiedBy`, the
  short device id of the PC that made the change) and once per `LocalChangeDetected` (device = `"local"`).
  `path` ALWAYS uses `/` separators (Syncthing v2.1.7 reports `A\b\new.txt` on Windows; the hub converts).
  `action` is as Syncthing reports it: "added" | "modified" | "deleted" (v2.1.7 reports a newly created file as
  "modified"). Directories produce items too (the raw event's `data.type` is "file" or "dir"; use
  `on("LocalChangeDetected", fn)` if you need it). `t` is epoch seconds (float) from the event time.
  ItemFinished is NOT sent to `on_item` (use `on("ItemFinished", fn)`; data `{item, folder, error, type, action}`).
- `dispatch(event)`: feed an event by hand (tests). `poll_once(timeout=55) -> n` (one long poll).
- `recent(types=None, limit=100) -> list`: from the last <= 1000 events kept in memory.
- `last_id`, `status() -> {"running","last_id","last_event_at","errors","resyncs"}`.
Callbacks run on the events thread, one at a time: keep them fast (queue work); exceptions are logged.
At hub start the backlog is skipped (only new events are delivered; state files cover the past). When Syncthing
restarts (event ids go backwards) the stream follows the new one from its start.

## 8. `ctx.state`

`hub.state` (module functions take absolute paths) and `ctx.state` (a `State(root=paths.state)`; its methods also
accept paths relative to `state\`, e.g. `ctx.state.read_json("apps/x.json")`):
- `read_json(path, default=None)`: missing, empty or garbled -> `default` (garbled files are logged once). BOM accepted.
- `write_json_atomic(path, obj, indent=1)`: UTF-8 (no BOM), LF, trailing newline; temp file
  `<name>.<pid>.<n>.hubtmp` in the same folder (every ignore template drops `*.hubtmp`), flush + fsync, `os.replace`
  retried for up to 10 s on PermissionError (a reader holding the file); the temp file never stays behind.
  Parent folders are created.
- `write_text_atomic(path, text)` (CRLF -> LF) / `write_bytes_atomic(path, data)`: same procedure.
- `update_json(path, fn, default=None) -> obj`: read-modify-write under a per-path lock (threads of this process);
  `fn(obj)` returns the new object (or mutates and returns None). `obj` is a copy of `default` when the file is missing.
- `append_jsonl(path, obj)`: one compact JSON line, appended under a per-path lock.
- `read_jsonl(path, limit=None) -> list` (bad lines skipped; `limit` = last N), `tail_lines(path, n=200, max_bytes=2_000_000)`.
- Journal (`state\journal\<id>.json`): `journal_begin(jid, data=None) -> path` (writes `{"id","state":"begun","at",**data}`),
  `journal_update(jid, **fields) -> dict` (adds `updated`; FileNotFoundError if there is none), `journal_done(jid)`
  (deletes it), `journal_pending() -> [dict]` oldest first (a garbled file appears as `{"id","state":"garbled",...}`),
  `journal_get(jid)`. Ids must not contain `\ / : * ? " < > |` (ValueError). The module-level versions take `root`
  (the state dir) first: `state.journal_begin(root, jid, data)`.

## 9. `ctx.alarms`

`hub.alarms.Alarms(file)`:
- `raise_(key, level, text) -> dict`: level "red" | "amber" (else ValueError). Same key again updates level/text and
  keeps `since`; identical repeats are no-ops.
- `clear(key) -> bool`; `clear_prefix(prefix) -> int`; `get(key) -> dict|None`; `count(level=None) -> int`.
- `list() -> [{"key","level","text","since"}]` (red first, then oldest first).
- `subscribe(fn)`: `fn(event, alarm)` with event "raised" | "changed" | "cleared" (exceptions are logged).
Alarms are kept in memory and in `state\alarms.json` (they survive a hub restart; whoever raised one clears it).
`hub.alarms.read_file(path) -> list` reads that file (the CLI uses it). `GET /api/alarms` -> `{"alarms": [...]}`.
Keys used by U4: `syncthing-down`, `syncthing-foreign`, `syncthing-init`, `engine-marker`, `engine-standby`,
`engine-claim`, `engine-claim-invalid` (red: a claim file that fails `fence.validate_claim`), `engine-lease` (amber:
the fence could not renew `fence_ok_at` for 60 s), `engine-<app_id>` (is_engine false), `unsure-<app_id>`,
`app-down-<app_id>`, `disk-low`, `tailnet-<port>`. Use your own prefix for new keys (e.g. `deploy-<app>`).

## 10. `ctx.conf` (hub.json)

`ctx.conf` is a `dict` subclass with the full config (defaults merged with the file, then with in-process overrides).
Read with normal dict access (`ctx.conf["paths"]["apps_ws"]`) or `ctx.conf.get_path("syncthing.gui", default)`.
Change and persist with `ctx.conf.update_and_save(fn)` (`fn(conf_dict)` mutates a copy; it is re-validated, test
isolation is re-checked, and only then written atomically; on error nothing changes). Never write hub.json by hand.
`ctx.conf.file` (where it is saved), `ctx.conf.home`, `ctx.conf.test`, `ctx.conf.save()`.

Defaults (live instance; `<home>` = `C:\Users\princ\ServerHub`):
```json
{"schema":1,
 "paths":{"apps_ws":"C:\\Users\\princ\\Cloud\\Apps","files_ws":"C:\\Users\\princ\\Cloud\\Files",
  "rt_ws":"C:\\Users\\princ\\Cloud\\Reverse Trading","extra_ws":"C:\\Users\\princ\\Cloud\\Extra",
  "cloud_root":"C:\\Users\\princ\\Cloud","live_apps_root":"C:\\Users\\princ\\OneDrive\\Desktop\\APPLICATIONS",
  "new_apps_live":"C:\\Users\\princ\\ServerApps","launcher_apps":"C:\\Users\\princ\\ReverseTradingGateway\\apps.json",
  "server_downloads":"C:\\Users\\princ\\Downloads",
  "python":"C:\\Users\\princ\\AppData\\Local\\Programs\\Python\\Python312\\python.exe"},
 "syncthing":{"exe":"<home>\\syncthing\\syncthing.exe","home":"<home>\\syncthing-home","gui":"127.0.0.1:8384",
  "listen":"tcp://127.0.0.1:22000","max_kbps":4000,"version":"","sha256":"","manage":true,"stop_on_exit":false},
 "tailnet":{"tcp_port":22000,"tcp_approved":false,"enabled":true,
  "legacy_http":{"80":"http://127.0.0.1:9770","8771":"http://127.0.0.1:9771","8784":"http://127.0.0.1:9784"}},
 "ports":{"hub":8790,"new_min":8800,"new_max":8899,"reserved":[8791,8792,8793,8794,8795,8796,8797,8798,8799]},
 "legacy":{ "...spec 4.2 table (hub.legacy.DEFAULTS when present, else hub.config.LEGACY_FALLBACK_JSON)..." },
 "rt_auto_approved":false,"deps_auto_install":true,"alerts":{"push":false},
 "apphealth":{"interval_s":30,"apps":{"reverse-trading":8770,"hankotrade":8784,"trading-view-copy":8771},
  "down_alarm_s":600,"disk_low_gb":3},
 "compress":{"enabled":true,"dirs":["C:\\Users\\princ\\Cloud","<home>\\releases","<home>\\retired"],
  "lzx_nightly":true,"window":["03:30","06:00"],"min_kb":8,"lzx_min_age_h":24,"lzx_batch":200,"pass_every_h":24,
  "measure_every_h":6,"skip_ext":["zip","7z","rar","gz","bz2","xz","zst","lz4","lzma","cab","jpg","jpeg","png","gif",
  "webp","heic","heif","avif","mp3","mp4","m4a","m4v","aac","ogg","opus","flac","mkv","mov","avi","webm","wmv",
  "pdf","docx","xlsx","pptx","odt","ods","odp","epub","jar","apk","msi","whl","iso","dmg","vhdx"]},
 "doctor":{"model":"sonnet"},
 "fence":{"wait_for_pcs_max_s":300},
 "hub":{"name":"Home Cloud","reload":true}}
```
Review 2026-12-10 additions: `fence.wait_for_pcs_max_s` (default 300; a number of seconds >= 0 after a hub start
after which the fence stops waiting for PCs that share "files", also when asus's Syncthing does not answer; null = wait
forever; validated), `deploy.bootstrap_quiet_s` (default 120: a bootstrap
waits this long after the last change from a PC), `hub.public_url` (optional; else `http://<fqdn>:8790/` with the fqdn
from `pairing.server_fqdn`, then `state\pairing.json` `last_addresses.fqdn`, then `asus.taila43958.ts.net`; used for
join lines, agent links and chat links; tailscale is never run for it).
`init` records `syncthing.version` and `syncthing.sha256` (upper-case hex) of the exe (H0).
Validation (`hub.config.ConfigError` with a readable message): `schema` 1; every `paths.*` absolute; `syncthing.gui`
`127.0.0.1:<port>` or `localhost:<port>` or "" (disabled); `syncthing.listen` `tcp://127.0.0.1:<port>` or a tailnet
`tcp://100.64-127.x.y:<port>` (F1 fallback) or ""; gui and listen both set or both empty; `max_kbps` int >= 0;
`manage`/`stop_on_exit` booleans; `tailnet.legacy_http` values `http://127.0.0.1:<port>`; ports ints; `apphealth.apps`
ports; `compress.window` `["HH:MM","HH:MM"]`, `compress.dirs` absolute. Unknown keys are kept (other units may add
their own top-level sections, e.g. `"pairing":{...}`). `hub.config.gui_port(gui)`, `hub.config.listen_port(listen)`.

Test-instance defaults differ (section 17).

## 11. `ctx.paths`

`hub.config.Paths` attributes (all `pathlib.Path`):
- code (always the folder holding hub.py): `code_root`, `pkg` (hub\), `hub_py`, `web`, `templates`, `docs`, `tests`.
- home: `home`, `conf_file` (hub.json unless `--config`), `marker` (engine.json), `secrets`, `st_secrets`
  (secrets\syncthing.json), `syncthing_dir` (syncthing\), `syncthing_exe`, `syncthing_home`, `syncthing_config`
  (syncthing-home\config.xml), `state`, `apps_state` (state\apps), `manifests` (state\manifests), `journal`
  (state\journal), `deploys_jsonl` (state\deploys.jsonl), `devices_json` (state\devices.json), `joins_json`
  (state\joins.json), `releases`, `stage`, `tmp`, `retired`, `trash`, `logs`, `hub_log` (logs\hub.log),
  `syncthing_log` (logs\syncthing.log), `deploy_logs` (logs\deploys), `downloads`, `doctor`, `doctor_runs`
  (doctor\runs), `agent`.
- from `hub.json paths`: `apps_ws`, `files_ws`, `rt_ws`, `extra_ws`, `cloud_root`, `server_dir` (apps_ws\_server),
  `live_apps_root`, `new_apps_live`, `launcher_apps`, `server_downloads`, `python`, `pythonw`, `claim_file`
  (files_ws\.server\engine-claim.json).
`paths.as_dict()` -> `{name: str}`; `paths.template(name)` -> `templates\<name>`; `paths.tree()` -> the home folders
`init` creates.

## 12. Logging

`logs\hub.log`, rotating 2 MB x 3, UTF-8, line format `2026-12-06 14:15:02 INFO hub.deploy: text`
(`hub.log.setup(file, to_stderr)` is called by `build_ctx`; `serve` of a test instance also logs to stderr).
Use `log = ctx.logger("deploy")`. A filter masks secrets in every record and traceback:
- exact values registered with `hub.log.add_secret(value)` (>= 6 chars; the Syncthing API key and GUI password are
  registered automatically) -> `***`;
- `(?i)(api[-_]?key|password|passwd|token|secret|authorization)(["']?\s*[:=]\s*["']?)(?:bearer\s+)?([^\s"',;}]+)`
  -> `\1\2***` (so `apikey=x`, `"password": "x"`, `X-API-Key: x`, `Authorization: Bearer x`);
- `Bearer <8+ token chars>` -> `Bearer ***`.
`hub.log.mask(text)`, `hub.log.tail(path, lines=200, max_bytes=2_000_000) -> list[str]`.
Syncthing logs to `logs\syncthing.log` (10 MB x 3, via its own flags).

## 13. Marker, fence, apphealth, tsserve, compress

**`ctx.marker`** = `hub.engine_marker.Marker(path=paths.marker, guid_fn=read_guid, allow_live_write=not ctx.test)`:
- `read() -> dict|None` (None if missing or garbled), `exists()`, `read_guid() -> str` (HKLM\SOFTWARE\Microsoft\Cryptography
  MachineGuid, `KEY_READ|KEY_WOW64_64KEY`), `validate() -> (ok: bool, why: str)`: missing / not JSON / foreign GUID
  (case-insensitive) / no apps -> False; `enabled:false` -> `(True, "standby (enabled:false)")`; else `(True, "ok")`.
- `write(apps) -> dict`: creates engine.json `{"schema":1,"enabled":true,"machine":"asus","machine_guid":...,"apps":{...},
  "clientid_lookup_verified":false,"created":"YYYY-MM-DD HH:MM:SS","enabled_at":"..."}`; if one exists with our
  GUID only `apps` is updated (everything else kept; never re-enables); another GUID or a garbled file ->
  `engine_marker.MarkerError` (never overwritten).
- `set(**kw) -> dict`: keys `enabled, clientid_lookup_verified, apps, standby_reason, fence_ok_at` (others:
  MarkerError); `enabled_at` / `disabled_at` stamped on change; enabling removes `standby_reason` (and a PC-side
  `claimed` key); disabling drops `fence_ok_at`. Refuses (MarkerError) if the file is missing, garbled or foreign.
- Lease (review 2026-12-10): `fence_ok_at` (unix seconds) is written only by the fence, `renew_lease(now)` (False when
  the marker is not ours or not enabled), `lease_age(now)`. Reverse Trading's `evaluate()` reports mode "unknown"
  (view-only) when the lease is missing, older than 120 s or more than 60 s in the future. Writers hold
  `engine.json.lock` (O_CREAT|O_EXCL, waits up to 5 s, takes over a lock older than 30 s).
- `fix(apps) -> dict`: rewrites a missing/garbled/foreign marker (backup `engine.json.bak-<stamp>`), keeping `enabled`,
  `clientid_lookup_verified`, `created`, `enabled_at`/`disabled_at`, `standby_reason` when the old one was ours.
  Used only by `hub.py doctor --fix-marker`.
- `hub.engine_marker.apps_from_conf(conf, test)`: `{id: legacy[id]["live"]}` (live install without legacy entries:
  `DEFAULT_APPS`).
Module-level `engine_marker.read_guid()`, `write(apps, path=None)`, `set(path=None, **kw)`, `read(path=None)` exist too
(`path=None` = the live marker). Writing the LIVE marker path is refused when `HUB_STAGING=1` is set or from a test
instance. Only U4 writes engine.json.

**`ctx.fence`** (every 10 s, service "fence"): `files_ws\.server\engine-claim.json` (a file over 64 KB counts as an
unreadable claim) present and not yet handled -> `marker.set(enabled=False, standby_reason="<who> claimed the trading engine ...")` once per claim
(keyed by the SHA-256 of the file bytes, recorded in `state\fence.json`) + red alarm `engine-claim`. Marker
`enabled:false` -> red alarm `engine-standby`. `hub.py engine on` enables the marker and marks the current claim
handled (`fence.resolve_current()`), so the same claim never acts again; a NEW claim file acts again.
`check()`, `status() -> {"claim":{"key","text"}|None,"checked_at","error","file","lease"}`.
Review 2026-12-10: `validate_claim(obj)` requires schema 1, a `machine_guid` that is not asus's own, and a non-empty
`apps` whose keys are `reverse-trading` / `hankotrade` and whose values are a root string or `{"root", ...}`; an
invalid claim raises red `engine-claim-invalid`, does NOT put the marker in standby and blocks the lease (`hub.py
engine on` names it and refuses). A claim where every app has `released_at` (the PC ran `python -m app.engine
unclaim`) is released. The lease `fence_ok_at` is renewed (at most every 30 s) only while (a) the marker is ours and
enabled, (b) no active or invalid claim exists and (c) every PC that shares the "files" folder has connected once since
this hub started (connected, settled 20 s, asus in sync, completion `remoteState` "valid"), or `wait_for_pcs_max_s` has
passed. `lease_status()`, `pcs_waiting()`; amber `engine-lease` after 60 s without a renewal.

**`ctx.apphealth`** (every `apphealth.interval_s`, service "apphealth"): GET `127.0.0.1:<port>/api/status` (Host
`127.0.0.1:<port>`, max 4 MB, GET only) for each `apphealth.apps`; red alarm `engine-<id>` when `engine.is_engine` is
false (a status without an `engine` block = not yet guarded, no alarm); red `unsure-<id>` when `engine.unsure > 0`;
amber `app-down-<id>` after `down_alarm_s` without an answer; marker invalid -> red `engine-marker` (test instances only
check the marker when they list apps); disk free under `disk_low_gb` on the Cloud drive -> red `disk-low`.
`check_now()`, `check_app(id, port) -> rec`, `status() -> {"apps": {id: {"port","ok","http","engine","checked_at",
"down_since","error"}}, "marker": {"ok","why","checked_at"}, "disk": {"free_gb","checked_at"}}`.

**`ctx.tsserve`** (every 60 s, live only; test instances get `tsserve.FakeRunner` and never run tailscale):
add-only reconcile of TCP `tailnet.tcp_port` (only when `tcp_approved`) and the `legacy_http` entries; an entry that
points elsewhere -> amber alarm `tailnet-<port>`, left alone. `parse_status(json_text) -> {"tcp": {port: target |
"http" | "https"}, "http": {port: proxy}}`, `read()`, `plan(have)`, `reconcile() -> [actions]`, `serve_tcp(on) ->
(rc, output)` (also saves `tailnet.tcp_approved`), `status()`. Commands (same form as launcher.py):
`tailscale serve --bg --yes --tcp=22000 tcp://127.0.0.1:22000`, `tailscale serve --tcp=22000 off` (both verbatim from spec 9/U4),
`tailscale serve --bg --yes --http=<port> <target>`, `tailscale serve status --json`. Never `reset`.
`FakeRunner(status_json="{}")` records every call in `.calls`.

**`ctx.compress`** (`hub.compress.Compressor`, started as module `hub.compress`; `tick()` every 60 s, first after 30 s):
- `storage() -> dict` (served at `GET /api/storage`):
  `{"disk_free_gb","cloud_logical_gb","cloud_on_disk_gb","saved_pct","measured_at","files","versions_gb",
  "dirs":[{"path","logical_gb","on_disk_gb","files"}],"lzx":{"enabled","window","files_done","last_run","running"},
  "last_pass","enabled","running"}`.
- `overview_block() -> {"disk_free_gb","cloud_logical_gb","cloud_on_disk_gb","saved_pct","measured_at"}` (H2 overview).
- `attribute_pass()`: LZNT1 via `compact /c /i /q <explicit paths>` on each directory not yet compressed (so new files
  are compressed automatically) and each non-empty file not yet compressed, under `compress.dirs`; never enters `data`
  directories, reparse points (junctions/symlinks) or protected folders (state, logs, secrets, stage, tmp, Syncthing
  home/exe folder, live app folders); skips Syncthing temp files.
- `lzx_pass(until)`: inside the window: files under the Cloud root unchanged >= `lzx_min_age_h`, >= `min_kb`, not
  `skip_ext`, not yet done (state\compress.json by path+size+mtime): `compact /u` first for LZNT1 files (WOF refuses
  them), then `compact /c /exe:lzx /i /q` in batches of `lzx_batch`; a file LZX declines is LZNT1-compressed again.
  Runs at BELOW_NORMAL priority; stops at the window end; once a night.
- `measure()`: logical bytes vs `GetCompressedFileSizeW` -> state\compress.json.
- Pure helpers for tests: `select_lzx_candidates(entries, now, done, cfg, limit=None)`, `in_window(now, window)`,
  `window_end(now, window)`, `compressed_size(path)`, `is_wof_compressed(path)`.

## 14. `hub.ignore.Matcher`

```python
from hub.ignore import Matcher, read_template, write_folder_ignores
m = Matcher(r"C:\Users\princ\Cloud\Apps\.stignore")          # follows #include (relative to the including file)
m = Matcher.from_text(text, base_dir=None, case_sensitive=None)   # tests
r = m.match("Reverse Trading/app/data/config.json")          # '/' or '\' separators, relative to the folder root
r.ignored, r.deletable, r.pattern       # bool, bool ((?d)), the line as written in the file (or "(internal)") or None
m.ignored(rel) -> bool                  # bool(r) is r.ignored as well
for rel in m.walk(root=None, include_dirs=False): ...   # files not ignored ("/" separators); never enters an ignored
                                                        # directory or a reparse point (junction/symlink)
```
Supported: comments `//`, blank lines, `#include <file>` (missing or included twice -> `IgnoreError`), `#escape=`
on the first line, prefixes `!`, `(?i)`, `(?d)` in any order, leading `/` anchor, `**/` prefix, trailing `/`
(contents only), `*` (no `/`), `**`, `?`, `[...]`/`[!...]`, `{a,b}`, `|` escapes on Windows; each pattern also
matches everything below it (`p/**`); unanchored patterns match at any depth; first match wins; case-insensitive on
Windows (like Syncthing). Syncthing internals always count as ignored (`pattern == "(internal)"`): `.stfolder`,
`.stignore`, `.stversions` (at the root) and `~syncthing~*.tmp` / `.syncthing.*.tmp` anywhere. `.stglobalignore` is
an ordinary (synced) file.
Note: because `!.env.example` comes first (spec 3.3), `App/data/.env.example` is NOT ignored by Syncthing's rules;
the hub's own walker never looks inside `data` anyway.
- `read_template(kind, part) -> bytes`: `kind` apps|single|files, `part` local|shared (shared is the same text for all).
- `write_folder_ignores(folder, kind, first_lines=()) -> {"stignore": changed, "stglobalignore": created}`: rewrites
  `.stignore` from the template (optional extra first lines, e.g. `/Reverse Trading`), creates `.stglobalignore` only
  when missing (it holds the owner's synced extras). Atomic writes.

## 15. Routes owned by U4

| route | answer |
|---|---|
| `GET /api/ping` | `{"ok":true,"name":"Home Cloud","version","pid","started","test"}` |
| `GET /api/alarms` | `{"alarms":[{"key","level","text","since"}]}` |
| `GET /api/hub/status` | `ctx.hub_status()` (section 2) |
| `GET /api/storage` | `ctx.compress.storage()` (H6; registered by the module hub.compress) |
| `GET /api/syncthing/exe` | `{"version","sha256","size","url":"/download/syncthing.exe"}` (for join.ps1 rendering) |
| `GET /download/syncthing.exe` | the exe bytes (`application/octet-stream`, header `X-SHA256`, attachment); 404 if missing; 500 if its SHA-256 no longer equals hub.json `syncthing.sha256` |
| `GET /`, `GET /web/<path>` | static files (section 4) |
| `POST /api/test/stop` | test instances only: stops the hub (exit 0) |

Not U4: `/ignore/<kind>/<local|shared>.txt` (U7, use `hub.ignore.read_template`), `/api/overview` (U6), etc.

## 16. CLI

`python hub.py [--home DIR] [--config FILE] <command> [args]` (global options may appear anywhere, also as `--home=DIR`).
| command | what |
|---|---|
| `init [--syncthing-from EXE] [--no-compress]` | idempotent setup: folders; copy the exe (only into the home); record exe version+sha256; write hub.json; engine.json; Syncthing home (generate + 3.1 options; skipped when `syncthing.gui` is ""); Cloud\Apps + Cloud\Files with ignore files, `_server\{apps,logs,suggested,conflicts,bootstrap}`, SERVER-APPS.md / CLAUDE.md from `templates\` when U8's templates exist; README in the live APPLICATIONS folder (CRLF); doctor\, agent\ (from `templates\agent.ps1`/`agent.vbs` when U10's exist, + `version.json`); `hub.legacy.baseline`; module `init` hooks; compression pass + measure. Prints `ok`/`WARN`/`FAIL` lines; exit 1 if any FAIL |
| `serve [--port N] [--no-reload] [--no-syncthing] [--services a,b] [--modules m1,m2]` | run the hub (`--port` required for a test instance; `--modules ""` loads none; `--no-syncthing` drops keeper+events) |
| `status` | short summary (hub ping, Syncthing + folders, marker, alarms from state\alarms.json) |
| `doctor [--fix-marker]` | checks (exe hash, Syncthing identity + 3.1 options, marker, `python -m app.engine check` per marker app, ignore files, hub ping, tailnet); `--fix-marker` rewrites engine.json from hub.json; exit 1 if a check failed |
| `serve-tcp on\|off\|status` | tailnet TCP 22000 (test instances print what they would run) |
| `engine status\|on [--force]\|off\|lookup-verified` | marker fields and the lease age (`fence_ok_at`); `on` also marks the current claim handled and refuses while a PC's claim is active or invalid (the PC releases it with `python -m app.engine unclaim`; `--force` only if that PC is gone for good) |
| `st-start`, `st-stop`, `st-status` | Syncthing of this instance (`st-start` waits up to 45 s and adopts) |
| `compress pass\|lzx\|measure\|status` | H6 by hand (`lzx` ignores the window, runs up to 3 h) |
| `deploy\|hold\|resume\|rollback\|mode\|bootstrap ...` | -> `hub.deploy.cli` |
| `join-code ...` | -> `hub.pairing.cli` |
| any name in a module's `CLI` dict | -> that function |
Exit codes: 0 ok, 1 failure, 2 usage or config error, 4 another hub already serves the port.

Running a copy that is not at `C:\Users\princ\ServerHub` without `--home` is refused (exit 2).

## 17. Test instances

A **test instance** is any instance whose `--home` is not `C:\Users\princ\ServerHub`. For it the hub enforces
(`hub.config.check_test_isolation`, at load and at every `update_and_save`; violation -> `ConfigError`, exit 2):
- none of these may be inside `C:\Users\princ\ServerHub`, `C:\Users\princ\Cloud`, `C:\Users\princ\ServerApps`,
  `C:\Users\princ\ReverseTradingGateway`, `C:\Users\princ\Downloads`, `C:\Users\princ\OneDrive`,
  `C:\Users\princ\Desktop`: every `paths.*` (except `python`), `syncthing.home`, `syncthing.exe`, every
  `compress.dirs` entry, every `legacy.<id>.live`, the home itself and the `--config` file;
- hub port not 8770/8771/8784, 8790-8899, 9700-9999 (`serve` exits 2); Syncthing GUI not 8384-8399; listen not
  :22000; `apphealth.apps` ports not in those live ranges;
- `tailnet.enabled` is forced false: tailscale is never executed (`ctx.tsserve.runner` is a `FakeRunner`;
  `.calls` lists what would have run);
- the engine marker is `<home>\engine.json` (the apps never look there), written with the real MachineGuid;
- `ConfigError` also when a test (`test=True`) is pointed at the live home.

Test-instance defaults (when the config does not say otherwise): every `paths.*` under `<home>` (`<home>\Cloud\Apps`,
`<home>\Cloud\Files`, `<home>\Cloud\Reverse Trading`, `<home>\Cloud\Extra`, `<home>\Cloud`, `<home>\APPLICATIONS`,
`<home>\ServerApps`, `<home>\launcher\apps.json`, `<home>\Downloads`); `syncthing.gui` = "" and `listen` = ""
(Syncthing disabled) unless given; `syncthing.home` = `<home>\syncthing-home`; `syncthing.stop_on_exit` = true;
`syncthing.exe` = `<home>\syncthing\syncthing.exe`, or `C:\Users\princ\ServerBuild\_bin\syncthing.exe` if that is
missing; `legacy` = {}; `apphealth.apps` = {}; `tailnet.enabled` = false; `compress.lzx_nightly` = false;
`hub.reload` = false; `ports.hub` = 0 (pass `--port`).

**Subprocess test instance** (what U7 does; U7 owns port 18895):
```powershell
$py = "C:\Users\princ\AppData\Local\Programs\Python\Python312\python.exe"
$t  = "C:\Users\princ\ServerBuild\U7-join\_tmp\hub1"            # inside YOUR unit folder
New-Item -ItemType Directory -Force $t | Out-Null
# environment rule for staged runs:
$env:HUB_STAGING="1"; $env:LOCALAPPDATA="$t\_lad"; $env:APPDATA="$t\_ad"; $env:TEMP="$t\_tmp"; $env:TMP="$t\_tmp"
# a partial hub.json; everything missing gets the test defaults (pick your own Syncthing test ports)
'{"syncthing":{"gui":"127.0.0.1:18385","listen":"tcp://127.0.0.1:18001"}}' | Out-File -Encoding ascii "$t\hub.json"
& $py ServerHub\hub.py --home $t --config "$t\hub.json" init --no-compress
& $py ServerHub\hub.py --home $t serve --port 18895          # POST /api/test/stop (X-HUB: 1) or Ctrl+C to stop
```
`init` writes the full config back to the `--config` file (or `<home>\hub.json`), creates the tree, the Cloud test
folders with ignore files, `engine.json` in the test home, and (when `syncthing.gui` is set) the Syncthing home with
the 3.1 options. `serve` then starts (WMI) and adopts that Syncthing, which adds the `apps` and `files` folders. When
`serve` ends, a test instance stops its Syncthing (`stop_on_exit`). To stop a stray test Syncthing:
`hub.py --home $t st-stop`.

**`hub.testkit`** (in-process helpers; import with the ServerHub folder on `sys.path`):
```python
from hub import testkit
with testkit.TestHub(tmpdir, port=18981, st=testkit.FakeST(), modules=["hub.views"], services=("events",)) as h:
    h.ctx                                     # the ctx (h.ctx.st is the FakeST)
    h.get("/api/overview")                    # -> (status, parsed JSON or raw bytes)
    h.post("/api/chat/send", {"text": "hi"})  # adds X-HUB: 1, Host and Content-Length
    h.ctx.st.emit("ItemFinished", {"folder": "apps", "item": "x/y.py", "action": "update", "type": "file", "error": None})
```
- `TestHub(home, port, st=None, modules=(), services=(), conf=None, write_config=True, log_stderr=False)`: `conf` is a
  dict merged over the test defaults (and saved to `<home>\hub.json`); `modules` defaults to none (pass the ones you
  test; `testkit.ALL_MODULES` = the H7 order); `services` is a subset of `("keeper","events","tsserve","apphealth",
  "fence")`. `.url`, `.ctx`, `.hub`, `start()`/`stop()` or use it as a context manager. `st=None` gives the real
  client for the configured GUI.
- `FakeST(my_id=..., listen="tcp://127.0.0.1:18001", max_kbps=4000)`: in-memory Syncthing with the same public
  methods as `ST` (config folders/devices/options, db_status, completion, connections, ignores, versions, pending
  devices, scan...). Every call is recorded in `.calls` as a tuple `(name, args...)`. Shape answers with
  `fake.db[fid] = {...}`, `fake.conns[dev] = {...}`, `fake.completions[(fid, dev)] = {...}`,
  `fake.folder_versions[fid] = {...}`, `fake.pending[dev] = {...}`, `fake.errors[fid] = [...]`.
  `fake.emit(type, data, t=None)` queues an event (ids count up from 1, time in UTC); `events()` long-polls at most 2 s.
  `fake.up = False` simulates Syncthing down (every call raises `STDown`, `health()` is False).
  `add_folder` also refuses a folder without its ignore files (like `ST`).
- `testkit.http(method, url, body=None, headers=None, timeout=10) -> (status, headers lower-case, bytes)` (POST gets
  `X-HUB: 1`; a header value None removes that header); `testkit.http_json(...) -> (status, parsed or bytes)`.
- `testkit.subprocess_instance(home, port, conf=None, env_extra=None, args=(), wait_s=30, init=True) -> Proc`: writes
  `conf` to `<home>\hub.json`, runs `init --no-compress`, starts `serve --port N --no-reload` (output in
  `<home>\serve-stdout.txt`) and waits for `/api/ping`. `Proc.url`, `Proc.alive()`, `Proc.stop()` (POST
  /api/test/stop, then taskkill after 30 s) -> exit code.
- `testkit.run_cli(home, args, conf_file=None, env_extra=None, timeout=600) -> (returncode, output)`.
- `testkit.staging_env(home, extra=None) -> dict`: os.environ + `HUB_STAGING=1` + LOCALAPPDATA/APPDATA/TEMP/TMP inside
  `home`.

Running the U4 tests: from the ServerHub folder, with `HUB_STAGING=1` and LOCALAPPDATA/APPDATA/TEMP/TMP pointing into
your unit folder: `python -m unittest discover -s tests -p "u4_*.py" -v`. Temp files go to `%HUB_TEST_TMP%` or
`<folder above ServerHub>\_tmp\u4tests`. U4 test ports: 18801-18806, 18809, 18890, 18899 (closed-port probe), and
Syncthing 18383/18000 (`u4_syncthing_real.py`, skipped if busy).

## 18. Syncthing v2.1.7 facts (checked on asus with `_bin\syncthing.exe`, 2026-12-06)

CLI:
- `syncthing.exe --version` -> `syncthing v2.1.7 "Hafnium Hornet" (go1.27.3 windows-amd64) builder@github.syncthing.net 2026-10-20 19:54:38 UTC`
- `serve --help` lists: `--home`, `--config`, `--data`, `--no-console` ("Always enabled on Windows 11 24H2 and later";
  asus is 23H2 build 22631, so it is passed), `--gui-address`, `--gui-apikey`, `--log-file`, `--log-level`,
  `--log-max-old-files`, `--log-max-size`, `--log-format-*`, `--no-browser`, `--no-port-probing`, `--no-restart`,
  `--no-upgrade`, `--paused`, `--unpaused`, `--allow-newer-config`, `--audit`, `--auditfile`,
  `--db-maintenance-interval`, `--db-delete-retention-interval`. On Windows `--log-file` defaults to DATADIR\syncthing.log.
- `generate --help`: `--home/--config/--data`, `--gui-user`, `--gui-password` ("use - to read from standard input"),
  `--no-port-probing`. It writes `cert.pem`, `key.pem`, `config.xml` (`<configuration version="52">`, CRLF) including
  a random `<apikey>` and a bcrypt `<password>`. The hub passes the password on stdin (`--gui-password=-`) and
  replaces the apikey, GUI address, listen address and the 3.1 options with its own.
- `device-id --home=<dir>` prints only the device id (8 groups of 7) + newline.
- There is no `--no-default-folder` (v2 creates no default folder).
- Flags the hub uses: `generate --home= --gui-user=hub --gui-password=- --no-port-probing`; `device-id --home=`;
  `serve --home= --no-browser --no-console --no-upgrade --log-file= --log-max-size=10485760 --log-max-old-files=3`.
  `--no-restart` is NOT used, so a v2 monitor process (syncthing.exe) runs the real Syncthing as its child and
  restarts it after a crash; `Keeper.stop` handles both.
REST (tests\u4_syncthing_real.py runs all of this):
- After `init` + start, `GET /rest/config/options` shows exactly the 3.1 values; `/rest/config/gui` shows
  `address 127.0.0.1:<port>`, `user hub`, `useTLS false`.
- `/rest/events` with an `events=` filter: Syncthing creates a subscription for that mask on its first use, so the
  first call answers `[]` (no backlog) and later calls deliver events from then on; `timeout=0` answers at once;
  `limit=1` returns only the newest event.
- `LocalChangeDetected` data: `{"action","folder","folderID","label","modifiedBy","path","type"}`; `path` uses `\` on
  Windows (e.g. `A\b\new.txt`); a new file is reported as `"modified"`, a removed one as `"deleted"`; directories too.
- `POST /rest/db/scan` returns after the scan; `GET /rest/db/file` answers 404 for ignored files (checked: `data\`,
  `.env`, `logs\` at app level, `__pycache__` are ignored; `.env.example` is synced).
- `GET /rest/db/ignores?folder=` -> `{"ignore": [lines of .stignore], "expanded": [...]}`.

## 19. Rules for every module

- Never place, close or change a trade; never POST to 8770/8771/8784/9770/9771/9784; GET `/api/status` only.
- Never read `data\` files of live apps except `data\supervisor.json`, the tail of `data\server.log`,
  `data\crash-reports\fixing.lock` (spec 3.3); never read `config.json` under `data\`, `hanko.json`, gateway.json.
- Write state only through `ctx.state` (atomic) and never into live folders except through U5's promote.
- Never run `tailscale serve reset`; only `ctx.tsserve` runs tailscale.
- Never log secrets; the log filter is a safety net, not a licence.
- Background threads: `ctx.every` / `ctx.spawn`, and leave when `ctx.stopping` is set.
- Tests: test instances only (section 17), ports of your own unit, stop every process you start.

## 20. Review round 2026-12-10 (what changed for the other units)

Engine and money safety:
- Marker lease `fence_ok_at`, `engine.json.lock`, `validate_claim`, alarms `engine-claim-invalid` / `engine-lease`,
  `fence.wait_for_pcs_max_s`: sections 9, 10 and 13. `hub.py engine status` prints the lease age; `engine on
  [--force]`: section 16.
- PC side: `python -m app.engine unclaim` (Reverse Trading and Hankotrade App) steps a PC down after a claim: it
  removes the app from its marker (or renames the marker to `engine.json.released-<stamp>` when no app is left) and
  sets `released_at` for that app in `engine-claim.json` (only when the claim is that PC's own). Trading View Copy has
  no claim and no unclaim.
- Deploy gate 9 calls the fence first: mode "unknown" for want of the lease -> state `blocked` with "the hub's engine
  fence has not confirmed yet (...); the live app is view-only until it does. Press Deploy now again once the
  engine-lease alarm is gone." An invalid claim blocks with "not valid". A broken trading guard is `blocked` and can
  never be approved.
- Agent report extras (kept by `agents.sanitize_report`): top-level `local_engines` (list of up to 5 short strings, a
  single string counts as a list of one) while a full trading engine answers on that PC; per folder `receive_only`
  (bool) and `receive_only_changes` (int); top-level `autostarts` (text: "parked: <why>" or "autostarts restored
  (client mode)"). Need cards: `local-engine-<device>` (red, kind local-engine) and `review-<device>-<folder>` (amber,
  kind receive-only-review, urgent) while devices.json `review[folder]` is "pending" and that folder still has
  unsent local changes. Chat: the hub posts an error when a PC starts running an engine and an info line when it stops.
- Join (`templates\join.ps1`): the old-engine check runs on every join (exit 8 when one cannot be stopped); with Apps
  ticked and a Reverse Trading or Hankotrade folder found, it parks their scheduled tasks (disabled, recorded in
  `%USERPROFILE%\homecloud-parked-tasks.txt` as `<TaskPath>|<TaskName>`) and Startup entries (renamed to
  `<name>.homecloud-disabled`) and writes client.json `"parked": {"tasks": [...], "startup": [...]}`. The agent puts
  them back only when every RT / Hankotrade folder there has `app\engine.py` + `app\clientmode.py` and (when python is
  on PATH) `python -m app.engine status` says `"mode": "client"`; then it deletes the record and clears "parked".
  `leave.ps1` only lists what stays parked. Staging: fake tasks `HOMECLOUD_TEST_TASKS_FILE`, `HOMECLOUD_TEST_STARTUP`,
  `HOMECLOUD_TEST_PYTHON`; the ScheduledTasks cmdlets are never called.

Owner decisions and data:
- `hubtool app <id>` offers only `status|hold` (APP_OPS). `POST /api/apps/<id>/<cmd>` from a doctor run (header
  `X-HomeCloud-Run`) answers 403 for every command except `hold` (DOCTOR_APP_CMDS); hold also drops a queued manual
  request. `POST /api/apps/<id>/deploy` approves only with the JSON body `{"approve": true}`.
- `hub.py init` no longer creates or edits `Cloud\Apps\CLAUDE.md` (it comes from the PCs; join.ps1 makes sure it
  imports `@SERVER-APPS.md`); init only warns when the import is missing.
- Mass delete [Restore all] restores from `.stversions` on disk while the folder is paused, then unpauses; a failed
  copy keeps the folder paused and answers HTTP 409.
- Promote / rollback keep every live file they would overwrite or delete that is not the previous release's in
  `state\overwritten\<app>\<deploy journal id>\` (newest 30 per app). Bootstrap files that look like secrets go to
  `state\bootstrap\<app>-<stamp>\`.
- Bootstrap waits `deploy.bootstrap_quiet_s` (120 s) of quiet; a legacy app the PC reported at join waits for that
  PC's copy ("waiting for <PC> to send its copy") instead of being seeded; a retired app that comes back gets its old
  `data\` copied back.
- Public address: `hub.pairing.public_url(ctx)` (section 10); join lines read
  `irm http://asus.<tailnet>.ts.net:8790/join/<code>.ps1 | iex`, so they reach asus only through Tailscale.
