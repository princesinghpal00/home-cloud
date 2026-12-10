# Home Cloud v2, unit U17: daily upgrade check + safe self-update (interfaces)

Spec: homecloud-v2.md H17 (all), H18 (the repository is the canonical source), H20. This file describes the code in
this folder exactly; if the code and this file ever disagree, the code is wrong. Python 3.12 standard library only.

Files of the unit:

| File | What |
|---|---|
| `hub.py` | The stable bootstrapper (H17.3). Never changed, copied or restored by the self-update. |
| `hub\__init__.py` | `MODULE_ORDER` = the 10 v1 modules + `hub.clouddrive, hub.appdist, hub.uievents, hub.assistant, hub.upgrades`. |
| `hub\upgrades.py` | Module `hub.upgrades`: schedule, the Claude run, report handling, Syncthing component update, proposals, routes, CLI. |
| `hub\selfupdate.py` | The self-update (workspace, guard, tests, apply, finish, repository commit). Not a module; used by `hub.upgrades`. |
| `templates\upgrades-prompt.md` | The prompt for Claude, with the JSON report schema and the hard limits. |
| `tests\u17_*.py` | The tests (see UNIT-REPORT.md). |

Contents
1. What happens once a day
2. `ctx.upgrades` and `ctx.selfupdate`
3. Routes
4. CLI
5. hub.json keys
6. State files
7. The bootstrapper contract (`hub.py`)
8. `pending.json`
9. The guard (what is never automatic, enforced in code)
10. Gates (when an update may go live)
11. The Claude run and the assistant hook
12. Syncthing component updates
13. The repository (H18)
14. Exit codes and the launcher

---

## 1. What happens once a day

At `upgrades.time` (default 02:47 local; a check that could not start within `upgrades.window_h` = 3 h waits for the
next day) and when the owner presses "Check for upgrades now" (`POST /api/upgrades/check`, at most
`upgrades.owner_per_day` = 6 per 24 h):

1. A fresh copy of the repository working tree (`selfupdate.repo`, default `C:\Users\princ\ServerBuild\repo`) is made
   in `<home>\stage\selfupdate\<stamp>\work` (no `.git`, caches, `data\`, `secrets\`). If the repository is missing, the
   check still runs as research only.
2. Claude runs there (section 11) with `templates\upgrades-prompt.md`: inventory (Home Cloud version, Syncthing, Python,
   WebView2 SDK, claude CLI, Tailscale, the techniques in use), research of official releases, a GitHub search that skips
   the repositories already in `seen.json` and looks for new ones, classification, and - for at most
   `upgrades.max_changes` (2) clearly worthwhile hub-code / syncthing-options improvements - the change itself in the
   workspace. It writes `_upgrade\report.json` (and the same JSON as the last ```json block of its answer).
3. The hub (not Claude) handles each class (H17.2):
   * `component`: the hub reads Syncthing's official releases itself (section 12); other components are reported only.
   * `hub-code` / `syncthing-options`: only when Claude finished normally and marked the candidate(s) `implemented`:
     the guard (section 9), then every hub test suite in the workspace, then - if all pass and at least one test ran -
     the self-update puts it live when the gates allow (section 10). With the class not in `upgrades.auto_apply`, the
     owner gets a "Do it / No" card first.
   * `third-party`: never installed. Up to `upgrades.proposals_per_run` (3) "Do it / No" cards per check (projects the
     owner declined are never proposed again; open cards close after `upgrades.proposal_keep_days` = 14 days). "Do it"
     runs Claude in proposal mode (bring the technique into the hub code, standard library only) under the same guard,
     tests and self-update.
4. `seen.json` records every repository (first_seen, last_checked, stars, the run that first saw it); the report and the
   chat name the ones seen for the first time.
5. The chat gets the summary, e.g. `Upgrade check: 1 applied, 2 proposals, nothing urgent. 3 project(s) seen for the
   first time.`; the full report is `state\upgrades\reports\<date>.md` (+ `.json`), kept 120 days.

## 2. `ctx.upgrades` and `ctx.selfupdate`

