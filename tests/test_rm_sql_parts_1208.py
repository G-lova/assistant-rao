"""Длинные списки id — частями (08.12.2026): API внешней БД принимает запрос не длиннее 65 535 символов."""
import asyncio
import unittest

import pandas as pd

from risk_monitoring import rm_sql


class PartsTest(unittest.TestCase):
    """Деление списка и сбор строк частей."""

    def test_split(self):
        """33 080 id файлов — 4 запроса по ≤ 10 000, каждый короче 65 535 символов; короткий список — один."""
        ids = list(range(33080))
        parts = rm_sql.render_parts("files_meta.sql", head=["/storage"], ids=ids)
        self.assertEqual(len(parts), 4)
        self.assertTrue(all(len(sql) < 65535 for sql, _ in parts))
        self.assertEqual(sum(len(b) - 1 for _, b in parts), 33080)       # минус storage_path в каждой части
        self.assertTrue(all(b[0] == "/storage" for _, b in parts))
        self.assertEqual(len(rm_sql.render_parts("files_meta.sql", head=["/s"], ids=[1, 2])), 1)

    def test_fetch_rows(self):
        """Строки частей складываются, преобразование значений — переданное."""
        calls = []

        class Fetcher:
            async def fetch_async_expertise_data(self, sql, bindings):
                calls.append(len(bindings))
                return pd.DataFrame([{"id": b, "x": float("nan")} for b in bindings[1:3]])

        rows = asyncio.run(rm_sql.fetch_rows(Fetcher(), "files_meta.sql", head=["/s"],
                                             conv=lambda v: None if v != v else v, ids=list(range(25000))))
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(rows), 6)
        self.assertIsNone(rows[0]["x"])


if __name__ == "__main__":
    unittest.main()
