"""Анализ файлов риск-мониторинга (``risk_monitoring_files``) → AI-паспорт документа во внешней БД.

Конвейер одного файла (концепция, гл. 18.2):

1. скачивание → SHA-256 → документ в ``ai_documents`` (дедупликация одинаковых файлов разных закупок);
2. текст (``FileReader``, OCR при необходимости) — один раз на содержимое;
3. чанки и эмбеддинги в pgvector → похожие документы (база знаний документов, гл. 18.13);
   + контроль качества текста (``text_quality``): циклы повторов OCR схлопываются, негодный текст
   не анализируется (``pipeline.result = ocr_bad``);
4. извлечение данных с доказательной базой (``DataExtractor``: организации, суммы, даты, нормы, ТРУ …);
   реквизиты (ИНН, КПП, ОГРН, номера), которых нет в тексте, снимаются;
5. тип документа (``doc_kind``): печатная форма ЕИС — по тегу XML-источника; иначе ``TypeDetector``
   с подсказкой по имени файла (при неуверенном детекторе выигрывает имя);
6. AI-паспорт: заключение, назначение, структура, ключевые условия, тематика, технические объекты,
   итоговая оценка и рекомендации (``DocumentProfiler``);
7. признаки рисков по тексту с проверкой цитат (``DocumentRiskAnalyzer``) — только коды, допустимые
   для типа документа (``doc_kind.allowed_codes``);
8. сравнение с предыдущей редакцией: текстовый и смысловой diff, риски изменений, сопоставление рисков
   (что сохранилось, что появилось, что не выявлено в новой версии);
9. запись ``ai_analysis`` через ``PATCH /api/risk-monitoring/ai-analysis``.

Каждый шаг LLM кэшируется в ``ai_document_analysis`` по (документ, тип анализа, версия промпта, модель).
Распознавание и извлечение выполняет модель ``get_llm()``; паспорт, риски и сравнение редакций —
модель ``RM_REASONING_MODEL`` (см. ``llm_json.reasoning_llm``).

**Повторного анализа нет.** Файл, у которого во внешней БД уже ``pipeline.status = completed``,
пропускается. Повторно анализируются только новые версии документов (это новые строки файлов).
Перезапуск уже проанализированного файла — только в режиме отладки (``force`` при
``RISK_MONITORING_DEBUG=true``); ``recompute`` дополнительно игнорирует кэш LLM.
"""
import asyncio
import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from configs.config import Config
from configs.logger import get_logger
from configs.file_errors import BrokenFile
from configs import llm_resilience
from configs.llm_resilience import ModelUnavailable
from configs.resources import read_text
from configs import settings
from risk_monitoring import (boilerplate, contract_printform, doc_kind, file_versions, norms, passport, pdf_text,
                             printform_passport, protocol_printform, risk_catalog, rm_sql, text_quality,
                             version_diff, xml_events)
from risk_monitoring import eis_files_api, progress
from risk_monitoring.llm_json import prompt_version as _hash_version

logger = get_logger(__name__)

STAGE = "S1b"
EXTERNAL_TABLE = "risk_monitoring_files"
NO_TEXT_MARK = "[Нет читаемого текста]"
EMBED_CHUNK_TOKENS = 800
LLM_CHUNK_TOKENS = 10000
MAX_ATTEMPTS = 3


def is_unavailable_error(error: Any) -> bool:
    """Ошибка анализа — недоступность файла (``download_failed: …``), а не сбой разбора или модели."""
    return str(error or "").startswith("download_failed")

SIMILAR_MIN_SIMILARITY = 0.85
SIMILAR_LIMIT = 10
NEAR_DUPLICATE_COVERAGE = 0.9
NEAR_DUPLICATE_AVG_SIM = 0.95

OCR_ERROR_RE = re.compile(r"Ошибка при анализе изображения|Таймаут при анализе изображения|\"status\":\s*\"error\"")
CONTRACT_DOC_TYPES = {"docProjContractFiles", "docContractDoWorkFiles", "docContractNIRFiles", "docContractPostTovarFiles"}


def _not_looping(result: Any) -> bool:
    """Извлечение из кэша годно, если модель не зациклилась (повторов записей меньше ``LOOP_MIN``)."""
    import copy

    from configs.llm_repetition import LOOP_MIN, dedupe_repeats

    return dedupe_repeats(copy.deepcopy(result))[1] < LOOP_MIN



EXT_RE = re.compile(r"^\.[a-z0-9]{1,6}$")


def file_ext(file_name: Optional[str], download_ext: Optional[str], path: Optional[str] = None) -> str:
    """Расширение файла: из имени, если оно похоже на расширение; иначе из скачивания; иначе по содержимому.

    Имена печатных форм ЕИС бывают без расширения и с точкой внутри («Печатная форма контракта № … (версия 1,
    док. 17812043522260000230006)»): ``splitext`` давал «. 1781…0006)», и файл не читался.

    Args:
        file_name: Имя файла.
        download_ext: Расширение, определённое при скачивании.
        path: Путь к файлу (для определения по содержимому).

    Returns:
        str: Расширение с точкой, в нижнем регистре (``.bin`` — не определено).
    """
    ext = os.path.splitext(file_name or "")[1].lower()
    if EXT_RE.match(ext):
        return ext
    ext = str(download_ext or "").lower()
    if EXT_RE.match(ext) and ext != ".bin":
        return ext
    if path:
        try:
            with open(path, "rb") as f:
                head = f.read(4096)
        except OSError:
            head = b""
        low = head.lstrip()[:512].lower()
        if low.startswith(b"%pdf"):
            return ".pdf"
        if b"<html" in low or low.startswith(b"<!doctype html"):
            return ".html"
        if low.startswith(b"<?xml"):
            return ".html" if b"<html" in head.lower() else ".xml"
        if low.startswith(b"{\\rtf"):
            return ".rtf"
        if head.startswith(b"\xd0\xcf\x11\xe0"):
            return ".doc"
        try:
            from configs.utils import get_file_extension

            sniffed = get_file_extension(content=head)
            if EXT_RE.match(sniffed or ""):
                return sniffed
        except Exception:  # noqa: BLE001 — нет python-magic: формат не определён
            pass
    return ".bin"


class FileUnavailable(Exception):
    """Файл не удалось скачать (ожидаемая ситуация, без traceback в логах)."""


class SourceBlocked(FileUnavailable):
    """ЕИС заблокировал запросы («подозрительная активность»): файл не виноват — попытка не засчитывается.

    18.11.2026 ЕИС отвечал 403 со страницей «подозрительная активность» на все файлы подряд (около запроса в
    секунду), и каждый файл тратил попытку: после трёх таких прогонов файлы перестали бы анализироваться.
    """


# Монотонное время, до которого скачивание из ЕИС приостановлено (после блокировки; на процесс воркера)
_EIS_PAUSED_UNTIL = 0.0


# Форматы, которые не бывают HTML-страницей: HTML внутри — страница ошибки/входа/блокировки вместо файла
_BINARY_DOC_EXT = {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".odt", ".ods", ".rtf", ".pptx", ".zip", ".rar",
                   ".7z", ".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp", ".gif"}


def html_instead_of_file(path: str, file_name: Optional[str]) -> Optional[Dict[str, str]]:
    """Скачанный «документ» на деле — HTML-страница (ошибка, вход, блокировка ЕИС) вместо файла.

    Проверяется только для форматов, которые HTML быть не могут (PDF, Office, архивы, картинки).

    Args:
        path: Скачанный файл.
        file_name: Имя файла (по нему — ожидаемый формат).

    Returns:
        Optional[Dict[str, str]]: ``{"title", "text"}`` страницы или ``None`` (обычный файл).
    """
    import re

    if os.path.splitext(file_name or "")[1].lower() not in _BINARY_DOC_EXT:
        return None
    try:
        with open(path, "rb") as f:
            head = f.read(65536)
    except OSError:
        return None
    start = head.lstrip(b"\xef\xbb\xbf \t\r\n")[:15].lower()
    if not (start.startswith(b"<!doctype html") or start.startswith(b"<html")):
        return None
    text = head.decode("utf-8", errors="replace")
    m = re.search(r"<title[^>]*>(.*?)</title>", text, re.S | re.I)
    title = re.sub(r"\s+", " ", m.group(1)).strip()[:120] if m else ""
    return {"title": title, "text": text}


def _is_eis(url: Optional[str]) -> bool:
    """Ссылка ведёт в ЕИС (zakupki.gov.ru)."""
    from urllib.parse import urlsplit

    return urlsplit(url or "").netloc.lower().endswith("zakupki.gov.ru")


def _eis_pause_left() -> float:
    """Сколько секунд ещё действует пауза скачивания из ЕИС (0 — паузы нет)."""
    return max(0.0, _EIS_PAUSED_UNTIL - time.monotonic())


def _pause_eis() -> None:
    """Приостанавливает скачивание из ЕИС на ``RM_EIS_BLOCK_PAUSE_SEC`` (первая блокировка — в журнал)."""
    global _EIS_PAUSED_UNTIL
    pause = float(getattr(settings, "RM_EIS_BLOCK_PAUSE_SEC", 900))
    if _eis_pause_left() <= 0:
        logger.warning(f"ЕИС заблокировал запросы («подозрительная активность») — скачивание из ЕИС "
                       f"приостановлено на {pause / 60:.0f} мин; файлы повторятся без траты попытки")
    _EIS_PAUSED_UNTIL = time.monotonic() + pause


def _with_service_doc001(compact: Dict[str, Any], text: str, detected_type: Optional[str],
                         allowed: bool) -> Dict[str, Any]:
    """DOC-001 модели убирается (в том числе из результата кэша); DOC-001 сервиса по оглавлению документа
    (``doc_sections``) добавляется, если код допустим для типа документа и обязательного раздела нет."""
    from risk_monitoring import doc_sections

    compact = dict(compact or {})
    risks = [r for r in compact.get("risks") or [] if r.get("code") != "DOC-001" or doc_sections.is_service_risk(r)]
    service = doc_sections.doc001_risk(text, detected_type) if allowed else None
    if service and not any(r.get("code") == "DOC-001" for r in risks):
        risks.append(service)
    compact["risks"] = risks
    return compact


def _source_label(url: Optional[str], source_url: Optional[str]) -> str:
    """Откуда скачивали: «хранилище host» или «ЕИС host» (без пути и параметров — в ссылке могут быть токены)."""
    from urllib.parse import urlsplit

    host = urlsplit(url or "").netloc or "?"
    return f"{'ЕИС' if source_url and url == source_url else 'хранилище'} {host}"


def sha256_file(path: str) -> str:
    """SHA-256 файла блоками.

    Args:
        path: Путь к файлу.

    Returns:
        str: Хэш в hex.
    """
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _file_version(*paths: str) -> str:
    """Версия промпта по файлам промпта и схемы (для кэша анализов, которые делают общие компоненты)."""
    parts = []
    for p in paths:
        try:
            parts.append(read_text(p))
        except OSError:
            parts.append(p)
    return _hash_version(*parts)


def _card(value: Any) -> Optional[int]:
    """id карточки закупки из строки внешней БД (``None``, NaN и пустые значения — ``None``)."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _json_list(value: Any) -> Optional[List[str]]:
    """Список кодов из ответа MySQL (``JSON_EXTRACT`` возвращает строку JSON или ``None``)."""
    if value is None:
        return None
    if isinstance(value, list):
        return [str(v) for v in value]
    try:
        data = json.loads(value)
    except (TypeError, ValueError):
        return None
    return [str(v) for v in data] if isinstance(data, list) else None


def _none(v: Any) -> Any:
    """NaN/NaT из pandas → ``None``, numpy-числа → Python-числа."""
    try:
        if v != v:  # NaN
            return None
    except Exception:  # noqa: BLE001
        pass
    return v.item() if hasattr(v, "item") else v


def purchase_context(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Краткий паспорт закупки из строки ``files_meta.sql`` (контекст для LLM и блок ``passport``).

    Args:
        row: Строка метаданных файла.

    Returns:
        Optional[Dict[str, Any]]: Номер, ФЗ, предмет, способ, НМЦК, цена, ОКПД2, заказчик, поставщик.
    """
    keys = ("purchase_number", "fz_type", "purchase_subject", "purchase_method", "purchase_nmck",
            "contract_price", "okpd2_code", "customer_name", "supplier_name")
    ctx = {k: _none(row.get(k)) for k in keys if _none(row.get(k)) not in (None, "", "null")}
    if ctx and row.get("risk_monitoring_contract_id") is not None:
        ctx["risk_monitoring_contract_id"] = int(row["risk_monitoring_contract_id"])
    return ctx or None


