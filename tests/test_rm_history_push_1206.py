"""История оценки: решения аналитиков по датам и отправка ряда в журнал (06.12.2026).

Вопрос Артура: аналитик снял риск 21.11 без новых документов ЕИС — в истории нужны обе точки (20.11 — до решения,
21.11 — после), с датой пересчёта; так же для затухания. Раньше история применяла текущие решения ко всем датам и
стояла только на датах событий ЕИС.

Проверяется:
1. решения на дату по журналу смен статуса (``risk_monitoring_document_risk_events``) и ``status_changed_at``;
2. в ряду закупки точка в день решения, а до него риск в балле;
3. пакеты ``PUT ai-analysis-log/history``: точки, границы, деление по 500;
4. отправка только в окружениях ``RM_HISTORY_PUSH_ENVS``.
"""
import asyncio
import json
import unittest

from risk_monitoring import history_push, risk_decisions as rd

EVENT = {"contract_id": 26, "scope_type": "contract", "scope_id": 26, "rule_id": "DOC-004", "from_status": "0",
         "to_status": "2", "created_at": "2024-11-20 20:55:40"}


class DecisionsOnDateTest(unittest.TestCase):
    """Статус строк риска на дату."""

    def setUp(self):
        self.entry = rd.group_rows([{"contract_id": 26, "scope_type": "contract", "scope_id": 26, "rule_id": "DOC-004",
                                     "status": 2}])
        self.events = rd.group_events([EVENT])

    def test_before_and_after(self):
        self.assertEqual(rd.entry_on(self.entry[26], self.events[26], "2024-11-19")["codes"], {"DOC-004": 0})
        self.assertEqual(rd.entry_on(self.entry[26], self.events[26], "2024-11-20")["codes"], {"DOC-004": 2})
        self.assertEqual(rd.decision_days(self.events[26]), ["2024-11-20"])

    def test_status_changed_at(self):
        """Решение без записи в журнале — по status_changed_at."""
        ev = rd.add_status_dates({}, [{"contract_id": 26, "scope_type": "contract", "scope_id": 26,
                                       "rule_id": "DOC-005", "status": 1,
                                       "status_changed_at": "2024-12-01 10:00:00"}])
        self.assertEqual(ev[26][("contract", 26, "DOC-005")], [("2024-12-01", 0, 1)])
        # строка с записью в журнале не дополняется
        both = rd.add_status_dates(rd.group_events([EVENT]), [{**EVENT, "status": 2,
                                                               "status_changed_at": "2024-11-25 00:00:00"}])
        self.assertEqual(both[26][("contract", 26, "DOC-004")], [("2024-11-20", 0, 2)])

    def test_labels_without_codes(self):
        """Записи stage до 09.11.2026: в meta только подписи «from» / «to»."""
        ev = rd.group_events([{"contract_id": 1399, "scope_type": "file", "scope_id": 7, "rule_id": "DOC-005",
                               "from_label": "На рассмотрении", "to_label": "На контроле",
                               "created_at": "2026-10-01 14:55:56"},
                              {"contract_id": 1399, "scope_type": "file", "scope_id": 7, "rule_id": "DOC-001",
                               "from_label": "Подтверждён", "to_label": "На рассмотрении",
                               "created_at": "2026-10-01 14:50:10"},
                              {"contract_id": 1399, "scope_type": "file", "scope_id": 7, "rule_id": "DOC-001",
                               "from_label": "На рассмотрении", "to_label": "Подтверждён",
                               "created_at": "2026-10-01 14:49:55"}])
        self.assertEqual(ev[1399][("file", 7, "DOC-005")], [("2026-10-01", 0, 3)])
        # порядок — по времени, не по строкам выгрузки: подтвердили и тут же вернули на рассмотрение
        self.assertEqual(ev[1399][("file", 7, "DOC-001")], [("2026-10-01", 0, 1), ("2026-10-01", 1, 0)])
        self.assertEqual(rd.entry_on(None, ev[1399], "2026-10-01")["rows"][("file", 7, "DOC-001")], 0)

    def test_no_events_keeps_current(self):
        self.assertIs(rd.entry_on(self.entry[26], None, "2024-11-01"), self.entry[26])


