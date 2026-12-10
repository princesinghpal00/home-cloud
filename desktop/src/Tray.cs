// Home Cloud desktop app - the notification-area icon, its menu and pop-up notifications (v2 H14.4).
using System;
using System.Collections.Generic;
using System.Drawing;
using System.IO;
using System.Linq;
using System.Windows.Forms;

namespace HomeCloud
{
    public sealed class TrayController : IDisposable
    {
        readonly NotifyIcon _ni;
        readonly ContextMenuStrip _menu;
        readonly ToolStripMenuItem _miStatus, _miOpen, _miProgress, _miPause, _miQuit;
        readonly Dictionary<string, Icon> _icons = new Dictionary<string, Icon>();
        readonly string _shownFile;
        readonly List<string> _shown = new List<string>();
        string _iconKey = "", _balloonUrl = "";
        bool _paused;
        public const int ShownKeep = 300;

        public event EventHandler OpenClicked;
        public event EventHandler ProgressClicked;
        public event EventHandler QuitClicked;
        public event Action<bool> PauseClicked;           // true = pause, false = resume
        public event Action<string> NotificationClicked;  // the notification's url (or "")

        public TrayController(string shownFile, bool pauseAvailable)
        {
            _shownFile = shownFile;
            LoadShown();
            _menu = new ContextMenuStrip();
            _menu.Renderer = new ToolStripProfessionalRenderer(new DarkMenuColors());
            _menu.BackColor = DarkMenuColors.Back;
            _menu.ForeColor = DarkMenuColors.Text;
            _menu.ShowImageMargin = false;
            _miStatus = new ToolStripMenuItem("Home Cloud is starting...");
            _miStatus.Enabled = false;
            _miOpen = new ToolStripMenuItem("Open Home Cloud");
            _miOpen.Font = new Font(_miOpen.Font, FontStyle.Bold);
            _miOpen.Click += delegate { Raise(OpenClicked); };
            _miProgress = new ToolStripMenuItem("Show sync progress");
            _miProgress.Click += delegate { Raise(ProgressClicked); };
            _miPause = new ToolStripMenuItem("Pause sync");
            _miPause.Visible = pauseAvailable;
            _miPause.Click += delegate { Action<bool> h = PauseClicked; if (h != null) h(!_paused); };
            _miQuit = new ToolStripMenuItem("Quit Home Cloud");
            _miQuit.Click += delegate { Raise(QuitClicked); };
            _menu.Items.AddRange(new ToolStripItem[] { _miStatus, new ToolStripSeparator(), _miOpen, _miProgress, _miPause,
                new ToolStripSeparator(), _miQuit });
            foreach (ToolStripItem it in _menu.Items) it.ForeColor = DarkMenuColors.Text;
            _miStatus.ForeColor = DarkMenuColors.Muted;

            _ni = new NotifyIcon();
            _ni.ContextMenuStrip = _menu;
            _ni.Text = "Home Cloud";
            SetIcon("starting");
            _ni.MouseClick += delegate(object s, MouseEventArgs e) { if (e.Button == MouseButtons.Left) Raise(OpenClicked); };
            _ni.BalloonTipClicked += delegate { Action<string> h = NotificationClicked; if (h != null) h(_balloonUrl); };
            _ni.Visible = true;
        }

        void Raise(EventHandler h) { if (h != null) h(this, EventArgs.Empty); }

        /// <summary>Self-test: the menu entries the owner can see, and clicking one ("open", "progress", "pause",
        /// "quit") exactly as a mouse click would.</summary>
        internal string[] MenuTexts()
        {
            List<string> t = new List<string>();
            foreach (ToolStripItem it in _menu.Items) if (it is ToolStripMenuItem && it.Available) t.Add(it.Text);
            return t.ToArray();
        }

        internal void ClickMenu(string which)
        {
            switch (which)
            {
                case "open": _miOpen.PerformClick(); break;
                case "progress": _miProgress.PerformClick(); break;
                case "pause": _miPause.PerformClick(); break;
                case "quit": _miQuit.PerformClick(); break;
            }
        }

        public string IconKey { get { return _iconKey; } }
        public string TooltipText { get { return _ni.Text; } }
        public bool Paused { get { return _paused; } }

        void SetIcon(string key)
        {
            if (!TrayArt.IsValidIconKey(key)) key = "starting";
            if (key == _iconKey) return;
            Icon icon;
            if (!_icons.TryGetValue(key, out icon))
            {
                int size = Math.Max(16, SystemInformation.SmallIconSize.Width);
                using (Bitmap bmp = TrayArt.ForKey(key, size)) icon = Icon.FromHandle(bmp.GetHicon());
                _icons[key] = icon;        // at most 6 states + 42 rings: never destroyed while the app runs
            }
            _ni.Icon = icon;
            _iconKey = key;
        }

        public void SetView(TrayView view, string statusLine, bool? paused)
        {
            SetIcon(view.Icon);
            string tip = view.Tooltip ?? "Home Cloud";
            if (tip.Length > 63) tip = tip.Substring(0, 60) + "...";
            if (_ni.Text != tip) _ni.Text = tip;
            string line = string.IsNullOrEmpty(statusLine) ? tip : statusLine;
            if (line.Length > 80) line = line.Substring(0, 77) + "...";
            _miStatus.Text = line.Replace("&", "&&");
            if (paused.HasValue)
            {
                _paused = paused.Value;
                _miPause.Text = _paused ? "Resume sync" : "Pause sync";
            }
        }

