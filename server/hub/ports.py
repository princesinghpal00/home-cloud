"""Port allocation for new apps (spec 4.5, 8 "Port clash").

A port is free when it lies in ports.new_min..new_max, is not reserved (8791-8799 live), is not used by another app,
and neither the port nor port+gw_offset (the gateway's port) is listening. A gateway listener already on port+1000
counts as free when its pid equals the pid listening on the gateway's own port (9770): that is the gateway's leftover
listener for a removed app, which it reuses. The port is stored once in state\\apps\\<id>.json.
"""
from __future__ import annotations

import socket

from .web import pid_listening


def listening(port: int) -> bool:
    if pid_listening(port):
        return True
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=0.5):
            return True
    except OSError:
        return False


class Ports:
    def __init__(self, conf: dict, listening_fn=listening, pid_fn=pid_listening):
        p = conf.get("ports") or {}
        d = conf.get("deploy") or {}
        self.lo = int(p.get("new_min", 8800))
        self.hi = int(p.get("new_max", 8899))
        self.reserved = set(int(x) for x in p.get("reserved") or [])
        self.gw_offset = int(d.get("gw_offset", 1000))
        self.gateway_port = int(d.get("gateway_port", 9770))
        self.listening = listening_fn
        self.pid_on = pid_fn

    def gateway_leftover(self, port: int) -> bool:
        gw = self.pid_on(self.gateway_port)
        return gw is not None and self.pid_on(port + self.gw_offset) == gw

    def free(self, port: int, used=()) -> tuple:
        """(ok, why)."""
        if not self.lo <= port <= self.hi:
            return False, f"port {port} is outside {self.lo}-{self.hi}"
        if port in self.reserved:
            return False, f"port {port} is reserved"
        if port in set(used):
            return False, f"port {port} is used by another app"
        if self.listening(port):
            return False, f"port {port} is already in use"
        if self.listening(port + self.gw_offset) and not self.gateway_leftover(port):
            return False, f"the gateway port {port + self.gw_offset} is in use"
        return True, ""

    def allocate(self, wanted="auto", used=()) -> tuple:
        """(port or None, why). `wanted` is the manifest port ("auto" or a fixed number)."""
        if wanted not in (None, "auto"):
            ok, why = self.free(int(wanted), used)
            return (int(wanted), "") if ok else (None, f"the manifest asks for {why}")
        for port in range(self.lo, self.hi + 1):
            ok, _why = self.free(port, used)
            if ok:
                return port, ""
        return None, f"no free port left in {self.lo}-{self.hi}"
