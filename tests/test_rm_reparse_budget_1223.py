"""Пересборка фактов XML: параллельно, с бюджетом времени и освобождением памяти (23.12.2026)."""
import asyncio
import unittest
from pathlib import Path
from unittest import mock

from risk_monitoring import reparse_checks


class FakeAnalyzer:
    """Отдаёт строки XML, «разбирает» их и запоминает записи."""

    storage_path = "https://h/storage/"

    def __init__(self, n):
        self.rows = [{"id": i, "ai_analysis": {"facts": {"old": i}}} for i in range(1, n + 1)]
        self.parsed = {}
        self.risk_api = mock.Mock(patch_ai_analysis=mock.AsyncMock())

    async def _query(self, name, head=None):
        return self.rows

    def _cache(self):
        return self

    async def _parse(self, r):
        self.parsed[int(r["id"])] = ("t", None, {}, 1)
        await asyncio.sleep(0)
        return self.parsed[int(r["id"])]


class ReparseBudgetTest(unittest.TestCase):
    def test_counts_and_memory(self):
        a = FakeAnalyzer(5)
        with mock.patch.object(reparse_checks.xml_events, "extract_facts", lambda tag, body: {"new": 1}):
            out = asyncio.run(reparse_checks.reparse(a, "2025-01-01", kind="executions", concurrency=2))
        self.assertEqual((out["total"], out["scanned"], out["updated"], out["left"]), (5, 5, 5, 0))
        self.assertFalse(out["stopped"])
        self.assertEqual(a.risk_api.patch_ai_analysis.await_count, 5)
        self.assertEqual(a.parsed, {})  # разобранные тела освобождены

    def test_budget_stops_without_failing(self):
        a = FakeAnalyzer(4)
        with mock.patch.object(reparse_checks, "_now", side_effect=[0.0] + [100.0] * 10):
            out = asyncio.run(reparse_checks.reparse(a, "2025-01-01", kind="executions", push=False,
                                                     budget_sec=10, concurrency=1))
        self.assertTrue(out["stopped"])
        self.assertEqual((out["scanned"], out["left"]), (0, 4))

    def test_sql_resumes_and_groups_by_archive(self):
        sql = (Path(__file__).resolve().parents[1] / "queries" / "rm" / "executions_for_reparse.sql").read_text("utf-8")
        self.assertIn("accept_date_source') IS NULL", sql)
        self.assertIn("ORDER BY x.eis_archive_id, x.id", sql)


if __name__ == "__main__":
    unittest.main()
