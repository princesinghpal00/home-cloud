"""U10 remote access (agent 2.0.12): runs u10_remote_tests.ps1, which dot-sources agent.ps1 -Library and checks the
agent's own handling of the hub's remote actions (fs-list / fs-read / fs-write / fs-delete / run / review): allowed
cases work, and secrets, trading apps, Syncthing's files, system folders, odd paths and a switched-off PC are refused
by the agent itself. Also the tray review staying once due (desktop-galdt6a, 2026-12-14).
"""
import json
import os
import unittest

import u10_common as c


class TestRemote(unittest.TestCase):
    def test_remote_checks(self):
        base = c.new_tmp_dir("remote")
        recycle = os.path.join(base, "recycle")
        os.makedirs(recycle, exist_ok=True)
        rc, out, err = c.run_ps(os.path.join(c.HERE, "u10_remote_tests.ps1"), base,
                                args=["-AgentPath", c.AGENT_PS1, "-WorkDir", base], timeout=300,
                                extra_env={"HOMECLOUD_TEST_RECYCLE": recycle})
        results = [json.loads(ln) for ln in (x.strip() for x in out.splitlines()) if ln.startswith("{")]
        self.assertEqual(rc, 0, "rc=%s stderr=%s" % (rc, err[-3000:]))
        self.assertGreaterEqual(len(results), 13, out[-3000:])
        for r in results:
            with self.subTest(r["name"]):
                self.assertTrue(r["ok"], r["detail"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