class HistoryDecisionTest(unittest.TestCase):
    """Ряд закупки: точка в день решения."""

    def test_point_on_decision_day(self):
        from tests.test_rm_as_of_1130 import HistoryTest

        t = HistoryTest()
        an = t.analyzer()
        base_query = an._query

        async def query(name, head=(), **lists):
            if name == "risk_decisions.sql":
                return [{"contract_id": 26, "scope_type": "contract", "scope_id": 26, "rule_id": "DOC-004",
                         "status": 2}]
            if name == "risk_decision_events.sql":
                return [dict(EVENT)]
            return await base_query(name, head, **lists)

        an._query = query
        res = asyncio.run(an.history([26], until="2024-11-30", include_series=True))
        series = {s["as_of"]: s for s in res[0]["series"]}
        self.assertEqual(series["2024-11-20"]["reason"], "decision")
        self.assertIn("DOC-004", series["2024-11-12"]["risk_codes"])      # до решения риск в балле
        self.assertNotIn("DOC-004", series["2024-11-20"]["risk_codes"])   # с дня решения — снят
        self.assertNotIn("DOC-004", series["2024-11-25"]["risk_codes"])


class FileStatusOnDateTest(unittest.TestCase):
    """Решение по строке документа снимает риск только с его дня (stage, закупка 2065, 07.12.2026)."""

    FILE_EVENT = {"contract_id": 26, "scope_type": "file", "scope_id": 10, "rule_id": "DOC-004", "from_status": "0",
                  "to_status": "2", "created_at": "2024-11-20 11:34:39"}

    def test_statuses_on(self):
        ev = rd.group_events([self.FILE_EVENT])[26]
        cur = {(10, "DOC-004"): 2, (11, "DOC-005"): 1}
        self.assertEqual(rd.file_statuses_on(cur, ev, "2024-11-19"), {(10, "DOC-004"): 0, (11, "DOC-005"): 1})
        self.assertEqual(rd.file_statuses_on(cur, ev, "2024-11-20"), cur)
        self.assertEqual(rd.file_statuses_on(cur, None, "2024-11-19"), cur)

    def test_history(self):
        """Строка документа отклонена 20.11: до 20.11 риск документа в балле, с 20.11 — нет."""
        from tests.test_rm_as_of_1130 import HistoryTest

        an = HistoryTest().analyzer()
        base_query = an._query

        async def query(name, head=(), **lists):
            if name == "file_risk_statuses.sql":
                return [{"file_id": 10, "rule_id": "DOC-004", "status": 2}]
            if name == "risk_decisions.sql":
                return [{"contract_id": 26, "scope_type": "file", "scope_id": 10, "rule_id": "DOC-004", "status": 2}]
            if name == "risk_decision_events.sql":
                return [dict(self.FILE_EVENT)]
            return await base_query(name, head, **lists)

        an._query = query
        res = asyncio.run(an.history([26], until="2024-11-30", include_series=True))
        series = {s["as_of"]: s for s in res[0]["series"]}
        self.assertIn("DOC-004", series["2024-11-12"]["risk_codes"])
        self.assertNotIn("DOC-004", series["2024-11-20"]["risk_codes"])
        self.assertNotIn("DOC-004", series["2024-11-25"]["risk_codes"])


