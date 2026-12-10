"""U13 (v2 cloud drive, PC side) test support: a fake Syncthing that reads the folders' real ignore files (and answers
the way the real v2.1.7 does where u13_test_realsync showed it), a fake hub with the U12 cloud-drive routes, the live
app package (web/dl/app.json + HomeCloud.zip) and the live rtbook route, helpers to run the staged agent (-Once, the
loop, -InstallApp, library snippets) and a tiny fake "Home Cloud.exe" (compiled once with the .NET Framework csc).

Everything stays inside C:\\Users\\princ\\ServerBuild\\v2\\U13\\_tmp. Test servers bind 127.0.0.1 only, on U13's ports
19320-19329 and 19339 (19330-19338 are used by the U10 suites when HC_U10_PORT_BASE=19330). HUB_STAGING=1 and a temp USERPROFILE /
LOCALAPPDATA / APPDATA / TEMP for every PowerShell process (u10_common.isolated_env).
"""
import hashlib
import io
import json
import os
import shutil
import subprocess
import threading
import time
import urllib.parse
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import u10_common as c

HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURES = os.path.join(HERE, "u13_fixtures")
PORT_ST = 19320
PORT_HUB = 19321
PORT_CLOSED = 19322
PORT_ST2 = 19323          # loop tests
PORT_HUB2 = 19324
PORT_HUB3 = 19325         # the live agent's own tests (u13_test_live_ports)
PORT_RST_PC_GUI = 19326   # real Syncthing (u13_test_realsync): the PC's GUI / REST ...
PORT_RST_PC_SYNC = 19327  # ... and sync listener
PORT_RST_SRV_GUI = 19328  # the "server" Syncthing's GUI / REST ...
PORT_RST_SRV_SYNC = 19329  # ... and sync listener
PORT_HUB4 = 19339         # the fake hub of the real-Syncthing test (insync answers from the real server's REST)
MIB = 1024 * 1024
CSC = r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
KEEP_HEADER = ["// Home Cloud keep list of this computer: what it keeps (downloads and uploads) at the top level of this",
               "// folder. Written by the Home Cloud agent; never synced. Everything not listed stays in the cloud only."]


def fixture(name):
    with open(os.path.join(FIXTURES, name), "rb") as fh:
        return fh.read()


def keep_pattern(name):
    """U12 ignore.escape_name: special characters with "|"; whitespace at the start or end as "[c]" (review
    2026-12-10: Syncthing trims ignore lines, so a bare leading or trailing space or NBSP would be lost)"""
    lead = len(name) - len(name.lstrip())
    tail = len(name.rstrip()) if name.strip() else len(name)
    out = []
    for i, ch in enumerate(name):
        if ch.isspace() and (i < lead or i >= tail):
            out.append("[" + ch + "]")
        elif ch in "[]{}*?!,|":
            out.append("|" + ch)
        else:
            out.append(ch)
    return "".join(out)


def keep_text(names):
    """the bytes U12 ignore.render_keep (and the agent / join) write for these names"""
    return ("\n".join(KEEP_HEADER + ["!/" + keep_pattern(n) for n in names]) + "\n").encode("utf-8")


def read_keep(folder):
    p = os.path.join(folder, ".stkeep")
    if not os.path.exists(p):
        return None
    out = []
    for line in c.rt(p).split("\n"):
        line = line.strip()
        if line.startswith("!/"):
            s, i = line[2:], 0
            name = ""
            while i < len(s):
                if s[i] == "|" and i + 1 < len(s):
                    name += s[i + 1]
                    i += 2
                    continue
                if s[i] == "[" and i + 2 < len(s) and s[i + 2] == "]" and s[i + 1].isspace():
                    name += s[i + 1]
                    i += 3
                    continue
                name += s[i]
                i += 1
            out.append(name)
    return out


def sha_hex(data):
    return hashlib.sha256(data).hexdigest()


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False


def _iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


# ------------------------------------------------------------------------------------------------ fake Syncthing

