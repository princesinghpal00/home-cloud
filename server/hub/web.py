"""HTTP server and router for the hub (spec 7 "JSON API", docs/INTERFACES.md section 4).

route(method, pattern)(handler(req) -> (status, obj|bytes|str|File|None[, ctype[, headers]]))
req = {method, path, query, query_all, body, headers, params, json, json_error, client, ctx}

Security on every request: Host must be 127.0.0.1:<port> or localhost:<port>; only GET/HEAD/POST; POST needs
"X-HUB: 1" and no Origin or a local one. Binds 127.0.0.1 only, with SO_EXCLUSIVEADDRUSE (a second hub cannot bind).
"""
from __future__ import annotations

import ctypes
import http.server
import json
import logging
import mimetypes
import os
import re
import socket
import socketserver
import threading
import time
import traceback
import urllib.parse
from pathlib import Path

_log = logging.getLogger("hub.web")

ORIGIN_RE = re.compile(r"^http://(127\.0\.0\.1|localhost):\d+$")
DEFAULT_MAX_BODY = 1024 * 1024
STATIC_TYPES = {".html": "text/html; charset=utf-8", ".htm": "text/html; charset=utf-8",
                ".js": "text/javascript; charset=utf-8", ".mjs": "text/javascript; charset=utf-8",
                ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png",
                ".ico": "image/x-icon", ".json": "application/json; charset=utf-8",
                ".txt": "text/plain; charset=utf-8", ".woff2": "font/woff2", ".map": "application/json",
                ".webmanifest": "application/manifest+json"}
SECURITY_HEADERS = {"X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer"}


class HttpError(Exception):
    def __init__(self, status: int, message: str, **extra):
        super().__init__(message)
        self.status = int(status)
        self.message = str(message)
        self.extra = extra


class File:
    """Return as a body to stream a file."""

    def __init__(self, path, ctype: str | None = None, filename: str | None = None, headers: dict | None = None):
        self.path = Path(path)
        self.ctype = ctype or mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        self.filename = filename
        self.headers = dict(headers or {})


class Request(dict):
    """The request dict; keys are also readable as attributes."""

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name) from None


def json_body(req) -> dict:
    if req.get("json_error"):
        raise HttpError(400, f"bad JSON body: {req['json_error']}")
    body = req.get("json")
    if not isinstance(body, dict):
        raise HttpError(400, "a JSON object body is required")
    return body


# ---- TCP owner lookup (which process opened a connection to us) --------------------------------------------------

class _TcpRow(ctypes.Structure):
    _fields_ = [("state", ctypes.c_ulong), ("local_addr", ctypes.c_ulong), ("local_port", ctypes.c_ulong),
                ("remote_addr", ctypes.c_ulong), ("remote_port", ctypes.c_ulong), ("pid", ctypes.c_ulong)]


def tcp_table() -> list:
    """[(state, local_ip, local_port, remote_ip, remote_port, pid)] for IPv4 TCP (GetExtendedTcpTable). [] if unavailable."""
    if os.name != "nt":
        return []
    try:
        iphlp = ctypes.WinDLL("iphlpapi")
    except OSError:
        return []
    size = ctypes.c_ulong(0)
    TCP_TABLE_OWNER_PID_ALL, AF_INET = 5, 2
    iphlp.GetExtendedTcpTable(None, ctypes.byref(size), False, AF_INET, TCP_TABLE_OWNER_PID_ALL, 0)
    for _ in range(3):
        buf = ctypes.create_string_buffer(size.value + 4096)
        rc = iphlp.GetExtendedTcpTable(buf, ctypes.byref(size), False, AF_INET, TCP_TABLE_OWNER_PID_ALL, 0)
        if rc == 0:
            break
        if rc != 122:                     # ERROR_INSUFFICIENT_BUFFER
            return []
    else:
        return []
    n = ctypes.c_ulong.from_buffer(buf).value
    rows = (_TcpRow * n).from_buffer(buf, ctypes.sizeof(ctypes.c_ulong))
    out = []
    for r in rows:
        out.append((r.state, socket.inet_ntoa(r.local_addr.to_bytes(4, "little")), socket.ntohs(r.local_port & 0xFFFF),
                    socket.inet_ntoa(r.remote_addr.to_bytes(4, "little")), socket.ntohs(r.remote_port & 0xFFFF), r.pid))
    return out


MIB_TCP_STATE_LISTEN = 2


def pid_listening(port: int) -> int | None:
    for st, lip, lport, _rip, _rport, pid in tcp_table():
        if st == MIB_TCP_STATE_LISTEN and lport == port and lip in ("127.0.0.1", "0.0.0.0"):
            return pid
    return None


