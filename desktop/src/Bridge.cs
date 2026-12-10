// Home Cloud desktop app - the local agent bridge (v2 H13): read state\status.json, write state\cmd\<id>.json,
// collect state\cmd\<id>.result.json (and optional <id>.progress.json). No listening port.
using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Text.RegularExpressions;

namespace HomeCloud
{
    public sealed class BridgeEvent
    {
        public string Req;
        public string Kind;          // "result" | "progress"
        public bool Ok;
        public object Data;
        public string Error;
        public double? Pct;
        public string Text;
    }

    public sealed class AgentBridge
    {
        sealed class Pending
        {
            public string Id, Req, Action;
            public DateTime Deadline;
            public string LastProgress;
        }

        public readonly string StatusFile, CmdDir;
        readonly Dictionary<string, Pending> _pending = new Dictionary<string, Pending>();
        DateTime _statusMtime = DateTime.MinValue;
        string _statusText = "";
        Dictionary<string, object> _status;
        int _counter;
        public static readonly Regex ActionRx = new Regex("^[a-z][a-z0-9-]{0,31}$");
        public static readonly Regex ReqRx = new Regex("^[A-Za-z0-9._:-]{1,64}$");
        public const int StaleSeconds = 30;
        public const int MaxArgsChars = 64 * 1024;
        public Func<DateTime> Now = delegate { return DateTime.UtcNow; };

        public AgentBridge(string statusFile, string cmdDir)
        {
            StatusFile = statusFile;
            CmdDir = cmdDir;
        }

        public Dictionary<string, object> Status { get { return _status; } }
        public int PendingCount { get { return _pending.Count; } }

        /// <summary>status.json's "at" (unix seconds) is less than 30 s old (or, without "at", the file's time).</summary>
        public bool Fresh
        {
            get
            {
                if (_status == null) return false;
                double? at = Json.Num(_status, "at");
                DateTime t = at.HasValue ? UnixToUtc(at.Value) : _statusMtime;
                double age = (Now() - t).TotalSeconds;
                return age < StaleSeconds && age > -300;
            }
        }

        public static DateTime UnixToUtc(double s)
        {
            try { return new DateTime(1970, 1, 1, 0, 0, 0, DateTimeKind.Utc).AddSeconds(s); }
            catch (ArgumentOutOfRangeException) { return DateTime.MinValue; }
        }

        public static double UnixNow()
        {
            return (DateTime.UtcNow - new DateTime(1970, 1, 1, 0, 0, 0, DateTimeKind.Utc)).TotalSeconds;
        }

        /// <summary>Re-reads status.json when its time stamp changed. True when the content changed.</summary>
        public bool PollStatus()
        {
            DateTime m;
            try
            {
                FileInfo fi = new FileInfo(StatusFile);
                if (!fi.Exists)
                {
                    bool had = _status != null;
                    _status = null; _statusText = ""; _statusMtime = DateTime.MinValue;
                    return had;
                }
                m = fi.LastWriteTimeUtc;
            }
            catch (Exception) { return false; }
            if (m == _statusMtime && _status != null) return false;
            Dictionary<string, object> d = Json.ReadFile(StatusFile);
            if (d == null) return false;          // being written: next poll
            _statusMtime = m;
            string text = Json.Write(d);
            if (text == _statusText) return false;
            _statusText = text;
            _status = d;
            return true;
        }