class CloudFakeSt:
    """Syncthing REST as the agent's cloud drive uses it. db/ignores reads the folder's real .stignore (with #include);
    PATCH config/folders/<id> changes the folder (fail_path_patch: refuse a new path, like a busy disk)."""

    def __init__(self, port=PORT_ST):
        self.port = port
        self.lock = threading.Lock()
        self.reset()
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, obj=None, raw=None):
                body = raw if raw is not None else (json.dumps(obj) + "\n").encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json" if raw is None else "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _handle(self, method):
                u = urllib.parse.urlsplit(self.path)
                q = dict(urllib.parse.parse_qsl(u.query, keep_blank_values=True))
                body = b""
                if method in ("POST", "PATCH", "PUT"):
                    n = int(self.headers.get("Content-Length") or 0)
                    body = self.rfile.read(n) if n else b""
                with fake.lock:
                    fake.requests.append({"method": method, "path": u.path, "query": q, "body": body,
                                          "has_key": self.headers.get("X-API-Key") == c.API_KEY})
                    if u.path == "/rest/noauth/health":
                        return self._send(200, {"status": "OK"})
                    if self.headers.get("X-API-Key") != c.API_KEY:
                        return self._send(403, raw=b"CSRF Error\n")
                    try:
                        code, obj, raw = fake.route(method, u.path, q, body)
                    except Exception as e:      # a bug in the fake shows in the test
                        code, obj, raw = 500, None, ("fake error: %r" % e).encode()
                return self._send(code, obj, raw)

            def do_GET(self):
                self._handle("GET")

            def do_POST(self):
                self._handle("POST")

            def do_PATCH(self):
                self._handle("PATCH")

        self.httpd = _Server(("127.0.0.1", port), H)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def reset(self):
        with self.lock:
            self.folders = {}           # id -> {"path", "paused", "type"}
            self.requests = []
            self.connected = True
            self.sequence = {}          # id -> int
            self.need = {}              # id -> {"needItems", "needBytes", "needDeletes"} toward the server
            self.remoteneed = {}        # id -> [names]
            self.db_files = {}          # (id, name) -> {"local": {...}}
            self.fail_path_patch = False
            self.state = {}             # id -> "idle"/"scanning"
            self.browse_status = 200    # db/browse answer (500 = Syncthing cannot list the entry)
            self.browse_hide = set()    # extra rel paths (lower case, "/") the index does not have

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def add_folder(self, fid, path, ftype="sendreceive"):
        with self.lock:
            self.folders[fid] = {"path": path, "paused": False, "type": ftype}
            self.sequence.setdefault(fid, 7)

    def calls(self, method=None, path=None):
        with self.lock:
            return [r for r in self.requests if (method is None or r["method"] == method)
                    and (path is None or r["path"] == path)]

    def _expand(self, folder, name, depth=0):
        p = os.path.join(folder, name)
        if depth > 3 or not os.path.exists(p):
            return [], []
        with open(p, "rb") as fh:
            raw = fh.read().decode("utf-8", "replace").replace("\r\n", "\n").split("\n")
        lines = [l for l in raw if l.strip()]
        exp = []
        for l in lines:
            t = l.strip()
            if t.startswith("//"):
                continue
            if t.startswith("#include "):
                exp += self._expand(folder, t[len("#include "):].strip(), depth + 1)[1]
                continue
            if t.startswith("#"):
                continue
            exp += self._real_form(t)
        return lines, exp

    NEVER_SYNCED_DIRS = ("data", ".git", "secrets", "node_modules", ".venv", "__pycache__")

    def _not_indexed(self, rel):
        """roughly the mandatory rules: what Syncthing never indexes, so db/browse does not list it"""
        parts = rel.lower().split("/")
        leaf = parts[-1]
        return (any(p in self.NEVER_SYNCED_DIRS for p in parts) or leaf in (".env", ".stkeep", "desktop.ini", "thumbs.db")
                or leaf.endswith((".log", ".key", ".pem", ".tmp")) or rel.lower() in self.browse_hide)

    def _browse(self, root, prefix):
        """GET /rest/db/browse as the real v2.1.7 answers it (u13_test_realsync): the tree under prefix, children nested,
        never-indexed names left out, [] for a file or a missing prefix"""
        prefix = prefix.strip("/")
        base = os.path.join(root, *[p for p in prefix.split("/") if p])
        if not os.path.isdir(base):
            return []

        def walk(d, rel):
            out = []
            for n in sorted(os.listdir(d)):
                r = rel + "/" + n if rel else n
                if self._not_indexed(r):
                    continue
                p = os.path.join(d, n)
                e = {"name": n, "modTime": _iso(os.path.getmtime(p)), "size": 0, "type": "FILE_INFO_TYPE_DIRECTORY"}
                if os.path.isdir(p):
                    e["children"] = walk(p, r)
                else:
                    e.update(size=os.path.getsize(p), type="FILE_INFO_TYPE_FILE")
                out.append(e)
            return out
        return walk(base, prefix)

    @staticmethod
    def _real_form(t):
        """a pattern the way the real Syncthing v2.1.7 on Windows lists it in "expanded" (seen in u13_test_realsync):
        case folded ("(?i)", lower case), "(?d)" first, "!" after the prefixes, plus the "/**" (and "**/") variants"""
        d = ""
        while t.startswith("(?d)") or t.startswith("(?i)"):
            if t.startswith("(?d)"):
                d = "(?d)"
            t = t[4:]
        neg = "!" if t.startswith("!") else ""
        t = t[len(neg):].lower()
        pats = [t] if t.startswith("/") or t.startswith("**") else [t, "**/" + t]
        pats += [p + "/**" for p in pats if not p.endswith("/**")]
        return [d + "(?i)" + neg + p for p in pats]

    def route(self, method, path, q, body):
        sid = c.SERVER_ID
        if method == "GET":
            if path == "/rest/system/status":
                return 200, {"myID": c.OWN_ID, "uptime": 3600, "startTime": _iso(time.time() - 3600),
                             "lastDialStatus": {}, "pathSeparator": "\\"}, None
            if path == "/rest/system/version":
                return 200, {"version": "v2.1.7", "os": "windows", "arch": "amd64"}, None
            if path == "/rest/system/connections":
                return 200, {"connections": {sid: {"connected": self.connected, "paused": False, "address": "x",
                                                   "clientVersion": "v2.1.7", "type": "tcp-client",
                                                   "inBytesTotal": 0, "outBytesTotal": 0}},
                             "total": {"at": _iso(time.time()), "inBytesTotal": 0, "outBytesTotal": 0}}, None
            if path == "/rest/config/folders":
                return 200, [self._folder_json(k) for k in self.folders], None
            if path.startswith("/rest/config/folders/"):
                fid = urllib.parse.unquote(path[len("/rest/config/folders/"):])
                if fid not in self.folders:
                    return 404, None, b"no such folder\n"
                return 200, self._folder_json(fid), None
            if path == "/rest/db/status":
                f = q.get("folder", "")
                if f not in self.folders:
                    return 404, None, b"no such folder\n"
                n = self.need.get(f, {})
                return 200, {"state": self.state.get(f, "idle"), "sequence": self.sequence.get(f, 7), "needFiles": 0,
                             "needBytes": 0, "needTotalItems": 0, "pullErrors": 0, "error": "", "errors": 0,
                             "globalBytes": 0, "globalFiles": 0, "localBytes": 0, "localFiles": 0,
                             "needDeletes": 0, "receiveOnlyChangedFiles": 0, "version": 5,
                             "stateChanged": _iso(time.time() - 60)}, None
            if path == "/rest/db/completion":
                f = q.get("folder", "")
                if f not in self.folders:
                    return 404, None, b"no such folder\n"
                n = self.need.get(f, {})
                ni, nb, nd = n.get("needItems", 0), n.get("needBytes", 0), n.get("needDeletes", 0)
                return 200, {"completion": 100 if not (ni or nb or nd) else 50, "needItems": ni, "needBytes": nb,
                             "needDeletes": nd, "globalBytes": 0, "globalItems": 0, "remoteState": "valid",
                             "sequence": self.sequence.get(f, 7)}, None
            if path == "/rest/folder/errors":
                return 200, {"folder": q.get("folder"), "errors": None, "page": 1, "perpage": 65536}, None
            if path == "/rest/system/error":
                return 200, {"errors": None}, None
            if path == "/rest/db/localchanged":
                return 200, {"files": [], "page": 1, "perpage": 100}, None
            if path == "/rest/db/ignores":
                f = q.get("folder", "")
                if f not in self.folders:
                    return 500, None, b"no such folder\n"
                lines, exp = self._expand(self.folders[f]["path"], ".stignore")
                return 200, {"ignore": lines, "expanded": exp, "error": None}, None
            if path == "/rest/db/browse":
                f = q.get("folder", "")
                if f not in self.folders:
                    return 404, None, b"no such folder\n"
                if self.browse_status != 200:
                    return self.browse_status, None, b"browse failed\n"
                return 200, self._browse(self.folders[f]["path"], q.get("prefix", "")), None
            if path == "/rest/db/file":
                key = (q.get("folder", ""), q.get("file", ""))
                if key in self.db_files:
                    return 200, self.db_files[key], None
                return 404, None, b"no such object in the index\n"
            if path == "/rest/db/remoteneed":
                f = q.get("folder", "")
                names = self.remoteneed.get(f, [])
                page, per = int(q.get("page") or 1), int(q.get("perpage") or 100)
                part = names[(page - 1) * per: page * per]
                return 200, {"files": [{"name": n, "size": 1} for n in part], "page": page, "perpage": per}, None
            return 404, None, b"404 page not found\n"
        if method == "PATCH" and path.startswith("/rest/config/folders/"):
            fid = urllib.parse.unquote(path[len("/rest/config/folders/"):])
            if fid not in self.folders:
                return 404, None, b"no such folder\n"
            d = json.loads(body.decode("utf-8") or "{}")
            if "path" in d and self.fail_path_patch and d["path"] != self.folders[fid]["path"]:
                return 500, None, b"folder path: access denied\n"
            for k in ("path", "paused"):
                if k in d:
                    self.folders[fid][k] = d[k]
            return 200, None, b""
        if method == "POST":
            if path == "/rest/db/scan":
                if q.get("folder") not in self.folders:
                    return 500, None, b"no such folder\n"
                return 200, None, b""
            if path in ("/rest/system/pause", "/rest/system/resume"):
                return 200, None, b""
            return 404, None, b"404 page not found\n"
        return 405, None, b"method not allowed\n"

    def _folder_json(self, fid):
        f = self.folders[fid]
        return {"id": fid, "label": fid.capitalize(), "path": f["path"], "type": f["type"], "paused": f["paused"],
                "devices": [{"deviceID": c.OWN_ID}, {"deviceID": c.SERVER_ID}]}


