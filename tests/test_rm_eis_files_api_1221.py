"""API файлов ЕИС внешней системы по ID вместо /storage/<путь> (21.12.2026, risk_monitoring.eis_files_api)."""
import asyncio
from unittest import mock

import pytest

from configs import settings
from risk_monitoring import eis_files_api as api

STAGE = "https://stage.example.test"
PROD = "https://prod.example.test"


@pytest.fixture(autouse=True)
def env(monkeypatch):
    """Хосты площадок и токен — тестовые; API включено только на стейдже."""
    monkeypatch.setenv("SYSTEM_URL_STAGE", STAGE)
    monkeypatch.setenv("SYSTEM_URL_PROD", PROD)
    monkeypatch.setenv("SYSTEM_BEARER_KEY", "t0k")
    monkeypatch.setattr(settings, "RM_EIS_FILES_API_ENVS", ("stage",), raising=False)


def test_api_url_only_for_enabled_storage_hosts():
    assert api.api_url(f"{STAGE}/storage/eis-answers/a/b.pdf", "files", 15) == \
        f"{STAGE}/api/risk-monitoring/eis/files/15"
    assert api.api_url(f"{STAGE}/storage/eis-answers/x.zip", "archives", "7") == \
        f"{STAGE}/api/risk-monitoring/eis/archives/7"
    # прод не включён, ЕИС и ссылки без ID — без изменений
    assert api.api_url(f"{PROD}/storage/eis-answers/a.pdf", "files", 15) == f"{PROD}/storage/eis-answers/a.pdf"
    assert api.api_url("https://zakupki.gov.ru/44fz/filestore/x", "files", 15) == "https://zakupki.gov.ru/44fz/filestore/x"
    for bad in (None, 0, -3, "abc"):
        assert api.api_url(f"{STAGE}/storage/a.pdf", "files", bad) == f"{STAGE}/storage/a.pdf"


def test_auth_headers_only_https_portal_api():
    assert api.auth_headers(f"{STAGE}/api/risk-monitoring/eis/files/1") == {"Authorization": "Bearer t0k"}
    assert api.auth_headers(f"{PROD}/api/risk-monitoring/eis/archives/1") == {"Authorization": "Bearer t0k"}
    assert api.auth_headers(f"{STAGE}/storage/eis-answers/a.pdf") == {}
    assert api.auth_headers("https://evil.test/api/risk-monitoring/eis/files/1") == {}
    assert api.auth_headers("http://stage.example.test/api/risk-monitoring/eis/files/1") == {}


def test_with_file_url():
    row = {"id": 3, "path": "eis-answers/a.pdf", "url": f"{STAGE}/storage/eis-answers/a.pdf"}
    assert api.with_file_url(row)["url"] == f"{STAGE}/api/risk-monitoring/eis/files/3"
    eis = {"id": 4, "path": None, "url": "https://zakupki.gov.ru/x"}
    assert api.with_file_url(eis)["url"] == "https://zakupki.gov.ru/x"


def test_archive_cache_downloads_by_id(tmp_path):
    import zipfile

    from risk_monitoring.xml_event_analyzer import ArchiveCache

    zp = tmp_path / "a.zip"
    with zipfile.ZipFile(zp, "w") as z:
        z.writestr("dir/n.xml", b"<x/>")
    parser = mock.Mock()
    parser._download_http_file = mock.AsyncMock(return_value={"status": "success", "file_path": str(zp)})
    cache = ArchiveCache(parser)
    data = asyncio.run(cache.read(f"{STAGE}/storage/eis-answers/arc.zip", "n.xml", 42))
    assert data == b"<x/>"
    kw = parser._download_http_file.await_args.kwargs
    assert kw["url"] == f"{STAGE}/api/risk-monitoring/eis/archives/42"
    assert kw["original_filename"] == "archive-42.zip"
    # без ID — прежний адрес
    asyncio.run(cache.read(f"{STAGE}/storage/eis-answers/arc.zip", "n.xml"))
    assert parser._download_http_file.await_args.kwargs["url"] == f"{STAGE}/storage/eis-answers/arc.zip"


def test_xml_queries_return_archive_id():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "queries" / "rm"
    for name in ("xml_meta.sql", "xml_previous.sql", "xml_by_owner.sql", "daily_xml.sql",
                 "checks_for_reparse.sql", "executions_for_reparse.sql"):
        assert "eis_archive_id" in (root / name).read_text(encoding="utf-8").split("FROM", 1)[0], name
