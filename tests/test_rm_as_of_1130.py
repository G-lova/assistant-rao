"""Анализ закупки на дату (этап 2, 30.11.2026): входные данные на дату, ряд срезов по датам событий, текущий
результат закупки не меняется."""
import asyncio
import json
import unittest
from datetime import date

from risk_monitoring import as_of
from tests.test_rm_package import CARD, DATASET


def xml(i, tag, at, risks=(), code=None):
    """XML ЕИС закупки с событием."""
    return {"id": i, "card_id": 26, "xml_tag": tag, "eis_version": 1, "exact_date": at[:10],
            "event": json.dumps({"code": code or tag, "title": tag, "event_at": at}),
            "risks": json.dumps([{"rule_id": r, "level": 0.6, "confidence": 0.8, "title": r} for r in risks]),
            "rm_status": "completed"}


XMLS = [xml(1, "epNotificationEF2020", "2024-11-12T17:04:17", code="PUR-001"),
        xml(2, "epProtocolEF2020Final", "2024-11-25T10:00:00", ("PROC-001",), code="PUR-005"),
        xml(3, "contract", "2024-12-02T12:00:00", code="CON-001"),
        xml(4, "contractProcedure", "2025-03-01T09:00:00", ("CTR-004",), code="CON-005")]
FILES = [{"id": 10, "card_id": 26, "xml_source_id": 1, "file_name": "Извещение.pdf", "rm_status": "completed",
          "risks": json.dumps([{"rule_id": "DOC-004", "level": 0.5, "confidence": 0.7, "title": "x"}])},
         {"id": 11, "card_id": 26, "xml_source_id": 3, "file_name": "Контракт.pdf", "rm_status": "completed",
          "risks": "[]"},
         {"id": 12, "card_id": 26, "xml_source_id": 1, "file_name": "Проект контракта.pdf", "rm_status": "completed",
          "risks": "[]", "superseded_by": json.dumps({"file_id": 11, "xml_id": 3})},
         {"id": 13, "card_id": 26, "xml_source_id": None, "file_name": "Без XML.pdf", "rm_status": "completed",
          "risks": "[]"}]


class InputsOnTest(unittest.TestCase):
    """Отбор входных данных на дату."""

    def item(self):
        """Закупка: извещение → протокол → контракт → исполнение."""
        return {"card": dict(CARD), "files": [dict(f) for f in FILES], "xmls": [dict(x) for x in XMLS],
                "values": {"pz_p5": 1}}

    def test_notice_date(self):
        """На дату извещения: только его XML и файлы, без контракта, поставщика, протокола и исполнения."""
        inp = as_of.inputs_on(self.item(), date(2024, 11, 20))
        self.assertEqual([x["id"] for x in inp["xmls"]], [1])
        self.assertEqual(sorted(f["id"] for f in inp["files"]), [10, 12, 13])
        self.assertIsNone(next(f for f in inp["files"] if f["id"] == 12)["superseded_by"])  # замены ещё не было
        ds = inp["card"]["dataset"]
        for k in ("supplier", "contract_details", "ispolnenie", "protocol", "procedure"):
            self.assertNotIn(k, ds)
        self.assertEqual(ds["izvejenie"]["nmck"], DATASET["izvejenie"]["nmck"])
        self.assertIn("undated_files:1", inp["approximations"])

    def test_contract_date(self):
        """После контракта: проект контракта заменён, поставщик есть, исполнения ещё нет."""
        inp = as_of.inputs_on(self.item(), date(2024, 12, 2))
        self.assertTrue(next(f for f in inp["files"] if f["id"] == 12)["superseded_by"])
        ds = inp["card"]["dataset"]
        self.assertIn("supplier", ds)
        self.assertIn("protocol", ds)
        self.assertNotIn("procedure", ds)
        self.assertEqual(inp["removed"], ["procedure"])

    def test_no_contract_xml_keeps_dataset(self):
        """Нет ни одного XML контракта (мониторинг начат позже) — разделы карточки не убираются."""
        item = self.item()
        item["xmls"] = [XMLS[0]]
        inp = as_of.inputs_on(item, date(2024, 11, 20))
        self.assertIn("supplier", inp["card"]["dataset"])
        self.assertIn("dataset_current", inp["approximations"])

    def test_superseded_by_foreign_xml(self):
        """Замена XML, которого нет среди XML закупки, действует на всех датах (датировать нечем)."""
        item = self.item()
        item["files"][2]["superseded_by"] = json.dumps({"file_id": 99, "xml_id": 777})
        inp = as_of.inputs_on(item, date(2024, 11, 20))
        self.assertTrue(next(f for f in inp["files"] if f["id"] == 12)["superseded_by"])

    def test_empty_sections_not_flagged(self):
        """Закупка на стадии извещения: пустые разделы контракта и протокола — не «сведения текущие»."""
        card = dict(CARD, dataset=json.dumps({"izvejenie": DATASET["izvejenie"], "protocol": {"app_count": None},
                                              "contract_details": {}, "procedure": {"term_code": None}}))
        inp = as_of.inputs_on({"card": card, "files": [], "xmls": [XMLS[0]], "values": None}, date(2024, 11, 20))
        self.assertNotIn("dataset_current", inp["approximations"])

    def test_dates_and_checks(self):
        """Даты событий без повторов, по возрастанию, с границей; проверки — по дате решения."""
        self.assertEqual(as_of.xml_dates(XMLS, date(2024, 12, 31)),
                         [date(2024, 11, 12), date(2024, 11, 25), date(2024, 12, 2)])
        inp = as_of.inputs_on(self.item(), date(2024, 11, 20), [{"date": "2024-11-15"}, {"date": "2025-01-10"}])
        self.assertEqual(len(inp["checks"]), 1)


