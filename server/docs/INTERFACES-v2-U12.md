# INTERFACES v2: U12, cloud drive, hub side (H12, H12.8, the hub parts of H19)

Owner: unit U12. This adds to `INTERFACES.md` (v1) and does not replace it.

What U12 owns:

- `hub\clouddrive.py` (new)
- `hub\ignore.py`
- `hub\stproc.py` (server versioning)
- `hub\pairing.py` (keep lists, join defaults)
- `templates\stignore-*.txt` and `templates\stglobalignore.txt`
- `tests\u12_*.py`

The proven Syncthing behaviour is written up in `..\..\KEEP-MECHANICS.md` (the U12 folder).

## 1. Module `hub.clouddrive`

The module follows the v1 module contract:

- `start(ctx)` creates `ctx.clouddrive` (a `CloudDrive`).
- It calls `register_agent_action()`, which adds "keep" to the agent action whitelist and is idempotent.
- It finishes any trash moves that a stopped hub left half-done.
- It registers the routes and subscribes to `ctx.events.on_item`, which records who created each top-level entry.
- It starts the background hash thread, the 5 s keep sync (`every("clouddrive-keep", 5)`) and an hourly cleanup.
- `stop(ctx)` saves the hash cache.

Other modules (`ctx.st`, `ctx.agents`, `ctx.pairing`, `hub.files`) are looked up only when a request needs them. If
they are missing, the affected routes answer 503 or a plain "no", and the rest keeps working.

**Integration:** add `"hub.clouddrive"` to `MODULE_ORDER` in `hub\__init__.py`, after `"hub.pairing"`.

**State it keeps:**

| Path | Contents |
|------|----------|
| `state\clouddrive\sha256.json` | Hash cache: path, size, mtime_ns, sha256. Up to 50,000 entries. |
| `state\clouddrive\origins.json` | Which PC or "server" created each top-level entry. |
| `state\clouddrive\pending\*.json` | Trash-move journals; a restart finishes them. |
| `tmp\uploads\cloud\<id>.json` and `<id>.hubpart` | Resumable uploads. Kept 7 days idle; done or failed ones kept 1 day. |
| `tmp\clouddrive\` | Staging folder for atomic moves. When tmp is on another drive, `<root>\.hub-<tag>.hubtmp` is used instead; every template ignores it. |

**Python API used by other modules:**

| Call | Returns / does |
|------|----------------|
| `ctx.clouddrive.vaults()` | `[{"folder","name","path","server_path"}]` for every top-level entry that has a `.obsidian\` folder. For the H19 CLAUDE.md writer. |
| `ctx.clouddrive.request_keep(device, folder, name, keep)` | Same as `POST /api/cloud/keep`. |
| `ctx.clouddrive.insync(folder, path, device, sequence)` | Same as `GET /api/cloud/insync`. |
| `ctx.clouddrive.deleted(folder)` and `restore(folder, ids)` | Recently deleted list and restore. |
| `hub.clouddrive.clean_keep_args(args)` | Validates the arguments of the agent action "keep" (section 3). |

## 2. Routes

**General rules for all routes:**

- Every route works through the gateway. POST needs `X-HUB: 1`, as in v1.
- POST bodies are at most 4 MiB; GET answers are at most 8 MiB. Work that can take long (more than 2,000 files to
  move, or hashing more than 64 MiB) runs off the request thread and gives back a job or a "verifying" state.
- `folder` is always `apps` or `files`. `path` is relative and uses `/` or `\`. An empty path means the top of the
  folder.
- Errors are `{"ok": false, "error": "<plain English>", ...extra}`. RuntimeError maps to 409, as in v1.

**Path checks (every route):**

- **400** for any of these:
  - `..`;
  - a drive letter, an absolute path or a UNC path;
  - `:` or the characters `<>"|?*` or control characters;
  - reserved names (CON, NUL, COM1 and so on);
  - a trailing dot or space;
  - a name over 255 characters, or a path over 1,000.
