// Home Cloud desktop app - the main window: the hub UI in one WebView2, every opened server app in its own
// WebView2 (an in-app tab, kept alive while hidden), the offline page, the agent bridge, the tray and updates.
// v2 H14.2-H14.6, H15.3 (window hidden/shown signal), H15.5/H15.6 (host commands). Protocol: docs\INTERFACES-v2-U14.md.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Text.RegularExpressions;
using System.Threading.Tasks;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

namespace HomeCloud
{
    public sealed class AppTab
    {
        public string Id, Url, Title, Origin, Opener;
        public WebView2 View;
        public int NavStarts, NavCompletes;
        public bool Loading = true;
        public bool Ready;
        public DateTime Created = DateTime.UtcNow;
    }

    public sealed class MainForm : Form
    {
        public static readonly Color Dark = Color.FromArgb(0x0D, 0x11, 0x17);
        public const int ProtocolVersion = 1;
        static readonly Regex IdRx = new Regex("^[A-Za-z0-9._:-]{1,80}$");

        internal readonly Options Opts;
        internal readonly AppPaths Paths;
        internal readonly bool SelfTestMode;
        internal CoreWebView2Environment Env;
        internal WebView2 MainView, OfflineView;
        internal readonly Dictionary<string, AppTab> Tabs = new Dictionary<string, AppTab>();
        internal readonly Dictionary<string, AppWindow> Windows = new Dictionary<string, AppWindow>();
        internal string ShownTab;
        internal RectangleF? CssRect;
        internal double CssDpr;
        internal bool WebReady, PageHello, OfflinePageHello, OfflineShown, Revealed, MainNavOk, MainNavigating, Online;
        internal bool QuitForUpdateHandled, Quitting;
        internal int DarkTitleAttr, ProbeFails, NewTabCounter;
        internal string LastProbeError = "", BrowserVersion = "", WebError;
        internal readonly HubClient Hub;
        internal readonly AgentBridge Bridge;
        internal readonly ControlWatcher Updates;
        internal TrayController Tray;
        internal Func<string, string> SaveDialogOverride;            // selftest: no dialog
        internal Func<string[]> PickFilesOverride;                   // selftest: no dialog
        internal bool SuppressExitForSelfTest;
        internal readonly List<string> ReceivedArgs = new List<string>();
        internal Dictionary<string, object> ServerTray;              // last /api/app/tray answer (server mode)
        internal Dictionary<string, object> HostInfo;                // /api/app/host-info (server mode)

        readonly Timer _timer = new Timer();
        readonly string _placementFile;
        readonly double _started = AgentBridge.UnixNow();
        bool _webInitStarted, _probing, _trayFetching, _lastVisible, _uiFallbackDone, _placementApplied;
        bool _maximizeOnShow;
        DateTime _nextProbe = DateTime.MinValue, _revealDeadline = DateTime.MaxValue, _nextBridge = DateTime.MinValue,
                 _nextServerTray = DateTime.MinValue, _nextControl = DateTime.MinValue, _nextPresence = DateTime.MinValue;
        string _mainTarget, _pendingNavSection, _pendingNavView;
        Rectangle _normalBounds;
        Label _fatal;

        public MainForm(Options o, AppPaths p, bool selfTest)
        {
            Opts = o;
            Paths = p;
            SelfTestMode = selfTest;
            Text = "Home Cloud";
            BackColor = Dark;
            ForeColor = Color.FromArgb(0xE6, 0xED, 0xF3);
            StartPosition = FormStartPosition.Manual;
            AutoScaleMode = AutoScaleMode.None;
            try { Icon = Program.AppIcon(); } catch (Exception) { }
            _placementFile = Path.Combine(p.Data, "window.json");
            Hub = new HubClient(p.HubBase, p.Mode == "pc");
            if (p.AgentHome != null) Bridge = new AgentBridge(p.AgentStatusFile, p.AgentCmdDir);
            Updates = new ControlWatcher(p.Control);
            ApplyPlacement();
            _timer.Interval = 500;
            _timer.Tick += delegate { Tick(); };
        }

        // ------------------------------------------------------------------ window, placement, visibility

        protected override void OnHandleCreated(EventArgs e)
        {
            base.OnHandleCreated(e);
            DarkTitleAttr = Native.SetDarkTitleBar(Handle, true);
            float scale = DeviceDpi / 96f;
            MinimumSize = new Size((int)(1000 * scale), (int)(650 * scale));
        }

        void ApplyPlacement()
        {
            Rectangle[] areas = Screen.AllScreens.Select(s => s.WorkingArea).ToArray();
            Placement pl = Placement.Load(_placementFile);
            Rectangle r;
            if (pl != null) { r = pl.Bounds; _maximizeOnShow = pl.Maximized; }
            else
            {
                Rectangle wa = Screen.PrimaryScreen.WorkingArea;
                int w = Math.Min(1280, wa.Width), h = Math.Min(820, wa.Height);
                r = new Rectangle(wa.X + (wa.Width - w) / 2, wa.Y + (wa.Height - h) / 2, w, h);
            }
            r = Placement.Clamp(r, areas, new Size(1000, 650));
            Bounds = r;
            _normalBounds = r;
        }

        void SavePlacement()
        {
            if (SelfTestMode) return;
            Placement pl = new Placement();
            pl.Bounds = WindowState == FormWindowState.Normal ? Bounds : (_normalBounds.Width > 0 ? _normalBounds : RestoreBounds);
            pl.Maximized = WindowState == FormWindowState.Maximized;
            pl.Save(_placementFile);
        }

        protected override void OnResizeEnd(EventArgs e) { base.OnResizeEnd(e); if (WindowState == FormWindowState.Normal) _normalBounds = Bounds; }

        protected override void OnResize(EventArgs e)
        {
            base.OnResize(e);
            if (WindowState == FormWindowState.Normal && Visible) _normalBounds = Bounds;
            ApplyContentRect();
            UpdateVisibility("resize");
        }

        protected override void OnVisibleChanged(EventArgs e)
        {
            base.OnVisibleChanged(e);
            UpdateVisibility(Visible ? "shown" : "hidden");
        }

        internal bool IsShownNow { get { return Visible && WindowState != FormWindowState.Minimized; } }

        void UpdateVisibility(string reason)
        {
            bool v = IsShownNow;
            if (v == _lastVisible) return;
            _lastVisible = v;
            Post(Json.Obj("event", "visibility", "hidden", !v, "visible", v, "reason", reason));
            Presence.Write(Paths.PresenceFile, v, Paths.Mode, _started);
            SetMemoryTarget(v);
            if (!v) CheckControl();
        }

        void SetMemoryTarget(bool visible)
        {
            CoreWebView2MemoryUsageTargetLevel lvl = visible ? CoreWebView2MemoryUsageTargetLevel.Normal : CoreWebView2MemoryUsageTargetLevel.Low;
            try
            {
                if (MainView != null && MainView.CoreWebView2 != null) MainView.CoreWebView2.MemoryUsageTargetLevel = lvl;
                if (OfflineView != null && OfflineView.CoreWebView2 != null) OfflineView.CoreWebView2.MemoryUsageTargetLevel = lvl;
            }
            catch (Exception) { }
        }

        public void ShowFromTray()
        {
            if (!Visible)
            {
                Show();
                if (!_placementApplied) { _placementApplied = true; if (_maximizeOnShow) WindowState = FormWindowState.Maximized; }
            }
            if (WindowState == FormWindowState.Minimized) WindowState = FormWindowState.Normal;
            Activate();
            Native.SetForegroundWindow(Handle);
            EnsureWeb();
        }

        public void HideToTray()
        {
            if (!Visible) return;
            SavePlacement();
            Hide();
        }

        protected override void OnFormClosing(FormClosingEventArgs e)
        {
            if (!Quitting && e.CloseReason == CloseReason.UserClosing && Tray != null)
            {
                e.Cancel = true;
                HideToTray();
                return;
            }
            Quitting = true;
            Cleanup();
            base.OnFormClosing(e);
        }

        protected override void WndProc(ref Message m)
        {
            const int WM_QUERYENDSESSION = 0x11;
            if (m.Msg == WM_QUERYENDSESSION) Quitting = true;         // Windows shuts down: really close
            base.WndProc(ref m);
        }

        public event EventHandler QuitRequested;

        public void Quit()
        {
            Quitting = true;
            Cleanup();
            if (!IsDisposed) Close();
        }

