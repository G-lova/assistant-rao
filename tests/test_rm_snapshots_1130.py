"""Срезы оценки на дату (этап 1 «анализа на дату», 30.11.2026): дата состояния, источник, запись только изменений,
устойчивость к отсутствию таблицы — сохранение результата не ломается."""
import asyncio
import datetime
import unittest
from unittest import mock

from risk_monitoring import snapshots as sn
from tests.stubs import stubbed_import


def contract_ai(score=61.2, zone="yellow", codes=("DOC-009", "PROC-002"), events=("2026-08-03T10:00:00",
                "2026-07-20T00:00:00"), **pipe):
    """ai_analysis закупки в нужном для среза объёме."""
    return {"profile": {"score": score, "zone": zone}, "passport": {"stage": "execution"},
            "risks": [{"rule_id": c} for c in codes], "composite_risks": [{"rule_id": "CR-001"}],
            "events": [{"event_at": e} for e in events], "analyzed_at": "2026-11-30T12:00:00",
            "pipeline": {"status": "completed", "input_hash": "h1", "schema_version": "rm-contract-3",
                         "catalog_version": "rm-catalog-3", **pipe}}


class ContractSnapshotTest(unittest.TestCase):
    """Срез закупки."""

    def test_as_of_last_event(self):
        """Дата состояния — самое позднее событие ЕИС (лента от новых), а не время анализа."""
        s = sn.contract_snapshot(contract_ai())
        self.assertEqual((s["as_of"], s["source"], s["score"], s["zone"], s["stage"]),
                         ("2026-08-03", "analysis", 61.2, "yellow", "execution"))
        self.assertEqual(s["risk_codes"], ["CR-001", "DOC-009", "PROC-002"])
        self.assertEqual(s["method"], {"schema_version": "rm-contract-3", "catalog_version": "rm-catalog-3"})

    def test_no_events_and_incomplete(self):
        """Без событий — дата анализа; незавершённый результат или без балла — среза нет."""
        self.assertEqual(sn.contract_snapshot(contract_ai(events=()))["as_of"], "2026-11-30")
        self.assertIsNone(sn.contract_snapshot({**contract_ai(), "pipeline": {"status": "failed"}}))
        self.assertIsNone(sn.contract_snapshot(contract_ai(score=None)))
        self.assertIsNone(sn.contract_snapshot("мусор"))

    def test_recalc_sources(self):
        """Пересчёт затухания и решений аналитиков — дата пересчёта; учитывается самая поздняя отметка."""
        decay = sn.contract_snapshot(contract_ai(decay_recalc_at="2026-12-07T04:00:00+00:00"))
        self.assertEqual((decay["source"], decay["as_of"]), ("decay", "2026-12-07"))
        both = contract_ai(decay_recalc_at="2026-12-07T04:00:00", decisions_recalc_at="2026-12-08T09:30:00")
        self.assertEqual(sn.source_of(both), "decisions")
        # отметка старше анализа (анализ после пересчёта) — источник «анализ»
        old = contract_ai(decay_recalc_at="2026-11-01T04:00:00")
        self.assertEqual(sn.contract_snapshot(old)["source"], "analysis")


class OrganisationSnapshotTest(unittest.TestCase):
    """Срез организации."""

    def test_sections(self):
        """Псвод, балл и зона заказчика, балл поставщика; дата — дата расчёта."""
        ai = {"customer": {"quality_index": 89.4, "score": 10.6, "zone": "green"},
              "supplier": {"score": 22.0, "zone": "green"}, "period": {"since": "2023-11-30", "months": 36},
              "pipeline": {"status": "completed", "analyzed_at": "2026-11-29T15:00:00"}}
        s = sn.organisation_snapshot(ai)
        self.assertEqual((s["as_of"], s["score"], s["zone"], s["customer"]["quality_index"], s["supplier"]["score"]),
                         ("2026-11-29", 10.6, "green", 89.4, 22.0))
        self.assertIsNone(sn.organisation_snapshot({"pipeline": {"status": "completed"}, "customer": {}}))


class ChangedTest(unittest.TestCase):
    """Новый срез — только при заметном изменении."""

    def test_rules(self):
        """Сдвиг балла меньше порога — нет; порог, зона, коды, дата состояния, метод — да."""
        a = sn.contract_snapshot(contract_ai())
        self.assertTrue(sn.changed(None, a))
        self.assertFalse(sn.changed(a, sn.contract_snapshot(contract_ai(score=61.9))))
        self.assertTrue(sn.changed(a, sn.contract_snapshot(contract_ai(score=62.2))))
        self.assertTrue(sn.changed(a, sn.contract_snapshot(contract_ai(zone="red"))))
        self.assertTrue(sn.changed(a, sn.contract_snapshot(contract_ai(codes=("DOC-009",)))))
        self.assertTrue(sn.changed(a, sn.contract_snapshot(contract_ai(events=("2026-09-01",)))))
        self.assertTrue(sn.changed(a, sn.contract_snapshot(contract_ai(catalog_version="rm-catalog-4"))))

    def test_to_write(self):
        """Пачка: без изменений — пропуск, прочие виды — без срезов."""
        a = sn.contract_snapshot(contract_ai())
        rows = sn.to_write("contract", [(1, contract_ai()), (2, contract_ai(score=40.0, zone="yellow"))], {1: a})
        self.assertEqual([eid for eid, _ in rows], [2])
        self.assertEqual(sn.to_write("file", [(1, contract_ai())], {}), [])


