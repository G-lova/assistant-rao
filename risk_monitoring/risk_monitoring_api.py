"""Клиент API анализа ИИ внешней системы риск-мониторинга (чтение и запись ``ai_analysis``)."""
import asyncio
import json
from typing import Any, Dict, List, Optional

import aiohttp

from configs.config import Config
from configs.http_client_manager import HTTPClientManager
from configs.logger import get_logger
from configs.rate_limiter import TokenBucket
from configs.retry_utils import RetryConfig, async_retry

logger = get_logger(__name__)

ALLOWED_TABLES = {
    "risk_monitoring_contracts",
    "risk_monitoring_eis_xml_sources",
    "risk_monitoring_files",
    # ТЗ 09.10.2026, п. 3: профиль организации (секции customer / supplier) и сводка ежедневного прогона
    "risk_monitoring_organisations",
    "risk_monitoring_daily_runs",
    # выписки ЕГРЮЛ (API внешней системы, 10.12.2026): разбор выписки сервисом
    "egrul_extracts",
}


LIMITER_WAIT = 120   # наибольшее ожидание своей очереди к API, с
# 422 на ссылку на предыдущую версию документа (pipeline.previous_scope_id)
import re as _re

PREVIOUS_REJECTED_RE = _re.compile(r"предыдущ\w*\s+верси|previous_scope", _re.IGNORECASE)


