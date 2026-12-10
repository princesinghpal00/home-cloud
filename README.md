# Home Cloud

Home Cloud is a private home server app. One always-on PC (the server, "asus") runs everything; every other PC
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

## Install on a PC

**Nothing to do on a PC that is joined to Home Cloud.** Its Home Cloud helper (the agent, 1.0.1 and later) installs
the app by itself from the server - not from GitHub - checks the download's SHA-256, puts it in
`%LOCALAPPDATA%\Programs\Home Cloud`, adds **Home Cloud** to the Desktop and the Start menu (replacing the old
browser shortcut `Home Cloud.url`) and opens it once. When the server has a newer app, the helper updates it the next
time the app is closed. The helper updates itself the same way.

A PC on your Tailscale network that is not joined can install it with one line in PowerShell:

```powershell
irm http://asus.taila43958.ts.net:8790/web/dl/install.ps1 | iex
```

The server publishes the app as `server/web/dl/HomeCloud.zip` plus `server/web/dl/app.json`
(`{"version", "sha256", "size"}`); both are build output and not in this repository.

## What is in this repository

| Folder | What |
|---|---|
| `server/` | the hub that runs on the server (Python 3.12, standard library only): `hub.py`, `hub/` modules, `templates/`, `web/` (the app's page is `web/simple/`), `docs/` |
| `server/hub/simpleui.py` | the routes behind the app's page (`/app/`, `/api/simple/...`) |
| `server/hub/assistant.py` | Claude in the app (`/api/assistant/...`) |
| `desktop/` | the Windows app: C# 5 + Microsoft Edge WebView2, built with the .NET Framework 4.8 compiler (`desktop/build.ps1`, no SDK needed) |
| `install/` | the PC installer template (the server fills in its address and the package's SHA-256) |
| `spec/` | the design documents |

Not in this repository (on purpose): settings, logs, state, keys and tokens, the Syncthing program, the trading
apps themselves and their data.

## Build the desktop app

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File desktop\build.ps1
```

It needs only Windows with .NET Framework 4.8 (built in). The WebView2 SDK (Microsoft.Web.WebView2 1.0.4370.26)
is downloaded from nuget.org when missing and checked against its pinned SHA-256. Output: `desktop\out\`.
Options: `--hub URL` (server address), `--server` (on the server itself), `--with-tray` (keep an icon by the clock).
