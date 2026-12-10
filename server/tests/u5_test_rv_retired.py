"""Review fix dataloss-9: an app retired because its folder was gone, whose folder then comes back, starts again WITH
its old data\\ (copied back from the retired copy, which stays untouched) instead of an empty data-seed."""
from __future__ import annotations

import shutil
import unittest
from pathlib import Path

from u5_support import age, copy_dummy, settle, wait_until
from u5_test_pipeline import Base


class RetiredAppComesBack(Base):
    def test_old_data_comes_back_with_the_folder(self):
        app = self.first_deploy()
        (self.live() / "data").mkdir(exist_ok=True)
        (self.live() / "data" / "notes.json").write_text('{"kept": true}')
        shutil.rmtree(app)
        self.d.tick()
        wait_until(lambda: (self.d.tick(), self.state()["state"] == "retired")[1], 5, 0.2)
        retired = Path(self.state()["retired_to"])
        self.assertTrue((retired / "data" / "notes.json").exists())
        # the folder comes back (the owner moved it back, a PC re-synced it)
        app = copy_dummy(self.ws / "Weather Board", version="2")
        age(app, 3600)
        settle(self.d, 3)
        st = self.state()
        self.assertEqual(st["state"], "live", st)
        self.assertEqual((self.live() / "data" / "notes.json").read_text(), '{"kept": true}')
        self.assertTrue((retired / "data" / "notes.json").exists(), "the retired copy is left as it is")


if __name__ == "__main__":
    unittest.main()
