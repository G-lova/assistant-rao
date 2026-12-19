"""Повтор файлов, исчерпавших попытки из-за недоступности (19.12.2026: 403 хранилища портала на файлы ЕИС)."""
import asyncio
import unittest
from pathlib import Path


class RetryUnavailableTest(unittest.TestCase):
    """AIFileAnalyzer: retry_unavailable даёт ещё одну попытку только файлам с download_failed."""

    def _fa(self, retry: bool):
        """Анализатор без БД и внешнего API; analyze_file запоминает номер попытки."""
        from tests.stubs import stubbed_import

        ctx = stubbed_import("risk_monitoring.ai_file_analyzer")
        m = ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)
        fa = m.AIFileAnalyzer.__new__(m.AIFileAnalyzer)
        fa.semaphore = asyncio.Semaphore(1)
        fa.force = False
        fa.push_results = False
        fa.retry_unavailable = retry
        fa.calls = []

        async def analyze_file(row, previous, attempt):
            """Фиксирует попытку и «успешно» завершает анализ."""
            fa.calls.append(attempt)
            return {"file_id": int(row["id"]), "status": "done"}

        fa.analyze_file = analyze_file
        return fa, m

    def row(self, error):
        """Файл, исчерпавший попытки (3 из 3), с текстом последней ошибки."""
        return {"id": 5, "file_name": "ТЗ.pdf", "rm_status": "failed", "rm_attempt": 3, "rm_error": error}

    def test_skipped_without_flag(self):
        fa, _ = self._fa(retry=False)
        res = asyncio.run(fa._guarded(self.row("download_failed: 403 (хранилище)"), None))
        self.assertEqual(res["reason"], "max_attempts")
        self.assertEqual(fa.calls, [])

    def test_retried_with_flag(self):
        fa, m = self._fa(retry=True)
        res = asyncio.run(fa._guarded(self.row("download_failed: 403 (хранилище)"), None))
        self.assertEqual(res["status"], "done")
        self.assertEqual(fa.calls, [m.MAX_ATTEMPTS])    # последняя попытка: при новой неудаче снова «исчерпаны»

    def test_other_errors_not_retried(self):
        fa, _ = self._fa(retry=True)
        res = asyncio.run(fa._guarded(self.row("ExtractionFailed: пустой ответ"), None))
        self.assertEqual(res["reason"], "max_attempts")

    def test_query_and_request(self):
        sql = (Path(__file__).resolve().parents[1] / "queries" / "rm" / "files_unavailable.sql").read_text(encoding="utf-8")
        self.assertIn("LIKE 'download_failed%'", sql)
        meta = (Path(__file__).resolve().parents[1] / "queries" / "rm" / "files_meta.sql").read_text(encoding="utf-8")
        self.assertIn("AS rm_error", meta)


if __name__ == "__main__":
    unittest.main()