class RiskAPIError(Exception):
    """Ошибка, повторять которую бессмысленно (401, 404, 422 ...)."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


PUSH_MAX_BYTES_DEFAULT = 7_500_000
"""Предел тела PATCH ai_analysis, байт, если нет ``settings.RM_PUSH_MAX_BYTES`` (у API ``post_max_size=8M``)."""


def push_max_bytes() -> int:
    """Предел тела PATCH ai_analysis в байтах (``configs.settings.RM_PUSH_MAX_BYTES``)."""
    try:
        from configs import settings
    except Exception:  # noqa: BLE001 — модуль используется и без настроек
        return PUSH_MAX_BYTES_DEFAULT
    return int(getattr(settings, "RM_PUSH_MAX_BYTES", PUSH_MAX_BYTES_DEFAULT) or PUSH_MAX_BYTES_DEFAULT)


def encode_body(body: Dict[str, Any]) -> bytes:
    """Тело запроса: JSON в UTF-8 без экранирования кириллицы.

    Раньше тело отправлялось через ``json=`` (``json.dumps`` с ``ensure_ascii=True``): каждая русская буква — шесть
    байт ``\\uXXXX`` вместо двух в UTF-8, тело в ~3 раза больше. ai_analysis файла 29759 (2,1 млн символов) так
    превысил ``post_max_size=8M`` API (HTTP 413, 13.11.2026).
    """
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


def largest_keys(ai_analysis: Any, top: int = 5) -> str:
    """Самые крупные части ai_analysis для журнала: «raw_data 1064423, passport 532238, …» (символов JSON)."""
    if not isinstance(ai_analysis, dict):
        return "—"
    sizes = sorted(((len(json.dumps(v, ensure_ascii=False, default=str)), k) for k, v in ai_analysis.items()),
                   reverse=True)[:top]
    return ", ".join(f"{k} {n}" for n, k in sizes)


class RiskAPIRetryable(RiskAPIError):
    """Временная ошибка (429, 503, 5xx)."""


RISK_API_RETRY_CONFIG = RetryConfig(
    max_retries=4,
    delay=2.0,
    backoff=2.0,
    exceptions=(RiskAPIRetryable, aiohttp.ClientError, asyncio.TimeoutError, ConnectionError),
    log_errors=True,
)


class RiskMonitoringAPI:
    """
    Клиент API анализа ИИ Risk Monitoring.

    GET   /api/risk-monitoring/ai-analysis?table=...&id=...
    PATCH /api/risk-monitoring/ai-analysis  {table, id, ai_analysis}
    POST  /api/risk-monitoring/daily-runs   {export_date, status, stages, started_at, finished_at, period_type?, period_key?} → id
    """

    def __init__(self, http_manager: HTTPClientManager, environment: str = None, rate: float = 0.9):
        """Настраивает адрес и токен по окружению; лимит API — 60 запросов в минуту с IP, поэтому rate ≤ 1/с безопаснее.

        Args:
            http_manager: Общий ``HTTPClientManager``.
            environment: Окружение (``dev`` / ``stage`` / ``prod``).
            rate: Запросов в секунду.
        """
        cfg = Config.get_risk_api_config(environment)
        self.url = cfg["url"]
        self.headers = cfg["headers"]
        self.http_manager = http_manager
        self.rate_limiter = TokenBucket(rate=rate)

    @staticmethod
    def _check_table(table: str) -> None:
        """Проверяет, что таблица входит в закрытый список API."""
        if table not in ALLOWED_TABLES:
            raise ValueError(f"Недопустимая таблица: {table}")

    @async_retry(RISK_API_RETRY_CONFIG)
    async def _request(self, method: str, url: str = None, require_ok: bool = True, **kwargs) -> Dict[str, Any]:
        """Запрос к API с лимитом частоты и повторами на 429/503/5xx (с учётом ``Retry-After``).

        ``require_ok`` — ответ обязан содержать ``"status": "ok"`` (у ``PUT ai-analysis-log/history`` его нет).

        Ожидание лимита частоты ограничено ``LIMITER_WAIT`` секундами: зависнуть на нём задача не может.
        """
        await asyncio.wait_for(self.rate_limiter.acquire(), timeout=LIMITER_WAIT)
        session = self.http_manager.get_session()
        headers = kwargs.pop("headers", None) or self.headers   # PATCH ai_analysis передаёт свой Content-Type

        async with session.request(
            method, url or self.url, headers=headers,
            timeout=aiohttp.ClientTimeout(total=30), **kwargs
        ) as resp:
            if resp.status in (429, 503) or resp.status >= 500:
                retry_after = resp.headers.get("Retry-After")
                if retry_after and retry_after.isdigit():
                    # уважаем Retry-After, но не зависаем надолго
                    await asyncio.sleep(min(int(retry_after), 30))
                raise RiskAPIRetryable(f"HTTP {resp.status}", resp.status)

            if resp.status != 200:
                raw = await resp.text()
                try:   # сообщение API — JSON с \uXXXX: в журнал — читаемым текстом
                    import json as _json

                    parsed = _json.loads(raw)
                    body = parsed.get("message") or raw
                    if parsed.get("errors"):
                        body = f"{body} {parsed['errors']}"
                except Exception:  # noqa: BLE001
                    body = raw
                raise RiskAPIError(f"HTTP {resp.status}: {str(body)[:2000]}", resp.status)

            data = await resp.json(content_type=None)
            if require_ok and data.get("status") != "ok":
                raise RiskAPIError(f"Неожиданный ответ: {str(data)[:300]}")
            return data

    async def get_record(self, table: str, record_id: int) -> Dict[str, Any]:
        """Полная запись таблицы по id (``GET /api/risk-monitoring/ai-analysis``)."""
        self._check_table(table)
        data = await self._request("GET", params={"table": table, "id": record_id})
        return data["data"]

    async def patch_ai_analysis(self, table: str, record_id: int, ai_analysis: Dict[str, Any]) -> Dict[str, Any]:
        """Меняет только ai_analysis. Значение — непустой JSON-объект или непустая строка.

        API проверяет ``pipeline.previous_scope_id``: предыдущей версией может быть только более ранний документ
        (422 «Предыдущая версия допустима только для более раннего …», файл 5367, 21.10.2026). Тогда результат
        записывается без ссылки на предыдущую версию: кандидат и ответ API сохраняются в
        ``pipeline.previous_scope_rejected`` — анализ не теряется из-за спорной связи версий.
        """
        self._check_table(table)
        if not ai_analysis:
            raise ValueError("ai_analysis не может быть пустым")
        if table == "risk_monitoring_eis_xml_sources" and isinstance(ai_analysis, dict) \
                and isinstance(ai_analysis.get("event"), dict):
            # результаты, сохранённые до 23.10.2026, — без event_type; API его теперь требует
            from risk_monitoring.xml_events import with_required_event
            with_required_event(ai_analysis)
        if table == "risk_monitoring_contracts" and isinstance(ai_analysis, dict):
            # результаты до 23.10.2026: registry — объект; API ждёт список совпадений
            from risk_monitoring.contract_package import normalize_registry
            normalize_registry(ai_analysis)
        # API отклоняет risks[].description длиннее 16 000 символов (422 — запись терялась целиком, прод 12–13.11.2026):
        # во внешнюю БД — копия с сокращённым описанием, у вызывающего (и во внутренней БД) остаётся полное
        from configs import settings
        from risk_monitoring.passport import fit_external_descriptions
        ai_analysis = fit_external_descriptions(ai_analysis, int(getattr(settings, "RM_EXTERNAL_DESCRIPTION_MAX", 0) or 0))
        try:
            data = await self._patch_body(table, record_id, ai_analysis)
        except RiskAPIError as e:
            pipe = (ai_analysis or {}).get("pipeline") if isinstance(ai_analysis, dict) else None
            if e.status != 422 or not isinstance(pipe, dict) or pipe.get("previous_scope_id") is None \
                    or not PREVIOUS_REJECTED_RE.search(str(e)):
                raise
            logger.warning(f"{table} {record_id}: API отклонил previous_scope_id={pipe['previous_scope_id']} ({e}) — "
                           f"запись без ссылки на предыдущую версию")
            pipe.update(previous_scope_rejected={"id": pipe["previous_scope_id"], "reason": str(e)[:300]},
                        previous_scope_id=None)
            data = await self._patch_body(table, record_id, ai_analysis)
        return data["data"]

    async def _patch_body(self, table: str, record_id: int, ai_analysis: Dict[str, Any]) -> Dict[str, Any]:
        """PATCH ai_analysis: тело в UTF-8 (:func:`encode_body`), с проверкой размера до отправки.

        Тело больше :func:`push_max_bytes` не отправляется: API всё равно ответит 413, а так в ошибке сразу видно,
        какие части ai_analysis крупнее всего (:func:`largest_keys`).

        Raises:
            RiskAPIError: ``status = 413`` — тело больше предела; иначе — ошибки :meth:`_request`.
        """
        body = encode_body({"table": table, "id": int(record_id), "ai_analysis": ai_analysis})
        limit = push_max_bytes()
        if len(body) > limit:
            raise RiskAPIError(f"ai_analysis {table} {record_id}: тело запроса {len(body)} байт больше предела {limit} "
                               f"(RM_PUSH_MAX_BYTES) — не отправлено; крупнее всего: {largest_keys(ai_analysis)}", 413)
        headers = {**(getattr(self, "headers", None) or {}), "Content-Type": "application/json; charset=utf-8"}
        return await self._request("PATCH", data=body, headers=headers)

    def _sibling(self, path: str) -> str:
        """Адрес метода API рядом с ``/ai-analysis`` (``/daily-runs``, ``/organisations``)."""
        base = self.url.rsplit("/ai-analysis", 1)[0] if "/ai-analysis" in self.url else self.url.rstrip("/")
        return f"{base}/{path}"

    async def put_history(self, table: str, record_id: int, rows: List[Dict[str, Any]], since: Optional[str] = None,
                          through: Optional[str] = None) -> Dict[str, Any]:
        """Заменяет загруженную историю записи в журнале (``PUT /api/risk-monitoring/ai-analysis-log/history``).

        Метод Артура (stage, 06.12.2026): точки ``{as_of, ai_analysis}`` заменяют ранее загруженные точки записи в
        границах ``since`` / ``through`` (без границ — всю загруженную историю, только ``since`` — с этой даты).
        Обычные записи журнала (``PATCH``) не трогаются. До 500 точек за запрос; ``through`` без ``since`` — 400.

        Args:
            table: ``risk_monitoring_contracts`` / ``risk_monitoring_organisations``.
            record_id: id записи.
            rows: Точки по возрастанию ``as_of``.
            since: Начало замены ``ГГГГ-ММ-ДД``.
            through: Конец замены (включительно).

        Returns:
            Dict[str, Any]: Ответ API (``deleted``, ``inserted``).
        """
        self._check_table(table)
        body: Dict[str, Any] = {"table_name": table, "record_id": int(record_id), "rows": rows}
        if since:
            body["since"] = since
        if through:
            body["through"] = through
        return await self._request("PUT", url=self._sibling("ai-analysis-log/history"), json=body, require_ok=False)

    @property
    def daily_runs_url(self) -> str:
        """Адрес ``POST /api/risk-monitoring/daily-runs``."""
        return self._sibling("daily-runs")

    async def upsert_daily_run(self, export_date: str, status: str = None, stages: Dict[str, Any] = None,
                               started_at: str = None, finished_at: str = None, period_type: str = None,
                               period_key: str = None) -> Dict[str, Any]:
        """Создаёт строку ``risk_monitoring_daily_runs`` или обновляет её состояние (upsert по дате выгрузки).

        Передаются только заданные поля: у существующей записи обновляются только они; ``stages`` заменяется
        целиком. ``ai_analysis`` этим запросом не пишется — только :meth:`patch_ai_analysis` по полученному ``id``
        (API daily-runs, 21.10.2026).

        Args:
            export_date: Дата выгрузки ``ГГГГ-ММ-ДД``.
            status: Код статуса (строчные латинские буквы, цифры, ``_``): ``running`` / ``completed`` / ``failed``.
            stages: Полный набор состояний этапов.
            started_at: Начало прогона, ISO 8601 с часовым поясом.
            finished_at: Окончание прогона (не раньше начала).
            period_type: ``week`` / ``month`` — сводка периода (``export_date`` — последний день периода, upsert по
                ``period_type + export_date``); не задан — дневная строка, как прежде (ТЗ 31.10.2026).
            period_key: ``2026-W43`` / ``2026-10``.

        Returns:
            Dict[str, Any]: ``data`` ответа (``id``, ``export_date``, ``status``).
        """
        body: Dict[str, Any] = {"export_date": export_date}
        for k, v in (("status", status), ("stages", stages), ("started_at", started_at), ("finished_at", finished_at),
                     ("period_type", period_type), ("period_key", period_key)):
            if v is not None:
                body[k] = v
        if status == "running":
            # повторный запуск за дату: окончание прежнего запуска раньше нового начала — сбрасываем
            # (иначе 422 «Завершение прогона не может предшествовать началу», 23.10.2026)
            body["finished_at"] = None
        data = await self._request("POST", url=self.daily_runs_url, json=body)
        return data.get("data") or {}

    async def upsert_organisation(self, inn: str, kpp: str, name: str, year: int = None, short_name: str = None,
                                  full_name: str = None, ogrn: str = None) -> Dict[str, Any]:
        """Организация-поставщик: существующая по ``year + inn + kpp`` или новая (``is_external = 1``,
        ``monitoring = 0``) — ``POST /api/risk-monitoring/organisations`` (API, 21.10.2026).

        Только юридические лица: ИНН — 10 цифр, КПП — 9 цифр. Реквизиты существующей записи не меняются.

        Args:
            inn: ИНН.
            kpp: КПП.
            name: Наименование (обязательно и при повторном запросе).
            year: Год справочника (по умолчанию текущий на стороне API).
            short_name: Краткое наименование.
            full_name: Полное наименование.
            ogrn: ОГРН (13 цифр).

        Returns:
            Dict[str, Any]: ``data`` ответа (``id``, ``year``, ``inn``, ``kpp``, ``is_external``, ``monitoring``).

        Raises:
            ValueError: ИНН/КПП не юридического лица.
        """
        if not (str(inn).isdigit() and len(str(inn)) == 10 and str(kpp).isdigit() and len(str(kpp)) == 9):
            raise ValueError("API принимает только юридические лица: ИНН — 10 цифр, КПП — 9 цифр")
        body: Dict[str, Any] = {"inn": str(inn), "kpp": str(kpp), "name": str(name)[:1000]}
        for k, v in (("year", year), ("short_name", short_name), ("full_name", full_name), ("ogrn", ogrn)):
            if v is not None:
                body[k] = v
        data = await self._request("POST", url=self._sibling("organisations"), json=body)
        return data.get("data") or {}
