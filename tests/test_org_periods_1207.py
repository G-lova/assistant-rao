"""Профиль организации за дополнительные периоды — фильтр по периоду на карточке (07.12.2026).

Карточка показывает профиль за 12 месяцев; за 24 и 36 месяцев и с начала года — ``ai_analysis.periods``, тем же кодом,
без модели (резюме шаблонное), закупки читаются один раз за самый длинный период.
"""
import asyncio
import unittest
from datetime import date, timedelta

from tests.test_rm_package import _contract


def _ago(days: int) -> str:
    return (date.today() - timedelta(days=days)).isoformat()


class OrgPeriodsTest(unittest.TestCase):
    """Основной профиль — свои 12 месяцев, дополнительные — свои окна."""

    def analyzer(self, cust):
        try:
            from risk_monitoring.org_analyzer import OrgAnalyzer
        except ImportError as e:
            raise unittest.SkipTest(f"нет зависимостей: {e}")
        an = OrgAnalyzer.__new__(OrgAnalyzer)
        an.env, an.push_results, an.llm, an.model, an.repo = "dev", False, None, None, None
        an.roles, an.period_months, an.stats = ("customer",), 12, {"llm_resume": 0}
        orgs = [{"id": 2, "year": date.today().year, "inn": "2222222222", "kpp": "1", "name": "ГБУ", "monitoring": 1}]
        heads = []

        async def query(name, head=(), **lists):
            if name == "customer_contracts.sql":
                heads.append(head[0])
                return [c for c in cust if c["date_public"] >= head[0]]
            return {"org_rows.sql": orgs, "org_group.sql": orgs}.get(name, [])

        an._query = query
        return an, heads

    def test_default_ytd_only(self):
        """По умолчанию (07.12.2026) — только «с начала года»; 24 и 36 месяцев не считаются."""
        an, heads = self.analyzer([dict(_contract(1), organisation_id=2, date_public=_ago(30))])
        ai = asyncio.run(an.analyze_ids([2]))[0]["ai_analysis"]
        self.assertEqual(set(ai.get("periods") or {}) - {"ytd"}, set())

    def test_periods(self):
        """Механизм периодов: 24 и 36 месяцев, если включить их в ORG_EXTRA_PERIODS."""
        from unittest import mock

        from configs import settings

        cust = [dict(_contract(i), organisation_id=2, date_public=_ago(d))
                for i, d in enumerate((30, 100, 200, 500, 600, 900, 1000))]
        an, heads = self.analyzer(cust)
        with mock.patch.object(settings, "ORG_EXTRA_PERIODS", ("24", "36", "ytd")):
            ai = asyncio.run(an.analyze_ids([2]))[0]["ai_analysis"]
        # закупки читаются один раз — с начала самого длинного периода (36 месяцев)
        self.assertEqual(heads, [(date.today() - timedelta(days=round(30.44 * 36))).isoformat()])
        self.assertEqual(ai["customer"]["metrics"]["contracts"], 3)
        self.assertEqual(set(ai["periods"]), {"24", "36", "ytd"})
        self.assertEqual(ai["periods"]["24"]["customer"]["metrics"]["contracts"], 5)
        self.assertEqual(ai["periods"]["36"]["customer"]["metrics"]["contracts"], 7)
        self.assertEqual(ai["periods"]["36"]["months"], 36)
        self.assertEqual(ai["periods"]["ytd"]["since"], date(date.today().year, 1, 1).isoformat())
        sec = ai["periods"]["36"]["customer"]
        self.assertTrue(sec["resume"])
        self.assertNotIn("resume_entities", sec)
        self.assertTrue(all("evidence" not in r for r in sec["risks"]))

    def test_custom_window(self):
        """Профиль за произвольный период: только закупки в [since, until], без periods и без delta."""
        cust = [dict(_contract(i), organisation_id=2, date_public=_ago(d))
                for i, d in enumerate((30, 100, 200, 500, 600, 900, 1000))]
        an, heads = self.analyzer(cust)
        an.include_periods = False
        res = asyncio.run(an.analyze_ids([2], since=_ago(650), until=_ago(150)))[0]
        ai = res["ai_analysis"]
        self.assertEqual(heads, [_ago(650)])
        self.assertEqual(ai["customer"]["metrics"]["contracts"], 3)   # 200, 500, 600 дней назад
        self.assertEqual((ai["period"]["since"], ai["period"]["until"], ai["as_of"]),
                         (_ago(650), _ago(150), _ago(150)))
        self.assertNotIn("periods", ai)
        self.assertIsNone(ai["customer"].get("delta"))

    def test_disabled(self):
        from unittest import mock

        from configs import settings

        an, heads = self.analyzer([dict(_contract(1), organisation_id=2, date_public=_ago(30))])
        with mock.patch.object(settings, "ORG_EXTRA_PERIODS", ()):
            ai = asyncio.run(an.analyze_ids([2]))[0]["ai_analysis"]
        self.assertNotIn("periods", ai)


if __name__ == "__main__":
    unittest.main()