# ------------------------------------------------------------------------------------------------ fake hub

class CloudFakeHub:
    """The hub as the v2 agent talks to it: report/result, the U12 cloud-drive routes (with U12's upload conflict rule),
    the live hub's app download (web/dl/app.json + web/dl/HomeCloud.zip) and its api/agent/rtbook (simpleui.py)."""

    def __init__(self, port=PORT_HUB):
        self.port = port
        self.lock = threading.Lock()
        self.reset()
        fake = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send(self, code, obj=None, raw=None, ctype="application/json", headers=None):
                body = raw if raw is not None else json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def _go(self, method):
                u = urllib.parse.urlsplit(self.path)
                q = dict(urllib.parse.parse_qsl(u.query, keep_blank_values=True))
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                with fake.lock:
                    fake.log.append({"method": method, "path": u.path, "query": q, "len": len(raw),
                                     "range": self.headers.get("Range"), "x_hub": self.headers.get("X-HUB")})
                    try:
                        code, obj, body, ctype, hdr = fake.route(method, u.path, q, raw, self.headers)
                    except Exception as e:
                        code, obj, body, ctype, hdr = 500, {"ok": False, "error": "fake: %r" % e}, None, "application/json", {}
                self._send(code, obj, body, ctype or "application/json", hdr)

            def do_GET(self):
                self._go("GET")

            def do_POST(self):
                self._go("POST")

        self.httpd = _Server(("127.0.0.1", port), H)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def reset(self):
        with self.lock:
            self.log = []
            self.reports = []
            self.results = []
            self.keep_reports = []
            self.actions = []           # handed out once, with the next report reply
            self.notify = []
            self.pc_missing = False     # GET ignore/<kind>/pc.txt -> 404 (an older hub)
            self.insync = {"in_sync": True, "reason": "", "checked": True}
            self.insync_status = 200
            self.insync_queries = []
            self.vaults = []
            self.files = {}             # (folder, path) -> bytes
            self.file_fail_after = None  # file GETs answered before the next ones fail with 503
            self.file_gets = []
            self.uploads = {}           # upload_id -> session
            self.chunk_fail_after = None  # chunks accepted before the next ones fail with 503 (a broken network)
            self.chunks = []            # (upload_id, offset, len)
            self.finish_202 = 0         # answer "verifying" this many times first
            self.written = {}           # (folder, path) -> bytes (finished uploads)
            self.app_offer = None       # {"version", "sha256"} for web/dl/app.json (the live hub's file)
            self.app_zip = None         # web/dl/HomeCloud.zip
            self.app_gets = 0
            self.app_info_gets = 0
            self.rtbooks = []           # what POST api/agent/rtbook received
            self.rtbook_dir = None      # where the fake stores those files (a folder in _tmp), as the live hub does
            self.agent_offer = None     # {"version", "sha256"} in the report reply (an agent update), else none newer
            self.agent_ps1 = None       # GET agent/agent.ps1

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def paths(self, method=None):
        with self.lock:
            return [e["path"] for e in self.log if method is None or e["method"] == method]

    def route(self, method, path, q, raw, headers):
        J = "application/json"
        notfound = (404, {"ok": False, "error": "not found"}, None, J, {})
        if method == "POST" and path == "/api/agent/report":
            self.reports.append(json.loads(raw.decode("utf-8")))
            acts, self.actions = self.actions, []
            return 200, {"ok": True, "open_questions": 0, "notify": self.notify, "actions": acts,
                         "agent": self.agent_offer or {"version": "2.0.0", "sha256": "0" * 64}}, None, J, {}
        if method == "GET" and path == "/agent/agent.ps1":
            if self.agent_ps1 is None:
                return notfound
            return 200, None, self.agent_ps1, "text/plain; charset=utf-8", {}
        if method == "POST" and path == "/api/agent/result":
            self.results.append(json.loads(raw.decode("utf-8")))
            return 200, {"ok": True}, None, J, {}
        if method == "POST" and path == "/api/cloud/keep/report":
            self.keep_reports.append(json.loads(raw.decode("utf-8")))
            return 200, {"ok": True}, None, J, {}
        if method == "GET" and path.startswith("/ignore/"):
            parts = path.split("/")
            if len(parts) != 4:
                return notfound
            kind, part = parts[2], parts[3]
            names = {"apps": "stignore-apps.txt", "files": "stignore-files.txt", "single": "stignore-single.txt"}
            if kind not in names:
                return notfound
            if part == "shared.txt":
                return 200, None, fixture("stglobalignore.txt"), "text/plain; charset=utf-8", {}
            data = fixture(names[kind])
            if part == "pc.txt":
                if self.pc_missing:
                    return notfound
                return 200, None, data, "text/plain; charset=utf-8", {}
            if part in ("local.txt", "server.txt"):
                i = data.find(b"\n// ==== Home Cloud keep section")
                return 200, None, data if i < 0 else data[:i + 1], "text/plain; charset=utf-8", {}
            return notfound
        if method == "GET" and path == "/api/cloud/insync":
            self.insync_queries.append(q)
            if self.insync_status != 200:
                return self.insync_status, {"ok": False, "error": "not found"}, None, J, {}
            return 200, dict(self.insync), None, J, {}
        if method == "GET" and path == "/api/cloud/vaults":
            return 200, {"ok": True, "vaults": self.vaults}, None, J, {}
        if method == "GET" and path == "/api/cloud/file":
            key = (q.get("folder"), q.get("path"))
            if key not in self.files:
                return notfound
            data = self.files[key]
            off, ln = int(q.get("offset") or 0), int(q.get("length") or 8 * MIB)
            self.file_gets.append((key, off, ln))
            if self.file_fail_after is not None:
                if self.file_fail_after <= 0:
                    return 503, {"ok": False, "error": "busy"}, None, J, {}
                self.file_fail_after -= 1
            if off > len(data):
                return 416, {"ok": False, "error": "offset past the end"}, None, J, {}
            piece = data[off:off + min(ln, 8 * MIB)]
            sha = sha_hex(data)
            return 200, None, piece, "application/octet-stream", {
                "X-Total-Size": str(len(data)), "X-Offset": str(off), "X-Length": str(len(piece)),
                "X-SHA256": sha, "ETag": '"sha256-%s-%d"' % (sha, len(data))}
        if method == "POST" and path == "/api/cloud/upload/start":
            b = json.loads(raw.decode("utf-8"))
            for uid, s in self.uploads.items():
                if (s["folder"], s["path"], s["sha256"]) == (b["folder"], b["path"], b["sha256"]) and s["state"] == "open":
                    s["starts"] += 1
                    return 200, {"ok": True, "upload_id": uid, "chunk_size": 4 * MIB, "received": len(s["data"]),
                                 "resumed": True}, None, J, {}
            uid = "%024x" % (len(self.uploads) + 1)
            self.uploads[uid] = {"folder": b["folder"], "path": b["path"], "size": b["size"], "sha256": b["sha256"],
                                 "base": b.get("base_sha256"), "device": b.get("device"), "mtime": b.get("mtime"),
                                 "data": bytearray(), "state": "open", "starts": 1}
            return 200, {"ok": True, "upload_id": uid, "chunk_size": 4 * MIB, "received": 0, "resumed": False}, None, J, {}
        if method == "POST" and path == "/api/cloud/upload/chunk":
            uid, off = q.get("upload_id"), int(q.get("offset") or -1)
            s = self.uploads.get(uid)
            if not s:
                return 404, {"ok": False, "error": "unknown upload"}, None, J, {}
            if s["state"] != "open":
                return 409, {"ok": False, "error": "finished", "state": s["state"]}, None, J, {}
            if off != len(s["data"]):
                return 409, {"ok": False, "error": "offset mismatch", "received": len(s["data"])}, None, J, {}
            if self.chunk_fail_after is not None:
                if self.chunk_fail_after <= 0:
                    return 503, {"ok": False, "error": "the server is busy"}, None, J, {}
                self.chunk_fail_after -= 1
            s["data"] += raw
            self.chunks.append((uid, off, len(raw)))
            return 200, {"ok": True, "received": len(s["data"]), "size": s["size"]}, None, J, {}
        if method == "POST" and path == "/api/cloud/upload/finish":
            uid = json.loads(raw.decode("utf-8")).get("upload_id")
            s = self.uploads.get(uid)
            if not s:
                return 404, {"ok": False, "error": "unknown upload"}, None, J, {}
            if len(s["data"]) < s["size"]:
                return 409, {"ok": False, "error": "incomplete", "received": len(s["data"])}, None, J, {}
            if self.finish_202 > 0:
                self.finish_202 -= 1
                return 202, {"ok": True, "state": "verifying"}, None, J, {}
            if sha_hex(bytes(s["data"])) != s["sha256"]:
                s["state"] = "failed"
                return 409, {"ok": False, "error": "checksum mismatch", "state": "failed"}, None, J, {}
            s["state"] = "done"
            data = bytes(s["data"])
            key = (s["folder"], s["path"])
            cur = self.files.get(key)
            # U12's conflict rule (H12.7): identical -> nothing; base = the server's current file -> replace; any other
            # case while a file exists (also no base) -> a conflict copy next to it
            if cur is not None and cur == data:
                return 200, {"ok": True, "path_written": s["path"], "conflict": False, "identical": True,
                             "replaced": False, "sha256": s["sha256"], "size": s["size"]}, None, J, {}
            if cur is not None and (s["base"] or "").lower() != sha_hex(cur):
                stem, ext = os.path.splitext(s["path"])
                cpath = "%s (conflict from home-pc)%s" % (stem, ext)
                self.written[(s["folder"], cpath)] = data
                return 200, {"ok": True, "path_written": cpath, "conflict": True, "identical": False,
                             "replaced": False, "sha256": s["sha256"], "size": s["size"]}, None, J, {}
            self.written[key] = data
            if cur is not None:
                self.files[key] = data
            return 200, {"ok": True, "path_written": s["path"], "conflict": False, "identical": False,
                         "replaced": cur is not None, "sha256": s["sha256"], "size": s["size"]}, None, J, {}
        if method == "GET" and path == "/web/dl/app.json":
            # the live hub's app info (web\dl\app.json): {version, sha256}
            if not self.app_offer:
                return notfound
            self.app_info_gets += 1
            return 200, {"version": self.app_offer["version"], "sha256": self.app_offer["sha256"]}, None, J, {}
        if method == "GET" and path in ("/web/dl/HomeCloud.zip", "/web/dl/damaged.zip"):
            if self.app_zip is None:
                return notfound
            self.app_gets += 1
            data = self.app_zip if path.endswith("/HomeCloud.zip") else self.app_zip + b"x"
            return 200, None, data, "application/zip", {}
        if method == "GET" and path == "/web/dl/install.ps1":
            # another file of web\dl (the live test's "damaged download": not the app's bytes)
            return 200, None, b"# the PC installer script, not the app\r\n", "text/plain", {}
        if method == "POST" and path == "/api/agent/rtbook":
            return self.rtbook(raw)
        return notfound

    def rtbook(self, raw):
        """the live hub's POST /api/agent/rtbook (simpleui.py), its checks as they are: a known device, 1-400 files,
        safe relative names, nothing named like a secret; the fake keeps what it got in self.rtbooks"""
        import base64
        import re
        J = "application/json"
        if len(raw) > 5 * 1024 * 1024:
            return 413, {"ok": False, "error": "too large"}, None, J, {}
        b = json.loads(raw.decode("utf-8"))
        dev = str(b.get("device_id") or "").upper()
        if not re.match(r"^[A-Z0-9]{7}(-[A-Z0-9]{7}){7}$", dev) or dev != c.OWN_ID:
            return 403, {"ok": False, "error": "unknown device"}, None, J, {}
        files = b.get("files")
        if not isinstance(files, dict) or not files or len(files) > 400:
            return 400, {"ok": False, "error": "files must be a non-empty object (max 400)"}, None, J, {}
        got = {}
        for rel, b64 in files.items():
            if (not re.match(r"^[A-Za-z0-9._ \-]{1,80}(/[A-Za-z0-9._ \-]{1,80}){0,2}$", rel) or ".." in rel
                    or re.search(r"(?i)(^|/)config\.json$|token|secret|password|apikey|api-key|\.log$", rel)):
                return 400, {"ok": False, "error": "bad file name: %s" % rel}, None, J, {}
            got[rel] = base64.b64decode(b64)
        self.rtbooks.append({"body": {k: v for k, v in b.items() if k != "files"}, "files": got})
        d = ""
        if self.rtbook_dir:
            # as the live hub: one folder per upload (state\rt-book\<dev7>\<stamp>\), the files below it
            d = os.path.join(self.rtbook_dir, "%03d" % len(self.rtbooks))
            for rel, data in got.items():
                p = os.path.join(d, *rel.split("/"))
                os.makedirs(os.path.dirname(p), exist_ok=True)
                with open(p, "wb") as fh:
                    fh.write(data)
        return 200, {"ok": True, "stored": len(got), "dir": d}, None, J, {}


