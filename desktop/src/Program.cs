// Home Cloud desktop app - entry point (v2 H14). C# 5 / .NET Framework 4.8, built with csc.exe (desktop\build.ps1).
using System;
using System.Drawing;
using System.IO;
using System.Reflection;
using System.Runtime.CompilerServices;
using System.Text;
using System.Threading;
using System.Windows.Forms;

[assembly: AssemblyTitle("Home Cloud")]
[assembly: AssemblyProduct("Home Cloud")]
[assembly: AssemblyDescription("Home Cloud - your home server, files, apps and Claude in one window")]
[assembly: AssemblyCompany("Home Cloud")]
[assembly: AssemblyVersion(HomeCloud.Program.Version)]
[assembly: AssemblyFileVersion(HomeCloud.Program.Version)]
[assembly: AssemblyInformationalVersion(HomeCloud.Program.Version)]

namespace HomeCloud
{
    public static class Program
    {
        public const string Version = "2.0.0";

        [STAThread]
        public static int Main(string[] args)
        {
            Options o = Options.Parse(args);
            if (o.Relaunch) return Relauncher.Run(o);          // never touches WebView2 (runs from a copy without the DLLs)
            Native.TrySetDpiAwareness();
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            Application.SetUnhandledExceptionMode(UnhandledExceptionMode.CatchException);
            if (o.SelfTest) return RunSelfTest(o);
            return RunApp(o, args);
        }

        [MethodImpl(MethodImplOptions.NoInlining)]
        static int RunSelfTest(Options o) { return SelfTest.Run(o); }

        [MethodImpl(MethodImplOptions.NoInlining)]
        static int RunApp(Options o, string[] args)
        {
            bool created;
            using (Mutex mutex = new Mutex(true, o.MutexName, out created))
            {
                if (!created)
                {
                    // a second start: hand the arguments to the running app (it comes to the front) and leave
                    bool ok = Native.HandOff(o.IpcName, Json.Write(args ?? new string[0]), 8000);
                    return ok ? 0 : 1;
                }
                try { return RunOwner(o); }
                finally { mutex.ReleaseMutex(); }
            }
        }

        [MethodImpl(MethodImplOptions.NoInlining)]
        static int RunOwner(Options o)
        {
            AppPaths p = AppPaths.Resolve(o);
            Directory.CreateDirectory(p.Data);
            Log.Init(Path.Combine(p.Data, "app.log"));
            Log.Write("start {0} mode={1} hub={2} tray={3}", Version, p.Mode, p.HubBase, o.Tray);
            Application.ThreadException += delegate(object s, ThreadExceptionEventArgs e) { Log.Write("error: {0}", e.Exception); };
            AppDomain.CurrentDomain.UnhandledException += delegate(object s, UnhandledExceptionEventArgs e) { Log.Write("fatal: {0}", e.ExceptionObject); };
            ApplicationContext ctx = new ApplicationContext();
            using (MainForm form = new MainForm(o, p, false))
            using (IpcWindow ipc = new IpcWindow(o.IpcName))
            {
                ipc.Received += delegate(string payload) { form.BeginInvoke((Action)delegate { form.HandleArgs(payload); }); };
                form.QuitRequested += delegate { ctx.ExitThread(); };
                form.Start(o.UseTray);
                if (!o.Tray) form.ShowFromTray();
                if (o.Open != null) form.NavigateSection(TrayController.SectionFromUrl("#" + o.Open.ToLowerInvariant()), null);
                Application.Run(ctx);
            }
            Log.Write("exit");
            return 0;
        }

        static Icon _icon;

        public static Icon AppIcon()
        {
            if (_icon != null) return _icon;
            using (Stream s = Assembly.GetExecutingAssembly().GetManifestResourceStream("HomeCloud.HomeCloud.ico"))
            {
                if (s == null) return null;
                _icon = new Icon(s);
            }
            return _icon;
        }

        public static string OfflineHtml()
        {
            using (Stream s = Assembly.GetExecutingAssembly().GetManifestResourceStream("HomeCloud.offline.html"))
            {
                if (s == null) return "<!DOCTYPE html><html><body style=\"background:#0d1117;color:#e6edf3\">Home Cloud is offline.</body></html>";
                using (StreamReader r = new StreamReader(s, Encoding.UTF8)) return r.ReadToEnd();
            }
        }
    }
}