def peer_pid(req) -> int | None:
    """The pid of the process that opened this request's TCP connection (None if unknown)."""
    cached = req.get("_peer_pid", -1)
    if cached != -1:
        return cached
    pid = None
    client = req.get("client") or ("", 0)
    server_port = req.get("_server_port") or 0
    for _st, lip, lport, _rip, rport, p in tcp_table():
        if lip == "127.0.0.1" and lport == client[1] and rport == server_port:
            pid = p
            break
    req["_peer_pid"] = pid
    return pid


_gw_cache = {"at": 0.0, "pids": set(), "ports": ()}


def gateway_pids(ports, max_age: float = 30.0) -> set:
    now = time.monotonic()
    ports = tuple(ports)
    if now - _gw_cache["at"] > max_age or _gw_cache["ports"] != ports:
        pids = set()
        for p in ports:
            pid = pid_listening(p)
            if pid:
                pids.add(pid)
        _gw_cache.update(at=now, pids=pids, ports=ports)
    return set(_gw_cache["pids"])


def from_gateway(req) -> bool:
    """True when the request did not come straight from a local program: forwarded/Tailscale headers, a Host other
    than 127.0.0.1:<port>/localhost:<port>, or the TCP peer is the gateway process (the pid listening on 9770)."""
    h = req.get("headers") or {}
    if any(k.startswith("x-forwarded-") or k.startswith("tailscale-") or k == "forwarded" for k in h):
        return True
    port = req.get("_server_port") or 0
    if (h.get("host") or "").lower() not in (f"127.0.0.1:{port}", f"localhost:{port}"):
        return True
    web = req.get("_web")
    gw_ports = getattr(web, "gateway_ports", (9770,)) if web else (9770,)
    pid = peer_pid(req)
    if pid is None:
        return True                       # the peer process is unknown: fail closed (local-only routes refuse)
    if pid in gateway_pids(gw_ports):
        return True
    # the gateway may have restarted (a new pid) since the 30 s cache was filled: look again, at most once a second
    return pid in gateway_pids(gw_ports, max_age=1.0)


# ---- router ------------------------------------------------------------------------------------------------------

_PLACEHOLDER = re.compile(r"<([A-Za-z_][A-Za-z0-9_]*)(?::(path))?>")


def compile_pattern(pattern: str) -> re.Pattern | None:
    """None for an exact pattern; else an anchored regex with named groups."""
    if "<" not in pattern:
        return None
    out, pos = [], 0
    for m in _PLACEHOLDER.finditer(pattern):
        out.append(re.escape(pattern[pos:m.start()]))
        out.append(f"(?P<{m.group(1)}>.+)" if m.group(2) else f"(?P<{m.group(1)}>[^/]+)")
        pos = m.end()
    out.append(re.escape(pattern[pos:]))
    return re.compile("^" + "".join(out) + "$")


class _Route:
    __slots__ = ("method", "pattern", "regex", "handler", "max_body", "local_only")

    def __init__(self, method, pattern, regex, handler, max_body, local_only):
        self.method, self.pattern, self.regex = method, pattern, regex
        self.handler, self.max_body, self.local_only = handler, max_body, local_only


