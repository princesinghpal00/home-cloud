// Home Cloud desktop app - "--selftest": proves on this machine that the real window code works (v2 H14.7).
// Runs the real MainForm off-screen against its own local test server, with a temp WebView2 profile, a temp agent
// folder and temp state. Exit 0 = every check passed, 1 = a check failed, 2 = crashed or timed out.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

namespace HomeCloud
{
    public static class SelfTest
    {
        sealed class Check
        {
            public string Name, Detail;
            public bool Ok;
            public long Ms;
        }

        static readonly List<Check> Checks = new List<Check>();
        static readonly Stopwatch Clock = Stopwatch.StartNew();
        static Options _o;
        static MainForm _form;
        static MiniHttp _http;
        static string _root, _data, _agentHome, _cmdDir, _statusFile, _hub, _suggested, _instance, _resultsFile;
        static int _port;
        static readonly object ResultsLock = new object();
        static bool _written;

        static void Add(string name, bool ok, string detail, long ms)
        {
            Check c = new Check();
            c.Name = name; c.Ok = ok; c.Detail = detail ?? ""; c.Ms = ms;
            lock (ResultsLock) Checks.Add(c);
            Console.WriteLine((ok ? "PASS " : "FAIL ") + name + (string.IsNullOrEmpty(detail) ? "" : " - " + detail));
            Log.Write("selftest {0} {1} {2}", ok ? "PASS" : "FAIL", name, detail);
        }

        static void Pure(string name, Func<string> body)
        {
            long t0 = Clock.ElapsedMilliseconds;
            string why;
            try { why = body(); }
            catch (Exception e) { why = e.GetType().Name + ": " + e.Message; }
            Add(name, why == null, why, Clock.ElapsedMilliseconds - t0);
        }

        static void WriteResults(string extra)
        {
            lock (ResultsLock)
            {
                if (_written) return;
                _written = true;
                bool ok = Checks.Count > 0 && Checks.All(c => c.Ok) && extra == null;
                List<object> list = new List<object>();
                foreach (Check c in Checks) list.Add(Json.Obj("name", c.Name, "ok", c.Ok, "detail", c.Detail, "ms", c.Ms));
                Dictionary<string, object> d = Json.Obj("ok", ok, "version", Program.Version, "pid", Process.GetCurrentProcess().Id,
                    "checks", list.ToArray(), "error", extra, "root", _root,
                    "webview2", _form != null ? _form.BrowserVersion : "", "user_data", _data != null ? Path.Combine(_data, "WebView2") : "");
                string text = Json.Write(d);
                if (_resultsFile != null)
                {
                    try { Json.WriteTextAtomic(_resultsFile, text); } catch (Exception) { }
                }
                Console.WriteLine(ok ? "SELFTEST OK" : "SELFTEST FAILED" + (extra != null ? " (" + extra + ")" : ""));
            }
        }

        public static int Run(Options o)
        {
            _o = o;
            int pid = Process.GetCurrentProcess().Id;
            _root = !string.IsNullOrEmpty(o.Data) ? Path.GetFullPath(o.Data)
                : Path.Combine(Path.GetTempPath(), "HomeCloudSelftest-" + pid.ToString(CultureInfo.InvariantCulture));
            _resultsFile = o.SelfTestOut != null ? Path.GetFullPath(o.SelfTestOut) : null;
            _port = o.SelfTestPort;
            _hub = "http://127.0.0.1:" + _port.ToString(CultureInfo.InvariantCulture) + "/";
            _data = Path.Combine(_root, "data");
            string state = Path.Combine(_root, "state");
            _agentHome = Path.Combine(_root, "agent");
            _cmdDir = Path.Combine(_agentHome, "state", "cmd");
            _statusFile = Path.Combine(_agentHome, "state", "status.json");
            _instance = "selftest-" + pid.ToString(CultureInfo.InvariantCulture);
            foreach (string d in new string[] { _data, state, _cmdDir, Path.Combine(_root, "files"), Path.Combine(_root, "downloads") })
                Directory.CreateDirectory(d);
            Log.Init(Path.Combine(_data, "app.log"));
            Log.Write("selftest start in {0}", _root);
            Json.WriteFileAtomic(Path.Combine(_agentHome, "client.json"), Json.Obj("schema", 1, "name", "selftest-pc",
                "server", "selftest-server", "hub", _hub, "device_id", "SELFTEST-DEVICE-ID",
                "folders", Json.Obj("files", Path.Combine(_root, "files"))));

            System.Threading.Timer watchdog = new System.Threading.Timer(delegate
            {
                Add("watchdog", false, "the self-test did not finish within 240 s", 0);
                WriteResults("timeout");
                Environment.Exit(2);
            }, null, 240000, Timeout.Infinite);

            RunPureChecks();

            Options fo = Options.Parse(new string[] { "--data", _data, "--state", state, "--agent-home", _agentHome,
                "--hub", _hub, "--instance", _instance });
            AppPaths paths = AppPaths.Resolve(fo);
            _http = new MiniHttp(_port);
            _http.Handler = Serve;
            bool created;
            int exit;
            using (Mutex mutex = new Mutex(true, fo.MutexName, out created))
            {
                try
                {
                    _form = new MainForm(fo, paths, true);
                    _form.SuppressExitForSelfTest = true;
                    _form.SaveDialogOverride = delegate(string suggested)
                    {
                        _suggested = suggested;
                        return Path.Combine(_root, "downloads", "saved-" + Path.GetFileName(suggested));
                    };
                    _form.PickFilesOverride = delegate
                    {
                        string f = Path.Combine(_root, "files", "pick me.txt");
                        File.WriteAllText(f, "picked");
                        return new string[] { f };
                    };
                    ApplicationContext ctx = new ApplicationContext();
                    using (IpcWindow ipc = new IpcWindow(fo.IpcName))
                    {
                        ipc.Received += delegate(string payload) { _form.BeginInvoke((Action)delegate { _form.HandleArgs(payload); }); };
                        _form.QuitRequested += delegate { ctx.ExitThread(); };
                        _form.Shown += async delegate
                        {
                            try { await Steps(); }
                            catch (Exception e) { Add("crash", false, e.ToString(), 0); }
                            finally { _form.Quit(); }
                        };
                        _form.Start(true);
                        _form.Tray.Silent = true;
                        _form.Bounds = new Rectangle(-30000, -30000, 1200, 800);
                        _form.ShowFromTray();
                        Application.Run(ctx);
                    }
                    _form.Dispose();
                }
                catch (Exception e) { Add("crash", false, e.ToString(), 0); }
                finally
                {
                    _http.Dispose();
                    if (created) mutex.ReleaseMutex();
                }
            }
            watchdog.Dispose();
            WriteResults(null);
            exit = Checks.Count > 0 && Checks.All(c => c.Ok) ? 0 : 1;
            return exit;
        }

