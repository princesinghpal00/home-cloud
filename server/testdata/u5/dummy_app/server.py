"""U5 test dummy app: answers every GET with JSON on 127.0.0.1:<port> (--port N, or PORT from the launcher).

The tests rewrite VERSION and MODE:
  MODE = ""       normal
  MODE = "fail"   exits at once (an app that never starts)
  MODE = "crash"  answers for 3 s, then exits (a crash loop under the launcher)
"""
import json
import os
import sys
import threading
import time
import http.server

VERSION = "1"
MODE = ""
STARTED = time.time()


def port() -> int:
    if "--port" in sys.argv:
        return int(sys.argv[sys.argv.index("--port") + 1])
    return int(os.environ.get("PORT", "0"))


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"ok": True, "version": VERSION, "started": STARTED, "pid": os.getpid()}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def main() -> int:
    if MODE == "fail":
        print("dummy app: failing on purpose", flush=True)
        return 2
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port()), Handler)
    if MODE == "crash":
        threading.Timer(3.0, lambda: os._exit(3)).start()
    print(f"dummy app {VERSION} on {srv.server_address}", flush=True)
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