        bool _cleanedUp;

        void Cleanup()
        {
            if (_cleanedUp) return;
            _cleanedUp = true;
            _timer.Stop();
            try { SavePlacement(); } catch (Exception) { }
            foreach (AppWindow w in Windows.Values.ToList()) { try { w.CloseForQuit(); } catch (Exception) { } }
            if (Tray != null) { Tray.Dispose(); Tray = null; }
            Presence.Remove(Paths.PresenceFile);
            Log.Write("quit");
            EventHandler h = QuitRequested;
            if (h != null) h(this, EventArgs.Empty);
        }

        // ------------------------------------------------------------------ start

        /// <summary>Creates the handle, tray, timers. The WebViews are created when the window is first shown.</summary>
        public void Start(bool withTray)
        {
            CreateHandle();
            if (withTray)
            {
                Tray = new TrayController(Path.Combine(Paths.Data, "shown.json"), Paths.Mode == "pc");
                Tray.OpenClicked += delegate { ShowFromTray(); };
                Tray.ProgressClicked += delegate { ShowFromTray(); NavigateSection("files", "progress"); };
                Tray.QuitClicked += delegate { Quit(); };
                Tray.PauseClicked += delegate(bool pause) { TrayPause(pause); };
                Tray.NotificationClicked += delegate(string url) { ShowFromTray(); NavigateSection(TrayController.SectionFromUrl(url), null); };
            }
            Presence.Write(Paths.PresenceFile, false, Paths.Mode, _started);
            _timer.Start();
            Tick();
        }

        void TrayPause(bool pause)
        {
            string err;
            if (Bridge == null) return;
            if (Bridge.Send(pause ? "pause" : "resume", null, "tray-" + (pause ? "pause" : "resume"), 60, out err) == null && Tray != null)
                Tray.ShowBalloon("Home Cloud", err, "");
        }

        // ------------------------------------------------------------------ WebView2

        internal CoreWebView2ControllerOptions ControllerOptions()
        {
            CoreWebView2ControllerOptions co = Env.CreateCoreWebView2ControllerOptions();
            co.DefaultBackgroundColor = Dark;
            return co;
        }

        WebView2 NewView()
        {
            WebView2 v = new WebView2();
            v.BackColor = Dark;
            v.DefaultBackgroundColor = Dark;
            return v;
        }

        public async void EnsureWeb()
        {
            if (_webInitStarted) return;
            _webInitStarted = true;
            try
            {
                // no white flash: WebView2 paints this colour before the first page (and before a controller exists)
                Environment.SetEnvironmentVariable("WEBVIEW2_DEFAULT_BACKGROUND_COLOR", "FF0D1117");
                BrowserVersion = CoreWebView2Environment.GetAvailableBrowserVersionString(null) ?? "";
                CoreWebView2EnvironmentOptions eo = new CoreWebView2EnvironmentOptions();
                string udf = Path.Combine(Paths.Data, "WebView2");
                Directory.CreateDirectory(udf);
                Env = await CoreWebView2Environment.CreateAsync(null, udf, eo);
                SuspendLayout();
                MainView = NewView();
                MainView.Dock = DockStyle.Fill;
                OfflineView = NewView();
                OfflineView.Dock = DockStyle.Fill;
                Controls.Add(MainView);
                Controls.Add(OfflineView);
                OfflineView.BringToFront();
                OfflineShown = true;
                ResumeLayout();
                await OfflineView.EnsureCoreWebView2Async(Env, ControllerOptions());
                ConfigureCore(OfflineView.CoreWebView2, true);
                OfflineView.CoreWebView2.WebMessageReceived += OnOfflineMessage;
                OfflineView.CoreWebView2.NavigationStarting += delegate(object s, CoreWebView2NavigationStartingEventArgs e)
                {
                    if (!(e.Uri.StartsWith("about:") || e.Uri.StartsWith("data:"))) e.Cancel = true;
                };
                OfflineView.CoreWebView2.NewWindowRequested += delegate(object s, CoreWebView2NewWindowRequestedEventArgs e) { e.Handled = true; };
                OfflineView.CoreWebView2.NavigateToString(Program.OfflineHtml());
                await MainView.EnsureCoreWebView2Async(Env, ControllerOptions());
                CoreWebView2 core = MainView.CoreWebView2;
                ConfigureCore(core, true);
                try { core.Profile.PreferredColorScheme = CoreWebView2PreferredColorScheme.Dark; } catch (Exception) { }
                core.NavigationStarting += OnMainNavigationStarting;
                core.NavigationCompleted += OnMainNavigationCompleted;
                core.WebMessageReceived += OnMainMessage;
                core.NewWindowRequested += delegate(object s, CoreWebView2NewWindowRequestedEventArgs e) { OnNewWindow(e, "main"); };
                core.DownloadStarting += OnDownloadStarting;
                core.ProcessFailed += OnMainProcessFailed;
                WebReady = true;
                SetMemoryTarget(IsShownNow);
                Log.Write("web ready (WebView2 {0}), hub {1}", BrowserVersion, Paths.HubBase);
                ProbeNow();
            }
            catch (WebView2RuntimeNotFoundException)
            {
                ShowFatal("Home Cloud needs the Microsoft Edge WebView2 Runtime, which is part of Windows 11. It is missing on " +
                    "this computer. Install \"Microsoft Edge WebView2 Runtime\" (Evergreen) from Microsoft, then start Home Cloud again.");
            }
            catch (Exception ex)
            {
                Log.Write("web start failed: {0}", ex);
                ShowFatal("Home Cloud could not start its window content: " + ex.Message);
            }
        }

        void ConfigureCore(CoreWebView2 core, bool appUi)
        {
            CoreWebView2Settings s = core.Settings;
            s.AreDevToolsEnabled = Opts.DevTools;
            s.IsStatusBarEnabled = false;
            s.IsPasswordAutosaveEnabled = false;
            s.IsGeneralAutofillEnabled = false;
            if (appUi)
            {
                s.AreBrowserAcceleratorKeysEnabled = Opts.DevTools;   // no F5 / Ctrl+R reload of the app's own UI
                s.IsSwipeNavigationEnabled = false;
                s.AreDefaultContextMenusEnabled = true;
            }
        }

        void ShowFatal(string text)
        {
            WebError = text;
            Log.Write("fatal: {0}", text);
            if (_fatal == null)
            {
                _fatal = new Label();
                _fatal.Dock = DockStyle.Fill;
                _fatal.TextAlign = ContentAlignment.MiddleCenter;
                _fatal.ForeColor = ForeColor;
                _fatal.BackColor = Dark;
                _fatal.Font = new Font("Segoe UI", 12f);
                _fatal.Padding = new Padding(60);
                Controls.Add(_fatal);
                _fatal.BringToFront();
            }
            _fatal.Text = text;
        }

        // ------------------------------------------------------------------ hub reachability and the silent switch

        public void ProbeNow() { _nextProbe = DateTime.MinValue; }

        async void Probe()
        {
            if (_probing || !WebReady) return;
            _probing = true;
            HubProbe r;
            try { r = await Hub.Ping(); }
            finally { _probing = false; }
            if (Quitting) return;
            if (r.Ok)
            {
                ProbeFails = 0;
                LastProbeError = "";
                Online = true;
                if (!MainNavOk && !MainNavigating) NavigateMain();
                else if (OfflineShown && MainNavOk && PageHello) Reveal();
                _nextProbe = DateTime.UtcNow.AddSeconds(10);
            }
            else
            {
                ProbeFails++;
                LastProbeError = r.Error;
                if (!Revealed || ProbeFails >= 3)
                {
                    if (Online || !OfflineShown) Log.Write("hub not reachable: {0}", r.Error);
                    Online = false;
                    ShowOffline();
                }
                int wait = Revealed && ProbeFails < 3 ? 3 : Math.Min(15, 2 + ProbeFails * 2);
                _nextProbe = DateTime.UtcNow.AddSeconds(wait);
                PostOfflineState(wait);
            }
        }

        void NavigateMain()
        {
            if (MainView == null || MainView.CoreWebView2 == null) return;
            MainNavigating = true;
            PageHello = false;
            _mainTarget = Paths.UiUrl;
            MainView.CoreWebView2.Navigate(_mainTarget);
        }

