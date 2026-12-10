"""TEST-ONLY hub module: a small stand-in for U11's agents module (H5 contract), so T7 can run join.ps1 and the
real agent against a hub test instance without U11. Load it with PYTHONPATH=<tests> and
`hub.py serve --modules u7_fake_agents,hub.pairing`. Never part of a live hub.

  ctx.agents.get(device_id) -> latest report + report_age_s (or None); ctx.agents.list()
  GET  /agent/agent.ps1, /agent/agent.vbs   the files `hub.py init` copied to <home>\\agent\\
  GET  /agent/version                       {"version","sha256"} from <home>\\agent\\version.json
  POST /api/agent/report                    403 "unknown device" unless the device is in devices.json; else stores
                                            the report and answers {"ok","open_questions":0,"notify":[],"actions":[],"agent"}
  POST /api/agent/result                    stored, {"ok":true}
  GET  /api/test/agent-reports              every stored report (test helper)
"""
from __future__ import annotations

import json
import threading
import time

from hub.web import HttpError, json_body


class FakeAgents:
    def __init__(self, ctx):
        self.ctx = ctx
        self._lock = threading.Lock()
        self._reports: dict = {}
        self.results: list = []

    def known(self, dev: str) -> bool:
        d = self.ctx.state.read_json("devices.json", default=None)
        devs = (d or {}).get("devices") if isinstance(d, dict) else None
        return isinstance(devs, dict) and dev in devs

    def store(self, dev: str, report: dict) -> None:
        with self._lock:
            self._reports[dev] = {"at": time.time(), "report": report}

    def get(self, dev: str):
        with self._lock:
            r = self._reports.get(dev)
            if not r:
                return None
            out = dict(r["report"])
            out["report_age_s"] = round(time.time() - r["at"], 1)
            return out

    def list(self) -> list:
        with self._lock:
            devs = list(self._reports)
        return [x for x in (self.get(d) for d in devs) if x]


def _agent_info(ctx) -> dict:
    v = ctx.state.read_json(ctx.paths.agent / "version.json", default=None)
    if not isinstance(v, dict) or not v.get("sha256"):
        raise HttpError(404, "no agent on this hub (run hub.py init)")
    return {"version": str(v.get("version") or ""), "sha256": str(v["sha256"]).upper()}


def start(ctx):
    fa = FakeAgents(ctx)
    ctx.agents = fa
    web = getattr(ctx, "web", None)
    if web is None:
        return fa

    @web.route("GET", "/agent/version")
    def agent_version(req):
        return 200, _agent_info(ctx)

    @web.route("GET", "/agent/<name>")
    def agent_file(req):
        name = req["params"]["name"]
        if name not in ("agent.ps1", "agent.vbs"):
            raise HttpError(404, "not found")
        p = ctx.paths.agent / name
        if not p.is_file():
            raise HttpError(404, f"{name} is missing")
        return 200, p.read_bytes(), "text/plain; charset=utf-8"

    @web.route("POST", "/api/agent/report", max_body=256 * 1024)
    def agent_report(req):
        b = json_body(req)
        dev = str(b.get("device_id") or "")
        if not dev or not fa.known(dev):
            raise HttpError(403, "unknown device")
        fa.store(dev, b)
        return 200, {"ok": True, "open_questions": 0, "notify": [], "actions": [], "agent": _agent_info(ctx)}

    @web.route("POST", "/api/agent/result", max_body=256 * 1024)
    def agent_result(req):
        fa.results.append(json_body(req))
        return 200, {"ok": True}

    @web.route("GET", "/api/test/agent-reports")
    def agent_reports(req):
        return 200, {"reports": fa.list(), "results": fa.results[-20:]}

    return fa


if __name__ == "__main__":
    print(json.dumps({"module": __name__, "doc": __doc__.splitlines()[0]}))