`hub.upgrades.start(ctx)` sets `ctx.upgrades` (class `Upgrades`) and `ctx.selfupdate` (class `hub.selfupdate.SelfUpdate`),
registers the routes, subscribes to the chat (the owner's answers to the cards), finishes a self-update that just became
healthy or was rolled back, and runs `tick()` every `upgrades.tick_s` (30 s): finish / ready update / expire cards /
start the daily check when due. `stop(ctx)` ends a running Claude run (whole process tree).

`ctx.upgrades`:

| Call | Returns |
|---|---|
| `check_now(who="owner")` | `(started: bool, why: str)`; the check runs in a thread |
| `run_check(kind="daily", announce=False)` | the run record (dict, see `state\upgrades\reports\<date>.json`) |
| `run_proposal(pid)` | the run record of a "Do it" proposal |
| `stop_run(why)` | `True` when a run was stopped |
| `status()` | the `GET /api/upgrades` body |
| `seen()`, `proposals()`, `failed()` | the state files below |

`ctx.selfupdate`:

| Call | Returns |
|---|---|
| `prepare_workspace(stamp)` | `Path` of `stage\selfupdate\<stamp>\work` (+ `base.json`) |
| `check(work)` | `{"added","changed","removed","problems","notes","options_changed","digest","workspace_changes"}` |
| `run_tests(work, patterns=None)` | `{"ok","suites":[{"pattern","rc","ok","ran","result","seconds","log"}],"seconds","ran"}` |
| `apply(work, stamp, title, source, commit_message, keys, tested_digest)` | `{"applied": True, ...}` (the hub then exits with 3) or `{"applied": False, "retry": bool, "why": str}` |
| `offer(...)`, `try_ready()`, `answer_ready(msg_id, yes)` | the "tested, waiting" update in `ready.json` |
| `finish(here=False)` | after a restart: commit + message, or the red card; `None` when nothing to do |
| `busy(restart=True)` | `""` or why an update may not go live now |
| `can_apply()` | `(ok, why)` |
| `status()` | `{"pending","ready","testing","can_apply","history":[...]}` |

## 3. Routes

All JSON; POSTs need `X-HUB: 1` (v1 rules: Host/Origin checks, the gateway may pass them like the chat).

| Route | Body / answer |
|---|---|
| `GET /api/upgrades` | `{"enabled","time","auto_apply","running":{"id","kind","since","phase"}|null,"last_run":{"id","kind","started","finished","summary_line","date"}|null,"next_run":epoch|null,"proposals":[open cards],"reports":["YYYY-MM-DD",...],"selfupdate":{...},"seen_count"}` |
| `POST /api/upgrades/check` | `{}` -> `{"ok":true,"started":bool,"why":""}` ("Check for upgrades now") |
| `POST /api/upgrades/stop` | `{}` -> `{"ok":true,"stopped":bool}` |
| `GET /api/upgrades/report?date=YYYY-MM-DD` | `{"date","markdown","runs":[{"id","kind","started","finished","summary_line","applied","ready","waiting","proposals","needs_person","report_only","problems","new_repos"}]}`; newest without `date`; 400 bad date, 404 none |
| `GET /api/upgrades/seen` | `{"repos":[{"full_name","url","first_seen","last_checked","stars","topic","why","declined","new"}],"updated","last_run"}`; `new` = first seen in the last check |

The proposal and "put it live?" cards are ordinary chat questions from `hub` with the choices `Do it` / `No`
(`POST /api/chat/answer`); the module acts on the answer through `chat.subscribe`. A rollback is a chat message of kind
`error` from `hub` (a red card in `notifications()`); `rollback_failed` also raises the red alarm `selfupdate-rollback`.

## 4. CLI

```
hub.py upgrades status | seen | report [YYYY-MM-DD]
hub.py selfupdate status | rollback
```
`selfupdate rollback` puts back the code from before the last HEALTHY update (when the live code still equals what that
update put live); the hub restarts by itself on the code change (reload watcher) or through the launcher.

## 5. hub.json keys (all optional)

```json
"upgrades": {"enabled": true, "time": "02:47", "window_h": 3, "max_minutes": 60, "model": "opus", "effort": "high",
             "auto_apply": ["component", "hub-code", "syncthing-options"], "claude": "", "max_changes": 2,
             "proposals_per_run": 3, "owner_per_day": 6, "syncthing_min_age_days": 7, "ready_keep_h": 6,
             "ok_keep_h": 168, "retry_failed_days": 30, "proposal_keep_days": 14, "use_assistant": true,
             "syncthing_start_s": 90, "tick_s": 30},
"selfupdate": {"repo": "C:\\Users\\princ\\ServerBuild\\repo", "test_patterns": ["u4_*.py", "..."],
               "test_timeout_s": 1800, "push": true, "remote": "origin"},
"tools": {"git": "C:\\Users\\princ\\Tools\\git\\cmd\\git.exe", "gh": "C:\\Users\\princ\\Tools\\gh\\bin\\gh.exe"}
```
* `upgrades.enabled` missing = on for the live hub, off for a test instance. Values are checked and clamped (time
  HH:MM, model `[A-Za-z0-9._[]-]`, effort low..max, `syncthing_min_age_days` never below 7, `max_minutes` 5..240, ...).
* `upgrades.claude` = path of claude.exe (empty: the winget install, then PATH; a test instance has none unless set).
* `upgrades.syncthing_api` / `syncthing_download_prefix`: TEST INSTANCES ONLY, a release server on `http://127.0.0.1`.
  A test instance never contacts GitHub; the live hub always uses the fixed official URLs.
* `selfupdate.test_patterns` default: `u4_*.py, u5_test_*.py, u6_*.py, u7_*.py, u10_test_*.py, u11_*.py, u1[2-9]_*.py`
  (every hub suite of v1 and v2; one `python -m unittest discover -s tests -p <pattern>` per pattern, in that order).
* A test instance MUST set `selfupdate.repo`, and it may never be (or contain, or be inside) the owner's repository.

## 6. State files (`<home>\state\`)

| File | Content |
|---|---|
| `upgrades\status.json` | `last_daily_date`, `last_run`, `owner_runs` (times of "Check now") |
| `upgrades\seen.json` | `{"repos": {"owner/name": {"url","first_seen","last_checked","stars","topic","why","first_run","declined"?}}, "updated"}` |
| `upgrades\proposals.json` | `{pid: {"id","msg_id","repo","title","plain","url","risk","created","state":"open|accepted|declined|done|not-done|expired","candidate"}}` |
| `upgrades\failed.json` | `{key: {"at","why"[,"stamp"]}}` changes / releases that were undone; not retried for `retry_failed_days` |
| `upgrades\reports\<date>.md` / `.json` | the reports (120 days) |
| `upgrades\runs\<run id>.jsonl` | one short line per Claude event (tool, text, result; secrets scrubbed) |
| `selfupdate\pending.json` | section 8 |
| `selfupdate\ready.json` | a tested update waiting for a quiet moment (`ready_keep_h`) or the owner's OK (`ok_keep_h`) |
| `selfupdate\history\<stamp>.json` | every finished self-update (`state` healthy / rolled_back / rollback_failed / undone, `commit_result`) |

`<home>\stage\selfupdate\`: `<stamp>\work` (workspace), `<stamp>\base.json`, `<stamp>\test-logs\`, `prev-<stamp>\`
(the complete previous code), `syncthing-<tag>\` (downloads). The newest 5 `prev-*` and 6 workspaces are kept.
`<home>\logs\selfupdate.log`: the bootstrapper's own log.

## 7. The bootstrapper contract (`hub.py`)

`hub.py` is small, standard-library only and never auto-updated (it is on the never-automatic list, the self-update
copies only `hub\`, `hubtool.py`, `templates\`, `web\`, `docs\`, and a restore refuses `hub.py`, `hub.json`, `engine.json`
and the instance folders). For `serve`, BEFORE `import hub`:

* `pending.json` state `applying` (the copy was interrupted) -> restore `prev-<stamp>`.
* state `applied`, and 3 runs within 5 minutes ended with an exit code other than 0, 3, 4 (or were killed) -> restore.
* state `applied`, and a run lasted >= 120 s without becoming healthy -> restore.
* otherwise: record this run in `pending.json` (`runs`) and start a watchdog thread that asks
  `GET /api/hub/status` of this very process (its port from `state\hub-run.json`, pid must match) every 2 s:
  * healthy (every module loaded before the update is loaded, no module failed to load, Syncthing adopted when it was
    before, the engine fence has run and renews the lease when it did before, the status answers) -> state `healthy`;
  * a module failed to load or a module loaded before is missing -> restore at once (it cannot get better);
  * not healthy after 120 s -> restore.
  After a restore it stops the hub (`SIGINT` to itself, hard exit after 60 s) and exits with code 3.
* When a run of the new code ends with a crash and it is the third within 5 minutes, it restores before the process ends.
* A `pending.json` whose `code_root` is not this `hub.py`'s folder is ignored.
* `HUB_SELFUPDATE_HEALTH_S` (5..600) replaces the 120 s, only for a staged (`HUB_STAGING=1`) instance that is not the
  live home (tests).

What it offers the hub code (through `__main__`): `homecloud_request_exit(code)`, `guard_serve`, `restore(rec,
code_root)`, `_LOCK`. `hub.selfupdate` applies an update only when the running process was started by this v2 `hub.py`
(`can_apply()`), i.e. when something can roll it back.

The rolled-back hub process does not post the red card itself; the next process (running the restored code) does
(`finish()` compares `rolled_back_at` with `ctx.started`).

## 8. `pending.json`

```json
{"schema": 1, "stamp": "20261210-024930-1a2b", "state": "applying|applied|healthy|rolled_back|rollback_failed",
 "code_root": "C:\\Users\\princ\\ServerHub", "home": "C:\\Users\\princ\\ServerHub",
 "prev_dir": "...\\stage\\selfupdate\\prev-<stamp>", "work": "...\\stage\\selfupdate\\<stamp>\\work",
 "added": ["hub/x.py"], "changed": ["hub/views.py"], "removed": [],
 "baseline": {"modules": ["hub.chat", "..."], "syncthing": true, "fence": true, "lease_ok": true},
 "title": "...", "source": "upgrade check 2026-12-10", "commit_message": "...", "keys": ["candidate-id"],
 "options_changed": [], "digest": "...", "applied_at": 0.0, "applied_pid": 0,
 "runs": [{"start": 0.0, "pid": 0, "end": 0.0, "rc": 0}],
 "healthy_at": 0.0, "healthy_pid": 0, "rolled_back_at": 0.0, "rollback_reason": "...", "rollback_problems": []}
```
Paths in `added/changed/removed` are relative with `/`. `finish()` archives it to `history\<stamp>.json` and deletes it.

## 9. The guard (enforced in `hub\selfupdate.py`, not only by the prompt)

An automatic change is refused ("needs a person" in the report) when:
* it touches a never-automatic path (`NEVER_AUTOMATIC`: hub.py, hub/__init__.py, hub/selfupdate.py, hub/upgrades.py,
  templates/upgrades-prompt.md, hub/fence.py, engine_marker, apphealth, legacy, registry, deploy, promote, bootstrap,
  backport, launcherio, massdelete, web, config, pairing, agents, clouddrive, appdist, tsserve, secretscan, log,
  ignore, doctor, assistant, hubtool.py, the doctor/assistant/applications CLAUDE.md templates, agent/join/leave
  scripts, the stignore templates), any `data\` or `secrets\` path, a configuration/secret file name, or anything
  outside `hub\`, `hubtool.py`, `templates\`, `web\`, `docs\`;
* an added or removed line mentions the security checks (X-HUB, local-only/gateway, Host/Origin, 0.0.0.0), Tailscale,
  the fence/lease/engine claims, the mass-delete guard, the trading apps or their ports, Claude's tool restrictions,
  secrets, data folders, the bandwidth caps, apps.json/the launcher, shell commands;
* an added line in code gives the hub a new power: starting programs, network connections, registry/system calls,
  deleting/moving/writing files directly, code built at run time, fixed folders or the owner's folders, internet
  addresses, page content built from text (new test files: programs, registry, run-time code, fixed folders, internet);
* the new content looks like a secret, or a binary file changes;
* an existing test or test data file is changed or removed (tests may only be added);
* `hub/st.py` changes a Syncthing option outside the whitelist (copiers, hashers, pullerMaxPendingKiB,
  maxConcurrentIncomingRequestKiB, setLowPriority, rescanIntervalS, fsWatcherDelayS, maxFolderConcurrency);
* the live code differs from the repository the workspace came from;
* more than `upgrades.max_changes` candidates are implemented, or none is marked implemented;
* the same change was undone before (within `retry_failed_days`);
* Claude did not finish normally.

## 10. Gates (`busy()`)

A hub-restarting update waits (in `ready.json`, retried every tick) while: an earlier update is pending, the hub is
stopping, a deploy runs (`ctx.deploy.busy_deploy_ids()`), the doctor is running (`ctx.doctor.status()["running"]`), the
assistant is answering (`ctx.assistant.busy()` or `ctx.assistant.status()["running"]` non-empty), or - while the engine
lease is being renewed - a PC that shares the Files folder is offline or Files is not in sync (after a restart the fence
renews the lease only once every such PC is connected and in sync, so a restart is safe only then: RT's 120 s lease
survives the ~5-40 s restart). The Syncthing swap does not restart the hub and skips the Claude and lease gates (the
running fence keeps its confirmed PCs while Syncthing restarts).

## 11. The Claude run and the assistant hook

When `ctx.assistant.run_job` exists (and `upgrades.use_assistant` is true) the run goes through it:
```python
ctx.assistant.run_job(prompt=str, cwd=str, model="opus", effort="high",
                      tools="Read,Grep,Glob,Edit,Write,WebSearch,WebFetch",
                      allowed_tools="WebSearch,WebFetch,Read,Grep,Glob,Edit,Write",
                      permission_mode="auto", restricted=True, timeout_s=3600, label=str)
# -> {"ok","result","is_error","error","session_id","cost_usd","turns","seconds","tools":[...],"denials":[...]}
```
Otherwise the internal runner starts claude.exe hidden, in its own Job object (killed with its whole tree on timeout or
stop), prompt on stdin:
```
claude -p --input-format text --output-format stream-json --verbose --model opus --effort high
       --permission-mode auto --permission-prompts none --restricted
       --tools Read,Grep,Glob,Edit,Write,WebSearch,WebFetch
       --allowedTools WebSearch,WebFetch,Read,Grep,Glob,Edit,Write --strict-mcp-config --session-id <uuid> --name <label>
```
(flags checked against `claude --help` of 2.1.334; `--restricted` removes every tool that runs commands and keeps the
file tools inside the working folder; the hub runs the tests itself). Environment: the Claude Code session variables
removed (`doctor.clean_env`), `HOMECLOUD_UPGRADE=1`.

## 12. Syncthing component updates

Only when `component` is in `auto_apply`, Syncthing is managed by this hub and its exe is inside the hub's home: the
hub reads `https://api.github.com/repos/syncthing/syncthing/releases` (https only, also on redirects), takes the newest
release that is not a draft/pre-release, is newer, has the same major version, is at least 7 days old and did not fail
before; downloads `syncthing-windows-amd64-<tag>.zip` and `sha256sum.txt.asc` (or `.txt`) from
`https://github.com/syncthing/syncthing/releases/download/`, checks the zip's SHA-256 against it, extracts exactly one
`<dir>/syncthing.exe`, checks that it reports `<tag>`; then (when nothing is busy): keeper `manage=False`, stop, wait
until no process runs that exe, keep the old exe as `syncthing.exe.prev-<old tag>` (2 kept), copy the new one, start and
adopt within `syncthing_start_s`; then `hub.json syncthing.version/sha256` (the agents follow). If it does not start:
stop, put the old exe back, start it, record the failure, red card. A new major version is reported for the owner.

## 13. The repository (H18)

`finish()` of a healthy update: when the repository's files are still what the workspace started from, the workspace's
changes under `server\hub|hubtool.py|templates|web|docs|tests|testdata` are copied into the repository working tree,
the files of the commit pass the hub's secret scan and a token grep, then `git add -A -- <paths>`,
`git commit -m "<title + candidates>" -- <paths>` (identity "Home Cloud <homecloud@asus.invalid>" when git has none) and
`git push origin HEAD` with `tools.gh` as credential helper (`!'<gh>' auth git-credential`) when set. Missing git or
repository, a conflict, a scan hit or a push failure only add a note to the owner's message. A test instance uses a temp
HOME/git config and pushes only to a remote that is a folder on this computer.

## 14. Exit codes and the launcher

`hub.py serve` exits with 3 after an update was put live and after a rollback ("start me again"). The launcher must
start the hub again after that exit exactly as it does after the v1 reload watcher's exit 0 (INTERFACES.md section 1,
step 7); the integration checks this for the live launcher. The reload watcher needs the code to stay unchanged for 5 s,
while an update is copied and the exit requested within well under a second, so the two do not race. A rollback by
`hub.py` changes the code of the running (failed) hub too; it exits with 3 itself right after.