        /// <summary>
        /// Pops up the notifications not shown before (ids remembered in data\shown.json, last 300). Several new ones
        /// at once give ONE pop-up (the newest, titled with the count). "need-..." ids that are no longer listed are
        /// forgotten, so a decision that comes back later pops up again. Returns how many were new.
        /// </summary>
        public int Notify(object[] items)
        {
            if (items == null) return 0;
            List<Dictionary<string, object>> fresh = new List<Dictionary<string, object>>();
            HashSet<string> present = new HashSet<string>();
            foreach (object o in items)
            {
                Dictionary<string, object> n = o as Dictionary<string, object>;
                string id = Json.Str(n, "id");
                if (string.IsNullOrEmpty(id) || id.Length > 200) continue;
                present.Add(id);
                if (!_shown.Contains(id) && !fresh.Any(x => Json.Str(x, "id") == id)) fresh.Add(n);
            }
            int before = _shown.Count;
            _shown.RemoveAll(id => id.StartsWith("need-") && !present.Contains(id));
            bool changed = _shown.Count != before;
            if (fresh.Count > 0)
            {
                Dictionary<string, object> last = fresh[fresh.Count - 1];
                string title = Json.Str(last, "title") ?? "Home Cloud";
                if (fresh.Count > 1) title = title + " (" + fresh.Count + ")";
                ShowBalloon(title, Json.Str(last, "text") ?? "", Json.Str(last, "url") ?? "");
                foreach (Dictionary<string, object> n in fresh) _shown.Add(Json.Str(n, "id"));
                changed = true;
            }
            if (_shown.Count > ShownKeep) _shown.RemoveRange(0, _shown.Count - ShownKeep);
            if (changed) SaveShown();
            return fresh.Count;
        }

        /// <summary>Self-test: remember the pop-up but do not show it on the desktop.</summary>
        public bool Silent;
        public string LastBalloonTitle, LastBalloonText;
        public int BalloonCount;

        public void ShowBalloon(string title, string text, string url)
        {
            title = Clip(string.IsNullOrEmpty(title) ? "Home Cloud" : title, 63);
            text = Clip(string.IsNullOrEmpty(text) ? " " : text, 255);
            _balloonUrl = url ?? "";
            LastBalloonTitle = title;
            LastBalloonText = text;
            BalloonCount++;
            if (Silent) return;
            try { _ni.ShowBalloonTip(15000, title, text, ToolTipIcon.Info); }
            catch (Exception e) { Log.Write("pop-up failed: {0}", e.Message); }
        }

        static string Clip(string s, int max)
        {
            s = s.Replace("\r", " ").Replace("\n", " ");
            return s.Length > max ? s.Substring(0, max - 3) + "..." : s;
        }

        void LoadShown()
        {
            Dictionary<string, object> d = Json.ReadFile(_shownFile);
            object[] ids = Json.Arr(d, "shown");
            if (ids == null) return;
            foreach (object o in ids) { string s = o as string; if (!string.IsNullOrEmpty(s)) _shown.Add(s); }
        }

        void SaveShown()
        {
            try { Json.WriteFileAtomic(_shownFile, Json.Obj("shown", _shown.ToArray())); }
            catch (Exception e) { Log.Write("shown.json not saved: {0}", e.Message); }
        }

        static readonly System.Text.RegularExpressions.Regex FeatureRx =
            new System.Text.RegularExpressions.Regex("^[a-z][a-z0-9_-]{0,39}$");

        /// <summary>Which UI feature a notification opens: "...#chat" -> claude (the chat lives in the Claude
        /// section), "...#files" -> files, "#/apps?x=1" -> apps; anything else -> home.</summary>
        public static string SectionFromUrl(string url)
        {
            if (string.IsNullOrEmpty(url)) return "home";
            int i = url.IndexOf('#');
            string frag = i >= 0 ? url.Substring(i + 1).ToLowerInvariant().TrimStart('/') : "";
            int cut = frag.IndexOfAny(new char[] { '/', '?', '&' });
            if (cut >= 0) frag = frag.Substring(0, cut);
            if (frag == "chat") return "claude";
            return FeatureRx.IsMatch(frag) ? frag : "home";
        }

        public void Dispose()
        {
            _ni.Visible = false;     // never leave a ghost icon behind
            _ni.Dispose();
            _menu.Dispose();
        }
    }

    public sealed class DarkMenuColors : ProfessionalColorTable
    {
        public static readonly Color Back = Color.FromArgb(0x1F, 0x24, 0x2C);
        public static readonly Color Hover = Color.FromArgb(0x2D, 0x33, 0x3D);
        public static readonly Color Line = Color.FromArgb(0x30, 0x36, 0x3D);
        public static readonly Color Text = Color.FromArgb(0xE6, 0xED, 0xF3);
        public static readonly Color Muted = Color.FromArgb(0x91, 0x98, 0xA1);
        public override Color ToolStripDropDownBackground { get { return Back; } }
        public override Color MenuBorder { get { return Line; } }
        public override Color MenuItemBorder { get { return Hover; } }
        public override Color MenuItemSelected { get { return Hover; } }
        public override Color MenuItemSelectedGradientBegin { get { return Hover; } }
        public override Color MenuItemSelectedGradientEnd { get { return Hover; } }
        public override Color ImageMarginGradientBegin { get { return Back; } }
        public override Color ImageMarginGradientMiddle { get { return Back; } }
        public override Color ImageMarginGradientEnd { get { return Back; } }
        public override Color SeparatorDark { get { return Line; } }
        public override Color SeparatorLight { get { return Back; } }
    }
}
