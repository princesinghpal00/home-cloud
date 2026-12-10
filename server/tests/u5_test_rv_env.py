"""Review fix windows-3: the launcher's own PORT / APP_PORT / HOST (inherited by the hub when the launcher starts it)
must not leak into an app's staged tests, its venv/pip runs or its import check: an app reading PORT would bind the
launcher's port (or the live app's) during a deploy."""
from __future__ import annotations

import os
import sys
import types
import unittest

from u5_test_pipeline import Base

LEAK = {"PORT": "8790", "APP_PORT": "8771", "HOST": "0.0.0.0"}


class LauncherEnvDoesNotLeak(Base):
    def setUp(self):
        super().setUp()
        self.saved = {k: os.environ.get(k) for k in LEAK}
        os.environ.update(LEAK)

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        super().tearDown()

    def test_clean_env(self):
        env = self.d.clean_env()
        for k in LEAK:
            self.assertNotIn(k, {x.upper() for x in env}, k)
        self.assertIn("PATH", {x.upper() for x in env})

    def test_test_env(self):
        info = types.SimpleNamespace(conf={"env_test": {"TVC_PORT": "18871"}}, id="x")
        stage = self.home / "stage-x"
        stage.mkdir()
        env = self.d.test_env(info, stage, sys.executable)
        for k in LEAK:
            self.assertNotIn(k, {x.upper() for x in env}, k)
        self.assertEqual(env["TVC_PORT"], "18871")                  # the app's own test port still comes through
        self.assertEqual(env["HUB_STAGING"], "1")

    def test_venv_runner(self):
        seen = {}

        def runner(cmd, cwd, env, timeout):
            seen.update(env)
            return 0, "", False

        self.d.runner = runner
        self.d._venv_runner(["x"], str(self.home), {"PIP_NO_INPUT": "1"}, 10)
        for k in LEAK:
            self.assertNotIn(k, {x.upper() for x in seen}, k)
        self.assertEqual(seen["PIP_NO_INPUT"], "1")


if __name__ == "__main__":
    unittest.main()
