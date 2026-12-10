// Home Cloud desktop app - a small rotating log (data\app.log, 1 MB, one old copy). Never logs secrets.
using System;
using System.Globalization;
using System.IO;
using System.Text;

namespace HomeCloud
{
    public static class Log
    {
        static readonly object Lk = new object();
        static string _file;
        public const long MaxBytes = 1024 * 1024;

        public static string File { get { return _file; } }

        public static void Init(string file)
        {
            lock (Lk)
            {
                _file = file;
                try { Directory.CreateDirectory(Path.GetDirectoryName(file)); }
                catch (Exception) { }
            }
        }

        public static void Write(string format, params object[] args)
        {
            string text;
            try { text = args == null || args.Length == 0 ? format : string.Format(CultureInfo.InvariantCulture, format, args); }
            catch (FormatException) { text = format; }
            text = text.Replace("\r", " ").Replace("\n", " ");
            if (text.Length > 2000) text = text.Substring(0, 2000) + "...";
            string line = DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss", CultureInfo.InvariantCulture) + " " + text + "\r\n";
            lock (Lk)
            {
                if (_file == null) return;
                try
                {
                    FileInfo fi = new FileInfo(_file);
                    if (fi.Exists && fi.Length > MaxBytes)
                    {
                        string old = _file + ".1";
                        if (System.IO.File.Exists(old)) System.IO.File.Delete(old);
                        System.IO.File.Move(_file, old);
                    }
                    System.IO.File.AppendAllText(_file, line, new UTF8Encoding(false));
                }
                catch (Exception) { }
            }
        }
    }
}
