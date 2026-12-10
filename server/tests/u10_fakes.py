"""Fake Syncthing REST server and fake Home Cloud hub for the U10 agent tests (127.0.0.1 only).

FakeSyncthing mimics the Syncthing 2.1.7 REST shapes recorded from the real binary (see UNIT-REPORT.md):
  GET  /rest/noauth/health, /rest/system/status, /rest/system/version, /rest/system/connections,
       /rest/config/folders, /rest/db/status, /rest/db/completion, /rest/folder/errors, /rest/system/error
  POST /rest/db/scan, /rest/system/pause, /rest/system/resume, /rest/system/restart
Every /rest/ call except /rest/noauth/* needs X-API-Key (403 "CSRF Error" otherwise, like the real one).

FakeHub implements POST /api/agent/report, POST /api/agent/result and GET /agent/agent.ps1 with a scripted reply.
"""
import copy
import json
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import u10_common as c


class _Server(ThreadingHTTPServer):
    allow_reuse_address = False     # never share a port on Windows
    daemon_threads = True


def _iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(ts)) + time.strftime("%z", time.localtime(ts))[:3] + ":" + \
        time.strftime("%z", time.localtime(ts))[3:]


def default_st_state():
    folders = ["apps", "files"]
    st = {
        "apikey": c.API_KEY,
        "my_id": c.OWN_ID,
        "server_id": c.SERVER_ID,
        "version": "v2.1.7",
        "uptime": 3600,
        "start_time": _iso(time.time() - 3600),
        "health_ok": True,
        "connections": {c.SERVER_ID: {"connected": True, "paused": False, "address": "100.85.250.28:22000",
                                      "clientVersion": "v2.1.7", "type": "tcp-client"}},
        "last_dial": {},
        "config_folders": [{"id": f, "label": f.capitalize(), "path": "C:\\x\\" + f, "paused": False,
                            "devices": [{"deviceID": c.OWN_ID}, {"deviceID": c.SERVER_ID}]} for f in folders],
        "db_status": {f: {"state": "idle", "needFiles": 0, "needBytes": 0, "needTotalItems": 0, "pullErrors": 0,
                          "error": "", "invalid": "", "errors": 0} for f in folders},
        "completion": {f: {"completion": 100, "needBytes": 0, "needItems": 0, "needDeletes": 0,
                           "remoteState": "valid"} for f in folders},
        "folder_errors": {f: None for f in folders},
        "system_errors": None,
        # /rest/system/connections "total" byte counters (H11 rate fallback); may be callables
        "total_in": 0,
        "total_out": 0,
    }
    return st


def _val(x):
    """State entries may be callables (time-varying values for the H11 rate tests)."""
    return x() if callable(x) else x