# ------------------------------------------------------------------------------------------------ client homes

def make_home(prefix, st_port=PORT_ST, hub_port=PORT_HUB, files=True, apps=False, files_dir=None, extra_cfg=None,
              files_in_base=None):
    """(base, home, cfg, paths) - a ClientHome with client.json + API key; folders under <base>."""
    base = c.new_tmp_dir("u13 " + prefix)
    home = c.ensure_dir(os.path.join(base, "HomeCloudAgent"))
    c.ensure_dir(os.path.join(home, "secrets"))
    with open(os.path.join(home, "secrets", "apikey.txt"), "w", encoding="ascii", newline="") as f:
        f.write(c.API_KEY + "\r\n")
    fdir = files_dir or os.path.join(base, "env", "UserProfile", "Home Cloud")     # the v2 join's folder: no re-point
    if files_in_base:
        fdir = os.path.join(base, files_in_base)
    adir = os.path.join(base, "Desktop", "APPLICATIONS")
    if files:
        c.ensure_dir(fdir)
    if apps:
        c.ensure_dir(adir)
    cfg = {"schema": 1, "name": "home-pc", "server": "asus", "server_fqdn": "asus.example.ts.net",
           "hub": "http://127.0.0.1:%d/" % hub_port,
           "files_root": fdir if files else None, "apps_root": adir if apps else None,
           "folders": {"apps": adir if apps else None, "files": fdir if files else None, "rt": None, "extra": {}},
           "device_id": c.OWN_ID, "server_device_id": c.SERVER_ID, "gui": "127.0.0.1:%d" % st_port,
           "agent_version": "2.0.0"}
    if extra_cfg:
        cfg.update(extra_cfg)
    c.write_json(os.path.join(home, "client.json"), cfg)
    shutil.copyfile(c.AGENT_PS1, os.path.join(home, "agent.ps1"))
    shutil.copyfile(c.AGENT_VBS, os.path.join(home, "agent.vbs"))
    return base, home, cfg, {"files": fdir if files else None, "apps": adir if apps else None}


