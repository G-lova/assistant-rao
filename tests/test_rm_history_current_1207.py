"""История оценки закупки собирается так же, как текущая оценка (07.12.2026): сравнение с похожими закупками
(FIN-001) и контракты заказчика по поставщикам (BEH-006) учитываются и в ряду на даты. Граница периода профиля
организации — 60 календарных месяцев."""
import asyncio
import unittest

from risk_monitoring.org_analyzer import earliest_since
from tests import test_rm_as_of_1130 as as_of_tests


class HistoryAsCurrentTest(unittest.TestCase):
    """FIN-001 и BEH-006 в истории — по тем же данным, что в текущей оценке."""

    def test_benchmark_and_supplier_counts(self):
        """``_benchmark`` вызывается на каждой сборке, ``supplier_counts`` закупки уходит в сборку и помечается как
        текущее (``supplier_counts_current``); отметки ``benchmark_skipped`` больше нет."""
        an = as_of_tests.HistoryTest().analyzer()
        calls = []

        async def counts(cards):
            return {26: {"7700000000": 3}}

        def bench(built):
            calls.append(built["passport"].get("stage"))
            built["benchmark"] = {"peers": 0}

        an._supplier_counts, an._benchmark = counts, bench
        res = asyncio.run(an.history([26], until="2024-12-02", include_series=True))
        series = res[0]["series"]
        eis = [s for s in series if s["reason"] == "eis"]
        self.assertGreaterEqual(len(calls), len(eis))          # на каждую сборку по событию ЕИС
        approx = series[-1]["approximations"]
        self.assertIn("benchmark_current", approx)
        self.assertIn("supplier_counts_current", approx)
        self.assertNotIn("benchmark_skipped", approx)


class NoEventsHistoryTest(unittest.TestCase):
    """Закупка без событий ЕИС, только с файлами (08.12.2026): ряд с даты публикации карточки."""

    def _run(self, date_public):
        an = as_of_tests.HistoryTest().analyzer()
        query = an._query

        async def no_xml(name, head=(), **lists):
            if name == "contract_xml.sql":
                return []
            rows = await query(name, head, **lists)
            if name == "contract_cards.sql":
                for r in rows:
                    r["date_public"] = date_public
            return rows

        an._query = no_xml
        return asyncio.run(an.history([26], until="2024-12-02", include_series=True))[0]

    def test_from_card_date(self):
        """Первая точка — дата публикации (reason card), дальше — понедельники затухания."""
        res = self._run("2024-11-05")
        self.assertEqual(res["status"], "done")
        series = res["series"]
        self.assertEqual((series[0]["as_of"], series[0]["reason"]), ("2024-11-05", "card"))
        self.assertTrue(all(s["reason"] in ("card", "decay", "decision") for s in series))

    def test_no_date(self):
        """Без даты публикации или с датой позже конца ряда — по-прежнему no_events."""
        self.assertEqual(self._run(None)["status"], "no_events")
        self.assertEqual(self._run("2025-01-10")["status"], "no_events")


class EarliestSinceTest(unittest.TestCase):
    """Самое раннее начало периода профиля: 60 месяцев вместе с днём конца."""

    def test_bounds(self):
        """Как на дашбордах: при конце 30.06.2026 — не раньше 01.07.2021; короткие месяцы — последний день."""
        self.assertEqual(earliest_since("2026-06-30"), "2021-07-01")
        self.assertEqual(earliest_since("2026-12-07"), "2021-12-08")
        self.assertEqual(earliest_since("2026-03-31"), "2021-04-01")
        self.assertEqual(earliest_since("2028-02-29"), "2023-03-01")
        self.assertEqual(earliest_since("2026-12-07", 12), "2025-12-08")


if __name__ == "__main__":
    unittest.main()