- **403** for any of these:
  - a junction or symbolic link anywhere on the path, or a real path outside the root;
  - `data` at any depth;
  - `.git`, or `.env*` (except `.env.example` and `.env.sample`);
  - key and secret names;
  - Syncthing temp files, `.hubpart` and `.hubtmp`;
  - anything the folder's mandatory ignore rules ignore;
  - 8.3 short-name aliases, which are checked too;
  - hub-private folders, as `hub.files` defines them.
- `.server` in Files is hidden: 403.
- `_server` and `SERVER-APPS.md` in Apps are read-only: 403 on any write.
- The markers `.stfolder`, `.stignore`, `.stkeep`, `.stglobalignore` and `.stversions` give 404 and are never listed.

| Route | Request | Answer |
|-------|---------|--------|
| GET `/api/cloud/roots` | none | `{roots:[{id,label,exists,kind}], max_range, chunk_size, versions_days}` |
| GET `/api/cloud/list` | `folder, path, device?` | `{folder, path, label, entries:[{name, type:"file"/"dir", size, mtime, sha256? (files up to 64 MiB, when cached; otherwise hashed in the background), kept_on:[PC names], origin:"<PC>"/"server"/null, obsidian_vault, deleted:false, kept_here? (with device)}], truncated (over 5,000 entries), kept_on, device?:{id,name,shares,keep_mode:"list"/"all",kept}}`. Folders first, then names A-Z. |
| GET `/api/cloud/stat` (extra) | `folder, path, hash=1?` | `{folder, path, type, size, mtime, mtime_ns, kept_on, obsidian_vault, sha256, sha256_pending, etag}`. `hash=1` hashes files up to 64 MiB at once; bigger ones in the background (`sha256_pending`). |
| GET `/api/cloud/file` | `folder, path, offset=0, length` (up to 8 MiB; default is the rest, capped at 8 MiB) | Raw bytes, `application/octet-stream`. Headers: `ETag` = `"sha256-<hex>-<size>"` or `"size-<size>-<mtime_ns>"`, `Last-Modified`, `X-Total-Size`, `X-Offset`, `X-Length`, `X-SHA256` (when known). 416 if the offset is past the end; 409 if the file changed while it was read or is locked. **The gateway forwards only ETag and Last-Modified**, so through the gateway read the size and hash from the ETag or from `/stat`. |
| POST `/api/cloud/upload/start` | `{folder, path, size, sha256, base_sha256/null, mtime?, device?}` (body up to 64 KiB) | `{ok, upload_id, chunk_size: 4 MiB, received, resumed}`. Starting the same upload again (same folder, path, size, sha256, base and device) resumes it. 507 if less than 3 GB would stay free; 409 if a folder has that name. |
| POST `/api/cloud/upload/chunk?upload_id=&offset=` | Raw bytes, up to 4 MiB | `{ok, received, size}`. The offset must equal what the server holds, otherwise 409 `{received}`. Each chunk is written to disk (fsync) before the answer. |
| GET `/api/cloud/upload/status?upload_id=` | none | `{upload_id, state:"receiving"/"verifying"/"done"/"failed", folder, path, size, received, result, error}` |
| POST `/api/cloud/upload/finish` | `{upload_id}` | 200 `{ok, path_written, conflict, identical, replaced, sha256, size}`, or **202 `{state:"verifying"}`** (poll the status route) when hashing would take too long. The conflict rule is below the table. A sha256 mismatch fails the upload with 409 and writes nothing. The caller's `mtime` is applied. |
| POST `/api/cloud/mkdir` | `{folder, path, device?}` | `{ok, path}`. 409 if the name exists; 404 if the parent is missing. |
| POST `/api/cloud/rename` | `{folder, path, to}` or `{folder, path, new_name}` | `{ok, path, to, changed, keep_requests:[{device,request_id}]}`. Case-only renames work. 409 if the target exists; 400 for a move into itself. Renaming a top-level entry asks every PC that kept it to keep the new name. |
| POST `/api/cloud/delete` | `{folder, path, device?}` | `{ok, path, days:30, files, kept_back, state:"done"/"finishing", job?}`. Moves the entry into `<root>\.stversions\<path>` (the 30-day trash) with the time set to now. Content that never syncs (for example `data\` inside an app) is left in place and counted in `kept_back`. |
| GET `/api/cloud/deleted` | `folder, path? (prefix)` | `{folder, items:[{id, path, name, size, deleted_at, days_left, kind:"deleted"/"replaced", top}], count, truncated (over 2,000), total_bytes, days}`. Newest first. Lists both v1 tagged names (`name~YYYYMMDD-HHMMSS.ext`) and trashcan plain names. |
| POST `/api/cloud/restore` | `{folder, ids:[...]}` or `{folder, id}`; an id may be a trash folder (body up to 1 MiB) | `{ok, state:"done", restored, restored_count, skipped, errors}`, or `{state:"restoring", job}` for more than 2,000 files. Picks the newest version of each path. A different file now in that place is moved to the trash first; an identical one is skipped. |
| GET `/api/cloud/insync` | `folder, path, device, sequence?` | `{folder, path, device, in_sync, reason (plain English), checked:{sequence_pc, sequence_server, need_items, server_has_path, folder_state}}`. Checks are in KEEP-MECHANICS section 4. Without `sequence`, the agent's last fresh report (`folders[].sequence`) is used; with neither, the answer is no. |
| GET `/api/cloud/keep` | `device?` | `{devices:[{device, name, folders:{apps/files:{mode:"list"/"all", names, always}}, reported_at, source, requests:[last 50]}]}` |
| POST `/api/cloud/keep` | `{device, folder, name, keep:true/false}` | `{ok, request_id, action_id, state:"queued", device, text}`. 409 for an always-kept name or a folder the PC does not link; 404 for an unknown PC, or a keep of a name the cloud does not have; 503 when the agents or pairing module is not running. |
| POST `/api/cloud/keep/report` (extra) | `{device_id, keep:{apps:[...]/null, files:[...]/null}}` (body up to 4 MiB) | `{ok, changed, counts}`. For keep lists that would make the normal agent report exceed 64 KiB. |
| GET `/api/cloud/vaults` | none | `{vaults:[{folder,name,path,server_path}]}` |
| GET `/api/cloud/jobs?id=j-...` | none | `{id, kind, state:"running"/"done"/"failed", info, started, finished, result, error}`. 404 after a hub restart, because jobs are not stored; journals finish the work at start. |

**The upload conflict rule (H12.7):**

- If the server already has identical bytes, nothing is written.
- If `base_sha256` equals the server's current file, the current file goes to the trash and the upload replaces it.
- In any other case, including no base while a file exists, the upload is written as a conflict copy:
  `<stem> (conflict from <pc> <yyyy-mm-dd hh.mm>)<ext>`. If that name is taken, " 2", " 3" and so on are added.

## 3. The agent action "keep" (contract for U13)

The hub sends this action through the v1 action channel:

```
{"action": "keep", "args": {"folder": "apps"|"files", "name": "<top-level name>", "keep": true|false,
                            "request_id": "r-<12 hex>", "rename_from": "<old top-level name>"?}}
```

**What the agent does:**

- **`keep: true`:** add `!/<escaped name>` to `.stkeep` with an atomic write, then ask Syncthing to scan that name.
- **`keep: false`:** do the full "free up space" sequence in KEEP-MECHANICS section 4. That means calling
  `GET /api/cloud/insync` with the PC's own `sequence`, and refusing with the hub's `reason` when it says no.
- **With `rename_from`:** add the new name, and drop the old line only once the local old entry is gone.
- **Answer:** use the normal action result (`ok`, `output` in plain English). The hub marks the request done or
  failed from it.
- **Report:** include `keep: {apps:[names]|null, files:[names]|null}` and `folders[].sequence` in every report.
  - `null` or a missing value means "v1, syncs everything".
  - If the lists would push the report over 64 KiB, send them to `POST /api/cloud/keep/report` instead.

**The hub's side today:**

- `register_agent_action()` patches `hub.agents.ACTIONS` and `Agents.clean_args` at runtime.
- Integration should make it native: add `"keep"` to `ACTIONS` in `agents.py`, and call
  `clouddrive.clean_keep_args(args)` from `clean_args` for that action. The runtime patch then sees this and does
  nothing.

## 4. `hub.ignore` (templates and keep lists)

**Templates:**

- `read_template(kind, part)`: kind is `apps`, `single` or `files`; part is `server` (the same as `local`), `pc` or
  `shared`.
- `has_keep_section(kind)`, `always_kept(kind)` (apps: `.stglobalignore`, `SERVER-APPS.md`, `CLAUDE.md`; files:
  `.stglobalignore`, `.server`), `FOLDER_KINDS`, `KEEP_MARKER`, `KEEP_FILE = ".stkeep"`, `MARKERS`.
- `mandatory_text(kind)` and `mandatory_matcher(kind)` give the template's own rules, without its includes. The cloud
  API uses them, so they apply even when a folder's `.stignore` is broken.

**Keep lists:**

- `valid_keep_name`, `escape_name`, `unescape_name`, `keep_line`, `parse_keep`, `render_keep`, `read_keep`,
  `write_keep` (atomic), `keep_candidates(folder, kind)`.
- `write_folder_ignores(folder, kind, first_lines=(), variant="server"|"pc")`. For `pc` it creates `.stkeep` first,
  listing every top-level entry present now (the migration rule).

**Line 1 of every template still reads `// Server Hub - MANDATORY ...`** (KEEP-MECHANICS section 5).

## 5. `hub.pairing` (devices.json and joining)

**devices.json** gains two fields per device:

- `"keep": {"apps": [names]|null, "files": [names]|null, "at", "source": "agent"|"api"}`.
- `"keep_requests": [{id, folder, name, keep, state, action_id, tries, at, queued_at, sent_at?, finished_at?,
  output, rename_from?}]`. Open requests (`queued`, `sent`) are always kept; finished ones are dropped, oldest first,
  beyond 200.
- Both are carried over when a PC joins again.

**Methods:** `keep_lists(dev)`, `set_keep_lists(dev, lists, source)`, `update_keep_requests(dev, fn)`,
`clean_keep_names(list)`.

**Routes:** `GET /ignore/<kind>/<server|pc|local|shared>.txt`.

**Changes to the `POST /api/pair` reply:**

- New fields: `ignore_variant:"pc"`, `files_default:"%USERPROFILE%\\Home Cloud"`, `files_dir_name:"Home Cloud"`, and
  `keep` (the previous lists on a re-join).
- The join template placeholder `__HC_FILES_DIR__` is optional; it is rendered when present.

**Server folders** created for a new PC: apps and files use trashcan versioning (30 days); rt and app-* stay on v1
"simple".

## 6. `hub.stproc` (server versioning, H12.5)

**Helpers:**

- `server_versioning()` returns trashcan with `cleanoutDays` 30.
- `versioning_is_server(v)`.
- `untag_version_name(name)` returns `(original name, tag time or None)`.
- `versions_dir(folder_cfg)`.
- `fix_version_mtimes(dir)` raises each tagged file's time to its tag time; it never lowers a time and never follows
  links.

**The switch:**

- `ensure_base_folders()` creates apps and files with trashcan.
- `Keeper.ensure_server_versioning()` is called from `adopt()`. It switches an existing v1 apps/files folder in this
  order: pause, then `fix_version_mtimes`, then one full PUT (trashcan and unpaused).
- A journal in `state` lets a crash halfway finish later. It returns the list of folders it switched.