        // ------------------------------------------------------------------ pure checks (no window)

        static void RunPureChecks()
        {
            Pure("hub_address_normalize", delegate
            {
                string a = AppPaths.NormalizeHub("http://asus:8790/", "asus.taila43958.ts.net");
                if (a != "http://asus.taila43958.ts.net:8790/") return "fqdn: " + a;
                if (AppPaths.NormalizeHub("http://100.101.102.103:8790", "asus.x.ts.net") != "http://100.101.102.103:8790/") return "ip";
                if (AppPaths.NormalizeHub("http://127.0.0.1:8790/", null) != "http://127.0.0.1:8790/") return "loopback";
                if (AppPaths.NormalizeHub("ftp://asus/", null) != null) return "ftp accepted";
                if (AppPaths.NormalizeHub("http://asus:8790/", "bad name!") != "http://asus:8790/") return "bad fqdn used";
                if (!AppPaths.SameOrigin("http://ASUS.x.ts.net:8790/app/#files", new Uri("http://asus.x.ts.net:8790/"))) return "origin case";
                if (AppPaths.SameOrigin("http://asus.x.ts.net:8791/", new Uri("http://asus.x.ts.net:8790/"))) return "origin port";
                return null;
            });
            Pure("tray_view", delegate
            {
                Dictionary<string, object> p = Json.Obj("upload_items", 12, "upload_bytes", 38000000, "upload_pct", 72.4, "upload_eta_s", 15);
                TrayView v = TrayArt.Compute("syncing", "Syncing", p, true);
                if (v.Icon != "up:70") return "icon " + v.Icon;
                if (v.Tooltip != "Uploading 12 files - 36 MB left - 72% - ~15 s") return "tooltip '" + v.Tooltip + "'";
                v = TrayArt.Compute("syncing", "Syncing", Json.Obj("download_items", 1, "download_bytes", 500, "download_pct", 3), true);
                if (v.Icon != "down:0" || !v.Tooltip.StartsWith("Downloading 1 file - 500 B left - 3%")) return "download " + v.Icon + " " + v.Tooltip;
                v = TrayArt.Compute("idle", "All synced", null, true);
                if (v.Icon != "idle" || v.Tooltip != "Home Cloud: All synced") return "idle " + v.Icon + " " + v.Tooltip;
                v = TrayArt.Compute("syncing", "Waiting", p, false);
                if (v.Icon != "syncing") return "not connected must not show the ring";
                v = TrayArt.Compute("weird", new string('x', 200), null, true);
                if (v.Icon != "starting" || v.Tooltip.Length > 63) return "unknown state";
                if (TrayArt.FormatEta(3700) != "~1 h 2 min" || TrayArt.FormatEta(90000) != "~1 d 1 h") return "eta " + TrayArt.FormatEta(3700);
                if (TrayArt.FormatBytes(1536) != "1.5 KB" || TrayArt.FormatBytes(10 * 1048576.0) != "10 MB") return "bytes " + TrayArt.FormatBytes(1536);
                if (!TrayArt.IsValidIconKey("up:35") || TrayArt.IsValidIconKey("up:33") || TrayArt.IsValidIconKey("x")) return "icon keys";
                return null;
            });
            Pure("tray_icons", delegate
            {
                string[] want = { "#2E9E44", "#1A73E8", "#D93025", "#F29900", "#80868B" };
                string[] st = { "idle", "syncing", "error", "needs_you", "paused" };
                for (int i = 0; i < st.Length; i++)
                {
                    using (Bitmap b = TrayArt.StateBitmap(st[i], 32))
                    {
                        Color c = b.GetPixel(16, 3), w = ColorTranslator.FromHtml(want[i]);
                        if (Math.Abs(c.R - w.R) > 8 || Math.Abs(c.G - w.G) > 8 || Math.Abs(c.B - w.B) > 8 || c.A < 240)
                            return st[i] + " colour " + c;
                        if (b.GetPixel(0, 0).A != 0) return st[i] + " corner not transparent";
                    }
                }
                using (Bitmap r = TrayArt.RingBitmap(50, "up", 32))
                {
                    Color right = r.GetPixel(28, 16), left = r.GetPixel(3, 16);
                    if (right.A < 200) return "ring 50% right side not filled (alpha " + right.A + ")";
                    if (left.A > 150) return "ring 50% left side filled (alpha " + left.A + ")";
                }
                using (Bitmap r = TrayArt.RingBitmap(100, "down", 32)) if (r.GetPixel(3, 16).A < 200) return "ring 100% not full";
                return null;
            });
            Pure("window_placement", delegate
            {
                Rectangle[] one = { new Rectangle(0, 0, 1920, 1040) };
                Size min = new Size(1000, 650);
                Rectangle a = Placement.Clamp(new Rectangle(100, 100, 1200, 800), one, min);
                if (a != new Rectangle(100, 100, 1200, 800)) return "kept " + a;
                Rectangle b = Placement.Clamp(new Rectangle(5000, 3000, 1200, 800), one, min);
                if (b.X < 0 || b.Right > 1920 || b.Y < 0) return "off-screen not moved " + b;
                Rectangle c = Placement.Clamp(new Rectangle(10, 10, 300, 200), one, min);
                if (c.Width != 1000 || c.Height != 650) return "min size " + c;
                Rectangle[] two = { new Rectangle(0, 0, 1920, 1040), new Rectangle(1920, 0, 2560, 1400) };
                Rectangle d = Placement.Clamp(new Rectangle(2000, 50, 1400, 900), two, min);
                if (d != new Rectangle(2000, 50, 1400, 900)) return "second screen " + d;
                string f = Path.Combine(_root, "placement-test.json");
                Placement pl = new Placement(); pl.Bounds = new Rectangle(11, 22, 1333, 777); pl.Maximized = true; pl.Save(f);
                Placement back = Placement.Load(f);
                if (back == null || back.Bounds != pl.Bounds || !back.Maximized) return "save/load";
                return null;
            });
            Pure("safe_paths", delegate
            {
                string root = Path.Combine(_root, "files");
                if (MainForm.SafeJoin(root, "Docs/a b.txt") != Path.Combine(root, "Docs", "a b.txt")) return "plain";
                foreach (string bad in new string[] { "../x", "a/../../x", "C:/Windows", "\\x", "a/CON", "a/nul.txt", "a./b", "a /b", "a\0b" })
                    if (MainForm.SafeJoin(root, bad) != null) return "accepted " + bad;
                if (MainForm.SafeJoin(root, "") != Path.GetFullPath(root).TrimEnd('\\')) return "root itself";
                if (!MainForm.IsBlockedForOpen("x\\setup.EXE") || !MainForm.IsBlockedForOpen("a.ps1") || MainForm.IsBlockedForOpen("a.pdf"))
                    return "blocked extensions";
                if (TrayController.SectionFromUrl("http://asus:8790/#chat") != "claude" || TrayController.SectionFromUrl("x#files") != "files" ||
                    TrayController.SectionFromUrl("") != "home") return "sections";
                return null;
            });
            Pure("command_line_quote", delegate
            {
                string[] cases = { "plain", "with space", @"C:\Program Files\Home Cloud\", "quote\"inside", "" };
                foreach (string c in cases)
                {
                    string q = Relauncher.Quote(c);
                    string[] parsed = SplitArgs("x " + q);
                    if (parsed.Length != 2 || parsed[1] != c) return "round trip of '" + c + "' gave " + (parsed.Length > 1 ? parsed[1] : "nothing");
                }
                return null;
            });
            Pure("bridge_rules", delegate
            {
                string dir = Path.Combine(_root, "bridge-test");
                Directory.CreateDirectory(Path.Combine(dir, "cmd"));
                AgentBridge b = new AgentBridge(Path.Combine(dir, "status.json"), Path.Combine(dir, "cmd"));
                string err;
                if (b.Send("open", null, "r", 0, out err) != null || err.IndexOf("not running", StringComparison.Ordinal) < 0) return "no status: " + err;
                Json.WriteFileAtomic(Path.Combine(dir, "status.json"), Json.Obj("at", AgentBridge.UnixNow(), "state", "idle"));
                if (b.Send("Bad Action", null, "r", 0, out err) != null) return "bad action accepted";
                if (b.Send("open", null, "bad req!", 0, out err) != null) return "bad req accepted";
                Dictionary<string, object> big = Json.Obj("x", new string('a', 70000));
                if (b.Send("open", big, "r", 0, out err) != null) return "huge args accepted";
                string id = b.Send("keep", Json.Obj("folder", "files", "name", "Books"), "r9", 1, out err);
                if (id == null) return "send: " + err;
                if (!File.Exists(Path.Combine(dir, "cmd", id + ".json")) || File.Exists(Path.Combine(dir, "cmd", id + ".json.tmp"))) return "cmd file";
                DateTime later = DateTime.UtcNow.AddSeconds(5);
                b.Now = delegate { return later; };
                List<BridgeEvent> evs = b.PollResults();
                if (evs.Count != 1 || evs[0].Ok || evs[0].Req != "r9" || evs[0].Error.IndexOf("did not pick up", StringComparison.Ordinal) < 0)
                    return "timeout result";
                if (File.Exists(Path.Combine(dir, "cmd", id + ".json"))) return "unread command not removed after the timeout";
                return null;
            });
            Pure("agent_tray_view", delegate
            {
                // the agent's own view (top level "icon"/"tooltip", as U13's status.json writes it) wins
                TrayView v = MainForm.AgentTrayView(Json.Obj("state", "syncing", "detail", "x", "icon", "needs_you", "tooltip", "Home Cloud: a question"));
                if (v.Icon != "needs_you" || v.Tooltip != "Home Cloud: a question") return "agent view " + v.Icon + " " + v.Tooltip;
                v = MainForm.AgentTrayView(Json.Obj("state", "idle", "detail", "All synced", "tray", Json.Obj("icon", "up:45", "tooltip", "Uploading")));
                if (v.Icon != "up:45") return "tray block " + v.Icon;
                v = MainForm.AgentTrayView(Json.Obj("state", "error", "detail", "Can't reach the server", "icon", "bogus"));
                if (v.Icon != "error" || v.Tooltip != "Home Cloud: Can't reach the server") return "computed " + v.Icon + " " + v.Tooltip;
                return null;
            });
            Pure("upload_lists_stay_aligned", delegate
            {
                string exe = System.Reflection.Assembly.GetExecutingAssembly().Location;
                string dir = Path.GetDirectoryName(exe);
                List<string> ok = new List<string>(), names = new List<string>();
                MainForm.UploadLists(new string[] { exe, Path.Combine(dir, "no such file.txt"), exe.ToUpperInvariant(), dir },
                    new object[] { "Sub/b.exe", "x", "dup", null }, ok, names);
                if (ok.Count != 2 || ok[0] != exe || ok[1] != dir) return "files " + string.Join("|", ok);
                if (names[0] != "Sub/b.exe" || names[1] != Path.GetFileName(dir)) return "names " + string.Join("|", names);
                ok.Clear(); names.Clear();
                MainForm.UploadLists(new string[] { exe }, null, ok, names);
                if (names.Count != 1 || names[0] != Path.GetFileName(exe)) return "default name " + string.Join("|", names);
                return null;
            });
            Pure("relaunch_keeps_mode", delegate
            {
                string a = MainForm.RelaunchArgs(Options.Parse(new string[] { "--server", "--hub", "http://127.0.0.1:19342/" }));
                if (a != "--tray --server --hub http://127.0.0.1:19342/") return a;
                a = MainForm.RelaunchArgs(Options.Parse(new string[] { "--agent-home", @"C:\Users\A B\HomeCloudAgent" }));
                if (a != "--tray --agent-home \"C:\\Users\\A B\\HomeCloudAgent\"") return a;
                if (MainForm.RelaunchArgs(Options.Parse(new string[0])) != "--tray") return "plain";
                return null;
            });
        }