class PushTest(unittest.TestCase):
    """Точки и пакеты PUT."""

    def test_row(self):
        snap = {"as_of": "2026-11-21", "score": 50.0, "zone": "yellow", "stage": "notice"}
        self.assertEqual(history_push.row("contract", snap),
                         {"as_of": "2026-11-21", "ai_analysis": {"profile": {"score": 50.0, "zone": "yellow"},
                                                                 "passport": {"stage": "notice"},
                                                                 "as_of": "2026-11-21"}})
        org = history_push.row("organisation", {"as_of": "2026-11-21", "customer": {"quality_index": 88.0,
                                                                                    "score": 12.0, "zone": "green"},
                                                "supplier": None})
        self.assertEqual(org["ai_analysis"], {"customer": {"quality_index": 88.0, "score": 12.0, "zone": "green"},
                                              "as_of": "2026-11-21"})

    def test_batches(self):
        rows = [{"as_of": f"2026-01-{d:02d}"} for d in range(1, 6)]
        self.assertEqual(history_push.batches(rows, None, None, 500),
                         [{"rows": rows, "since": None, "through": None}])
        b = history_push.batches(rows, None, "2026-02-01", 2)
        self.assertEqual([(x["since"], x["through"], len(x["rows"])) for x in b],
                         [("2000-01-01", "2026-01-02", 2), ("2026-01-03", "2026-01-04", 2),
                          ("2026-01-05", "2026-02-01", 1)])
        # через through без since — API отвечает 400: в один пакет through не попадает
        self.assertIsNone(history_push.batches(rows, None, "2026-02-01", 500)[0]["through"])

    def test_push_env(self):
        calls = []

        class Api:
            async def put_history(s, table, rid, rows, since, through):
                calls.append((table, rid, len(rows), since, through))
                return {"deleted": 0, "inserted": len(rows)}

        series = [{"as_of": "2026-11-20", "score": 80.0, "zone": "red"},
                  {"as_of": "2026-11-21", "score": 50.0, "zone": "yellow"}]
        # окружение без метода приёма истории — ряд не отправляется
        self.assertIsNone(asyncio.run(history_push.push(Api(), "neuro", "contract", 26, series)))
        self.assertTrue(history_push.enabled("dev"))
        self.assertTrue(history_push.enabled("prod"))     # метод на prod с 08.12.2026
        res = asyncio.run(history_push.push(Api(), "stage", "contract", 26, series))
        self.assertEqual(res, {"deleted": 0, "inserted": 2, "batches": 1})
        self.assertEqual(calls, [("risk_monitoring_contracts", 26, 2, None, None)])

    def test_push_error_not_raised(self):
        class Api:
            async def put_history(s, *a):
                raise RuntimeError("HTTP 404")

        res = asyncio.run(history_push.push(Api(), "stage", "contract", 26, [{"as_of": "2026-11-20"}]))
        self.assertIn("HTTP 404", res["error"])

    def test_push_without_counters_is_error(self):
        """200 без deleted/inserted — ошибка с текстом ответа, а не «0/0» (08.12.2026)."""
        class Api:
            async def put_history(s, *a):
                return {"message": "Nothing to update"}

        res = asyncio.run(history_push.push(Api(), "stage", "contract", 26, [{"as_of": "2026-11-20"}]))
        self.assertIn("Nothing to update", res["error"])


if __name__ == "__main__":
    unittest.main()


class HistoryAfterDecisionsTest(unittest.TestCase):
    """История закупок после пересчёта по решениям — задачей с задержкой (07.12.2026)."""

    def test_scheduled_with_countdown(self):
        from unittest import mock

        from configs import settings
        from tests.stubs import stubbed_import

        with stubbed_import("risk_monitoring.tasks") as t:
            with mock.patch.object(t.rm_contracts_history_task, "apply_async") as aa:
                self.assertEqual(t._schedule_history_after_decisions("stage", [7, 3, 7]), 2)
                aa.assert_called_once_with(args=["stage"], kwargs={"card_ids": [3, 7]}, queue="risk_monitoring",
                                           countdown=settings.RM_HISTORY_AFTER_DECISIONS_SEC)
            with mock.patch.object(settings, "RM_HISTORY_AFTER_DECISIONS_SEC", None):
                self.assertIsNone(t._schedule_history_after_decisions("stage", [7]))


class HistoryAfterAnalysisTest(unittest.TestCase):
    """История закупок, пересобранных ручным анализом, — задачей с задержкой (08.12.2026)."""

    def test_scheduled(self):
        from unittest import mock

        from configs import settings
        from tests.stubs import stubbed_import

        with stubbed_import("risk_monitoring.tasks") as t:
            with mock.patch.object(t.rm_contracts_history_task, "apply_async") as aa:
                self.assertEqual(t._schedule_history_after_analysis("stage", [1338, 1336]), 2)
                aa.assert_called_once_with(args=["stage"], kwargs={"card_ids": [1336, 1338]},
                                           queue="risk_monitoring", countdown=settings.RM_HISTORY_AFTER_ANALYSIS_SEC)
            with mock.patch.object(t.rm_contracts_history_task, "apply_async") as aa:
                self.assertIsNone(t._schedule_history_after_analysis("stage", []))
                aa.assert_not_called()
            with mock.patch.object(settings, "RM_HISTORY_AFTER_ANALYSIS_SEC", None):
                self.assertIsNone(t._schedule_history_after_analysis("stage", [7]))