def write_pc_layout(folder, kind="files", keep=None, first_lines=None):
    """the v2 PC layout as the join writes it: .stkeep (optional) + .stignore (pc template) + .stglobalignore"""
    c.ensure_dir(folder)
    c.ensure_dir(os.path.join(folder, ".stfolder"))
    if keep is not None:
        with open(os.path.join(folder, ".stkeep"), "wb") as fh:
            fh.write(keep_text(keep))
    pre = "".join(l + "\n" for l in (first_lines or [])).encode()
    with open(os.path.join(folder, ".stignore"), "wb") as fh:
        fh.write(pre + fixture("stignore-%s.txt" % kind))
    with open(os.path.join(folder, ".stglobalignore"), "wb") as fh:
        fh.write(fixture("stglobalignore.txt"))


def write_v1_layout(folder, kind="files"):
    """a v1 PC: the server part only (no keep section), as the v1 join wrote it"""
    c.ensure_dir(folder)
    c.ensure_dir(os.path.join(folder, ".stfolder"))
    data = fixture("stignore-%s.txt" % kind)
    i = data.find(b"\n// ==== Home Cloud keep section")
    with open(os.path.join(folder, ".stignore"), "wb") as fh:
        fh.write(data[:i + 1])
    with open(os.path.join(folder, ".stglobalignore"), "wb") as fh:
        fh.write(fixture("stglobalignore.txt"))


