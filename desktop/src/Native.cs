// Home Cloud desktop app - Win32 calls (dark title bar, DPI, single-instance hand-off, known folders).
using System;
using System.Runtime.InteropServices;
using System.Text;
using System.Windows.Forms;

namespace HomeCloud
{
    public static class Native
    {
        public const int WM_COPYDATA = 0x004A;
        public const int SW_RESTORE = 9;
        public const int ASFW_ANY = -1;
        public static readonly IntPtr HWND_MESSAGE = new IntPtr(-3);
        public const int DWMWA_USE_IMMERSIVE_DARK_MODE = 20;
        public const int DWMWA_USE_IMMERSIVE_DARK_MODE_OLD = 19;
        public const uint SMTO_ABORTIFHUNG = 0x0002;
        public const int COPYDATA_MAGIC = 0x48434150;   // "HCAP"

        [StructLayout(LayoutKind.Sequential)]
        public struct COPYDATASTRUCT
        {
            public IntPtr dwData;
            public int cbData;
            public IntPtr lpData;
        }

        [StructLayout(LayoutKind.Sequential)]
        public struct FLASHWINFO
        {
            public uint cbSize;
            public IntPtr hwnd;
            public uint dwFlags;
            public uint uCount;
            public uint dwTimeout;
        }

        [DllImport("dwmapi.dll")]
        static extern int DwmSetWindowAttribute(IntPtr hwnd, int attr, ref int value, int size);

        [DllImport("user32.dll", SetLastError = true)]
        static extern bool SetProcessDpiAwarenessContext(IntPtr value);

        [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        public static extern IntPtr FindWindowEx(IntPtr parent, IntPtr childAfter, string cls, string window);

        [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        public static extern IntPtr SendMessageTimeout(IntPtr hWnd, int msg, IntPtr wParam, ref COPYDATASTRUCT lParam,
            uint flags, uint timeout, out IntPtr result);

        [DllImport("user32.dll")]
        public static extern bool AllowSetForegroundWindow(int pid);

        [DllImport("user32.dll")]
        public static extern bool SetForegroundWindow(IntPtr hwnd);

        [DllImport("user32.dll")]
        public static extern bool ShowWindow(IntPtr hwnd, int cmd);

        [DllImport("user32.dll")]
        public static extern bool FlashWindowEx(ref FLASHWINFO info);

        [DllImport("shell32.dll", CharSet = CharSet.Unicode)]
        static extern int SHGetKnownFolderPath([MarshalAs(UnmanagedType.LPStruct)] Guid id, uint flags, IntPtr token,
            out IntPtr path);

        public static readonly Guid FOLDERID_Downloads = new Guid("374DE290-123F-4565-9164-39C4925E467B");

        /// <summary>Immersive dark title bar: attribute 20 (Windows 10 20H1+ / 11), fallback 19. Returns the attribute
        /// that worked, or 0.</summary>
        public static int SetDarkTitleBar(IntPtr hwnd, bool dark)
        {
            int v = dark ? 1 : 0;
            try
            {
                if (DwmSetWindowAttribute(hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE, ref v, 4) == 0) return DWMWA_USE_IMMERSIVE_DARK_MODE;
                if (DwmSetWindowAttribute(hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE_OLD, ref v, 4) == 0) return DWMWA_USE_IMMERSIVE_DARK_MODE_OLD;
            }
            catch (Exception) { }
            return 0;
        }

        /// <summary>Per-monitor v2 DPI awareness before the first window (sharp text on high-DPI screens).</summary>
        public static void TrySetDpiAwareness()
        {
            try { SetProcessDpiAwarenessContext(new IntPtr(-4)); }
            catch (Exception) { }
        }

        public static string DownloadsFolder()
        {
            try
            {
                IntPtr p;
                if (SHGetKnownFolderPath(FOLDERID_Downloads, 0, IntPtr.Zero, out p) == 0)
                {
                    string s = Marshal.PtrToStringUni(p);
                    Marshal.FreeCoTaskMem(p);
                    if (!string.IsNullOrEmpty(s)) return s;
                }
            }
            catch (Exception) { }
            return Environment.GetFolderPath(Environment.SpecialFolder.UserProfile);
        }

        public static void Flash(IntPtr hwnd)
        {
            FLASHWINFO fi = new FLASHWINFO();
            fi.cbSize = (uint)Marshal.SizeOf(typeof(FLASHWINFO));
            fi.hwnd = hwnd;
            fi.dwFlags = 0x3 | 0xC;     // FLASHW_ALL | FLASHW_TIMERNOFG
            fi.uCount = 3;
            fi.dwTimeout = 0;
            try { FlashWindowEx(ref fi); }
            catch (Exception) { }
        }

        /// <summary>Sends the arguments of a second start to the running instance's hidden message window.</summary>
        public static bool HandOff(string ipcName, string payload, int waitMs)
        {
            DateTime end = DateTime.UtcNow.AddMilliseconds(waitMs);
            while (true)
            {
                IntPtr hwnd = FindWindowEx(HWND_MESSAGE, IntPtr.Zero, null, ipcName);
                if (hwnd != IntPtr.Zero)
                {
                    AllowSetForegroundWindow(ASFW_ANY);
                    byte[] bytes = Encoding.Unicode.GetBytes(payload + "\0");
                    IntPtr mem = Marshal.AllocHGlobal(bytes.Length);
                    try
                    {
                        Marshal.Copy(bytes, 0, mem, bytes.Length);
                        COPYDATASTRUCT cds = new COPYDATASTRUCT();
                        cds.dwData = new IntPtr(COPYDATA_MAGIC);
                        cds.cbData = bytes.Length;
                        cds.lpData = mem;
                        IntPtr result;
                        IntPtr ok = SendMessageTimeout(hwnd, WM_COPYDATA, IntPtr.Zero, ref cds, SMTO_ABORTIFHUNG, 5000, out result);
                        if (ok != IntPtr.Zero && result == new IntPtr(1)) return true;
                    }
                    finally { Marshal.FreeHGlobal(mem); }
                }
                if (DateTime.UtcNow >= end) return false;
                System.Threading.Thread.Sleep(150);
            }
        }
    }

    /// <summary>Hidden message-only window that receives the arguments of a second start (WM_COPYDATA).</summary>
    public sealed class IpcWindow : NativeWindow, IDisposable
    {
        public event Action<string> Received;

        public IpcWindow(string name)
        {
            CreateParams cp = new CreateParams();
            cp.Caption = name;
            cp.Parent = Native.HWND_MESSAGE;
            CreateHandle(cp);
        }

        protected override void WndProc(ref Message m)
        {
            if (m.Msg == Native.WM_COPYDATA)
            {
                try
                {
                    Native.COPYDATASTRUCT cds = (Native.COPYDATASTRUCT)Marshal.PtrToStructure(m.LParam, typeof(Native.COPYDATASTRUCT));
                    if (cds.dwData == new IntPtr(Native.COPYDATA_MAGIC) && cds.cbData > 0 && cds.cbData < 64 * 1024)
                    {
                        string s = Marshal.PtrToStringUni(cds.lpData, cds.cbData / 2).TrimEnd('\0');
                        Action<string> h = Received;
                        if (h != null) h(s);
                        m.Result = new IntPtr(1);
                        return;
                    }
                }
                catch (Exception) { }
            }
            base.WndProc(ref m);
        }

        public void Dispose()
        {
            if (Handle != IntPtr.Zero) DestroyHandle();
        }
    }
}