        void ShowOffline()
        {
            if (OfflineView == null) return;
            if (!OfflineShown || !OfflineView.Visible)
            {
                OfflineView.Visible = true;
                OfflineView.BringToFront();
                OfflineShown = true;
                Post(Json.Obj("event", "hub", "online", false, "reason", LastProbeError));
            }
        }

        /// <summary>Silent switch: the live UI was loading (visible) under the offline page; hide the offline page.</summary>
        internal void Reveal()
        {
            if (MainView == null) return;
            MainView.Visible = true;
            _revealDeadline = DateTime.MaxValue;
            if (OfflineShown)
            {
                OfflineView.Visible = false;
                OfflineShown = false;
                Post(Json.Obj("event", "hub", "online", true));
            }
            if (!Revealed) Log.Write("live UI shown");
            Revealed = true;
            if (_pendingNavSection != null) { NavigateSection(_pendingNavSection, _pendingNavView); }
        }

        void PostOfflineState(int nextS)
        {
            PostTo(OfflineView, Json.Obj("event", "offline", "reason", LastProbeError, "next_retry_s", nextS,
                "server", Paths.ServerName, "mode", Paths.Mode, "local_folder", Paths.LocalFolder != null && Directory.Exists(Paths.LocalFolder)));
        }

        readonly HashSet<ulong> _cancelledNavs = new HashSet<ulong>();

        void OnMainNavigationStarting(object sender, CoreWebView2NavigationStartingEventArgs e)
        {
            string uri = e.Uri ?? "";
            if (AppPaths.SameOrigin(uri, Paths.HubUri) || uri.StartsWith("about:")) return;
            e.Cancel = true;                                  // the app's own UI never leaves the hub
            _cancelledNavs.Add(e.NavigationId);               // its "completed (cancelled)" event is not a hub failure
            if (_cancelledNavs.Count > 200) _cancelledNavs.Clear();
            if (AppPaths.IsWebUrl(uri)) OpenTabFromHost(uri, "external", "main");
            else HandleScheme(uri);
        }

        void OnMainNavigationCompleted(object sender, CoreWebView2NavigationCompletedEventArgs e)
        {
            if (_cancelledNavs.Remove(e.NavigationId)) return;
            if (!e.IsSuccess && e.WebErrorStatus == CoreWebView2WebErrorStatus.OperationCanceled && MainNavOk && !MainNavigating)
                return;                                       // a link the page itself stopped; the UI is still there
            MainNavigating = false;
            int status = 0;
            try { status = e.HttpStatusCode; } catch (Exception) { }
            string src = MainView.CoreWebView2.Source ?? "";
            if (e.IsSuccess && status == 404 && !_uiFallbackDone && _mainTarget == Paths.UiUrl)
            {
                _uiFallbackDone = true;                       // a hub without /app/ yet: its dashboard at / is the same UI
                _mainTarget = Paths.HubBase;
                MainNavigating = true;
                MainView.CoreWebView2.Navigate(_mainTarget);
                return;
            }
            if (e.IsSuccess && status >= 400)
            {
                MainNavOk = false;                            // an error page from the hub is never shown as "the app"
                LastProbeError = "the Home Cloud page answered HTTP " + status;
                ShowOffline();
                PostOfflineState(5);
                _nextProbe = DateTime.UtcNow.AddSeconds(5);
                return;
            }
            if (e.IsSuccess && AppPaths.SameOrigin(src, Paths.HubUri))
            {
                MainNavOk = true;
                if (!Revealed || OfflineShown) _revealDeadline = DateTime.UtcNow.AddMilliseconds(1500);
            }
            else if (!e.IsSuccess)
            {
                MainNavOk = false;
                LastProbeError = "the page could not be loaded (" + e.WebErrorStatus + ")";
                ShowOffline();
                _nextProbe = DateTime.UtcNow.AddSeconds(3);
            }
        }

        void OnMainProcessFailed(object sender, CoreWebView2ProcessFailedEventArgs e)
        {
            Log.Write("main view process failed: {0} {1}", e.ProcessFailedKind, e.Reason);
            if (e.ProcessFailedKind == CoreWebView2ProcessFailedKind.RenderProcessExited ||
                e.ProcessFailedKind == CoreWebView2ProcessFailedKind.RenderProcessUnresponsive)
            {
                MainNavOk = false;
                PageHello = false;
                ShowOffline();
                ProbeNow();
            }
        }

        // ------------------------------------------------------------------ messages

        internal void Post(Dictionary<string, object> msg) { PostTo(MainView, msg); }

        internal static void PostTo(WebView2 v, Dictionary<string, object> msg)
        {
            try
            {
                if (v != null && v.CoreWebView2 != null) v.CoreWebView2.PostWebMessageAsJson(Json.Write(msg));
            }
            catch (Exception) { }
        }

        void OnOfflineMessage(object sender, CoreWebView2WebMessageReceivedEventArgs e)
        {
            Dictionary<string, object> m = ParseMessage(e);
            switch (Json.Str(m, "cmd"))
            {
                case "hello":
                    OfflinePageHello = true;
                    PostOfflineState(Math.Max(0, (int)(_nextProbe - DateTime.UtcNow).TotalSeconds));
                    if (Bridge != null) PostTo(OfflineView, AgentStatusEvent());
                    break;
                case "retry": ProbeNow(); break;
                case "openLocalFolder":
                    if (Paths.LocalFolder != null && Directory.Exists(Paths.LocalFolder)) OpenInExplorer(Paths.LocalFolder, false);
                    break;
            }
        }

        /// <summary>The request id of a page command: "reqId" (preferred) or "req".</summary>
        internal static string ReqId(Dictionary<string, object> m)
        {
            string r = Json.Str(m, "reqId");
            if (string.IsNullOrEmpty(r)) r = Json.Str(m, "req");
            if (r != null && r.Length > 100) r = r.Substring(0, 100);
            return r;
        }

        static Dictionary<string, object> ParseMessage(CoreWebView2WebMessageReceivedEventArgs e)
        {
            Dictionary<string, object> m = null;
            try { m = Json.ParseObject(e.WebMessageAsJson); } catch (Exception) { }
            if (m == null)
            {
                try { m = Json.ParseObject(e.TryGetWebMessageAsString()); } catch (Exception) { }
            }
            return m;
        }

        void OnMainMessage(object sender, CoreWebView2WebMessageReceivedEventArgs e)
        {
            if (!AppPaths.SameOrigin(e.Source, Paths.HubUri)) { Log.Write("message from {0} ignored", e.Source); return; }
            Dictionary<string, object> m = ParseMessage(e);
            if (m == null) return;
            try { HandlePageMessage(m, e); }
            catch (Exception ex)
            {
                Log.Write("command {0} failed: {1}", Json.Str(m, "cmd"), ex);
                string req = ReqId(m);
                if (req != null) Result(req, false, null, "The Home Cloud app could not do that: " + ex.Message);
                else Post(Json.Obj("event", "error", "cmd", Json.Str(m, "cmd"), "error", ex.Message));
            }
        }

        internal void HandlePageMessage(Dictionary<string, object> m, CoreWebView2WebMessageReceivedEventArgs e)
        {
            string cmd = Json.Str(m, "cmd") ?? "";
            string req = ReqId(m);
            switch (cmd)
            {
                case "hello":
                case "ready":
                    PageHello = true;
                    PostHello();
                    Post(AppsEvent());
                    if (Bridge != null) Post(AgentStatusEvent());
                    if (Online && MainNavOk) Reveal();
                    break;
                case "getState": PostHello(); Post(AppsEvent()); break;
                case "ping":
                    Post(Json.Obj("event", "pong", "n", Json.Get(m, "n"), "reqId", req, "req", req, "at", Math.Round(AgentBridge.UnixNow(), 3)));
                    break;
                case "openApp":
                    if (Json.Bool(m, "newWindow")) PopOutApp(m);
                    else OpenApp(m);
                    break;
                case "showApp": ShowApp(Json.Str(m, "id")); break;
                case "closeApp": CloseApp(Json.Str(m, "id"), "page"); break;
                case "contentRect": SetContentRect(m); break;
                case "popOutApp": PopOutApp(m); break;
                case "navApp": NavApp(Json.Str(m, "id"), Json.Str(m, "action")); break;
                case "listApps": Post(AppsEvent()); break;
                case "openExternal": OpenExternal(m); break;
                case "openFile": OpenFile(m); break;
                case "revealFile": RevealFile(m); break;
                case "openFolder": OpenFolder(m); break;
                case "agent": AgentCommand(m); break;
                case "agentStatus": Post(AgentStatusEvent()); break;
                case "upload":
                case "uploadFiles": UploadFiles(m, e); break;
                case "pickFiles": PickFiles(m); break;
                case "notify":
                    if (Tray != null)
                    {
                        string feature = Json.Str(m, "feature") ?? Json.Str(m, "section") ?? "home";
                        Tray.ShowBalloon(Json.Str(m, "title"), Json.Str(m, "text"), "#" + feature);
                    }
                    break;
                case "attention": if (!ContainsFocus) Native.Flash(Handle); break;
                case "show": ShowFromTray(); break;
                case "hide": HideToTray(); break;
                default:
                    if (req != null) Result(req, false, null, "unknown command: " + cmd);
                    else Post(Json.Obj("event", "error", "cmd", cmd, "error", "unknown command"));
                    break;
            }
        }

