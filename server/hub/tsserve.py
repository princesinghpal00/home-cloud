"""Tailscale Serve reconcile (spec 2.1, 8, 9/U4 "tsserve"). ADD-ONLY: never removes or resets anything.

Every 60 s (live hub only): read `tailscale serve status --json`; when tailnet.tcp_approved is true and TCP 22000 is
missing, add `--tcp=22000 tcp://127.0.0.1:22000`; re-add any missing legacy HTTP entry (80/8771/8784 -> gateway).
Test instances get a FakeRunner: tailscale is never executed.
Command forms are the ones launcher.py already uses on asus (`serve --bg --yes --http=<port> <target>`).
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import time

_log = logging.getLogger("hub.tsserve")
TAILSCALE = r"C:\Program Files\Tailscale\tailscale.exe"
NO_WINDOW = 0x08000000


class RealRunner:
    def __init__(self, exe: str = TAILSCALE):
        self.exe = exe

    def __call__(self, args: list, timeout: float = 30) -> tuple:
        try:
            r = subprocess.run([self.exe] + list(args), capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=timeout, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
            return r.returncode, (r.stdout or ""), (r.stderr or "")
        except (OSError, subprocess.SubprocessError) as e:
            return -1, "", f"{type(e).__name__}: {e}"


class FakeRunner:
    """Records calls instead of running tailscale. `status_json` is what `serve status --json` returns."""

    def __init__(self, status_json: str = "{}"):
        self.status_json = status_json
        self.calls: list = []

    def __call__(self, args: list, timeout: float = 30) -> tuple:
        self.calls.append(list(args))
        if args[:3] == ["serve", "status", "--json"]:
            return 0, self.status_json, ""
        return 0, "", ""


def parse_status(text: str) -> dict:
    """`tailscale serve status --json` -> {"tcp": {port: forward target or "http"/"https"}, "http": {port: proxy}}.
    TCP map: {"22000": {"TCPForward": "127.0.0.1:22000"}, "80": {"HTTP": true}}.
    Web map: {"asus.tailxxxx.ts.net:80": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:9770"}}}}."""
    try:
        data = json.loads(text) if text and text.strip() else {}
    except ValueError:
        raise ValueError("tailscale serve status is not JSON") from None
    if not isinstance(data, dict):
        raise ValueError("tailscale serve status is not a JSON object")
    tcp, http = {}, {}
    for port, h in (data.get("TCP") or {}).items():
        try:
            p = int(port)
        except (TypeError, ValueError):
            continue
        h = h or {}
        if h.get("TCPForward"):
            tcp[p] = str(h["TCPForward"])
        elif h.get("HTTPS"):
            tcp[p] = "https"
        elif h.get("HTTP"):
            tcp[p] = "http"
        else:
            tcp[p] = ""
    for hostport, cfg in (data.get("Web") or {}).items():
        try:
            p = int(str(hostport).rsplit(":", 1)[1])
        except (ValueError, IndexError):
            continue
        handler = ((cfg or {}).get("Handlers") or {}).get("/") or {}
        http[p] = str(handler.get("Proxy") or handler.get("Path") or handler.get("Text") or "")
    return {"tcp": tcp, "http": http}


def _forward_ok(target: str, port: int) -> bool:
    t = target.lower().replace("tcp://", "")
    return t in (f"127.0.0.1:{port}", f"localhost:{port}")


class TsServe:
    def __init__(self, ctx, runner=None):
        self.ctx = ctx
        tn = ctx.conf["tailnet"]
        self.enabled = bool(tn.get("enabled")) and not ctx.test
        if runner is None:
            runner = RealRunner() if (self.enabled and os.path.exists(TAILSCALE)) else FakeRunner()
        if ctx.test and isinstance(runner, RealRunner):
            raise RuntimeError("a test instance may never run the real tailscale")
        self.runner = runner
        self.last = {"checked_at": None, "ok": None, "error": "", "tcp": {}, "http": {}, "actions": []}

    # -- commands --
    def tcp_port(self) -> int:
        return int(self.ctx.conf["tailnet"]["tcp_port"])

    def cmd_add_tcp(self) -> list:
        p = self.tcp_port()
        return ["serve", "--bg", "--yes", f"--tcp={p}", f"tcp://127.0.0.1:{p}"]

    def cmd_off_tcp(self) -> list:
        return ["serve", f"--tcp={self.tcp_port()}", "off"]           # spec 9/U4 form, verbatim

    @staticmethod
    def cmd_add_http(port: int, target: str) -> list:
        return ["serve", "--bg", "--yes", f"--http={port}", target]

    def read(self) -> dict:
        rc, out, err = self.runner(["serve", "status", "--json"])
        if rc != 0:
            raise RuntimeError(f"tailscale serve status failed ({rc}): {(out + err).strip()[:300]}")
        return parse_status(out)

    # -- reconcile --
    def plan(self, have: dict) -> list:
        """The commands needed (add-only) for the current status."""
        tn = self.ctx.conf["tailnet"]
        todo = []
        p = self.tcp_port()
        if tn.get("tcp_approved"):
            cur = have["tcp"].get(p)
            if cur is None:
                todo.append(("tcp", p, self.cmd_add_tcp()))
            elif not _forward_ok(cur, p):
                todo.append(("conflict", p, None))
        for port_s, target in (tn.get("legacy_http") or {}).items():
            port = int(port_s)
            cur = have["http"].get(port)
            if cur is None and have["tcp"].get(port) in (None, ""):
                todo.append(("http", port, self.cmd_add_http(port, target)))
            elif cur is not None and cur != target:
                todo.append(("conflict", port, None))
        return todo

    def reconcile(self) -> list:
        actions = []
        reload_ = getattr(self.ctx.conf, "reload_if_changed", None)
        if callable(reload_):
            # `hub.py serve-tcp off` runs in another process and saves hub.json: never re-add the TCP entry from a
            # stale in-memory tcp_approved=true
            reload_()
        try:
            have = self.read()
        except (RuntimeError, ValueError) as e:
            self.last.update(checked_at=time.time(), ok=False, error=str(e))
            _log.warning("%s", e)
            return actions
        for kind, port, cmd in self.plan(have):
            if kind == "conflict":
                self.ctx.alarms.raise_(f"tailnet-{port}", "amber",
                                       f"Tailnet port {port} points somewhere unexpected; the hub leaves it as it is.")
                actions.append({"port": port, "action": "conflict"})
                continue
            rc, out, err = self.runner(cmd)
            ok = rc == 0
            actions.append({"port": port, "action": f"add-{kind}", "ok": ok})
            if ok:
                _log.info("tailnet port %s added (%s)", port, " ".join(cmd))
                self.ctx.alarms.clear(f"tailnet-{port}")
            else:
                _log.error("tailnet port %s could not be added (%s): %s", port, rc, (out + err).strip()[:300])
                self.ctx.alarms.raise_(f"tailnet-{port}", "amber",
                                       f"Could not publish tailnet port {port}: {(out + err).strip()[:200]}")
        bad = {a["port"] for a in actions if a["action"] == "conflict" or not a.get("ok", True)}
        for port in [self.tcp_port()] + [int(p) for p in self.ctx.conf["tailnet"].get("legacy_http") or {}]:
            if port not in bad:
                self.ctx.alarms.clear(f"tailnet-{port}")
        self.last.update(checked_at=time.time(), ok=True, error="", tcp=have["tcp"], http=have["http"],
                         actions=actions)
        return actions

    def serve_tcp(self, on: bool) -> tuple:
        """`hub.py serve-tcp on|off`: set tcp_approved and add/remove the TCP entry. Returns (rc, output)."""
        self.ctx.conf.update_and_save(lambda c: c["tailnet"].__setitem__("tcp_approved", bool(on)))
        cmd = self.cmd_add_tcp() if on else self.cmd_off_tcp()
        rc, out, err = self.runner(cmd)
        return rc, (out + err).strip()

    def status(self) -> dict:
        s = dict(self.last)
        s.update(enabled=self.enabled, tcp_approved=bool(self.ctx.conf["tailnet"].get("tcp_approved")),
                 fake=isinstance(self.runner, FakeRunner))
        return s

    def run_loop(self) -> None:
        if self.enabled:
            self.ctx.every("tailnet-serve", 60, self.reconcile, first_delay_s=5)
