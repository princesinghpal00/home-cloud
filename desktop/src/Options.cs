// Home Cloud desktop app - command line options (C# 5, .NET Framework 4.8).
using System;
using System.Collections.Generic;

namespace HomeCloud
{
    /// <summary>
    /// Command line of "Home Cloud.exe". Everything is optional; the normal start is no arguments (window) or --tray.
    ///   --tray                 start hidden in the notification area (used at logon and after an update)
    ///   --open SECTION         show the window and open a section of the UI (home, files, apps, claude, ...)
    ///   --hub URL              hub address (default: from client.json on a PC, http://127.0.0.1:8790/ on the server)
    ///   --ui-path PATH         UI path under the hub (default "app/")
    ///   --server               server mode even if a client.json exists
    ///   --data DIR             app data folder (WebView2 profile, window placement, log)
    ///   --state DIR            state folder (presence app.json, appctl\ control files)
    ///   --agent-home DIR       the PC agent's folder (client.json, state\status.json, state\cmd\)
    ///   --instance NAME        suffix for the single-instance mutex and hand-off window (tests)
    ///   --devtools             allow the WebView2 developer tools
    ///   --selftest             run the self-test and exit 0 (all good) / 1 (a check failed) / 2 (crashed or timed out)
    ///   --selftest-port N      port of the self-test's own local web server (default 19341)
    ///   --selftest-out FILE    write the self-test results as JSON
    ///   --selftest-tray-url U  also fetch U + "api/app/tray" (a real test hub) and check its shape
    ///   --relaunch ...         internal: wait for --wait-pid, then start --exe (used after an update)
    /// </summary>
    public sealed class Options
    {
        public bool Tray;
        public bool UseTray;              // --with-tray (or --tray): keep an icon by the clock; default: a plain window that closes
        public string Open;
        public string Hub;
        public string UiPath = "app/";
        public bool Server;
        public string Data;
        public string State;
        public string AgentHome;
        public string Instance;
        public bool DevTools;
        public bool SelfTest;
        public int SelfTestPort = 19341;
        public string SelfTestOut;
        public string SelfTestTrayUrl;
        public bool Relaunch;
        public int WaitPid;
        public string Exe;
        public string Stamp;
        public string ExpectSha;
        public int TimeoutS = 600;
        public string LaunchArgs = "--tray";
        public List<string> Raw = new List<string>();
        public List<string> Unknown = new List<string>();

        public static Options Parse(string[] args)
        {
            Options o = new Options();
            if (args == null) return o;
            o.Raw.AddRange(args);
            for (int i = 0; i < args.Length; i++)
            {
                string a = args[i] ?? "";
                string val = null;
                int eq = a.IndexOf('=');
                string key = a;
                if (a.StartsWith("--") && eq > 2)
                {
                    key = a.Substring(0, eq);
                    val = a.Substring(eq + 1);
                }
                switch (key.ToLowerInvariant())
                {
                    case "--tray": o.Tray = true; o.UseTray = true; break;
                    case "--with-tray": o.UseTray = true; break;
                    case "--server": o.Server = true; break;
                    case "--devtools": o.DevTools = true; break;
                    case "--selftest": o.SelfTest = true; break;
                    case "--relaunch": o.Relaunch = true; break;
                    case "--open": o.Open = Next(args, ref i, val); break;
                    case "--hub": o.Hub = Next(args, ref i, val); break;
                    case "--ui-path": o.UiPath = Next(args, ref i, val) ?? "app/"; break;
                    case "--data": o.Data = Next(args, ref i, val); break;
                    case "--state": o.State = Next(args, ref i, val); break;
                    case "--agent-home": o.AgentHome = Next(args, ref i, val); break;
                    case "--instance": o.Instance = Next(args, ref i, val); break;
                    case "--selftest-port": o.SelfTestPort = ToInt(Next(args, ref i, val), 19341); break;
                    case "--selftest-out": o.SelfTestOut = Next(args, ref i, val); break;
                    case "--selftest-tray-url": o.SelfTestTrayUrl = Next(args, ref i, val); break;
                    case "--wait-pid": o.WaitPid = ToInt(Next(args, ref i, val), 0); break;
                    case "--exe": o.Exe = Next(args, ref i, val); break;
                    case "--stamp": o.Stamp = Next(args, ref i, val); break;
                    case "--expect-sha": o.ExpectSha = Next(args, ref i, val); break;
                    case "--timeout": o.TimeoutS = ToInt(Next(args, ref i, val), 600); break;
                    case "--args": o.LaunchArgs = Next(args, ref i, val) ?? ""; break;
                    default: o.Unknown.Add(a); break;
                }
            }
            if (o.Instance != null && !IsSafeName(o.Instance)) o.Instance = null;
            return o;
        }

        static string Next(string[] args, ref int i, string val)
        {
            if (val != null) return val;
            if (i + 1 < args.Length) { i++; return args[i]; }
            return null;
        }

        static int ToInt(string s, int def)
        {
            int v;
            return int.TryParse(s, out v) ? v : def;
        }

        public static bool IsSafeName(string s)
        {
            if (string.IsNullOrEmpty(s) || s.Length > 40) return false;
            foreach (char c in s)
            {
                if (!(char.IsLetterOrDigit(c) || c == '-' || c == '_' || c == '.')) return false;
            }
            return true;
        }

        public string MutexName
        {
            get { return Instance == null ? @"Local\HomeCloudApp" : @"Local\HomeCloudApp-" + Instance; }
        }

        public string IpcName
        {
            get { return Instance == null ? "HomeCloudApp.IPC" : "HomeCloudApp.IPC." + Instance; }
        }
    }
}