        /// <summary>What the page may ask this host ("caps" of the hello event).</summary>
        internal static readonly string[] PcCaps = { "openApp", "showApp", "closeApp", "contentRect", "popOutApp", "newWindow",
            "navApp", "listApps", "openExternal", "openFile", "obsidian", "revealFile", "openFolder", "agent", "agentStatus",
            "upload", "pickFiles", "notify", "attention", "show", "hide", "getState", "ping", "visibility", "downloads" };
        internal static readonly string[] ServerCaps = { "openApp", "showApp", "closeApp", "contentRect", "popOutApp", "newWindow",
            "navApp", "listApps", "openExternal", "openFile", "obsidian", "revealFile", "openFolder", "notify", "attention",
            "show", "hide", "getState", "ping", "visibility", "downloads" };

        internal void PostHello()
        {
            Dictionary<string, object> apps = AppsEvent();
            Dictionary<string, object> d = Json.Obj("event", "hello", "protocol", ProtocolVersion, "app", "Home Cloud",
                "app_version", Program.Version, "mode", Paths.Mode,
                "device", Json.Obj("id", Paths.DeviceId, "name", Paths.DeviceName, "is_server", Paths.Mode == "server",
                    "computer", Paths.ComputerName),
                "hidden", !IsShownNow, "visible", IsShownNow, "hub", Paths.HubBase, "server", Paths.ServerName,
                "agent", Bridge != null, "agent_fresh", Bridge != null && Bridge.Fresh, "webview2", BrowserVersion,
                "caps", Paths.Mode == "pc" ? PcCaps : ServerCaps,
                "update_pending", Updates.Pending() != null,
                "tabs", apps["tabs"], "windows", apps["windows"], "shown", ShownTab);
            Post(d);
            if (_pendingNavSection != null && Revealed) NavigateSection(_pendingNavSection, _pendingNavView);
        }

        internal Dictionary<string, object> AppsEvent()
        {
            List<object> tabs = new List<object>();
            foreach (AppTab t in Tabs.Values)
                tabs.Add(Json.Obj("id", t.Id, "url", t.Url, "title", t.Title, "active", t.Id == ShownTab,
                    "visible", t.View != null && t.View.Visible, "loading", t.Loading, "origin", t.Origin, "opener", t.Opener));
            return Json.Obj("event", "apps", "tabs", tabs.ToArray(), "windows", Windows.Keys.ToArray(), "shown", ShownTab);
        }

        /// <summary>Tells the page to show a feature ({event:"navigate", feature, params}); waits for the page.</summary>
        internal void NavigateSection(string section, string view)
        {
            if (!PageHello || !Revealed) { _pendingNavSection = section; _pendingNavView = view; return; }
            _pendingNavSection = null; _pendingNavView = null;
            if (ShownTab != null) ShowApp(null);          // the owner asked for a Home Cloud page: no app tab over it
            Dictionary<string, object> d = Json.Obj("event", "navigate", "feature", section, "section", section,
                "params", view == null ? null : Json.Obj("view", view));
            if (view != null) d["view"] = view;
            Post(d);
        }

        internal void Result(string req, bool ok, object data, string error)
        {
            Post(Json.Obj("event", "result", "reqId", req, "req", req, "ok", ok, "data", data, "error", error));
        }

        // ------------------------------------------------------------------ app tabs

        internal async void OpenApp(Dictionary<string, object> m)
        {
            string id = Json.Str(m, "id"), url = Json.Str(m, "url"), title = Json.Str(m, "title");
            bool show = Json.Bool(m, "show", true);
            if (id == null || !IdRx.IsMatch(id)) { Post(Json.Obj("event", "error", "cmd", "openApp", "id", id, "error", "bad app id")); return; }
            if (!AppPaths.IsWebUrl(url)) { Post(Json.Obj("event", "error", "cmd", "openApp", "id", id, "error", "bad url")); return; }
            Dictionary<string, object> rect = Json.Dict(m, "rect");
            if (rect != null) SetContentRect(rect);
            AppWindow w;
            if (Windows.TryGetValue(id, out w))
            {
                w.Activate();
                Post(Json.Obj("event", "appOpened", "id", id, "url", url, "title", title, "existed", true, "window", true));
                return;
            }
            AppTab tab;
            if (Tabs.TryGetValue(id, out tab))
            {
                if (Json.Bool(m, "reload") && tab.View.CoreWebView2 != null) tab.View.CoreWebView2.Navigate(url);
                Post(Json.Obj("event", "appOpened", "id", id, "url", tab.Url, "title", tab.Title, "existed", true));
                if (show) ShowApp(id);
                return;
            }
            await CreateTab(id, url, title, "page", null, null, show);
        }

        internal async Task<AppTab> CreateTab(string id, string url, string title, string origin, string opener,
            CoreWebView2NewWindowRequestedEventArgs nw, bool show)
        {
            if (Env == null) return null;
            AppTab tab = new AppTab();
            tab.Id = id; tab.Url = url; tab.Title = string.IsNullOrEmpty(title) ? url : title; tab.Origin = origin; tab.Opener = opener;
            WebView2 v = NewView();
            v.Visible = false;
            tab.View = v;
            Tabs[id] = tab;
            Controls.Add(v);
            v.BringToFront();
            if (OfflineShown && OfflineView != null) OfflineView.BringToFront();
            v.Bounds = DeviceContentRect();
            Post(Json.Obj("event", "appOpened", "id", id, "url", url, "title", tab.Title, "existed", false, "origin", origin, "opener", opener));
            AppsChanged();
            await v.EnsureCoreWebView2Async(Env, ControllerOptions());
            if (!Tabs.ContainsKey(id) || Tabs[id] != tab) return null;          // closed while starting
            CoreWebView2 core = v.CoreWebView2;
            ConfigureCore(core, false);
            core.NavigationStarting += delegate(object s, CoreWebView2NavigationStartingEventArgs e)
            {
                string u = e.Uri ?? "";
                if (!AppPaths.IsWebUrl(u) && !u.StartsWith("about:") && !u.StartsWith("data:") && !u.StartsWith("blob:"))
                {
                    e.Cancel = true;
                    HandleScheme(u);
                    return;
                }
                tab.NavStarts++;
                tab.Loading = true;
                Post(Json.Obj("event", "appLoading", "id", tab.Id, "url", u));
                AppsChanged();
            };
            core.NavigationCompleted += delegate(object s, CoreWebView2NavigationCompletedEventArgs e)
            {
                tab.NavCompletes++;
                tab.Loading = false;
                tab.Ready = true;
                tab.Url = core.Source;
                int st = 0;
                try { st = e.HttpStatusCode; } catch (Exception) { }
                Post(Json.Obj("event", "appNavigated", "id", tab.Id, "url", tab.Url, "ok", e.IsSuccess, "status", st));
                AppsChanged();
            };
            core.SourceChanged += delegate { if (tab.Url != core.Source) { tab.Url = core.Source; Post(Json.Obj("event", "appUrl", "id", tab.Id, "url", tab.Url)); } };
            core.DocumentTitleChanged += delegate
            {
                string t = core.DocumentTitle;
                if (string.IsNullOrEmpty(t) || t == tab.Title) return;
                tab.Title = t;
                Post(Json.Obj("event", "appTitle", "id", tab.Id, "title", tab.Title));
                AppsChanged();
            };
            core.NewWindowRequested += delegate(object s, CoreWebView2NewWindowRequestedEventArgs e) { OnNewWindow(e, tab.Id); };
            core.WindowCloseRequested += delegate { CloseApp(tab.Id, "window.close"); };
            core.DownloadStarting += OnDownloadStarting;
            core.ProcessFailed += delegate(object s, CoreWebView2ProcessFailedEventArgs e)
            {
                if (e.ProcessFailedKind == CoreWebView2ProcessFailedKind.RenderProcessExited ||
                    e.ProcessFailedKind == CoreWebView2ProcessFailedKind.RenderProcessUnresponsive)
                {
                    Log.Write("app tab {0} crashed ({1}); reloading it", tab.Id, e.Reason);
                    Post(Json.Obj("event", "appCrashed", "id", tab.Id));
                    try { core.Reload(); } catch (Exception) { }
                }
            };
            if (nw != null) nw.NewWindow = core;
            else core.Navigate(url);
            if (show) ShowApp(id);
            return tab;
        }

