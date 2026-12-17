#!/usr/bin/env python3
"""Köprü (telefon) taramasının sonuçlarını eklenti listesine işler.

`data/health.json` dosyası EmirTV Köprü uygulaması tarafından yazılır:
her eklenti gerçekten çalıştırılır, arama/detay/link zinciri denenir.

Bu betik dosyası eşleşen eklentilere `bridge` alanı ekler.
Sonuçlar `data/bridge-results.json` dosyasında eklenti başına tek kayıt
olarak saklanır (7 gün); böylece her tarama listeyi sıfırdan yazsa da
köprü sonuçları kaybolmaz. Üst üste 3 kez ölü çıkan eklenti listeden
çıkarılır, `unknown` sayılmaz.

Ana liste `plugins-x92.json`, canlı TV listesi `data/live-plugins.json`
ve tarama özeti `data/bridge-health.json` dosyasına yazılır.

Taban liste `data/bridge-candidates.json` dosyasıdır (köprü süzmesinden önceki
tam liste). Böylece betik tam tarama olmadan tek başına çalıştırıldığında da
listeden çıkmış ama düzelmiş eklenti listeye geri dönebilir.

Listedeki eklentilerin çoğunu içermeyen rapor (ör. telefonda yapılan kısa bir
deneme) işlenmez; kayıtlı sonuçlar ve önceki özet korunur.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from os import linesep
from pathlib import Path

if __name__ == "__main__" and __package__ is None:
    from plugin_metadata import normalize_sha256, select_live_plugins
    from stages import publish_files
else:
    from scanner.plugin_metadata import normalize_sha256, select_live_plugins
    from scanner.stages import publish_files

ROOT = Path(__file__).resolve().parents[1]
HEALTH_PATH = ROOT / "data" / "health.json"
PLUGINS_PATH = ROOT / "plugins-x92.json"
CANDIDATES_PATH = ROOT / "data" / "bridge-candidates.json"
LIVE_PLUGINS_PATH = ROOT / "data" / "live-plugins.json"
SUMMARY_PATH = ROOT / "data" / "bridge-health.json"
RESULTS_PATH = ROOT / "data" / "bridge-results.json"

MAX_AGE_DAYS = 14
RESULTS_MAX_AGE_DAYS = 7
REMOVE_AFTER_DEAD_STREAK = 3
# 2: ölü sayısı her eklentinin kendi test zamanına göre tutulur (1: rapor tarihine göre).
RESULTS_SCHEMA = 2

# Gerçek test sonucu sayılan durumlar. "partial" (yarım çalışıyor) listede kalır.
# "unknown" (telefon/internet sorunu) hiç sayılmaz: ölü sayacını ne artırır ne sıfırlar.
TESTED_STATUSES = ("ok", "partial", "alive", "dead")

# Rapor, taban listenin en az bu oranını kapsamalı; yoksa eksik sayılır ve işlenmez.
MIN_REPORT_COVERAGE = 0.9
# Bu sayıdan küçük listelerde kapsama oranı aranmaz (tek tük eklentili denemeler/testler).
MIN_LIST_FOR_COVERAGE = 20

SUMMARY_FIELDS = ("generated_at", "source", "total", "done", "ok", "partial", "empty", "dead", "unknown")


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def json_bytes(value) -> bytes:
    text = json.dumps(value, ensure_ascii=False, indent=2) + "\n"
    return text.replace("\n", linesep).encode("utf-8")


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def plugin_key(row) -> str:
    if not isinstance(row, dict):
        return ""
    return str(row.get("internalName") or row.get("internal_name") or "").strip().lower()


def parse_stamp(stamp):
    if not stamp:
        return None
    text = str(stamp).replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def is_fresh(stamp: str, days: int = MAX_AGE_DAYS) -> bool:
    parsed = parse_stamp(stamp)
    if parsed is None:
        return False
    return datetime.now(timezone.utc) - parsed <= timedelta(days=days)


def matches_plugin_file(plugin, row) -> bool:
    plugin_hash = plugin.get("fileHash")
    tested_hash = row.get("hash")
    if plugin_hash and tested_hash:
        digest = normalize_sha256(plugin_hash)
        return digest is not None and digest == normalize_sha256(tested_hash)

    version = plugin.get("version")
    tested_version = row.get("version")
    url = plugin.get("url")
    return (
        version not in (None, "")
        and tested_version is not None
        and str(version) == str(tested_version)
        and isinstance(url, str)
        and bool(url)
        and url == row.get("url")
    )


def record_matches_plugin(record, plugin) -> bool:
    record_hash = normalize_sha256(record.get("fileHash"))
    plugin_hash = normalize_sha256(plugin.get("fileHash"))
    if record_hash and plugin_hash:
        return record_hash == plugin_hash

    version = record.get("version")
    return (
        version not in (None, "")
        and str(version) == str(plugin.get("version"))
        and isinstance(plugin.get("url"), str)
        and bool(plugin.get("url"))
        and plugin.get("url") == record.get("url")
    )


def load_results(path: Path) -> dict[str, dict]:
    payload = load_json(path, None)
    rows = payload.get("plugins") if isinstance(payload, dict) else payload
    results = {}
    for row in rows or []:
        key = plugin_key(row)
        if key and isinstance(row, dict):
            results[key] = row
    return results


def prune_results(results: dict[str, dict]) -> dict[str, dict]:
    return {
        key: record for key, record in results.items()
        if is_fresh(record.get("checked_at"), RESULTS_MAX_AGE_DAYS)
    }


def results_schema(path: Path) -> int:
    payload = load_json(path, None)
    if isinstance(payload, dict) and isinstance(payload.get("schema"), int):
        return payload["schema"]
    return 1


def reset_legacy_streaks(results: dict[str, dict]) -> dict[str, dict]:
    """Eski sürümün ölü sayıları güvenilmez; tek bir test birkaç kez sayılmış olabilir.

    Sayılar sıfırlanır, son durum korunur. Listeden haksız yere düşen eklentiler
    böylece listeye geri döner ve köprünün yeni testleriyle yeniden sayılır.
    """
    return {key: {**record, "dead_streak": 0} for key, record in results.items()}


def tested_at(row, fallback: str | None) -> str | None:
    """Eklentinin gerçek test zamanı.

    Köprü raporu her yazılışta ``generated_at`` alanını yeniler; yeniden test
    edilmeyen eklentinin eski sonucu da yeni tarihle gelir. Bu yüzden her
    eklentinin kendi ``checkedAt`` (ms) alanı esas alınır.
    """
    value = row.get("checkedAt") if isinstance(row, dict) else None
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        moment = datetime.fromtimestamp(value / 1000, tz=timezone.utc).replace(microsecond=0)
        return moment.isoformat().replace("+00:00", "Z")
    return fallback


def update_results(results, health, plugins):
    """Taze köprü raporunu kalıcı kayıtlara işler; unknown sayılmaz."""
    index = {plugin_key(plugin): plugin for plugin in plugins}
    report_stamp = health.get("generated_at")
    for row in health.get("plugins") or []:
        key = plugin_key(row)
        plugin = index.get(key)
        if not key or plugin is None or not matches_plugin_file(plugin, row):
            continue

        status = str(row.get("status") or "").strip().lower()
        if status not in TESTED_STATUSES:
            continue

        stamp = tested_at(row, report_stamp)
        test_time = parse_stamp(stamp)
        previous = results.get(key)
        if previous is not None and test_time is not None:
            previous_time = parse_stamp(previous.get("checked_at"))
            if previous_time is not None and test_time <= previous_time:
                # Aynı test sonucu yeni bir raporla tekrar geldi; ölü sayısı artmasın.
                continue

        same_file = previous is not None and record_matches_plugin(previous, plugin)
        streak = int(previous.get("dead_streak") or 0) if same_file else 0
        if status == "dead":
            streak += 1
        else:
            streak = 0

        results[key] = {
            "internal_name": key,
            "name": plugin.get("name") or row.get("name"),
            "url": plugin.get("url"),
            "version": plugin.get("version"),
            "fileHash": plugin.get("fileHash"),
            "status": status,
            "links": row.get("links"),
            "ms": row.get("ms"),
            "checked_at": stamp,
            "dead_streak": streak,
        }
    return results


def load_base_plugins():
    """Köprü süzmesinden önceki tam liste; yoksa yayınlanan liste."""
    candidates = load_json(CANDIDATES_PATH, None)
    if isinstance(candidates, list) and candidates:
        return candidates
    return load_json(PLUGINS_PATH, [])


def report_problem(health, plugins) -> str | None:
    """Rapor listeyi yeterince kapsamıyorsa nedenini döndürür; sorun yoksa ``None``."""
    rows = [row for row in health.get("plugins") or [] if isinstance(row, dict)]
    list_size = health.get("list_size")
    if isinstance(list_size, int) and not isinstance(list_size, bool) and len(rows) < list_size:
        return f"eksik rapor: {len(rows)}/{list_size} eklenti"
    if len(plugins) < MIN_LIST_FOR_COVERAGE:
        return None
    reported = {plugin_key(row) for row in rows}
    covered = sum(1 for plugin in plugins if plugin_key(plugin) in reported)
    if covered < len(plugins) * MIN_REPORT_COVERAGE:
        return f"eksik rapor: listedeki {len(plugins)} eklentinin {covered} tanesi var"
    return None


def apply_results(results, plugins):
    """Kayıtlı sonuçları listeye işler; 3 kez üst üste ölüyü çıkarır.

    `bridge_only` işaretli adaylar (ör. GitHub'da 403/451 alan siteler) yalnızca
    telefon köprüsü `ok` veya `partial` doğruladıysa yayınlanan listeye girer.
    """
    matched = 0
    removed = []
    remaining = []
    for plugin in plugins:
        key = plugin_key(plugin)
        record = results.get(key)
        bridge_only = bool(plugin.get("bridge_only"))
        if record is None or not record_matches_plugin(record, plugin):
            if not bridge_only:
                remaining.append(plugin)
            continue

        matched += 1
        bridge = {
            "status": record.get("status"),
            "links": record.get("links"),
            "ms": record.get("ms"),
            "checked_at": record.get("checked_at"),
            "dead_streak": int(record.get("dead_streak") or 0),
        }
        if bridge_only and bridge["status"] not in ("ok", "partial"):
            continue
        if bridge["status"] == "dead" and bridge["dead_streak"] >= REMOVE_AFTER_DEAD_STREAK:
            removed.append({
                "internal_name": key,
                "name": plugin.get("name"),
                "dead_streak": bridge["dead_streak"],
                "checked_at": bridge["checked_at"],
            })
            continue
        entry = {k: v for k, v in plugin.items() if k != "bridge_only"} if bridge_only else plugin
        entry["bridge"] = bridge
        remaining.append(entry)
    return matched, removed, remaining


def sync_readme_bridge(payload=None) -> bool:
    """README'deki köprü satırını kabul edilen son köprü raporuyla eşitler.

    ``payload`` verilmezse ``data/health.json`` kullanılır. Eksik rapor reddedildiğinde
    çağıran önceki özeti verir; böylece README'de "2/2 eklenti" gibi yanlış sayı görünmez.
    Repo tablosuna dokunulmaz.
    """
    if __package__ is None:
        # Doğrudan betik olarak çalıştırıldığında `scanner` paketi import edilebilir olmalı.
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from scanner.catalog import bridge_readme_text

    health = load_json(HEALTH_PATH, None) if payload is None else payload
    # README, işlenen health.json ile aynı kökte aranır; HEALTH_PATH yönlendirilirse
    # (testler, ayrı çalışma klasörü) README de o kökte kalır.
    text = bridge_readme_text(HEALTH_PATH.parent.parent, health)
    if text is None:
        return False
    (HEALTH_PATH.parent.parent / "README.md").write_text(text, encoding="utf-8")
    print("bridge health: README köprü satırı güncellendi")
    return True


def parse_args(argv):
    parser = argparse.ArgumentParser(description="Köprü raporunu eklenti listesine işler.")
    parser.add_argument(
        "--reset-streaks", action="store_true",
        help="Bütün ölü sayaçlarını sıfırla (başlangıç testi öncesi herkes eşit başlasın).",
    )
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args([] if argv is None else argv)
    plugins = load_base_plugins()
    if not isinstance(plugins, list) or not plugins:
        print("bridge health: eklenti listesi okunamadi")
        return 1

    results = prune_results(load_results(RESULTS_PATH))
    if results_schema(RESULTS_PATH) < RESULTS_SCHEMA:
        results = reset_legacy_streaks(results)
        print("bridge health: eski olu sayilari sifirlandi (tek test birden fazla sayilmisti)")
    if args.reset_streaks:
        results = reset_legacy_streaks(results)
        print("bridge health: butun olu sayaclari sifirlandi (baslangic testi)")

    health = load_json(HEALTH_PATH, None)
    if not isinstance(health, dict):
        health = {}
    rejected = None
    accepted = False
    if not (health.get("plugins") or []):
        print("bridge health: veri yok, kayitli sonuclar kullanildi")
    elif not is_fresh(health.get("generated_at")):
        print("bridge health: veri eski, kayitli sonuclar kullanildi")
    else:
        rejected = report_problem(health, plugins)
        if rejected:
            print(f"bridge health: {rejected}; rapor islenmedi, kayitli sonuclar kullanildi")
        else:
            results = update_results(results, health, plugins)
            accepted = True

    matched, removed, remaining = apply_results(results, plugins)

    summary = {field: health.get(field) for field in SUMMARY_FIELDS}
    summary.update({
        "matched": matched,
        "stored": len(results),
        "removed": removed,
        "removed_count": len(removed),
        "plugins": health.get("plugins") or [],
    })
    if not accepted:
        # Telefon sessizken, rapor eskiyken veya eksikken son kabul edilen rapor bilgisi korunur.
        previous = load_json(SUMMARY_PATH, {})
        if isinstance(previous, dict):
            for field in SUMMARY_FIELDS:
                summary[field] = previous.get(field)
            summary["plugins"] = previous.get("plugins") or []
    if rejected:
        summary["rejected_report"] = {
            "generated_at": health.get("generated_at"),
            "plugins": len(health.get("plugins") or []),
            "reason": rejected,
        }
    with publish_files({
        PLUGINS_PATH: json_bytes(remaining),
        LIVE_PLUGINS_PATH: json_bytes(select_live_plugins(remaining)),
        SUMMARY_PATH: json_bytes(summary),
        RESULTS_PATH: json_bytes({
            "generated_at": now_iso(),
            # Eski kayıtların sayımı rapor tarihine göre yapılmıştı; bu işaret yoksa sayım sıfırlanır.
            "schema": RESULTS_SCHEMA,
            "plugins": [results[key] for key in sorted(results)],
        }),
    }):
        print(
            f"bridge health: {matched} eslesti, {len(removed)} cikarildi "
            f"(ok={summary['ok']}, partial={summary['partial']}, dead={summary['dead']})"
        )
        # Eksik veya eski rapor README'ye yansımasın: son kabul edilen özet gösterilir.
        sync_readme_bridge(None if accepted else summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
