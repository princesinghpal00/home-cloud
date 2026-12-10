// Home Cloud desktop app - presence file, "quit-for-update" control file and the relauncher (v2 H14.6).
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Threading;

namespace HomeCloud
{
    /// <summary>state\app\presence.json: {"schema","pid","exe","version","mode","visible","started","at"} so the installer
    /// (hub on the server, agent on a PC) can tell whether the app runs and whether its window is open.</summary>
    public static class Presence
    {
        public static void Write(string file, bool visible, string mode, double started)
        {
            try
            {
                Json.WriteFileAtomic(file, Json.Obj("schema", 1, "pid", Process.GetCurrentProcess().Id,
                    "exe", System.Reflection.Assembly.GetExecutingAssembly().Location, "version", Program.Version,
                    "mode", mode, "visible", visible, "started", Math.Round(started, 3),
                    "at", Math.Round(AgentBridge.UnixNow(), 3)));
            }
            catch (Exception e) { Log.Write("presence not written: {0}", e.Message); }
        }

        public static void Remove(string file)
        {
            Dictionary<string, object> d = Json.ReadFile(file);
            if (d != null && Json.Long(d, "pid") == Process.GetCurrentProcess().Id) Json.TryDelete(file);
        }
    }

    /// <summary>
    /// state\app\quit-for-update.json {"id","at","by","restart":bool,"sha256"?,"stamp"?,"exe"?,"reason"?}. Honoured ONLY while
    /// the window is hidden (tray) - never while the owner looks at the window. The app writes
    /// quit-for-update.ack.json {"id","pid","at","restart"} and deletes the request before it exits.
    /// </summary>
    public sealed class ControlWatcher
    {
        public readonly string Dir;
        public string AnnouncedId;

        public ControlWatcher(string dir) { Dir = dir; }

        public string RequestFile { get { return Path.Combine(Dir, "quit-for-update.json"); } }
        public string AckFile { get { return Path.Combine(Dir, "quit-for-update.ack.json"); } }

        public Dictionary<string, object> Pending()
        {
            if (!File.Exists(RequestFile)) return null;
            Dictionary<string, object> d = Json.ReadFile(RequestFile);
            if (d == null) return null;
            if (string.IsNullOrEmpty(Json.Str(d, "id"))) d["id"] = "update";
            return d;
        }

        public void Acknowledge(Dictionary<string, object> req)
        {
            try
            {
                Json.WriteFileAtomic(AckFile, Json.Obj("id", Json.Str(req, "id"), "pid", Process.GetCurrentProcess().Id,
                    "at", Math.Round(AgentBridge.UnixNow(), 3), "restart", Json.Bool(req, "restart")));
            }
            catch (Exception e) { Log.Write("update ack not written: {0}", e.Message); }
            Json.TryDelete(RequestFile);
        }
    }

    /// <summary>
    /// After an update the app may be restarted by a small copy of itself (the installed files are being replaced, so
    /// it cannot run from the install folder): "HomeCloudRelaunch.exe --relaunch --wait-pid N --exe X [--stamp F
    /// --expect-sha S] [--timeout T] [--args A]". It waits for the old app to exit, then (optional) until the
    /// installer's package.json shows the new sha256, then starts X with A. This path never loads WebView2.
    /// </summary>
    public static class Relauncher
    {
        public static bool Spawn(string dataDir, string exe, string stamp, string expectSha, string args)
        {
            try
            {
                string dir = Path.Combine(dataDir, "relaunch");
                Directory.CreateDirectory(dir);
                string me = System.Reflection.Assembly.GetExecutingAssembly().Location;
                string copy = Path.Combine(dir, "HomeCloudRelaunch.exe");
                try { File.Copy(me, copy, true); }
                catch (IOException)
                {
                    copy = Path.Combine(dir, "HomeCloudRelaunch-" + Guid.NewGuid().ToString("N").Substring(0, 8) + ".exe");
                    File.Copy(me, copy, true);
                }
                string cmd = "--relaunch --wait-pid " + Process.GetCurrentProcess().Id + " --exe " + Quote(exe) +
                    " --data " + Quote(dataDir) + " --timeout 600 --args " + Quote(args ?? "--tray");
                if (!string.IsNullOrEmpty(stamp) && !string.IsNullOrEmpty(expectSha))
                    cmd += " --stamp " + Quote(stamp) + " --expect-sha " + Quote(expectSha);
                ProcessStartInfo psi = new ProcessStartInfo(copy, cmd);
                psi.UseShellExecute = false;
                psi.CreateNoWindow = true;
                psi.WorkingDirectory = dir;
                Process.Start(psi);
                Log.Write("relauncher started for {0}", exe);
                return true;
            }
            catch (Exception e)
            {
                Log.Write("relauncher could not start: {0}", e.Message);
                return false;
            }
        }

        public static string Quote(string s)
        {
            // CommandLineToArgvW rules: a final backslash run is doubled before the closing quote.
            if (s == null) s = "";
            if (s.Length > 0 && s.IndexOfAny(new char[] { ' ', '\t', '"' }) < 0) return s;
            System.Text.StringBuilder b = new System.Text.StringBuilder("\"");
            int bs = 0;
            foreach (char c in s)
            {
                if (c == '\\') { bs++; continue; }
                if (c == '"') { b.Append('\\', bs * 2 + 1); b.Append('"'); bs = 0; continue; }
                b.Append('\\', bs); bs = 0; b.Append(c);
            }
            b.Append('\\', bs * 2);
            b.Append('"');
            return b.ToString();
        }

        public static int Run(Options o)
        {
            if (!string.IsNullOrEmpty(o.Data)) Log.Init(Path.Combine(o.Data, "relaunch.log"));
            Log.Write("relaunch: waiting for pid {0}, then {1}", o.WaitPid, o.Exe);
            if (string.IsNullOrEmpty(o.Exe)) return 2;
            if (o.WaitPid > 0)
            {
                try
                {
                    Process p = Process.GetProcessById(o.WaitPid);
                    if (!p.WaitForExit(60000)) { Log.Write("relaunch: pid {0} still runs; not starting a second copy", o.WaitPid); return 3; }
                }
                catch (ArgumentException) { }          // already gone
                catch (InvalidOperationException) { }
            }
            DateTime end = DateTime.UtcNow.AddSeconds(Math.Max(1, o.TimeoutS));
            if (!string.IsNullOrEmpty(o.Stamp) && !string.IsNullOrEmpty(o.ExpectSha))
            {
                while (DateTime.UtcNow < end)
                {
                    Dictionary<string, object> st = Json.ReadFile(o.Stamp);
                    if (st != null && string.Equals(Json.Str(st, "sha256"), o.ExpectSha, StringComparison.OrdinalIgnoreCase)) break;
                    Thread.Sleep(1000);
                }
            }
            for (int i = 0; i < 30 && !File.Exists(o.Exe); i++) Thread.Sleep(1000);
            if (!File.Exists(o.Exe)) { Log.Write("relaunch: {0} is missing", o.Exe); return 4; }
            try
            {
                ProcessStartInfo psi = new ProcessStartInfo(o.Exe, o.LaunchArgs ?? "");
                psi.UseShellExecute = false;
                psi.WorkingDirectory = Path.GetDirectoryName(o.Exe);
                Process.Start(psi);
                Log.Write("relaunch: started {0} {1}", o.Exe, o.LaunchArgs);
                return 0;
            }
            catch (Exception e)
            {
                Log.Write("relaunch: could not start {0}: {1}", o.Exe, e.Message);
                return 5;
            }
        }
    }
}
