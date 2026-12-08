"""Затухание риска — от даты его появления по событиям ЕИС, как в ряду «история на даты» (08.12.2026)."""
import asyncio
import unittest
from datetime import datetime, timezone

from risk_monitoring import risk_dynamics as rd
from risk_monitoring import snapshots

TABLE = {"CTR": 90}
NOW = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)


def risk(code, first=None, weight=0.5):
    r = {"rule_id": code, "level": weight, "confidence": 1.0}
    if first:
        r["first_detected_at"] = first
    return r


class OriginTest(unittest.TestCase):
    """``origin`` раньше даты из прошлого анализа — затухание от него; позже или нет — как раньше."""

    def test_earlier_origin(self):
        """Закупка 1230 на stage: сервис нашёл CTR-005 15.11, событие ЕИС — 19.08."""
        prev = [risk("CTR-005", "2026-11-15T02:29:13+00:00")]
        cur = [risk("CTR-005")]
        rd.apply_decay(cur, prev, TABLE, NOW)
        self.assertGreater(cur[0]["decay_factor"], 0.85)               # как было: 15 дней
        cur = [risk("CTR-005")]
        rd.apply_decay(cur, prev, TABLE, NOW, {"CTR-005": "2026-08-19T23:59:59+00:00"})
        self.assertTrue(cur[0]["first_detected_at"].startswith("2026-08-19"))
        self.assertLess(cur[0]["decay_factor"], 0.5)                   # 103 дня

    def test_later_or_missing_origin(self):
        """Дата из истории позже — остаётся прежняя; кода в истории нет — новый риск с текущего момента."""
        prev = [risk("CTR-005", "2026-08-01T00:00:00+00:00")]
        cur = [risk("CTR-005"), risk("CTR-014")]
        rd.apply_decay(cur, prev, TABLE, NOW, {"CTR-005": "2026-09-01T00:00:00+00:00"})
        self.assertTrue(cur[0]["first_detected_at"].startswith("2026-08-01"))
        self.assertEqual(cur[1]["decay_factor"], 1.0)

    def test_snapshot_keeps_first(self):
        """Срез хранит дату первого выявления каждого риска."""
        ai = {"pipeline": {"status": "completed"}, "profile": {"score": 70, "zone": "red"},
              "risks": [risk("CTR-005", "2026-08-19T23:59:59+00:00")]}
        snap = snapshots.contract_snapshot(ai)
        self.assertEqual(snap["risk_first"], {"CTR-005": "2026-08-19T23:59:59+00:00"})


class HistoryOriginsTest(unittest.TestCase):
    """Чтение дат появления из последней точки истории."""

    def test_load(self):
        try:
            from risk_monitoring.contract_analyzer import history_origins
        except ImportError as e:
            raise unittest.SkipTest(f"нет зависимостей: {e}")

        class Repo:
            async def snapshots_at(self, env, kind, on, ids, source=None):
                assert source == "history"
                return {1230: {"risk_first": {"CTR-005": "2026-08-19T23:59:59+00:00"}}, 7: {}}

        out = asyncio.run(history_origins(Repo(), "stage", [1230, 7]))
        self.assertEqual(out, {1230: {"CTR-005": "2026-08-19T23:59:59+00:00"}})
        self.assertEqual(asyncio.run(history_origins(None, "stage", [1])), {})


if __name__ == "__main__":
    unittest.main()