def env_for(base, extra=None):
    e = {"HOMECLOUD_TEST_DESKTOP": os.path.join(base, "env", "UserProfile", "Desktop"),
         "HOMECLOUD_TEST_STARTMENU": os.path.join(base, "env", "StartMenu Programs"),
         "HOMECLOUD_TEST_OPEN_LOG": os.path.join(base, "opened.txt"),
         "HOMECLOUD_TEST_RECYCLE": os.path.join(base, "Recycle Bin"),
         "HOMECLOUD_TEST_STARTUP": os.path.join(base, "env", "Startup")}
    if extra:
        e.update(extra)
    return {k: v for k, v in e.items() if v is not None}


def profile(base):
    return os.path.join(base, "env", "UserProfile")


def app_root(base):
    """%LOCALAPPDATA%\\Programs\\Home Cloud of the test profile: where the agent installs the desktop app"""
    return os.path.join(profile(base), "AppData", "Local", "Programs", "Home Cloud")


def run_once(home, base, extra_env=None, timeout=180):
    rc, out, so, se = c.run_agent_once(home, base, extra_env=env_for(base, extra_env), timeout=timeout)
    return rc, out, so, se


def run_ps_text(text, base, extra_env=None, timeout=240):
    """runs a PowerShell script text (in a .ps1 file) with the isolated environment; returns (rc, stdout, stderr)"""
    p = os.path.join(base, "snippet %d.ps1" % int(time.time() * 1000))
    with open(p, "w", encoding="ascii", newline="\r\n") as fh:
        fh.write(text)
    return c.run_ps(p, base, timeout=timeout, extra_env=env_for(base, extra_env))