        [System.Runtime.InteropServices.DllImport("shell32.dll", SetLastError = true)]
        static extern IntPtr CommandLineToArgvW([System.Runtime.InteropServices.MarshalAs(System.Runtime.InteropServices.UnmanagedType.LPWStr)] string cmd, out int n);

        [System.Runtime.InteropServices.DllImport("kernel32.dll")]
        static extern IntPtr LocalFree(IntPtr p);

        static string[] SplitArgs(string cmd)
        {
            int n;
            IntPtr p = CommandLineToArgvW(cmd, out n);
            string[] r = new string[n];
            for (int i = 0; i < n; i++) r[i] = System.Runtime.InteropServices.Marshal.PtrToStringUni(System.Runtime.InteropServices.Marshal.ReadIntPtr(p, i * IntPtr.Size));
            LocalFree(p);
            return r;
        }

        // ------------------------------------------------------------------ the local test server

        static MiniHttp.Response Page(string html)
        {
            MiniHttp.Response r = new MiniHttp.Response();
            r.Body = Encoding.UTF8.GetBytes(html);
            return r;
        }

        static MiniHttp.Response Serve(string path, string host)
        {
            switch (path)
            {
                case "/api/ping":
                    {
                        MiniHttp.Response r = Page("{\"ok\":true,\"name\":\"Home Cloud\",\"version\":\"selftest\"}");
                        r.Type = "application/json";
                        return r;
                    }
                case "/app/":
                    return Page("<!DOCTYPE html><html><head><meta charset=\"utf-8\"><title>Home Cloud self-test UI</title>" +
                        "<style>html,body{background:#0d1117;color:#e6edf3;margin:0;font:14px 'Segoe UI'}</style></head><body>" +
                        "<h1>Home Cloud self-test UI</h1><script>window.__events=[];" +
                        "window.chrome.webview.addEventListener('message',function(ev){window.__events.push(ev.data);});" +
                        "window.chrome.webview.postMessage({cmd:'hello',version:'selftest'});</script></body></html>");
                case "/apps/a.html": return Page("<!DOCTYPE html><html><head><title>App A</title></head><body style=\"background:#0d1117;color:#fff\">App A</body></html>");
                case "/apps/b.html": return Page("<!DOCTYPE html><html><head><title>App B</title></head><body style=\"background:#0d1117;color:#fff\">App B</body></html>");
                case "/apps/popup.html": return Page("<!DOCTYPE html><html><head><title>Popup</title></head><body>Popup</body></html>");
                case "/apps/ext.html": return Page("<!DOCTYPE html><html><head><title>External</title></head><body>External site</body></html>");
                case "/dl/file.txt":
                    {
                        MiniHttp.Response r = Page("Home Cloud selftest download\n");
                        r.Type = "text/plain";
                        r.Headers["Content-Disposition"] = "attachment; filename=\"selftest-download.txt\"";
                        return r;
                    }
            }
            return null;
        }

