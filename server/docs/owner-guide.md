# Home Cloud - your guide (one page)

Home Cloud is your own cloud on the home server **asus**. In your words: "a cloud application to have all of these
features and functionality and i can sync it with any machines i want to add to this server in the future". It keeps
your files and apps the same on every computer you add, runs your apps on asus, and makes sure only asus places trades.
Dashboard: **http://asus:8790/** (also the "Home Cloud" shortcut on each computer's Desktop).

## How Home Cloud works for you
- **Save, and it is live.** Save an app in your APPLICATIONS folder on any computer. Home Cloud copies it to asus within
  seconds (**synced**), asus checks and **tests** it, and about a minute later it is **live** at `http://asus:<port>/`
  (the Apps tab shows each address). Open it from any computer or your phone: nothing is downloaded on the other
  computers, they use it as soon as asus has it. If a change is broken, asus keeps the old version running and says why.
- **Your files.** Anything you put in the **Cloud** folder (Desktop shortcut "Cloud") appears on every computer you add.
  Each computer keeps its own folders exactly as they are.
- **The round coloured Home Cloud icon by the clock** (green/blue/red/amber; a blue ring fills while uploading; on
  every computer except asus) shows what Home Cloud is doing:

  | Colour | Meaning |
  |---|---|
  | Green | Everything is synced. |
  | Blue | Syncing; hover to see how much is left. |
  | Red | A problem. Home Cloud tries to fix it by itself and Claude looks into it. |
  | Amber | Home Cloud needs you: open the chat. |
  | Grey | Paused, or just starting. |

  Windows usually hides new icons: click the ^ arrow next to the clock and drag the round Home Cloud icon onto the
  taskbar. It starts by itself when you sign in and picks up where it left off; a computer that was off catches up.
  On the dashboard a computer that is switched off is grey ("offline"); that is normal, not a problem.
  Right-click it for: Open Home Cloud, Open my Cloud folder, Messages, Sync now, Pause / Resume syncing, Restart sync.
- **Files left to upload.** While a computer sends files to asus, its Home Cloud icon becomes a blue ring that fills.
  Click the icon (or right-click, Show sync progress) for a window with a bar per folder: files and MB left, speed and
  time left. The dashboard shows the same: "Files left to upload" at the top for all computers, and a bar on each
  computer in the Computers list.
- **Chat.** Dashboard, Chat tab. Home Cloud and its Claude "doctor" write there what they found and what they fixed.
  When a decision is yours, a pop-up appears on your computers and the question has buttons in the chat. You can also
  ask anything, for example "why is home-pc red?".
- **Add a computer.** Dashboard, Computers tab, **[Add a computer]**: tick Files (and Apps if you want the apps folder
  there), then copy the one line it shows. On the new computer: install Tailscale and sign in with your account, open
  PowerShell (not as admin), paste the line and press Enter. The line works once, for 30 minutes. When it is done, the
  round coloured Home Cloud icon appears by the clock. With Apps ticked, the join also parks the old Reverse Trading /
  Hankotrade autostarts there; Home Cloud puts them back by itself once that computer has the new app code. Changes
  made there during the first sync wait for your OK (amber card; tray menu Review changes). **[Remove]** takes a
  computer out again; its files stay on it.
- **What is compressed on asus.** Your Cloud folders (including their saved old versions) and asus's spare copies of
  app versions are stored with Windows' own built-in compression, so they take less space; the Storage tab shows how
  much is saved. They stay normal files, nothing is converted, and your other computers are not changed at all. The
  running apps and their data are never compressed.

## Trading: one engine
Only asus places orders. Reverse Trading, Hankotrade or Trading View opened on another computer shows asus's app: same
account, same settings, same drawings, and nothing is sent from that computer, so an order can never be doubled.
Reverse Trading updates only when it is safe (never 16:50-17:50 New York time, never while an order is being sent).
After asus starts, Reverse Trading is view-only for a short while, until Home Cloud has seen every computer connect
once and confirmed none runs its own engine. A red card "...runs as a full trading engine" means an old copy started
on that computer: stop it there (stop.bat in the app's folder).

## When Home Cloud asks you
Only where real money or your data needs your decision: the first Reverse Trading update (and whether later ones may go
automatically), "Allow this app to trade" for a new trading app, a large delete coming from one computer ([Restore all]
puts the files back from asus's saved copies; if that fails the folder stays paused and the chat says why; or [That was
intended]), and which copy of an app to keep the first time two copies differ. Everything else runs by itself.

## If something goes wrong
- **Deleted or changed a file by mistake:** asus keeps older versions for 30 days (dashboard, Files), and each computer
  keeps files deleted by a sync in its sync trash for 30 days.
- **asus is off:** keep working; everything syncs when it is back. Nothing trades while asus is off (your stop loss and
  take profit stay at OANDA).
- **A computer is red with "can't reach the server (asus)":** check that Tailscale is on, on both computers. Your
  changes are kept and sync when the connection is back.
- **Ask for help:** type in the Chat tab, or ask the remote Claude on asus. Status is also in
  `APPLICATIONS\_server\STATUS.md` on every computer with the apps folder.
- **asus broken for a long time (rare):** a trading app can be moved to another computer: in that app's folder there,
  run `python -m app.engine claim --i-checked-asus-is-off`. It confirms, for example, "This PC now runs Reverse Trading.
  When asus comes back it switches itself to standby." Ask Claude to walk you through it. To give it back: in that
  folder run `python -m app.engine unclaim`, then on asus `python hub.py engine on`.