        /// <summary>
        /// Writes one command file (atomic: .tmp then rename). Returns the command id, or null with an error when the
        /// agent does not run (no fresh status.json) or the request is not valid.
        /// </summary>
        public string Send(string action, Dictionary<string, object> args, string req, int timeoutS, out string error)
        {
            error = null;
            if (action == null || !ActionRx.IsMatch(action)) { error = "not a valid agent action"; return null; }
            if (req != null && !ReqRx.IsMatch(req)) { error = "not a valid request id"; return null; }
            if (args == null) args = new Dictionary<string, object>();
            if (Json.Write(args).Length > MaxArgsChars) { error = "the request is too large"; return null; }
            PollStatus();
            if (!Fresh)
            {
                error = "The Home Cloud agent is not running on this PC right now (it starts with Windows). Try again in a minute.";
                return null;
            }
            if (timeoutS <= 0 || timeoutS > 24 * 3600) timeoutS = DefaultTimeout(action);
            _counter++;
            string id = "app-" + DateTime.UtcNow.ToString("yyyyMMddHHmmss", CultureInfo.InvariantCulture) + "-" +
                _counter.ToString(CultureInfo.InvariantCulture) + "-" + Guid.NewGuid().ToString("N").Substring(0, 6);
            Dictionary<string, object> cmd = Json.Obj("schema", 1, "id", id, "action", action, "op", action, "args", args,
                "req", req ?? id, "at", Math.Round(UnixNow(), 3), "from", "app", "pid", System.Diagnostics.Process.GetCurrentProcess().Id,
                "timeout_s", timeoutS);
            try
            {
                Directory.CreateDirectory(CmdDir);
                string final = Path.Combine(CmdDir, id + ".json");
                string tmp = final + ".tmp";
                File.WriteAllText(tmp, Json.Write(cmd), new System.Text.UTF8Encoding(false));
                File.Move(tmp, final);
            }
            catch (Exception e)
            {
                error = "Could not hand the request to the agent: " + e.Message;
                return null;
            }
            Pending p = new Pending();
            p.Id = id; p.Req = req ?? id; p.Action = action; p.Deadline = Now().AddSeconds(timeoutS);
            _pending[id] = p;
            return id;
        }

        public static int DefaultTimeout(string action)
        {
            switch (action)
            {
                case "open": case "upload": case "free": case "keep": return 3600;
                default: return 120;
            }
        }

        /// <summary>Collects results / progress of pending commands; drops timed-out ones (and their unread
        /// command file).</summary>
        public List<BridgeEvent> PollResults()
        {
            List<BridgeEvent> evs = new List<BridgeEvent>();
            if (_pending.Count == 0) return evs;
            List<string> done = new List<string>();
            foreach (Pending p in _pending.Values)
            {
                string resultFile = Path.Combine(CmdDir, p.Id + ".result.json");
                string progressFile = Path.Combine(CmdDir, p.Id + ".progress.json");
                Dictionary<string, object> r = File.Exists(resultFile) ? Json.ReadFile(resultFile) : null;
                if (r != null)
                {
                    BridgeEvent e = new BridgeEvent();
                    e.Req = p.Req; e.Kind = "result";
                    e.Ok = Json.Bool(r, "ok");
                    e.Data = Json.Get(r, "data") ?? Json.Get(r, "output");
                    e.Error = Json.Str(r, "error");
                    if (!e.Ok && string.IsNullOrEmpty(e.Error)) e.Error = Json.Str(r, "output") ?? "The agent could not do it.";
                    evs.Add(e);
                    Json.TryDelete(resultFile);
                    Json.TryDelete(progressFile);
                    done.Add(p.Id);
                    continue;
                }
                if (File.Exists(progressFile))
                {
                    Dictionary<string, object> pr = Json.ReadFile(progressFile);
                    if (pr != null)
                    {
                        string key = Json.Write(pr);
                        if (key != p.LastProgress)
                        {
                            p.LastProgress = key;
                            BridgeEvent e = new BridgeEvent();
                            e.Req = p.Req; e.Kind = "progress"; e.Ok = true;
                            e.Pct = Json.Num(pr, "pct"); e.Text = Json.Str(pr, "text");
                            evs.Add(e);
                        }
                    }
                }
                if (Now() > p.Deadline)
                {
                    string cmdFile = Path.Combine(CmdDir, p.Id + ".json");
                    bool unread = File.Exists(cmdFile);
                    Json.TryDelete(cmdFile);
                    Json.TryDelete(progressFile);
                    BridgeEvent e = new BridgeEvent();
                    e.Req = p.Req; e.Kind = "result"; e.Ok = false;
                    e.Error = unread ? "The Home Cloud agent did not pick up the request (is it running?)."
                                     : "The Home Cloud agent did not finish in time.";
                    evs.Add(e);
                    done.Add(p.Id);
                }
            }
            foreach (string id in done) _pending.Remove(id);
            return evs;
        }
    }
}