        // ------------------------------------------------------------------ helpers

        static async Task<bool> Until(Func<bool> cond, int ms)
        {
            Stopwatch sw = Stopwatch.StartNew();
            while (sw.ElapsedMilliseconds < ms)
            {
                bool ok;
                try { ok = cond(); } catch (Exception) { ok = false; }
                if (ok) return true;
                await Task.Delay(100);
            }
            try { return cond(); } catch (Exception) { return false; }
        }

        static async Task<string> Eval(WebView2 v, string js)
        {
            if (v == null || v.CoreWebView2 == null) return null;
            return await v.CoreWebView2.ExecuteScriptAsync(js);
        }

        static async Task<object[]> PageEvents()
        {
            string raw = await Eval(_form.MainView, "JSON.stringify(window.__events||[])");
            string inner = Json.Parse(raw ?? "null") as string;
            return Json.Parse(inner ?? "[]") as object[] ?? new object[0];
        }

        static async Task<Dictionary<string, object>> PageGot(Func<Dictionary<string, object>, bool> pred, int ms)
        {
            Stopwatch sw = Stopwatch.StartNew();
            do
            {
                object[] evs = await PageEvents();
                foreach (object o in evs)
                {
                    Dictionary<string, object> d = o as Dictionary<string, object>;
                    if (d != null)
                    {
                        bool hit;
                        try { hit = pred(d); } catch (Exception) { hit = false; }
                        if (hit) return d;
                    }
                }
                await Task.Delay(120);
            } while (sw.ElapsedMilliseconds < ms);
            return null;
        }

        /// <summary>Forget the events the page got so far (a step that looks for an event must not see an older one).</summary>
        static async Task ClearEvents()
        {
            await Eval(_form.MainView, "window.__events=[];1");
        }

        static async Task PageSend(Dictionary<string, object> msg)
        {
            await Eval(_form.MainView, "window.chrome.webview.postMessage(" + Json.Write(msg) + ");1");
        }

        static bool Is(Dictionary<string, object> d, string ev, string key, string val)
        {
            return Json.Str(d, "event") == ev && (key == null || Json.Str(d, key) == val);
        }

        static async Task Step(string name, Func<Task<string>> body)
        {
            long t0 = Clock.ElapsedMilliseconds;
            string why;
            try { why = await body(); }
            catch (Exception e) { why = e.GetType().Name + ": " + e.Message; }
            Add(name, why == null, why, Clock.ElapsedMilliseconds - t0);
        }

        static List<Dictionary<string, object>> CmdFiles()
        {
            List<Dictionary<string, object>> r = new List<Dictionary<string, object>>();
            if (!Directory.Exists(_cmdDir)) return r;
            foreach (string f in Directory.GetFiles(_cmdDir, "*.json"))
            {
                string n = Path.GetFileName(f);
                if (n.EndsWith(".result.json") || n.EndsWith(".progress.json")) continue;
                Dictionary<string, object> d = Json.ReadFile(f);
                if (d != null) r.Add(d);
            }
            return r;
        }

        static void WriteStatus(double ageS, string state, string text, string extra = null, bool paused = false)
        {
            Json.WriteFileAtomic(_statusFile, Json.Obj("schema", 1, "at", AgentBridge.UnixNow() - ageS, "state", state, "text", text,
                "extra", extra, "paused", paused,
                "server_connected", true,
                "progress", Json.Obj("upload_items", 3, "upload_bytes", 3000000, "upload_pct", 40, "upload_eta_s", 20),
                "queue", Json.Obj("items", 0, "bytes", 0, "pct", 100),
                "notifications", new object[] { Json.Obj("id", "m-selftest1", "title", "Home Cloud needs you", "text", "(self-test) a question", "url", "#chat") }));
        }

        // ------------------------------------------------------------------ the window checks

