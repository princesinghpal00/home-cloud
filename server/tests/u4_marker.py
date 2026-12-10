"""U4: engine marker engine.json (spec 5.1) with a mocked MachineGuid; the live path is never written."""
from __future__ import annotations

import json
import os
import re
import unittest

from u4_support import FAKE_GUID, OTHER_GUID, fresh_dir, remove_dir

from hub import engine_marker as em
from hub.engine_marker import Marker, MarkerError

APPS = {"reverse-trading": r"C:\stage\Reverse Trading", "hankotrade": r"C:\stage\Hankotrade App"}


class MarkerTests(unittest.TestCase):
    def setUp(self):
        self.d = fresh_dir("marker")
        self.path = self.d / "engine.json"
        self.m = Marker(self.path, guid_fn=lambda: FAKE_GUID, allow_live_write=False)

    def tearDown(self):
        remove_dir(self.d)

    def raw(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    def test_create(self):
        self.assertEqual(self.m.validate()[0], False)
        m = self.m.write(APPS)
        data = self.path.read_bytes()
        self.assertFalse(data.startswith(b"\xef\xbb\xbf"))
        self.assertNotIn(b"\r\n", data)
        r = self.raw()
        self.assertEqual(r, m)
        self.assertEqual(r["schema"], 1)
        self.assertIs(r["enabled"], True)
        self.assertEqual(r["machine"], "asus")
        self.assertEqual(r["machine_guid"], FAKE_GUID)
        self.assertEqual(r["apps"], APPS)
        self.assertIs(r["clientid_lookup_verified"], False)
        self.assertRegex(r["created"], r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$")
        self.assertEqual(self.m.validate(), (True, "ok"))

    def test_write_again_updates_apps_only(self):
        first = self.m.write(APPS)
        self.m.set(enabled=False, standby_reason="test")
        apps2 = dict(APPS, **{"trading-view-copy": r"C:\stage\TVC"})
        self.m.write(apps2)
        r = self.raw()
        self.assertEqual(r["apps"], apps2)
        self.assertIs(r["enabled"], False)                 # write() never re-enables
        self.assertEqual(r["created"], first["created"])

    def test_guid_case_insensitive(self):
        self.m.write(APPS)
        upper = Marker(self.path, guid_fn=lambda: FAKE_GUID.upper(), allow_live_write=False)
        self.assertEqual(upper.validate(), (True, "ok"))

    def test_foreign_marker_refused(self):
        foreign = Marker(self.path, guid_fn=lambda: OTHER_GUID, allow_live_write=False)
        foreign.write(APPS)
        before = self.path.read_bytes()
        with self.assertRaises(MarkerError):
            self.m.write(APPS)
        with self.assertRaises(MarkerError):
            self.m.set(enabled=False)
        self.assertEqual(self.path.read_bytes(), before)
        ok, why = self.m.validate()
        self.assertFalse(ok)
        self.assertIn("machine_guid", why)

    def test_garbled_and_fix(self):
        self.path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(MarkerError):
            self.m.write(APPS)
        self.assertFalse(self.m.validate()[0])
        fixed = self.m.fix(APPS)
        self.assertEqual(fixed["machine_guid"], FAKE_GUID)
        self.assertEqual(self.m.validate(), (True, "ok"))
        backups = list(self.d.glob("engine.json.bak-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(encoding="utf-8"), "{not json")

    def test_fix_keeps_own_flags(self):
        self.m.write(APPS)
        self.m.set(enabled=False, standby_reason="claimed by home-pc", clientid_lookup_verified=True)
        old = self.raw()
        fixed = self.m.fix({"x": r"C:\x"})
        self.assertIs(fixed["enabled"], False)
        self.assertIs(fixed["clientid_lookup_verified"], True)
        self.assertEqual(fixed["standby_reason"], "claimed by home-pc")
        self.assertEqual(fixed["created"], old["created"])
        self.assertEqual(fixed["apps"], {"x": r"C:\x"})

    def test_fix_foreign(self):
        Marker(self.path, guid_fn=lambda: OTHER_GUID, allow_live_write=False).write(APPS)
        Marker(self.path, guid_fn=lambda: OTHER_GUID, allow_live_write=False).set(enabled=False)
        fixed = self.m.fix(APPS)
        self.assertIs(fixed["enabled"], True)
        self.assertEqual(fixed["machine_guid"], FAKE_GUID)

    def test_set(self):
        self.m.write(APPS)
        r = self.m.set(enabled=False, standby_reason="x" * 500)
        self.assertIs(r["enabled"], False)
        self.assertIn("disabled_at", r)
        self.assertEqual(len(r["standby_reason"]), 300)
        self.assertEqual(self.m.validate(), (True, "standby (enabled:false)"))
        r = self.m.set(enabled=True)
        self.assertIs(r["enabled"], True)
        self.assertNotIn("standby_reason", r)
        r = self.m.set(clientid_lookup_verified=True)
        self.assertIs(r["clientid_lookup_verified"], True)
        with self.assertRaises(MarkerError):
            self.m.set(machine_guid=OTHER_GUID)
        with self.assertRaises(MarkerError):
            self.m.set(schema=2)
        self.path.unlink()
        with self.assertRaises(MarkerError):
            self.m.set(enabled=True)

    def test_no_apps_invalid(self):
        self.m.write({})
        ok, why = self.m.validate()
        self.assertFalse(ok)
        self.assertIn("no apps", why)

    def test_live_path_guard(self):
        existed = em.LIVE_PATH.exists()
        before = em.LIVE_PATH.read_bytes() if existed else None
        live = Marker(em.LIVE_PATH, guid_fn=lambda: FAKE_GUID, allow_live_write=True)
        self.assertEqual(os.environ.get("HUB_STAGING"), "1")
        for call in (lambda: live.write(APPS), lambda: live.set(enabled=False), lambda: live.fix(APPS)):
            with self.assertRaises(MarkerError):
                call()
        saved = os.environ.pop("HUB_STAGING")
        try:
            no_live = Marker(em.LIVE_PATH, guid_fn=lambda: FAKE_GUID, allow_live_write=False)
            with self.assertRaises(MarkerError):
                no_live.write(APPS)
        finally:
            os.environ["HUB_STAGING"] = saved
        self.assertEqual(em.LIVE_PATH.exists(), existed)
        if existed:
            self.assertEqual(em.LIVE_PATH.read_bytes(), before)

    def test_real_guid_read(self):
        g = em.read_guid()
        self.assertRegex(g, re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I))

    def test_module_level_api_on_temp_path(self):
        p = self.d / "m2" / "engine.json"
        m = em.write(APPS, path=p)
        self.assertEqual(m["machine_guid"].lower(), em.read_guid().lower())
        self.assertIs(em.set(path=p, enabled=False)["enabled"], False)
        self.assertIs(em.read(path=p)["enabled"], False)

    def test_apps_from_conf(self):
        conf = {"legacy": {"a": {"live": r"C:\a"}, "b": {"name": "no live"}, "c": "junk"}}
        self.assertEqual(em.apps_from_conf(conf, test=True), {"a": r"C:\a"})
        self.assertEqual(em.apps_from_conf({"legacy": {}}, test=True), {})
        self.assertEqual(em.apps_from_conf({"legacy": {}}, test=False), em.DEFAULT_APPS)


if __name__ == "__main__":
    unittest.main()
