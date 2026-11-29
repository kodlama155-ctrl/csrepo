import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from scanner import catalog, scan_utils
from test_discover import use_scan_root


class ReadmeBridgeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        use_scan_root(self, Path(temporary.name))
        scan_utils.DATA.mkdir(parents=True, exist_ok=True)

    def write_health(self, minutes_ago, **counts):
        stamp = (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago))
        payload = {
            "generated_at": stamp.isoformat().replace("+00:00", "Z"),
            "total": 351, "done": 300,
            "ok": 10, "alive": 2, "dead": 3, "unknown": 285,
        }
        payload.update(counts)
        scan_utils.save_json(scan_utils.DATA / "health.json", payload)

    def test_missing_health_has_no_line(self):
        self.assertIsNone(catalog.bridge_status_line())

    def test_fresh_health_shows_counts(self):
        self.write_health(90)
        line = catalog.bridge_status_line()
        self.assertIn("**Köprü:**", line)
        self.assertIn("ok 10", line)
        self.assertIn("alive 2", line)
        self.assertIn("unknown 285", line)
        self.assertIn("300/351", line)
        self.assertNotIn("UYARI", line)

    def test_stale_health_warns(self):
        self.write_health(2 * 24 * 60)
        self.assertIn("UYARI: telefon sessiz", catalog.bridge_status_line())

    def test_readme_contains_bridge_line(self):
        self.write_health(30)
        catalog.build_main_readme([], {}, "2026-11-26T00:00:00Z")
        text = (scan_utils.ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("**Köprü:** son tarama", text)
        self.assertIn(catalog.BRIDGE_AUTO_START, text)

    def test_bridge_only_sync_refreshes_line_without_touching_table(self):
        self.write_health(30)
        catalog.build_main_readme([], {}, "2026-11-26T00:00:00Z")
        # Tablo CI tarafından üretilir; köprü sonradan yalnızca kendi bloğunu yazar.
        readme = scan_utils.ROOT / "README.md"
        before = readme.read_text(encoding="utf-8")
        table = before.split(catalog.BRIDGE_AUTO_START, 1)[0]

        self.write_health(5, ok=42, dead=7, done=49, total=321)
        text = catalog.bridge_readme_text(scan_utils.ROOT, scan_utils.load_json(scan_utils.DATA / "health.json", None))
        self.assertIsNotNone(text)
        readme.write_text(text, encoding="utf-8")

        after = readme.read_text(encoding="utf-8")
        self.assertEqual(table, after.split(catalog.BRIDGE_AUTO_START, 1)[0])
        self.assertIn("ok 42", after)
        self.assertIn("dead 7", after)
        self.assertIn("49/321", after)
        self.assertEqual(after.count(catalog.BRIDGE_AUTO_START), 1)

    def test_bridge_sync_wraps_legacy_unmarked_line(self):
        payload = {
            "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "total": 321, "done": 180, "ok": 106, "alive": 0, "dead": 74, "unknown": 0,
        }
        readme = scan_utils.ROOT / "README.md"
        readme.write_text(
            "# csrepo\n\n**Köprü:** son tarama 10 saat önce — son turda ok 179 (321/321 eklenti)\n\n| tablo |\n",
            encoding="utf-8",
        )

        text = catalog.bridge_readme_text(scan_utils.ROOT, payload)

        self.assertIsNotNone(text)
        self.assertIn(catalog.BRIDGE_AUTO_START, text)
        self.assertIn("ok 106", text)
        self.assertIn("180/321", text)
        self.assertNotIn("ok 179", text)
        self.assertIn("| tablo |", text)

    def test_bridge_sync_is_noop_when_line_current(self):
        self.write_health(30)
        catalog.build_main_readme([], {}, "2026-11-26T00:00:00Z")
        payload = scan_utils.load_json(scan_utils.DATA / "health.json", None)
        self.assertIsNone(catalog.bridge_readme_text(scan_utils.ROOT, payload))


if __name__ == "__main__":
    unittest.main()