def lib_snippet(home, body):
    """a script that loads agent.ps1 as a library for this ClientHome, sets the runtime up and runs <body>; the last
    line of stdout is the JSON of $out"""
    return ("$ErrorActionPreference = 'Stop'\n"
            ". '%s' -Library -ClientHome '%s'\n"
            "[void](Initialize-HcRuntime -NoSyncthingStart)\n"
            "$cfg = $script:Hc.cfg\n"
            "$out = [ordered]@{}\n"
            "%s\n"
            "[Console]::Out.WriteLine((ConvertTo-HcJson $out))\n") % (os.path.join(home, "agent.ps1"), home, body)


def run_lib(home, base, body, extra_env=None, timeout=240):
    rc, so, se = run_ps_text(lib_snippet(home, body), base, extra_env, timeout)
    lines = [l for l in so.splitlines() if l.strip().startswith("{")]
    out = json.loads(lines[-1]) if lines else None
    return rc, out, so, se


def write_cmd(home, cid, action, args=None, at=None):
    d = c.ensure_dir(os.path.join(home, "state", "cmd"))
    o = {"schema": 1, "id": cid, "action": action, "op": action, "args": args or {}, "at": at or time.time(),
         "from": "app", "pid": 1, "timeout_s": 120}
    with open(os.path.join(d, cid + ".json.tmp"), "w", encoding="utf-8") as fh:
        json.dump(o, fh)
    os.replace(os.path.join(d, cid + ".json.tmp"), os.path.join(d, cid + ".json"))


def cmd_result(home, cid):
    p = os.path.join(home, "state", "cmd", cid + ".result.json")
    return c.read_json(p) if os.path.exists(p) else None


def agent_log(home):
    p = os.path.join(home, "agent.log")
    return c.rt(p) if os.path.exists(p) else ""


# ------------------------------------------------------------------------------------------------ the fake desktop app

