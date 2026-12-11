# Home Cloud

Home Cloud is a private home server app. One always-on PC (the server, "asus") holds everything; every other PC
opens the **Home Cloud** desktop app to use it over Tailscale. Nothing is open to the internet.

## What the app looks like

A dark Windows program (not a web browser) with tabs like a web browser:

- **Home** (the first tab, always there):
  - **Apps**: the apps you can launch, each with one **Launch** button (for now only **Reverse Trading**).
  - **Needs your input**: a numbered list of things Home Cloud needs you to decide.
  - **Uploading**: shown while a PC is sending files to the server, with a **Pause uploading** / **Resume
    uploading** button for that PC.
- A launched app opens in its own tab. Drag tabs to move them, click **x** to close one. Switching tabs never
  reloads an app.
- **Claude** button: chat with Claude. It runs on the server the same way as Claude Code: it can read files,
  check things, remembers the whole chat, and follows the owner's rules (it never trades, never shows secrets).
- **Settings** button: Reverse Trading's OANDA API tokens and accounts (tokens are saved on the server only; they
  are never shown again, only "saved").

Changes to the app's page never reload it while you look at it: new looks apply at once without a flash, new code
is taken while the window is hidden.

## Your files: the server holds everything, each PC keeps what you choose

- The server has every file from every PC. A PC keeps only what was made on it, or what you asked it to keep.
  Nothing made on one PC is downloaded to another PC unless you ask.
- Two cloud folders: **Files** (the "Home Cloud" folder on a newly joined PC) and **Apps** (the apps folder you
  joined, for example your Desktop).
- Anything new you put into the folder on a PC stays there and uploads in the background. You can use it at once.
- Deleted or replaced files stay in **Recently deleted** on the server for 30 days.
- There is no Files screen on purpose. Ask Claude in the app, in plain words:
  - "What is in my cloud?" / "Is my Photos folder on home-pc?"
  - "Put the Taxes folder on home-pc." (it downloads while that PC is on)
  - "Free up space on home-pc: I don't need Old Projects there." (the PC first checks that the server has every
    file; then its copy goes to the Recycle Bin; the server keeps everything)
  - "What did I delete last week?" / "Get back budget.xlsx."
  - "Pause the upload on home-pc." / "Resume it."
- Obsidian keeps working: on a PC with Obsidian every vault is kept there; each PC keeps its own window layout.

## Every night: a check for upgrades

At 02:47 Home Cloud asks Claude to look on GitHub for faster or lighter ways to run the server: new official
releases of the programs it uses, and new projects and techniques. Safe things go in by themselves, only after
every Home Cloud test passes; if the new code is not healthy within 2 minutes, the previous version is put back by
itself. Other people's projects are only proposed ("Do it" / "No"). The trading apps, their data, the safety
checks and Claude's own limits are never changed automatically. A good update is saved to this repository; if the
upload to GitHub fails, it is only noted.

## Set up a new PC

Open a normal PowerShell window (not as administrator) and run:

```powershell
irm https://raw.githubusercontent.com/princesinghpal00/home-cloud/main/install/setup.ps1 | iex
```

It shows a checklist and asks before it installs anything. Run it again at any time; finished steps are skipped.

1. **winget**, the Windows package installer (opens the Microsoft Store on "App Installer" when it is missing)
2. **Tailscale**, the private network to the server; you sign in with the same account the server uses
3. **The server**: checks that this PC reaches Home Cloud over Tailscale
4. **GitHub Desktop and Git**
5. **Microsoft Edge WebView2 runtime**, which the app draws its window with
6. **Join**: pairs the PC with the server, installs **Syncthing** (the file sync) and the Home Cloud helper; the
   helper installs the app and the Desktop folder **HOME CLOUD DESKTOP** (the app and the Cloud folder)
7. **Open the app**: only when every step above is done

`HOMECLOUD_CHECK=1` only shows the checklist; `HOMECLOUD_SERVER` / `HOMECLOUD_PORT` change the server's
Tailscale name (default `asus`) and port (default 8790); `HOMECLOUD_YES=1` answers yes to every question.

## Install on a PC

**Nothing to do on a PC that is joined to Home Cloud.** Its Home Cloud helper (the agent, now 2.0.0) installs
the app by itself from the server - not from GitHub - checks the download's SHA-256, puts it in
`%LOCALAPPDATA%\Programs\Home Cloud`, adds **Home Cloud** to the Desktop folder **HOME CLOUD DESKTOP** (with a shortcut to the Cloud folder) and the Start menu and opens it once. When
the server has a newer app, the helper updates it the next time the app is closed. The helper updates itself the
same way.

On a joined PC the app can also be installed again with one line in PowerShell (a PC that has not finished setup is sent to the setup above):

```powershell
irm http://asus.taila43958.ts.net:8790/web/dl/install.ps1 | iex
```

The server publishes the app as `server/web/dl/HomeCloud.zip` plus `server/web/dl/app.json`
(`{"version", "sha256", "size"}`); both are build output and not in this repository.

## What is in this repository

| Folder | What |
|---|---|
| `server/` | the hub that runs on the server (Python 3.12, standard library only): `hub.py` (a small start-up guard that can undo a bad update), `hub/` modules, `hubtool.py`, `templates/` (the PC agent, the join and leave scripts, the rules for Claude), `web/` (the app's page is `web/simple/`), `docs/` |
| `server/hub/simpleui.py` | the routes behind the app's page (`/app/`, `/api/simple/...`) |
| `server/hub/clouddrive.py` | the cloud drive (`/api/cloud/...`: browse, keep on a PC, free up space, Recently deleted) |
| `server/hub/assistant.py` | Claude in the app (`/api/assistant/...`) |
| `server/hub/upgrades.py`, `server/hub/selfupdate.py` | the nightly upgrade check and the safe self-update |
| `server/templates/agent.ps1` | the helper on every PC (version 2.0.0) |
| `server/doctor/` | the automatic doctor's rules and its tool shim |
| `server/tests/`, `server/testdata/` | every test suite (hub, agent, join, cloud drive, Claude, upgrades) |
| `tools/run-tests.ps1` | runs a suite in a safe test environment |
| `desktop/` | the Windows app: C# 5 + Microsoft Edge WebView2, built with the .NET Framework 4.8 compiler (`desktop/build.ps1`, no SDK needed) |
| `install/` | the PC installer template (the server fills in its address and the package's SHA-256) |
| `spec/` | the design documents |

Not in this repository (on purpose): settings, logs, state, keys and tokens, the Syncthing program, the trading
apps themselves and their data.

## Run the tests

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File tools\run-tests.ps1 -Pattern "u12_*.py" -TempProfile
```

One suite at a time (they share test ports). The suites: `u4_*.py`, `u5_test_*.py`, `u6_*.py`, `u7_*.py`,
`u10_test_*.py`, `u11_*.py`, `u12_*.py`, `u13_test_*.py`, `u16_*.py`, `u17_*.py`, `u18_*.py` (use `-TempProfile`
for u12, u16 and u17). Tests never touch the live server: they start their own test servers on test ports, use a
temporary profile folder, and never contact a broker.

## Build the desktop app

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File desktop\build.ps1
```

It needs only Windows with .NET Framework 4.8 (built in). The WebView2 SDK (Microsoft.Web.WebView2 1.0.4370.26)
is downloaded from nuget.org when missing and checked against its pinned SHA-256. Output: `desktop\out\`.
Options: `--hub URL` (server address), `--server` (on the server itself), `--with-tray` (keep an icon by the clock).
