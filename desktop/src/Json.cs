// Home Cloud desktop app - small JSON helpers over System.Web.Script.Serialization (no NuGet).
using System;
using System.Collections;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;

namespace HomeCloud
{
    public static class Json
    {
        static JavaScriptSerializer Ser()
        {
            JavaScriptSerializer s = new JavaScriptSerializer();
            s.MaxJsonLength = 32 * 1024 * 1024;
            s.RecursionLimit = 64;
            return s;
        }

        /// <summary>Objects become Dictionary&lt;string, object&gt;, arrays object[]; null on bad JSON.</summary>
        public static object Parse(string text)
        {
            if (text == null) return null;
            try { return Ser().DeserializeObject(text); }
            catch (Exception) { return null; }
        }

        public static Dictionary<string, object> ParseObject(string text)
        {
            return Parse(text) as Dictionary<string, object>;
        }

        public static string Write(object o)
        {
            return Ser().Serialize(o);
        }

        public static Dictionary<string, object> Obj(params object[] kv)
        {
            Dictionary<string, object> d = new Dictionary<string, object>();
            for (int i = 0; i + 1 < kv.Length; i += 2) d[(string)kv[i]] = kv[i + 1];
            return d;
        }

        public static object Get(IDictionary<string, object> d, string key)
        {
            object v;
            if (d == null || key == null || !d.TryGetValue(key, out v)) return null;
            return v;
        }

        public static string Str(IDictionary<string, object> d, string key, string def = null)
        {
            object v = Get(d, key);
            if (v == null) return def;
            if (v is string) return (string)v;
            if (v is bool) return ((bool)v) ? "true" : "false";
            if (v is IDictionary || v is object[]) return def;
            return Convert.ToString(v, CultureInfo.InvariantCulture);
        }

        public static double? Num(IDictionary<string, object> d, string key)
        {
            object v = Get(d, key);
            if (v == null || v is bool || v is string || v is IDictionary || v is object[]) return null;
            try { return Convert.ToDouble(v, CultureInfo.InvariantCulture); }
            catch (Exception) { return null; }
        }

        public static long Long(IDictionary<string, object> d, string key, long def = 0)
        {
            double? n = Num(d, key);
            if (!n.HasValue || double.IsNaN(n.Value) || double.IsInfinity(n.Value)) return def;
            if (n.Value > long.MaxValue || n.Value < long.MinValue) return def;
            return (long)n.Value;
        }

        public static bool Bool(IDictionary<string, object> d, string key, bool def = false)
        {
            object v = Get(d, key);
            if (v is bool) return (bool)v;
            return def;
        }

        public static Dictionary<string, object> Dict(IDictionary<string, object> d, string key)
        {
            return Get(d, key) as Dictionary<string, object>;
        }

        public static object[] Arr(IDictionary<string, object> d, string key)
        {
            object v = Get(d, key);
            if (v is object[]) return (object[])v;
            ArrayList al = v as ArrayList;
            if (al != null) return al.ToArray();
            return null;
        }

        /// <summary>Reads a JSON file shared with other writers (the agent writes atomically); null when missing or bad.</summary>
        public static Dictionary<string, object> ReadFile(string path)
        {
            for (int attempt = 0; attempt < 3; attempt++)
            {
                try
                {
                    if (!File.Exists(path)) return null;
                    using (FileStream fs = new FileStream(path, FileMode.Open, FileAccess.Read,
                        FileShare.ReadWrite | FileShare.Delete))
                    {
                        if (fs.Length > 8 * 1024 * 1024) return null;
                        using (StreamReader sr = new StreamReader(fs, new UTF8Encoding(false), true))
                        {
                            return ParseObject(sr.ReadToEnd());
                        }
                    }
                }
                catch (FileNotFoundException) { return null; }
                catch (DirectoryNotFoundException) { return null; }
                catch (IOException) { Thread.Sleep(40); }
                catch (UnauthorizedAccessException) { Thread.Sleep(40); }
            }
            return null;
        }

        /// <summary>Atomic write: UTF-8 without BOM to "name.tmp-pid" then rename over the target.</summary>
        public static void WriteFileAtomic(string path, object value)
        {
            WriteTextAtomic(path, Write(value));
        }

        public static void WriteTextAtomic(string path, string text)
        {
            string dir = Path.GetDirectoryName(path);
            if (!string.IsNullOrEmpty(dir)) Directory.CreateDirectory(dir);
            string tmp = path + ".tmp-" + System.Diagnostics.Process.GetCurrentProcess().Id + "-" +
                Interlocked.Increment(ref _tmpCounter).ToString(CultureInfo.InvariantCulture);
            File.WriteAllText(tmp, text, new UTF8Encoding(false));
            for (int attempt = 0; ; attempt++)
            {
                try
                {
                    if (File.Exists(path)) File.Replace(tmp, path, null, true);
                    else File.Move(tmp, path);
                    return;
                }
                catch (IOException)
                {
                    if (attempt >= 50) { TryDelete(tmp); throw; }
                    Thread.Sleep(40);
                }
                catch (UnauthorizedAccessException)
                {
                    if (attempt >= 50) { TryDelete(tmp); throw; }
                    Thread.Sleep(40);
                }
            }
        }

        static int _tmpCounter;

        public static void TryDelete(string path)
        {
            try { if (File.Exists(path)) File.Delete(path); }
            catch (Exception) { }
        }
    }
}
