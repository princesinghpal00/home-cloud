"""U10 agent library tests: runs u10_lib_tests.ps1, which dot-sources agent.ps1 -Library and checks the pure
functions (state priorities, keeper backoff, log filter/rotation, report shape, notify, whitelist, update checks, icons)
and the H11 progress parts (byte-weighted pct, per-folder blocks, rate/ETA from injected samples, texts, tray view,
upload tracker, ring icon drawing at 0/50/100 %, the progress window built and filled without showing, then disposed).
"""
import json
import os
import unittest

import u10_common as c


class TestLibrary(unittest.TestCase):
    def test_library_checks(self):
        base = c.new_tmp_dir("lib")
        rc, out, err = c.run_ps(os.path.join(c.HERE, "u10_lib_tests.ps1"), base,
                                args=["-AgentPath", c.AGENT_PS1, "-WorkDir", base], timeout=300)
        results = []
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("{"):
                results.append(json.loads(line))
        self.assertEqual(rc, 0, "rc=%s stderr=%s" % (rc, err[-3000:]))
        self.assertEqual(err.strip(), "", err[-3000:])
        self.assertGreaterEqual(len(results), 33, out[-3000:])      # 25 U10 checks + 8 H11 checks
        names = [r["name"] for r in results]
        self.assertEqual(len([n for n in names if n.startswith("H11 ")]), 8, names)
        failed = [r for r in results if not r["ok"]]
        for r in results:
            with self.subTest(r["name"]):
                self.assertTrue(r["ok"], r["detail"])
        self.assertEqual(failed, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