class HistoryTest(unittest.TestCase):
    """Ряд срезов закупки по датам событий."""

    def analyzer(self):
        """ContractAnalyzer без внешних зависимостей (как в test_rm_package)."""
        try:
            from risk_monitoring.contract_analyzer import ContractAnalyzer
        except ImportError as e:
            raise unittest.SkipTest(f"нет зависимостей: {e}")
        an = ContractAnalyzer.__new__(ContractAnalyzer)
        an.env, an.force, an.push_results, an.llm, an.model, an.stats = "dev", False, False, None, None, {}
        an.analyze_documents, an.documents, an.http_manager, an.environment, an.use_llm = False, {}, None, "dev", False
        an.replaced, an.saved, an.patched = [], [], []

        class Repo:
            async def get_rm_results(s, env, kind, ids):
                return {}

            async def save_rm_result(s, *a, **k):
                an.saved.append(a)

            async def replace_history_snapshots(s, env, kind, eid, series, min_delta):
                an.replaced.append((kind, eid, series))
                return len(series)

        class Api:
            async def patch_ai_analysis(s, *a):
                an.patched.append(a)

        an.repo, an.risk_api = Repo(), Api()
        data = {"contract_cards.sql": [dict(CARD)], "contract_files.sql": [dict(f) for f in FILES],
                "contract_xml.sql": [dict(x) for x in XMLS],
                "contract_rules.sql": [{"card_id": 26, "rule_values": json.dumps({"pz_p5": 1})}]}

        async def query(name, head=(), **lists):
            return [dict(r) for r in data.get(name, [])]

        an._query = query
        return an

    def test_series(self):
        """Срез на каждую дату события; на дату извещения нет рисков протокола и исполнения; ничего не записано
        во внешнюю БД и в ai_rm_results."""
        an = self.analyzer()
        res = asyncio.run(an.history([26, 99], include_series=True))
        self.assertEqual([r["status"] for r in res], ["done", "not_found"])
        # точки событий ЕИС; кроме них в ряду — понедельники пересчёта затухания (06.12.2026)
        series = [s for s in res[0]["series"] if s["reason"] == "eis"]
        self.assertEqual([s["as_of"] for s in series], ["2024-11-12", "2024-11-25", "2024-12-02", "2025-03-01"])
        from datetime import date

        decay = [s["as_of"] for s in res[0]["series"] if s["reason"] == "decay"]
        self.assertTrue(decay and all(date.fromisoformat(d).weekday() == 0 for d in decay))
        first, last = series[0], series[-1]
        self.assertNotIn("PROC-001", first["risk_codes"])
        self.assertNotIn("CTR-004", first["risk_codes"])
        self.assertIn("DOC-004", first["risk_codes"])
        self.assertIn("PROC-001", series[1]["risk_codes"])
        self.assertIn("CTR-004", last["risk_codes"])
        self.assertEqual(first["stage"], "notice")
        self.assertEqual(last["stage"], "contract")   # в карточке нет сведений об исполнении
        self.assertEqual((an.saved, an.patched), ([], []))
        self.assertEqual(an.replaced[0][:2], ("contract", 26))
        self.assertTrue(all(s["source"] == "history" for s in an.replaced[0][2]))

    def test_until(self):
        """Граница ряда: до заключения контракта."""
        res = asyncio.run(self.analyzer().history([26], until="2024-11-30", include_series=True))
        self.assertEqual([s["as_of"] for s in res[0]["series"]], ["2024-11-12", "2024-11-18", "2024-11-25"])
        self.assertEqual([s["reason"] for s in res[0]["series"]], ["eis", "decay", "eis"])