        async void OnNewWindow(CoreWebView2NewWindowRequestedEventArgs e, string opener)
        {
            string uri = e.Uri ?? "";
            if (!AppPaths.IsWebUrl(uri))
            {
                e.Handled = true;
                if (!uri.StartsWith("about:")) HandleScheme(uri);
                return;
            }
            CoreWebView2Deferral deferral = e.GetDeferral();
            try
            {
                NewTabCounter++;
                string id = "web-" + NewTabCounter.ToString(CultureInfo.InvariantCulture);
                AppTab t = await CreateTab(id, uri, uri, "newWindow", opener, e, true);
                if (t == null) e.Handled = true;
            }
            catch (Exception ex)
            {
                Log.Write("new window failed: {0}", ex.Message);
                e.Handled = true;
            }
            finally { deferral.Complete(); }
        }

        internal async void OpenTabFromHost(string url, string origin, string opener)
        {
            NewTabCounter++;
            await CreateTab("web-" + NewTabCounter.ToString(CultureInfo.InvariantCulture), url, url, origin, opener, null, true);
        }

        /// <summary>{cmd:"openExternal", url, title}: another web site, in an in-app tab (never a browser window).</summary>
        void OpenExternal(Dictionary<string, object> m)
        {
            string url = Json.Str(m, "url"), req = ReqId(m);
            if (!AppPaths.IsWebUrl(url))
            {
                if (req != null) Result(req, false, null, "not a web address");
                return;
            }
            OpenTabFromHost(url, "external", "page");
            if (req != null) Result(req, true, null, null);
        }

        /// <summary>Tells the page the current list of in-app tabs ({event:"apps"}), at most once per message loop turn.</summary>
        internal void AppsChanged()
        {
            if (_appsPostQueued || !IsHandleCreated) return;
            _appsPostQueued = true;
            BeginInvoke((Action)delegate
            {
                _appsPostQueued = false;
                Post(AppsEvent());
            });
        }

        bool _appsPostQueued;
        bool _agentFreshPosted;

        internal void ShowApp(string id)
        {
            if (!string.IsNullOrEmpty(id) && !Tabs.ContainsKey(id))
            {
                Post(Json.Obj("event", "error", "cmd", "showApp", "id", id, "error", "no such app tab"));
                return;
            }
            AppTab shown = null;
            foreach (AppTab t in Tabs.Values)
            {
                bool on = t.Id == id;
                if (on) { shown = t; t.View.Bounds = DeviceContentRect(); }
                if (t.View.Visible != on) t.View.Visible = on;
            }
            if (shown != null)
            {
                shown.View.BringToFront();
                if (OfflineShown && OfflineView != null) OfflineView.BringToFront();
                if (ContainsFocus || Form.ActiveForm == this) shown.View.Focus();
            }
            string before = ShownTab;
            ShownTab = shown == null ? null : shown.Id;
            Post(Json.Obj("event", "appShown", "id", ShownTab));
            if (before != ShownTab) AppsChanged();
        }

        internal void CloseApp(string id, string reason)
        {
            AppTab t;
            if (id == null || !Tabs.TryGetValue(id, out t)) return;
            Tabs.Remove(id);
            if (ShownTab == id) ShownTab = null;
            Controls.Remove(t.View);
            try { t.View.Dispose(); } catch (Exception) { }
            Post(Json.Obj("event", "appClosed", "id", id, "reason", reason));
            AppsChanged();
        }

        void NavApp(string id, string action)
        {
            AppTab t;
            if (id == null || !Tabs.TryGetValue(id, out t) || t.View.CoreWebView2 == null) return;
            CoreWebView2 c = t.View.CoreWebView2;
            switch (action)
            {
                case "back": if (c.CanGoBack) c.GoBack(); break;
                case "forward": if (c.CanGoForward) c.GoForward(); break;
                case "reload": c.Reload(); break;
                case "stop": c.Stop(); break;
            }
        }

        void SetContentRect(Dictionary<string, object> m)
        {
            double? x = Json.Num(m, "x"), y = Json.Num(m, "y"), w = Json.Num(m, "w"), h = Json.Num(m, "h");
            if (!x.HasValue || !y.HasValue || !w.HasValue || !h.HasValue) return;
            CssRect = new RectangleF((float)x.Value, (float)y.Value, (float)Math.Max(0, w.Value), (float)Math.Max(0, h.Value));
            double? dpr = Json.Num(m, "dpr");
            CssDpr = dpr.HasValue && dpr.Value > 0.25 && dpr.Value < 8 ? dpr.Value : 0;
            ApplyContentRect();
        }

        /// <summary>The page's content rectangle (CSS px) in this window's client pixels.</summary>
        internal Rectangle DeviceContentRect()
        {
            Rectangle host = MainView != null ? MainView.Bounds : ClientRectangle;
            if (!CssRect.HasValue) return host;
            double scale = CssDpr > 0 ? CssDpr : (DeviceDpi / 96.0) * (MainView != null ? MainView.ZoomFactor : 1.0);
            RectangleF r = CssRect.Value;
            int x = host.X + (int)Math.Round(r.X * scale), y = host.Y + (int)Math.Round(r.Y * scale);
            int w = (int)Math.Round(r.Width * scale), h = (int)Math.Round(r.Height * scale);
            Rectangle d = Rectangle.Intersect(new Rectangle(x, y, w, h), host);
            return d.Width <= 0 || d.Height <= 0 ? new Rectangle(host.X, host.Y, 0, 0) : d;
        }

        void ApplyContentRect()
        {
            if (Tabs.Count == 0) return;
            Rectangle r = DeviceContentRect();
            foreach (AppTab t in Tabs.Values) if (t.View.Bounds != r) t.View.Bounds = r;
        }

        void PopOutApp(Dictionary<string, object> m)
        {
            string id = Json.Str(m, "id"), url = Json.Str(m, "url"), title = Json.Str(m, "title");
            if (id == null || !IdRx.IsMatch(id)) return;
            AppWindow existing;
            if (Windows.TryGetValue(id, out existing)) { existing.Activate(); return; }
            AppTab t;
            if (Tabs.TryGetValue(id, out t))
            {
                if (string.IsNullOrEmpty(url)) url = t.Url;
                if (string.IsNullOrEmpty(title)) title = t.Title;
                CloseApp(id, "poppedOut");
            }
            if (!AppPaths.IsWebUrl(url)) { Post(Json.Obj("event", "error", "cmd", "popOutApp", "id", id, "error", "bad url")); return; }
            AppWindow w = new AppWindow(this, id, url, title);
            Windows[id] = w;
            w.FormClosed += delegate
            {
                Windows.Remove(id);
                Post(Json.Obj("event", "appWindow", "id", id, "open", false));
                AppsChanged();
            };
            w.Show();
            Post(Json.Obj("event", "appWindow", "id", id, "open", true, "url", url, "title", title));
            AppsChanged();
        }

        // ------------------------------------------------------------------ schemes, downloads

        internal static readonly string[] ShellSchemes = { "obsidian", "mailto" };

        internal void HandleScheme(string uri)
        {
            Uri u;
            if (!Uri.TryCreate(uri, UriKind.Absolute, out u)) return;
            if (Array.IndexOf(ShellSchemes, u.Scheme.ToLowerInvariant()) < 0) { Log.Write("link scheme {0} not opened", u.Scheme); return; }
            ShellOpen(uri);
        }

