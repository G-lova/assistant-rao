"""Дозагрузка за уже обработанную дату (01.12.2026): ``refresh`` запускает прогон при готовой сводке без режима
отладки; без него — ``already_done``."""
import asyncio
import types
import unittest
from contextlib import asynccontextmanager
from unittest import mock

from configs import settings


class RefreshTest(unittest.TestCase):
    """_daily_run с готовой сводкой за дату."""

    def _run(self, refresh):
        """Сводка за 2026-11-30 готова; возвращает итог и выполненные прогоны."""
        from tests.stubs import stubbed_import

        runs = []

        class Repo:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return None

            async def get_rm_results(self, env, kind, ids):
                from risk_monitoring import daily as dm

                return {ids[0]: {"ai_analysis": {"pipeline": {"status": "completed",
                                                              "schema_version": dm.SCHEMA_VERSION}}}}

            async def list_rm_unfinished(self, env, kind, hours):
                return []

            @asynccontextmanager
            async def advisory_lock(self, name):
                yield True

        class Mgr:
            def __init__(self, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return None

        class Run:
            def __init__(self, *a, **kw):
                pass

            async def run(self, d):
                runs.append(d)
                return {"pipeline": {"status": "completed"}}

        mods = {"configs.ai_repo": types.SimpleNamespace(AIRepo=Repo),
                "configs.http_client_manager": types.SimpleNamespace(HTTPClientManager=Mgr)}
        with stubbed_import("risk_monitoring.tasks") as t:
            from risk_monitoring import daily as dm

            with mock.patch.dict("sys.modules", mods), mock.patch.object(dm, "DailyRun", Run), \
                    mock.patch.object(settings, "DAILY_ONE_DATE_AT_A_TIME", False):
                out = asyncio.run(t._daily_run("prod", "2026-11-30", False, True, True, None, refresh))
        return out, runs

    def test_without_refresh(self):
        """Готовая сводка — already_done, прогона нет."""
        out, runs = self._run(False)
        self.assertEqual((out["status"], runs), ("already_done", []))

    def test_refresh(self):
        """refresh — прогон за ту же дату."""
        out, runs = self._run(True)
        self.assertEqual((out["status"], runs), ("done", ["2026-11-30"]))