class SeriesThinningTest(unittest.TestCase):
    """Ряд прореживается без учёта даты."""

    def test_ignore_date(self):
        """Тот же балл и коды на другую дату — не изменение для ряда, но изменение для живого среза."""
        from risk_monitoring import snapshots

        a = {"as_of": "2024-11-12", "score": 30.0, "zone": "green", "risk_codes": ["DOC-004"]}
        b = dict(a, as_of="2024-11-25")
        self.assertTrue(snapshots.changed(a, b))
        self.assertFalse(snapshots.changed(a, b, ignore_date=True))


if __name__ == "__main__":
    unittest.main()


class HistoryAllStepTest(unittest.TestCase):
    """Полный проход истории: страницы, ход прохода, чужой проход не продолжается."""

    def test_pages(self):
        """Две страницы по 2 закупки, затем «готово»; шаг прежнего прохода — stale."""
        import types
        from unittest import mock

        from tests.stubs import stubbed_import

        with stubbed_import("risk_monitoring.tasks") as t:
            store = {0: {"ai_analysis": {"run_id": "r1", "status": "running", "totals": {}}}}
            ids = [{"external_id": i} for i in (3, 5, 8)]

            class Repo:
                """Внутренняя БД: ход прохода и результаты закупок."""

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *a):
                    return None

                async def get_rm_results(self, env, kind, keys):
                    return {0: store[0]} if kind == t.HISTORY_RUN_KIND else {}

                async def save_rm_result(self, env, kind, eid, ai, pushed):
                    store[0] = {"ai_analysis": ai}

                async def list_rm_page(self, env, kind, after, limit):
                    return [r for r in ids if r["external_id"] > after][:limit]

            class Mgr:
                """HTTP-менеджер."""

                def __init__(self, **kw):
                    pass

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *a):
                    return None

            async def fake_history(mgr, repo, env, card_ids, until=None, include_series=False):
                return [{"card_id": i, "status": "done", "written": 2} for i in card_ids]

            import configs.settings as cfg

            with mock.patch.dict("sys.modules", {"configs.ai_repo": types.SimpleNamespace(AIRepo=Repo),
                                                 "configs.http_client_manager":
                                                     types.SimpleNamespace(HTTPClientManager=Mgr)}), \
                    mock.patch.object(t, "_history_ids", fake_history), \
                    mock.patch.object(cfg, "RM_HISTORY_ALL_PAGE", 2):
                first = asyncio.run(t._history_all_step("prod", "r1", 0, None))
                self.assertEqual((first["status"], first["after_id"]), ("running", 5))
                second = asyncio.run(t._history_all_step("prod", "r1", 5, None))
                self.assertEqual(second["after_id"], 8)
                done = asyncio.run(t._history_all_step("prod", "r1", 8, None))
                self.assertEqual(done["status"], "done")
                self.assertEqual(store[0]["ai_analysis"]["totals"]["snapshots_written"], 6)
                self.assertEqual(asyncio.run(t._history_all_step("prod", "old", 0, None))["status"], "stale")