class _Server(http.server.ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True
    request_queue_size = 64

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = host
        self.server_port = port


class Web:
    def __init__(self, ctx=None, port: int = 0, static_dir=None, host: str = "127.0.0.1"):
        self.ctx = ctx
        self.host = host
        self.port = int(port)
        self.static_dir = Path(static_dir) if static_dir else None
        self.gateway_ports = (9770,)
        self._exact: dict = {}
        self._patterns: list = []
        self._order: list = []
        self._lock = threading.Lock()
        self._server: _Server | None = None
        self._thread: threading.Thread | None = None
        self.started = None
        self.requests = 0
        self.add_route("GET", "/", self._static_index)
        self.add_route("GET", "/web/<rest:path>", self._static_file)

    # -- registration --
    def route(self, method: str, pattern: str, *, max_body: int = DEFAULT_MAX_BODY, local_only: bool = False):
        def deco(fn):
            self.add_route(method, pattern, fn, max_body=max_body, local_only=local_only)
            return fn
        return deco

    def add_route(self, method: str, pattern: str, handler, *, max_body: int = DEFAULT_MAX_BODY,
                  local_only: bool = False) -> None:
        method = method.upper()
        if method not in ("GET", "POST"):
            raise ValueError(f"route method must be GET or POST, not {method}")
        if not pattern.startswith("/"):
            raise ValueError(f"route pattern must start with '/': {pattern!r}")
        rx = compile_pattern(pattern)
        r = _Route(method, pattern, rx, handler, int(max_body), bool(local_only))
        with self._lock:
            if (method, pattern) in self._order:
                raise ValueError(f"route {method} {pattern} is already registered")
            self._order.append((method, pattern))
            if rx is None:
                self._exact[(method, pattern)] = r
            else:
                self._patterns.append(r)

    def routes(self) -> list:
        with self._lock:
            return list(self._order)

    def find(self, method: str, path: str):
        """(route, params) or (None, allowed_methods)."""
        look = "GET" if method == "HEAD" else method
        with self._lock:
            r = self._exact.get((look, path))
            if r is not None:
                return r, {}
            for r in self._patterns:
                if r.method == look:
                    m = r.regex.match(path)
                    if m:
                        return r, m.groupdict()
            allowed = {meth for (meth, pat) in self._exact if pat == path}
            for r in self._patterns:
                if r.regex.match(path):
                    allowed.add(r.method)
        return None, allowed

    # -- lifecycle --
    def bind(self) -> None:
        """Bind 127.0.0.1:<port> exclusively (raises OSError if taken). Does not serve yet."""
        self._server = _Server((self.host, self.port), _make_handler(self))
        self.port = self._server.server_port

    def start(self) -> None:
        if self._server is None:
            self.bind()
        self.started = time.time()
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.25},
                                        name="hub-web", daemon=True)
        self._thread.start()
        _log.info("listening on http://%s:%s/", self.host, self.port)

    def stop(self) -> None:
        srv = self._server
        if srv is None:
            return
        try:
            if self._thread is not None:
                srv.shutdown()
        finally:
            srv.server_close()
            self._server = None

    def url(self, path: str = "/") -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    # -- static files --
    def _static_index(self, req):
        if self.static_dir is None:
            raise HttpError(404, "no web folder")
        p = self.static_dir / "index.html"
        if not p.is_file():
            raise HttpError(404, "index.html missing")
        return 200, File(p, STATIC_TYPES[".html"], headers={"Cache-Control": "no-cache"})

    def _static_file(self, req):
        if self.static_dir is None:
            raise HttpError(404, "no web folder")
        rel = req["params"]["rest"]
        parts = rel.split("/")
        if (not rel or "\\" in rel or ":" in rel or "\x00" in rel or rel.startswith("/")
                or any(p in ("", ".", "..") for p in parts)):
            raise HttpError(404, "not found")
        base = os.path.realpath(self.static_dir)
        full = os.path.realpath(os.path.join(base, *parts))
        if not full.startswith(base + os.sep) or not os.path.isfile(full):
            raise HttpError(404, "not found")
        ext = os.path.splitext(full)[1].lower()
        ctype = STATIC_TYPES.get(ext) or mimetypes.guess_type(full)[0] or "application/octet-stream"
        return 200, File(full, ctype, headers={"Cache-Control": "no-cache"})


