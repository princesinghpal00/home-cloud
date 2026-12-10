// Home Cloud desktop app - where things are (PC or server mode) and which hub to show.
using System;
using System.Collections.Generic;
using System.IO;
using System.Text.RegularExpressions;

namespace HomeCloud
{
    /// <summary>
    /// Layout (v2 H14.6):
    ///   PC:     %USERPROFILE%\HomeCloudAgent\app\Home Cloud.exe   (installed by the agent)
    ///           base = HomeCloudAgent; data = base\appdata; state = base\state (the agent's state folder:
    ///           status.json + cmd\ are the agent bridge; state\app\ holds the app's presence.json and the
    ///           installer's quit-for-update.json)
    ///   Server: C:\Users\princ\HomeCloudApp\app\Home Cloud.exe      (installed by the hub)
    ///           base = HomeCloudApp; data = base\appdata; state = base\state (state\app\ as on a PC)
    /// The base is the exe folder's parent when the exe folder is called "app", else the exe folder itself.
    /// PC mode = an agent home with client.json exists (--agent-home, the base, or %USERPROFILE%\HomeCloudAgent).
    /// </summary>
    public sealed class AppPaths
    {
        public string ExeDir;
        public string ExePath;
        public string Base;
        public string Data;
        public string State;
        public string Control;            // state\app
        public string PresenceFile;       // state\app\presence.json
        public string AgentHome;          // null on the server
        public string AgentStatusFile;
        public string AgentCmdDir;
        public string Mode;               // "pc" | "server"
        public string HubBase;            // ends with "/"
        public string UiUrl;
        public Uri HubUri;
        public string ServerName;
        public string ComputerName;
        public string DeviceId;           // this PC's Syncthing device id (client.json device_id); "" on the server
        public string DeviceName;         // this PC's Home Cloud name (client.json name); the server's name on the server
        public string LocalFolder;        // the PC's "Home Cloud" folder (offline page link); null if unknown
        public string AppsFolder;         // the PC's linked apps folder; null if none
        public string Error;              // client.json problem (shown on the offline page)

        public const string DefaultServerHub = "http://127.0.0.1:8790/";

        public static AppPaths Resolve(Options o)
        {
            AppPaths p = new AppPaths();
            p.ExePath = System.Reflection.Assembly.GetExecutingAssembly().Location;
            p.ExeDir = Path.GetDirectoryName(p.ExePath);
            DirectoryInfo exeDi = new DirectoryInfo(p.ExeDir);
            p.Base = (string.Equals(exeDi.Name, "app", StringComparison.OrdinalIgnoreCase) && exeDi.Parent != null)
                ? exeDi.Parent.FullName : p.ExeDir;
            p.Data = Full(o.Data) ?? Path.Combine(p.Base, "appdata");
            p.State = Full(o.State) ?? Path.Combine(p.Base, "state");
            p.Control = Path.Combine(p.State, "app");
            p.PresenceFile = Path.Combine(p.Control, "presence.json");
            p.ComputerName = Environment.MachineName;

            string agentHome = null;
            if (!o.Server)
            {
                if (o.AgentHome != null) agentHome = Full(o.AgentHome);
                else if (File.Exists(Path.Combine(p.Base, "client.json"))) agentHome = p.Base;
                else
                {
                    string up = Environment.GetEnvironmentVariable("USERPROFILE");
                    if (!string.IsNullOrEmpty(up))
                    {
                        string h = Path.Combine(up, "HomeCloudAgent");
                        if (File.Exists(Path.Combine(h, "client.json"))) agentHome = h;
                    }
                }
            }
            Dictionary<string, object> client = null;
            if (agentHome != null)
            {
                p.Mode = "pc";
                p.AgentHome = agentHome;
                p.AgentStatusFile = Path.Combine(agentHome, "state", "status.json");
                p.AgentCmdDir = Path.Combine(agentHome, "state", "cmd");
                client = Json.ReadFile(Path.Combine(agentHome, "client.json"));
                if (client == null && o.Hub == null) p.Error = "client.json in " + agentHome + " cannot be read";
            }
            else p.Mode = "server";

            string hub = o.Hub;
            if (hub == null && client != null)
                hub = NormalizeHub(Json.Str(client, "hub"), Json.Str(client, "server_fqdn"));
            if (hub == null && p.Mode == "pc" && p.Error == null) p.Error = "client.json has no usable hub address";
            if (hub == null) hub = DefaultServerHub;
            hub = NormalizeHub(hub, null) ?? DefaultServerHub;
            p.HubBase = hub;
            p.HubUri = new Uri(hub);
            string ui = (o.UiPath ?? "app/").TrimStart('/');
            p.UiUrl = hub + ui;
            p.DeviceId = "";
            if (client != null)
            {
                p.ServerName = Json.Str(client, "server");
                p.DeviceId = Json.Str(client, "device_id") ?? "";
                p.DeviceName = Json.Str(client, "name");
                Dictionary<string, object> folders = Json.Dict(client, "folders");
                string files = Json.Str(folders, "files");
                if (string.IsNullOrEmpty(files)) files = Json.Str(client, "files_root");
                p.LocalFolder = string.IsNullOrEmpty(files) ? null : files;
                string apps = Json.Str(folders, "apps");
                if (string.IsNullOrEmpty(apps)) apps = Json.Str(client, "apps_root");
                p.AppsFolder = string.IsNullOrEmpty(apps) ? null : apps;
            }
            if (string.IsNullOrEmpty(p.ServerName))
                p.ServerName = p.Mode == "server" ? p.ComputerName.ToLowerInvariant() : p.HubUri.Host.Split('.')[0];
            if (string.IsNullOrEmpty(p.DeviceName))
                p.DeviceName = p.Mode == "server" ? p.ServerName : p.ComputerName.ToLowerInvariant();
            return p;
        }

