// Home Cloud desktop app - talks to the hub (GET only): reachability, server-mode tray state, host info.
using System;
using System.Collections.Generic;
using System.Net;
using System.Net.Http;
using System.Net.Sockets;
using System.Threading;
using System.Threading.Tasks;

namespace HomeCloud
{
    public sealed class HubProbe
    {
        public bool Ok;
        public int Status;
        public string Error = "";
        public Dictionary<string, object> Body;
    }

    public sealed class HubClient : IDisposable
    {
        readonly HttpClient _http;
        public readonly Uri Base;
        public readonly bool RequireTailnet;

        public HubClient(string hubBase, bool requireTailnet)
        {
            Base = new Uri(hubBase);
            RequireTailnet = requireTailnet;
            HttpClientHandler h = new HttpClientHandler();
            h.UseProxy = false;                     // never through a proxy (like the hub's own clients)
            h.AllowAutoRedirect = false;
            h.AutomaticDecompression = DecompressionMethods.GZip | DecompressionMethods.Deflate;
            _http = new HttpClient(h);
            _http.Timeout = TimeSpan.FromSeconds(8);
            _http.DefaultRequestHeaders.UserAgent.ParseAdd("HomeCloudApp/" + Program.Version);
        }

        public async Task<HubProbe> GetJson(string path, int timeoutMs)
        {
            HubProbe r = new HubProbe();
            try
            {
                if (RequireTailnet)
                {
                    string why = await Task.Run(() => TailnetProblem(Base.Host)).ConfigureAwait(true);
                    if (why != null) { r.Error = why; return r; }
                }
                using (CancellationTokenSource cts = new CancellationTokenSource(timeoutMs))
                using (HttpResponseMessage resp = await _http.GetAsync(new Uri(Base, path), cts.Token).ConfigureAwait(true))
                {
                    r.Status = (int)resp.StatusCode;
                    string text = await resp.Content.ReadAsStringAsync().ConfigureAwait(true);
                    r.Body = Json.ParseObject(text);
                    r.Ok = r.Status >= 200 && r.Status < 300 && r.Body != null;
                    if (!r.Ok) r.Error = "the server answered HTTP " + r.Status;
                }
            }
            catch (TaskCanceledException) { r.Error = "the server did not answer in time"; }
            catch (HttpRequestException e)
            {
                Exception inner = e.InnerException ?? e;
                r.Error = "the server cannot be reached (" + inner.Message + ")";
            }
            catch (Exception e) { r.Error = e.GetType().Name + ": " + e.Message; }
            return r;
        }

        /// <summary>GET /api/ping: the hub answers {"ok": true, "name": "Home Cloud", ...}.</summary>
        public async Task<HubProbe> Ping()
        {
            HubProbe r = await GetJson("api/ping", 5000).ConfigureAwait(true);
            if (r.Ok && !Json.Bool(r.Body, "ok")) { r.Ok = false; r.Error = "the server's answer was not Home Cloud's"; }
            return r;
        }

        /// <summary>
        /// Same rule as the agent (security-2): from a PC the hub is reached only at a Tailscale address (100.64.0.0/10,
        /// fd7a:115c:a1e0::/48) or this PC itself. Returns null when fine, else a plain reason.
        /// </summary>
        public static string TailnetProblem(string host)
        {
            IPAddress[] ips;
            IPAddress one;
            if (IPAddress.TryParse(host.Trim('[', ']'), out one)) ips = new IPAddress[] { one };
            else
            {
                try { ips = Dns.GetHostAddresses(host); }
                catch (Exception) { return "the server name " + host + " cannot be found - is Tailscale running and signed in on this PC?"; }
            }
            foreach (IPAddress ip in ips) if (IsTailnetOrLoopback(ip)) return null;
            return "the server name " + host + " does not lead to a Tailscale address - is Tailscale running and signed in on this PC?";
        }

        public static bool IsTailnetOrLoopback(IPAddress ip)
        {
            if (ip == null) return false;
            if (IPAddress.IsLoopback(ip)) return true;
            if (ip.IsIPv4MappedToIPv6) ip = ip.MapToIPv4();
            byte[] b = ip.GetAddressBytes();
            if (ip.AddressFamily == AddressFamily.InterNetwork) return b[0] == 100 && b[1] >= 64 && b[1] <= 127;
            if (b.Length == 16) return b[0] == 0xFD && b[1] == 0x7A && b[2] == 0x11 && b[3] == 0x5C && b[4] == 0xA1 && b[5] == 0xE0;
            return false;
        }

        public void Dispose() { _http.Dispose(); }
    }
}
