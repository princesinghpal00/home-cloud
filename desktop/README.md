# Home Cloud - the Windows app

Home Cloud is now a real Windows program with its own dark window. It shows your home server's pages (Home, Files,
Apps, Claude, Computers, Settings) and opens your apps inside the same window. Nothing opens in a web browser.

## What you see

* **A dark window** called "Home Cloud" with the blue cloud-and-house icon. It opens where you left it last time.
* **Your apps in tabs.** Opening an app (for example Reverse Trading) puts it in a tab inside Home Cloud. Switching
  between Home Cloud's pages and your apps keeps each app exactly where it was: nothing reloads. An app can also get
  its own window ("open in its own window").
* **Links stay inside.** A link to another web site, or a page that tries to open a new window, opens as another tab
  in Home Cloud. Downloads ask you where to save the file (starting in your Downloads folder).
* **The cloud icon next to the clock** (notification area). Its colour tells you how things are:
  green = everything is synced, blue = syncing (with a ring that fills up as files upload), amber = Home Cloud needs
  you, red = a problem, grey = paused or starting. Hover over it to see how many files are left and how long it will
  take. Right-click it for: Open Home Cloud, Show sync progress, Pause sync / Resume sync (on a PC), Quit Home Cloud.
* **Pop-ups** when Home Cloud needs a decision from you or Claude has answered. Click one to go straight there.
* **Closing the window (X) keeps Home Cloud running in the notification area**, so syncing and pop-ups continue. Use
  "Quit Home Cloud" in the icon's menu to really stop it.
* **When the server cannot be reached** (for example the server restarts, or the PC is away from home without
  Tailscale) a calm dark page explains it and retries by itself. As soon as the server answers, the normal window comes
  back - without starting over. On a PC you can still open your local Home Cloud folder from that page.

## Where it is installed

* **On the server** the hub installs it into `C:\Users\princ\HomeCloudApp\` and puts "Home Cloud" shortcuts on the
  Desktop and in the Start menu.
* **On a PC** the Home Cloud agent installs it into `%USERPROFILE%\HomeCloudAgent\app\`.

## Updates

New versions arrive by themselves. Home Cloud never closes its window while you are using it: an update waits until
the window is closed (Home Cloud is then in the notification area), restarts Home Cloud with the new version, and puts
it back next to the clock.

## For whoever builds it

```
powershell -NoProfile -ExecutionPolicy Bypass -File desktop\build.ps1 -Offline
powershell -NoProfile -ExecutionPolicy Bypass -File desktop\build.ps1 -Offline -SelfTest
```

* Needs only what Windows already has: the .NET Framework 4.8 C# compiler (`csc.exe`) and the WebView2 runtime
  (part of Windows 11 / Edge). The WebView2 SDK files come from `C:\Users\princ\ServerBuild\_bin\webview2\pkg`
  (checked against fixed SHA-256 values). Without `-Offline` and without that folder the script downloads the official
  NuGet package once and checks it first.
* The result is `desktop\out\`: `Home Cloud.exe`, three WebView2 files, the icon and `build.json` (version and the
  SHA-256 of every file). The hub packages exactly that folder for the PCs (`hub.py app-package`).
* `-SelfTest` starts the app in test mode with its own temporary folders and a tiny local test web server on
  127.0.0.1:19341. It checks 33 things (dark window, WebView2, the page talking to the app, app tabs that
  survive switching without reloading, links and downloads staying inside, tray colours, pop-ups, the agent's files,
  hide/show signals, updates only while hidden, a second start, the offline page) and exits with 0 only if all pass.
* Source: `src\*.cs` (C# 5), `src\offline.html` (the offline page, built into the exe), `src\app.manifest`,
  `tools\IconGen.cs` (draws the icon; run `build.ps1 -Icon` to redraw it).
* The exact rules between the app, the page, the agent and the hub are in `ServerHub\docs\INTERFACES-v2-U14.md`.