        static string Full(string s)
        {
            if (string.IsNullOrEmpty(s)) return null;
            try { return Path.GetFullPath(s); }
            catch (Exception) { return null; }
        }

        static readonly Regex FqdnRx = new Regex(@"^[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?)+$");

        /// <summary>
        /// "http://asus:8790/" + "asus.taila43958.ts.net" -> "http://asus.taila43958.ts.net:8790/" (the MagicDNS name only
        /// resolves inside the tailnet, so a look-alike "asus" on another network is never trusted). An IP address,
        /// localhost or a hub that already names a dotted host is kept. Only http(s); null when unusable.
        /// </summary>
        public static string NormalizeHub(string hub, string fqdn)
        {
            if (string.IsNullOrEmpty(hub)) return null;
            Uri u;
            if (!Uri.TryCreate(hub.Trim(), UriKind.Absolute, out u)) return null;
            if (u.Scheme != Uri.UriSchemeHttp && u.Scheme != Uri.UriSchemeHttps) return null;
            if (!string.IsNullOrEmpty(u.UserInfo)) return null;
            string host = u.Host;
            bool single = host.IndexOf('.') < 0 && host.IndexOf(':') < 0 &&
                !string.Equals(host, "localhost", StringComparison.OrdinalIgnoreCase);
            if (single && !string.IsNullOrEmpty(fqdn))
            {
                string f = fqdn.Trim().TrimEnd('.');
                if (FqdnRx.IsMatch(f)) host = f.ToLowerInvariant();
            }
            string path = u.AbsolutePath;
            if (!path.EndsWith("/")) path += "/";
            string hostPart = u.HostNameType == UriHostNameType.IPv6 && !host.StartsWith("[") ? "[" + host + "]" : host;
            return u.Scheme + "://" + hostPart + ":" + u.Port + path;
        }

        /// <summary>Same scheme, host and port (the page's messages are trusted only from the hub's origin).</summary>
        public static bool SameOrigin(string url, Uri origin)
        {
            Uri u;
            if (string.IsNullOrEmpty(url) || origin == null || !Uri.TryCreate(url, UriKind.Absolute, out u)) return false;
            return string.Equals(u.Scheme, origin.Scheme, StringComparison.OrdinalIgnoreCase) &&
                   string.Equals(u.Host, origin.Host, StringComparison.OrdinalIgnoreCase) &&
                   u.Port == origin.Port;
        }

        public static bool IsWebUrl(string url)
        {
            Uri u;
            return !string.IsNullOrEmpty(url) && Uri.TryCreate(url, UriKind.Absolute, out u) &&
                   (u.Scheme == Uri.UriSchemeHttp || u.Scheme == Uri.UriSchemeHttps);
        }
    }
}
