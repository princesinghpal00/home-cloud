"""U4: hub.json defaults, validation, test-instance isolation, the paths object."""
from __future__ import annotations

import json
import unittest
from pathlib import Path

from u4_support import CODE_ROOT, fresh_dir, remove_dir

from hub import LIVE_HOME
from hub import config as C

U = C.USERPROFILE


class Defaults(unittest.TestCase):
    def setUp(self):
        self.home = fresh_dir("config")

    def tearDown(self):
        remove_dir(self.home)

    def test_test_defaults_stay_in_home(self):
        conf = C.load(self.home)
        self.assertTrue(conf.test)
        for k, v in conf["paths"].items():
            if k != "python":
                self.assertTrue(C._inside(v, self.home), f"{k}={v}")
        self.assertEqual(conf["syncthing"]["gui"], "")
        self.assertEqual(conf["syncthing"]["listen"], "")
        self.assertTrue(conf["syncthing"]["stop_on_exit"])
        self.assertFalse(conf["tailnet"]["enabled"])
        self.assertEqual(conf["ports"]["hub"], 0)
        self.assertEqual(conf["legacy"], {})
        self.assertEqual(conf["apphealth"]["apps"], {})
        self.assertFalse(conf["compress"]["lzx_nightly"])
        self.assertFalse(conf["hub"]["reload"])
        self.assertEqual(conf.file, self.home / "hub.json")
        self.assertFalse(conf.file.exists())                           # load() never writes

    def test_live_defaults_are_valid(self):
        d = C.defaults(LIVE_HOME, test=False)
        d["legacy"] = C.legacy_defaults(live=True)
        C.validate(d)
        self.assertEqual(d["syncthing"]["gui"], "127.0.0.1:8384")
        self.assertEqual(d["syncthing"]["listen"], "tcp://127.0.0.1:22000")
        self.assertEqual(d["ports"]["hub"], 8790)
        self.assertEqual(d["paths"]["apps_ws"], str(U / "Cloud" / "Apps"))
        self.assertEqual(d["paths"]["launcher_apps"], str(U / "ReverseTradingGateway" / "apps.json"))
        self.assertEqual(d["apphealth"]["apps"], {"reverse-trading": 8770, "hankotrade": 8784,
                                                  "trading-view-copy": 8771})
        self.assertEqual(set(d["legacy"]), {"reverse-trading", "hankotrade", "trading-view-copy"})
        self.assertTrue(d["tailnet"]["enabled"] and d["compress"]["lzx_nightly"] and d["hub"]["reload"])
        self.assertEqual(C.legacy_defaults(live=False), {})

    def test_file_and_overrides_merge(self):
        (self.home / "hub.json").write_text(json.dumps({"syncthing": {"max_kbps": 1000}, "ports": {"hub": 18850}}),
                                            encoding="utf-8")
        conf = C.load(self.home, overrides={"ports": {"new_min": 18860}})
        self.assertEqual(conf["syncthing"]["max_kbps"], 1000)
        self.assertEqual(conf["syncthing"]["exe"], C.defaults(self.home, True)["syncthing"]["exe"])
        self.assertEqual((conf["ports"]["hub"], conf["ports"]["new_min"]), (18850, 18860))
        alt = self.home / "alt" / "other.json"
        alt.parent.mkdir()
        alt.write_text(json.dumps({"ports": {"hub": 18851}}), encoding="utf-8")
        self.assertEqual(C.load(self.home, alt)["ports"]["hub"], 18851)
        (self.home / "hub.json").write_text("{broken", encoding="utf-8")
        with self.assertRaises(C.ConfigError):
            C.load(self.home)

    def test_validation(self):
        bad = [
            {"syncthing": {"gui": "0.0.0.0:18383", "listen": "tcp://127.0.0.1:18000"}},
            {"syncthing": {"gui": "127.0.0.1:18383", "listen": "tcp://0.0.0.0:18000"}},
            {"syncthing": {"gui": "127.0.0.1:18383", "listen": ""}},
            {"syncthing": {"gui": "", "listen": "tcp://127.0.0.1:18000"}},
            {"syncthing": {"gui": "127.0.0.1:18383", "listen": "tcp://100.200.1.1:18000"}},
            {"syncthing": {"gui": "127.0.0.1:18383", "listen": "quic://127.0.0.1:18000"}},
            {"syncthing": {"max_kbps": "fast"}},
            {"paths": {"apps_ws": "relative\\Apps"}},
            {"tailnet": {"legacy_http": {"80": "http://10.0.0.1:9770"}}},
            {"compress": {"window": ["3:30", "06:00"]}},
            {"compress": {"dirs": ["relative"]}},
            {"apphealth": {"apps": {"x": 0}}},
            {"schema": 2},
        ]
        for over in bad:
            with self.assertRaises(C.ConfigError, msg=json.dumps(over)):
                C.load(self.home, overrides=over)
        ok = C.load(self.home, overrides={"syncthing": {"gui": "localhost:18383",
                                                        "listen": "tcp://100.85.250.28:18000"}})
        self.assertEqual(C.gui_port(ok["syncthing"]["gui"]), 18383)
        self.assertEqual(C.listen_port(ok["syncthing"]["listen"]), 18000)

    def test_isolation(self):
        refused = [
            {"paths": {"apps_ws": str(U / "Cloud" / "Apps")}},
            {"paths": {"files_ws": str(LIVE_HOME / "x")}},
            {"paths": {"launcher_apps": str(U / "ReverseTradingGateway" / "apps.json")}},
            {"paths": {"live_apps_root": str(U / "OneDrive" / "Desktop" / "APPLICATIONS")}},
            {"paths": {"server_downloads": str(U / "Downloads")}},
            {"paths": {"new_apps_live": str(U / "ServerApps")}},
            {"syncthing": {"home": str(LIVE_HOME / "syncthing-home")}},
            {"syncthing": {"exe": str(LIVE_HOME / "syncthing" / "syncthing.exe")}},
            {"syncthing": {"gui": "127.0.0.1:8384", "listen": "tcp://127.0.0.1:18000"}},
            {"syncthing": {"gui": "127.0.0.1:8390", "listen": "tcp://127.0.0.1:18000"}},
            {"syncthing": {"gui": "127.0.0.1:18383", "listen": "tcp://127.0.0.1:22000"}},
            {"ports": {"hub": 8790}},
            {"ports": {"hub": 9770}},
            {"apphealth": {"apps": {"rt": 8770}}},
            {"compress": {"dirs": [str(U / "OneDrive" / "Desktop")]}},
            {"legacy": {"rt": {"live": str(U / "OneDrive" / "Desktop" / "Reverse Trading APp" / "Reverse Trading")}}},
        ]
        for over in refused:
            with self.assertRaises(C.ConfigError, msg=json.dumps(over)):
                C.load(self.home, overrides=over)
        conf = C.load(self.home, overrides={"tailnet": {"enabled": True}})
        self.assertFalse(conf["tailnet"]["enabled"])
        with self.assertRaises(C.ConfigError):
            C.load(self.home, U / "Downloads" / "hub.json")             # config file in a live place
        with self.assertRaises(C.ConfigError):
            C.load(LIVE_HOME, test=True)
        self.assertFalse(LIVE_HOME.exists() and not LIVE_HOME.is_dir())
        with self.assertRaises(C.ConfigError):
            C.check_port_for_instance(8790, self.home)
        C.check_port_for_instance(18805, self.home)
        C.check_port_for_instance(8790, LIVE_HOME)                    # the live hub may

    def test_update_and_save(self):
        conf = C.load(self.home)
        conf.update_and_save(lambda c: c["syncthing"].__setitem__("max_kbps", 2000))
        self.assertEqual(json.loads(conf.file.read_text(encoding="utf-8"))["syncthing"]["max_kbps"], 2000)
        before = conf.file.read_bytes()
        with self.assertRaises(C.ConfigError):
            conf.update_and_save(lambda c: c["paths"].__setitem__("apps_ws", str(U / "Cloud" / "Apps")))
        self.assertEqual(conf.file.read_bytes(), before)
        self.assertEqual(conf["paths"]["apps_ws"], str(self.home / "Cloud" / "Apps"))
        self.assertEqual(conf.get_path("syncthing.max_kbps"), 2000)
        self.assertIsNone(conf.get_path("syncthing.nope"))
        self.assertEqual(conf.get_path("a.b", 5), 5)

    def test_paths(self):
        conf = C.load(self.home)
        p = C.Paths(self.home, conf, conf.file)
        self.assertEqual(p.hub_py, CODE_ROOT / "hub.py")
        self.assertTrue(p.hub_py.is_file())
        self.assertEqual(p.web, CODE_ROOT / "web")
        self.assertEqual(p.marker, self.home / "engine.json")
        self.assertEqual(p.st_secrets, self.home / "secrets" / "syncthing.json")
        self.assertEqual(p.claim_file, self.home / "Cloud" / "Files" / ".server" / "engine-claim.json")
        self.assertEqual(p.server_dir, self.home / "Cloud" / "Apps" / "_server")
        self.assertEqual(p.pythonw.name.lower(), "pythonw.exe")
        self.assertTrue(all(C._inside(d, self.home) for d in p.tree()))
        self.assertIn("marker", p.as_dict())
        self.assertEqual(p.template("stglobalignore.txt"), CODE_ROOT / "templates" / "stglobalignore.txt")
        self.assertFalse(C.is_live_home(self.home))
        self.assertTrue(C.is_live_home(Path(str(LIVE_HOME).upper())))


if __name__ == "__main__":
    unittest.main()
