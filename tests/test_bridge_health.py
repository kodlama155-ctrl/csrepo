import importlib.util
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

MODULE_PATH = Path(__file__).resolve().parents[1] / "scanner" / "bridge_health.py"


def load_module():
    spec = importlib.util.spec_from_file_location("bridge_health_under_test", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class BridgeHealthTests(unittest.TestCase):
    def setUp(self):
        self.module = load_module()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.module.HEALTH_PATH = root / "data" / "health.json"
        self.module.PLUGINS_PATH = root / "plugins-x92.json"
        # Taban liste yoksa yayınlanan liste kullanılır; testler gerçek dosyaya dokunmamalı.
        self.module.CANDIDATES_PATH = root / "data" / "bridge-candidates.json"
        self.module.LIVE_PLUGINS_PATH = root / "data" / "live-plugins.json"
        self.module.SUMMARY_PATH = root / "data" / "bridge-health.json"
        self.module.RESULTS_PATH = root / "data" / "bridge-results.json"
        self.root = root
        self.scan_tick = 0

    def write(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")

    def stamp(self, days_ago=0):
        moment = datetime.now(timezone.utc) - timedelta(days=days_ago)
        return moment.replace(microsecond=0).isoformat().replace("+00:00", "Z")

    def test_merges_status_into_matching_plugins(self):
        alfa = {"version": 1, "url": "https://example.org/alfa.cs3"}
        beta = {"version": 2, "url": "https://example.org/beta.cs3"}
        self.write(self.module.PLUGINS_PATH, [
            {"internalName": "Alfa", "name": "Alfa", **alfa},
            {"internalName": "Beta", "name": "Beta", **beta},
        ])
        self.write(self.module.HEALTH_PATH, {
            "generated_at": self.stamp(),
            "total": 2, "done": 2, "ok": 1, "empty": 0, "dead": 1,
            "plugins": [
                {"internalName": "alfa", "status": "ok", "links": 3, "ms": 1200, **alfa},
                {"internalName": "BETA", "status": "dead", "links": 0, "ms": 800, **beta},
            ],
        })

        self.assertEqual(self.module.main(), 0)

        plugins = json.loads(self.module.PLUGINS_PATH.read_text(encoding="utf-8"))
        self.assertEqual(plugins[0]["bridge"]["status"], "ok")
        self.assertEqual(plugins[0]["bridge"]["links"], 3)
        self.assertEqual(plugins[1]["bridge"]["status"], "dead")
        summary = json.loads(self.module.SUMMARY_PATH.read_text(encoding="utf-8"))
        self.assertEqual(summary["matched"], 2)

    def test_readme_sync_stays_inside_work_root(self):
        # README, health.json'un kökünde aranır: testler gerçek README'yi ezmemeli.
        alfa = {"internalName": "Alfa", "version": 1, "url": "https://example.org/alfa.cs3"}
        self.write(self.module.PLUGINS_PATH, [alfa])
        self.write(self.module.HEALTH_PATH, {
            "generated_at": self.stamp(),
            "total": 1, "done": 1, "ok": 1, "empty": 0, "dead": 0,
            "plugins": [{**alfa, "status": "ok", "links": 1, "ms": 100}],
        })
        readme = self.root / "README.md"
        readme.write_text("# x\n\n**Köprü:** eski satır (1/1 eklenti)\n", encoding="utf-8")

        self.assertEqual(self.module.main(), 0)

        text = readme.read_text(encoding="utf-8")
        self.assertIn("<!-- BRIDGE_START -->", text)
        self.assertNotIn("eski satır", text)

    def test_leaves_plugins_without_health_untouched(self):
        alfa = {"internalName": "Alfa", "version": 1, "url": "https://example.org/alfa.cs3"}
        self.write(self.module.PLUGINS_PATH, [alfa, {"internalName": "Gama"}])
        self.write(self.module.HEALTH_PATH, {
            "generated_at": self.stamp(),
            "total": 1, "done": 1, "ok": 1, "empty": 0, "dead": 0,
            "plugins": [{**alfa, "status": "ok", "links": 1, "ms": 100}],
        })

        self.module.main()

        plugins = json.loads(self.module.PLUGINS_PATH.read_text(encoding="utf-8"))
        self.assertIn("bridge", plugins[0])
        self.assertNotIn("bridge", plugins[1])

    def test_prefers_sha256_when_both_hashes_are_available(self):
        plugin = {
            "internalName": "Alfa", "version": 2, "url": "https://example.org/alfa.cs3",
            "fileHash": "sha256-" + "a" * 64,
        }
        row = {"internalName": "Alfa", "status": "ok"}
        cases = [
            ({**row, "version": 1, "url": "https://example.org/mirror.cs3", "hash": "SHA256:" + "A" * 64}, 1),
            ({**row, "version": 2, "url": plugin["url"], "hash": "b" * 64}, 0),
            ({**row, "version": 2, "url": plugin["url"], "hash": "not-a-sha256"}, 0),
        ]
        for health_row, expected in cases:
            with self.subTest(health_row=health_row):
                entries = [dict(plugin)]
                health = {"generated_at": self.stamp(), "plugins": [health_row]}
                results = self.module.update_results({}, health, entries)
                matched, _, _ = self.module.apply_results(results, entries)
                self.assertEqual(matched, expected)
                self.assertEqual("bridge" in entries[0], bool(expected))

    def test_requires_version_and_url_when_report_has_no_hash(self):
        plugin = {
            "internalName": "Alfa", "version": 2, "url": "https://example.org/alfa.cs3",
            "fileHash": "sha256-" + "a" * 64,
        }
        row = {"internalName": "Alfa", "status": "ok"}
        cases = [
            ({**row, "version": 2, "url": plugin["url"]}, 1),
            ({**row, "version": 1, "url": plugin["url"]}, 0),
            ({**row, "version": 2, "url": "https://example.org/mirror.cs3"}, 0),
            ({**row, "version": 2}, 0),
            ({**row, "url": plugin["url"]}, 0),
        ]
        for health_row, expected in cases:
            with self.subTest(health_row=health_row):
                entries = [dict(plugin)]
                health = {"generated_at": self.stamp(), "plugins": [health_row]}
                results = self.module.update_results({}, health, entries)
                matched, _, _ = self.module.apply_results(results, entries)
                self.assertEqual(matched, expected)
                self.assertEqual("bridge" in entries[0], bool(expected))

    def test_live_list_uses_bridge_status_from_main_list(self):
        live = {"internalName": "Live", "version": 1, "url": "https://example.org/live.cs3", "tvTypes": ["Live"]}
        other_live = {"internalName": "OtherLive", "tvTypes": ["Live"]}
        movie = {"internalName": "Movie", "tvTypes": ["Movie"]}
        self.write(self.module.PLUGINS_PATH, [live, other_live, movie])
        self.write(self.module.LIVE_PLUGINS_PATH, [live, other_live])
        self.write(self.module.HEALTH_PATH, {
            "generated_at": self.stamp(),
            "plugins": [{**live, "status": "ok"}],
        })

        self.assertEqual(self.module.main(), 0)

        plugins = json.loads(self.module.PLUGINS_PATH.read_text(encoding="utf-8"))
        live_plugins = json.loads(self.module.LIVE_PLUGINS_PATH.read_text(encoding="utf-8"))
        self.assertEqual(plugins[0]["bridge"]["status"], "ok")
        self.assertEqual(live_plugins, [plugins[0], other_live])

    def test_skips_stale_health(self):
        self.write(self.module.PLUGINS_PATH, [{"internalName": "Alfa"}])
        fresh_stamp = self.stamp()
        self.write(self.module.SUMMARY_PATH, {
            "generated_at": fresh_stamp, "total": 5, "done": 5, "ok": 4, "dead": 1,
            "plugins": [{"internalName": "EskiSaglam", "status": "ok"}],
        })
        readme = self.root / "README.md"
        readme.write_text("# x\n\n<!-- BRIDGE_START -->\neski\n<!-- BRIDGE_END -->\n", encoding="utf-8")
        self.write(self.module.HEALTH_PATH, {
            "generated_at": self.stamp(days_ago=self.module.MAX_AGE_DAYS + 1),
            "total": 1, "done": 1, "ok": 1, "empty": 0, "dead": 0,
            "plugins": [{"internalName": "Alfa", "status": "ok", "links": 1, "ms": 100}],
        })

        self.assertEqual(self.module.main(), 0)

        plugins = json.loads(self.module.PLUGINS_PATH.read_text(encoding="utf-8"))
        self.assertNotIn("bridge", plugins[0])
        summary = json.loads(self.module.SUMMARY_PATH.read_text(encoding="utf-8"))
        self.assertEqual(summary["generated_at"], fresh_stamp)
        self.assertEqual(summary["ok"], 4)
        self.assertEqual(summary["plugins"], [{"internalName": "EskiSaglam", "status": "ok"}])
        text = readme.read_text(encoding="utf-8")
        self.assertIn("5/5 eklenti", text)
        self.assertNotIn("1/1 eklenti", text)

    def test_skips_when_health_missing(self):
        self.write(self.module.PLUGINS_PATH, [{"internalName": "Alfa"}])
        self.assertEqual(self.module.main(), 0)
        plugins = json.loads(self.module.PLUGINS_PATH.read_text(encoding="utf-8"))
        self.assertNotIn("bridge", plugins[0])

    def run_scan(self, status, plugins, stamp=None):
        def status_of(plugin):
            return status.get(plugin["internalName"], "unknown") if isinstance(status, dict) else status

        self.scan_tick += 1
        stamp = stamp or (datetime.now(timezone.utc) + timedelta(minutes=self.scan_tick)).replace(
            microsecond=0).isoformat().replace("+00:00", "Z")
        self.write(self.module.PLUGINS_PATH, plugins)
        self.write(self.module.HEALTH_PATH, {
            "generated_at": stamp or self.stamp(),
            "total": len(plugins), "done": len(plugins),
            "ok": sum(1 for p in plugins if status_of(p) == "ok"),
            "empty": 0,
            "dead": sum(1 for p in plugins if status_of(p) == "dead"),
            "plugins": [{**plugin, "status": status_of(plugin)} for plugin in plugins],
        })
        self.assertEqual(self.module.main(), 0)
        return json.loads(self.module.PLUGINS_PATH.read_text(encoding="utf-8"))

    def results(self):
        return json.loads(self.module.RESULTS_PATH.read_text(encoding="utf-8"))

    def test_three_consecutive_dead_scans_remove_plugin(self):
        dead = {"internalName": "Olu", "name": "Olu", "version": 1, "url": "https://example.org/olu.cs3"}
        live = {**dead, "internalName": "Sag", "name": "Sag", "url": "https://example.org/sag.cs3"}
        live["tvTypes"] = ["Live"]

        for expected_streak in (1, 2):
            plugins = self.run_scan({"Olu": "dead", "Sag": "ok"}, [dict(dead), dict(live)])
            self.assertEqual([p["internalName"] for p in plugins], ["Olu", "Sag"])
            self.assertEqual(plugins[0]["bridge"]["dead_streak"], expected_streak)

        plugins = self.run_scan({"Olu": "dead", "Sag": "ok"}, [dict(dead), dict(live)])
        self.assertEqual([p["internalName"] for p in plugins], ["Sag"])
        self.assertEqual(self.results()["plugins"][0]["dead_streak"], 3)
        summary = json.loads(self.module.SUMMARY_PATH.read_text(encoding="utf-8"))
        self.assertEqual(summary["removed_count"], 1)
        self.assertEqual(summary["removed"][0]["internal_name"], "olu")
        live_plugins = json.loads(self.module.LIVE_PLUGINS_PATH.read_text(encoding="utf-8"))
        self.assertEqual([p["internalName"] for p in live_plugins], ["Sag"])

    def test_unknown_does_not_count_or_reset_dead_streak(self):
        plugin = {"internalName": "Olu", "name": "Olu", "version": 1, "url": "https://example.org/olu.cs3"}
        self.run_scan("dead", [dict(plugin)])
        self.run_scan("dead", [dict(plugin)])
        self.run_scan("unknown", [dict(plugin)])
        self.assertEqual(self.results()["plugins"][0]["dead_streak"], 2)

        plugins = self.run_scan("dead", [dict(plugin)])
        self.assertEqual(plugins, [])
        self.assertEqual(self.results()["plugins"][0]["dead_streak"], 3)

    def test_same_report_is_not_counted_twice(self):
        plugin = {"internalName": "Olu", "name": "Olu", "version": 1, "url": "https://example.org/olu.cs3"}
        stamp = self.stamp()
        self.run_scan("dead", [dict(plugin)], stamp=stamp)
        plugins = self.run_scan("dead", [dict(plugin)], stamp=stamp)
        self.assertEqual(plugins[0]["bridge"]["dead_streak"], 1)
        self.assertEqual(self.results()["plugins"][0]["dead_streak"], 1)

    def test_ok_resets_dead_streak(self):
        plugin = {"internalName": "Alfa", "name": "Alfa", "version": 1, "url": "https://example.org/alfa.cs3"}
        self.run_scan("dead", [dict(plugin)])
        self.run_scan("dead", [dict(plugin)])
        self.run_scan("ok", [dict(plugin)])
        plugins = self.run_scan("dead", [dict(plugin)])
        self.assertEqual(len(plugins), 1)
        self.assertEqual(plugins[0]["bridge"]["dead_streak"], 1)

    def test_results_survive_a_scan_without_health(self):
        plugin = {"internalName": "Alfa", "name": "Alfa", "version": 1, "url": "https://example.org/alfa.cs3"}
        self.run_scan("ok", [dict(plugin)])
        self.module.HEALTH_PATH.unlink()

        self.write(self.module.PLUGINS_PATH, [dict(plugin)])
        self.assertEqual(self.module.main(), 0)

        plugins = json.loads(self.module.PLUGINS_PATH.read_text(encoding="utf-8"))
        self.assertEqual(plugins[0]["bridge"]["status"], "ok")
        self.assertEqual(plugins[0]["bridge"]["dead_streak"], 0)

    def test_old_results_are_pruned(self):
        plugin = {"internalName": "Alfa", "name": "Alfa", "version": 1, "url": "https://example.org/alfa.cs3"}
        self.write(self.module.RESULTS_PATH, {
            "generated_at": self.stamp(days_ago=self.module.RESULTS_MAX_AGE_DAYS + 1),
            "plugins": [{
                **plugin, "internal_name": "alfa", "status": "dead", "dead_streak": 3,
                "checked_at": self.stamp(days_ago=self.module.RESULTS_MAX_AGE_DAYS + 1),
            }],
        })
        self.write(self.module.PLUGINS_PATH, [dict(plugin)])

        self.assertEqual(self.module.main(), 0)

        plugins = json.loads(self.module.PLUGINS_PATH.read_text(encoding="utf-8"))
        self.assertEqual(len(plugins), 1)
        self.assertNotIn("bridge", plugins[0])
        self.assertEqual(self.results()["plugins"], [])

    def test_resent_result_with_new_report_date_is_not_counted_again(self):
        """Köprü yeniden test etmeden eski sonucu yeni tarihle gönderiyordu.

        Telefonda görülen gerçek durum: tek bir ölü test (checkedAt aynı) üç ayrı
        raporla geldi ve eklenti 3 kez ölü sayılıp listeden çıkarıldı.
        """
        plugin = {"internalName": "Olu", "name": "Olu", "version": 1, "url": "https://example.org/olu.cs3"}
        tested = int((datetime.now(timezone.utc) - timedelta(hours=6)).timestamp() * 1000)
        for hours_later in (0, 6, 12):
            report = (datetime.now(timezone.utc) + timedelta(hours=hours_later)).replace(microsecond=0)
            self.write(self.module.PLUGINS_PATH, [dict(plugin)])
            self.write(self.module.HEALTH_PATH, {
                "generated_at": report.isoformat().replace("+00:00", "Z"),
                "plugins": [{**plugin, "status": "dead", "checkedAt": tested}],
            })
            self.assertEqual(self.module.main(), 0)

        plugins = json.loads(self.module.PLUGINS_PATH.read_text(encoding="utf-8"))
        self.assertEqual(len(plugins), 1)
        self.assertEqual(plugins[0]["bridge"]["dead_streak"], 1)

    def test_each_real_retest_is_counted(self):
        plugin = {"internalName": "Olu", "name": "Olu", "version": 1, "url": "https://example.org/olu.cs3"}
        start = datetime.now(timezone.utc) - timedelta(days=3)
        for day in range(3):
            tested = int((start + timedelta(days=day)).timestamp() * 1000)
            self.write(self.module.PLUGINS_PATH, [dict(plugin)])
            self.write(self.module.HEALTH_PATH, {
                "generated_at": self.stamp(),
                "plugins": [{**plugin, "status": "dead", "checkedAt": tested}],
            })
            self.assertEqual(self.module.main(), 0)

        plugins = json.loads(self.module.PLUGINS_PATH.read_text(encoding="utf-8"))
        self.assertEqual(plugins, [])
        self.assertEqual(self.results()["plugins"][0]["dead_streak"], 3)

    def test_legacy_streaks_are_reset_once(self):
        """Eski sürümün şişirdiği ölü sayıları sıfırlanır; eklenti listeye geri döner."""
        plugin = {"internalName": "Olu", "name": "Olu", "version": 1, "url": "https://example.org/olu.cs3"}
        self.write(self.module.RESULTS_PATH, {
            "generated_at": self.stamp(),
            "plugins": [{**plugin, "internal_name": "olu", "status": "dead", "dead_streak": 3,
                         "checked_at": self.stamp()}],
        })
        self.write(self.module.PLUGINS_PATH, [dict(plugin)])

        self.assertEqual(self.module.main(), 0)

        plugins = json.loads(self.module.PLUGINS_PATH.read_text(encoding="utf-8"))
        self.assertEqual(len(plugins), 1)
        self.assertEqual(plugins[0]["bridge"]["dead_streak"], 0)
        saved = self.results()
        self.assertEqual(saved["schema"], self.module.RESULTS_SCHEMA)

        # Ikinci calismada sifirlama tekrarlanmaz: yeni sayim korunur.
        self.write(self.module.RESULTS_PATH, {**saved, "plugins": [{**saved["plugins"][0], "dead_streak": 2}]})
        self.write(self.module.PLUGINS_PATH, [dict(plugin)])
        self.assertEqual(self.module.main(), 0)
        self.assertEqual(self.results()["plugins"][0]["dead_streak"], 2)

    def many_plugins(self, count):
        return [
            {"internalName": f"P{index}", "name": f"P{index}", "version": 1,
             "url": f"https://example.org/p{index}.cs3"}
            for index in range(count)
        ]

    def test_incomplete_report_is_not_applied_and_readme_keeps_last_summary(self):
        """Telefondaki kısa deneme (2 eklenti) tam sonucun yerine geçmemeli."""
        plugins = self.many_plugins(30)
        self.write(self.module.PLUGINS_PATH, plugins)
        self.write(self.module.SUMMARY_PATH, {
            "generated_at": self.stamp(), "total": 30, "done": 30, "ok": 25, "dead": 5,
            "plugins": [{"internalName": "P0", "status": "ok"}],
        })
        readme = self.root / "README.md"
        readme.write_text("# x\n\n<!-- BRIDGE_START -->\neski\n<!-- BRIDGE_END -->\n", encoding="utf-8")
        self.write(self.module.HEALTH_PATH, {
            "generated_at": self.stamp(), "total": 2, "done": 2, "ok": 0, "dead": 2,
            "plugins": [{**plugin, "status": "dead"} for plugin in plugins[:2]],
        })

        self.assertEqual(self.module.main(), 0)

        saved = json.loads(self.module.PLUGINS_PATH.read_text(encoding="utf-8"))
        self.assertEqual(len(saved), 30)
        self.assertTrue(all("bridge" not in plugin for plugin in saved))
        self.assertEqual(self.results()["plugins"], [])
        summary = json.loads(self.module.SUMMARY_PATH.read_text(encoding="utf-8"))
        self.assertEqual(summary["total"], 30)
        self.assertEqual(summary["rejected_report"]["plugins"], 2)
        text = readme.read_text(encoding="utf-8")
        self.assertIn("30/30 eklenti", text)
        self.assertNotIn("2/2 eklenti", text)

    def test_report_smaller_than_its_own_list_is_rejected(self):
        plugins = self.many_plugins(3)
        self.write(self.module.PLUGINS_PATH, plugins)
        self.write(self.module.HEALTH_PATH, {
            "generated_at": self.stamp(), "list_size": 3,
            "plugins": [{**plugins[0], "status": "dead"}],
        })

        self.assertEqual(self.module.main(), 0)

        self.assertEqual(self.results()["plugins"], [])

    def test_complete_report_of_large_list_is_applied(self):
        plugins = self.many_plugins(30)
        saved = self.run_scan("dead", plugins)
        self.assertEqual(len(saved), 30)
        self.assertTrue(all(plugin["bridge"]["dead_streak"] == 1 for plugin in saved))

    def test_partial_keeps_plugin_and_resets_dead_streak(self):
        plugin = {"internalName": "Yarim", "name": "Yarim", "version": 1, "url": "https://example.org/y.cs3"}
        self.run_scan("dead", [dict(plugin)])
        self.run_scan("dead", [dict(plugin)])
        plugins = self.run_scan("partial", [dict(plugin)])
        self.assertEqual(plugins[0]["bridge"]["status"], "partial")
        self.assertEqual(plugins[0]["bridge"]["dead_streak"], 0)
        plugins = self.run_scan("dead", [dict(plugin)])
        self.assertEqual(len(plugins), 1)

    def test_candidates_list_lets_fixed_plugin_return_without_full_scan(self):
        """Tek başına "yayınla" çalışmasında süzülmüş liste taban alınmamalı."""
        back = {"internalName": "Geri", "name": "Geri", "version": 1, "url": "https://example.org/g.cs3"}
        other = {"internalName": "Diger", "name": "Diger", "version": 1, "url": "https://example.org/d.cs3"}
        self.write(self.module.PLUGINS_PATH, [dict(other)])
        self.write(self.module.CANDIDATES_PATH, [dict(back), dict(other)])
        self.write(self.module.HEALTH_PATH, {
            "generated_at": self.stamp(),
            "plugins": [{**back, "status": "ok"}, {**other, "status": "ok"}],
        })

        self.assertEqual(self.module.main(), 0)

        saved = json.loads(self.module.PLUGINS_PATH.read_text(encoding="utf-8"))
        self.assertEqual([plugin["internalName"] for plugin in saved], ["Geri", "Diger"])

    def test_reset_streaks_flag_starts_everyone_from_zero(self):
        plugin = {"internalName": "Olu", "name": "Olu", "version": 1, "url": "https://example.org/olu.cs3"}
        self.run_scan("dead", [dict(plugin)])
        self.run_scan("dead", [dict(plugin)])
        self.assertEqual(self.results()["plugins"][0]["dead_streak"], 2)

        self.scan_tick += 1
        stamp = (datetime.now(timezone.utc) + timedelta(minutes=self.scan_tick)).replace(
            microsecond=0).isoformat().replace("+00:00", "Z")
        self.write(self.module.PLUGINS_PATH, [dict(plugin)])
        self.write(self.module.HEALTH_PATH, {
            "generated_at": stamp, "plugins": [{**plugin, "status": "dead"}],
        })
        self.assertEqual(self.module.main(["--reset-streaks"]), 0)

        self.assertEqual(self.results()["plugins"][0]["dead_streak"], 1)

    def test_changed_file_does_not_inherit_dead_streak(self):
        old = {"internalName": "Alfa", "version": 1, "url": "https://example.org/alfa.cs3"}
        new = {**old, "version": 2, "url": "https://example.org/alfa-v2.cs3"}
        self.run_scan("dead", [dict(old)])
        self.run_scan("dead", [dict(old)])
        self.assertEqual(self.results()["plugins"][0]["dead_streak"], 2)

        plugins = self.run_scan("dead", [dict(new)])
        self.assertEqual(len(plugins), 1)
        self.assertEqual(plugins[0]["bridge"]["dead_streak"], 1)

    def test_bridge_only_candidate_is_published_only_when_verified_working(self):
        normal = {"internalName": "Normal", "name": "Normal", "version": 1, "url": "https://example.org/n.cs3"}
        blocked = {
            "internalName": "Engelli", "name": "Engelli", "version": 1,
            "url": "https://example.org/e.cs3", "tvTypes": ["Live"], "bridge_only": True,
        }
        self.write(self.module.CANDIDATES_PATH, [dict(normal), dict(blocked)])
        self.write(self.module.PLUGINS_PATH, [dict(normal)])

        # Test edilmeden yayinlanan listeye girmez.
        self.assertEqual(self.module.main(), 0)
        saved = json.loads(self.module.PLUGINS_PATH.read_text(encoding="utf-8"))
        self.assertEqual([p["internalName"] for p in saved], ["Normal"])

        # Telefonda olu cikarsa yine yayinlanan listeye girmez.
        self.write(self.module.HEALTH_PATH, {
            "generated_at": self.stamp(),
            "plugins": [{**normal, "status": "ok"}, {**blocked, "status": "dead"}],
        })
        self.assertEqual(self.module.main(), 0)
        saved = json.loads(self.module.PLUGINS_PATH.read_text(encoding="utf-8"))
        self.assertEqual([p["internalName"] for p in saved], ["Normal"])

        # Telefonda ok dogrulaninca bridge_only isareti temizlenip ana ve canli listeye girer.
        later = (datetime.now(timezone.utc) + timedelta(minutes=1)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        self.write(self.module.HEALTH_PATH, {
            "generated_at": later,
            "plugins": [{**normal, "status": "ok"}, {**blocked, "status": "ok", "links": 2}],
        })
        self.assertEqual(self.module.main(), 0)
        saved = json.loads(self.module.PLUGINS_PATH.read_text(encoding="utf-8"))
        self.assertEqual([p["internalName"] for p in saved], ["Normal", "Engelli"])
        self.assertNotIn("bridge_only", saved[1])
        live = json.loads(self.module.LIVE_PLUGINS_PATH.read_text(encoding="utf-8"))
        self.assertEqual([p["internalName"] for p in live], ["Engelli"])


if __name__ == "__main__":
    unittest.main()
