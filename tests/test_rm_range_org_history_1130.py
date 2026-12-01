"""Сводка за произвольный период по срезам (этап 3) и аналитика организации на даты (этап 4), 30.11.2026."""
import asyncio
import json
import unittest
from datetime import date

from risk_monitoring import org_history as oh
from risk_monitoring import range_summary as rs
from tests.test_rm_package import _contract


def snap(score, zone, codes=(), as_of="2026-10-01", stage="contract"):
    """Срез закупки."""
    return {"as_of": as_of, "score": score, "zone": zone, "risk_codes": list(codes), "stage": stage,
            "risks": [{"rule_id": c, "level": 0.6, "confidence": 0.9, "sources": ["rule"]} for c in codes]}


class RangeSummaryTest(unittest.TestCase):
    """Разница состояний на начало и на конец периода."""

    def test_build(self):
        """Вошла в красную, вышла из красной, новая, рост и снижение балла, появившиеся и снятые коды."""
        start = {1: snap(40, "yellow", ["A"]), 2: snap(80, "red", ["B"]), 3: snap(30, "green", ["C"])}
        end = {1: snap(75, "red", ["A", "D"], "2026-11-10"), 2: snap(50, "yellow", [], "2026-11-12"),
               3: snap(30, "green", ["C"]), 4: snap(72, "red", ["D"], "2026-11-15")}
        out = rs.build(start, end, "2026-11-01", "2026-11-30", {1: {"number": "N1"}})
        self.assertEqual(out["contracts"], {"start": 3, "end": 4, "new": 1, "changed": 2})
        self.assertEqual(out["zones"]["end"], {"green": 1, "yellow": 1, "red": 2})
        self.assertEqual([x["card_id"] for x in out["to_red"]["items"]], [1, 4])
        self.assertEqual(out["to_red"]["items"][0]["number"], "N1")
        self.assertEqual([x["card_id"] for x in out["from_red"]["items"]], [2])
        self.assertEqual((out["score_up"]["total"], out["score_down"]["total"]), (1, 1))
        self.assertEqual({r["rule_id"]: r["contracts"] for r in out["new_risks"]}, {"D": 2})
        self.assertEqual([r["rule_id"] for r in out["closed_risks"]], ["B"])
        self.assertEqual(out["period"]["start_state_on"], "2026-10-31")
        self.assertIn("вошли в красную зону 2", out["resume"])

    def test_merge_prefers_history(self):
        """Ряд «на даты» важнее живого среза той же закупки."""
        self.assertEqual(rs.merge_states({1: {"v": "h"}}, {1: {"v": "a"}, 2: {"v": "a"}}),
                         {1: {"v": "h"}, 2: {"v": "a"}})


class OrgHistoryPureTest(unittest.TestCase):
    """Строки закупок организации на дату."""

    def test_days(self):
        """Шаг по дням по умолчанию: каждый день включительно; неизвестный шаг — ошибка."""
        self.assertEqual(len(oh.series_dates(date(2026, 11, 1), date(2026, 11, 30))), 30)
        with self.assertRaises(ValueError):
            oh.series_dates(date(2026, 11, 1), date(2026, 11, 30), "week")

    def test_month_ends(self):
        """Концы месяцев и сама последняя дата."""
        self.assertEqual(oh.month_ends(date(2026, 9, 15), date(2026, 11, 30)),
                         [date(2026, 9, 30), date(2026, 10, 31), date(2026, 11, 30)])
        self.assertEqual(oh.month_ends(date(2026, 11, 3), date(2026, 11, 20)), [date(2026, 11, 20)])

    def test_row_on(self):
        """До контракта — без поставщика и цены; на извещении — без протокола; расторжение — только если
        расторгнута; без среза — не оценена."""
        row = _contract(1, term_code="1", penalty_fact="true")
        r, ok = oh.row_on(row, snap(60, "yellow", ["DOC-004"], stage="notice"))
        self.assertTrue(ok)
        self.assertIsNone(r["supplier_inn"])
        self.assertIsNone(r["contract_price"])
        self.assertIsNone(r["app_count"])
        self.assertEqual(json.loads(r["risk_codes"]), ["DOC-004"])
        r, _ = oh.row_on(row, snap(60, "yellow", stage="execution"))
        self.assertEqual(r["supplier_inn"], "1111111111")
        self.assertIsNone(r["term_code"])
        self.assertEqual(oh.row_on(row, snap(60, "yellow", stage="terminated"))[0]["term_code"], "1")
        r, ok = oh.row_on(row, None)
        self.assertFalse(ok)
        self.assertIsNone(r["score"])

    def test_rows_on_window(self):
        """Окно публикации: 12 месяцев до даты; позже даты — нет."""
        rows = [_contract(1, date_public="2026-01-10"), _contract(2, date_public="2024-01-10"),
                _contract(3, date_public="2026-12-01")]
        out, cnt = oh.rows_on(rows, {1: snap(10, "green")}, date(2026, 6, 30), 12)
        self.assertEqual([r["id"] for r in out], [1])
        self.assertEqual(cnt, {"contracts": 1, "dated": 1, "undated": 0})


