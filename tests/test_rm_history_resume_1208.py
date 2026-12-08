"""Полный проход истории оценки: оборвавшийся проход продолжается с последней страницы (08.12.2026)."""
import asyncio
import types
import unittest
from datetime import datetime
from unittest import mock

from tests.stubs import stubbed_import


class StalledTest(unittest.TestCase):
    """Признак обрыва и продолжение прохода."""

    NOW = datetime(2026, 12, 8, 15, 0)

    def setUp(self):
        """``risk_monitoring.tasks`` с заглушками celery и внешних зависимостей."""
        global t
        self._cm = stubbed_import("risk_monitoring.tasks")
        t = self._cm.__enter__()

    def tearDown(self):
        self._cm.__exit__(None, None, None)

    def test_stalled(self):
        """Ход не обновлялся дольше порога — оборвался; свежий — нет; без отметок — оборвался."""
        self.assertTrue(t._history_run_stalled({"updated_at": "2026-12-08T10:22:00"}, self.NOW))
        self.assertFalse(t._history_run_stalled({"updated_at": "2026-12-08T13:00:00"}, self.NOW))
        self.assertTrue(t._history_run_stalled({}, self.NOW))
        self.assertTrue(t._history_run_stalled({"started_at": "2026-12-08T09:52:00+03:00"},
                                               datetime(2026, 12, 8, 15, 0)))

    def _start(self, state, restart=False):
        """Запуск через ``start_history_all`` с поддельной БД; возвращает ответ и поставленные шаги."""
        store = {0: {"ai_analysis": state}}
        queued = []

        class Repo:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return None

            async def get_rm_results(self, env, kind, keys):
                return {0: store[0]}

            async def save_rm_result(self, env, kind, eid, ai, pushed):
                store[0] = {"ai_analysis": ai}

        task = types.SimpleNamespace(apply_async=lambda args, queue: queued.append(args))
        with mock.patch.dict("sys.modules", {"configs.ai_repo": types.SimpleNamespace(AIRepo=Repo)}), \
                mock.patch.object(t, "rm_history_all_task", task), \
                mock.patch.object(t, "_now_iso", lambda: "2026-12-08T15:00:00"):
            out = asyncio.run(t.start_history_all("stage", None, restart))
        return out, queued

    def test_resume(self):
        """Оборвавшийся проход без restart — тот же run_id с after_id; живой — не трогается."""
        out, queued = self._start({"run_id": "r1", "status": "running", "after_id": 1200,
                                   "updated_at": "2026-12-08T10:22:00"})
        self.assertTrue(out["resumed"])
        self.assertEqual(queued, [["stage", "r1", 1200, None]])
        out, queued = self._start({"run_id": "r1", "status": "running", "after_id": 1200,
                                   "updated_at": "2026-12-08T14:30:00"})
        self.assertFalse(out["started"])
        self.assertEqual(queued, [])

    def test_summary_push(self):
        """Итог считает отправку ряда в журнал: отправлен, сбой (с примером причины), выключена."""
        out = t._history_summary([
            {"card_id": 1, "status": "done", "written": 3, "pushed": {"deleted": 1, "inserted": 3, "batches": 1}},
            {"card_id": 2, "status": "done", "written": 2, "pushed": {"error": "HTTPStatusError: 429"}},
            {"card_id": 3, "status": "done", "written": 1, "pushed": None},
            {"card_id": 4, "status": "no_events"}])
        self.assertEqual((out["pushed"], out["push_errors"], out["push_off"]), (1, 1, 1))
        self.assertEqual(out["push_error_sample"], "2: HTTPStatusError: 429")


if __name__ == "__main__":
    unittest.main()
