"""Тесты исключения экспертиз со статусом «Исключена из работы» из рейтинга экспертов (POST /get-experts-rating).

Доработка № 48 платформы экспертиз (12.2026): ``expertises.status = 9``. Такие экспертизы вместе с заключениями
и оценками не учитываются в рейтинге; исключение обратимо (фильтр по текущему статусу).
"""
import os
import unittest

from tests.stubs import stubbed_import

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class RatingExcludedStatusTest(unittest.TestCase):
    """Фильтр по статусу стоит в соединении expertise_experts с expertises и подставляется из настроек."""

    def setUp(self):
        """Текст запроса рейтинга."""
        with open(os.path.join(ROOT, "queries", "experts_rating.sql"), encoding="utf-8") as f:
            self.sql = f.read()

    def test_filter_in_join(self):
        """Статус отсекается в условии соединения: из рейтинга выпадают все показатели по экспертизе.

        В WHERE фильтр убрал бы экспертов без экспертиз (LEFT JOIN), поэтому он именно в ON; NULL-статус не
        отсекается.
        """
        join = self.sql[self.sql.index("INNER JOIN expertises e"):self.sql.index("ON u.id = ee.expert_id")]
        self.assertIn("e.deleted_at IS NULL", join)
        self.assertIn("(e.status IS NULL OR e.status <> {{EXCLUDED_STATUS}})", join)
        self.assertEqual(self.sql.count("{{EXCLUDED_STATUS}}"), 1)

    def test_apply(self):
        """Подставляется 9 из настроек; число привязок «?» не меняется; не число — ошибка."""
        with stubbed_import("search_experts.pipeline") as m:
            out = m.apply_excluded_status(self.sql)
            self.assertNotIn("{{EXCLUDED_STATUS}}", out)
            self.assertIn("e.status <> 9)", out)
            self.assertEqual(out.count("?"), self.sql.count("?"))
            self.assertIn("e.status <> 10)", m.apply_excluded_status(self.sql, 10))
            for bad in ("9 OR 1=1", True, -1):
                with self.assertRaises(ValueError):
                    m.apply_excluded_status(self.sql, bad)


class SelectionExcludedStatusTest(unittest.TestCase):
    """При подборе исключённые экспертизы не идут в критерии, отказы и нагрузку; блокировка за 7 дней — идут."""

    def setUp(self):
        """Текст запроса подбора."""
        with open(os.path.join(ROOT, "queries", "experts_for_expertise.sql"), encoding="utf-8") as f:
            self.sql = f.read()

    def test_filter_places(self):
        """Фильтр в основном соединении, в declines_since_start (2) и в expert_requests (2); не в recent_declines."""
        self.assertEqual(self.sql.count("(e.status IS NULL OR e.status <> {{EXCLUDED_STATUS}})"), 3)
        self.assertEqual(self.sql.count("(e1.status IS NULL OR e1.status <> {{EXCLUDED_STATUS}})"), 2)
        self.assertIn("ON e.id = ee.expertise_id AND e.deleted_at IS NULL AND (e.status IS NULL OR e.status <> "
                      "{{EXCLUDED_STATUS}})", self.sql)
        recent = self.sql[self.sql.index("recent_declines AS ("):self.sql.index("expert_decline_counts AS (")]
        self.assertNotIn("{{EXCLUDED_STATUS}}", recent)
        start = self.sql.index("declines_since_start AS (")
        cte = self.sql[start:self.sql.index("blocked_experts AS (", start)]
        self.assertEqual(cte.count("{{EXCLUDED_STATUS}}"), 2)

    def test_both_placeholders_applied(self):
        """После подстановок в запросе не остаётся плейсхолдеров, число привязок прежнее."""
        with stubbed_import("search_experts.pipeline") as m:
            out = m.apply_excluded_status(m.apply_rating_start(self.sql))
            self.assertNotIn("{{", out)
            self.assertEqual(out.count("?"), self.sql.count("?"))


if __name__ == "__main__":
    unittest.main()
