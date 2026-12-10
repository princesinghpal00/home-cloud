# Keep mechanics: how a PC keeps some cloud entries and leaves the rest in the cloud only

Unit U12, Home Cloud v2, addendum H12.2-H12.5. Everything below was proven with the real Syncthing v2.1.7 binary
(`C:\Users\princ\ServerBuild\_bin\syncthing.exe`). Three test instances ran on U12's ports (19301-19303 and
19311-19313) with temporary homes:

- `ServerHub\tests\u12_st_keep_real.py` proves steps a-o (about 75 s).
- `ServerHub\tests\u12_st_versions_real.py` proves the versioner facts and the v1 to v2 switch (about 40 s).

In plain words: each PC holds a small private list of the top-level folders and files it wants on its own disk.
Everything else stays on the server only. The PC does not download it, and the PC never deletes it on the server.

## 1. The `.stignore` layout

**Server (asus).** Its `.stignore` is the server part of the template and nothing more:

```
// Server Hub - MANDATORY rules for this <Apps|Files> folder. ...   <- line 1, see section 5
// ...
/.stkeep                                  <- never synced (each PC's private list)
(?d).obsidian/workspace*.json             <- Obsidian's per-machine files, any depth, never synced
(?d).obsidian/cache
<the v1 mandatory rules: data, secrets, .git, caches, temp files ...>
#include .stglobalignore
```

**PC, "apps" and "files" folders.** The same text, plus the keep section after the marker line. The kept-file lines
below are from the Files template; the Apps template keeps `!/.stglobalignore`, `!/SERVER-APPS.md` and `!/CLAUDE.md`
instead.

```
<everything above, unchanged>
// ==== Home Cloud keep section (PCs only: the server's copy of this file ends above this line) ====
!/.stglobalignore                         <- always kept on every PC
!/.server                                 <- (files) the engine-claim channel: never cloud-only
#include .stkeep                          <- this PC's own list: one "!/<name>" line per kept top-level entry
/*                                        <- everything else at the top level: cloud-only on this PC
```

**"single" folders (one whole app, for example "rt").** These have no keep section: the PC variant is the same as the
server variant.

**How the hub produces each variant.**

- `hub.ignore.read_template(kind, "server")` returns the part above the marker. `"local"` is the v1 name for it and
  gives the same bytes.
- `read_template(kind, "pc")` returns the whole file.
- The hub serves both at `GET /ignore/<kind>/<server|pc|local|shared>.txt`. The bytes are UTF-8 with no BOM and LF
  line endings.

**Rule order matters, because the first matching rule wins.**

- The mandatory rules come first. A secret such as `data\`, `.env` or a key file therefore stays ignored even inside a
  kept entry.
- `#include .stglobalignore` comes before the keep part. The owner's shared extra rules therefore apply everywhere.

**v1 used `!.env.example` and `!.env.sample` lines. v2 drops them** (proof step g).

- Placed before `/*`, a `!` line matches at any depth. It pulled `.env.example` files, and created their folders, out
  of entries the PC had left in the cloud only.
- The v2 templates spell out the `.env.*` rule instead, with no `!` line. All `.env.<x>` names are still ignored except
  `.env.example` and `.env.sample`, which still sync inside kept entries.
- Side effect: `data\.env.example` is now ignored too. v1 synced it.

## 2. `.stkeep` and escaping (names with spaces, brackets and so on)

**File format.**

- `.stkeep` is UTF-8 with no BOM and LF line endings.
- It starts with two `//` comment lines, then has one line per kept top-level entry: `!/` plus the escaped name.
- The hub's helpers are `hub.ignore.keep_line`, `escape_name`, `parse_keep`, `render_keep`, `read_keep` and
  `write_keep`.

**Escaping.**

- On Windows the escape character is `|`. It is not a backslash, because Windows uses the backslash as the path
  separator.
- The hub escapes these characters: `[ ] { } * ? ! ,` and `|` itself.
- Of these, only `[ ] { } ! ,` can occur in a Windows file name. Escaping a character that needs no escape does no
  harm.