class AIFileAnalyzer:
    """Анализ файлов ``risk_monitoring_files`` и запись AI-паспорта во внешнюю БД.

    Args:
        http_manager: Общий ``HTTPClientManager``.
        environment: Окружение внешней системы (``X-API-Database``).
        repo: Открытый ``AIRepo`` (Postgres сервиса).
        push_results: Записывать ли результат во внешнюю БД.
        force: Анализировать уже проанализированные файлы (только в режиме отладки).
        recompute: Игнорировать кэш LLM (только в режиме отладки).
        concurrency: Сколько файлов обрабатывать одновременно.
    """

    def __init__(self, http_manager: Any, environment: str, repo: Any, push_results: bool = True,
                 force: bool = False, recompute: bool = False, concurrency: int = 3, run_cache: Any = None,
                 retry_unavailable: bool = False):
        """Создаёт компоненты конвейера (LLM, ридер, экстракторы, API внешней БД, эмбеддинги).

        ``run_cache`` (``risk_monitoring.run_cache.RunCache``) — общий кэш прогона: XML, их предыдущие версии,
        архивы ЕИС и заказчики карточек запрашиваются один раз и для анализатора событий.
        """
        from configs.data_fetcher import DataFetcher
        from configs.embedding_client import EmbeddingClient
        from risk_monitoring.rm_file_reader import RMFileReader as FileReader
        from configs.llm_client import get_llm
        from configs.parsing import CloudStorageParser
        from evaluate_documents.data_extractor import DataExtractor
        from evaluate_documents.type_detector import TypeDetector
        from risk_monitoring.document_profiler import DocumentProfiler
        from risk_monitoring.document_risk_analyzer import DocumentRiskAnalyzer
        from risk_monitoring.risk_monitoring_api import RiskMonitoringAPI

        cfg = Config()
        db = cfg.get_database_config(environment)
        self.env = (environment or cfg.APP_ENV).lower()
        self.storage_path = db.storage_path
        self.repo = repo
        self.push_results = push_results
        self.force = force
        self.recompute = recompute
        # 19.12.2026: файлы с ошибкой download_failed берутся ещё раз сверх MAX_ATTEMPTS (одна попытка) — не force:
        # готовые анализы не переделываются, поэтому доступно и на проде
        self.retry_unavailable = retry_unavailable
        self.data_fetcher = DataFetcher(db.url, db.headers, http_manager)
        from risk_monitoring.run_cache import RunCache

        self.cache = run_cache or RunCache()

        from risk_monitoring.llm_json import reasoning_llm

        client, self.extraction_model = get_llm()
        r_client, self.model = reasoning_llm(client, self.extraction_model)
        self.parser = CloudStorageParser(http_manager, None)
        # Компоненты экспертизы сами повторяют запрос (async_retry: 2→4→8→16 с); встроенные повторы SDK
        # (ещё 2 через ~1 с) на 504 шлюза только умножают нагрузку — для риск-мониторинга отключены.
        from configs.llm_resilience import ResilientClient

        ex_client = ResilientClient(client, retries=settings.LLM_PROXY_RETRIES)
        self.file_reader = FileReader(ex_client, self.extraction_model)
        # архив в РМ читается с пределами (не больше файлов, картинок и символов) — см. settings.RM_ARCHIVE_*
        self.file_reader.archive_limits = {
            "max_files": int(getattr(settings, "RM_ARCHIVE_MAX_FILES", 40)),
            "max_images": int(getattr(settings, "RM_ARCHIVE_MAX_IMAGES", 10)),
            "max_chars": int(getattr(settings, "RM_ARCHIVE_MAX_CHARS", 300_000)),
            "concurrency": int(getattr(settings, "RM_ARCHIVE_CONCURRENCY", 4)),
        }
        self.type_detector = TypeDetector(ex_client, self.extraction_model)
        self.extractor = DataExtractor(ex_client, self.extraction_model)
        self.profiler = DocumentProfiler(r_client, self.model)
        self.risk_analyzer = DocumentRiskAnalyzer(r_client, self.model)
        self.differ = version_diff.DocumentDiffAnalyzer(r_client, self.model)
        self.risk_api = RiskMonitoringAPI(http_manager, environment)

        emb = cfg.get_embedding_config()
        self.embedding_model = emb.model
        self.embedder = EmbeddingClient(emb.api_url, emb.api_key, emb.model, batch_size=emb.batch_size,
                                        http_manager=http_manager)
        self.versions = {
            "doc_type": _file_version("prompts/type_detector_prompt.txt", "schemas/type_detector_schema.json"),
            "data_extraction": _file_version("prompts/data_extractor_prompt.txt", "schemas/data_extractor_schema.json"),
            "document_profile": self.profiler.prompt_version,
            "risk_analysis": self.risk_analyzer.prompt_version,
            "version_diff": self.differ.prompt_version,
        }
        self.semaphore = asyncio.Semaphore(concurrency)
        # Сколько анализов выполнено заново и сколько взято из прошлой редакции (сводка задачи)
        self.stats: Dict[str, Dict[str, int]] = {"produced": {}, "reused_previous": {}, "modes": {}}

    # ------------------------------------------------------------------ вход

    async def fetch_files_meta(self, file_ids: List[int]) -> List[Dict[str, Any]]:
        """Метаданные файлов и паспорт закупки из внешней БД (только чтение).

        Args:
            file_ids: id файлов.

        Returns:
            List[Dict[str, Any]]: Строки ``files_meta.sql``.
        """
        # частями: 33 080 id одним запросом — 422 (08.12.2026)
        rows = await rm_sql.fetch_rows(self.data_fetcher, "files_meta.sql", head=[self.storage_path], conv=_none,
                                       ids=file_ids)
        # /storage/<путь> → /api/risk-monitoring/eis/files/{id}, если API включено для окружения (21.12.2026)
        from risk_monitoring.eis_filestore import new_url

        for r in rows:
            # ссылка ЕИС — на новый адрес файлового хранилища (Альбом ТФФ 17.0, п. 5.2)
            if r.get("source_url"):
                old_src, r["source_url"] = r["source_url"], new_url(r["source_url"])
                if r.get("url") == old_src:
                    r["url"] = r["source_url"]
        return [eis_files_api.with_file_url(r) for r in rows]

    async def _query(self, name: str, head: List[Any] = (), **lists: List[Any]) -> List[Dict[str, Any]]:
        """Выполняет запрос ``queries/rm/<name>`` и возвращает строки как словари."""
        # длинные списки id — частями (08.12.2026: 422 «sql не длиннее 65 535 символов» на 33 080 файлах)
        return await rm_sql.fetch_rows(self.data_fetcher, name, head=head, conv=_none, **lists)

    def _with_url(self, r: Dict[str, Any]) -> Dict[str, Any]:
        """Добавляет ссылку для скачивания: хранилище внешней системы (``path``) или ЕИС (``source_url``)."""
        # ссылка ЕИС — на новый адрес файлового хранилища (Альбом ТФФ 17.0, п. 5.2: старые ссылки — до 01.01.2027)
        from risk_monitoring.eis_filestore import new_url

        if r.get("source_url"):
            r["source_url"] = new_url(r["source_url"])
        r["url"] = f"{self.storage_path}{r['path']}" if r.get("path") else r.get("source_url")
        return eis_files_api.with_file_url(r)

    async def fetch_previous_versions(self, rows: List[Dict[str, Any]]) -> Dict[int, Dict[str, Any]]:
        """Предыдущие версии файлов через diff вложений XML (``file_versions``).

        1. XML файла — ``xml_source_id`` или XML с тем же ``owner_number``, версией и группой, в чьих
           вложениях есть ссылка файла.
        2. Предыдущая версия XML — ``xml_previous.sql``.
        3. Diff вложений: заменённый файл → его прежняя ссылка; печатная форма → печатная форма прошлого XML;
           добавленный файл → предыдущей версии нет.
        4. Если XML не прочитаны — запасной поиск по имени файла (``files_previous.sql``).

        Args:
            rows: Строки ``files_meta.sql``.

        Returns:
            Dict[int, Dict[str, Any]]: ``id файла → строка предыдущей версии`` с ``url``, ``match``,
            ``previous_xml_id``.
        """
        from risk_monitoring.xml_event_analyzer import ArchiveCache

        # Версия файла у загрузчика может быть неточной, поэтому XML читаются и для eis_version = 0
        # (у первой версии предыдущей нет, но может быть следующая — superseded_by)
        if not rows:
            return {}
        result: Dict[int, Dict[str, Any]] = {}
        resolved: set = set()
        if not hasattr(self, "lookups"):
            self.lookups: Dict[int, Dict[str, Any]] = {}
        cache = self._run_cache()
        own_archives = cache.archives is None
        archives = ArchiveCache(self.parser) if own_archives else cache.archives
        try:
            xml_of = await self._current_xml(rows, archives)
            xml_ids = sorted({x["id"] for x in xml_of.values()})
            grouped = await cache.keyed(self._query, "xml_previous.sql", xml_ids, "current_id",
                                        head=[self.storage_path]) if xml_ids else {}
            prev_xml: Dict[int, Dict[str, Any]] = {}
            for cur, prev_rows in grouped.items():
                for p in prev_rows:
                    if cur not in prev_xml or (p.get("eis_version") or -1) > (prev_xml[cur].get("eis_version") or -1):
                        prev_xml[int(cur)] = p
            refs: Dict[int, Dict[str, Any]] = {}
            for r in rows:
                fid = int(r["id"])
                x = xml_of.get(fid)
                if not x:
                    self.lookups[fid] = {"match": "xml_not_found", "file_eis_version": r.get("eis_version"),
                                         "note": "XML документа не найден ни по xml_source_id, ни по owner_number "
                                                 "(среди вложений и печатных форм XML нет ссылки файла)"}
                    continue
                px = prev_xml.get(int(x["id"]))
                try:
                    body = x.get("body") or (await self._xml_body(archives, x))
                    prev_body = await self._xml_body(archives, px) if px else None
                except Exception as e:  # noqa: BLE001 — запасной путь по имени файла
                    logger.warning(f"Файл {fid}: XML {x['id']} / предыдущий не прочитан: {e}")
                    continue
                ref = file_versions.previous_ref(r, body, prev_body)
                ref["previous_xml_id"] = int(px["id"]) if px else None
                ref["xml_id"], ref["xml_eis_version"] = int(x["id"]), x.get("eis_version")
                for nx in x.get("newer") or []:
                    try:
                        nbody = await self._xml_body(archives, nx)
                    except Exception as e:  # noqa: BLE001
                        logger.warning(f"Файл {fid}: новая версия XML {nx['id']} не прочитана: {e}")
                        continue
                    nxt = file_versions.next_ref(r, body, nbody)
                    if nxt:
                        ref["superseded"] = {**nxt, "xml_id": int(nx["id"]), "xml_eis_version": nx.get("eis_version")}
                        break
                refs[fid] = ref
                resolved.add(fid)
            urls = sorted({u for ref in refs.values() for u in (ref.get("urls") or [])
                           + ([ref["superseded"]["url"]] if (ref.get("superseded") or {}).get("url") else [])})[:500]
            pids = sorted({ref["previous_xml_id"] for ref in refs.values() if ref.get("previous_xml_id")})
            cands = await self._query("files_by_ref.sql", urls=urls, ids=pids) if (urls or pids) else []
            for r in rows:
                fid = int(r["id"])
                ref = refs.get(fid)
                if not ref:
                    continue
                prev = file_versions.pick_previous(ref, r, cands, ref.get("previous_xml_id"))
                self.lookups[fid] = file_versions.lookup_summary(ref, prev, cands, r)
                if prev:
                    result[fid] = self._with_url({**prev, "match": ref["match"],
                                                  "previous_xml_id": ref.get("previous_xml_id")})
                logger.info(f"Файл {fid}: предыдущая версия — {prev and prev['id']} ({ref['match']})")
        except Exception as e:  # noqa: BLE001 — без предыдущей версии анализ всё равно возможен
            logger.warning(f"Предыдущие версии файлов через XML не найдены: {type(e).__name__}: {e}")
        finally:
            if own_archives:
                archives.close()

        rest = [int(r["id"]) for r in rows if int(r["id"]) not in resolved]
        if rest:
            try:
                for p in await self._query("files_previous.sql", ids=rest):
                    cur = int(p["current_id"])
                    if cur not in result or (p.get("eis_version") or 0) > (result[cur].get("eis_version") or 0):
                        result[cur] = self._with_url({**p, "match": "file_name"})
            except Exception as e:  # noqa: BLE001
                logger.warning(f"Предыдущие версии файлов (по имени) не получены: {e}")
        return result

    async def _read_xml(self, archives: Any, x: Dict[str, Any]) -> Dict[str, Any]:
        """Читает XML из архива и возвращает нормализованное тело."""
        _, _, body = xml_events.parse_xml(await archives.read(x["archive_url"], x["entry_name"], x.get("eis_archive_id")))
        return body

    async def _current_xml(self, rows: List[Dict[str, Any]], archives: Any) -> Dict[int, Dict[str, Any]]:
        """XML каждого файла: по ``xml_source_id``, иначе по ``owner_number`` с проверкой вложений.

        Args:
            rows: Файлы.
            archives: ``ArchiveCache``.

        Returns:
            Dict[int, Dict[str, Any]]: ``id файла → строка XML`` (``id``, ``archive_url``, ``entry_name``,
            для найденных по номеру — ``body``).
        """
        out: Dict[int, Dict[str, Any]] = {}
        linked = sorted({int(r["xml_source_id"]) for r in rows if r.get("xml_source_id")})
        if linked:
            meta = await self._run_cache().one_each(self._query, "xml_meta.sql", linked, "id", head=[self.storage_path])
            for r in rows:
                if r.get("xml_source_id") and int(r["xml_source_id"]) in meta:
                    out[int(r["id"])] = meta[int(r["xml_source_id"])]
        nums = sorted({str(r["owner_number"]) for r in rows if r.get("owner_number")})
        cands = await self._query("xml_by_owner.sql", head=[self.storage_path], nums=nums, nums2=nums) if nums else []
        for r in rows:
            if int(r["id"]) in out or not r.get("owner_number"):
                continue
            own = [c for c in cands if str(r["owner_number"]) in (str(c.get("purchase_number")), str(c.get("contract_number")))]
            # Версия файла у загрузчика может не совпадать с версией XML, к которому приложен файл
            # (вложения прошлой редакции извещения приходят с eis_version новой) — проверяем все версии.
            for c in file_versions.choose_xml({**r, "eis_version": None}, own)[:8]:
                try:
                    body = await self._xml_body(archives, c)
                except Exception as e:  # noqa: BLE001 — пробуем следующий кандидат
                    logger.warning(f"Файл {r['id']}: XML {c['id']} не прочитан: {e}")
                    continue
                if file_versions.contains(body, r):
                    out[int(r["id"])] = {**c, "body": body}
                    break
        for r in rows:
            x = out.get(int(r["id"]))
            if x is not None:
                x = out[int(r["id"])] = dict(x)
                x["newer"] = file_versions.newer_versions(x, cands)
        return out

    async def _rule_values(self, card: Any) -> Optional[Dict[str, Any]]:
        """Значения показателей внешней системы по закупке файла (последний расчёт; один запрос на закупку за прогон).

        Returns:
            Optional[Dict[str, Any]]: ``{показатель: значение}`` или ``None`` (нет закупки, расчёта или сбой запроса).
        """
        c = _card(card)
        if c is None:
            return None
        try:
            rows = (await self._run_cache().keyed(self._query, "contract_rules.sql", [c], "card_id")).get(c) or []
        except Exception as e:  # noqa: BLE001 — без значений правило ничего не снимает
            logger.warning(f"Показатели правил закупки {c} не получены: {type(e).__name__}: {e}")
            return None
        from risk_monitoring.contract_package import as_json

        return as_json(rows[0].get("rule_values")) if rows else None

    def _run_cache(self) -> Any:
        """Кэш прогона (создаётся при первом обращении — и у объектов, собранных без ``__init__``)."""
        c = self.__dict__.get("cache")
        if c is None:
            from risk_monitoring.run_cache import RunCache

            c = self.cache = RunCache()
        return c

    async def _owner_xml_body(self, row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Тело XML, к которому приложен файл (для паспорта печатной формы контракта).

        XML ищется так же, как при поиске прошлых редакций: ``xml_id`` из ``self.lookups`` (поиск уже прочитал тело —
        оно в кэше прогона), иначе ``xml_source_id`` файла через ``xml_meta.sql``. Сбой — ``None``: паспорт тогда
        строится по тексту печатной формы.

        Args:
            row: Строка ``files_meta.sql``.

        Returns:
            Optional[Dict[str, Any]]: Нормализованное тело XML или ``None``.
        """
        fid = int(row["id"])
        xml_id = ((getattr(self, "lookups", None) or {}).get(fid) or {}).get("xml_id") or row.get("xml_source_id")
        if not xml_id:
            return None
        xml_id = int(xml_id)
        cache = self._run_cache()
        try:
            parsed = cache.parsed.get(xml_id)
            if parsed is not None and not isinstance(parsed, Exception):
                return parsed[2]
            if isinstance(cache.bodies.get(xml_id), dict):
                return cache.bodies[xml_id]
            meta = await cache.one_each(self._query, "xml_meta.sql", [xml_id], "id", head=[self.storage_path])
            x = meta.get(xml_id)
            if not x:
                return None
            own = cache.archives is None
            archives = ArchiveCache(self.parser) if own else cache.archives
            try:
                return await self._xml_body(archives, x)
            finally:
                if own:
                    archives.close()
        except Exception as e:  # noqa: BLE001 — без XML паспорт строится по тексту
            logger.warning(f"Файл {fid}: XML {xml_id} для паспорта печатной формы не прочитан: {type(e).__name__}: {e}")
            return None

    async def _xml_body(self, archives: Any, x: Dict[str, Any]) -> Dict[str, Any]:
        """Тело XML с кэшем на прогон: одни и те же XML нужны нескольким файлам и анализатору событий
        (``RunCache.parsed`` — разобранный им XML, ``RunCache.bodies`` — прочитанный здесь)."""
        cache = self._run_cache()
        key = int(x["id"])
        parsed = cache.parsed.get(key)
        if parsed is not None and not isinstance(parsed, Exception):
            return parsed[2]
        if key not in cache.bodies:
            cache.bodies[key] = await self._read_xml(archives, x)
        return cache.bodies[key]

    async def analyze_ids(self, file_ids: List[int]) -> List[Dict[str, Any]]:
        """Анализирует файлы по id.

        Args:
            file_ids: id файлов ``risk_monitoring_files``.

        Returns:
            List[Dict[str, Any]]: По одному результату на id: ``status`` (``done`` / ``skipped`` /
            ``not_found`` / ``error``), ``pushed``, ``ai_analysis`` (кроме пропущенных).
        """
        ids = list(dict.fromkeys(int(i) for i in file_ids))
        progress.subject(f"Файлы ({len(ids)})")
        async with progress.step("чтение сведений о файлах из внешней БД") as st:
            rows = await self.fetch_files_meta(ids)
            st["detail"] = f"найдено {len(rows)} из {len(ids)}"
        found = {int(r["id"]): r for r in rows}
        async with progress.step("чтение результатов из внутренней БД"):
            self.internal = await self._internal(list(found))
        # к анализу: не завершённые во внешней БД и завершённые с устаревшим паспортом печатной формы (см. _guarded)
        todo = [r for r in found.values() if self.force or r.get("rm_status") != "completed"
                or self._needs_rebuild(r)]
        async with progress.step("поиск прошлых редакций файлов (XML ЕИС)") as st:
            previous = await self.fetch_previous_versions(todo) if todo else {}
            st["detail"] = f"к анализу {len(todo)}, с прошлой редакцией {len(previous)}"
        prev_ids = [int(p["id"]) for p in previous.values() if p.get("id") and int(p["id"]) not in self.internal]
        if prev_ids:
            self.internal.update(await self._internal(prev_ids))
        by_id: Dict[int, Dict[str, Any]] = {}
        for wave in self._waves([i for i in ids if i in found], previous, {r["id"] for r in todo}):
            for res in await asyncio.gather(*(self._guarded(found[i], previous.get(i)) for i in wave)):
                by_id[int(res.get("file_id"))] = res
        results = [by_id[i] for i in ids if i in by_id]
        missing = [{"file_id": i, "status": "not_found"} for i in ids if i not in found]
        return list(results) + missing

    @staticmethod
    def _waves(ids: List[int], previous: Dict[int, Dict[str, Any]], todo: Iterable[Any]) -> List[List[int]]:
        """Порядок анализа: прошлая редакция раньше новой, если обе в одном запуске.

        Новая редакция переиспользует анализ прошлой (данные, паспорт, перенос рисков) и сравнивает риски
        (``risks_comparison``) — для этого прошлая должна быть проанализирована первой. Файлы без связи
        идут в первой волне параллельно; цепочка v0 → v1 → v2 — тремя волнами.

        Args:
            ids: id файлов в порядке запроса.
            previous: ``id → предыдущая версия``.
            todo: id файлов, которые будут анализироваться (не пропущены как уже проанализированные).

        Returns:
            List[List[int]]: Волны id.
        """
        todo_set = {int(t) for t in todo}
        depth: Dict[int, int] = {}

        def level(i: int, seen: frozenset = frozenset()) -> int:
            """Глубина файла в цепочке редакций внутри запуска."""
            if i in depth:
                return depth[i]
            prev = previous.get(i)
            p = int(prev["id"]) if prev and prev.get("id") is not None else None
            depth[i] = level(p, seen | {i}) + 1 if p is not None and p in todo_set and p in ids and p not in seen else 0
            return depth[i]

        for i in ids:
            level(i)
        waves: Dict[int, List[int]] = {}
        for i in ids:
            waves.setdefault(depth[i], []).append(i)
        return [waves[k] for k in sorted(waves)]

    def _needs_rebuild(self, row: Dict[str, Any]) -> Optional[str]:
        """Причина пересборки сохранённого результата файла без модели (или ``None``).

        * паспорт печатной формы контракта собран по тексту, а файл связан с XML — пересборка по XML;
        * паспорт печатной формы протокола собран не по XML (моделью или по тексту) — пересборка по XML протокола;
        * результат печатной формы с раздутыми полями (HTTP 413 при записи).

        Args:
            row: Строка ``files_meta.sql``.

        Returns:
            Optional[str]: Текст для журнала прогона или ``None``.
        """
        stored = (getattr(self, "internal", None) or {}).get(int(row["id"]))
        if not stored or stored.get("status") != "completed" or stored.get("debug"):
            return None
        ai = stored.get("ai_analysis")
        if contract_printform.is_stale(ai, row):
            return "сохранённый паспорт печатной формы контракта собран по тексту — пересборка по XML"
        if protocol_printform.is_stale(ai, row):
            return "сохранённый паспорт печатной формы протокола собран не по XML — пересборка по XML протокола"
        if printform_passport.is_runaway(ai):
            return "сохранённый результат печатной формы с раздутыми полями — пересборка"
        return None

    async def _guarded(self, row: Dict[str, Any], previous: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """Обёртка одного файла: семафор, правило «без повторного анализа», обработка ошибок."""
        file_id = int(row["id"])
        attempt = int(row.get("rm_attempt") or 0) + 1
        progress.subject(f"Файл {file_id} «{row.get('file_name') or ''}»")
        if not self.force:
            stored = (getattr(self, "internal", None) or {}).get(file_id)
            own = bool(stored) and stored.get("status") == "completed" and not stored.get("debug")
            # Устаревший паспорт печатной формы пересобирается, даже если во внешней БД файл уже «completed»:
            # пересборка дешёвая (без модели), а иначе старый результат так и останется во внешней БД.
            rebuild = self._needs_rebuild(row)
            if rebuild:
                progress.note(rebuild)
            elif row.get("rm_status") == "completed":
                progress.note("уже проанализирован во внешней БД — пропуск")
                return {"file_id": file_id, "status": "skipped", "reason": "already_analyzed"}
            elif own:
                return await self._reuse_internal(file_id, stored)
            if row.get("rm_status") == "failed" and attempt > MAX_ATTEMPTS:
                if self.retry_unavailable and is_unavailable_error(row.get("rm_error")):
                    # последняя попытка: не скачается снова — файл опять «исчерпал попытки», без бесконечных повторов
                    attempt = MAX_ATTEMPTS
                    progress.note("повтор недоступного файла (retry_unavailable)")
                else:
                    progress.note(f"исчерпаны попытки ({MAX_ATTEMPTS}) — пропуск")
                    return {"file_id": file_id, "status": "skipped", "reason": "max_attempts"}
        entered = time.monotonic()
        async with self.semaphore:
            # замер файла (17.11.2026): этапы, запросы к модели, ожидание очереди — в pipeline.timings результата и
            # в журнал анализатора (timing_log), из которого ежедневный прогон считает P50 / P95 и самые долгие файлы
            with progress.collect() as tm, llm_resilience.scope() as llm:
                tm["queue_sec"] = round(time.monotonic() - entered, 1)
                res: Optional[Dict[str, Any]] = None
                try:
                    res = await self._attempt(row, previous, attempt)
                    return res
                finally:
                    self._log_timing(row, tm, llm, res)

    def _log_timing(self, row: Dict[str, Any], tm: Dict[str, Any], llm: Dict[str, Any],
                    res: Optional[Dict[str, Any]]) -> None:
        """Запись о времени файла в ``timing_log`` (и при прерывании пачки по времени: ``status = interrupted``)."""
        log = self.__dict__.setdefault("timing_log", [])
        snap = progress.snapshot(tm) or {}
        ex = (((res or {}).get("ai_analysis") or {}).get("pipeline") or {}).get("extraction") or {}
        log.append({"file_id": int(row["id"]), "name": str(row.get("file_name") or "")[:80],
                    "status": (res or {}).get("status") or "interrupted",
                    "seconds": snap.get("total_sec", 0), "queue_sec": snap.get("queue_sec", 0),
                    "steps": snap.get("steps", {}), "llm": dict(llm),
                    # профиль и источник извлечения — для сравнения времени извлечения по ним (сводка прогона)
                    "extraction": f"{ex.get('profile')}/{ex.get('source')}" if ex else None})

    def _timings_block(self) -> Optional[Dict[str, Any]]:
        """``pipeline.timings`` текущего файла: время с начала, ожидание очереди, самые долгие этапы, запросы к модели."""
        snap = progress.snapshot()
        if snap is None:
            return None
        llm = llm_resilience.current_scope()
        if llm is not None:
            snap["llm"] = dict(llm)
        return snap

    async def _attempt(self, row: Dict[str, Any], previous: Optional[Dict[str, Any]], attempt: int) -> Dict[str, Any]:
        """Анализ файла с обработкой ошибок (файл недоступен, модель недоступна, прочие сбои)."""
        file_id = int(row["id"])
        progress.note(f"начало анализа (попытка {attempt})")
        try:
            return await self.analyze_file(row, previous, attempt)
        except SourceBlocked as e:
            # ЕИС заблокировал запросы: файл не виноват — попытка не засчитывается, повтор в следующем запуске
            logger.warning(f"Файл {file_id}: ЕИС недоступен (блокировка) — повтор позже: {e}")
            return await self._push_failure(file_id, attempt - 1, f"eis_blocked: {e}")
        except FileUnavailable as e:
            logger.warning(f"Файл {file_id} недоступен: {e}")
            return await self._push_failure(file_id, attempt, f"download_failed: {e}")
        except ModelUnavailable as e:
            # сервер модели недоступен (5xx/таймаут после всех повторов): файл не виноват — попытка не
            # засчитывается (иначе за пару сбоев модели файл исчерпал бы MAX_ATTEMPTS и не анализировался бы)
            logger.warning(f"Файл {file_id}: модель недоступна — анализ повторится позже: {e}")
            return await self._push_failure(file_id, attempt - 1, f"model_unavailable: {e}")
        except Exception as e:  # noqa: BLE001 — сбой одного файла не останавливает остальные
            if type(e).__name__ == "ExtractionFailed":
                # модель не дала годного ответа ни по одному блоку — причина видна выше в журнале, без трассировки
                logger.warning(f"Файл {file_id}: извлечение не удалось ({e}) — повтор в следующем прогоне "
                               f"(попытка {attempt} из {MAX_ATTEMPTS})")
            else:
                logger.error(f"Ошибка анализа файла {file_id}: {e}", exc_info=True)
            return await self._push_failure(file_id, attempt, f"{type(e).__name__}: {e}")

    async def _reuse_internal(self, file_id: int, stored: Dict[str, Any]) -> Dict[str, Any]:
        """Файл уже проанализирован, но результата нет во внешней БД (запись не удалась или прогон был без записи):
        дозаписываем сохранённый результат, без повторного анализа.

        Returns:
            Dict[str, Any]: ``status = done``, ``source = internal``.
        """
        ai = stored["ai_analysis"]
        result = {"file_id": file_id, "document_id": None, "status": "done", "source": "internal",
                  "pushed": False, "ai_analysis": ai}
        progress.note(f"результат есть во внутренней БД (анализ {stored.get('analyzed_at')}) — без повторного анализа")
        if self.push_results:
            try:
                async with progress.step("дозапись результата во внешнюю БД"):
                    await self.risk_api.patch_ai_analysis(EXTERNAL_TABLE, file_id, ai)
                result["pushed"] = True
                if hasattr(getattr(self, "repo", None), "mark_rm_pushed"):
                    await self.repo.mark_rm_pushed(self.env, "file", file_id)
            except Exception as e:  # noqa: BLE001
                logger.error(f"Не удалось дозаписать ai_analysis файла {file_id}: {e}")
                result["push_error"] = str(e)
        logger.info(f"Файл {file_id}: результат из внутренней БД (анализ {stored.get('analyzed_at')}), "
                    f"записан во внешнюю БД: {result['pushed']}")
        return result

    async def _push_failure(self, file_id: int, attempt: int, error: str) -> Dict[str, Any]:
        """Записывает ``pipeline.status = failed`` (кроме режима отладки, чтобы не затереть готовый анализ)."""
        result = {"file_id": file_id, "status": "error", "error": error, "pushed": False}
        if self.push_results and not self.force:
            block = {"pipeline": passport.pipeline_block(STAGE, "failed", self.model, self.versions,
                                                         attempt=attempt, error=error)}
            timings = self._timings_block()
            if timings:
                block["pipeline"]["timings"] = timings
            try:
                await self.risk_api.patch_ai_analysis(EXTERNAL_TABLE, file_id, block)
                result["pushed"] = True
            except Exception as e:  # noqa: BLE001
                logger.error(f"Не удалось записать статус ошибки файла {file_id}: {e}")
        return result

    # ------------------------------------------------------------ один файл

    async def analyze_file(self, row: Dict[str, Any], previous: Optional[Dict[str, Any]], attempt: int = 1) -> Dict[str, Any]:
        """Полный анализ одного файла и запись паспорта.

        Args:
            row: Строка ``files_meta.sql``.
            previous: Предыдущая версия файла (``files_previous.sql``) или ``None``.
            attempt: Номер попытки.

        Returns:
            Dict[str, Any]: ``file_id``, ``document_id``, ``status``, ``pushed``, ``ai_analysis``.

        Raises:
            FileUnavailable: Файл не скачался.
        """
        file_id = int(row["id"])
        file_name = row.get("file_name") or f"file_{file_id}"
        superseded = self._superseded_analysis(row, previous, attempt)
        if superseded is not None:
            progress.note("прошлая редакция, уже заменённая новой — паспорт без анализа")
            return await self._finalize(file_id, None, superseded)
        if not row.get("url"):
            raise FileUnavailable("нет пути к файлу и ссылки ЕИС")
        purchase = purchase_context(row)
        prev_id = int(previous["id"]) if previous else None

        from risk_monitoring import archive_volumes

        volume = archive_volumes.volume_info(file_name)
        local_path, volumes_dir = None, None
        if volume:
            vols = await self._volumes(row, volume)
            if volume[1] > 1:
                progress.note(f"том {volume[1]} многотомного архива — содержимое анализируется в первом томе")
                return await self._finalize(file_id, None, self._volume_analysis(row, previous, attempt, vols))
            async with progress.step(f"скачивание томов архива ({len(vols)})") as st:
                local_path, volumes_dir = await self._download_volumes(row, vols)
                st["detail"] = "все тома" if archive_volumes.complete(vols) else "не все тома — читается то, что есть"

        try:
            async with progress.step("скачивание файла и чтение текста") as st:
                document_id, text, sha, size = await self._load_with_fallback(
                    file_id, row, file_name, **({"local_path": local_path} if local_path else {}))
                st["detail"] = f"документ {document_id}, {len(text or '')} символов" if text else "текст не извлечён"
        finally:
            if volumes_dir:
                shutil.rmtree(volumes_dir, ignore_errors=True)
        if text is None:
            pipeline = passport.pipeline_block(STAGE, "completed", self.model, self.versions, prev_id,
                                               self.force, attempt, result="no_text")
            ai = passport.no_text_analysis(row, "Не удалось извлечь текст документа", pipeline, self.model, sha)
            return await self._finalize(file_id, document_id, ai)

        text = text_quality.unwrap_ocr_json(text)
        quality = text_quality.assess(text)
        print_kind = doc_kind.print_form_kind(row) if doc_kind.is_print_form(row) else None
        if quality["status"] == "bad":
            return await self._finalize(file_id, document_id, self._bad_text_analysis(
                row, quality, print_kind, prev_id, attempt, sha))
        text = quality["text"]
        progress.note(f"качество текста: {quality['status']}" + (f", печатная форма ЕИС ({print_kind.get('detected_type')})" if print_kind else ""))

        from configs.utils import split_large_text
        from knowledge_store.pages import PAGE_MARKER_RE

        async with progress.step("эмбеддинги документа") as st:
            embeddings_ok = await self._ensure_embeddings(document_id, text)
            st["detail"] = "готово" if embeddings_ok else "не получены"
        similar = []
        if embeddings_ok:
            async with progress.step("поиск похожих документов") as st:
                similar = await self._find_similar(document_id)
                st["detail"] = f"найдено {len(similar)}"

        fz = risk_catalog.normalize_fz(row.get("fz_type"))
        law = f"{fz}-ФЗ" if fz else "закон не определён"
        # редакция норм и положения заказчика — на дату первой публикации извещения (21.12.2026: дата карточки —
        # дата последней версии), без неё — на дату карточки, без даты — на сегодня
        from risk_monitoring import law_context

        on = law_context.as_date(str(row.get("first_published") or "")[:10]) or law_context.as_date(row.get("purchase_date"))
        blocks: Dict[str, Any] = {"context": {}, "version": "", "meta": None}

        # Прошлая редакция: текст и diff нужны до анализа — от них зависит режим
        prev_ctx = None
        if previous:
            async with progress.step(f"загрузка прошлой редакции (файл {previous.get('id')})"):
                prev_ctx = await self._load_previous(previous, sha, file_name)
        diff = None
        if prev_ctx and prev_ctx.get("text") is not None:
            diff = version_diff.text_diff(prev_ctx["text"], text)

        extraction_meta: Optional[Dict[str, Any]] = None   # откуда извлечение (pipeline.extraction), см. _extract
        lite = False   # паспорт без модели (документ исполнения, RM_LITE_EXECUTION_DOCS)
        if print_kind:
            mode = "print_form"
            group = print_kind.get("group")
            xml_body = await self._owner_xml_body(row) if group in ("contract", "protocol") else None
            ptag = print_kind.get("xml_tag") or row.get("source_xml_tag") or row.get("xml_source_type")
            if group == "contract" and contract_printform.is_contract_xml(xml_body):
                # печатная форма контракта построена из XML контракта — данные берём из XML (полностью и
                # без «убегания» значений, как при разборе текста правилами извещения); товарных знаков не ищем
                extraction, profile = contract_printform.build(xml_body, print_kind, row)
                candidates = []
                progress.note("паспорт печатной формы контракта — из XML контракта")
            elif group == "protocol" and protocol_printform.is_protocol_xml(ptag, xml_body):
                # печатная форма протокола — заявки, цены, допуск и места из XML протокола (16.12.2026): по тексту
                # PDF их не извлекали; тот же разбор, что у блока «Заявки» карточки закупки
                extraction, profile = protocol_printform.build(str(ptag), xml_body, print_kind, row)
                candidates = []
                progress.note("паспорт печатной формы протокола — из XML протокола")
            else:
                extraction, profile, candidates = printform_passport.build(text, print_kind, row)
                if group == "protocol" and isinstance(extraction.get("raw_data"), dict):
                    # XML протокола нет или в нём нет заявок — паспорт по тексту; повторно не пересобирать
                    extraction["raw_data"]["protocol_xml"] = False
            type_info = {"detected_type": print_kind["detected_type"], "confidence": 1.0, "issues": [],
                         "key_indicators": [], "type_source": "print_form", "print_form": print_kind}
            type_decode = print_kind["type_decode"]
            allowed = doc_kind.allowed_codes(type_info["detected_type"], print_kind["group"])
            summary = extraction["raw_data"].get("summary")
            risk = None
            if candidates and allowed:
                brand_text = "\n".join(candidates)
                blocks = await self._law_blocks(document_id, fz, on, "docOpusObjectZacupFiles", row, embeddings_ok)
                ctx = {"detected_type": type_info["detected_type"], "type_decode": type_decode, "summary": summary,
                       "purchase": purchase, "law": law, "norms": norms.digest("docOpusObjectZacupFiles", fz, on.isoformat() if on else None),
                       "note": "Переданы только строки описания объекта закупки с признаками товарного знака",
                       **blocks["context"]}
                risk = await self._cached(document_id, "risk_analysis_print_form",
                                          lambda: self.risk_analyzer.analyze(brand_text, file_name, ctx, codes=allowed),
                                          compact=self.risk_analyzer.to_compact, keep=lambda r: not r.get("partial"),
                                          version=(f"{self.versions['risk_analysis']}:{_hash_version(allowed, candidates)}"
                                                   f"{blocks['version']}"),
                                          model=self.model)
            if risk is None:
                risk = self.risk_analyzer.merge_results([], None, allowed)
                risk["summary"] = ("Товарных знаков в описании объекта закупки не найдено." if allowed
                                   else "Для документа этого типа поиск рисков в тексте не проводится.")
            removed_ids = []
            version_changes, version_risks = (await self._version_changes(previous, prev_ctx, diff, document_id,
                                                                          file_name, type_decode, use_llm=False)
                                              if previous else (None, []))
        else:
            reuse_doc = None
            if diff and prev_ctx.get("doc_id") and (diff["identical"] or diff["similarity"] >= version_diff.INCREMENTAL_SIMILARITY):
                reuse_doc = prev_ctx["doc_id"]
            chunks = split_large_text(text, max_chunk_size=LLM_CHUNK_TOKENS) or [text]
            type_first = bool(getattr(settings, "RM_EXTRACTION_PROFILES", False))
            if type_first:
                # тип — до извлечения: от него зависит профиль полей (19.11.2026); запасной тип — по имени файла,
                # а не по названию из извлечения
                type_info, type_decode = await self._doc_type(document_id, chunks, file_name, None, row, None,
                                                              fallback_doc=reuse_doc)
            extraction, extraction_meta = await self._extract(
                document_id, chunks, text, file_name, attempt, reuse_doc,
                type_info["detected_type"] if type_first else None, type_decode if type_first else None)
            if isinstance(extraction, str):
                extraction = json.loads(extraction)
            extraction = dict(extraction or {})
            raw_data, removed_ids = text_quality.verify_identifiers(extraction.get("raw_data") or {}, text)
            if reuse_doc:
                raw_data, stale = version_diff.drop_stale_evidence(raw_data, text)
                removed_ids += [f"сведение прошлой редакции, которого нет в новой: {x}" for x in stale]
            extraction["raw_data"] = text_quality.clean_value(raw_data)
            if not type_first:
                type_info, type_decode = await self._doc_type(document_id, chunks, file_name, extraction, row, None,
                                                              fallback_doc=reuse_doc)
            summary = (extraction.get("raw_data") or {}).get("summary")
            allowed = ([] if doc_kind.no_risk_by_name(file_name) or doc_kind.is_execution_document(row)
                       else doc_kind.allowed_codes(type_info["detected_type"], None,
                                                   post_award=doc_kind.is_post_award(row, type_info["detected_type"])))
            # документ исполнения / без поиска рисков по имени — без паспорта моделью (RM_LITE_EXECUTION_DOCS,
            # 25.11.2026: паспорт — 22 % времени файлов, а у актов, УПД, платёжек он пересказывает извлечение)
            lite = bool(getattr(settings, "RM_LITE_EXECUTION_DOCS", False)) and (
                doc_kind.is_execution_document(row) or doc_kind.no_risk_by_name(file_name))
            if lite:
                profile = None
                progress.note("документ исполнения — паспорт без модели (по извлечению)")
            else:
                profile = await self._cached(document_id, "document_profile",
                                             lambda: self.profiler.profile(text, file_name, type_decode, summary,
                                                                           purchase),
                                             model=self.model, fallback_doc=reuse_doc)
            blocks = (await self._law_blocks(document_id, fz, on, type_info.get("detected_type"), row, embeddings_ok)
                      if allowed else {"context": {}, "version": "", "meta": None})
            risk_context = {"detected_type": type_info.get("detected_type"), "type_decode": type_decode,
                            "summary": summary, "purchase": purchase, "law": law,
                            "norms": norms.digest(type_info.get("detected_type"), fz, on.isoformat() if on else None), **blocks["context"]}
            # DOC-001 «нет раздела» модель не ищет: она видит документ частями; раздел проверяет сервис по
            # оглавлению всего текста (doc_sections)
            model_codes = [c for c in allowed if c != "DOC-001"]
            risk_version = (f"{self.versions['risk_analysis']}:{_hash_version(model_codes)}:"
                            f"{norms.version(type_info.get('detected_type'), fz, on.isoformat() if on else None)}{blocks['version']}")
            self._risk_version = risk_version
            prev_risk = (await self._get_cached(reuse_doc, "risk_analysis", risk_version, self.model)) if reuse_doc else None
            if prev_risk is not None:
                mode = "incremental"
                risk = await self._cached(
                    document_id, "risk_analysis",
                    lambda: self._incremental_risks(prev_risk, prev_ctx["text"], text, file_name, risk_context,
                                                    model_codes),
                    compact=self.risk_analyzer.to_compact, keep=lambda r: not r.get("partial"),
                    version=risk_version, model=self.model)
            else:
                mode = "full"
                risk = await self._cached(document_id, "risk_analysis",
                                          lambda: self.risk_analyzer.analyze(text, file_name, risk_context,
                                                                             codes=model_codes),
                                          compact=self.risk_analyzer.to_compact,
                                          keep=lambda r: not r.get("partial"),
                                          version=risk_version, model=self.model)
            version_changes, version_risks = (await self._version_changes(previous, prev_ctx, diff, document_id,
                                                                          file_name, type_decode, use_llm=True)
                                              if previous else (None, []))
        if risk and risk.get("risks"):
            # правила отбора уточняются, а результат риск-анализа может быть из кэша — применяем их повторно
            from risk_monitoring.document_risk_analyzer import absence_contradicted, rejected_by_rules

            from risk_monitoring.risk_catalog import RISKS as CATALOG

            # коды, которые внешняя система считает правилом по данным ЕИС (FIN-004…008 ↔ pz_p1…p4, CTR-002 ↔ pz_p7):
            # правило точнее модели, риск модели по ним в паспорте файла не ставится (прогон 21.10.2026: FIN-005
            # «в соответствии с приложенным файлом», CTR-002 «30 дней с заключения»)
            # снимается, только если показатель посчитан для закупки по 44-ФЗ и не сработал (rule_decision): при 223-ФЗ,
            # без расчёта или при сработавшем показателе находка модели остаётся (концепция 2.9: ИИ поверх правил)
            covered = set()
            if settings.FILE_DROP_RULE_COVERED and any(CATALOG.get(r.get("code"), {}).get("indicator")
                                                       for r in risk["risks"]):
                from risk_monitoring.contract_package import rule_decision

                values = await self._rule_values(row.get("risk_monitoring_contract_id"))
                covered = {r.get("code") for r in risk["risks"]
                           if rule_decision(r.get("code"), values, fz, settings.RULE_SUSPECT_INDICATORS) == "not_fired"}
            before = len(risk["risks"])
            risk = {**risk, "risks": [r for r in risk["risks"]
                                      if not rejected_by_rules(r) and not absence_contradicted(r, text)
                                      and r.get("code") not in covered]}
            if len(risk["risks"]) < before:
                progress.note(f"правила отбора сняли рисков: {before - len(risk['risks'])}")
            from risk_monitoring.document_risk_analyzer import apply_soften

            risk = {**risk, "risks": [dict(r) for r in risk["risks"]]}
            softened = apply_soften(risk["risks"])
            if softened:
                progress.note(f"понижено до low (AI-001 без производителя, DOC-002 — возможное исключение): {softened}")
        async with progress.step("фильтр типовых формулировок") as st:
            risk, typical = await self._drop_typical(risk, document_id, row)
            st["detail"] = f"снято {len(typical)}" if typical else "типовых не найдено"
        risk_compact = self.risk_analyzer.to_compact(risk) if risk else {}
        if not print_kind:
            risk_compact = _with_service_doc001(risk_compact, text, type_info.get("detected_type"),
                                                "DOC-001" in (allowed or []))
        await self._check_law(risk_compact, fz, on.isoformat() if on else None)

        prev_codes = await self._previous_codes(previous, prev_ctx, allowed) if previous else None
        pages = len({m.group(1) for m in PAGE_MARKER_RE.finditer(text)}) or None
        ocr_used = "(OCR)" in text
        pipeline = passport.pipeline_block(STAGE, "completed", self.model, self.versions, prev_id, self.force, attempt,
                                           result="ocr_suspect" if quality["status"] == "suspect" else None)
        pipeline["models"] = {"extraction": self.extraction_model, "reasoning": self.model}
        pipeline["mode"] = mode
        if extraction_meta:
            pipeline["extraction"] = extraction_meta
        if mode != "print_form" and lite:
            pipeline["lite"] = "execution"   # паспорт без модели (RM_LITE_EXECUTION_DOCS)
        if blocks.get("meta"):
            pipeline["law_context"] = blocks["meta"]
        if getattr(self, "stats", None) is not None:
            self.stats["modes"][mode] = self.stats["modes"].get(mode, 0) + 1
        if mode == "incremental":
            pipeline["incremental"] = {k: (risk or {}).get(k) for k in ("carried_over", "found_in_changes", "changed_share")}
        ai = passport.build_file_analysis(
            file_meta=row, type_info=type_info, type_decode=type_decode, extraction=extraction, profile=profile,
            risk_compact=risk_compact, extra_risks=version_risks, similar=similar, version_changes=version_changes,
            previous_codes=prev_codes, pages=pages,
            text_chars=len(text), ocr_used=ocr_used, purchase=purchase, pipeline=pipeline, model=self.model,
            content_sha256=sha,
        )
        self._annotate(ai, quality, removed_ids, allowed, (risk or {}).get("rejected_inconsistent"))
        if typical:
            ai["risk_scope"]["typical_dropped"] = typical
        self._add_lookup(ai, file_id)
        progress.note(f"анализ готов: режим {mode}, тип {type_info.get('detected_type')}, рисков {len(ai.get('risks') or [])}")
        return await self._finalize(file_id, document_id, ai)

    async def _extract(self, document_id: int, chunks: List[str], text: str, file_name: str, attempt: int,
                       reuse_doc: Optional[int], detected_type: Optional[str] = None,
                       type_decode: Optional[str] = None) -> Tuple[Any, Dict[str, Any]]:
        """Извлечение данных документа (19.11.2026: профиль полей по типу, XML и платёжки — кодом).

        * **Платёжное поручение**, разобранное кодом полностью, — без модели (``RM_CODE_EXTRACTION``).
        * **Профиль полей** по типу (``RM_EXTRACTION_PROFILES``, :mod:`evaluate_documents.doc_profiles`): модель
          заполняет только поля, уместные для типа (у допсоглашения, акта, сертификата — без НМЦК, отчётной
          документации, места исполнения и т. п.), ответ короче. Тип известен, только если он определён до извлечения
          (``detected_type``); иначе — полная схема, как раньше.
        * **XML** (``RM_CODE_EXTRACTION``, :func:`code_extraction.is_flat_xml`): модели — только первые
          ``RM_XML_MODEL_CHUNKS`` блоков (название, описание), реквизиты — кодом по тегам поверх ответа.

        Кэш: версия извлечения + профиль (+ число блоков XML); результат полной схемы (прежние прогоны, прошлая
        редакция) тоже годится — в нём больше полей.

        Returns:
            Tuple[Any, Dict[str, Any]]: Результат извлечения (как у ``DataExtractor``) и сведения для
            ``pipeline.extraction``: ``source`` (``model`` / ``xml_code`` / ``payment_code``), ``profile``,
            ``chunks``, ``model_chunks``.
        """
        from evaluate_documents import doc_profiles
        from risk_monitoring import code_extraction

        code_on = bool(getattr(settings, "RM_CODE_EXTRACTION", False))
        meta: Dict[str, Any] = {"source": "model", "profile": "full", "chunks": len(chunks), "model_chunks": len(chunks)}
        if code_on:
            payment = code_extraction.payment_extraction(text, file_name)
            if payment is not None:
                progress.note("извлечение: платёжное поручение разобрано кодом, без модели")
                meta.update(source="payment_code", profile="payment", model_chunks=0)
                return payment, meta
        profile = None
        if detected_type and getattr(settings, "RM_EXTRACTION_PROFILES", False):
            profile = doc_profiles.profile_for(detected_type, file_name, text[:2000])
        hint = doc_profiles.profile_hint(profile, detected_type, type_decode or "") if profile else ""
        is_xml = code_on and code_extraction.is_flat_xml(file_name, text)
        parts = chunks
        if is_xml:
            parts = chunks[:max(0, int(getattr(settings, "RM_XML_MODEL_CHUNKS", 1)))]
        base = self.versions["data_extraction"]
        version = base + (f":p={profile}" if profile and profile != "full" else "") + (f":xml{len(parts)}" if is_xml else "")
        meta.update(profile=profile or "full", model_chunks=len(parts))
        result = None
        if parts:
            result = await self._cached(
                document_id, "data_extraction",
                # модель недоступна → ModelUnavailable: файл failed, повтор позже; ни одного годного ответа (пустые,
                # мусор) — ExtractionFailed: файл failed с засчитанной попыткой; последняя попытка принимает пустой
                # результат, чтобы файл не остался без паспорта. У XML реквизиты есть и без модели — без повтора
                lambda: self.extractor.extract_data_from_document(
                    parts, file_name, profile=profile, hint=hint, raise_unavailable=True,
                    raise_empty=attempt < MAX_ATTEMPTS and not is_xml),
                keep=lambda r: isinstance(r, dict) and bool(r.get("raw_data")),
                fallback_doc=reuse_doc, reuse_if=_not_looping, version=version,
                also_versions=(base,) if version != base else ())
        if is_xml:
            if isinstance(result, str):
                result = json.loads(result)
            result = code_extraction.xml_extraction(result if isinstance(result, dict) else None,
                                                    code_extraction.parse_xml(text), file_name)
            meta["source"] = "xml_code"
            progress.note(f"извлечение XML: реквизиты кодом, модели — блоков {len(parts)} из {len(chunks)}")
        return result, meta

    async def _law_blocks(self, document_id: int, fz: Any, on: Any, detected_type: Optional[str],
                          row: Dict[str, Any], embeddings_ok: bool) -> Dict[str, Any]:
        """Тексты норм на дату закупки, (223-ФЗ) положение заказчика и (44-ФЗ) нормирование заказчика для запроса
        риск-анализа (``law_context``).

        Без эмбеддингов документа, загруженных актов или при сбое — пустой блок: анализ идёт как раньше.

        Returns:
            Dict[str, Any]: ``context`` (``law_texts``, ``clause``, ``regulation``), ``version`` (добавка к версии кэша),
            ``meta`` (для ``pipeline.law_context``).
        """
        out: Dict[str, Any] = {"context": {}, "version": "", "meta": None}
        if not embeddings_ok or getattr(self, "_rag_disabled", False):
            return out
        from risk_monitoring.law_context import LawContext

        try:
            if getattr(self, "_law_ctx", None) is None:
                self._law_ctx = LawContext(self.repo.pool, self.embedding_model)
            meta: Dict[str, Any] = {"on": on.isoformat() if on else None}
            if settings.LEGAL_RAG_ENABLED:
                law = await self._law_ctx.for_document(document_id, fz, on, detected_type)
                if law:
                    out["context"]["law_texts"] = law["text"]
                    out["version"] += f":law-{law['version']}"
                    meta.update(norms=law["refs"], editions=law["editions"])
            if settings.CLAUSE_RAG_ENABLED and str(fz) == "223":
                clause = await self._law_ctx.for_clause(document_id, row.get("customer_inn"), row.get("customer_kpp"),
                                                        on, row.get("purchase_method"))
                if clause:
                    out["context"]["clause"] = clause["text"]
                    out["version"] += f":clause-{clause['hash']}"
                    meta["clause"] = {k: clause[k] for k in ("registration_number", "version", "clause_type", "points")}
            if settings.REGULATION_RAG_ENABLED and str(fz) == "44" and not getattr(self, "_reg_disabled", False):
                try:
                    reg = await self._law_ctx.for_regulation(document_id, row.get("customer_inn"), on,
                                                             getattr(self, "env", None), detected_type)
                except Exception as e:  # noqa: BLE001 — нет таблиц (миграция 020): без нормирования, нормы остаются
                    logger.info(f"Нормирование заказчика не подобрано (до конца прогона отключено): "
                                f"{type(e).__name__}: {e}")
                    self._reg_disabled = True
                    reg = None
                if reg:
                    out["context"]["regulation"] = reg["text"]
                    out["version"] += f":reg-{reg['hash']}"
                    meta["regulation"] = {"rules": reg["rules"], "fragments": reg["fragments"]}
            if out["context"]:
                out["meta"] = meta
                progress.note("в запрос добавлены " + ", ".join(
                    x for x in (f"нормы ({len(meta.get('norms') or [])})" if meta.get("norms") else "",
                                f"положение заказчика № {meta['clause']['registration_number']}" if meta.get("clause")
                                else "",
                                f"нормирование заказчика ({len(meta['regulation']['rules'])})" if meta.get("regulation")
                                else "") if x))
        except Exception as e:  # noqa: BLE001 — нет таблиц (миграции 014/015), нет связи: анализ без норм
            logger.info(f"Тексты норм для запроса не подобраны (до конца прогона отключено): {type(e).__name__}: {e}")
            self._rag_disabled = True
            return {"context": {}, "version": "", "meta": None}
        return out

    async def _check_law(self, risk_compact: Dict[str, Any], fz: Any, on: Optional[str] = None) -> None:
        """Проверка норм рисков по текстам загруженных актов (``legal_refs``): ``law_check`` у риска.

        Сбой проверки (нет таблиц до миграции 014, нет связи) не мешает анализу файла; после сбоя проверка до конца
        прогона не повторяется.
        """
        if (not settings.LEGAL_REFS_CHECK_ENABLED or not risk_compact.get("risks")
                or getattr(self, "_law_disabled", False)):
            return
        try:
            from risk_monitoring.legal_refs import LawChecker

            if getattr(self, "_law_checker", None) is None:
                self._law_checker = LawChecker(self.repo.pool)
            counts = await self._law_checker.annotate(risk_compact["risks"], fz, on)
            if counts.get("not_found") or counts.get("lost_force"):
                progress.note(f"нормы модели не найдены в тексте закона: {counts.get('not_found', 0)}, "
                              f"утратили силу: {counts.get('lost_force', 0)}")
        except Exception as e:  # noqa: BLE001
            logger.info(f"Проверка норм не выполнена (до конца прогона отключена): {type(e).__name__}: {e}")
            self._law_disabled = True

    async def _drop_typical(self, risk: Optional[Dict[str, Any]], document_id: int,
                            row: Dict[str, Any]) -> tuple:
        """Снимает риски, цитата которых — типовая формулировка многих заказчиков (``boilerplate``).

        Args:
            risk: Результат риск-анализа (формат ``DocumentRiskAnalyzer.analyze``).
            document_id: ``ai_documents.id``.
            row: Строка ``files_meta.sql`` (карточка и заказчик).

        Returns:
            tuple: ``(риск-анализ без типовых рисков, [{code, fragment, sources}])``. Сбой поиска не ломает анализ.
        """
        if not risk or not risk.get("risks") or not settings.BOILERPLATE_ENABLED:
            return risk, []
        frags = [((r.get("evidence") or {}).get("fragment") or "") for r in risk["risks"]]

        cache = self._run_cache()

        async def fetch_orgs(cards: List[int]) -> Dict[int, Any]:
            """Заказчики карточек: все — одним запросом на прогон, новые карточки — дозапросом."""
            return {int(k): v for k, v in (await cache.card_orgs(self._query, cards)).items()}

        try:
            counts = await boilerplate.typical_fragments(
                frags, embedder=self.embedder, repo=self.repo, env=self.env, document_id=document_id,
                own_card=row.get("risk_monitoring_contract_id"), own_org=row.get("organisation_id"),
                embedding_model=self.embedding_model, fetch_orgs=fetch_orgs, own_org_name=row.get("customer_name"),
                cache=cache)
        except Exception as e:  # noqa: BLE001 — без фильтра риски остаются
            logger.warning(f"Проверка типовых формулировок не выполнена (документ {document_id}): {type(e).__name__}: {e}")
            return risk, []
        need = boilerplate.min_sources()
        kept, dropped = [], []
        for r, frag in zip(risk["risks"], frags):
            n = counts.get(frag, 0)
            if n >= need:
                dropped.append({"code": r.get("code"), "fragment": frag[:200], "sources": n})
            else:
                kept.append(r)
        if not dropped:
            return risk, []
        logger.info(f"Документ {document_id}: сняты типовые формулировки — {[d['code'] for d in dropped]}")
        new = dict(risk)
        new["risks"] = kept
        new["risk_score"] = self.risk_analyzer._score(kept)
        new["risk_level"] = self.risk_analyzer._level(new["risk_score"])
        return new, dropped

    async def _previous_codes(self, previous: Dict[str, Any], prev_ctx: Optional[Dict[str, Any]],
                              allowed: List[str]) -> Optional[List[str]]:
        """Коды рисков прошлой редакции для ``risks_comparison``.

        Источники по порядку: ``ai_analysis`` прошлой редакции во внешней БД (если она проанализирована без
        рисков, ``JSON_EXTRACT`` даёт ``NULL`` — это пустой список, а не «нет данных»); сохранённый у нас результат
        (``ai_rm_results``); риск-анализ прошлой редакции из кэша сервиса.

        Returns:
            Optional[List[str]]: Коды или ``None`` (прошлая редакция не анализировалась).
        """
        codes = _json_list(previous.get("rule_ids"))
        if codes is not None:
            return codes
        if previous.get("rm_status") == "completed":
            return []
        prev_id = int(previous["id"]) if previous.get("id") else None
        stored = (getattr(self, "internal", None) or {}).get(prev_id) if prev_id else None
        if stored is None and prev_id:
            stored = (await self._internal([prev_id])).get(prev_id)
        if stored and stored.get("status") == "completed":
            # прошлая редакция проанализирована, но во внешней БД результата нет (без записи / сбой записи)
            return sorted({r.get("rule_id") for r in (stored["ai_analysis"].get("risks") or []) if r.get("rule_id")})
        doc_id = (prev_ctx or {}).get("doc_id")
        version = getattr(self, "_risk_version", None) or f"{self.versions['risk_analysis']}:{_hash_version(allowed)}"
        cached = await self._get_cached(doc_id, "risk_analysis", version, self.model) if doc_id else None
        if cached is not None:
            return sorted({r.get("code") for r in cached.get("risks") or [] if r.get("code")})
        return None

    def _superseded_analysis(self, row: Dict[str, Any], previous: Optional[Dict[str, Any]],
                             attempt: int) -> Optional[Dict[str, Any]]:
        """Паспорт без анализа для редакции, уже заменённой новой (``superseded_by``).

        Анализируются только актуальные редакции: файл прошлой редакции, пришедший в той же выгрузке, что и
        новая, получает паспорт с отметкой о замене, без скачивания и без запросов к модели. В режиме
        отладки (``force``) или при ``settings.ANALYZE_SUPERSEDED`` файл анализируется как обычно.

        Returns:
            Optional[Dict[str, Any]]: ``ai_analysis`` (``pipeline.result = superseded``) или ``None``.
        """
        lk = (getattr(self, "lookups", None) or {}).get(int(row["id"])) or {}
        sup = lk.get("superseded_by") or {}
        if not sup.get("file_id") or self.force or settings.ANALYZE_SUPERSEDED:
            return None
        from evaluate_documents.type_data_extractor import DOCUMENT_TYPE_MAPPING

        reason = (f"Редакция заменена: в версии XML {sup.get('xml_eis_version')} вместо этого файла приложен "
                  f"файл {sup['file_id']} («{sup.get('file_name')}»). Анализируется актуальная редакция.")
        pipeline = passport.pipeline_block(STAGE, "completed", self.model, self.versions,
                                           int(previous["id"]) if previous else None, self.force, attempt,
                                           result="superseded")
        ai = passport.no_text_analysis(row, reason, pipeline, None, None)
        ai["readability"] = {"status": None, "issues": [], "readability_score": None, "pages": None, "text_chars": None}
        by_name = doc_kind.type_by_name(row.get("file_name"))
        if by_name:
            ai["doc_type"] = {"detected_type": by_name, "type_decode": DOCUMENT_TYPE_MAPPING.get(by_name),
                              "confidence": None, "issues": [], "type_source": "file_name"}
        ai["superseded_by"] = sup
        ai["version_lookup"] = lk
        return ai

    def _add_lookup(self, ai: Dict[str, Any], file_id: int) -> None:
        """Дописывает в ``ai_analysis`` ход поиска версий (``version_lookup``) и ``superseded_by``.

        ``superseded_by`` — файл новой редакции, если этот файл в следующей версии XML заменён: паспорт такого
        файла описывает уже неактуальную редакцию.
        """
        lk = (getattr(self, "lookups", None) or {}).get(int(file_id))
        if not lk:
            return
        ai["version_lookup"] = lk
        if lk.get("superseded_by"):
            ai["superseded_by"] = lk["superseded_by"]

    async def _read_text(self, path: str, file_name: str, ext: str) -> Optional[str]:
        """Текст файла (:meth:`_read_text_raw`) без суррогатных символов — иначе он не кодируется в UTF-8 (хеш, БД).

        Args:
            path: Путь к скачанному файлу.
            file_name: Имя файла.
            ext: Расширение.

        Returns:
            Optional[str]: Текст.
        """
        from configs.text_clean import clean_surrogates

        text = await self._read_text_raw(path, file_name, ext)
        return clean_surrogates(text) if isinstance(text, str) else text

    async def _read_text_raw(self, path: str, file_name: str, ext: str) -> Optional[str]:
        """Текст файла: для PDF — текстовый слой и OCR только страниц-сканов (``pdf_text``), иначе ``FileReader``.

        Args:
            path: Путь к скачанному файлу.
            file_name: Имя файла.
            ext: Расширение.

        Returns:
            Optional[str]: Текст.
        """
        if ext == ".pdf":
            try:
                res = await pdf_text.read_pdf(path, file_name, getattr(self.file_reader, "ocr_processor", None))
                if res and res["text"].strip():
                    return res["text"]
            except Exception as e:  # noqa: BLE001 — переходим на общий FileReader
                logger.warning(f"pdf_text: {file_name}: {type(e).__name__}: {e}; читаю через FileReader")
        try:
            return await self.file_reader.read_file(path, file_name)
        except Exception as e:  # noqa: BLE001
            if ext != ".xlsx":
                raise
            # книга без обычных листов («Sheet name is an empty list»): текст прямо из XML листов; пусто — файл
            # получит результат «нет текста», а не ошибку при каждом запуске
            from risk_monitoring.xlsx_raw import xlsx_raw_text

            text = await asyncio.to_thread(xlsx_raw_text, path)
            logger.warning(f"{file_name}: Excel не прочитан ({type(e).__name__}: {str(e)[:200]}); "
                           f"текст из XML листов — {len(text)} символов")
            return text

    def _bad_text_analysis(self, row: Dict[str, Any], quality: Dict[str, Any], print_kind: Optional[Dict[str, Any]],
                           prev_id: Optional[int], attempt: int, sha: str) -> Dict[str, Any]:
        """``ai_analysis`` для негодного текста (сбой OCR): без запросов к модели и без рисков.

        Тип документа берётся из печатной формы или имени файла.

        Args:
            row: Строка ``files_meta.sql``.
            quality: Результат ``text_quality.assess``.
            print_kind: Вид печатной формы или ``None``.
            prev_id: id предыдущей версии файла.
            attempt: Номер попытки.
            sha: SHA-256 содержимого.

        Returns:
            Dict[str, Any]: ``ai_analysis`` (``pipeline.result = ocr_bad``).
        """
        from evaluate_documents.type_data_extractor import DOCUMENT_TYPE_MAPPING

        reason = "Текст документа распознан с ошибками, анализ ИИ не проводился: " + "; ".join(quality["issues"])
        pipeline = passport.pipeline_block(STAGE, "completed", self.model, self.versions, prev_id,
                                           self.force, attempt, result="ocr_bad")
        pipeline["models"] = {"extraction": self.extraction_model, "reasoning": self.model}
        ai = passport.no_text_analysis(row, reason, pipeline, self.model, sha)
        if print_kind:
            ai["doc_type"] = {"detected_type": print_kind["detected_type"], "type_decode": print_kind["type_decode"],
                              "confidence": 1.0, "issues": [], "type_source": "print_form", "print_form": print_kind}
        else:
            by_name = doc_kind.type_by_name(row.get("file_name"))
            if by_name:
                ai["doc_type"] = {"detected_type": by_name, "type_decode": DOCUMENT_TYPE_MAPPING.get(by_name),
                                  "confidence": None, "issues": [], "type_source": "file_name"}
        ai["readability"]["text_quality"] = {k: quality[k] for k in ("status", "loops", "loop_share", "letters")}
        return ai

    @staticmethod
    def _annotate(ai: Dict[str, Any], quality: Dict[str, Any], removed_ids: List[str], allowed: List[str],
                  rejected: Optional[int]) -> None:
        """Дописывает в ``ai_analysis`` результаты контроля качества: текст, реквизиты, отбор рисков.

        Args:
            ai: ``ai_analysis`` файла (меняется на месте).
            quality: Результат ``text_quality.assess``.
            removed_ids: Снятые реквизиты, которых нет в тексте.
            allowed: Коды рисков, которые искались в документе.
            rejected: Сколько рисков модели отброшено как противоречивые.
        """
        rd = ai.setdefault("readability", {})
        noise = "не предоставила явную оценку"
        rd["issues"] = [i for i in (rd.get("issues") or []) if noise not in str(i)] + quality["issues"]
        rd["text_quality"] = {k: quality[k] for k in ("status", "loops", "loop_share", "letters")}
        if removed_ids:
            ai["raw_data_issues"] = [f"Снят реквизит, которого нет в тексте: {x}" for x in removed_ids]
        ai["risk_scope"] = {"allowed_codes": allowed, "rejected_inconsistent": rejected or 0}

    async def _volumes(self, row: Dict[str, Any], volume: Tuple[str, int, str]) -> List[Dict[str, Any]]:
        """Тома того же многотомного архива закупки (с адресами из ``files_meta.sql``)."""
        from risk_monitoring import archive_volumes

        card = row.get("risk_monitoring_contract_id")
        if card is None:
            return [row]
        found = await self._query("files_volumes.sql", head=[int(card), volume[2]])
        vols = archive_volumes.siblings(found, volume[0])
        meta = {int(r["id"]): r for r in await self.fetch_files_meta([int(v["id"]) for v in vols])} if vols else {}
        return [meta.get(int(v["id"]), v) for v in vols] or [row]

    async def _download_volumes(self, row: Dict[str, Any], vols: List[Dict[str, Any]]) -> Tuple[Optional[str], str]:
        """Скачивает все тома в одну папку под их именами (так архиватор находит следующий том).

        Returns:
            Tuple[Optional[str], str]: Путь к первому тому и папка (удаляется после чтения).
        """
        folder = tempfile.mkdtemp(prefix="rm_volumes_")
        first = None
        for v in vols:
            name = os.path.basename(v.get("file_name") or f"volume_{v['id']}")
            res = await self.parser._download_http_file(url=v.get("url") or v.get("source_url"), procurement_id=None,
                                                         source="risk_monitoring", original_filename=name)
            if not res or res.get("status") != "success":
                logger.warning(f"Том {name} (файл {v['id']}) не скачан: {(res or {}).get('error')}")
                continue
            dest = os.path.join(folder, name)
            shutil.move(res["file_path"], dest)
            if int(v["id"]) == int(row["id"]):
                first = dest
        return first, folder

    def _volume_analysis(self, row: Dict[str, Any], previous: Optional[Dict[str, Any]], attempt: int,
                         vols: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Паспорт тома 2+ многотомного архива: без анализа, со ссылкой на первый том."""
        first = vols[0] if vols else {}
        reason = (f"Том многотомного архива: содержимое анализируется вместе с остальными томами в первом томе — "
                  f"файл {first.get('id')} («{first.get('file_name')}»).")
        pipeline = passport.pipeline_block(STAGE, "completed", None, self.versions,
                                           int(previous["id"]) if previous else None, self.force, attempt,
                                           result="archive_volume")
        ai = passport.no_text_analysis(row, reason, pipeline, None, None)
        ai["archive_volume"] = {"first_file_id": first.get("id"), "first_file_name": first.get("file_name"),
                                "volumes": [{"file_id": v.get("id"), "file_name": v.get("file_name")} for v in vols]}
        return ai

    async def _load_with_fallback(self, file_id: int, row: Dict[str, Any], file_name: str, **kw: Any):
        """:meth:`_load_document` по ``url`` строки; если файл из хранилища внешней системы (``path``) не скачался —
        повтор по ссылке ЕИС (``source_url``).

        06.11.2026: хранилище отвечало 403 на все файлы пачки (88 из 88), хотя у файлов есть ссылка ЕИС. В ошибке —
        откуда скачивали (хранилище или ЕИС, хост без пути): по одному коду 403 источник не понять.
        """
        url, source_url = row["url"], row.get("source_url")
        card_id = row.get("risk_monitoring_contract_id")
        alternative = not kw.get("local_path") and source_url and source_url != url
        try:
            # повреждённый файл без другого источника — результат «нет текста» (повтор ничего не даст)
            return await self._load_document(file_id, url, file_name, card_id=card_id, broken_ok=not alternative, **kw)
        except FileUnavailable as e:
            first = f"{e} ({_source_label(url, source_url)})"
            if not alternative:
                raise type(e)(first) from None   # SourceBlocked остаётся SourceBlocked
            logger.warning(f"Файл {file_id}: {first} — скачиваем по ссылке ЕИС")
        except BrokenFile as e:
            # копия в хранилище бывает обрезанной («EOF marker not found») — файл из ЕИС может быть целым
            first = f"{e} ({_source_label(url, source_url)})"
            logger.warning(f"Файл {file_id}: файл повреждён ({first}) — скачиваем по ссылке ЕИС")
        try:
            return await self._load_document(file_id, source_url, file_name, card_id=card_id, broken_ok=True)
        except FileUnavailable as e:
            # SourceBlocked остаётся SourceBlocked: попытка не засчитывается
            raise type(e)(f"{first}; ЕИС: {e} ({_source_label(source_url, source_url)})") from None

    async def _load_document(self, file_id: int, url: str, file_name: str, card_id: Optional[int] = None,
                             local_path: Optional[str] = None, broken_ok: bool = True):
        """Скачивает файл, находит или создаёт документ по хэшу содержимого и связывает его с файлом.

        Args:
            file_id: id внешнего файла.
            url: Ссылка на файл (хранилище внешней системы или ЕИС).
            file_name: Имя файла.
            card_id: ``risk_monitoring_contracts.id`` — карточка закупки (срок хранения ссылки).
            local_path: Уже скачанный файл (первый том многотомного архива рядом с остальными томами) — без
                скачивания; файл не удаляется (его папку удаляет вызывающий).
            broken_ok: Повреждённый файл (:class:`~configs.file_reader.BrokenFile`) — документ «нет текста»
                (``False`` — исключение: вызывающий попробует другой источник).

        Текст с признаками сбоя OCR (циклы повторов) сохраняется со статусом ``suspect``: при обычном
        прогоне он берётся из кэша, при отладочном (``force``) файл читается заново.

        Returns:
            tuple: ``(document_id, text | None, sha256, size)``; ``text = None`` — текст не извлечён.

        Raises:
            FileUnavailable: Файл не скачался.
        """
        if local_path:
            res = {"status": "success", "file_path": local_path, "keep": True}
        else:
            if _is_eis(url) and _eis_pause_left() > 0:
                # после блокировки ЕИС не дёргаем: каждый запрос продлевал бы блокировку
                raise SourceBlocked(f"скачивание из ЕИС приостановлено после блокировки, ещё "
                                    f"{_eis_pause_left() / 60:.0f} мин")
            res = await self.parser._download_http_file(url=url, procurement_id=None, source="risk_monitoring",
                                                         original_filename=file_name)
        if not res or res.get("status") != "success":
            if (res or {}).get("blocked"):
                _pause_eis()
                raise SourceBlocked(res.get("error") or "ЕИС: подозрительная активность")
            raise FileUnavailable((res or {}).get("error", "неизвестная ошибка скачивания"))
        tmp_path = res["file_path"]
        try:
            page = None if local_path else html_instead_of_file(tmp_path, file_name)
            if page is not None:
                # 06.12.2026: «Эксп 4012 377.pdf», «фнкц.pdf» (7 КБ) — внутри HTML-страница, а не PDF; раньше
                # записывались «нет текста» как обработанные. Это неудачное скачивание: другой источник / повтор
                if "подозрительная активность" in page["text"]:
                    _pause_eis()
                    raise SourceBlocked("ЕИС вернул страницу «подозрительная активность» вместо файла")
                raise FileUnavailable(f"вместо файла получена веб-страница «{page['title'] or 'без заголовка'}»")
            sha = sha256_file(tmp_path)
            size = os.path.getsize(tmp_path)
            ext = file_ext(file_name, res.get("file_extension"), tmp_path)
            if os.path.splitext(file_name or "")[1].lower() != ext:
                # имя без расширения («… (версия 1, док. 1781…0006)» у печатных форм): читатель берёт формат по
                # имени, поэтому передаём имя с настоящим расширением (30.10.2026: «Неподдерживаемый формат»)
                file_name = f"{file_name}{ext}"
            progress.note(f"файл скачан: {size / 1024:.0f} КБ, {ext}")
            doc = await self.repo.get_document_by_sha(sha)
            reuse = doc and doc["text"] and not self.recompute and (
                doc["ocr_status"] == "done" or (doc["ocr_status"] == "suspect" and not self.force))
            if reuse:
                document_id, text = doc["id"], doc["text"]
                progress.note(f"текст взят из общего документа {document_id} (файл уже читался)")
            else:
                broken = None
                try:
                    async with progress.step(f"чтение текста ({ext}{', распознавание сканов' if ext == '.pdf' else ''})"):
                        text = await self._read_text(tmp_path, file_name, ext)
                except BrokenFile as e:
                    if not broken_ok:
                        raise
                    # файл повреждён (PDF без trailer / xref): не ошибка анализа с повторами и трассировкой, а
                    # документ без текста — повторное чтение того же файла ничего не даст
                    broken, text = str(e), None
                if text and OCR_ERROR_RE.search(text):
                    # Модель OCR была недоступна (перезапуск, 404/5xx) — часть страниц потеряна. Такой текст
                    # не сохраняем и не анализируем: файл получит pipeline.status = failed и будет взят повторно.
                    raise RuntimeError("OCR: часть страниц не распознана — модель распознавания была недоступна")
                if not text or not text.strip() or NO_TEXT_MARK in text:
                    document_id = await self.repo.upsert_document(
                        sha, None, ext, size, None, ocr_status="failed",
                        ocr_error=f"Файл повреждён: {broken}"[:500] if broken else "Не удалось извлечь текст")
                    await self.repo.link_file(self.env, file_id, document_id, card_id=_card(card_id))
                    return document_id, None, sha, size
                text_sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
                # «suspect» — текст с циклами OCR: в режиме отладки (force) файл будет прочитан заново
                status = "done" if text_quality.assess(text)["status"] == "ok" else "suspect"
                # способ чтения — общий документ с экспертизами (knowledge_store.documents.READER_*)
                reader = "rm_pdf_text" if ext == ".pdf" else "file_reader"
                document_id = await self.repo.upsert_document(sha, text_sha, ext, size, text, ocr_status=status,
                                                              reader=reader)
            await self.repo.link_file(self.env, file_id, document_id, card_id=_card(card_id))
            return document_id, text, sha, size
        finally:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)

    async def _cached(self, document_id: int, analysis_type: str, produce: Callable[[], Awaitable[Any]],
                      compact: Optional[Callable[[Any], Any]] = None,
                      keep: Optional[Callable[[Any], bool]] = None, version_key: Optional[str] = None,
                      version: Optional[str] = None, model: Optional[str] = None,
                      fallback_doc: Optional[int] = None, reuse_if: Optional[Callable[[Any], bool]] = None,
                      also_versions: Sequence[str] = ()) -> Any:
        """Результат анализа из кэша ``ai_document_analysis`` или новый (с сохранением).

        ``fallback_doc`` — документ прошлой редакции: при анализе изменений его результат (если он есть
        для той же версии промпта и модели) берётся вместо нового запроса к модели и сохраняется для
        текущего документа.

        Args:
            document_id: ``ai_documents.id``.
            analysis_type: Тип анализа (ключ кэша).
            produce: Корутина-фабрика нового результата.
            compact: Функция компактного вида (по умолчанию — сам результат).
            keep: Условие сохранения в кэш (например, не кэшировать неполный риск-анализ).
            version_key: Ключ версии промпта в ``self.versions`` (по умолчанию — ``analysis_type``).
            version: Явная версия (например, версия промпта + набор допустимых кодов).
            model: Модель, выполняющая анализ (ключ кэша; по умолчанию — модель извлечения).
            fallback_doc: ``ai_documents.id`` прошлой редакции (анализ изменений).
            reuse_if: Условие, при котором результат из кэша годен (например, извлечение без зацикливания модели);
                иначе анализ выполняется заново.
            also_versions: Другие версии, чей результат тоже годится (извлечение по профилю: результат полной схемы —
                надмножество полей), для текущего документа и прошлой редакции; сохраняется под ``version``.

        Returns:
            Any: Результат (``None``, если анализ не дал результата).

        Один и тот же документ (``ai_documents`` по SHA-256) в двух файлах одной волны: шаг выполняется под замком
        ``(документ, тип, версия)`` — второй файл ждёт первый и берёт его результат из кэша, а не запрашивает
        модель параллельно (24.11.2026: два файла «ДС1 0373100029525000624.doc» — 364 + 332 с).
        """
        version = version or self.versions[version_key or analysis_type]
        model = model or self.extraction_model
        if document_id:
            key = (document_id, analysis_type, version, model)
            # замки — на текущий цикл событий (анализатор может пережить asyncio.run: замок чужого цикла не годится)
            loop = asyncio.get_running_loop()
            if self.__dict__.get("_cache_locks_loop") is not loop:
                self._cache_locks_loop, self._cache_locks = loop, {}
            lock = self._cache_locks.setdefault(key, asyncio.Lock())
            async with lock:
                # при force (recompute) кэш не читается — результат, полученный в этом запуске, второй файл берёт
                # отсюда, иначе он пересчитал бы его после ожидания (дольше, чем параллельно)
                memo = self.__dict__.setdefault("_produced", {}) if self.recompute else None
                if memo is not None and key in memo:
                    return memo[key]
                result = await self._cached_unlocked(document_id, analysis_type, produce, compact, keep, version,
                                                     model, fallback_doc, reuse_if, also_versions)
                if memo is not None and result is not None:
                    memo[key] = result
                return result
        return await self._cached_unlocked(document_id, analysis_type, produce, compact, keep, version, model,
                                           fallback_doc, reuse_if, also_versions)

    async def _cached_unlocked(self, document_id: Any, analysis_type: str, produce: Callable[[], Awaitable[Any]],
                               compact: Optional[Callable[[Any], Any]], keep: Optional[Callable[[Any], bool]],
                               version: str, model: str, fallback_doc: Optional[int],
                               reuse_if: Optional[Callable[[Any], bool]], also_versions: Sequence[str]) -> Any:
        """Тело :meth:`_cached` (версия и модель уже определены): кэш → прошлая редакция → модель → сохранение."""
        title = progress.analysis_title(analysis_type)
        if not self.recompute:
            cached = await self.repo.get_analysis(document_id, analysis_type, version, model)
            if cached and (reuse_if is None or reuse_if(cached["result"])):
                progress.note(f"{title}: из кэша")
                return cached["result"]
            for alt in also_versions:
                other = await self.repo.get_analysis(document_id, analysis_type, alt, model)
                if other and (reuse_if is None or reuse_if(other["result"])):
                    progress.note(f"{title}: из кэша (полная схема)")
                    return other["result"]
            if cached:
                progress.note(f"{title}: результат в кэше негоден (зацикливание модели или не тот формат) — выполняю заново")
        result = None
        stats = getattr(self, "stats", None)
        if fallback_doc and not self.recompute:
            result = await self._get_cached(fallback_doc, analysis_type, version, model)
            for alt in also_versions:
                if result is None:
                    result = await self._get_cached(fallback_doc, analysis_type, alt, model)
            if result is not None and reuse_if is not None and not reuse_if(result):
                result = None   # результат прошлой редакции негоден так же, как негодный кэш текущей
            if result is not None:
                progress.note(f"{title}: взято из прошлой редакции (текст почти не изменился)")
            if result is not None and stats is not None:
                stats["reused_previous"][analysis_type.split(":")[0]] = stats["reused_previous"].get(analysis_type.split(":")[0], 0) + 1
        if result is None:
            if stats is not None:
                stats["produced"][analysis_type.split(":")[0]] = stats["produced"].get(analysis_type.split(":")[0], 0) + 1
            async with progress.step(f"{title}: запрос к модели {model}"):
                result = await produce()
        if result and (keep is None or keep(result)):
            await self.repo.save_analysis(document_id, analysis_type, version, model, result,
                                          compact(result) if compact else result,
                                          result.get("confidence") if isinstance(result, dict) and isinstance(result.get("confidence"), (int, float)) else None)
        return result

    async def _get_cached(self, document_id: Optional[int], analysis_type: str, version: str, model: str) -> Any:
        """Результат анализа документа из кэша или ``None``."""
        if not document_id:
            return None
        cached = await self.repo.get_analysis(document_id, analysis_type, version, model)
        return cached["result"] if cached else None

    async def _doc_type(self, document_id: int, chunks: List[str], file_name: str,
                        extraction: Optional[Dict[str, Any]], row: Dict[str, Any],
                        print_kind: Optional[Dict[str, Any]] = None, fallback_doc: Optional[int] = None):
        """Тип документа (``doc_kind``).

        * печатная форма ЕИС — по тегу XML-источника, без запроса к модели;
        * иначе ``TypeDetector`` по первому чанку с подсказкой по имени файла: если детектор не уверен
          (< 0,85) и расходится с именем, берётся тип по имени («Обоснование НМЦК.pdf»);
        * проект контракта в составе извещения (владелец не контракт) приводится к ``docProjContractFiles``.

        Returns:
            tuple: ``(type_info, type_decode)``; в ``type_info`` — ``type_source`` и ``print_form``.
        """
        from evaluate_documents.type_data_extractor import ALLOWED_DOC_TYPES, DOCUMENT_TYPE_MAPPING

        if print_kind:
            info = {"detected_type": print_kind["detected_type"], "confidence": 1.0, "issues": [],
                    "key_indicators": [], "type_source": "print_form", "print_form": print_kind}
            return info, print_kind["type_decode"]

        # в кэше бывают не-словари (список, строка, число — ответ модели до проверки as_type_result): такой
        # результат негоден — тип определяется заново, а не роняет анализ файла при каждом повторе
        info = await self._cached(document_id, "doc_type",
                                  lambda: self.type_detector.detect_document_type(content=chunks[0], filename=file_name),
                                  model=self.extraction_model, fallback_doc=fallback_doc,
                                  keep=lambda r: isinstance(r, dict), reuse_if=lambda r: isinstance(r, dict))
        info = dict(info) if isinstance(info, dict) else {}
        name = ((extraction or {}).get("raw_data") or {}).get("document_name") or ""
        if isinstance(name, dict):
            name = name.get("value") or ""
        fallback = self.type_detector.detect_document_type_by_name(name or file_name) or "docDopMaterialsFiles"
        detected, source = doc_kind.resolve_type(info, doc_kind.type_by_name(file_name), ALLOWED_DOC_TYPES, fallback)
        if (row.get("owner_type") or "") != "contract" and detected in CONTRACT_DOC_TYPES:
            detected = "docProjContractFiles"
        if source == "file_name" and info.get("detected_type") and info.get("detected_type") != detected:
            info.setdefault("issues", []).append(
                f"Модель определила тип «{info.get('detected_type')}» (уверенность {info.get('confidence')}), "
                f"принят тип по имени файла")
        info["detected_type"] = detected
        info["type_source"] = source
        return info, DOCUMENT_TYPE_MAPPING.get(detected)

    async def _load_previous(self, previous: Dict[str, Any], sha: str, file_name: str) -> Dict[str, Any]:
        """Текст прошлой редакции: из ``ai_documents`` (если она анализировалась), иначе файл скачивается и читается.

        Args:
            previous: Строка предыдущей версии файла.
            sha: SHA-256 текущего файла.
            file_name: Имя файла.

        Returns:
            Dict[str, Any]: ``base`` (поля ``version_changes``), ``doc_id``, ``text`` (``None`` — нет текста),
            ``identical`` (тот же файл), ``error``.
        """
        prev_id = int(previous["id"])
        base = {"previous_file_id": prev_id, "previous_eis_version": previous.get("eis_version"),
                "matched_by": previous.get("match"), "previous_xml_id": previous.get("previous_xml_id")}
        out: Dict[str, Any] = {"base": base, "doc_id": None, "text": None, "identical": False, "error": None}
        if previous.get("content_sha256") and previous["content_sha256"] == sha:
            out["identical"] = True
            return out
        link = await self.repo.get_link(self.env, prev_id)
        doc = None
        if link:
            out["doc_id"] = link["document_id"]
            if link["content_sha256"] == sha:
                out["identical"] = True
                return out
            doc = await self.repo.get_document(link["document_id"])
            out["text"] = doc["text"] if doc else None
        purged = bool(link) and out["text"] is None and bool(doc and doc.get("text_purged_at"))
        failed = self.__dict__.setdefault("_prev_failed", {})   # id прошлой редакции → ошибка (на прогон)
        if (not link or purged) and previous.get("url") and prev_id in failed:
            # уже не скачалась в этом прогоне (18.11.2026: одна и та же редакция 972335 — для десятков печатных
            # форм подряд, каждый раз 403) — не скачиваем снова
            out["error"] = failed[prev_id]
        elif (not link or purged) and previous.get("url"):
            # связи нет или текст прошлой редакции очищен по сроку хранения — читаем файл заново
            try:
                doc_id, prev_text, prev_sha, _ = await self._load_document(prev_id, previous["url"],
                                                                           previous.get("file_name") or file_name)
                out.update(doc_id=doc_id, text=prev_text, identical=prev_sha == sha)
            except FileUnavailable as e:
                out["error"] = failed[prev_id] = f"Предыдущая версия недоступна: {e}"
        if out["text"] is None and not out["identical"] and not out["error"]:
            out["error"] = "Нет текста предыдущей версии"
        return out

    async def _version_changes(self, previous: Dict[str, Any], prev_ctx: Dict[str, Any], diff: Optional[Dict[str, Any]],
                               document_id: int, file_name: str, type_decode: Optional[str], use_llm: bool = True):
        """Сравнение с прошлой редакцией: текстовый diff + смысловой diff модели + риски DOC-011 / DOC-012 / AI-004.

        Для печатных форм (``use_llm=False``) — только текстовый diff: изменения разбирает анализ XML-события.

        Returns:
            tuple: ``(version_changes, risks)``.
        """
        base = prev_ctx["base"]
        if prev_ctx.get("identical") or (diff and diff["identical"]):
            return {**base, "identical": True, "similarity": 1.0}, []
        if prev_ctx.get("error") or diff is None:
            return {**base, "error": prev_ctx.get("error") or "Нет текста предыдущей версии"}, []
        result = {**base, "identical": False, "similarity": diff["similarity"], "stats": diff["stats"],
                  "fragments_total": diff.get("fragments_total", 0)}
        llm = None
        if use_llm:
            try:
                llm = await self._cached(document_id, f"version_diff:{prev_ctx.get('doc_id')}",
                                         lambda: self.differ.analyze(diff, file_name, type_decode),
                                         version_key="version_diff", model=self.model)
            except Exception as e:  # noqa: BLE001 — без смыслового diff остаётся текстовый
                logger.error(f"Смысловое сравнение редакций файла не удалось: {e}")
        if llm:
            result.update({"summary": llm.get("summary"), "risk_relevant": bool(llm.get("risk_relevant")),
                           "changes": llm.get("changes") or []})
        else:
            result["fragments"] = diff["fragments"][:10]
        return result, version_diff.version_risks(llm, int(previous["id"]), diff.get("similarity"))

    async def _incremental_risks(self, prev_risk: Dict[str, Any], prev_text: str, text: str, file_name: str,
                                 context: Dict[str, Any], allowed: List[str]) -> Dict[str, Any]:
        """Риски новой редакции по изменениям: перенос рисков с сохранившимися цитатами + поиск в изменённых абзацах.

        Args:
            prev_risk: Полный риск-анализ прошлой редакции.
            prev_text: Текст прошлой редакции.
            text: Текст новой редакции.
            file_name: Имя файла.
            context: Контекст риск-анализа.
            allowed: Допустимые коды.

        Returns:
            Dict[str, Any]: Результат в формате ``DocumentRiskAnalyzer.analyze`` (``incremental = True``).
        """
        kept, dropped = self.risk_analyzer.carry_over(prev_risk, text)
        changed = version_diff.changed_text(prev_text, text)
        fresh = None
        if len(changed["text"]) > version_diff.MAX_CHANGED_CHARS:
            # изменений слишком много — анализируем документ целиком, перенос не нужен
            kept, dropped = [], list((prev_risk or {}).get("risks") or [])
            fresh = await self.risk_analyzer.analyze(text, file_name, context, codes=allowed)
        elif changed["text"].strip() and allowed:
            ctx = {**context, "note": "Передан не весь документ, а только изменённые в новой редакции абзацы "
                                      "(с соседними абзацами для контекста)"}
            fresh = await self.risk_analyzer.analyze(changed["text"], file_name, ctx, codes=allowed)
        result = self.risk_analyzer.merge_results(kept, fresh, allowed)
        result["changed_share"] = changed["share"]
        result["not_found_in_new_version"] = [r.get("code") for r in dropped]
        logger.info(f"{file_name}: анализ изменений — перенесено {len(kept)}, снято {len(dropped)}, "
                    f"найдено в изменениях {result['found_in_changes']} (изменено {changed['share']:.0%})")
        return result

    # --------------------------------------------------------------- эмбеддинги

    async def _ensure_embeddings(self, document_id: int, text: str) -> bool:
        """Есть ли у документа эмбеддинги (уже были или посчитаны сейчас). Сбой не ломает анализ."""
        from configs.embedding_client import EmbeddingError
        from configs.utils import split_large_text

        if not self.recompute and await self.repo.has_chunks(document_id, self.embedding_model):
            return True
        chunks = split_large_text(text, max_chunk_size=EMBED_CHUNK_TOKENS)
        if not chunks:
            return False
        try:
            embs = await self.embedder.get_embeddings(chunks, strict=True)
        except EmbeddingError as e:
            logger.warning(f"Эмбеддинги не получены для document_id={document_id}: {e}")
            return False
        try:
            await self.repo.save_chunks(document_id, chunks, embs.tolist(), self.embedding_model)
        except Exception as e:  # noqa: BLE001 — гонка с другим воркером (старый код без блокировки, другой сервис)
            if "ai_document_chunks_doc_chunker_model_no_key" in str(e) or "UniqueViolation" in type(e).__name__:
                logger.info(f"Чанки document_id={document_id} уже записал другой воркер: используются они")
                return await self.repo.has_chunks(document_id, self.embedding_model)
            raise
        return True

    async def _find_similar(self, document_id: int) -> List[Dict[str, Any]]:
        """Похожие документы по эмбеддингам + точные дубли по тексту (с признаком почти-копии)."""
        try:
            similar = await self.repo.find_similar_documents(
                document_id, self.embedding_model, self.env, min_similarity=SIMILAR_MIN_SIMILARITY, limit=SIMILAR_LIMIT)
            exact = set(await self.repo.find_text_duplicates(document_id))
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Поиск похожих документов не удался для document_id={document_id}: {e}")
            return []
        for s in similar:
            s["near_duplicate"] = s["coverage"] >= NEAR_DUPLICATE_COVERAGE and s["avg_similarity"] >= NEAR_DUPLICATE_AVG_SIM
            s["exact_text_duplicate"] = s["document_id"] in exact
        known = {s["document_id"] for s in similar}
        for d in exact - known:
            similar.append({"document_id": d, "external_file_ids": [], "coverage": 1.0, "avg_similarity": 1.0,
                            "max_similarity": 1.0, "near_duplicate": True, "exact_text_duplicate": True})
        return similar

    # ------------------------------------------------------------------ запись

    async def _finalize(self, file_id: int, document_id: Optional[int], ai_analysis: Dict[str, Any]) -> Dict[str, Any]:
        """Записывает ``ai_analysis`` во внешнюю БД (если включено) и возвращает итог по файлу."""
        response = {"file_id": file_id, "document_id": document_id, "status": "done",
                    "pushed": False, "ai_analysis": ai_analysis}
        timings = self._timings_block()
        if timings and isinstance(ai_analysis.get("pipeline"), dict):
            ai_analysis["pipeline"]["timings"] = timings
        if self.push_results:
            try:
                async with progress.step("запись результата во внешнюю БД"):
                    await self.risk_api.patch_ai_analysis(EXTERNAL_TABLE, file_id, ai_analysis)
                response["pushed"] = True
            except Exception as e:  # noqa: BLE001 — результат сохранён у нас, следующий запуск дозапишет без LLM
                logger.error(f"Не удалось записать ai_analysis файла {file_id}: {e}")
                response["push_error"] = str(e)
        async with progress.step("сохранение результата во внутренней БД"):
            await self._save_internal(file_id, ai_analysis, response["pushed"], response.get("push_error"))
        return response

    async def _save_internal(self, file_id: int, ai: Dict[str, Any], pushed: bool, error: Optional[str]) -> None:
        """Сохраняет ``ai_analysis`` файла во внутренней БД (``ai_rm_results``); сбой не ломает анализ."""
        if not hasattr(getattr(self, "repo", None), "save_rm_result"):
            return
        try:
            await self.repo.save_rm_result(self.env, "file", file_id, ai, pushed, error)
        except Exception as e:  # noqa: BLE001 — например, до миграции 009
            logger.warning(f"Результат файла {file_id} не сохранён во внутренней БД: {type(e).__name__}: {e}")

    async def _internal(self, ids: List[int]) -> Dict[int, Dict[str, Any]]:
        """Сохранённые у нас результаты файлов (``ai_rm_results``); пустой словарь, если таблицы нет."""
        if not ids or not hasattr(getattr(self, "repo", None), "get_rm_results"):
            return {}
        try:
            return await self.repo.get_rm_results(self.env, "file", ids)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Внутренние результаты файлов не получены: {type(e).__name__}: {e}")
            return {}
