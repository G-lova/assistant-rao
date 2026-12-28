"""Скачивание файлов ЕИС риск-мониторинга через API внешней системы по ID (21.12.2026).

Внешняя система закрывает прямые адреса хранилища ``/storage/<путь>``. Документы закупок и ZIP с исходными XML
отдаются по ID записи:

* ``GET /api/risk-monitoring/eis/files/{risk_monitoring_files.id}`` — документ закупки;
* ``GET /api/risk-monitoring/eis/archives/{risk_monitoring_eis_archives.id}`` — ZIP с XML (нужный XML ищется по
  ``entry_name`` внутри архива, как раньше).

Авторизация — ``Authorization: Bearer`` с тем же токеном площадки, что и для ``/api/risk-monitoring/ai-analysis``
(``SYSTEM_BEARER_KEY``). Токен добавляется только к запросам на эти пути и только на хосты внешней системы
(``SYSTEM_URL_*``), в адреса и журналы не попадает.

Переход включается по окружениям: ``settings.RM_EIS_FILES_API_ENVS`` (``"stage"``, ``"prod"`` …) — после выкладки API
на площадку. Пока окружение не включено, адреса остаются ``/storage/<путь>``. Адрес API строится на том же хосте,
что и прежний адрес хранилища: ID записи действителен только на своей площадке.
"""
import os
from typing import Any, Dict, Optional
from urllib.parse import urlparse

from configs import settings

API_PREFIX = "/api/risk-monitoring/eis/"
KINDS = ("files", "archives")


def _env_hosts(envs: Any) -> Dict[str, str]:
    """Хосты внешней системы по окружениям: ``host → env`` (из ``SYSTEM_URL_*`` в .env)."""
    names = {"dev": "SYSTEM_URL_DEV", "stage": "SYSTEM_URL_STAGE", "prod": "SYSTEM_URL_PROD",
             "neuro": "SYSTEM_URL_NEURO"}
    out: Dict[str, str] = {}
    for env in envs:
        base = os.getenv(names.get(str(env).lower(), ""), "") or ""
        host = urlparse(base).netloc
        if host:
            out[host.lower()] = str(env).lower()
    return out


def enabled_hosts() -> Dict[str, str]:
    """Хосты, для которых включено скачивание через API (``settings.RM_EIS_FILES_API_ENVS``)."""
    return _env_hosts(getattr(settings, "RM_EIS_FILES_API_ENVS", ()) or ())


def portal_hosts() -> Dict[str, str]:
    """Все хосты внешней системы — только им можно отдавать Bearer-токен."""
    return _env_hosts(("dev", "stage", "prod", "neuro"))


def api_url(url: Optional[str], kind: str, obj_id: Any) -> Optional[str]:
    """Адрес хранилища ``…/storage/<путь>`` → ``…/api/risk-monitoring/eis/<kind>/<id>`` на том же хосте.

    Меняются только адреса ``/storage/`` хостов из :func:`enabled_hosts` и только при положительном целом ID; прочие
    (ЕИС ``source_url``, выключенное окружение, нет ID) возвращаются как есть.

    Args:
        url: Прежний адрес (``storage_path + path``).
        kind: ``files`` (``risk_monitoring_files.id``) или ``archives`` (``risk_monitoring_eis_archives.id``).
        obj_id: ID записи той же площадки.

    Returns:
        Optional[str]: Адрес для скачивания.
    """
    if not url or kind not in KINDS:
        return url
    try:
        oid = int(obj_id)
    except (TypeError, ValueError):
        return url
    if oid <= 0:
        return url
    parts = urlparse(url)
    if not parts.path.startswith("/storage/") or parts.netloc.lower() not in enabled_hosts():
        return url
    return f"{parts.scheme}://{parts.netloc}{API_PREFIX}{kind}/{oid}"


def is_api_url(url: Optional[str]) -> bool:
    """Адрес API файлов ЕИС на хосте внешней системы."""
    parts = urlparse(url or "")
    return parts.scheme == "https" and parts.path.startswith(API_PREFIX) and parts.netloc.lower() in portal_hosts()


def auth_headers(url: Optional[str]) -> Dict[str, str]:
    """Заголовок ``Authorization: Bearer`` для адреса API файлов ЕИС; для прочих адресов — пусто.

    Только HTTPS и только хосты внешней системы: токен позволяет и записывать результаты анализа.
    """
    if not is_api_url(url):
        return {}
    token = os.getenv("SYSTEM_BEARER_KEY")
    return {"Authorization": f"Bearer {token}"} if token else {}


_API_LIMITERS: Dict[Any, Any] = {}


def api_rate_limiter():
    """Лимит частоты запросов к API файлов ЕИС (``RM_EIS_FILES_API_RPS``, по умолчанию 5/с) — свой на цикл событий.

    У API лимит 600 запросов в минуту на IP (общий для всех процессов worker), поэтому на процесс — с запасом.
    Отдельный на цикл: Celery запускает новый цикл на задачу, а замок лимитера привязан к циклу.
    """
    import asyncio

    from configs.rate_limiter import TokenBucket

    loop = asyncio.get_running_loop()
    lim = _API_LIMITERS.get(loop)
    if lim is None:
        _API_LIMITERS.clear()  # циклы прошлых задач закрыты — их лимитеры не нужны
        lim = _API_LIMITERS[loop] = TokenBucket(rate=float(getattr(settings, "RM_EIS_FILES_API_RPS", 5.0)))
    return lim


def with_file_url(row: Dict[str, Any], key: str = "url", id_key: str = "id") -> Dict[str, Any]:
    """Подменяет в строке файла адрес хранилища на адрес API (на месте; строка возвращается для цепочек)."""
    if row.get("path") or str(row.get(key) or "").find("/storage/") >= 0:
        row[key] = api_url(row.get(key), "files", row.get(id_key))
    return row


def archive_url(row: Dict[str, Any]) -> Optional[str]:
    """Адрес архива для строки XML (``archive_url`` + ``eis_archive_id``)."""
    return api_url(row.get("archive_url"), "archives", row.get("eis_archive_id"))