class DailyHistoryTest(unittest.TestCase):
    """История после этапа закупок ежедневного прогона."""

    def test_scheduled(self):
        """Пересчитанные закупки — одной задачей; нет закупок или выключено — задачи нет."""
        import sys
        import types
        from unittest import mock

        from tests.stubs import stubbed_import

        with stubbed_import("risk_monitoring.daily") as d:
            run = d.DailyRun.__new__(d.DailyRun) if hasattr(d, "DailyRun") else None
            if run is None:
                cls = next(v for v in vars(d).values() if isinstance(v, type) and hasattr(v, "_schedule_history"))
                run = cls.__new__(cls)
            run.environment = "prod"
            task = mock.MagicMock()
            with mock.patch.dict(sys.modules, {"risk_monitoring.tasks":
                                               types.SimpleNamespace(rm_contracts_history_task=task)}), \
                    mock.patch.object(d.settings, "RM_HISTORY_AFTER_DAILY", True):
                run._schedule_history([5, 3, 5])
                run._schedule_history([])
            self.assertEqual(task.apply_async.call_count, 1)
            self.assertEqual(task.apply_async.call_args.kwargs["kwargs"], {"card_ids": [3, 5]})
            with mock.patch.dict(sys.modules, {"risk_monitoring.tasks":
                                               types.SimpleNamespace(rm_contracts_history_task=task)}), \
                    mock.patch.object(d.settings, "RM_HISTORY_AFTER_DAILY", False):
                run._schedule_history([1])
            self.assertEqual(task.apply_async.call_count, 1)


class MigrationsPlanTest(unittest.TestCase):
    """Состояние миграций для GET /admin/migrations."""

    def test_plan_rows(self):
        """Применённая, ожидающая и изменённая после применения."""
        import hashlib

        from scripts import apply_migrations as am

        files = am.list_migrations()
        first, second, last = files[0], files[1], files[-1]
        done = {first.name: hashlib.sha256(first.read_text(encoding="utf-8").encode()).hexdigest(),
                second.name: "другая сумма"}
        rows = {r["name"]: r["status"] for r in am.plan_rows(done)}
        self.assertEqual((rows[first.name], rows[second.name], rows[last.name]), ("applied", "changed", "pending"))


class RulesByStageTest(unittest.TestCase):
    """Значения правил портала на дату — по стадии показателя."""

    def test_values_on(self):
        """До XML контракта: pz — есть, zc / ic — убраны (сработавшие — в списке); после — все; без XML контракта
        у закупки вообще — все."""
        v = {"pz_p6": 1, "zc_p1": 1, "ic_p1": 0, "pz_p1": 0}
        on, dropped = as_of.values_on(v, {"notice", "contract"}, {"notice"})
        self.assertEqual((on, dropped), ({"pz_p6": 1, "pz_p1": 0}, ["zc_p1"]))
        self.assertEqual(as_of.values_on(v, {"notice", "contract"}, {"notice", "contract"})[0], v)
        self.assertEqual(as_of.values_on(v, {"notice"}, {"notice"})[0], v)

    def test_inputs_on_marks_rules(self):
        """Убранные сработавшие правила видны в removed_sections среза."""
        item = {"card": dict(CARD), "files": [], "xmls": [dict(x) for x in XMLS],
                "values": {"pz_p5": 1, "ic_p1": 1}}
        inp = as_of.inputs_on(item, date(2024, 11, 20))
        self.assertEqual(inp["values"], {"pz_p5": 1})
        self.assertIn("rules:ic_p1", inp["removed"])


class RulesChangedTest(unittest.TestCase):
    """Отбор закупок после пересчёта правил портала: по отпечатку значений и сверке с рисками правил."""

    def test_unmarked_and_consistency(self):
        """Отпечаток совпал — пропуск; сверка: сработавшие показатели против rule:<показатель> в результате."""
        from tests.stubs import stubbed_import

        with stubbed_import("risk_monitoring.tasks") as t:
            rows = [{"card_id": 1, "digest": "a"}, {"card_id": 2, "digest": "b"}, {"card_id": 3, "digest": "c"}]
            marks = {1: {"ai_analysis": {"digest": "a"}}, 3: {"ai_analysis": {"digest": "old"}}}
            self.assertEqual(t.rules_unmarked(rows, marks), [2, 3])
            values = json.dumps({"pz_p6": 1, "pz_p5": 0, "ic_p1": 1})
            self.assertEqual(t.rules_fired(values), {"pz_p6", "ic_p1"})
            # 2959: pz_p6 сработал после анализа — в результате его нет
            self.assertNotEqual(t.rules_fired(values), t.rules_in_result('["rule:ic_p1", "file:10"]', None))
            # ic_p1 снят аналитиком — тоже учтён
            self.assertEqual(t.rules_fired(values),
                             t.rules_in_result('["rule:pz_p6", "xml:5"]', '["rule:ic_p1"]'))