        internal static bool ShellOpen(string target)
        {
            try
            {
                ProcessStartInfo psi = new ProcessStartInfo(target);
                psi.UseShellExecute = true;
                Process.Start(psi);
                return true;
            }
            catch (Exception e) { Log.Write("could not open {0}: {1}", target, e.Message); return false; }
        }

        internal void OnDownloadStarting(object sender, CoreWebView2DownloadStartingEventArgs e)
        {
            CoreWebView2Deferral deferral = e.GetDeferral();
            BeginInvoke((Action)delegate
            {
                try
                {
                    string suggested = e.ResultFilePath;
                    string chosen = SaveDialogOverride != null ? SaveDialogOverride(suggested) : AskSavePath(suggested);
                    if (string.IsNullOrEmpty(chosen)) { e.Cancel = true; return; }
                    e.ResultFilePath = chosen;
                    CoreWebView2DownloadOperation op = e.DownloadOperation;
                    string url = op.Uri;
                    Post(Json.Obj("event", "download", "state", "started", "url", url, "path", chosen));
                    op.StateChanged += delegate
                    {
                        string st = op.State == CoreWebView2DownloadState.Completed ? "completed"
                            : op.State == CoreWebView2DownloadState.Interrupted ? "interrupted" : "in_progress";
                        Post(Json.Obj("event", "download", "state", st, "url", url, "path", op.ResultFilePath));
                    };
                }
                catch (Exception ex) { Log.Write("download: {0}", ex.Message); }
                finally { deferral.Complete(); }
            });
        }

        string AskSavePath(string suggested)
        {
            using (SaveFileDialog d = new SaveFileDialog())
            {
                d.Title = "Save the download";
                d.FileName = Path.GetFileName(suggested ?? "download");
                string ext = Path.GetExtension(d.FileName);
                d.Filter = (string.IsNullOrEmpty(ext) ? "" : ext.TrimStart('.').ToUpperInvariant() + " file|*" + ext + "|") + "All files|*.*";
                d.InitialDirectory = Native.DownloadsFolder();
                d.OverwritePrompt = true;
                d.RestoreDirectory = true;
                IWin32Window owner = Form.ActiveForm ?? (IWin32Window)this;
                return d.ShowDialog(owner) == DialogResult.OK ? d.FileName : null;
            }
        }

        // ------------------------------------------------------------------ files and the agent

        internal Dictionary<string, object> AgentStatusEvent()
        {
            if (Bridge == null) return Json.Obj("event", "agent", "status", null, "fresh", false, "available", false);
            return Json.Obj("event", "agent", "status", Bridge.Status, "fresh", Bridge.Fresh, "available", true);
        }

        static readonly HashSet<string> AgentEnvelope = new HashSet<string> { "cmd", "reqId", "req", "op", "action", "args", "timeout_s" };

        /// <summary>{cmd:"agent", reqId, op|action, args:{...}} or {cmd:"agent", reqId, op, ...args at the top level}.</summary>
        void AgentCommand(Dictionary<string, object> m)
        {
            string req = ReqId(m);
            if (Bridge == null) { Result(req, false, null, "This only works in the Home Cloud app on a PC."); return; }
            string op = Json.Str(m, "op") ?? Json.Str(m, "action");
            Dictionary<string, object> args = Json.Dict(m, "args");
            if (args == null)
            {
                args = new Dictionary<string, object>();
                foreach (KeyValuePair<string, object> kv in m)
                    if (!AgentEnvelope.Contains(kv.Key)) args[kv.Key] = kv.Value;
            }
            SendAgent(req, op, args, (int)Json.Long(m, "timeout_s"));
        }

        void SendAgent(string req, string action, Dictionary<string, object> args, int timeoutS)
        {
            string err;
            string id = Bridge.Send(action, args, req, timeoutS, out err);
            if (id == null) { Result(req, false, null, err); return; }
            Post(Json.Obj("event", "queued", "reqId", req, "req", req, "cmd_id", id, "op", action));
        }

        static readonly string[] BlockedExt = { ".exe", ".com", ".bat", ".cmd", ".ps1", ".psm1", ".psd1", ".vbs", ".vbe", ".js",
            ".jse", ".wsf", ".wsh", ".msi", ".msp", ".scr", ".pif", ".hta", ".cpl", ".lnk", ".reg", ".jar", ".appx",
            ".msix", ".appinstaller", ".application", ".url", ".website", ".scf", ".inf", ".sys", ".dll", ".gadget" };

        /// <summary>True when "Open" must not start this file (programs and scripts: use Show in folder).</summary>
        public static bool IsBlockedForOpen(string path)
        {
            string ext = (Path.GetExtension(path ?? "") ?? "").ToLowerInvariant();
            return Array.IndexOf(BlockedExt, ext) >= 0;
        }

        static readonly Regex Reserved = new Regex(@"^(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?$", RegexOptions.IgnoreCase);

        /// <summary>root + a relative cloud path ("a/b c.txt"), or null when the path is not safe: "..", a drive or
        /// colon, a leading slash, reserved names (CON, NUL, ...), a name ending in a dot or space, or outside root.</summary>
        public static string SafeJoin(string root, string rel)
        {
            if (string.IsNullOrEmpty(root)) return null;
            rel = (rel ?? "").Replace('/', '\\');
            if (rel.IndexOf('\0') >= 0 || rel.IndexOf(':') >= 0 || rel.StartsWith("\\")) return null;
            string[] parts = rel.Split(new char[] { '\\' }, StringSplitOptions.RemoveEmptyEntries);
            foreach (string s in parts)
            {
                if (s == "." || s == ".." || Reserved.IsMatch(s) || s.EndsWith(".") || s.EndsWith(" ")) return null;
                if (s.IndexOfAny(Path.GetInvalidFileNameChars()) >= 0) return null;
            }
            string r = Path.GetFullPath(root).TrimEnd('\\');
            string full = Path.GetFullPath(Path.Combine(r, string.Join("\\", parts)));
            if (string.Equals(full, r, StringComparison.OrdinalIgnoreCase)) return full;
            return full.StartsWith(r + "\\", StringComparison.OrdinalIgnoreCase) ? full : null;
        }

        async Task<string> ServerPath(string folder, string rel)
        {
            if (HostInfo == null)
            {
                HubProbe r = await Hub.GetJson("api/app/host-info", 5000);
                if (r.Ok) HostInfo = r.Body;
            }
            Dictionary<string, object> roots = Json.Dict(HostInfo, "roots");
            string root = Json.Str(roots, folder ?? "");
            return SafeJoin(root, rel);
        }

        async void OpenFile(Dictionary<string, object> m)
        {
            string req = ReqId(m), folder = Json.Str(m, "folder"), rel = Json.Str(m, "path");
            bool obsidian = Json.Bool(m, "obsidian") || string.Equals(Json.Str(m, "with"), "obsidian", StringComparison.OrdinalIgnoreCase);
            if (Bridge != null)
            {
                Dictionary<string, object> a = Json.Obj("folder", folder, "path", rel, "with", obsidian ? "obsidian" : "default");
                if (Json.Str(m, "sha256") != null) a["sha256"] = Json.Str(m, "sha256");   // lets the agent check a download
                if (Json.Num(m, "size").HasValue) a["size"] = Json.Num(m, "size");
                SendAgent(req, "open", a, 0);
                return;
            }
            string full = await ServerPath(folder, rel);
            if (full == null || (!File.Exists(full) && !Directory.Exists(full))) { Result(req, false, null, "That file is not on this computer."); return; }
            if (obsidian)
            {
                bool ok = ShellOpen("obsidian://open?path=" + Uri.EscapeDataString(full));
                Result(req, ok, Json.Obj("opened", full, "with", "obsidian"), ok ? null : "Obsidian could not be started. Is it installed?");
                return;
            }
            if (Directory.Exists(full)) { OpenInExplorer(full, false); Result(req, true, Json.Obj("opened", full), null); return; }
            if (IsBlockedForOpen(full))
            {
                Result(req, false, Json.Obj("blocked", true), "For safety, Home Cloud does not start programs or scripts. Use \"Show in folder\" instead.");
                return;
            }
            bool done = ShellOpen(full);
            Result(req, done, Json.Obj("opened", full), done ? null : "Windows could not open this file.");
        }