class FakePool:
    """Пул asyncpg в памяти: таблица срезов есть или нет."""

    def __init__(self, table=True):
        self.table = table
        self.rows = []
        self.executed = []

    def _check(self):
        """Ошибка «нет таблицы», как у asyncpg."""
        if not self.table:
            err = type("UndefinedTableError", (Exception,), {"sqlstate": "42P01"})
            raise err('relation "rm_snapshots" does not exist')

    async def fetch(self, sql, *args):
        """Последние срезы: последняя запись по объекту."""
        self._check()
        last = {}
        for r in self.rows:
            last[r[2]] = r
        return [{"external_id": k, "data": __import__("json").loads(v[7])} for k, v in last.items() if k in args[2]]

    async def executemany(self, sql, args):
        """Вставка срезов."""
        self._check()
        self.rows.extend(args)

    async def execute(self, sql, *args):
        """Создание таблицы текстом миграции 017."""
        self.executed.append(sql)
        if "CREATE TABLE IF NOT EXISTS rm_snapshots" in sql:
            self.table = True


def repo_with(pool, ai_repo):
    """AIRepo без подключения к БД, с чистыми флагами срезов."""
    repo = ai_repo.AIRepo.__new__(ai_repo.AIRepo)
    repo.pool = pool
    ai_repo.AIRepo._snapshots_off = False
    ai_repo.AIRepo._snapshots_create_tried = False
    return repo


class RepoTest(unittest.TestCase):
    """Запись срезов в AIRepo."""

    def setUp(self):
        """configs.ai_repo с заглушкой asyncpg (в песочнице драйвера нет)."""
        ctx = stubbed_import("configs.ai_repo")
        self.ai_repo = ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)

    def test_write_and_skip_unchanged(self):
        """Первый срез пишется, повтор того же — нет, вид file — никогда; дата уходит объектом date."""
        pool = FakePool()
        repo = repo_with(pool, self.ai_repo)
        self.assertEqual(asyncio.run(repo.save_rm_snapshots("prod", "contract", [(18699, contract_ai())])), 1)
        self.assertEqual(asyncio.run(repo.save_rm_snapshots("prod", "contract", [(18699, contract_ai())])), 0)
        self.assertEqual(asyncio.run(repo.save_rm_snapshots("prod", "file", [(1, contract_ai())])), 0)
        self.assertEqual(pool.rows[0][3], datetime.date(2026, 8, 3))
        self.assertEqual(asyncio.run(repo.save_rm_snapshots("prod", "contract", [(5, contract_ai())], "seed")), 1)
        self.assertIn('"source": "seed"', pool.rows[-1][7])

    def test_missing_table_created_once(self):
        """Нет таблицы — создаётся текстом миграции 017, срез записывается."""
        pool = FakePool(table=False)
        repo = repo_with(pool, self.ai_repo)
        self.assertEqual(asyncio.run(repo.save_rm_snapshots("prod", "contract", [(1, contract_ai())])), 1)
        self.assertTrue(any("rm_snapshots" in q for q in pool.executed))

    def test_cannot_create_disables(self):
        """Таблицу создать нельзя — срезы выключаются, ошибок наружу нет, повторной попытки нет."""
        ai_repo = self.ai_repo
        pool = FakePool(table=False)

        async def denied(sql, *args):
            """Нет прав на CREATE."""
            raise PermissionError("permission denied for schema public")

        pool.execute = denied
        pool.fetchval = mock.AsyncMock(return_value=False)
        repo = repo_with(pool, self.ai_repo)
        self.assertEqual(asyncio.run(repo.save_rm_snapshots("prod", "contract", [(1, contract_ai())])), 0)
        self.assertTrue(ai_repo.AIRepo._snapshots_off)
        self.assertEqual(asyncio.run(repo.save_rm_snapshots("prod", "contract", [(2, contract_ai())])), 0)
        ai_repo.AIRepo._snapshots_off = False

    def test_result_saved_even_if_snapshot_fails(self):
        """Сбой срезов не мешает сохранению результата закупки."""
        pool = FakePool()
        pool.execute_calls = []

        async def execute(sql, *args):
            """Сохранение результата."""
            pool.execute_calls.append(sql)

        async def broken(sql, *args):
            """Соединение оборвалось на срезах."""
            raise ConnectionError("lost")

        pool.execute = execute
        pool.fetch = broken
        repo = repo_with(pool, self.ai_repo)
        asyncio.run(repo.save_rm_result("prod", "contract", 1, contract_ai(), True))
        self.assertTrue(any("ai_rm_results" in q for q in pool.execute_calls))


if __name__ == "__main__":
    unittest.main()
