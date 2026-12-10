"""venv for new apps (spec 4.5) with a REAL venv and a local wheel built by hand (zipfile; nothing is downloaded or
installed anywhere but the throwaway venv inside the test folder). pip runs only with --no-index --find-links."""
from __future__ import annotations

import base64
import hashlib
import json
import subprocess
import unittest
import zipfile
from pathlib import Path

from u5_support import (PYTHON, ErrorLog, Health, age, base_conf, copy_dummy, deployer, fresh_dir, make_ctx,
                        quiet_logging, remove_dir, settle)

from hub import launcherio
from hub import venv as hvenv
from hub.deploy import run_cmd


def build_wheel(dst_dir: Path, name: str = "u5demo", version: str = "1.0", value: int = 42) -> Path:
    files = {f"{name}/__init__.py": f"VALUE = {value}\n".encode(),
             f"{name}-{version}.dist-info/METADATA":
                 f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n".encode(),
             f"{name}-{version}.dist-info/WHEEL":
                 b"Wheel-Version: 1.0\nGenerator: u5-test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"}
    record = []
    for path, data in files.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
        record.append(f"{path},sha256={digest},{len(data)}")
    record.append(f"{name}-{version}.dist-info/RECORD,,")
    files[f"{name}-{version}.dist-info/RECORD"] = ("\n".join(record) + "\n").encode()
    dst_dir.mkdir(parents=True, exist_ok=True)
    whl = dst_dir / f"{name}-{version}-py3-none-any.whl"
    with zipfile.ZipFile(whl, "w", zipfile.ZIP_DEFLATED) as z:
        for path, data in files.items():
            z.writestr(path, data)
    return whl


def runner(cmd, cwd, env_extra, timeout):
    import os
    env = dict(os.environ)
    env.update(env_extra or {})
    return run_cmd(cmd, cwd, env, timeout)


class RealVenv(unittest.TestCase):
    def setUp(self):
        quiet_logging()
        self.home = fresh_dir("venv")
        self.wheels = self.home / "wheels"
        build_wheel(self.wheels)

    def tearDown(self):
        remove_dir(self.home)

    def test_ensure_reuse_and_missing_wheel(self):
        live = self.home / "live"
        req = self.home / "requirements.txt"
        req.write_text("u5demo==1.0\n")
        conf = {"pip_find_links": str(self.wheels), "pip_no_index": True}
        v = hvenv.ensure(live, req, PYTHON, False, conf, runner, timeout=600)
        self.assertTrue(v["created"])
        self.assertTrue(v["venv"].startswith(".venv-"))
        r = subprocess.run([v["python"], "-c", "import u5demo; print(u5demo.VALUE)"], capture_output=True, text=True,
                           timeout=60)
        self.assertEqual(r.stdout.strip(), "42")
        self.assertFalse(hvenv.ensure(live, req, PYTHON, False, conf, runner)["created"])     # reused
        req.write_text("u5missing==1.0\n")
        with self.assertRaises(hvenv.VenvError) as cm:
            hvenv.ensure(live, req, PYTHON, False, conf, runner, timeout=600)
        self.assertEqual(str(cm.exception),
                         "package u5missing needs a source build; set allow_source_build or ask Claude")
        removed = hvenv.prune(live, [v["venv"]])
        self.assertEqual(len(removed), 1)                                     # the half-built second venv
        self.assertTrue((live / v["venv"]).is_dir())


class VenvDeploy(unittest.TestCase):
    def setUp(self):
        quiet_logging()
        self.home = fresh_dir("venvdeploy")
        build_wheel(self.home / "wheels")
        self.ctx = make_ctx(self.home, base_conf(pip_find_links=str(self.home / "wheels"), pip_no_index=True))
        self.errors = ErrorLog()
        self.d = deployer(self.ctx, Health())

    def tearDown(self):
        self.errors.close()
        remove_dir(self.home)
        self.assertEqual(self.errors.records, [])

    def test_tests_and_launcher_use_the_venv(self):
        app = copy_dummy(self.ctx.paths.apps_ws / "Weather Board", manifest={"requirements": "requirements.txt"})
        (app / "requirements.txt").write_text("u5demo==1.0\n")
        (app / "tests" / "test_dep.py").write_text(
            "import unittest\nimport u5demo\n\nclass D(unittest.TestCase):\n"
            "    def test_dep(self):\n        self.assertEqual(u5demo.VALUE, 42)\n")
        age(app, 3600)
        settle(self.d, 3)
        st = self.d.get_state("weather-board")
        self.assertEqual(st["state"], "live", st)
        self.assertTrue(st["venv"].startswith(".venv-"))
        e = launcherio.get(self.ctx.paths.launcher_apps, "weather-board")
        self.assertTrue(e["cmd"][0].endswith(st["venv"] + "\\Scripts\\python.exe"), e["cmd"])
        rec = self.d.deploys("weather-board")[-1]
        self.assertIn("3 passed", rec["tests"])
        self.assertTrue(any(s["name"] == "dependencies" and s["ok"] for s in rec["steps"]))
        log = Path(rec["log"]).read_text(encoding="utf-8")
        self.assertIn("----- pip -----", log)


if __name__ == "__main__":
    unittest.main()
