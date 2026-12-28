"""API файлов ЕИС внешней системы по ID вместо /storage/<путь> (21.12.2026, risk_monitoring.eis_files_api).

На unittest без pytest: CI прода запускает ``python -m unittest discover``, pytest в образе нет.
"""
import asyncio
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from configs import settings
from risk_monitoring import eis_files_api as api

STAGE = "https://stage.example.test"
PROD = "https://prod.example.test"
ENV = {"SYSTEM_URL_STAGE": STAGE, "SYSTEM_URL_PROD": PROD, "SYSTEM_BEARER_KEY": "t0k"}


class EisFilesApiTest(unittest.TestCase):
    """Хосты площадок и токен — тестовые; API включено только на стейдже."""

    def setUp(self):
        patches = [mock.patch.dict(os.environ, ENV),
                   mock.patch.object(settings, "RM_EIS_FILES_API_ENVS", ("stage",), create=True)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_api_url_only_for_enabled_storage_hosts(self):
        self.assertEqual(api.api_url(f"{STAGE}/storage/eis-answers/a/b.pdf", "files", 15),
                         f"{STAGE}/api/risk-monitoring/eis/files/15")
        self.assertEqual(api.api_url(f"{STAGE}/storage/eis-answers/x.zip", "archives", "7"),
                         f"{STAGE}/api/risk-monitoring/eis/archives/7")
        # прод не включён, ЕИС и ссылки без ID — без изменений
        self.assertEqual(api.api_url(f"{PROD}/storage/eis-answers/a.pdf", "files", 15),
                         f"{PROD}/storage/eis-answers/a.pdf")
        self.assertEqual(api.api_url("https://zakupki.gov.ru/44fz/filestore/x", "files", 15),
                         "https://zakupki.gov.ru/44fz/filestore/x")
        for bad in (None, 0, -3, "abc"):
            self.assertEqual(api.api_url(f"{STAGE}/storage/a.pdf", "files", bad), f"{STAGE}/storage/a.pdf")

    def test_auth_headers_only_https_portal_api(self):
        self.assertEqual(api.auth_headers(f"{STAGE}/api/risk-monitoring/eis/files/1"),
                         {"Authorization": "Bearer t0k"})
        self.assertEqual(api.auth_headers(f"{PROD}/api/risk-monitoring/eis/archives/1"),
                         {"Authorization": "Bearer t0k"})
        self.assertEqual(api.auth_headers(f"{STAGE}/storage/eis-answers/a.pdf"), {})
        self.assertEqual(api.auth_headers("https://evil.test/api/risk-monitoring/eis/files/1"), {})
        self.assertEqual(api.auth_headers("http://stage.example.test/api/risk-monitoring/eis/files/1"), {})

    def test_with_file_url(self):
        row = {"id": 3, "path": "eis-answers/a.pdf", "url": f"{STAGE}/storage/eis-answers/a.pdf"}
        self.assertEqual(api.with_file_url(row)["url"], f"{STAGE}/api/risk-monitoring/eis/files/3")
        eis = {"id": 4, "path": None, "url": "https://zakupki.gov.ru/x"}
        self.assertEqual(api.with_file_url(eis)["url"], "https://zakupki.gov.ru/x")

    def test_archive_cache_downloads_by_id(self):
        from risk_monitoring.xml_event_analyzer import ArchiveCache

        with tempfile.TemporaryDirectory() as tmp:
            zp = Path(tmp) / "a.zip"
            with zipfile.ZipFile(zp, "w") as z:
                z.writestr("dir/n.xml", b"<x/>")
            parser = mock.Mock()
            parser._download_http_file = mock.AsyncMock(return_value={"status": "success", "file_path": str(zp)})
            cache = ArchiveCache(parser)
            data = asyncio.run(cache.read(f"{STAGE}/storage/eis-answers/arc.zip", "n.xml", 42))
            self.assertEqual(data, b"<x/>")
            kw = parser._download_http_file.await_args.kwargs
            self.assertEqual(kw["url"], f"{STAGE}/api/risk-monitoring/eis/archives/42")
            self.assertEqual(kw["original_filename"], "archive-42.zip")
            # без ID — прежний адрес
            asyncio.run(cache.read(f"{STAGE}/storage/eis-answers/arc.zip", "n.xml"))
            self.assertEqual(parser._download_http_file.await_args.kwargs["url"],
                             f"{STAGE}/storage/eis-answers/arc.zip")

    def test_xml_queries_return_archive_id(self):
        root = Path(__file__).resolve().parents[1] / "queries" / "rm"
        for name in ("xml_meta.sql", "xml_previous.sql", "xml_by_owner.sql", "daily_xml.sql",
                     "checks_for_reparse.sql", "executions_for_reparse.sql"):
            head = (root / name).read_text(encoding="utf-8").split("FROM", 1)[0]
            self.assertIn("eis_archive_id", head, name)


if __name__ == "__main__":
    unittest.main()


class ApiRateLimiterTest(unittest.TestCase):
    def test_limiter_per_loop(self):
        async def get():
            return api.api_rate_limiter()

        a, b = asyncio.run(get()), asyncio.run(get())
        self.assertIsNot(a, b)          # новый цикл — новый лимитер
        self.assertEqual(a.rate, float(getattr(settings, "RM_EIS_FILES_API_RPS", 5.0)))
