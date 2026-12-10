// Home Cloud desktop app - a tiny HTTP/1.1 server for --selftest only (TcpListener on 127.0.0.1, no URL ACLs needed).
using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Text;
using System.Threading;

namespace HomeCloud
{
    public sealed class MiniHttp : IDisposable
    {
        public sealed class Response
        {
            public int Status = 200;
            public string Type = "text/html; charset=utf-8";
            public byte[] Body = new byte[0];
            public Dictionary<string, string> Headers = new Dictionary<string, string>();
        }

        readonly int _port;
        TcpListener _listener;
        Thread _thread;
        volatile bool _running;
        public readonly ConcurrentDictionary<string, int> Hits = new ConcurrentDictionary<string, int>();
        public Func<string, string, Response> Handler;      // (path, host) -> response (null = 404)

        public MiniHttp(int port) { _port = port; }

        public bool Running { get { return _running; } }

        /// <summary>Starts listening on 127.0.0.1:port (again after Stop()).</summary>
        public void Start()
        {
            if (_running) return;
            TcpListener l = new TcpListener(IPAddress.Loopback, _port);
            l.ExclusiveAddressUse = true;
            l.Start();
            _listener = l;
            _running = true;
            _thread = new Thread(delegate() { Loop(l); });
            _thread.IsBackground = true;
            _thread.Start();
        }

        /// <summary>Stops listening: new connections are refused (the "hub" goes offline).</summary>
        public void Stop()
        {
            _running = false;
            TcpListener l = _listener;
            _listener = null;
            try { if (l != null) l.Stop(); } catch (Exception) { }
        }

        void Loop(TcpListener l)
        {
            while (_running && _listener == l)
            {
                TcpClient c;
                try { c = l.AcceptTcpClient(); }
                catch (Exception) { return; }
                ThreadPool.QueueUserWorkItem(delegate { Serve(c); });
            }
        }

        void Serve(TcpClient c)
        {
            using (c)
            {
                try
                {
                    c.ReceiveTimeout = 5000;
                    NetworkStream ns = c.GetStream();
                    StringBuilder head = new StringBuilder();
                    int prev3 = 0, b;
                    while ((b = ns.ReadByte()) >= 0)
                    {
                        head.Append((char)b);
                        prev3 = ((prev3 << 8) | b) & 0x7FFFFFFF;
                        if (head.Length >= 4 && head.ToString(head.Length - 4, 4) == "\r\n\r\n") break;
                        if (head.Length > 32768) return;
                    }
                    string[] lines = head.ToString().Split(new string[] { "\r\n" }, StringSplitOptions.None);
                    string[] first = lines[0].Split(' ');
                    if (first.Length < 2) return;
                    string target = first[1];
                    string host = "";
                    foreach (string l in lines)
                        if (l.StartsWith("Host:", StringComparison.OrdinalIgnoreCase)) host = l.Substring(5).Trim();
                    string path = target.Split('?')[0];
                    Hits.AddOrUpdate(path, 1, delegate(string k, int v) { return v + 1; });
                    Response r = Handler == null ? null : Handler(path, host);
                    if (r == null)
                    {
                        r = new Response();
                        r.Status = 404;
                        r.Type = "text/plain";
                        r.Body = Encoding.UTF8.GetBytes("not found");
                    }
                    StringBuilder sb = new StringBuilder();
                    sb.Append("HTTP/1.1 ").Append(r.Status).Append(r.Status == 200 ? " OK" : " Status").Append("\r\n");
                    sb.Append("Content-Type: ").Append(r.Type).Append("\r\n");
                    sb.Append("Content-Length: ").Append(r.Body.Length).Append("\r\n");
                    sb.Append("Cache-Control: no-store\r\nConnection: close\r\n");
                    foreach (KeyValuePair<string, string> h in r.Headers) sb.Append(h.Key).Append(": ").Append(h.Value).Append("\r\n");
                    sb.Append("\r\n");
                    byte[] hb = Encoding.ASCII.GetBytes(sb.ToString());
                    ns.Write(hb, 0, hb.Length);
                    if (first[0] != "HEAD") ns.Write(r.Body, 0, r.Body.Length);
                    ns.Flush();
                }
                catch (Exception) { }
            }
        }

        public int Count(string path)
        {
            int v;
            return Hits.TryGetValue(path, out v) ? v : 0;
        }

        public void Dispose() { Stop(); }
    }
}