- Spaces inside a name need no escaping. Syncthing trims a line's leading and trailing whitespace (also a no-break
  space), so whitespace at the START or the END of a name is written as a one-character class: ` lead` becomes
  `!/[ ]lead`, `x` + no-break space becomes `!/x[NBSP]` (review 2026-12-10: v1 synced such names, so they must stay
  keepable; before, they were left out of the keep list and stopped syncing). A name that ends in a plain space, or is
  only whitespace, cannot exist on Windows and is refused (`valid_keep_name`, the agent's `Test-HcKeepName`).

| Name on disk        | Line in `.stkeep`        |
|---------------------|--------------------------|
| `Alpha Docs`        | `!/Alpha Docs`           |
| `Photos [2024]`     | `!/Photos |[2024|]`      |
| `notes {old}.txt`   | `!/notes |{old|}.txt`    |
| `a[b`               | `!/a|[b`                 |
| `Bang!, ok`         | `!/Bang|!|, ok`          |
| ` lead` (space)     | `!/[ ]lead`              |

Proof step h synced all four of the odd names above.

**An unescaped `[` is not just a wrong match: it stops the whole folder.** Syncthing reports "invalid pattern" and the
folder goes to the error state. Writing the escaped line and rescanning brings the folder back.

**Matching is case-insensitive on Windows.** `parse_keep` drops duplicate names case-insensitively and keeps the
first-seen spelling.

## 3. What was proven (H12.2 a-f and more)

| Step | Result |
|------|--------|
| a | A kept entry syncs both ways: PC to server and server to PC. Code goes up; `.env` and `data\` never do. |
| b | An entry that another PC created is **not downloaded** where it is not kept. The PC records it as ignored. The server still reports that PC as 100 % complete with 0 items needed, so no red "out of sync" state appears. |
| c | Un-keeping works safely. Remove `!/X` from `.stkeep`, rescan, then delete the local X: X is **not deleted on the server**, and nothing new appears in `.stversions`. |
| c2 | The same holds when the local delete happens before the rescan. What counts is the `.stkeep` on disk at the next scan. |
| d | Adding `!/X` back and rescanning downloads X again. A `GET /rest/db/ignores` in between does no harm. |
| e | A file written locally with the same bytes the server has gives **no** `.sync-conflict` copy, because Syncthing sees the blocks are equal. A *different* file gives a `.sync-conflict` copy on both sides, so nothing is lost. |
| f | A new local top-level entry is not uploaded until it is kept. Once kept, it is uploaded. |
| g | The v1 `!.env.example` order leaks files out of cloud-only entries (see section 1). The v2 template does not. |
| h | Escaped odd names work (see section 2). An unescaped `[` stops the folder. |
| i | `.stkeep`, `.obsidian/workspace*.json` and `.obsidian/cache` never reach the server. `.obsidian/app.json` does. |
| j | With trashcan versioning on the server, a delete or overwrite arriving from a PC lands in `<root>\.stversions\<path>`. The plain name is kept and the file's time is set to the moment of the archive. `/rest/folder/versions` lists it. |
| k | The handshake for "is it safe to free up space" works; the two checks it needs are in section 4. |
| l | `.stglobalignore`, `.server` (files) and `SERVER-APPS.md` / `CLAUDE.md` (apps) sync both ways on every PC with no `.stkeep` line. |
| m | With the folder watcher on, editing `.stkeep` takes effect by itself within seconds. With the watcher off, **nothing happens until a scan is requested**, so the agent must always ask for a scan. |
| n | Renaming a kept top-level entry on the server deletes the old name on the PCs that kept it. The new name is cloud-only there until it is kept. The hub therefore re-asks those PCs to keep the new name (section 4). |
| o | If `.stkeep` (an `#include` target) is missing, **the PC's folder stops with an error** until the file is back. No data is lost, but sync stops. |
| p | Syncthing marks `.stignore` as **hidden**. On Windows, a normal truncating write to a hidden file is refused with "access denied". A write to a temp file followed by a rename works. |

**Versioner facts** (`u12_st_versions_real.py`):

1. v1's "simple" versioner names a version `<stem>~YYYYMMDD-HHMMSS<ext>` using local time, and keeps the file's
   **original** time.
2. The trashcan cleaner runs on a timer, `cleanupIntervalS`, which defaults to 3600 s. Its first run is one interval
   after the folder starts. It deletes by **file time**.
   - After a plain switch to trashcan, a version made today of a file last edited months ago is deleted at the first
     clean.
   - `hub.stproc.fix_version_mtimes` prevents this. It raises each tagged file's time to its tag time first, and the
     version survives.
   - The real switch, `Keeper.ensure_server_versioning`, runs in this order: pause, fix the times, then one config
     write that sets trashcan with 30 days and unpauses. A journal lets it finish after a crash.
3. Trashcan keeps the plain name. The file's time is the time it was archived.
4. `/rest/folder/versions` lists both formats under the original name.
5. A hub delete, which moves the file into `.stversions`, reaches the PC as a delete. A hub restore brings the file back
   on the PC.

## 4. What happens on un-keep, and what the hub and the agent must do

**"Free up space" (un-keep, H12.4). The agent does these steps in this order:**

1. Rescan X. Wait until the PC's folder is idle with nothing left to send.
2. Read the PC's own `GET /rest/db/status?folder=` `sequence` and ask the hub:
   `GET /api/cloud/insync?folder=&path=X&device=<pc>&sequence=<n>`. The hub answers `in_sync: true` only when all of
   these hold:
   - the folder is shared with that PC;
   - X is not a never-synced name;
   - Syncthing on the server is healthy and the folder is not in error;
   - the server's `completion?device=<pc>` `sequence` is at least `n`. Proof step k showed this alone is not enough:
     it only means the server has **indexed** the change;
   - the server's own need list has nothing under X, which means it has the **data**;
   - there are no pull errors under X;
   - `/rest/db/file` for X is present, not deleted, not ignored, and at the global version.
3. Remove the `!/X` line, using an atomic write.
4. Request a scan, then wait until the ignores have reloaded: `/rest/db/file` for X reports `local.ignored`.
5. Move the local X to the Recycle Bin, not a hard delete. The server keeps its copy (proof steps c and c2).

If the hub says no, the agent stops and shows the plain `reason` the hub returned. The server copy is never touched by
an un-keep.

**Keep (H12.2 and H12.3).** Add `!/X` with an atomic write, then request a scan of X. Proof step m shows the scan is
needed.

**The hub's part** (`hub\clouddrive.py`, already built):

- `POST /api/cloud/keep {device, folder, name, keep}` queues the agent action
  `keep {folder, name, keep, request_id[, rename_from]}` through the existing action channel. It records the request in
  devices.json under `keep_requests`. Request states:
  - `queued` when first asked;
  - `sent` once the agent has fetched it;
  - `done` or `failed` from the agent's answer, or `done` as soon as the PC's reported keep list shows the wish;
  - `replaced` when a newer request for the same entry arrives;
  - re-asked after 60 s if the action expired while the PC was off, or 15 min after `sent` with no answer.
- The agent reports its keep lists as `report.keep = {apps: [names], files: [names]}` (H13). The hub copies them into
  devices.json every 5 s. If a big list would push the report over its 64 KiB limit, the agent sends
  `POST /api/cloud/keep/report` (up to 4 MiB) instead.
- A server-side rename of a top-level entry (`POST /api/cloud/rename`) automatically queues
  `keep {name: <new>, keep: true, rename_from: <old>}` for every PC that kept the old name.
  - The agent must drop the old line only after the local old entry is gone. Proof step n shows Syncthing deletes it.
  - The agent must not move it to the Recycle Bin itself.
- `GET /api/cloud/list` shows `kept_on` (PC names) and, with `&device=`, `kept_here` for each entry.
  - A PC that reports no keep list is a v1 agent that syncs everything, so it counts as keeping all.

**What the agent must never do:**

- Leave `.stkeep` missing (proof step o). Create it **before** writing a `.stignore` that includes it. On first
  migration, fill it with every top-level entry that exists on the PC now, so nothing on that PC changes.
  `hub.ignore.write_folder_ignores(folder, kind, variant="pc")` does exactly this and is the reference.
- Write `.stignore` or `.stkeep` in place (proof step p). Always write a temp file, then rename it over the target.
- Put an unescaped name in `.stkeep` (proof step h).

## 5. One compatibility rule (found by the v1 join test)

The v1 `join.ps1` decides whether an existing `.stignore` is the hub's own file by this regex:
`//\s*Server Hub - MANDATORY`.

- If the file matches, `join.ps1` simply rewrites it.
- If it does not match, `join.ps1` treats it as "foreign" and **moves its extra lines into the shared, synced
  `.stglobalignore`**.
  - For a PC-variant file, that would put `/*` into the shared file and stop sync on every device.
  - For a file starting with `/Reverse Trading`, that line would spread to every device.

So line 1 of every v2 template still says `// Server Hub - MANDATORY ...`. `u12_ignore.Templates.test_v1_marker_line`
guards this. A v2 `join.ps1` should accept both that phrase and any future "Home Cloud" phrase.
