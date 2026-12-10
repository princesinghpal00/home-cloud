import os
import unittest


class Basic(unittest.TestCase):
    def test_staging_env(self):
        self.assertEqual(os.environ.get("HUB_STAGING"), "1")
        self.assertIn("127.0.0.1:9", os.environ.get("HTTPS_PROXY", ""))

    def test_ok(self):
        self.assertTrue(True)


if __name__ == "__main__":
    unittest.main()