class FakeSyncthing:
    def __init__(self, port=c.PORT_FAKE_ST):
        self.port = port
        self.state = default_st_state()
        self.requests = []
        self.lock = threading.Lock()
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, obj=None, raw=None):
                body = raw if raw is not None else (json.dumps(obj, indent=2) + "\n").encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json" if raw is None else "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _handle(self, method):
                u = urllib.parse.urlsplit(self.path)
                q = dict(urllib.parse.parse_qsl(u.query, keep_blank_values=True))
                body = b""
                if method in ("POST", "PATCH"):
                    n = int(self.headers.get("Content-Length") or 0)
                    if n:
                        body = self.rfile.read(n)
                with fake.lock:
                    st = fake.state
                    fake.requests.append({"method": method, "path": u.path, "query": q,
                                          "has_key": self.headers.get("X-API-Key") == st["apikey"],
                                          "host": self.headers.get("Host"), "body": body})
                    if u.path == "/rest/noauth/health":
                        if st["health_ok"]:
                            return self._send(200, {"status": "OK"})
                        return self._send(500, {"status": "starting"})
                    if not u.path.startswith("/rest/"):
                        return self._send(404, raw=b"404 page not found\n")
                    if self.headers.get("X-API-Key") != st["apikey"]:
                        return self._send(403, raw=b"CSRF Error\n")
                    p = u.path
                    if method == "GET":
                        if p == "/rest/system/status":
                            return self._send(200, {"myID": st["my_id"], "uptime": st["uptime"],
                                                    "startTime": st["start_time"], "lastDialStatus": st["last_dial"],
                                                    "pathSeparator": "\\"})
                        if p == "/rest/system/version":
                            return self._send(200, {"version": st["version"], "os": "windows", "arch": "amd64"})
                        if p == "/rest/system/connections":
                            conns = {}
                            for did, e in st["connections"].items():
                                d = {"at": "0001-01-01T00:00:00Z", "inBytesTotal": 0, "outBytesTotal": 0,
                                     "connected": False, "paused": False, "clientVersion": "", "address": "",
                                     "type": "", "isLocal": False, "crypto": ""}
                                d.update(e)
                                conns[did] = d
                            return self._send(200, {"connections": conns,
                                                    "total": {"at": _iso(time.time()),
                                                              "inBytesTotal": _val(st["total_in"]),
                                                              "outBytesTotal": _val(st["total_out"])}})
                        if p == "/rest/config/folders":
                            return self._send(200, st["config_folders"])
                        if p == "/rest/db/status":
                            f = q.get("folder", "")
                            if f not in st["db_status"]:
                                return self._send(404, raw=b"no such folder\n")
                            d = {"globalBytes": 0, "globalFiles": 0, "localBytes": 0, "localFiles": 0,
                                 "inSyncBytes": 0, "inSyncFiles": 0, "needDeletes": 0, "needDirectories": 0,
                                 "needSymlinks": 0, "receiveOnlyChangedFiles": 0, "sequence": 5,
                                 "stateChanged": _iso(time.time() - 60), "watchError": "", "version": 5}
                            d.update(_val(st["db_status"][f]))
                            return self._send(200, d)
                        if p == "/rest/db/completion":
                            f = q.get("folder", "")
                            if f not in st["completion"]:
                                return self._send(404, raw=b"no such folder\n")
                            d = {"globalBytes": 0, "globalItems": 0, "sequence": 5}
                            d.update(_val(st["completion"][f]))
                            return self._send(200, d)
                        if p == "/rest/folder/errors":
                            f = q.get("folder", "")
                            return self._send(200, {"folder": f, "errors": st["folder_errors"].get(f), "page": 1,
                                                    "perpage": 65536})
                        if p == "/rest/system/error":
                            return self._send(200, {"errors": st["system_errors"]})
                        if p == "/rest/db/localchanged":
                            f = q.get("folder", "")
                            files = st.get("local_changed", {}).get(f, [])
                            per = int(q.get("perpage") or 100)
                            return self._send(200, {"files": files[:per], "page": 1, "perpage": per})
                        return self._send(404, raw=b"404 page not found\n")
                    if method == "PATCH":
                        pre = "/rest/config/folders/"
                        if p.startswith(pre):
                            fid = urllib.parse.unquote(p[len(pre):])
                            for fo in st["config_folders"]:
                                if fo["id"] == fid:
                                    try:
                                        fo.update(json.loads(body.decode("utf-8")))
                                    except ValueError:
                                        return self._send(400, raw=b"bad json\n")
                                    return self._send(200, raw=b"")
                            return self._send(404, raw=b"no such folder\n")
                        return self._send(404, raw=b"404 page not found\n")
                    if method == "POST":
                        if p == "/rest/db/scan":
                            if q.get("folder") not in st["db_status"]:
                                return self._send(500, raw=b"no such folder\n")
                            return self._send(200, raw=b"")
                        if p in ("/rest/system/pause", "/rest/system/resume"):
                            paused = p.endswith("pause")
                            dev = q.get("device")
                            for did, e in st["connections"].items():
                                if not dev or dev == did:
                                    e["paused"] = paused
                                    if paused:
                                        e["connected"] = False
                            return self._send(200, raw=b"")
                        if p == "/rest/system/restart":
                            return self._send(200, {"ok": "restarting"})
                        if p == "/rest/db/revert":
                            f = q.get("folder", "")
                            if f not in st["db_status"]:
                                return self._send(500, raw=b"no such folder\n")
                            return self._send(200, raw=b"")
                        return self._send(404, raw=b"404 page not found\n")
                    return self._send(405, raw=b"method not allowed\n")

            def do_GET(self):
                self._handle("GET")

            def do_POST(self):
                self._handle("POST")

            def do_PATCH(self):
                self._handle("PATCH")

        self.httpd = _Server(("127.0.0.1", port), H)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def reset(self):
        with self.lock:
            self.state = default_st_state()
            self.requests = []

    def posts(self):
        with self.lock:
            return [r for r in self.requests if r["method"] == "POST"]


class FakeHub:
    def __init__(self, port=c.PORT_FAKE_HUB):
        self.port = port
        self.lock = threading.Lock()
        self.reset()
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, obj=None, raw=None, ctype="application/json"):
                body = raw if raw is not None else json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                u = urllib.parse.urlsplit(self.path)
                with fake.lock:
                    fake.gets.append(u.path)
                    if u.path == "/agent/agent.ps1" and fake.agent_ps1 is not None:
                        return self._send(200, raw=fake.agent_ps1, ctype="text/plain; charset=utf-8")
                return self._send(404, {"ok": False, "error": "not found"})

            def do_POST(self):
                u = urllib.parse.urlsplit(self.path)
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                entry = {"path": u.path, "raw": raw, "headers": dict(self.headers.items()),
                         "x_hub": self.headers.get("X-HUB"), "ctype": self.headers.get("Content-Type")}
                try:
                    entry["json"] = json.loads(raw.decode("utf-8"))
                except Exception as e:      # recorded so a test can fail on it
                    entry["json"] = None
                    entry["json_error"] = repr(e)
                with fake.lock:
                    if u.path == "/api/agent/report":
                        fake.reports.append(entry)
                        if self.headers.get("X-HUB") != "1":
                            return self._send(403, {"ok": False, "error": "missing X-HUB header"})
                        if fake.report_status != 200:
                            return self._send(fake.report_status, fake.report_reply)
                        reply = fake.report_reply
                        if callable(reply):
                            reply = reply(entry)
                        return self._send(200, reply)
                    if u.path == "/api/agent/result":
                        fake.results.append(entry)
                        if self.headers.get("X-HUB") != "1":
                            return self._send(403, {"ok": False, "error": "missing X-HUB header"})
                        return self._send(200, {"ok": True})
                    if u.path == "/api/pair/review":
                        fake.reviews.append(entry)
                        if self.headers.get("X-HUB") != "1":
                            return self._send(403, {"ok": False, "error": "missing X-HUB header"})
                        return self._send(200, {"ok": True})
                return self._send(404, {"ok": False, "error": "not found"})

        self.httpd = _Server(("127.0.0.1", port), H)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def reset(self):
        with self.lock:
            self.reports = []
            self.results = []
            self.reviews = []
            self.gets = []
            self.report_status = 200
            self.report_reply = {"ok": True, "open_questions": 0, "notify": [], "actions": [],
                                 "agent": {"version": "2.0.0", "sha256": "0" * 64}}
            self.agent_ps1 = None

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