class OrgHistoryFlowTest(unittest.TestCase):
    """OrgAnalyzer.history: профиль на конец месяцев по срезам закупок."""

    def _analyzer(self):
        """OrgAnalyzer без внешней БД: 6 закупок заказчика; до 15.10 — извещение, после — исполнение."""
        try:
            from risk_monitoring.org_analyzer import OrgAnalyzer
        except ImportError as e:
            raise unittest.SkipTest(f"нет зависимостей: {e}")
        an = OrgAnalyzer.__new__(OrgAnalyzer)
        an.env, an.push_results, an.llm, an.model = "dev", False, None, None
        an.roles, an.period_months, an.stats = ("customer",), 12, {"llm_resume": 0}
        this_year = date.today().year
        orgs = [{"id": 2, "year": this_year, "inn": "2222222222", "kpp": "1", "name": "ГБУ", "monitoring": 1}]
        cust = [dict(_contract(i, customer="2222222222"), organisation_id=2, date_public="2026-09-05")
                for i in range(1, 7)]

        async def query(name, head=(), **lists):
            return {"org_rows.sql": orgs, "org_group.sql": orgs, "customer_contracts.sql": cust}.get(name, [])

        saved = {}

        class Repo:
            async def snapshots_at(self, env, kind, on, ids, source=None):
                stage = "notice" if on < "2026-10-15" else "execution"
                return {i: snap(70 if stage == "execution" else 20, "red" if stage == "execution" else "green",
                                ["DOC-004"], on, stage) for i in ids}

            async def replace_history_snapshots(self, env, kind, eid, series, min_delta):
                saved[(kind, eid)] = series
                return len(series)

        an._query, an.repo = query, Repo()
        return an, saved

    def test_flow(self):
        """Две даты (шаг month): на первую закупки ещё на извещении, на вторую — с контрактами."""
        an, saved = self._analyzer()
        res = asyncio.run(an.history([2], since="2026-09-20", until="2026-10-31", include_series=True,
                                     step="month"))
        self.assertEqual(res[0]["status"], "done")
        ser = res[0]["series"]
        self.assertEqual([s["as_of"] for s in ser], ["2026-09-30", "2026-10-31"])
        self.assertEqual(ser[0]["contracts"]["customer"], {"contracts": 6, "dated": 6, "undated": 0})
        self.assertEqual(len(saved[("organisation", 2)]), 2)
        self.assertTrue(all(s["source"] == "history" for s in saved[("organisation", 2)]))

    def test_daily_thinning(self):
        """Ряд по дням: точек столько, сколько дней, запись — только изменений (здесь две: смена стадии)."""
        try:
            from risk_monitoring.org_analyzer import OrgAnalyzer  # noqa: F401
        except ImportError as e:
            raise unittest.SkipTest(f"нет зависимостей: {e}")
        an, saved = self._analyzer()
        res = asyncio.run(an.history([2], since="2026-10-01", until="2026-10-31", include_series=True))
        self.assertEqual(len(res[0]["series"]), 31)
