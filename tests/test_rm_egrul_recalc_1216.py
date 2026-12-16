"""``egrul_check``: пересчёт зависимых организаций после новых выписок и сохранность хорошей выписки при ошибке
(16.12.2026). Внешние API и БД — заглушки; данные обезличены."""
import asyncio
import sys
import types
import unittest
from unittest import mock

from tests.stubs import stubbed_import


class _Mgr:
    """HTTPClientManager / AIRepo как асинхронный контекст."""

    def __init__(self, obj=None):
        self.obj = obj

    async def __aenter__(self):
        return self.obj if self.obj is not None else self

    async def __aexit__(self, *a):
        return False


class _Repo:
    """Внутренняя БД: профили организаций, rm_egrul, журнал прогона."""

    def __init__(self, stored):
        self.stored = stored
        self.saved = []
        self.orgs = [
            {"external_id": 10, "ai_analysis": {"organisation": {"inn": "7700000001"}}},
            {"external_id": 20, "ai_analysis": {"organisation": {"inn": "7700000099"},
                                                "customer": {"collusion": {"rotation": [
                                                    {"winners": [{"inn": "7700000001"}, {"inn": "7700000002"}]}]}}}},
            {"external_id": 30, "ai_analysis": {"organisation": {"inn": "7700000050"}}},
        ]

    async def list_rm_page(self, env, kind, after, limit):
        return [r for r in self.orgs if r["external_id"] > after][:limit]

    async def egrul_rows(self, env, inns):
        return dict(self.stored)

    async def save_egrul(self, env, inn, extract_id, sha, name, prof, error):
        self.saved.append((inn, extract_id, error))

    async def save_rm_result(self, *a, **k):
        return None


class EgrulCheckTest(unittest.TestCase):
    def _run(self, repo, client, inns, error=None):
        with stubbed_import("risk_monitoring.tasks") as t:
            from risk_monitoring import egrul

            if error:   # исключение — из того же модуля egrul, что видит tasks (импорт с заглушками — свой)
                client.request_extract = mock.AsyncMock(side_effect=egrul.EgrulError(*error[0], **error[1]))

            t.rm_analyze_orgs_task = mock.MagicMock()
            # модули с внешними зависимостями (aiohttp, asyncpg) — заглушками в sys.modules
            fakes = {"configs.http_client_manager": types.SimpleNamespace(HTTPClientManager=lambda **k: _Mgr()),
                     "configs.ai_repo": types.SimpleNamespace(AIRepo=lambda: _Mgr(repo)),
                     "risk_monitoring.risk_monitoring_api": types.SimpleNamespace(
                         RiskMonitoringAPI=lambda *a: object())}
            with mock.patch.dict(sys.modules, fakes), \
                    mock.patch.object(egrul, "EgrulClient", lambda *a, **k: client), \
                    mock.patch.object(t, "_egrul_existing", mock.AsyncMock(return_value={})), \
                    mock.patch("configs.settings.EGRUL_ENVS", ("stage",)), \
                    mock.patch("configs.settings.EGRUL_PAUSE_SEC", 0):
                out = asyncio.run(t.egrul_check("stage", inns))
            return out, t.rm_analyze_orgs_task.apply_async.call_args_list

    def test_recalc_dependents(self):
        """Новая выписка 7700000001 → пересчёт самой организации (10) и заказчика ротации (20), но не 30."""
        client = mock.MagicMock()
        client.request_extract = mock.AsyncMock(return_value={"id": 5, "name": "ООО ТЕСТ", "source_data": {},
                                                              "document": {"sha256": "x"}})
        client.download_pdf = mock.AsyncMock(side_effect=RuntimeError("нет PDF"))
        client.push_analysis = mock.AsyncMock()
        repo = _Repo({})
        out, calls = self._run(repo, client, ["7700000001"])
        self.assertEqual((out["updated"], out["orgs_queued"]), (1, 2))
        self.assertEqual(calls[0].kwargs["args"][0], [10, 20])
        self.assertTrue(calls[0].kwargs["kwargs"]["use_llm"])   # резюме — моделью, не шаблоном

    def test_error_keeps_good_extract(self):
        """CAPTCHA при обновлении не затирает выписку, полученную раньше; пересчёта нет — нового разбора нет."""
        client = mock.MagicMock()
        repo = _Repo({"7700000001": {"extract_id": 3, "requested_at": "2025-01-01T00:00:00+00:00",
                                     "profile": {"parsed": True}}})
        out, calls = self._run(repo, client, ["7700000001"],
                               error=(("HTTP 503: CAPTCHA",), {"status": 503, "stop": True}))
        self.assertEqual(repo.saved, [])
        self.assertEqual((out["updated"], out["orgs_queued"]), (0, 0))
        self.assertTrue(out["stopped"])
        self.assertEqual(calls, [])



class DailyRefreshTest(unittest.TestCase):
    """Ночная дозагрузка за вчера (16.12.2026)."""

    def test_date_moscow(self):
        from datetime import datetime, timezone

        with stubbed_import("risk_monitoring.tasks") as t:
            # 23:47 UTC 16.12 = 02:47 МСК 17.12 → вчера по Москве — 16.12 (по UTC было бы 15.12)
            self.assertEqual(t.refresh_date(datetime(2026, 12, 16, 23, 47, tzinfo=timezone.utc)), "2026-12-16")
            self.assertEqual(t.refresh_date(datetime(2026, 12, 16, 23, 47, tzinfo=timezone.utc), 2), "2026-12-15")

    def test_settings_and_beat(self):
        from pathlib import Path
        from configs import settings

        self.assertTrue(settings.DAILY_REFRESH_ENABLED)
        self.assertTrue(2 <= settings.DAILY_REFRESH_HOUR < 5)   # после пересчёта правил порталом, до 05:40
        src = (Path(__file__).resolve().parents[1] / "celery_app.py").read_text(encoding="utf-8")
        self.assertIn("'rm-daily-refresh'", src)
        self.assertIn("'rm-egrul-nightly'", src)


if __name__ == "__main__":
    unittest.main()