        static async Task Steps()
        {
            MainForm f = _form;
            await Step("dark_title_bar", delegate
            {
                return Task.FromResult(f.DarkTitleAttr == 20 || f.DarkTitleAttr == 19 ? null : "DwmSetWindowAttribute 20/19 failed");
            });
            await Step("webview2_environment", async delegate
            {
                if (!await Until(() => f.WebReady || f.WebError != null, 45000)) return "WebView2 did not start in 45 s";
                if (f.WebError != null) return f.WebError;
                string udf = Path.Combine(_data, "WebView2");
                if (!Directory.Exists(Path.Combine(udf, "EBWebView"))) return "user data folder not created in " + udf;
                if (string.IsNullOrEmpty(f.BrowserVersion)) return "no runtime version";
                return null;
            });
            if (!f.WebReady) return;
            await Step("dark_before_paint", delegate
            {
                bool ok = f.BackColor == MainForm.Dark && f.MainView.DefaultBackgroundColor.ToArgb() == MainForm.Dark.ToArgb() &&
                    f.OfflineView.DefaultBackgroundColor.ToArgb() == MainForm.Dark.ToArgb() && f.MainView.BackColor == MainForm.Dark;
                return Task.FromResult(ok ? null : "a white background is possible");
            });
            await Step("offline_page", async delegate
            {
                if (!await Until(() => f.OfflinePageHello && f.OfflineShown && f.ProbeFails > 0, 20000))
                    return "offline page not shown (hello=" + f.OfflinePageHello + ", fails=" + f.ProbeFails + ")";
                if (!f.OfflineView.Visible || f.Revealed) return "offline view not on top";
                string reason = null;
                for (int i = 0; i < 30 && string.IsNullOrEmpty(Json.Parse(reason ?? "null") as string); i++)
                {
                    reason = await Eval(f.OfflineView, "document.getElementById('reason').textContent");
                    await Task.Delay(200);
                }
                if (string.IsNullOrEmpty(Json.Parse(reason ?? "null") as string)) return "offline page shows no reason";
                return null;
            });
            await Step("silent_switch_to_live_ui", async delegate
            {
                _http.Start();
                f.ProbeNow();
                if (!await Until(() => f.Revealed && !f.OfflineShown, 25000)) return "the live UI was not shown (" + f.LastProbeError + ")";
                if (f.OfflineView.Visible || !f.MainView.Visible) return "views not swapped";
                if (!f.PageHello) return "no hello from the page";
                if (_http.Count("/app/") != 1) return "/app/ loaded " + _http.Count("/app/") + " times";
                Dictionary<string, object> hello = await PageGot(d => Is(d, "hello", "mode", "pc"), 5000);
                if (hello == null) return "no hello event";
                object[] caps = Json.Arr(hello, "caps");
                if (caps == null || !caps.Contains("openApp") || !caps.Contains("agent") || !caps.Contains("upload")) return "caps " + Json.Write(caps);
                Dictionary<string, object> dev = Json.Dict(hello, "device");
                if (Json.Str(dev, "name") != "selftest-pc" || Json.Str(dev, "id") != "SELFTEST-DEVICE-ID" || Json.Bool(dev, "is_server", true))
                    return "device " + Json.Write(dev);
                if (Json.Bool(hello, "hidden", true) || Json.Str(hello, "app_version") != Program.Version) return "hello fields " + Json.Write(hello);
                if (await PageGot(d => Is(d, "apps", null, null), 3000) == null) return "no apps event after hello";
                return null;
            });
            if (!f.Revealed) return;
            await Step("post_message_round_trip", async delegate
            {
                await PageSend(Json.Obj("cmd", "ping", "n", 4242));
                Dictionary<string, object> d = await PageGot(x => Is(x, "pong", null, null) && Json.Long(x, "n") == 4242, 5000);
                return d == null ? "no pong" : null;
            });
            await Step("app_tab_created", async delegate
            {
                await PageSend(Json.Obj("cmd", "contentRect", "x", 10, "y", 20, "w", 300, "h", 200, "dpr", 1));
                await PageSend(Json.Obj("cmd", "openApp", "id", "t1", "url", _hub + "apps/a.html", "title", "A"));
                if (!await Until(() => f.Tabs.ContainsKey("t1") && f.Tabs["t1"].NavCompletes >= 1, 20000)) return "tab t1 did not load";
                if (await PageGot(d => Is(d, "appOpened", "id", "t1"), 3000) == null) return "no appOpened";
                AppTab t = f.Tabs["t1"];
                if (t.NavStarts != 1) return "navigations " + t.NavStarts;
                if (!t.View.Visible || f.ShownTab != "t1") return "not shown";
                Rectangle want = new Rectangle(f.MainView.Left + 10, f.MainView.Top + 20, 300, 200);
                if (t.View.Bounds != want) return "bounds " + t.View.Bounds + " want " + want;
                Dictionary<string, object> apps = await PageGot(d => Is(d, "apps", "shown", "t1") && Json.Arr(d, "tabs") != null &&
                    Json.Arr(d, "tabs").Any(x => Json.Str(x as Dictionary<string, object>, "id") == "t1" && Json.Bool(x as Dictionary<string, object>, "active")), 3000);
                if (apps == null) return "no apps event with t1 active";
                // the layout follows a new content rectangle (the page resized)
                await PageSend(Json.Obj("cmd", "contentRect", "x", 0, "y", 40, "w", 400, "h", 300, "dpr", 1));
                want = new Rectangle(f.MainView.Left, f.MainView.Top + 40, 400, 300);
                if (!await Until(() => t.View.Bounds == want, 3000)) return "relayout " + t.View.Bounds + " want " + want;
                return null;
            });
            await Step("tab_switch_without_reload", async delegate
            {
                AppTab t1 = f.Tabs["t1"];
                await Eval(t1.View, "window.__stamp='X123';1");
                await PageSend(Json.Obj("cmd", "openApp", "id", "t2", "url", _hub + "apps/b.html", "title", "B", "show", false));
                if (!await Until(() => f.Tabs.ContainsKey("t2") && f.Tabs["t2"].NavCompletes >= 1, 20000)) return "tab t2 did not load";
                await PageSend(Json.Obj("cmd", "showApp", "id", "t2"));
                if (!await Until(() => f.ShownTab == "t2", 3000)) return "t2 not shown";
                if (t1.View.Visible || !f.Tabs["t2"].View.Visible) return "visibility after showing t2";
                await PageSend(Json.Obj("cmd", "showApp", "id", "t1"));
                if (!await Until(() => f.ShownTab == "t1", 3000)) return "t1 not shown again";
                string stamp = Json.Parse(await Eval(t1.View, "window.__stamp||''") ?? "null") as string;
                if (stamp != "X123") return "t1 was reloaded (stamp '" + stamp + "')";
                if (t1.NavStarts != 1) return "t1 navigations " + t1.NavStarts;
                if (_http.Count("/apps/a.html") != 1) return "a.html served " + _http.Count("/apps/a.html") + " times";
                await PageSend(Json.Obj("cmd", "showApp", "id", null));
                if (!await Until(() => f.ShownTab == null && !t1.View.Visible, 3000)) return "showApp null did not hide the tabs";
                await PageSend(Json.Obj("cmd", "showApp", "id", "t1"));
                return null;
            });
            await Step("new_window_stays_in_app", async delegate
            {
                AppTab t1 = f.Tabs["t1"];
                int before = f.Tabs.Count;
                await Eval(t1.View, "window.open('/apps/popup.html');1");
                if (!await Until(() => f.Tabs.Values.Any(t => t.Origin == "newWindow" && t.NavCompletes >= 1), 15000))
                    return "no in-app tab for window.open";
                AppTab nt = f.Tabs.Values.First(t => t.Origin == "newWindow");
                if (nt.Opener != "t1" || nt.Url.IndexOf("popup.html", StringComparison.Ordinal) < 0) return "new tab " + nt.Opener + " " + nt.Url;
                if (await PageGot(d => Is(d, "appOpened", "origin", "newWindow"), 3000) == null) return "page not told";
                return null;
            });
            await Step("external_link_stays_in_app", async delegate
            {
                string ext = "http://localhost:" + _port.ToString(CultureInfo.InvariantCulture) + "/apps/ext.html";
                await Eval(f.MainView, "location.href=" + Json.Write(ext) + ";1");
                if (!await Until(() => f.Tabs.Values.Any(t => t.Origin == "external" && t.NavCompletes >= 1), 15000)) return "no in-app tab for the external link";
                await Task.Delay(4000);                       // longer than a failed-page retry would take
                string src = f.MainView.CoreWebView2.Source;
                if (!src.StartsWith(_hub + "app/")) return "the app's UI navigated away to " + src;
                if (_http.Count("/app/") != 1) return "/app/ reloaded";
                if (f.OfflineShown || !f.MainNavOk) return "the stopped link was taken for a hub failure";
                // the page asks for another site explicitly: also an in-app tab, and the request is answered
                int before = f.Tabs.Values.Count(t => t.Origin == "external");
                await PageSend(Json.Obj("cmd", "openExternal", "reqId", "x1", "url", ext + "?again=1", "title", "Ext"));
                if (await PageGot(d => Is(d, "result", "reqId", "x1") && Json.Bool(d, "ok"), 5000) == null) return "openExternal not answered";
                if (!await Until(() => f.Tabs.Values.Count(t => t.Origin == "external") == before + 1, 10000)) return "openExternal made no tab";
                await PageSend(Json.Obj("cmd", "openExternal", "reqId", "x2", "url", "file:///C:/Windows/win.ini"));
                if (await PageGot(d => Is(d, "result", "reqId", "x2") && !Json.Bool(d, "ok", true), 5000) == null) return "a file: url was accepted";
                await PageSend(Json.Obj("cmd", "showApp", "id", "t1"));
                return null;
            });
            await Step("download_with_save_dialog", async delegate
            {
                AppTab t1 = f.Tabs["t1"];
                await Eval(t1.View, "var a=document.createElement('a');a.href='/dl/file.txt';a.download='';document.body.appendChild(a);a.click();1");
                string target = Path.Combine(_root, "downloads", "saved-selftest-download.txt");
                if (!await Until(() => File.Exists(target) && new FileInfo(target).Length > 0, 20000))
                    return "file not saved (suggested '" + _suggested + "')";
                if (_suggested == null || Path.GetFileName(_suggested) != "selftest-download.txt") return "suggested name " + _suggested;
                if (!File.ReadAllText(target).StartsWith("Home Cloud selftest download")) return "content";
                if (await PageGot(d => Is(d, "download", "state", "completed"), 10000) == null) return "no completed event";
                return null;
            });
            await Step("agent_status_and_tray", async delegate
            {
                WriteStatus(0, "syncing", "Uploading 3 files");
                if (await PageGot(d => Is(d, "agent", null, null) && Json.Str(Json.Dict(d, "status"), "state") == "syncing" && Json.Bool(d, "fresh"), 8000) == null)
                    return "page did not get the agent status";
                if (!await Until(() => f.Tray.IconKey == "up:40", 5000)) return "tray icon " + f.Tray.IconKey;
                if (!f.Tray.TooltipText.StartsWith("Uploading 3 files - 2.9 MB left - 40%")) return "tooltip " + f.Tray.TooltipText;
                if (!await Until(() => File.Exists(Path.Combine(_data, "shown.json")) &&
                    File.ReadAllText(Path.Combine(_data, "shown.json")).Contains("m-selftest1"), 5000)) return "notification not shown/remembered";
                if (f.Tray.LastBalloonTitle != "Home Cloud needs you") return "balloon title " + f.Tray.LastBalloonTitle;
                int shownBefore = f.Tray.BalloonCount;
                WriteStatus(0, "syncing", "Uploading 3 files", "x");        // same notification again: no second pop-up
                await Task.Delay(2600);
                if (f.Tray.BalloonCount != shownBefore) return "the same notification popped up twice";
                // a page pop-up (the page asks while the window is hidden or an app tab is in front)
                await PageSend(Json.Obj("cmd", "notify", "title", "Claude answered", "text", "(self-test)", "feature", "claude"));
                if (!await Until(() => f.Tray.LastBalloonTitle == "Claude answered", 3000)) return "page notify not shown";
                return null;
            });
            await Step("tray_menu", async delegate
            {
                await ClearEvents();
                string[] t = f.Tray.MenuTexts();
                foreach (string w in new string[] { "Open Home Cloud", "Show sync progress", "Pause sync", "Quit Home Cloud" })
                    if (!t.Contains(w)) return "menu has no \"" + w + "\": " + string.Join(" | ", t);
                // Pause sync -> a command for the agent; the agent reports "paused" -> the entry says Resume
                f.Tray.ClickMenu("pause");
                Dictionary<string, object> c = null;
                if (!await Until(() => (c = CmdFiles().FirstOrDefault(x => Json.Str(x, "action") == "pause")) != null, 3000))
                    return "Pause sent no command to the agent";
                File.Delete(Path.Combine(_cmdDir, Json.Str(c, "id") + ".json"));
                WriteStatus(0, "paused", "Sync is paused", null, true);
                if (!await Until(() => f.Tray.MenuTexts().Contains("Resume sync") && f.Tray.IconKey == "paused", 5000))
                    return "paused state not shown: " + string.Join(" | ", f.Tray.MenuTexts()) + " icon " + f.Tray.IconKey;
                f.Tray.ClickMenu("pause");
                if (!await Until(() => (c = CmdFiles().FirstOrDefault(x => Json.Str(x, "action") == "resume")) != null, 3000))
                    return "Resume sent no command to the agent";
                File.Delete(Path.Combine(_cmdDir, Json.Str(c, "id") + ".json"));
                WriteStatus(0, "syncing", "Uploading 3 files", "x");
                // Show sync progress -> the window comes back on the Files page's progress view, over any app tab
                await PageSend(Json.Obj("cmd", "showApp", "id", "t1"));
                await Until(() => f.ShownTab == "t1", 3000);
                f.HideToTray();
                f.Tray.ClickMenu("progress");
                if (await PageGot(d => Is(d, "navigate", "feature", "files") && Json.Str(Json.Dict(d, "params"), "view") == "progress", 5000) == null)
                    return "no navigate to the progress view";
                if (!f.Visible) return "the window did not come back";
                if (f.ShownTab != null) return "an app tab stayed over the progress view";
                await PageSend(Json.Obj("cmd", "showApp", "id", "t1"));
                await Until(() => f.ShownTab == "t1", 3000);
                return null;
            });
            await Step("agent_command_round_trip", async delegate
            {
                string sha = new string('A', 64);
                await PageSend(Json.Obj("cmd", "openFile", "reqId", "r1", "folder", "files", "path", "Docs/a b.txt", "sha256", sha, "size", 12));
                Dictionary<string, object> cmd = null;
                if (!await Until(() => (cmd = CmdFiles().FirstOrDefault(c => Json.Str(c, "action") == "open")) != null, 5000)) return "no command file";
                Dictionary<string, object> args = Json.Dict(cmd, "args");
                if (Json.Str(args, "folder") != "files" || Json.Str(args, "path") != "Docs/a b.txt" || Json.Str(args, "with") != "default" ||
                    Json.Str(args, "sha256") != sha || Json.Long(args, "size") != 12)
                    return "args " + Json.Write(args);
                if (Json.Long(cmd, "schema") != 1 || Json.Str(cmd, "from") != "app" || Json.Long(cmd, "timeout_s") <= 0) return "fields " + Json.Write(cmd);
                if (Json.Str(cmd, "op") != "open" || Json.Str(cmd, "req") != "r1") return "op/req " + Json.Write(cmd);
                if (await PageGot(d => Is(d, "queued", "reqId", "r1"), 3000) == null) return "no queued event";
                string id = Json.Str(cmd, "id");
                Json.WriteFileAtomic(Path.Combine(_cmdDir, id + ".progress.json"), Json.Obj("pct", 50, "text", "Downloading"));
                if (await PageGot(d => Is(d, "progress", "reqId", "r1") && Json.Long(d, "pct") == 50, 5000) == null) return "no progress event";
                Json.WriteFileAtomic(Path.Combine(_cmdDir, id + ".result.json"), Json.Obj("id", id, "ok", true, "data", Json.Obj("opened", true)));
                if (await PageGot(d => Is(d, "result", "reqId", "r1") && Json.Bool(d, "ok"), 5000) == null) return "no result event";
                if (!await Until(() => !File.Exists(Path.Combine(_cmdDir, id + ".result.json")), 3000)) return "result file not removed";
                File.Delete(Path.Combine(_cmdDir, id + ".json"));
                return null;
            });
            await Step("pick_files_upload_command", async delegate
            {
                await PageSend(Json.Obj("cmd", "pickFiles", "reqId", "r3", "folder", "files", "dir", "Inbox"));
                Dictionary<string, object> cmd = null;
                if (!await Until(() => (cmd = CmdFiles().FirstOrDefault(c => Json.Str(c, "action") == "upload")) != null, 5000)) return "no upload command";
                Dictionary<string, object> args = Json.Dict(cmd, "args");
                object[] files = Json.Arr(args, "files");
                object[] names = Json.Arr(args, "names");
                if (Json.Str(args, "path") != "Inbox" || Json.Str(args, "dir") != "Inbox" || files == null || files.Length != 1 ||
                    !((string)files[0]).EndsWith("pick me.txt") || names == null || names.Length != 1 || (string)names[0] != "pick me.txt")
                    return "args " + Json.Write(args);
                string id = Json.Str(cmd, "id");
                Json.WriteFileAtomic(Path.Combine(_cmdDir, id + ".result.json"), Json.Obj("id", id, "ok", false, "error", "test"));
                if (await PageGot(d => Is(d, "result", "req", "r3") && !Json.Bool(d, "ok", true) && Json.Str(d, "error") == "test", 5000) == null) return "no result";
                File.Delete(Path.Combine(_cmdDir, id + ".json"));
                return null;
            });
            await Step("agent_not_running", async delegate
            {
                // the page's form: {cmd:"agent", reqId, op, ...args at the top level}
                WriteStatus(0, "idle", "All synced");
                await PageSend(Json.Obj("cmd", "agent", "reqId", "r4", "op", "free", "folder", "apps", "name", "Books"));
                Dictionary<string, object> c4 = null;
                if (!await Until(() => (c4 = CmdFiles().FirstOrDefault(c => Json.Str(c, "op") == "free")) != null, 5000)) return "no free command";
                Dictionary<string, object> a4 = Json.Dict(c4, "args");
                if (Json.Str(a4, "folder") != "apps" || Json.Str(a4, "name") != "Books" || a4.ContainsKey("cmd") || a4.ContainsKey("reqId"))
                    return "flat args " + Json.Write(a4);
                File.Delete(Path.Combine(_cmdDir, Json.Str(c4, "id") + ".json"));
                // the agent stops writing: the page hears "not fresh" although status.json did not change
                await ClearEvents();
                WriteStatus(AgentBridge.StaleSeconds - 3, "idle", "Stopping soon");
                if (await PageGot(x => Is(x, "agent", null, null) && Json.Bool(x, "fresh") &&
                    Json.Str(Json.Dict(x, "status"), "text") == "Stopping soon", 4000) == null) return "no fresh agent event";
                if (await PageGot(x => Is(x, "agent", null, null) && !Json.Bool(x, "fresh", true) &&
                    Json.Str(Json.Dict(x, "status"), "text") == "Stopping soon", 9000) == null) return "the page was not told the agent went quiet";
                // a stale status.json (agent stopped 100 s ago): a plain error, nothing written
                WriteStatus(100, "idle", "All synced");
                await PageSend(Json.Obj("cmd", "agent", "reqId", "r2", "op", "keep", "args", Json.Obj("folder", "files", "name", "Books")));
                Dictionary<string, object> d = await PageGot(x => Is(x, "result", "reqId", "r2"), 5000);
                if (d == null || Json.Bool(d, "ok") || (Json.Str(d, "error") ?? "").IndexOf("not running", StringComparison.Ordinal) < 0)
                    return "no clear error: " + Json.Write(d);
                if (CmdFiles().Any(c => Json.Str(c, "action") == "keep")) return "a command was written anyway";
                WriteStatus(0, "idle", "All synced");
                return null;
            });
            await Step("app_tabs_cannot_command_the_host", async delegate
            {
                await Eval(f.Tabs["t1"].View, "window.chrome.webview.postMessage({cmd:'agent',reqId:'evil',op:'free',args:{}});1");
                await Task.Delay(1500);
                if (CmdFiles().Any(c => Json.Str(c, "action") == "free")) return "an app tab wrote an agent command";
                if (await PageGot(d => Json.Str(d, "reqId") == "evil", 300) != null) return "the host answered an app tab";
                return null;
            });
            await Step("window_hidden_shown_signal", async delegate
            {
                await ClearEvents();
                f.HideToTray();
                if (await PageGot(d => Is(d, "visibility", null, null) && Json.Bool(d, "hidden") && !Json.Bool(d, "visible", true), 4000) == null)
                    return "no hidden event";
                Dictionary<string, object> pres = Json.ReadFile(f.Paths.PresenceFile);
                if (pres == null || Json.Bool(pres, "visible", true) || Json.Long(pres, "pid") != Process.GetCurrentProcess().Id)
                    return "presence file not updated";
                f.ShowFromTray();
                if (await PageGot(d => Is(d, "visibility", null, null) && Json.Bool(d, "visible") && !Json.Bool(d, "hidden", true), 4000) == null)
                    return "no shown event";
                return null;
            });
            await Step("quit_for_update_only_when_hidden", async delegate
            {
                string req = f.Updates.RequestFile;
                Json.WriteFileAtomic(req, Json.Obj("id", "u-selftest", "at", AgentBridge.UnixNow(), "by", "selftest", "restart", false));
                await Task.Delay(2600);
                if (f.QuitForUpdateHandled || !File.Exists(req)) return "acted while the window was visible";
                if (await PageGot(d => Is(d, "updatePending", "id", "u-selftest"), 2000) == null) return "page not told an update waits";
                f.HideToTray();
                if (!await Until(() => f.QuitForUpdateHandled, 5000)) return "not handled after hiding";
                if (File.Exists(req) || !File.Exists(f.Updates.AckFile)) return "request/ack files";
                f.ShowFromTray();
                return null;
            });
            await Step("second_start_hands_over", async delegate
            {
                await ClearEvents();
                string me = System.Reflection.Assembly.GetExecutingAssembly().Location;
                ProcessStartInfo psi = new ProcessStartInfo(me, "--instance " + _instance + " --data " +
                    Relauncher.Quote(Path.Combine(_root, "data2")) + " --open files");
                psi.UseShellExecute = false;
                psi.CreateNoWindow = true;
                Process p = Process.Start(psi);
                bool exited = await Task.Run(() => p.WaitForExit(15000));
                if (!exited) { try { p.Kill(); } catch (Exception) { } return "second start did not exit"; }
                if (p.ExitCode != 0) return "second start exit code " + p.ExitCode;
                if (await PageGot(d => Is(d, "navigate", "feature", "files"), 5000) == null) return "no navigate event";
                if (!f.ReceivedArgs.Contains("--open")) return "arguments not received";
                if (Directory.Exists(Path.Combine(_root, "data2", "WebView2"))) return "the second start created its own window";
                return null;
            });
            await Step("own_window_for_an_app", async delegate
            {
                // the page's form: openApp with newWindow (the tab's url is taken over when none is given)
                await PageSend(Json.Obj("cmd", "openApp", "id", "t2", "url", "", "title", "B", "newWindow", true));
                if (!await Until(() => f.Windows.ContainsKey("t2") && f.Windows["t2"].Loaded, 15000)) return "own window did not load";
                if (f.Windows["t2"].NavStarts != 1) return "own window navigations " + f.Windows["t2"].NavStarts;
                if (f.Tabs.ContainsKey("t2")) return "tab t2 still open next to its own window";
                if (await PageGot(d => Is(d, "appWindow", "id", "t2") && Json.Bool(d, "open"), 3000) == null) return "no appWindow open";
                f.Windows["t2"].Close();
                if (await PageGot(d => Is(d, "appWindow", "id", "t2") && !Json.Bool(d, "open", true), 5000) == null) return "no appWindow closed";
                return null;
            });
            await Step("close_app_tab", async delegate
            {
                await PageSend(Json.Obj("cmd", "closeApp", "id", "t1"));
                if (await PageGot(d => Is(d, "appClosed", "id", "t1"), 3000) == null) return "no appClosed";
                if (f.Tabs.ContainsKey("t1")) return "tab still there";
                return null;
            });
            await Step("offline_and_back_without_reload", async delegate
            {
                _http.Stop();
                for (int i = 0; i < 4 && !f.OfflineShown; i++)
                {
                    f.ProbeNow();
                    await Until(() => f.ProbeFails > i, 8000);
                }
                if (!await Until(() => f.OfflineShown && f.OfflineView.Visible, 8000)) return "offline page not shown when the hub went away";
                if (await PageGot(d => Is(d, "hub", null, null) && !Json.Bool(d, "online", true), 3000) == null) return "page not told";
                _http.Start();
                f.ProbeNow();
                if (!await Until(() => !f.OfflineShown && !f.OfflineView.Visible, 15000)) return "did not switch back";
                if (_http.Count("/app/") != 1) return "the UI was reloaded (" + _http.Count("/app/") + ")";
                return null;
            });
            if (!string.IsNullOrEmpty(_o.SelfTestTrayUrl))
            {
                await Step("server_tray_contract", async delegate
                {
                    using (HubClient h = new HubClient(_o.SelfTestTrayUrl.EndsWith("/") ? _o.SelfTestTrayUrl : _o.SelfTestTrayUrl + "/", false))
                    {
                        HubProbe r = await h.GetJson("api/app/tray", 15000);
                        if (!r.Ok) return "GET api/app/tray: " + r.Error;
                        if (Json.Str(r.Body, "state") == null || Json.Arr(r.Body, "notify") == null || Json.Dict(r.Body, "progress") == null)
                            return "shape " + Json.Write(r.Body);
                        TrayView v = TrayArt.Compute(Json.Str(r.Body, "state"), Json.Str(r.Body, "text"), Json.Dict(r.Body, "progress"), true);
                        if (!TrayArt.IsValidIconKey(v.Icon)) return "icon " + v.Icon;
                        HubProbe hi = await h.GetJson("api/app/host-info", 15000);
                        if (!hi.Ok || Json.Dict(hi.Body, "roots") == null) return "host-info: " + hi.Error;
                        return null;
                    }
                });
            }
        }
    }
}