        async void RevealFile(Dictionary<string, object> m)
        {
            string req = ReqId(m), folder = Json.Str(m, "folder"), rel = Json.Str(m, "path");
            if (Bridge != null) { SendAgent(req, "reveal", Json.Obj("folder", folder, "path", rel), 0); return; }
            string full = await ServerPath(folder, rel);
            if (full == null || (!File.Exists(full) && !Directory.Exists(full))) { Result(req, false, null, "That file is not on this computer."); return; }
            OpenInExplorer(full, true);
            Result(req, true, Json.Obj("shown", full), null);
        }

        async void OpenFolder(Dictionary<string, object> m)
        {
            string req = ReqId(m), which = Json.Str(m, "which") ?? Json.Str(m, "folder") ?? "files";
            string path = null;
            if (Paths.Mode == "pc")
            {
                if (which == "files") path = Paths.LocalFolder;
                else if (which == "apps") path = Paths.AppsFolder;
            }
            else path = await ServerPath(which, "");
            if (string.IsNullOrEmpty(path) || !Directory.Exists(path)) { Result(req, false, null, "That folder is not on this computer."); return; }
            OpenInExplorer(path, false);
            Result(req, true, Json.Obj("opened", path), null);
        }

        internal static void OpenInExplorer(string path, bool select)
        {
            if (string.IsNullOrEmpty(path)) return;
            try
            {
                string exe = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Windows), "explorer.exe");
                ProcessStartInfo psi = new ProcessStartInfo(exe, (select ? "/select," : "") + "\"" + path + "\"");
                psi.UseShellExecute = false;
                Process.Start(psi);
            }
            catch (Exception e) { Log.Write("explorer: {0}", e.Message); }
        }

        void UploadFiles(Dictionary<string, object> m, CoreWebView2WebMessageReceivedEventArgs e)
        {
            string req = ReqId(m);
            if (Bridge == null) { Result(req, false, null, "use_web_upload"); return; }
            List<string> files = new List<string>();
            try
            {
                if (e != null && e.AdditionalObjects != null)
                {
                    foreach (object o in e.AdditionalObjects)
                    {
                        CoreWebView2File f = o as CoreWebView2File;
                        if (f != null && !string.IsNullOrEmpty(f.Path)) files.Add(f.Path);
                    }
                }
            }
            catch (Exception ex) { Log.Write("dropped files: {0}", ex.Message); }
            SendUpload(req, m, files.ToArray());
        }

        void PickFiles(Dictionary<string, object> m)
        {
            string req = ReqId(m);
            if (Bridge == null) { Result(req, false, null, "use_web_upload"); return; }
            string[] files = null;
            if (PickFilesOverride != null) files = PickFilesOverride();
            else if (Json.Bool(m, "folder"))
            {
                using (FolderBrowserDialog d = new FolderBrowserDialog())
                {
                    d.Description = "Choose a folder to upload to Home Cloud";
                    if (d.ShowDialog(this) == DialogResult.OK) files = new string[] { d.SelectedPath };
                }
            }
            else
            {
                using (OpenFileDialog d = new OpenFileDialog())
                {
                    d.Title = "Choose files to upload to Home Cloud";
                    d.Multiselect = true;
                    d.Filter = "All files|*.*";
                    if (d.ShowDialog(this) == DialogResult.OK) files = d.FileNames;
                }
            }
            if (files == null || files.Length == 0) { Result(req, false, Json.Obj("cancelled", true), "cancelled"); return; }
            SendUpload(req, m, files);
        }

        /// <summary>files[i] (full paths on this PC) and names[i] (where it goes below dir, "/"-separated: the page's
        /// "names" for dropped folders, else the file name) stay aligned; missing or repeated files are left out.</summary>
        internal static void UploadLists(string[] files, object[] namesIn, List<string> ok, List<string> names)
        {
            HashSet<string> seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            for (int i = 0; i < files.Length && ok.Count < 1000; i++)
            {
                string full;
                try { full = Path.GetFullPath(files[i]); }
                catch (Exception) { continue; }
                if (!(File.Exists(full) || Directory.Exists(full)) || !seen.Add(full)) continue;
                string name = namesIn != null && i < namesIn.Length ? namesIn[i] as string : null;
                if (string.IsNullOrEmpty(name)) name = Path.GetFileName(full.TrimEnd('\\'));
                ok.Add(full);
                names.Add(name.Replace('\\', '/'));
            }
        }

        void SendUpload(string req, Dictionary<string, object> m, string[] files)
        {
            List<string> ok = new List<string>(), names = new List<string>();
            UploadLists(files, Json.Arr(m, "names"), ok, names);
            if (ok.Count == 0) { Result(req, false, null, "No files to upload."); return; }
            string dir = Json.Str(m, "dir") ?? Json.Str(m, "path") ?? "";
            SendAgent(req, "upload", Json.Obj("folder", Json.Str(m, "folder") ?? "files", "path", dir, "dir", dir,
                "files", ok.ToArray(), "names", names.ToArray()), 0);
        }

        // ------------------------------------------------------------------ the 500 ms tick

        void Tick()
        {
            if (Quitting) return;
            DateTime now = DateTime.UtcNow;
            if (WebReady && !_probing && now >= _nextProbe) Probe();
            if (WebReady && MainNavOk && !Revealed && now >= _revealDeadline && Online) Reveal();
            if (WebReady && MainNavOk && Revealed && OfflineShown && Online && now >= _revealDeadline) Reveal();
            if (Bridge != null)
            {
                foreach (BridgeEvent ev in Bridge.PollResults())
                {
                    if (ev.Kind == "progress") Post(Json.Obj("event", "progress", "reqId", ev.Req, "req", ev.Req, "pct", ev.Pct, "text", ev.Text));
                    else
                    {
                        if (ev.Req != null && ev.Req.StartsWith("tray-") && !ev.Ok && Tray != null) Tray.ShowBalloon("Home Cloud", ev.Error, "");
                        Result(ev.Req, ev.Ok, ev.Data, ev.Error);
                    }
                }
                if (now >= _nextBridge)
                {
                    _nextBridge = now.AddSeconds(2);
                    bool changed = Bridge.PollStatus();
                    bool fresh = Bridge.Fresh;
                    if (changed || fresh != _agentFreshPosted)   // also when the agent stops writing (fresh -> false)
                    {
                        _agentFreshPosted = fresh;
                        Dictionary<string, object> ev = AgentStatusEvent();
                        Post(ev);
                        PostTo(OfflineView, ev);
                    }
                    UpdateTrayFromAgent();
                }
            }
            else if (Tray != null && now >= _nextServerTray && !_trayFetching)
            {
                _nextServerTray = now.AddSeconds(5);
                FetchServerTray();
            }
            if (now >= _nextControl) { _nextControl = now.AddSeconds(2); CheckControl(); }
            if (now >= _nextPresence) { _nextPresence = now.AddSeconds(15); Presence.Write(Paths.PresenceFile, IsShownNow, Paths.Mode, _started); }
        }

        void UpdateTrayFromAgent()
        {
            if (Tray == null) return;
            Dictionary<string, object> st = Bridge.Status;
            if (st == null || !Bridge.Fresh)
            {
                double age = 1e9;
                double? at = Json.Num(st, "at");
                if (at.HasValue) age = AgentBridge.UnixNow() - at.Value;
                bool longGone = age > 120 || (st == null && AgentBridge.UnixNow() - _started > 120);
                TrayView v = new TrayView();
                v.Icon = longGone ? "error" : "starting";
                v.Tooltip = longGone ? "Home Cloud: the agent on this PC is not running" : "Home Cloud: starting...";
                Tray.SetView(v, longGone ? "The Home Cloud agent is not running - restart the PC" : "Home Cloud is starting...", null);
                return;
            }
            TrayView view = AgentTrayView(st);
            string state = Json.Str(st, "state") ?? "starting", text = Json.Str(st, "text") ?? Json.Str(st, "detail") ?? "";
            Tray.SetView(view, text, Json.Bool(st, "paused") || state == "paused");
            Tray.Notify(Json.Arr(st, "notifications") ?? Json.Arr(st, "notify"));
        }

        /// <summary>
        /// The tray view from the agent's status.json: the agent's own computed view when it gives one ("icon" +
        /// "tooltip" at the top level, or inside "tray"), else computed here from state/text/progress exactly like the
        /// agent's Get-HcTrayView (same states, colours and ring).
        /// </summary>
        internal static TrayView AgentTrayView(Dictionary<string, object> st)
        {
            string state = Json.Str(st, "state") ?? "starting", text = Json.Str(st, "text") ?? Json.Str(st, "detail") ?? "";
            Dictionary<string, object> tray = Json.Dict(st, "tray") ?? st;
            string icon = Json.Str(tray, "icon");
            if (TrayArt.IsValidIconKey(icon))
            {
                TrayView view = new TrayView();
                view.Icon = icon;
                string tip = Json.Str(tray, "tooltip");
                view.Tooltip = string.IsNullOrEmpty(tip) ? TrayArt.Tooltip(text) : (tip.Length > 63 ? tip.Substring(0, 60) + "..." : tip);
                return view;
            }
            return TrayArt.Compute(state, text, Json.Dict(st, "progress"), Json.Bool(st, "server_connected", true));
        }

        async void FetchServerTray()
        {
            _trayFetching = true;
            HubProbe r;
            try { r = await Hub.GetJson("api/app/tray", 8000); }
            finally { _trayFetching = false; }
            if (Quitting) return;
            if (r.Ok) ServerTray = r.Body;
            if (Tray == null) return;
            if (!r.Ok)
            {
                TrayView v = new TrayView();
                v.Icon = "error";
                v.Tooltip = "Home Cloud: not answering on this computer";
                Tray.SetView(v, "Home Cloud is not answering (" + r.Error + ")", null);
                return;
            }
            string state = Json.Str(r.Body, "state") ?? "starting", text = Json.Str(r.Body, "text") ?? "";
            Tray.SetView(TrayArt.Compute(state, text, Json.Dict(r.Body, "progress"), true), text, null);
            Tray.Notify(Json.Arr(r.Body, "notify"));
        }

        // ------------------------------------------------------------------ quit-for-update

        void CheckControl()
        {
            Dictionary<string, object> req = Updates.Pending();
            if (req == null) return;
            string id = Json.Str(req, "id");
            string sha = Json.Str(req, "sha256");
            if (!string.IsNullOrEmpty(sha))
            {
                Dictionary<string, object> mine = Json.ReadFile(Path.Combine(Paths.ExeDir, "package.json"));
                if (mine != null && string.Equals(Json.Str(mine, "sha256"), sha, StringComparison.OrdinalIgnoreCase))
                {
                    Log.Write("update request {0} is for the version already running; removed", id);
                    Json.TryDelete(Updates.RequestFile);
                    return;
                }
            }
            if (IsShownNow)
            {
                if (Updates.AnnouncedId != id)
                {
                    Updates.AnnouncedId = id;
                    Post(Json.Obj("event", "updatePending", "id", id, "by", Json.Str(req, "by")));
                    Log.Write("update {0} waits until the window is closed", id);
                }
                return;
            }
            Log.Write("quitting for update {0}", id);
            Updates.Acknowledge(req);
            if (Json.Bool(req, "restart"))
            {
                string exe = Json.Str(req, "exe");
                if (string.IsNullOrEmpty(exe) || !string.Equals(Path.GetFileName(exe), "Home Cloud.exe", StringComparison.OrdinalIgnoreCase))
                    exe = Paths.ExePath;
                if (!SuppressExitForSelfTest) Relauncher.Spawn(Paths.Data, exe, Json.Str(req, "stamp"), sha, RelaunchArgs(Opts));
            }
            QuitForUpdateHandled = true;
            if (!SuppressExitForSelfTest) Quit();
        }

        /// <summary>The restarted app keeps how it was started (server mode, another hub, an instance name) and
        /// comes back to the tray, as it was when it quit.</summary>
        internal static string RelaunchArgs(Options o)
        {
            string a = "--tray";
            if (o == null) return a;
            if (o.Server) a += " --server";
            if (!string.IsNullOrEmpty(o.Hub)) a += " --hub " + Relauncher.Quote(o.Hub);
            if (!string.IsNullOrEmpty(o.Instance)) a += " --instance " + Relauncher.Quote(o.Instance);
            if (!string.IsNullOrEmpty(o.AgentHome)) a += " --agent-home " + Relauncher.Quote(o.AgentHome);
            return a;
        }

        // ------------------------------------------------------------------ second start

        internal void HandleArgs(string payload)
        {
            object[] arr = Json.Parse(payload) as object[];
            List<string> args = new List<string>();
            if (arr != null) foreach (object a in arr) if (a is string) args.Add((string)a);
            ReceivedArgs.Clear();
            ReceivedArgs.AddRange(args);
            Options o = Options.Parse(args.ToArray());
            Post(Json.Obj("event", "args", "args", args.ToArray()));
            if (o.Tray && o.Open == null) return;          // a logon start while we already run: stay as we are
            ShowFromTray();
            if (o.Open != null) NavigateSection(TrayController.SectionFromUrl("#" + o.Open.ToLowerInvariant()), null);
        }

        protected override void Dispose(bool disposing)
        {
            if (disposing)
            {
                _timer.Dispose();
                Hub.Dispose();
            }
            base.Dispose(disposing);
        }
    }

    /// <summary>"Open in its own window": a second native window with one server app (same WebView2 profile).</summary>
    public sealed class AppWindow : Form
    {
        readonly MainForm _main;
        public readonly string Id;
        public WebView2 View;
        public int NavStarts;
        public bool Loaded;

        public AppWindow(MainForm main, string id, string url, string title)
        {
            _main = main;
            Id = id;
            Text = (string.IsNullOrEmpty(title) ? id : title) + " - Home Cloud";
            BackColor = MainForm.Dark;
            StartPosition = FormStartPosition.Manual;
            AutoScaleMode = AutoScaleMode.None;
            try { Icon = Program.AppIcon(); } catch (Exception) { }
            Rectangle mb = main.Visible ? main.Bounds : Screen.PrimaryScreen.WorkingArea;
            int w = Math.Min(1200, Screen.PrimaryScreen.WorkingArea.Width), h = Math.Min(800, Screen.PrimaryScreen.WorkingArea.Height);
            Bounds = Placement.Clamp(new Rectangle(mb.X + 40, mb.Y + 40, w, h), Screen.AllScreens.Select(s => s.WorkingArea).ToArray(), new Size(640, 400));
            if (main.SelfTestMode) { ShowInTaskbar = false; Location = new Point(-31000, -31000); }
            View = new WebView2();
            View.BackColor = MainForm.Dark;
            View.DefaultBackgroundColor = MainForm.Dark;
            View.Dock = DockStyle.Fill;
            Controls.Add(View);
            Init(url);
        }

        protected override void OnHandleCreated(EventArgs e)
        {
            base.OnHandleCreated(e);
            Native.SetDarkTitleBar(Handle, true);
        }

        async void Init(string url)
        {
            try
            {
                await View.EnsureCoreWebView2Async(_main.Env, _main.ControllerOptions());
                CoreWebView2 c = View.CoreWebView2;
                c.Settings.IsStatusBarEnabled = false;
                c.Settings.AreDevToolsEnabled = _main.Opts.DevTools;
                c.Settings.IsPasswordAutosaveEnabled = false;
                c.NavigationStarting += delegate(object s, CoreWebView2NavigationStartingEventArgs e)
                {
                    string u = e.Uri ?? "";
                    if (!AppPaths.IsWebUrl(u) && !u.StartsWith("about:") && !u.StartsWith("data:") && !u.StartsWith("blob:"))
                    {
                        e.Cancel = true;
                        _main.HandleScheme(u);
                        return;
                    }
                    NavStarts++;
                };
                c.NavigationCompleted += delegate { Loaded = true; };
                c.DocumentTitleChanged += delegate { Text = c.DocumentTitle + " - Home Cloud"; };
                c.NewWindowRequested += delegate(object s, CoreWebView2NewWindowRequestedEventArgs e)
                {
                    e.Handled = true;                   // keep it in the app: a tab in the main window
                    if (AppPaths.IsWebUrl(e.Uri)) { _main.ShowFromTray(); _main.OpenTabFromHost(e.Uri, "newWindow", Id); }
                    else _main.HandleScheme(e.Uri);
                };
                c.WindowCloseRequested += delegate { Close(); };
                c.DownloadStarting += _main.OnDownloadStarting;
                c.Navigate(url);
            }
            catch (Exception ex) { Log.Write("app window {0}: {1}", Id, ex.Message); }
        }

        public void CloseForQuit()
        {
            Close();
        }

        protected override void OnFormClosed(FormClosedEventArgs e)
        {
            base.OnFormClosed(e);
            try { View.Dispose(); } catch (Exception) { }
        }
    }
}
