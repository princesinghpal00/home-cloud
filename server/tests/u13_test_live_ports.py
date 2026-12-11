"""U13: the live agent's own tests (simple\\agent\\test-app-install.ps1 and test-rt-book.ps1), adapted to the U13 agent
2.0.0 and run against a LOCAL test hub on a U13 port (19325) - never the live hub, never a real Reverse Trading folder.

u13_app_install_test.ps1: the 1.0.1 installer exactly as the live test checks it (install, current, update, damaged
download, an open app is never replaced, no package, the loop step, the hub address in the shortcuts).
u13_rt_book_test.ps1: 1.0.2 "send-rt-book" with a FAKE Reverse Trading folder (fake data): the newest folder is
found, only the book files go (never config.json, logs, news, supervisor or secret-named files), an unknown device is
refused, nothing is sent when there is no folder or the book is too big, the folder is not changed.
"""
import os
import shutil
import unittest

import u10_common as c
import u13_support as s

PORT = s.PORT_HUB3
HUB = None


def setUpModule():
    global HUB
    HUB = s.CloudFakeHub(port=PORT).start()
    s.fake_app_exe()


def tearDownModule():
    HUB.stop()


class TestLiveAgentTests(unittest.TestCase):
    def run_script(self, name, args):
        base = c.new_tmp_dir("u13 live " + name)
        agent = os.path.join(base, "agent.ps1")
        shutil.copyfile(c.AGENT_PS1, agent)
        argv = [os.path.join(c.HERE, name), "-Agent", agent, "-TmpRoot", base] + args
        rc, so, se = c.run_ps(argv[0], base, args=argv[1:], timeout=300)
        print(so)
        self.assertEqual(se.strip(), "", se)
        self.assertIn("FAILS: 0", so)
        self.assertEqual(rc, 0, so)
        self.assertNotIn("  FAIL ", so)
        return so

    def test_app_install_as_the_live_test(self):
        HUB.reset()
        z, o = s.build_app_zip("2.0.0")
        HUB.app_zip, HUB.app_offer = z, o
        so = self.run_script("u13_app_install_test.ps1", ["-Port", str(PORT), "-Sha", o["sha256"], "-Version", "2.0.0"])
        self.assertGreaterEqual(so.count("  ok   "), 20)

    def test_rt_book_as_the_live_test_with_a_fake_folder(self):
        HUB.reset()
        store = c.new_tmp_dir("u13 rt-book store")
        HUB.rtbook_dir = store
        so = self.run_script("u13_rt_book_test.ps1", ["-Port", str(PORT), "-DeviceId", c.OWN_ID, "-Store", store])
        self.assertGreaterEqual(so.count("  ok   "), 14)
        self.assertEqual(len(HUB.rtbooks), 1)
        sent = HUB.rtbooks[0]
        self.assertEqual(sorted(sent["files"]), ["account.json", "drawings/eurusd.json", "mirror.json", "notes/day1.md"])
        self.assertEqual(sent["body"]["agent_version"], "2.0.10")
        self.assertEqual(sent["body"]["device_id"], c.OWN_ID)
        for data in sent["files"].values():
            self.assertNotIn(b"FAKE-NOT-SENT", data)


if __name__ == "__main__":
    unittest.main(verbosity=2)