def _make_handler(web: Web):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "HomeCloudHub"
        sys_version = ""
        timeout = 60

        def log_message(self, fmt, *args):          # silence the default stderr access log
            pass

        def do_GET(self):
            self._handle("GET")

        def do_HEAD(self):
            self._handle("HEAD")

        def do_POST(self):
            self._handle("POST")

        def _other(self):
            self._send_error(405, "method not allowed", close=True)

        do_PUT = do_PATCH = do_DELETE = do_OPTIONS = do_TRACE = do_CONNECT = _other

        # -- helpers --
        def _send(self, status: int, body, ctype: str | None = None, headers: dict | None = None,
                  close: bool = False, cache: str = "no-store"):
            extra = dict(headers or {})
            stream = None
            if isinstance(body, File):
                f = body
                try:
                    size = f.path.stat().st_size
                    stream = open(f.path, "rb")
                except OSError:
                    return self._send_error(404, "not found")
                ctype = ctype or f.ctype
                if f.filename:
                    extra.setdefault("Content-Disposition", f'attachment; filename="{f.filename}"')
                for k, v in f.headers.items():
                    extra.setdefault(k, v)
                data = b""
            elif body is None:
                data = b""
            elif isinstance(body, (bytes, bytearray)):
                data = bytes(body)
                ctype = ctype or "application/octet-stream"
            elif isinstance(body, str):
                data = body.encode("utf-8")
                ctype = ctype or "text/plain; charset=utf-8"
            else:
                data = json.dumps(body, ensure_ascii=False, default=str).encode("utf-8")
                ctype = ctype or "application/json; charset=utf-8"
            try:
                self.send_response(status)
                if ctype:
                    self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(size if stream else len(data)))
                hdrs = dict(SECURITY_HEADERS)
                hdrs["Cache-Control"] = cache
                hdrs.update(extra)
                for k, v in hdrs.items():
                    self.send_header(k, str(v))
                if close:
                    self.send_header("Connection", "close")
                    self.close_connection = True
                self.end_headers()
                if self.command != "HEAD":
                    if stream:
                        while True:
                            chunk = stream.read(65536)
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                    elif data:
                        self.wfile.write(data)
            except (ConnectionError, OSError):
                self.close_connection = True
            finally:
                if stream:
                    stream.close()

        def _send_error(self, status: int, message: str, close: bool = False, **extra):
            self._send(status, {"ok": False, "error": message, **extra}, close=close)

        # -- main --
        def _handle(self, method: str):
            t0 = time.monotonic()
            web.requests += 1
            status = 500
            split = urllib.parse.urlsplit(self.path)
            path = urllib.parse.unquote(split.path or "/")
            try:
                status = self._dispatch(method, path, split.query)
            except Exception:
                _log.error("request %s %s failed:\n%s", method, path, traceback.format_exc())
                try:
                    self._send_error(500, "internal error", close=True)
                except Exception:
                    pass
            if method == "POST" or status >= 400:
                _log.info("%s %s -> %s (%d ms)", method, path, status, (time.monotonic() - t0) * 1000)

        def _dispatch(self, method: str, path: str, query: str) -> int:
            headers = {k.lower(): v for k, v in self.headers.items()}
            host = (headers.get("host") or "").lower()
            if host not in (f"127.0.0.1:{web.port}", f"localhost:{web.port}"):
                self._send_error(403, "bad host", close=True)
                return 403
            if "\x00" in path:
                self._send_error(400, "bad path", close=True)
                return 400
            if method == "POST":
                if headers.get("x-hub") != "1":
                    self._send_error(403, "missing X-HUB header", close=True)
                    return 403
                origin = headers.get("origin")
                if origin is not None and not ORIGIN_RE.match(origin):
                    self._send_error(403, "bad origin", close=True)
                    return 403
            route, params = web.find(method, path)
            if route is None:
                if params:
                    self._send(405, {"ok": False, "error": "method not allowed"},
                               headers={"Allow": ", ".join(sorted(params))}, close=method == "POST")
                    return 405
                self._send_error(404, "not found", close=method == "POST")
                return 404
            body = b""
            if method == "POST":
                cl = headers.get("content-length")
                if headers.get("transfer-encoding"):
                    self._send_error(411, "chunked bodies are not accepted; send Content-Length", close=True)
                    return 411
                if cl is None:
                    self._send_error(411, "Content-Length required", close=True)
                    return 411
                try:
                    n = int(cl)
                    if n < 0:
                        raise ValueError
                except ValueError:
                    self._send_error(400, "bad Content-Length", close=True)
                    return 400
                if n > route.max_body:
                    self._send_error(413, f"body too large (max {route.max_body} bytes)", close=True)
                    return 413
                body = self.rfile.read(n) if n else b""
                if len(body) != n:
                    self.close_connection = True
                    return 400
            q_all = urllib.parse.parse_qs(query, keep_blank_values=True)
            req = Request(method=method, path=path, query={k: v[0] for k, v in q_all.items()}, query_all=q_all,
                          body=body, headers=headers, params=params, json=None, json_error="",
                          client=self.client_address[:2], ctx=web.ctx, _server_port=web.port, _web=web)
            if body:
                ctype = headers.get("content-type", "")
                if "json" in ctype or body[:1] in (b"{", b"["):
                    try:
                        req["json"] = json.loads(body.decode("utf-8-sig"))
                    except (ValueError, UnicodeDecodeError) as e:
                        req["json_error"] = str(e)[:200]
            if route.local_only and from_gateway(req):
                self._send_error(403, "this route answers only programs on this computer")
                return 403
            try:
                res = route.handler(req)
            except HttpError as e:
                self._send_error(e.status, e.message, **e.extra)
                return e.status
            except ValueError as e:
                self._send_error(400, str(e) or "bad request")
                return 400
            except PermissionError as e:
                self._send_error(403, str(e) or "forbidden")
                return 403
            except (FileNotFoundError, KeyError) as e:
                self._send_error(404, (str(e) or "not found").strip("'\""))
                return 404
            except RuntimeError as e:
                self._send_error(409, str(e) or "conflict")
                return 409
            except TimeoutError as e:
                self._send_error(504, str(e) or "timed out")
                return 504
            except Exception:
                _log.error("handler %s %s raised:\n%s", method, path, traceback.format_exc())
                self._send_error(500, "internal error")
                return 500
            status, body_out, ctype, extra = _unpack(res)
            cache = "no-cache" if isinstance(body_out, File) and route.handler in (web._static_file, web._static_index) \
                else "no-store"
            self._send(status, body_out, ctype, extra, cache=cache)
            return status

    return Handler


def _unpack(res):
    if isinstance(res, (dict, list)):
        return 200, res, None, None
    if res is None:
        return 204, None, None, None
    if not isinstance(res, tuple) or not 2 <= len(res) <= 4:
        raise TypeError("handler must return (status, body[, ctype[, headers]])")
    status = int(res[0])
    body = res[1]
    ctype = res[2] if len(res) > 2 else None
    extra = res[3] if len(res) > 3 else None
    return status, body, ctype, extra