FAKE_APP_CS = r'''
using System;
using System.IO;
using System.Threading;
using System.Diagnostics;
// Fake "Home Cloud.exe" for the U13 tests: <home>\app\Home Cloud.exe. Writes <home>\state\app\presence.json every
// 0.5 s ({pid, visible}); --tray = hidden. Honours quit-for-update.json only while hidden (writes the ack, deletes the
// request and its presence file, exits). A file "fake-visible" in state\app makes it visible; "fake-exit" ends it.
static class FakeApp {
    static string J(string s) { return "\"" + s.Replace("\\", "\\\\").Replace("\"", "\\\"") + "\""; }
    static int Main(string[] args) {
        string exe = Process.GetCurrentProcess().MainModule.FileName;
        string home = Path.GetDirectoryName(Path.GetDirectoryName(exe));
        string ctl = Path.Combine(home, "state", "app");
        Directory.CreateDirectory(ctl);
        bool tray = Array.IndexOf(args, "--tray") >= 0;
        int pid = Process.GetCurrentProcess().Id;
        string pres = Path.Combine(ctl, "presence.json");
        File.AppendAllText(Path.Combine(ctl, "fake-starts.txt"), pid + " " + string.Join(" ", args) + "\r\n");
        while (true) {
            bool visible = !tray || File.Exists(Path.Combine(ctl, "fake-visible"));
            double now = (DateTime.UtcNow - new DateTime(1970, 1, 1)).TotalSeconds;
            string p = "{\"schema\":1,\"pid\":" + pid + ",\"exe\":" + J(exe) + ",\"version\":\"fake\",\"mode\":\"app\",\"visible\":" +
                (visible ? "true" : "false") + ",\"started\":" + ((long)now) + ",\"at\":" + ((long)now) + "}";
            try { File.WriteAllText(pres + ".tmp", p); if (File.Exists(pres)) File.Delete(pres); File.Move(pres + ".tmp", pres); } catch { }
            if (File.Exists(Path.Combine(ctl, "fake-exit"))) { try { File.Delete(pres); } catch { } return 0; }
            string req = Path.Combine(ctl, "quit-for-update.json");
            if (!visible && File.Exists(req)) {
                string text = File.ReadAllText(req);
                int i = text.IndexOf("\"id\"");
                string id = "";
                if (i >= 0) { int a = text.IndexOf('"', text.IndexOf(':', i) + 1); int b = text.IndexOf('"', a + 1); id = text.Substring(a + 1, b - a - 1); }
                File.WriteAllText(Path.Combine(ctl, "quit-for-update.ack.json"), "{\"id\":" + J(id) + ",\"pid\":" + pid + ",\"at\":" + ((long)now) + ",\"restart\":true}");
                File.Delete(req);
                try { File.Delete(pres); } catch { }
                return 0;
            }
            Thread.Sleep(500);
        }
    }
}
'''

_FAKE_APP = None


def fake_app_exe():
    """compiles the fake app once per test run (into _tmp\\fake app\\Home Cloud.exe) and returns its path"""
    global _FAKE_APP
    if _FAKE_APP and os.path.exists(_FAKE_APP):
        return _FAKE_APP
    d = c.ensure_dir(os.path.join(c.TMP_ROOT, "fake app build"))
    src = os.path.join(d, "FakeApp.cs")
    with open(src, "w", encoding="ascii") as fh:
        fh.write(FAKE_APP_CS)
    exe = os.path.join(d, "Home Cloud.exe")
    if not os.path.exists(exe):
        p = subprocess.run([CSC, "/nologo", "/target:winexe", "/out:" + exe, src], capture_output=True, timeout=120,
                           stdin=subprocess.DEVNULL, creationflags=0x08000000)
        if p.returncode != 0:
            raise AssertionError("csc failed: %s %s" % (p.stdout, p.stderr))
    _FAKE_APP = exe
    return exe


def build_app_zip(version="2.0.0", extra_files=None, tamper=None, unlisted=None):
    """a U14-style package: build.json {schema 1, version, files {name: {sha256, size}}} + the files at the top"""
    with open(fake_app_exe(), "rb") as fh:
        exe = fh.read()
    files = {"Home Cloud.exe": exe, "HomeCloud.ico": b"ICO-" + version.encode()}
    files.update(extra_files or {})
    build = {"schema": 1, "version": version,
             "files": {n: {"sha256": sha_hex(b).upper(), "size": len(b)} for n, b in sorted(files.items())}}
    if tamper:
        files[tamper] = files[tamper] + b"x"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("build.json", json.dumps(build, sort_keys=True))
        for n in sorted(files):
            z.writestr(n, files[n])
        for n, b in (unlisted or {}).items():
            z.writestr(n, b)
    data = buf.getvalue()
    return data, {"version": version, "sha256": sha_hex(data).upper(), "size": len(data)}


def start_fake_app(home, tray=True):
    exe = os.path.join(home, "app", "Home Cloud.exe")
    args = [exe] + (["--tray"] if tray else [])
    p = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         cwd=os.path.dirname(exe))
    pres = os.path.join(home, "state", "app", "presence.json")
    c.wait_until(lambda: os.path.exists(pres), 10)
    return p


def stop_fake_apps(home):
    """ends every fake app process started from this home (by its exe path)"""
    for pid, name, cl in c.processes_matching(home):
        if name.lower() == "home cloud.exe":
            c.kill_pids([pid])
