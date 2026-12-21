"""Celery-задачи риск-мониторинга (очередь ``risk_monitoring``, отдельный воркер)."""
import asyncio
import contextlib
from typing import Any, Dict, List, Optional, Tuple

from celery_app import celery_app
from configs.logger import get_logger

logger = get_logger(__name__)


def _summary(results: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Счётчики результатов по статусам."""
    counts: Dict[str, int] = {}
    for r in results:
        counts[r.get("status", "unknown")] = counts.get(r.get("status", "unknown"), 0) + 1
    counts["pushed"] = sum(1 for r in results if r.get("pushed"))
    return counts


def _llm_summary(before: Dict[str, int], stats: Dict[str, Any]) -> Dict[str, Any]:
    """Сводка нагрузки на модель: запросы ``call_llm`` за задачу и статистика анализатора."""
    from risk_monitoring.llm_json import CALLS

    return {"requests": CALLS["requests"] - before["requests"], "failed": CALLS["failed"] - before["failed"], **(stats or {})}


PULSE_SECONDS = 60   # как часто задача пишет в журнал, что она жива и чем занята


async def _pulsed(coro: Any, name: str, task_id: str) -> Any:
    """Выполняет корутину задачи и раз в ``PULSE_SECONDS`` пишет в журнал «пульс».

    Пульс показывает, что задача жива, даже когда долгий запрос к модели не пишет ничего: сколько она идёт, сколько
    запросов к модели сделано, сколько выполняется сейчас, сколько сбоев и прерываний по пределу времени, и какие этапы
    идут прямо сейчас и как долго («Файл 2805 «ТЗ.docx»: анализ рисков: запрос к модели 340 с»; ``progress``).
    """
    import time

    from risk_monitoring import progress
    from risk_monitoring.llm_json import CALLS

    start, before = time.monotonic(), dict(CALLS)

    async def pulse() -> None:
        """Пишет пульс, пока задача не завершится."""
        while True:
            await asyncio.sleep(PULSE_SECONDS)
            logger.info(f"{name}[{task_id}]: идёт {time.monotonic() - start:.0f} с; запросов к модели "
                        f"{CALLS['requests'] - before.get('requests', 0)}, сейчас выполняется {CALLS.get('inflight', 0)}, "
                        f"сбоев {CALLS['failed'] - before.get('failed', 0)}, прервано по времени "
                        f"{CALLS.get('deadline', 0) - before.get('deadline', 0)}, оборвано зацикливаний "
                        f"{CALLS.get('loop_cut', 0) - before.get('loop_cut', 0)}"
                        + ("; сейчас: " + "; ".join(progress.active()) if progress.active() else ""))

    beat = asyncio.ensure_future(pulse())
    try:
        return await coro
    finally:
        beat.cancel()


def _strip(results: List[Dict[str, Any]], include_analysis: bool) -> List[Dict[str, Any]]:
    """Убирает ``ai_analysis`` из ответа задачи (он уже записан во внешнюю БД), если не просили вернуть."""
    if include_analysis:
        return results
    return [{k: v for k, v in r.items() if k != "ai_analysis"} for r in results]


@celery_app.task(bind=True, name="rm_analyze_files_task", soft_time_limit=10500, time_limit=10800)
def rm_analyze_files_task(self, file_ids: List[int], environment: str, force: bool = False, recompute: bool = False,
                          push: bool = True, include_analysis: bool = False,
                          retry_unavailable: bool = False) -> Dict[str, Any]:
    """Анализ файлов ``risk_monitoring_files`` и запись AI-паспорта.

    Args:
        file_ids: id файлов.
        environment: Окружение внешней системы.
        force: Повторный анализ уже проанализированных (режим отладки).
        recompute: Игнорировать кэш LLM (режим отладки).
        push: Записывать результат во внешнюю БД.
        include_analysis: Вернуть ``ai_analysis`` в результате задачи.
        retry_unavailable: Файлы, исчерпавшие попытки из-за недоступности (``download_failed``), — ещё одна попытка.

    Returns:
        Dict[str, Any]: ``summary`` (счётчики) и ``results`` по файлам.
    """
    from celery_app import already_succeeded

    if already_succeeded(self):
        return self.AsyncResult(self.request.id).result
    from configs.ai_repo import AIRepo
    from configs.http_client_manager import HTTPClientManager
    from risk_monitoring.ai_file_analyzer import AIFileAnalyzer

    from risk_monitoring.llm_json import CALLS

    before = dict(CALLS)
    stats: Dict[str, Any] = {}

    async def run() -> List[Dict[str, Any]]:
        """Создаёт HTTP-менеджер и пул Postgres внутри event loop задачи и запускает анализ."""
        async with HTTPClientManager(timeout=180.0) as mgr, AIRepo() as repo:
            analyzer = AIFileAnalyzer(mgr, environment, repo, push_results=push, force=force, recompute=recompute,
                                      retry_unavailable=retry_unavailable)
            try:
                return await analyzer.analyze_ids(file_ids)
            finally:
                stats.update(analyzer.stats)

    results = asyncio.run(_pulsed(run(), self.name, self.request.id))
    summary = _summary(results)
    summary["llm"] = _llm_summary(before, stats)
    logger.info(f"Риск-мониторинг, файлы: {summary}")
    return {"summary": summary, "results": _strip(results, include_analysis)}


@celery_app.task(bind=True, name="rm_retry_unavailable_task", soft_time_limit=10500, time_limit=10800)
def rm_retry_unavailable_task(self, environment: str, since: str, limit: int = 2000,
                              analyze_contracts: bool = True) -> Dict[str, Any]:
    """Повтор файлов, не скачавшихся с даты ``since`` (``pipeline.error = download_failed …``), и пересчёт их закупок.

    19.12.2026: хранилище портала отдавало 403 на часть файлов ЕИС (/storage/eis-answers/contract-files…) как минимум
    с 09.12; файлы, исчерпавшие ``MAX_ATTEMPTS``, сами больше не брались. Здесь им даётся ещё одна попытка
    (``retry_unavailable``); готовые анализы не трогаются. Закупки файлов, которые проанализировались, пересчитываются
    без ``force``: анализ закупки повторится, только если её входные данные изменились.

    Args:
        environment: Окружение внешней системы.
        since: Дата последней неудачной попытки не раньше (YYYY-MM-DD).
        limit: Не больше файлов за запуск.
        analyze_contracts: Пересчитать закупки успешно проанализированных файлов.

    Returns:
        Dict[str, Any]: ``found``, ``summary`` файлов, ``contracts`` (``summary`` закупок или ``None``).
    """
    from celery_app import already_succeeded

    if already_succeeded(self):
        return self.AsyncResult(self.request.id).result
    from configs.ai_repo import AIRepo
    from configs.http_client_manager import HTTPClientManager
    from risk_monitoring.ai_file_analyzer import AIFileAnalyzer

    found: Dict[str, Any] = {}

    async def run() -> List[Dict[str, Any]]:
        """Отбор файлов и их анализ в одном event loop."""
        async with HTTPClientManager(timeout=180.0) as mgr, AIRepo() as repo:
            analyzer = AIFileAnalyzer(mgr, environment, repo, push_results=True, retry_unavailable=True)
            rows = await analyzer._query("files_unavailable.sql", head=[since, int(limit)])
            found["files"] = len(rows)
            found["cards"] = {int(r["id"]): r.get("risk_monitoring_contract_id") for r in rows}
            return await analyzer.analyze_ids([int(r["id"]) for r in rows]) if rows else []

    results = asyncio.run(_pulsed(run(), self.name, self.request.id))
    summary = _summary(results)
    cards = sorted({int(found["cards"][int(r["file_id"])]) for r in results
                    if r.get("status") == "done" and found["cards"].get(int(r["file_id"]))})
    contracts = None
    if analyze_contracts and cards:
        contracts = _analyze_contracts(cards, environment, False, True, True, False, False, self.name,
                                       self.request.id).get("summary")
    logger.info(f"Риск-мониторинг, повтор недоступных файлов с {since}: найдено {found.get('files', 0)}, "
                f"{summary}; закупок к пересчёту {len(cards)}")
    return {"found": found.get("files", 0), "summary": summary, "contracts_count": len(cards), "contracts": contracts,
            "results": _strip(results, False)}


@celery_app.task(bind=True, name="rm_analyze_xml_task", soft_time_limit=10500, time_limit=10800)
def rm_analyze_xml_task(self, xml_ids: List[int], environment: str, force: bool = False, push: bool = True,
                        use_llm: bool = True, include_analysis: bool = False, analyze_files: bool = False,
                        recompute: bool = False) -> Dict[str, Any]:
    """Анализ XML ЕИС (``risk_monitoring_eis_xml_sources``) как событий и запись результата.

    При ``analyze_files=True`` сначала анализируются ещё не проанализированные файлы, указанные в XML
    (вложения, печатная форма) или привязанные к нему по ``xml_source_id``: так событие получает резюме и
    риски своих файлов. Результаты файлов — в ``files`` ответа.

    Args:
        xml_ids: id XML.
        environment: Окружение внешней системы.
        force: Повторный анализ уже проанализированных (режим отладки) — и XML, и файлов.
        push: Записывать результат во внешнюю БД.
        use_llm: Вызывать ``EventAnalyzer``.
        include_analysis: Вернуть ``ai_analysis`` в результате задачи.
        analyze_files: Проанализировать файлы событий до самих событий.
        recompute: Игнорировать кэш LLM при анализе файлов (режим отладки).

    Returns:
        Dict[str, Any]: ``summary`` (счётчики) и ``results`` по XML; при ``analyze_files`` — ``files``
        (``summary``, ``results``).
    """
    from celery_app import already_succeeded

    if already_succeeded(self):
        return self.AsyncResult(self.request.id).result
    from configs.http_client_manager import HTTPClientManager
    from risk_monitoring.llm_json import CALLS
    from risk_monitoring.xml_event_analyzer import XmlEventAnalyzer

    before = dict(CALLS)
    stats: Dict[str, Any] = {}
    files_out: Dict[str, Any] = {}

    async def run() -> List[Dict[str, Any]]:
        """Создаёт HTTP-менеджер внутри event loop задачи; при необходимости анализирует файлы, затем XML."""
        from configs.ai_repo import AIRepo

        async with HTTPClientManager(timeout=180.0) as mgr, AIRepo() as repo:
            # repo — внутреннее хранилище результатов (ai_rm_results); срок хранения текстов не трогаем
            analyzer = XmlEventAnalyzer(mgr, environment, push_results=push, force=force, use_llm=use_llm,
                                        results_repo=repo)
            if analyze_files:
                from risk_monitoring.ai_file_analyzer import AIFileAnalyzer

                file_ids = await analyzer.pending_files(xml_ids, include_done=force)
                logger.info(f"Риск-мониторинг, XML {len(xml_ids)}: файлов к анализу {len(file_ids)}")
                if file_ids:
                    f_before = dict(CALLS)
                    fa = AIFileAnalyzer(mgr, environment, repo, push_results=push, force=force, recompute=recompute)
                    f_results = await fa.analyze_ids(file_ids)
                    analyzer.file_results = {int(r["file_id"]): r["ai_analysis"] for r in f_results
                                             if r.get("ai_analysis") and r.get("file_id") is not None}
                    files_out["summary"] = {**_summary(f_results), "llm": _llm_summary(f_before, fa.stats)}
                    files_out["results"] = _strip(f_results, include_analysis)
                else:
                    files_out["summary"] = {"total": 0}
                    files_out["results"] = []
            try:
                return await analyzer.analyze_ids(xml_ids)
            finally:
                stats.update(getattr(analyzer, "stats", {}) or {})

    results = asyncio.run(_pulsed(run(), self.name, self.request.id))
    summary = _summary(results)
    summary["llm"] = _llm_summary(before, stats)
    logger.info(f"Риск-мониторинг, XML: {summary}")
    out = {"summary": summary, "results": _strip(results, include_analysis)}
    if analyze_files:
        out["files"] = files_out
    return out


@celery_app.task(bind=True, name="rm_analyze_contracts_task", soft_time_limit=10500, time_limit=10800)
def rm_analyze_contracts_task(self, card_ids: List[int], environment: str, force: bool = False, push: bool = True,
                              use_llm: bool = True, include_analysis: bool = False,
                              analyze_documents: bool = True) -> Dict[str, Any]:
    """Анализ закупок/контрактов (``risk_monitoring_contracts``) по сохранённым результатам документов.

    Файлы и XML закупки без результата (ни во внешней БД, ни у нас) сначала анализируются (``analyze_documents``).

    Args:
        card_ids: id карточек.
        environment: Окружение внешней системы.
        force: Пересчитать при неизменных входных данных (режим отладки).
        push: Записывать результат во внешнюю БД.
        use_llm: Резюме пишет модель.
        include_analysis: Вернуть ``ai_analysis`` в результате задачи.
        analyze_documents: Анализировать недостающие файлы и XML закупок.

    Returns:
        Dict[str, Any]: ``summary``, ``documents`` (анализ недостающих документов) и ``results`` по карточкам.
    """
    from celery_app import already_succeeded

    if already_succeeded(self):
        return self.AsyncResult(self.request.id).result
    return _analyze_contracts(card_ids, environment, force, push, use_llm, include_analysis, analyze_documents,
                              self.name, self.request.id)


def _analyze_contracts(card_ids: List[int], environment: str, force: bool, push: bool, use_llm: bool,
                       include_analysis: bool, analyze_documents: bool, task_name: str,
                       task_id: Optional[str]) -> Dict[str, Any]:
    """Тело ``rm_analyze_contracts_task`` (и порции дозагрузки организации, :func:`rm_org_contracts_step_task`)."""
    from configs.ai_repo import AIRepo
    from configs.http_client_manager import HTTPClientManager
    from risk_monitoring.contract_analyzer import ContractAnalyzer
    from risk_monitoring.llm_json import CALLS

    before, stats = dict(CALLS), {}

    async def run() -> List[Dict[str, Any]]:
        """HTTP-менеджер и пул Postgres внутри event loop задачи."""
        async with HTTPClientManager(timeout=180.0) as mgr, AIRepo() as repo:
            analyzer = ContractAnalyzer(mgr, environment, repo, push_results=push, force=force, use_llm=use_llm,
                                        analyze_documents=analyze_documents)
            try:
                return await analyzer.analyze_ids(card_ids)
            finally:
                stats.update(analyzer.stats)
                documents.update(analyzer.documents)

    documents: Dict[str, Any] = {}
    results = asyncio.run(_pulsed(run(), task_name, task_id))
    summary = _summary(results)
    summary["llm"] = _llm_summary(before, stats)
    if push:
        # история оценки пересобранных закупок (08.12.2026): иначе её последняя точка — до пересборки, а текущая
        # оценка — после (stage: свежие находки документов DOC-002/005/007 только в текущей)
        summary["history_scheduled"] = _schedule_history_after_analysis(
            environment, [r["card_id"] for r in results if r.get("status") == "done" and r.get("card_id")])
    logger.info(f"Риск-мониторинг, закупки: {summary}; документы: {documents}")
    return {"summary": summary, "documents": documents, "results": _strip(results, include_analysis)}


@celery_app.task(bind=True, name="rm_analyze_orgs_task", soft_time_limit=3300, time_limit=3600)
def rm_analyze_orgs_task(self, org_ids: List[int], environment: str, roles: List[str] = ("customer", "supplier"),
                         period_months: int = None, push: bool = True, use_llm: bool = True,
                         include_analysis: bool = False, analyze_contracts: bool = False) -> Dict[str, Any]:
    """Аналитика организаций как заказчика и поставщика.

    Args:
        org_ids: id ``risk_monitoring_organisations``.
        environment: Окружение внешней системы.
        roles: Секции ``customer`` / ``supplier``.
        period_months: Период, месяцев.
        push: Записывать во внешнюю БД (только при ``settings.ORG_PUSH_ENABLED``).
        use_llm: Резюме пишет модель.
        include_analysis: Вернуть ``ai_analysis`` в результате задачи.
        analyze_contracts: Сначала закупки организаций за период с анализом недостающих файлов и XML
            (:func:`_schedule_org_contracts`: цепочка задач порциями, последней — эта же аналитика без
            ``analyze_contracts``); задача сразу возвращает план.

    Returns:
        Dict[str, Any]: ``summary`` и ``results`` по организациям; при ``analyze_contracts`` — ``status = scheduled``,
        число закупок и порций, id задач цепочки.
    """
    from celery_app import already_succeeded

    if already_succeeded(self):
        return self.AsyncResult(self.request.id).result
    if analyze_contracts:
        return _schedule_org_contracts(org_ids, environment, list(roles), period_months, push, use_llm,
                                       include_analysis)
    from configs.ai_repo import AIRepo
    from configs.http_client_manager import HTTPClientManager
    from risk_monitoring.llm_json import CALLS
    from risk_monitoring.org_analyzer import OrgAnalyzer

    before, stats = dict(CALLS), {}

    async def run() -> List[Dict[str, Any]]:
        """HTTP-менеджер и пул Postgres внутри event loop задачи."""
        async with HTTPClientManager(timeout=180.0) as mgr, AIRepo() as repo:
            analyzer = OrgAnalyzer(mgr, environment, repo, push_results=push, use_llm=use_llm, roles=tuple(roles),
                                   period_months=period_months)
            try:
                return await analyzer.analyze_ids(org_ids)
            finally:
                stats.update(analyzer.stats)

    results = asyncio.run(_pulsed(run(), self.name, self.request.id))
    summary = _summary(results)
    summary["llm"] = _llm_summary(before, stats)
    logger.info(f"Риск-мониторинг, организации: {summary}")
    return {"summary": summary, "results": _strip(results, include_analysis)}


def _schedule_org_contracts(org_ids: List[int], environment: str, roles: List[str], period_months: Optional[int],
                            push: bool, use_llm: bool, include_analysis: bool) -> Dict[str, Any]:
    """Дозагрузка организации (25.11.2026): закупки за период — порциями, затем аналитика организации.

    Аналитика организации собирается из готовых результатов закупок (``contracts.ai_analysis.profile``) и сама
    документы не анализирует; у новой организации (дозагрузка из ЕИС) их ещё нет. Поэтому — цепочка Celery:
    :func:`rm_org_contracts_step_task` по ``ORG_CONTRACTS_PORTION`` карточек (анализ недостающих файлов и XML,
    сборка закупки; уже собранные с неизменными данными пропускаются), последней — ``rm_analyze_orgs_task`` без
    ``analyze_contracts``. Одна задача на всё не годится: предел задачи 3 ч, у крупной организации тысячи файлов.

    Returns:
        Dict[str, Any]: ``status = scheduled``, ``contracts``, ``portions``, ``tasks`` (id задач цепочки по порядку;
        последняя — аналитика организаций).
    """
    from celery import chain
    from configs import settings
    from configs.http_client_manager import HTTPClientManager
    from risk_monitoring.org_analyzer import OrgAnalyzer

    async def cards() -> List[int]:
        """id карточек организаций за период (без пула Postgres: только внешняя БД)."""
        async with HTTPClientManager(timeout=180.0) as mgr:
            return await OrgAnalyzer(mgr, environment, None, push_results=False, use_llm=False, roles=tuple(roles),
                                     period_months=period_months).contract_ids(org_ids)

    ids = asyncio.run(cards())
    size = max(1, int(getattr(settings, "ORG_CONTRACTS_PORTION", 30)))
    portions = [ids[i:i + size] for i in range(0, len(ids), size)]
    steps = [rm_org_contracts_step_task.si(p, environment, push, use_llm, n + 1, len(portions))
             .set(queue="risk_monitoring") for n, p in enumerate(portions)]
    steps.append(rm_analyze_orgs_task.si(org_ids, environment, roles, period_months, push, use_llm, include_analysis,
                                         False).set(queue="risk_monitoring"))
    res = chain(*steps).apply_async()
    task_ids = []
    r = res
    while r is not None:
        task_ids.append(r.id)
        r = r.parent
    logger.info(f"Организации {org_ids}: закупок за период {len(ids)}, порций {len(portions)} — анализ закупок, "
                f"затем аналитика организаций (задача {res.id})")
    return {"status": "scheduled", "organisations": org_ids, "contracts": len(ids), "portions": len(portions),
            "tasks": list(reversed(task_ids)), "organisations_task": res.id}


async def _daily_busy(environment: str) -> Optional[str]:
    """Ежедневный прогон не доделан (``ORG_BACKFILL_YIELD_TO_DAILY``): незавершённая дата за
    ``DAILY_RESUME_LOOKBACK_HOURS`` часов, у которой ещё есть запуски, — её дата, иначе ``None``.

    Дозагрузка организации и прогон делят одну модель; при отставании прогона свежие сводки важнее.
    """
    from configs import settings
    from configs.ai_repo import AIRepo
    from risk_monitoring import daily

    try:
        async with AIRepo() as repo:
            rows = await repo.list_rm_unfinished(str(environment).lower(), daily.KIND,
                                                 settings.DAILY_RESUME_LOOKBACK_HOURS)
    except Exception as e:  # noqa: BLE001 — без проверки не задерживаем
        logger.warning(f"Незавершённые прогоны не проверены: {type(e).__name__}: {e}")
        return None
    for r in rows:
        ai = r.get("ai_analysis") or {}
        if int((ai.get("pipeline") or {}).get("attempt") or 0) < int(settings.DAILY_CONTINUE_MAX_ATTEMPTS):
            return str(ai.get("date") or daily.key_date(r["external_id"]))[:10]
    return None


@celery_app.task(bind=True, name="rm_org_contracts_step_task", soft_time_limit=10500, time_limit=10800,
                 max_retries=None)
def rm_org_contracts_step_task(self, card_ids: List[int], environment: str, push: bool = True, use_llm: bool = True,
                               portion: int = 1, portions: int = 1) -> Dict[str, Any]:
    """Порция закупок дозагрузки организации (:func:`_schedule_org_contracts`): анализ недостающих файлов и XML,
    сборка закупок — как ``rm_analyze_contracts_task``.

    * Ежедневный прогон не доделан (``ORG_BACKFILL_YIELD_TO_DAILY``) — повтор через ``DAILY_WAIT_OTHER_DATE_SEC``
      (цепочка ждёт, следующие порции не начинаются).
    * Ошибка или предел времени порции не обрывает цепочку: готовые документы сохранены (при следующем вызове
      пропустятся), остальные порции и аналитика организации выполняются.

    Returns:
        Dict[str, Any]: Итог порции (``summary``) или ``error``.
    """
    out = _org_contracts_step(card_ids, environment, push, use_llm, portion, portions, self.name, self.request.id)
    if out.get("busy"):
        raise self.retry(countdown=out["wait"])
    return out


def _org_contracts_step(card_ids: List[int], environment: str, push: bool, use_llm: bool, portion: int,
                        portions: int, task_name: str, task_id: Optional[str]) -> Dict[str, Any]:
    """Тело :func:`rm_org_contracts_step_task`: ``busy`` + ``wait`` — прогон не доделан (повтор задачи), иначе итог
    порции или ``error`` (цепочка продолжается)."""
    from configs import settings

    if getattr(settings, "ORG_BACKFILL_YIELD_TO_DAILY", False):
        busy = asyncio.run(_daily_busy(environment))
        if busy:
            wait = int(getattr(settings, "DAILY_WAIT_OTHER_DATE_SEC", 600))
            logger.info(f"Дозагрузка организации, порция {portion}/{portions}: ежедневный прогон за {busy} не доделан "
                        f"— повтор через {wait} с")
            return {"busy": busy, "wait": wait}
    logger.info(f"Дозагрузка организации, порция {portion}/{portions}: закупок {len(card_ids)}")
    try:
        out = _analyze_contracts(card_ids, environment, False, push, use_llm, False, True, task_name, task_id)
        return {"portion": portion, "portions": portions, "summary": (out or {}).get("summary"),
                "documents": (out or {}).get("documents")}
    except Exception as e:  # noqa: BLE001 — цепочка продолжается (SoftTimeLimitExceeded тоже)
        logger.warning(f"Дозагрузка организации, порция {portion}/{portions}: {type(e).__name__}: {e}")
        return {"portion": portion, "portions": portions, "error": f"{type(e).__name__}: {e}"}


@celery_app.task(bind=True, name="rm_typal_clauses_task", soft_time_limit=7000, time_limit=7200)
def rm_typal_clauses_task(self, environment: str = None, regions: List[str] = None, dates: List[str] = None,
                          xml_base64: str = None, read_files: bool = True, kinds: List[str] = None) -> Dict[str, Any]:
    """Загрузка положений о закупке (223-ФЗ): типовых и заказчиков — из ЕИС или из переданного XML.

    Без параметров (ежедневный запуск по расписанию): регионы — ``settings.TYPAL_REGIONS`` или регионы заказчиков
    на мониторинге окружения ``settings.TYPAL_REGIONS_ENVIRONMENT``; даты — последние
    ``settings.TYPAL_LOOKBACK_DAYS`` дней; виды — типовые и (при ``ORDER_CLAUSE_LOAD_ENABLED``) положения заказчиков.
    Уже сохранённые версии перезаписываются без повторного чтения файлов.

    Args:
        environment: Окружение (регионы и ИНН заказчиков на мониторинге).
        regions: Коды регионов ФНС.
        dates: Даты ``ГГГГ-ММ-ДД``.
        xml_base64: XML ``typalOrderClause`` / ``orderClause`` в base64 (ручная загрузка) — ЕИС не запрашивается,
            фильтр по заказчикам на мониторинге не применяется.
        read_files: Скачивать и читать файлы положений.
        kinds: ``typal`` и / или ``customer``.

    Returns:
        Dict[str, Any]: ``loaded`` (версии), ``stats``, ``regions``, ``dates``.
    """
    from celery_app import already_succeeded

    if already_succeeded(self):
        return self.AsyncResult(self.request.id).result
    from configs import settings

    if not settings.TYPAL_LOAD_ENABLED and not xml_base64:
        return {"skipped": "TYPAL_LOAD_ENABLED = False"}
    import base64

    from configs.ai_repo import AIRepo
    from configs.http_client_manager import HTTPClientManager
    from risk_monitoring.typal_loader import TypalLoader, lookback_dates

    out: Dict[str, Any] = {"loaded": [], "errors": []}

    async def run() -> None:
        """HTTP-менеджер и пул Postgres внутри event loop задачи."""
        async with HTTPClientManager(timeout=180.0) as mgr, AIRepo() as repo:
            loader = TypalLoader(mgr, repo, environment or settings.TYPAL_REGIONS_ENVIRONMENT, read_files=read_files)
            try:
                if xml_base64:
                    out["loaded"] += await loader.load_xml(base64.b64decode(xml_base64), source="upload")
                    return
                regs = regions or await loader.regions()
                days = dates or lookback_dates(settings.TYPAL_LOOKBACK_DAYS)
                todo = kinds or (["typal", "customer"] if settings.ORDER_CLAUSE_LOAD_ENABLED else ["typal"])
                out.update(regions=regs, dates=days, kinds=todo)
                if "customer" in todo and settings.ORDER_CLAUSE_ONLY_MONITORED:
                    loader.only_inns = await loader.monitored_inns()
                    if not loader.only_inns:
                        # без списка заказчиков загрузились бы все положения региона — пропускаем
                        todo = [k for k in todo if k != "customer"]
                        out["errors"].append({"kind": "customer", "error": "нет ИНН заказчиков на мониторинге"})
                for kind in todo:
                    for reg in regs:
                        for d in days:
                            try:
                                out["loaded"] += await loader.load_region(reg, d, kind=kind)
                            except Exception as e:  # noqa: BLE001 — регион/дата не останавливают остальные
                                logger.warning(f"Положения ({kind}) {reg} за {d}: {type(e).__name__}: {e}")
                                out["errors"].append({"kind": kind, "region": reg, "date": d,
                                                      "error": f"{type(e).__name__}: {e}"[:300]})
            finally:
                out["stats"] = loader.stats

    asyncio.run(_pulsed(run(), self.name, self.request.id))
    logger.info(f"Типовые положения: {out.get('stats')}, версий {len(out['loaded'])}")
    return out


@celery_app.task(bind=True, name="rm_regulation_rules_task", soft_time_limit=7000, time_limit=7200)
def rm_regulation_rules_task(self, environment: str = None, regions: List[str] = None, dates: List[str] = None,
                             xml_base64: str = None, read_files: bool = True,
                             read_pending: bool = True) -> Dict[str, Any]:
    """Загрузка реестра правил нормирования ЕИС (ст. 19 44-ФЗ, подсистема RPNZ) во внутреннюю БД.

    Без параметров (ежедневный запуск по расписанию): регионы — ``settings.TYPAL_REGIONS`` или регионы заказчиков
    на мониторинге окружения ``settings.TYPAL_REGIONS_ENVIRONMENT``; даты — последние
    ``settings.REGULATION_LOOKBACK_DAYS`` дней. Файлы читаются только у перечней и нормативных затрат, утверждённых
    заказчиками на мониторинге или их учредителями; после загрузки дочитываются такие акты, сохранённые раньше без
    файлов (``read_pending``: новый заказчик на мониторинге, новая выписка ЕГРЮЛ, сбой чтения).

    Args:
        environment: Окружение (регионы, заказчики на мониторинге, выписки ЕГРЮЛ).
        regions: Коды регионов.
        dates: Даты ``ГГГГ-ММ-ДД``.
        xml_base64: XML ``fcsRegulationRules`` / ``fcsRegulationRulesInvalid`` в base64 (ручная загрузка): ЕИС не
            запрашивается, файлы читаются у перечня и нормативных затрат любого органа.
        read_files: Скачивать и читать файлы актов.
        read_pending: Дочитать файлы нужных актов, сохранённых без них.

    Returns:
        Dict[str, Any]: ``loaded`` (документы), ``stats``, ``regions``, ``dates``, ``pending``, ``errors``.
    """
    from celery_app import already_succeeded

    if already_succeeded(self):
        return self.AsyncResult(self.request.id).result
    from configs import settings

    if not settings.REGULATION_LOAD_ENABLED and not xml_base64:
        return {"skipped": "REGULATION_LOAD_ENABLED = False"}
    import base64

    from configs.ai_repo import AIRepo
    from configs.http_client_manager import HTTPClientManager
    from risk_monitoring.regulation_loader import RegulationLoader
    from risk_monitoring.typal_loader import lookback_dates

    out: Dict[str, Any] = {"loaded": [], "errors": []}

    async def run() -> None:
        """HTTP-менеджер и пул Postgres внутри event loop задачи."""
        async with HTTPClientManager(timeout=180.0) as mgr, AIRepo() as repo:
            loader = RegulationLoader(mgr, repo, environment or settings.TYPAL_REGIONS_ENVIRONMENT, read_files=read_files)
            try:
                if xml_base64:
                    raw = base64.b64decode(xml_base64)
                    from risk_monitoring import regulation_rules

                    rule = regulation_rules.parse_rules_xml(raw)
                    loader.approvers = {(rule.get("approver") or {}).get("inn")} - {None}
                    out["loaded"].append(await loader.load_xml(raw, source="upload"))
                    return
                await loader.load_approvers()
                regs = regions or await loader.regions()
                days = dates or lookback_dates(settings.REGULATION_LOOKBACK_DAYS)
                out.update(regions=regs, dates=days, approvers=len(loader.approvers))
                for reg in regs:
                    for d in days:
                        try:
                            out["loaded"] += await loader.load_region(reg, d)
                        except Exception as e:  # noqa: BLE001 — регион/дата не останавливают остальные
                            logger.warning(f"Правила нормирования {reg} за {d}: {type(e).__name__}: {e}")
                            out["errors"].append({"region": reg, "date": d, "error": f"{type(e).__name__}: {e}"[:300]})
                if read_files and read_pending and loader.approvers:
                    out["pending"] = await loader.read_pending()
            finally:
                out["stats"] = loader.stats

    asyncio.run(_pulsed(run(), self.name, self.request.id))
    logger.info(f"Правила нормирования: {out.get('stats')}, документов {len(out['loaded'])}")
    return out


@celery_app.task(bind=True, name="rm_legal_act_task", soft_time_limit=3500, time_limit=3600)
def rm_legal_act_task(self, text: str, source_name: str = None, edition_date: str = None) -> Dict[str, Any]:
    """Загрузка редакции нормативного акта: разбор по статьям / частям / пунктам, нормы, чанки с эмбеддингами.

    Args:
        text: Текст сводной редакции (извлечён эндпоинтом из PDF / HTML).
        source_name: Имя файла.
        edition_date: Дата редакции ``YYYY-MM-DD``.

    Returns:
        Dict[str, Any]: Результат ``LegalActsLoader.load_text``.
    """
    from celery_app import already_succeeded

    if already_succeeded(self):
        return self.AsyncResult(self.request.id).result
    from configs.ai_repo import AIRepo
    from configs.http_client_manager import HTTPClientManager
    from risk_monitoring.legal_acts import LegalActsLoader

    async def run() -> Dict[str, Any]:
        """HTTP-менеджер (эмбеддинги) и пул Postgres внутри event loop задачи."""
        async with HTTPClientManager(timeout=180.0) as mgr, AIRepo() as repo:
            return await LegalActsLoader(repo, mgr).load_text(text, source_name, edition_date)

    return asyncio.run(_pulsed(run(), self.name, self.request.id))


@celery_app.task(bind=True, name="rm_decay_task", soft_time_limit=3500, time_limit=3600)
def rm_decay_task(self, environment: str = None, push: bool = None) -> Dict[str, Any]:
    """Еженедельный пересчёт затухания рисков закупок (концепция 10.10).

    Закупки без новых данных ежедневный прогон не пересчитывает, поэтому давно выявленные риски ослабевают
    только здесь: для каждой сохранённой закупки пересчитывается ``decay_factor``, балл, зона и приоритет; если
    балл изменился не меньше чем на ``RISK_DECAY_MIN_CHANGE``, результат сохраняется и записывается во внешнюю БД.

    Args:
        environment: Окружение (по умолчанию ``DAILY_ENVIRONMENT``).
        push: Записывать во внешнюю БД (по умолчанию ``DAILY_PUSH``).

    Returns:
        Dict[str, Any]: ``checked``, ``updated``, ``pushed``, ``errors``.
    """
    from configs import settings

    if not settings.RISK_DECAY_RECALC_ENABLED:
        return {"skipped": "RISK_DECAY_RECALC_ENABLED = False"}
    environment = environment or settings.DAILY_ENVIRONMENT
    push = settings.DAILY_PUSH if push is None else push

    async def run() -> Dict[str, Any]:
        """Постраничный обход сохранённых закупок."""
        from configs.ai_repo import AIRepo
        from configs.http_client_manager import HTTPClientManager
        from risk_monitoring import risk_dynamics as rd
        from risk_monitoring.batch_push import push_and_save
        from risk_monitoring.contract_analyzer import EXTERNAL_TABLE, history_origins
        from risk_monitoring.risk_monitoring_api import RiskMonitoringAPI

        env = environment.lower()
        out = {"checked": 0, "updated": 0, "pushed": 0, "errors": 0}
        async with HTTPClientManager(timeout=60.0) as mgr, AIRepo() as repo:
            api = RiskMonitoringAPI(mgr, environment)
            after = 0
            while True:
                rows = await repo.list_rm_page(env, "contract", after, 500)
                if not rows:
                    break
                after = rows[-1]["external_id"]
                out["checked"] += len(rows)
                # затухание — от даты появления риска по событиям ЕИС (ряд «история на даты», 08.12.2026)
                origins = await history_origins(repo, env, [int(r["external_id"]) for r in rows])
                changed = [(r["external_id"], new) for r in rows
                           if (new := rd.recalc_decay(r["ai_analysis"] or {}, settings,
                                                      origin=origins.get(int(r["external_id"])))) is not None]
                # PATCH — с ограничением одновременности (частоту держит лимитер API), сохранение — пачкой
                await push_and_save(repo, api.patch_ai_analysis, env, "contract", EXTERNAL_TABLE, changed, push, out)
        return out

    out = asyncio.run(_pulsed(run(), self.name, self.request.id))
    logger.info(f"Пересчёт затухания рисков: {out}")
    return out


@celery_app.task(bind=True, name="rm_snapshots_seed_task", soft_time_limit=3500, time_limit=3600)
def rm_snapshots_seed_task(self, environment: str, kinds: List[str] = None) -> Dict[str, Any]:
    """Начальное заполнение срезов оценки (``rm_snapshots``) из сохранённых результатов закупок и организаций.

    Срезы копятся с момента выката при каждом сохранении результата; эта задача один раз добавляет срез текущего
    состояния тем объектам, у которых срезов ещё нет, с ``source = seed``. Объект, у которого срез уже есть и не
    отличается, пропускается — повторный запуск безопасен. Модель и внешняя БД не используются.

    Args:
        environment: Окружение.
        kinds: Виды результатов (по умолчанию ``contract`` и ``organisation``).

    Returns:
        Dict[str, Any]: По виду — ``checked`` (результатов просмотрено), ``written`` (срезов записано).
    """
    from risk_monitoring import snapshots

    kinds = [k for k in (kinds or snapshots.KINDS) if k in snapshots.KINDS]

    async def run() -> Dict[str, Any]:
        """Постраничный обход ``ai_rm_results`` по 500."""
        from configs.ai_repo import AIRepo

        env = environment.lower()
        out: Dict[str, Any] = {}
        async with AIRepo() as repo:
            for kind in kinds:
                stat = out.setdefault(kind, {"checked": 0, "written": 0})
                after = 0
                while True:
                    rows = await repo.list_rm_page(env, kind, after, 500)
                    if not rows:
                        break
                    after = rows[-1]["external_id"]
                    stat["checked"] += len(rows)
                    stat["written"] += await repo.save_rm_snapshots(
                        env, kind, [(r["external_id"], r["ai_analysis"] or {}) for r in rows], source="seed")
        return out

    out = asyncio.run(_pulsed(run(), self.name, self.request.id))
    logger.info(f"Срезы оценки, начальное заполнение ({environment}): {out}")
    return out


HISTORY_PORTION = 50   # закупок за один набор запросов к внешней БД при расчёте истории


@celery_app.task(bind=True, name="rm_contracts_history_task", soft_time_limit=10500, time_limit=10800)
def rm_contracts_history_task(self, environment: str, card_ids: List[int] = None, organisation_ids: List[int] = None,
                              period_months: int = None, until: str = None,
                              include_series: bool = False) -> Dict[str, Any]:
    """История оценки закупок на даты их событий (этап 2 «анализа на дату», :meth:`ContractAnalyzer.history`).

    Только код, без модели; результат закупок во внешней БД и у нас не меняется — ряд срезов пишется в
    ``rm_snapshots`` (``source = history``) и заменяет прежний ряд закупки.

    Args:
        environment: Окружение.
        card_ids: id карточек закупок.
        organisation_ids: Организации — их закупки за период аналитики (как заказчика и как поставщика).
        period_months: Период для организаций, месяцев (по умолчанию ``ORG_PERIOD_MONTHS``).
        until: Последняя дата ряда ``ГГГГ-ММ-ДД``.
        include_series: Вернуть ряды в ответе.

    Returns:
        Dict[str, Any]: ``summary`` (закупок, со срезами, без событий, ошибок, срезов записано) и ``results``.
    """

    async def run() -> List[Dict[str, Any]]:
        """Закупки организаций → порции по :data:`HISTORY_PORTION`."""
        from configs.ai_repo import AIRepo
        from configs.http_client_manager import HTTPClientManager

        async with HTTPClientManager(timeout=180.0) as mgr, AIRepo() as repo:
            ids = [int(i) for i in card_ids or []]
            if organisation_ids:
                from risk_monitoring.org_analyzer import OrgAnalyzer

                org = OrgAnalyzer(mgr, environment, repo, push_results=False, use_llm=False,
                                  period_months=period_months)
                ids += await org.contract_ids([int(i) for i in organisation_ids])
            return await _history_ids(mgr, repo, environment, ids, until, include_series)

    results = asyncio.run(_pulsed(run(), self.name, self.request.id))
    summary = _history_summary(results)
    logger.info(f"История оценки закупок ({environment}): {summary}")
    return {"summary": summary, "results": results}


@celery_app.task(bind=True, name="rm_orgs_history_task", soft_time_limit=10500, time_limit=10800)
def rm_orgs_history_task(self, environment: str, organisation_ids: List[int], period_months: int = None,
                         since: str = None, until: str = None, include_series: bool = False,
                         with_contracts: bool = True, step: str = "day") -> Dict[str, Any]:
    """Аналитика организаций на каждый день (``step = month`` — на конец месяца), этап 4, :meth:`OrgAnalyzer.history`.

    Организации считаются группами по ``RM_ORG_HISTORY_GROUP`` (срезы закупок на дату читаются одним запросом на
    группу). Если задача работает дольше ``RM_ORG_HISTORY_BUDGET_SEC``, оставшиеся организации уходят в новую
    задачу того же вида (её id — ``continued``): ряд за 3 года для сотен организаций не помещается в предел задачи.

    Сначала (``with_contracts``) — история закупок организаций, опубликованных с начала окна первой даты: профиль на
    дату берёт балл и риски закупок из их ряда. Без модели; результаты во внешней БД и у нас не меняются — ряды
    пишутся в ``rm_snapshots`` (``source = history``).

    Args:
        environment: Окружение.
        organisation_ids: id организаций.
        period_months: Период аналитики, месяцев (по умолчанию ``ORG_PERIOD_MONTHS``).
        since: Первая дата ряда ``ГГГГ-ММ-ДД`` (по умолчанию — ``until`` минус период).
        until: Последняя дата ряда (по умолчанию — сегодня).
        include_series: Вернуть ряды в ответе.
        with_contracts: Сначала пересчитать историю закупок организаций.
        step: ``day`` / ``month``.

    Returns:
        Dict[str, Any]: ``contracts`` (итог истории закупок), ``results`` по организациям, ``continued`` — задача
        с оставшимися организациями.
    """
    import time


    async def run() -> Dict[str, Any]:
        """История закупок организаций, затем профили на даты."""
        import math
        from datetime import date

        from configs import settings
        from configs.ai_repo import AIRepo
        from configs.http_client_manager import HTTPClientManager
        from risk_monitoring import org_history as oh
        from risk_monitoring.org_analyzer import OrgAnalyzer

        months = int(period_months or settings.ORG_PERIOD_MONTHS)
        until_d = date.fromisoformat(until) if until else date.today()
        since_d = date.fromisoformat(since) if since else oh.window_start(until_d, months)
        first_window = oh.window_start(oh.series_dates(since_d, until_d, step)[0], months)
        out: Dict[str, Any] = {}
        async with HTTPClientManager(timeout=180.0) as mgr, AIRepo() as repo:
            if with_contracts:
                # закупки с начала окна первой даты: период для выборки — от него до сегодня
                span = max(months, math.ceil((date.today() - first_window).days / 30.44))
                ids = await OrgAnalyzer(mgr, environment, repo, push_results=False, use_llm=False,
                                        period_months=span).contract_ids([int(i) for i in organisation_ids])
                out["contracts"] = _history_summary(await _history_ids(mgr, repo, environment, ids, until))
            oa = OrgAnalyzer(mgr, environment, repo, push_results=False, use_llm=False, period_months=months)
            ids = [int(i) for i in organisation_ids]
            group = int(getattr(settings, "RM_ORG_HISTORY_GROUP", 20))
            budget = float(getattr(settings, "RM_ORG_HISTORY_BUDGET_SEC", 9000))
            out["results"] = []
            for i in range(0, len(ids), group):
                if time.monotonic() - started > budget:
                    rest = ids[i:]
                    task = rm_orgs_history_task.apply_async(
                        args=[environment, rest], queue="risk_monitoring",
                        kwargs={"period_months": period_months, "since": since, "until": until,
                                "include_series": include_series, "with_contracts": False, "step": step})
                    out["continued"] = {"task_id": task.id, "organisations": len(rest)}
                    break
                out["results"] += await oa.history(ids[i:i + group], since_d.isoformat(), until_d.isoformat(),
                                                   include_series=include_series, step=step)
        return out

    started = time.monotonic()   # бюджет задачи: дольше — остаток организаций в новую задачу
    out = asyncio.run(_pulsed(run(), self.name, self.request.id))
    logger.info(f"История организаций ({environment}): {out.get('contracts')}, организаций "
                f"{len(out.get('results') or [])}")
    return out


async def _history_ids(mgr: Any, repo: Any, environment: str, ids: List[int], until: Optional[str] = None,
                       include_series: bool = False) -> List[Dict[str, Any]]:
    """История оценки закупок порциями по :data:`HISTORY_PORTION` (:meth:`ContractAnalyzer.history`)."""
    from risk_monitoring.contract_analyzer import ContractAnalyzer

    ids = list(dict.fromkeys(int(i) for i in ids))
    analyzer = ContractAnalyzer(mgr, environment, repo, push_results=False, use_llm=False, analyze_documents=False)
    out: List[Dict[str, Any]] = []
    for i in range(0, len(ids), HISTORY_PORTION):
        out += await analyzer.history(ids[i:i + HISTORY_PORTION], until=until, include_series=include_series)
    return out


def _history_summary(results: List[Dict[str, Any]]) -> Dict[str, int]:
    """Итог расчёта истории: закупок, со срезами, без событий, ошибок, срезов записано; отправка в журнал внешней
    системы (08.12.2026): ``pushed`` — ряд отправлен, ``push_errors`` — отправка не удалась (ряд у нас записан),
    ``push_off`` — отправка выключена в окружении. Раньше сбой отправки виден был только в логе воркера."""
    pushed = [r.get("pushed") for r in results if r.get("status") == "done"]
    return {"contracts": len(results), "done": sum(1 for r in results if r.get("status") == "done"),
            "no_events": sum(1 for r in results if r.get("status") == "no_events"),
            "errors": sum(1 for r in results if r.get("status") in ("error", "not_found")),
            # 15.12.2026: в errors входят и закупки, которых нет во внешней БД (удалены, а результат у нас остался) —
            # отдельно, чтобы отличать от сбоев расчёта; образец сбоя — сразу в ходе прохода
            "not_found": sum(1 for r in results if r.get("status") == "not_found"),
            "failed": sum(1 for r in results if r.get("status") == "error"),
            "error_sample": next((f"{r['card_id']}: {r.get('error')}" for r in results if r.get("status") == "error"),
                                 None),
            "not_found_sample": next((str(r["card_id"]) for r in results if r.get("status") == "not_found"), None),
            "snapshots_written": sum(int(r.get("written") or 0) for r in results),
            "pushed": sum(1 for p in pushed if isinstance(p, dict) and not p.get("error")),
            "push_errors": sum(1 for p in pushed if isinstance(p, dict) and p.get("error")),
            "push_off": sum(1 for p in pushed if p is None),
            "push_error_sample": next((f"{r['card_id']}: {r['pushed']['error']}" for r in results
                                       if isinstance(r.get("pushed"), dict) and r["pushed"].get("error")), None)}


# ---------------------------------------------------------------- история всех закупок и ежедневное обновление
HISTORY_RUN_KIND = "history_run"   # ai_rm_results: ход полного прохода истории (одна строка на окружение, id 0)


def _history_wait(environment: str) -> Optional[int]:
    """Пауза, если ежедневный прогон не доделан: история — фоновая работа, нагрузка на внешнюю БД ночью не нужна."""
    from configs import settings

    busy = asyncio.run(_daily_busy(environment))
    if busy:
        wait = int(getattr(settings, "DAILY_WAIT_OTHER_DATE_SEC", 600))
        logger.info(f"История оценки: ежедневный прогон за {busy} не доделан — повтор через {wait} с")
        return wait
    return None


@celery_app.task(bind=True, name="rm_history_all_task", soft_time_limit=10500, time_limit=10800, max_retries=None)
def rm_history_all_task(self, environment: str, run_id: str, after_id: int = 0, until: str = None) -> Dict[str, Any]:
    """Шаг полного прохода истории оценки по всем проанализированным закупкам (``ai_rm_results``, ``contract``).

    Шаг берёт ``RM_HISTORY_ALL_PAGE`` закупок с id больше ``after_id``, считает их историю и ставит следующий шаг.
    Ход прохода — строка ``ai_rm_results`` (``kind = history_run``, id 0): ``run_id``, ``after_id``, счётчики,
    статус. Шаг чужого прохода (``run_id`` не совпадает — запущен новый) ничего не делает, поэтому повторный запуск
    не даёт двух параллельных цепочек. Пока ежедневный прогон не доделан — ждёт.

    Args:
        environment: Окружение.
        run_id: Идентификатор прохода.
        after_id: Последний обработанный id закупки.
        until: Последняя дата рядов.

    Returns:
        Dict[str, Any]: Итог шага или ``stale`` / ``done``.
    """
    wait = _history_wait(environment)
    if wait:
        raise self.retry(countdown=wait)
    out = asyncio.run(_pulsed(_history_all_step(environment, run_id, after_id, until), self.name, self.request.id))
    if out.get("status") == "running":
        rm_history_all_task.apply_async(args=[environment, run_id, out["after_id"], until], queue="risk_monitoring",
                                        countdown=2)
    logger.info(f"История оценки, полный проход {run_id}: {out}")
    return out


async def _history_all_step(environment: str, run_id: str, after_id: int, until: Optional[str]) -> Dict[str, Any]:
    """Тело шага :func:`rm_history_all_task`: страница закупок → история → ход прохода.

    Returns:
        Dict[str, Any]: ``running`` + ``after_id`` (нужен следующий шаг), ``done`` или ``stale``.
    """
    from configs import settings
    from configs.ai_repo import AIRepo
    from configs.http_client_manager import HTTPClientManager

    env = environment.lower()
    async with HTTPClientManager(timeout=180.0) as mgr, AIRepo() as repo:
        state = ((await repo.get_rm_results(env, HISTORY_RUN_KIND, [0])).get(0) or {}).get("ai_analysis") or {}
        if state.get("run_id") != run_id or state.get("status") != "running":
            return {"status": "stale", "run_id": run_id}
        rows = await repo.list_rm_page(env, "contract", int(after_id), int(settings.RM_HISTORY_ALL_PAGE))
        if not rows:
            state.update(status="done", finished_at=_now_iso(), pipeline={"status": "completed"})
            await repo.save_rm_result(env, HISTORY_RUN_KIND, 0, state, False)
            return {"status": "done", **state.get("totals", {})}
        ids = [int(r["external_id"]) for r in rows]
        try:
            summary = _history_summary(await _history_ids(mgr, repo, environment, ids, until))
        except Exception as e:  # noqa: BLE001 — страница пропускается, проход продолжается
            logger.warning(f"История оценки, страница после {after_id}: {type(e).__name__}: {e}")
            summary = {"contracts": len(ids), "errors": len(ids)}
        totals = state.setdefault("totals", {})
        for k, v in summary.items():
            if isinstance(v, (int, float)):
                totals[k] = int(totals.get(k) or 0) + int(v or 0)
        if summary.get("push_error_sample"):
            state["last_push_error"] = summary["push_error_sample"]   # причина — сразу в GET хода прохода
        if summary.get("error_sample"):
            state["last_error"] = summary["error_sample"]
        if summary.get("not_found_sample"):
            state["last_not_found"] = summary["not_found_sample"]
        state.update(after_id=ids[-1], updated_at=_now_iso())
        await repo.save_rm_result(env, HISTORY_RUN_KIND, 0, state, False)
        return {"status": "running", "after_id": ids[-1], "page": summary}


def _now_iso() -> str:
    """Текущий момент (локальное время, как analyzed_at)."""
    from risk_monitoring import passport

    return passport.now_iso()


def _history_run_stalled(state: Dict[str, Any], now: Optional[Any] = None) -> bool:
    """Полный проход истории «running», но его ход не обновлялся дольше ``RM_HISTORY_ALL_STALE_MIN`` минут —
    цепочка шагов оборвалась (08.12.2026).

    Следующий шаг ставится в конце текущего, поэтому шаг, убитый перезапуском воркера, останавливает весь проход, а
    состояние остаётся ``running``. Порог больше предела времени шага, чтобы не запустить вторую цепочку рядом с
    живой.

    Args:
        state: Ход прохода (``updated_at`` / ``started_at`` — локальное время ISO).
        now: Текущий момент (для тестов).

    Returns:
        bool: Проход можно продолжать.
    """
    from datetime import datetime

    from configs import settings

    stamp = state.get("updated_at") or state.get("resumed_at") or state.get("started_at")
    if not stamp:
        return True
    try:
        last = datetime.fromisoformat(str(stamp))
        now = now or datetime.fromisoformat(_now_iso())
        if (last.tzinfo is None) != (now.tzinfo is None):      # разные формы — сравниваем без пояса
            last, now = last.replace(tzinfo=None), now.replace(tzinfo=None)
        return (now - last).total_seconds() > 60 * int(getattr(settings, "RM_HISTORY_ALL_STALE_MIN", 190))
    except (TypeError, ValueError):
        return False


async def start_history_all(environment: str, until: Optional[str] = None, restart: bool = False) -> Dict[str, Any]:
    """Запуск полного прохода истории (эндпоинт): идущий проход не перезапускается без ``restart``; ``restart``
    начинает заново с первой закупки (шаги прежнего прохода останавливаются сами). Оборвавшийся проход
    (:func:`_history_run_stalled`) без ``restart`` продолжается с последней сохранённой страницы (``resumed``).

    Returns:
        Dict[str, Any]: Ход прохода (``run_id``, ``status``, ``after_id``, ``totals``) и ``started`` — запущен ли сейчас.
    """
    import uuid

    from configs.ai_repo import AIRepo

    env = environment.lower()
    async with AIRepo() as repo:
        state = ((await repo.get_rm_results(env, HISTORY_RUN_KIND, [0])).get(0) or {}).get("ai_analysis") or {}
        if state.get("status") == "running" and not restart:
            if not _history_run_stalled(state):
                return {**state, "started": False}
            # цепочка шагов оборвалась (08.12.2026: перезапуск воркера посреди шага) — продолжаем тот же проход
            # с последней сохранённой страницы
            state.update(resumed_at=_now_iso(), updated_at=_now_iso(),
                         resumes=int(state.get("resumes") or 0) + 1)
            await repo.save_rm_result(env, HISTORY_RUN_KIND, 0, state, False)
            rm_history_all_task.apply_async(args=[environment, state["run_id"], int(state.get("after_id") or 0),
                                                  state.get("until")], queue="risk_monitoring")
            return {**state, "started": True, "resumed": True}
        state = {"run_id": uuid.uuid4().hex[:12], "status": "running", "after_id": 0, "until": until,
                 "started_at": _now_iso(), "totals": {}, "pipeline": {"status": "running"}}
        await repo.save_rm_result(env, HISTORY_RUN_KIND, 0, state, False)
    rm_history_all_task.apply_async(args=[environment, state["run_id"], 0, until], queue="risk_monitoring")
    return {**state, "started": True}


async def history_all_state(environment: str) -> Dict[str, Any]:
    """Ход полного прохода истории (пусто — не запускался)."""
    from configs.ai_repo import AIRepo

    async with AIRepo() as repo:
        state = ((await repo.get_rm_results(environment.lower(), HISTORY_RUN_KIND, [0])).get(0) or {}).get(
            "ai_analysis") or {}
    if state.get("status") == "running":
        # оборвался — POST без restart продолжит с последней страницы (08.12.2026)
        state["stalled"] = _history_run_stalled(state)
    return state


@celery_app.task(bind=True, name="rm_history_refresh_task", soft_time_limit=10500, time_limit=10800, max_retries=None)
def rm_history_refresh_task(self, environment: str = None, hours: int = None) -> Dict[str, Any]:
    """Страховка истории раз в сутки: закупки, результат которых сохранён за последние ``hours`` часов, а ряд с тех
    пор не пересобран (:meth:`AIRepo.stale_history_ids`).

    Обычно ряд пересобирается сразу после этапа закупок ежедневного прогона (``RM_HISTORY_AFTER_DAILY``); сюда
    попадают закупки, для которых задача не встала, проанализированные через API и пересчитанные по решениям
    аналитиков. Без модели; ждёт, пока ежедневный прогон не доделан.

    Args:
        environment: Окружение (по умолчанию ``DAILY_ENVIRONMENT``).
        hours: Окно (по умолчанию ``RM_HISTORY_REFRESH_LOOKBACK_HOURS``).

    Returns:
        Dict[str, Any]: Итог (``contracts``, ``done``, ``snapshots_written`` …).
    """
    from configs import settings

    if not getattr(settings, "RM_HISTORY_REFRESH_ENABLED", False):
        return {"skipped": "RM_HISTORY_REFRESH_ENABLED = False"}
    environment = environment or settings.DAILY_ENVIRONMENT
    wait = _history_wait(environment)
    if wait:
        raise self.retry(countdown=wait)
    hours = int(hours or settings.RM_HISTORY_REFRESH_LOOKBACK_HOURS)

    async def run() -> Dict[str, Any]:
        """Недавно пересчитанные закупки → история."""
        from configs.ai_repo import AIRepo
        from configs.http_client_manager import HTTPClientManager

        async with HTTPClientManager(timeout=180.0) as mgr, AIRepo() as repo:
            ids = await repo.stale_history_ids(environment.lower(), hours)
            if not ids:
                return {"contracts": 0}
            return _history_summary(await _history_ids(mgr, repo, environment, ids))

    out = asyncio.run(_pulsed(run(), self.name, self.request.id))
    logger.info(f"История оценки, обновление за {hours} ч ({environment}): {out}")
    return out


# ---------------------------------------------------------------- пересборка закупок после пересчёта правил портала
RULES_SYNC_KIND = "rules_sync"   # ai_rm_results: время расчёта правил, по которому закупка уже пересобрана


@celery_app.task(bind=True, name="rm_rules_recalc_task", soft_time_limit=3300, time_limit=3600)
def rm_rules_recalc_task(self, environment: str = None, push: bool = None, portion: int = None,
                         manual: bool = False) -> Dict[str, Any]:
    """Пересборка закупок, у которых сработавшие правила портала не совпадают с учтёнными в их результате (30.11.2026).

    Значения правил (``risk_monitoring_evaluation_results``) считает портал: на проде — каждую ночь у всех закупок, на
    стейдже — вручную (19.11 массовый пересчёт оставил 1488 закупок со старым баллом). Время расчёта меняется и без
    изменения значений, поэтому задача идёт по отпечатку значений (MD5) и отметке сервиса (``ai_rm_results``,
    ``kind = rules_sync``):

    1. отпечаток совпал с отметкой — пропуск;
    2. не совпал или отметки нет — сверка: сработавшие показатели против рисков правил в результате закупки
       (``rule:<показатель>`` в доказательствах, в т. ч. снятых аналитиком). Совпали — только новая отметка, без
       пересборки; не совпали — закупка пересобирается (не больше ``portion`` за запуск, остальные — в следующих).

    Пока ежедневный прогон не доделан — запуск пропускается.

    С 30.11.2026 по расписанию выключена (``RM_RULES_RECALC_ENABLED = False``): ежедневный анализ запускается после
    пересчёта правил порталом, и закупки дня собираются по свежим значениям. Ручной запуск (``manual``,
    ``POST /risk-monitoring/rules/recalc``) — для разового выравнивания: закупки, собранные до пересчёта правил
    (19.11 на стейдже — 1488), смена формул правил на портале. Ручной запуск идёт порциями, пока есть расходящиеся
    закупки, но не дольше ``RM_RULES_RECALC_MANUAL_SEC``.

    Args:
        environment: Окружение (по умолчанию ``DAILY_ENVIRONMENT``).
        push: Записывать во внешнюю БД (по умолчанию ``DAILY_PUSH``).
        portion: Закупок к пересборке за запуск (по умолчанию ``RM_RULES_RECALC_PORTION``).
        manual: Ручной запуск — без выключателя, до исчерпания или предела времени.

    Returns:
        Dict[str, Any]: ``checked`` (сверено), ``consistent`` (совпали), ``stale`` (расходятся), ``processed``,
        ``done``, ``unchanged``, ``errors``, ``left`` (ждут сверки в следующих запусках).
    """
    from configs import settings

    if not manual and not getattr(settings, "RM_RULES_RECALC_ENABLED", False):
        return {"skipped": "RM_RULES_RECALC_ENABLED = False"}
    environment = environment or settings.DAILY_ENVIRONMENT
    push = settings.DAILY_PUSH if push is None else push
    portion = int(portion or settings.RM_RULES_RECALC_PORTION)
    busy = asyncio.run(_daily_busy(environment))
    if busy:
        return {"skipped": f"ежедневный прогон за {busy} не доделан"}

    async def run() -> Dict[str, Any]:
        """Один запуск; ручной — порциями, пока есть что сверять и пересобирать, в пределах времени."""
        import time

        budget = float(getattr(settings, "RM_RULES_RECALC_MANUAL_SEC", 3000)) if manual else 0.0
        started, total = time.monotonic(), {}
        while True:
            out = await _rules_recalc(environment, push, portion)
            for k, v in out.items():
                total[k] = (total.get(k, 0) + v) if isinstance(v, int) and k != "left" else v
            if not manual or out.get("skipped") or (not out.get("processed") and not out.get("left")) \
                    or time.monotonic() - started > budget:
                return total

    out = asyncio.run(_pulsed(run(), self.name, self.request.id))
    logger.info(f"Пересборка закупок после пересчёта правил ({environment}{', вручную' if manual else ''}): {out}")
    return out


def rules_unmarked(rows: List[Dict[str, Any]], marks: Dict[int, Dict[str, Any]]) -> List[int]:
    """Закупки, у которых отпечаток значений правил не совпадает с отметкой сервиса (или её нет), по id.

    Args:
        rows: ``card_id``, ``digest`` (``rules_digest.sql``).
        marks: Отметки ``id → {ai_analysis: {digest}}``.

    Returns:
        List[int]: id закупок к сверке.
    """
    out = []
    for r in rows:
        if r.get("card_id") is None:
            continue
        mark = ((marks.get(int(r["card_id"])) or {}).get("ai_analysis") or {}).get("digest")
        if str(r.get("digest") or "") != str(mark or ""):
            out.append(int(r["card_id"]))
    return sorted(set(out))


def rules_fired(values: Any) -> set:
    """Сработавшие показатели, которые дают риск каталога (как :func:`contract_package.rule_values_risks`)."""
    import json as _json

    from risk_monitoring import contract_package as cp

    if isinstance(values, str):
        try:
            values = _json.loads(values)
        except ValueError:
            return set()
    out = set()
    for key, v in (values or {}).items():
        x = 1.0 if v is True else cp.num(v)
        if key in cp.INDICATOR_TO_CODE and x and x > 0:
            out.add(key)
    return out


def rules_in_result(*srcs: Any) -> set:
    """Показатели правил, учтённые в результате закупки: источники доказательств ``rule:<показатель>``."""
    import json as _json

    out = set()
    for s in srcs:
        if isinstance(s, str):
            try:
                s = _json.loads(s)
            except ValueError:
                continue
        stack = list(s or []) if isinstance(s, list) else []
        while stack:   # JSON_EXTRACT с [*] даёт плоский список; на всякий случай — и вложенные
            x = stack.pop()
            if isinstance(x, list):
                stack.extend(x)
            elif isinstance(x, str) and x.startswith("rule:"):
                out.add(x[5:])
    return out


async def _rules_recalc(environment: str, push: bool, portion: int) -> Dict[str, Any]:
    """Тело :func:`rm_rules_recalc_task` (одна задача за раз — блокировка в Postgres)."""
    from configs import settings
    from configs.ai_repo import AIRepo
    from configs.http_client_manager import HTTPClientManager
    from risk_monitoring.contract_analyzer import ContractAnalyzer

    env = environment.lower()
    check_limit = int(getattr(settings, "RM_RULES_CHECK_LIMIT", 5000))
    async with HTTPClientManager(timeout=180.0) as mgr, AIRepo() as repo:
        async with repo.advisory_lock(f"rm_rules_recalc:{env}") as got:
            if not got:
                return {"skipped": "идёт другой запуск"}
            ca = ContractAnalyzer(mgr, environment, repo, push_results=push, use_llm=True, analyze_documents=False)
            rows = await ca._query("rules_digest.sql")
            ids = [int(r["card_id"]) for r in rows if r.get("card_id") is not None]
            marks = await repo.get_rm_results(env, RULES_SYNC_KIND, ids)
            todo = rules_unmarked(rows, marks)
            check, left = todo[:check_limit], len(todo) - min(len(todo), check_limit)
            consistent, stale, digests = [], [], {}
            for i in range(0, len(check), 500):
                for r in await ca._query("rules_check.sql", ids=check[i:i + 500]):
                    cid = int(r["card_id"])
                    digests[cid] = r.get("digest")
                    if rules_fired(r.get("rule_values")) == rules_in_result(r.get("srcs"), r.get("rejected_srcs")):
                        consistent.append(cid)
                    else:
                        stale.append(cid)

            def mark(cid: int, result: str) -> tuple:
                """Отметка: отпечаток значений, с которыми закупка сверена или собрана."""
                return (cid, {"digest": digests.get(cid), "result": result, "pipeline": {"status": "completed"}},
                        False, None)

            await repo.save_rm_results(env, RULES_SYNC_KIND, [mark(c, "consistent") for c in consistent])
            out = {"checked": len(check), "consistent": len(consistent), "stale": len(stale), "left": left,
                   "processed": 0}
            batch = stale[:portion]
            if not batch:
                return out
            res = await ca.analyze_ids(batch)
            by_status: Dict[str, int] = {}
            marked = []
            for r in res:
                st = r.get("status") or "?"
                by_status[st] = by_status.get(st, 0) + 1
                if st in ("done", "unchanged", "not_found"):
                    marked.append(mark(int(r["card_id"]), st))   # ошибка — повтор в следующий запуск
            await repo.save_rm_results(env, RULES_SYNC_KIND, marked)
            out.update(processed=len(batch), done=by_status.get("done", 0), unchanged=by_status.get("unchanged", 0),
                       errors=by_status.get("error", 0))
            return out


@celery_app.task(bind=True, name="rm_decisions_task", soft_time_limit=600, time_limit=660)
def rm_decisions_task(self, environment: str = None, push: bool = None, minutes: int = None,
                      contract_ids: List[int] = None) -> Dict[str, Any]:
    """Пересчёт балла закупок после решений аналитиков по рискам (``risk_monitoring.risk_decisions``).

    Кандидаты — закупки, где аналитик менял статус рисков за последние ``minutes`` минут (``status_changed_at``;
    нет колонки — ``updated_at``) или переданные ``contract_ids``. Пересчитываются по сохранённому ``ai_analysis`` без модели — только если
    изменился отпечаток решений; результат сохраняется у нас и записывается во внешнюю БД.

    Args:
        environment: Окружение (по умолчанию ``DAILY_ENVIRONMENT``).
        push: Записывать во внешнюю БД (по умолчанию ``DAILY_PUSH``).
        minutes: Окно поиска изменённых строк (по умолчанию ``RISK_DECISION_LOOKBACK_MIN``).
        contract_ids: Пересчитать эти закупки (отладка, ручной запуск).

    Returns:
        Dict[str, Any]: ``candidates``, ``updated``, ``pushed``, ``errors``.
    """
    from configs import settings

    if not settings.RISK_DECISION_RECALC_ENABLED and contract_ids is None:
        return {"skipped": "RISK_DECISION_RECALC_ENABLED = False"}
    environment = environment or settings.DAILY_ENVIRONMENT
    push = settings.DAILY_PUSH if push is None else push
    minutes = int(minutes or settings.RISK_DECISION_LOOKBACK_MIN)

    async def run() -> Dict[str, Any]:
        """Кандидаты пачками по 200: решения, сохранённый анализ, пересчёт, запись."""
        from configs.ai_repo import AIRepo
        from configs.http_client_manager import HTTPClientManager
        from risk_monitoring import risk_decisions as rdec
        from risk_monitoring.batch_push import push_and_save
        from risk_monitoring.contract_analyzer import EXTERNAL_TABLE, ContractAnalyzer

        env = environment.lower()
        async with HTTPClientManager(timeout=60.0) as mgr, AIRepo() as repo:
            ca = ContractAnalyzer(mgr, environment, repo=repo, push_results=False, use_llm=False,
                                  analyze_documents=False)
            if contract_ids:
                rows = [{"contract_id": i} for i in contract_ids]
            else:
                try:   # по времени решения аналитика; нет колонки в окружении — по времени изменения строки
                    rows = await ca._query("risk_decisions_changed.sql", [minutes])
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"Поиск решений по status_changed_at не выполнен ({type(e).__name__}: {e}), "
                                   f"ищем по updated_at")
                    rows = await ca._safe_query("risk_decisions_changed_updated.sql", [minutes])
            ids = sorted({int(r["contract_id"]) for r in rows if r.get("contract_id") is not None})
            out = {"candidates": len(ids), "updated": 0, "pushed": 0, "errors": 0}
            for i in range(0, len(ids), 200):
                chunk = ids[i:i + 200]
                by = rdec.group_rows(await ca._safe_query("risk_decisions.sql", ids=chunk))
                stored = await repo.get_rm_results(env, "contract", chunk)
                changed = [(cid, new) for cid in chunk
                           if (new := rdec.recalc((stored.get(cid) or {}).get("ai_analysis") or {}, by.get(cid),
                                                  settings)) is not None]
                await push_and_save(repo, ca.risk_api.patch_ai_analysis, env, "contract", EXTERNAL_TABLE, changed,
                                    push, out)
                recalculated.extend(cid for cid, _ in changed)
        return out

    recalculated: List[int] = []
    out = asyncio.run(_pulsed(run(), self.name, self.request.id))
    if recalculated and push:
        out["history"] = _schedule_history_after_decisions(environment, recalculated)
    if out.get("updated"):
        logger.info(f"Пересчёт после решений аналитиков: {out}")
    return out


def _schedule_history_after_analysis(environment: str, card_ids: List[int]) -> Optional[int]:
    """История оценки закупок, пересобранных ручным анализом (``POST /contracts/analysis``, дозагрузка организации), —
    отдельной задачей (08.12.2026), как после ежедневного прогона и решений аналитиков.

    Args:
        environment: Окружение.
        card_ids: Пересобранные закупки (``status = done``).

    Returns:
        Optional[int]: Сколько закупок поставлено; ``None`` — выключено (``RM_HISTORY_AFTER_ANALYSIS_SEC = None``),
        нечего ставить или постановка не удалась.
    """
    from configs import settings

    return _schedule_history(environment, card_ids, getattr(settings, "RM_HISTORY_AFTER_ANALYSIS_SEC", None),
                             "после ручного анализа")


def _schedule_history(environment: str, card_ids: List[int], delay: Optional[int], what: str) -> Optional[int]:
    """Ставит ``rm_contracts_history_task`` по закупкам с задержкой ``delay`` секунд (``None`` — не ставить)."""
    if delay is None or not card_ids:
        return None
    ids = sorted(set(int(i) for i in card_ids))
    try:
        rm_contracts_history_task.apply_async(args=[environment], kwargs={"card_ids": ids},
                                              queue="risk_monitoring", countdown=int(delay))
    except Exception as e:  # noqa: BLE001 — ряд догонит rm_history_refresh_task
        logger.warning(f"История {what} не поставлена: {type(e).__name__}: {e}")
        return None
    return len(ids)


def _schedule_history_after_decisions(environment: str, card_ids: List[int]) -> Optional[int]:
    """История оценки закупок, пересчитанных после решений аналитиков, — отдельной задачей (07.12.2026).

    Раньше ряд после решения догоняла страховка раз в сутки (``rm_history_refresh_task``, 14:23), и точка решения
    появлялась в журнале внешней системы только на следующий день. Задача ставится с задержкой
    ``RM_HISTORY_AFTER_DECISIONS_SEC``: аналитик часто меняет статусы несколько раз подряд (07.12: отклонил, перевёл
    «На контроле», вернул за 11 минут), а ряд считает статус на конец дня — последняя задача даёт итоговый ряд.

    Args:
        environment: Окружение.
        card_ids: Пересчитанные закупки.

    Returns:
        Optional[int]: Сколько закупок поставлено; ``None`` — выключено или постановка не удалась.
    """
    from configs import settings

    return _schedule_history(environment, card_ids, getattr(settings, "RM_HISTORY_AFTER_DECISIONS_SEC", None),
                             "после решений аналитиков")


@celery_app.task(bind=True, name="rm_period_task", soft_time_limit=900, time_limit=960)
def rm_period_task(self, environment: str = None, kinds: List[str] = None, period: str = None,
                   use_llm: bool = True, force: bool = False) -> Dict[str, Any]:
    """Сводки за неделю и месяц из ежедневных сводок (``risk_monitoring.period_summary``).

    По расписанию (ежедневно в ``PERIOD_SUMMARY_HOUR``) — последняя завершившаяся неделя и последний месяц:
    сводка с теми же входными данными не пересобирается, неполная (дни догоняли прогон) — пересобирается.

    Args:
        environment: Окружение (по умолчанию ``DAILY_ENVIRONMENT``).
        kinds: ``week`` / ``month`` (по умолчанию оба).
        period: Обозначение периода; пусто — последний завершившийся.
        use_llm: Текст пишет модель.
        force: Пересобрать в любом случае.

    Returns:
        Dict[str, Any]: По виду периода — ``period``, ``status``, ``unchanged``, ``days``.
    """
    from configs import settings

    if not settings.PERIOD_SUMMARY_ENABLED and period is None:
        return {"skipped": "PERIOD_SUMMARY_ENABLED = False"}
    environment = environment or settings.DAILY_ENVIRONMENT

    async def run() -> Dict[str, Any]:
        """Сводки по видам периода."""
        from datetime import date

        from configs.ai_repo import AIRepo
        from risk_monitoring import period_summary as ps

        out: Dict[str, Any] = {}
        async with AIRepo() as repo:
            for kind in kinds or ("week", "month"):
                p = period or ps.last_closed(kind, date.today())
                s = await ps.run_period(repo, environment, kind, p, use_llm=use_llm, force=force)
                out[kind] = {"period": p, "status": (s.get("pipeline") or {}).get("status"),
                             "unchanged": bool(s.get("unchanged")),
                             "days": len((s.get("days") or {}).get("completed") or []),
                             "pushed": s.get("pushed"), "push_error": s.get("push_error")}
        return out

    out = asyncio.run(_pulsed(run(), self.name, self.request.id))
    logger.info(f"Сводки периода: {out}")
    return out


async def _daily_run(environment: str, export_date: str, force: bool, push: bool, use_llm: bool,
                     stages: List[str] = None, refresh: bool = False) -> Dict[str, Any]:
    """Прогон за дату с защитой от повтора: готовая сводка возвращается без пересчёта (кроме ``force`` и
    ``refresh`` — дозагрузки за обработанную дату), идущий прогон второй раз не запускается.

    ``refresh`` отличается от ``force`` только тем, что не требует режима отладки: в обоих случаях уже
    проанализированные документы повторно не анализируются (берутся только новые), закупки без изменений входа
    пропускаются, сводка за дату собирается заново по всем документам даты."""
    rerun = force or refresh
    from configs.ai_repo import AIRepo
    from configs.http_client_manager import HTTPClientManager
    from risk_monitoring import daily

    d = daily.parse_date(export_date).isoformat()
    async with HTTPClientManager(timeout=180.0) as mgr, AIRepo() as repo:
        env = environment.lower()
        stored = (await repo.get_rm_results(env, daily.KIND, [daily.run_key(d)])).get(daily.run_key(d))
        if not rerun and daily.completed(stored):
            logger.info(f"Ежедневный прогон {d} ({env}) уже выполнен — повтор не нужен")
            return {"status": "already_done", "date": d, "summary": stored["ai_analysis"]}
        # и с force: два прогона одной даты параллельно делят документы и перезаписывают сводку друг друга
        # (21.10.2026: прогоны 21:58 и 22:16 шли одновременно)
        # Идёт ли прогон — решает блокировка в Postgres, а не отметка «выполняется»: отметка с устаревшим пульсом не
        # защищала от гонки (31.10.2026: два запуска за 2026-08-03 в 21:20:21), а со свежим пульсом после
        # перезапуска воркера блокировала продолжение ещё 10 минут, хотя прогона уже не было (02.11.2026 12:01).
        # Блокировка атомарная и снимается сама при падении процесса.
        async with repo.advisory_lock(f"rm_daily:{env}:{d}") as got:
            if not got:
                logger.info(f"Ежедневный прогон {d} ({env}) уже идёт в другом процессе — второй не запускается")
                return {"status": "already_running", "date": d}
            stored = (await repo.get_rm_results(env, daily.KIND, [daily.run_key(d)])).get(daily.run_key(d))
            if not rerun and daily.completed(stored):
                # первый запуск закончил прогон, пока второй ждал в очереди
                return {"status": "already_done", "date": d, "summary": stored["ai_analysis"]}
            # одна дата за раз (DAILY_ONE_DATE_AT_A_TIME): 14–15.11.2026 прогоны за 13.11 и 14.11 шли параллельно
            # и делили модель — медленнее оба
            async with _one_date_lock(repo, env) as free:
                if not free:
                    logger.info(f"Ежедневный прогон {d} ({env}): идёт прогон за другую дату — запуск отложен на "
                                f"{settings_value('DAILY_WAIT_OTHER_DATE_SEC', 600)} с")
                    return {"status": "postponed", "date": d, "reason": "other_date_running", "stored": bool(stored)}
                earlier = None if force else await _earlier_unfinished(repo, env, d)
                if earlier:
                    logger.info(f"Ежедневный прогон {d} ({env}): сначала доделывается незавершённый прогон за "
                                f"{earlier} (DAILY_EARLIER_FIRST) — запуск отложен")
                    return {"status": "postponed", "date": d, "reason": f"earlier_unfinished:{earlier}",
                            "stored": bool(stored)}
                run = daily.DailyRun(mgr, environment, repo, push_results=push, use_llm=use_llm, stages=stages)
                summary = await run.run(d)
                return {"status": "done", "date": d, "summary": summary}


def settings_value(name: str, default: Any) -> Any:
    """Значение настройки ``configs.settings`` (для журнала и проверок; без настройки — ``default``)."""
    from configs import settings

    return getattr(settings, name, default)


ONE_DATE_LOCK_TRIES = 3       # попыток взять блокировку «идёт прогон за дату» (см. _one_date_lock)
ONE_DATE_LOCK_PAUSE = 2.0     # пауза между попытками, с


@contextlib.asynccontextmanager
async def _one_date_lock(repo: Any, env: str, tries: Optional[int] = None, pause: Optional[float] = None):
    """Блокировка «идёт прогон за какую-то дату» (``rm_daily:<env>``), если ``DAILY_ONE_DATE_AT_A_TIME``.

    Несколько попыток с паузой: блокировку на доли секунды берёт и отложенный запуск другой даты (проверка и выход) —
    продолжение идущей даты из-за такого совпадения не должно откладываться.

    Yields:
        bool: ``True`` — можно запускать (блокировка взята или проверка выключена); ``False`` — идёт другая дата.
    """
    if not settings_value("DAILY_ONE_DATE_AT_A_TIME", False):
        yield True
        return
    tries = ONE_DATE_LOCK_TRIES if tries is None else tries
    pause = ONE_DATE_LOCK_PAUSE if pause is None else pause
    for i in range(max(1, tries)):
        async with contextlib.AsyncExitStack() as stack:
            got = await stack.enter_async_context(repo.advisory_lock(f"rm_daily:{env}"))
            if got:
                yield True
                return
        if i + 1 < tries:
            await asyncio.sleep(pause)
    yield False


async def _earlier_unfinished(repo: Any, env: str, d: str) -> Optional[str]:
    """Самая ранняя незавершённая дата раньше ``d``, которую сначала нужно доделать (``DAILY_EARLIER_FIRST``).

    Незавершённые — ``partial`` / ``failed`` / ``running`` (оборванный) за ``DAILY_RESUME_LOOKBACK_HOURS`` часов, как у
    страховки :func:`rm_daily_resume_task` (она же их и продолжает); дата, исчерпавшая
    ``DAILY_CONTINUE_MAX_ATTEMPTS`` запусков, не задерживает остальные (дальше — только вручную).

    Returns:
        Optional[str]: Дата ``ГГГГ-ММ-ДД`` или ``None``.
    """
    from configs import settings
    from risk_monitoring import daily

    if not getattr(settings, "DAILY_EARLIER_FIRST", False):
        return None
    try:
        rows = await repo.list_rm_unfinished(env, daily.KIND, settings.DAILY_RESUME_LOOKBACK_HOURS)
    except Exception as e:  # noqa: BLE001 — без проверки не задерживаем прогон
        logger.warning(f"Незавершённые прогоны не проверены: {type(e).__name__}: {e}")
        return None
    dates = []
    for r in rows:
        ai = r.get("ai_analysis") or {}
        rd = str(ai.get("date") or daily.key_date(r["external_id"]))[:10]
        attempt = int((ai.get("pipeline") or {}).get("attempt") or 0)
        if rd < d and attempt < int(settings.DAILY_CONTINUE_MAX_ATTEMPTS):
            dates.append(rd)
    return min(dates) if dates else None


def continuation_delay(status: str, chain: int, cfg: Any = None) -> Any:
    """Через сколько секунд продолжить прогон за ту же дату (или ``None`` — не продолжать).

    Args:
        status: Итог запуска: ``partial`` (не хватило времени), ``failed`` (упал), иначе — готово.
        chain: Сколько продолжений уже было подряд.
        cfg: Настройки (по умолчанию ``configs.settings``).

    Returns:
        Optional[int]: Задержка, с.
    """
    if cfg is None:
        from configs import settings as cfg
    if status == "postponed":
        # отложен из-за прогона за другую дату — не продолжение, номер в цепочке не растёт (см. _continue)
        return int(getattr(cfg, "DAILY_WAIT_OTHER_DATE_SEC", 600)) if cfg.DAILY_CONTINUE_ENABLED else None
    if not cfg.DAILY_CONTINUE_ENABLED or chain >= cfg.DAILY_CONTINUE_MAX_ATTEMPTS:
        return None
    if status == "partial":
        return cfg.DAILY_CONTINUE_DELAY_SEC
    if status == "failed":
        return cfg.DAILY_RETRY_FAILED_DELAY_SEC
    return None


def _continue(environment: str, export_date: str, status: str, chain: int, push: Any, use_llm: bool,
              stages: Any, force: bool = False) -> None:
    """Ставит продолжение прогона за ту же дату, если он не завершён (``partial`` / ``failed``): ежедневная сводка
    должна быть готова в тот же день, без ручного запуска.

    ``postponed`` (идёт прогон за другую дату, :func:`_one_date_lock` / :func:`_earlier_unfinished`) — повтор того же
    запуска через ``DAILY_WAIT_OTHER_DATE_SEC``: номер в цепочке не растёт, ``force`` сохраняется.
    """
    delay = continuation_delay(status, chain)
    if delay is None:
        if status in ("partial", "failed"):
            logger.warning(f"Ежедневный прогон {export_date}: {status}, продолжений подряд {chain} — "
                           f"автоматически больше не продолжается, нужен ручной запуск")
        return
    postponed = status == "postponed"
    kwargs = {"environment": environment, "export_date": export_date, "push": push, "use_llm": use_llm,
              "stages": stages, "chain": chain if postponed else chain + 1}
    if postponed and force:
        kwargs["force"] = True
    rm_daily_task.apply_async(kwargs=kwargs, countdown=delay, queue="risk_monitoring")
    logger.info(f"Ежедневный прогон {export_date}: {status} — "
                + (f"повтор через {delay} с" if postponed else f"продолжение №{chain + 1} через {delay} с"))


def _outcome(out: Any) -> str:
    """Итог прогона по результату ``_daily_run``: ``completed`` / ``partial`` / ``failed`` / ``postponed`` / ``skip``.

    ``postponed`` — только для даты без сохранённого прогона (новая дата): её никто, кроме повтора задачи, не
    запустит. Незавершённую дату (``stored``) продолжит страховка :func:`rm_daily_resume_task` — если повторять и
    здесь, повторы копились бы: страховка ставит свой запуск каждые ``DAILY_RESUME_EVERY_MIN`` минут.
    """
    if not isinstance(out, dict):
        return "skip"
    if out.get("status") == "done":
        return ((out.get("summary") or {}).get("pipeline") or {}).get("status") or "completed"
    if out.get("status") == "postponed" and not out.get("stored"):
        return "postponed"
    return "skip"   # already_done / already_running / отложенная незавершённая дата


@celery_app.task(bind=True, name="rm_daily_task", soft_time_limit=13500, time_limit=14100)
def rm_daily_task(self, environment: str, export_date: str, force: bool = False, push: bool = None,
                  use_llm: bool = True, stages: List[str] = None, chain: int = 0,
                  refresh: bool = False) -> Dict[str, Any]:
    """Ежедневный прогон за дату выгрузки (S0–S4) и сводка (``risk_monitoring.daily``).

    Args:
        environment: Окружение внешней системы.
        export_date: Дата выгрузки ЕИС ``ГГГГ-ММ-ДД``.
        force: Пересобрать готовую сводку (режим отладки; документы всё равно повторно не анализируются).
        push: Записывать результаты этапов во внешнюю БД (по умолчанию ``settings.DAILY_PUSH``).
        use_llm: Резюме пишет модель.
        stages: Этапы (по умолчанию все).
        chain: Номер автоматического продолжения (``partial`` / ``failed`` доделываются сами, см. :func:`_continue`).
        refresh: Дозагрузка за обработанную дату: прогон и при готовой сводке (новые документы, затронутые закупки,
            сводка); без режима отладки. Продолжения такого прогона — обычные (сводка уже не готова).

    Returns:
        Dict[str, Any]: ``status`` (``done`` / ``already_done`` / ``already_running``), ``date``, ``summary``.
    """
    from celery_app import already_succeeded

    if already_succeeded(self):
        return self.AsyncResult(self.request.id).result
    from configs import settings

    push = settings.DAILY_PUSH if push is None else push
    if force and (self.request.delivery_info or {}).get("redelivered"):
        # сообщение задачи, оборванной пересборкой, брокер вернул через несколько часов: его force относится к старому
        # запросу — готовую с тех пор сводку не пересобираем (21.10.2026: лишние прогоны за 2026-07-03)
        logger.info(f"rm_daily_task[{self.request.id}]: повторная доставка — force не применяется")
        force = False
    if refresh and (self.request.delivery_info or {}).get("redelivered"):
        refresh = False   # то же для дозагрузки: готовая с тех пор сводка уже учла её документы
    try:
        out = asyncio.run(_pulsed(_daily_run(environment, export_date, force, push, use_llm, stages, refresh),
                                  self.name, self.request.id))
    except BaseException as e:
        # прогон упал или снят по лимиту времени (failed уже сохранён в DailyRun.run) — повтор позже
        if isinstance(e, Exception) or type(e).__name__ == "SoftTimeLimitExceeded":
            _continue(environment, export_date, "failed", chain, push, use_llm, stages)
        raise
    _continue(environment, export_date, _outcome(out), chain, push, use_llm, stages, force=force)
    return out


@celery_app.task(bind=True, name="rm_daily_watchdog_task", soft_time_limit=13500, time_limit=14100)
def rm_daily_watchdog_task(self) -> Dict[str, Any]:
    """Страховка по расписанию: если Laravel не вызвал прогон за последнюю дату выгрузки, запускает его сам.

    Окружение — ``settings.DAILY_ENVIRONMENT``; дата — последняя ``exact_date`` архивов ЕИС не позже сегодня.
    Готовую или идущую сводку не трогает (``_daily_run``).

    Returns:
        Dict[str, Any]: Результат прогона или причина пропуска.
    """
    from celery_app import already_succeeded

    if already_succeeded(self):
        return self.AsyncResult(self.request.id).result
    from configs import settings

    if not settings.DAILY_WATCHDOG_ENABLED:
        return {"skipped": "DAILY_WATCHDOG_ENABLED = False"}

    async def run() -> Dict[str, Any]:
        """Последняя дата выгрузки и прогон за неё."""
        from datetime import date

        from configs.http_client_manager import HTTPClientManager
        from risk_monitoring import daily

        async with HTTPClientManager(timeout=60.0) as mgr:
            probe = daily.DailyRun(mgr, settings.DAILY_ENVIRONMENT, None)
            rows = await probe._query("latest_export_date.sql", head=[date.today().isoformat()])
        last = rows[0].get("exact_date") if rows else None
        if not last:
            return {"skipped": "нет выгрузок ЕИС"}
        logger.info(f"Страховка ежедневного прогона: последняя выгрузка {str(last)[:10]} ({settings.DAILY_ENVIRONMENT})")
        res = await _daily_run(settings.DAILY_ENVIRONMENT, str(last)[:10], False, settings.DAILY_PUSH, True)
        res["_date"] = str(last)[:10]
        return res

    # сбой до или во время прогона: дата и отметка failed сохранены — продолжение поставит rm_daily_resume_task
    out = asyncio.run(_pulsed(run(), self.name, self.request.id))
    if isinstance(out, dict) and out.get("_date"):
        _continue(settings.DAILY_ENVIRONMENT, out.pop("_date"), _outcome(out), 0, settings.DAILY_PUSH, True, None)
    return {k: v for k, v in out.items() if k != "summary"} if isinstance(out, dict) else out


def refresh_date(now: Optional[Any] = None, days_back: int = 1) -> str:
    """Дата ночной дозагрузки: ``days_back`` дней назад по московскому времени (расписание — по Москве).

    Args:
        now: Текущее время (для тестов); ``None`` — сейчас.
        days_back: Сколько дней назад.

    Returns:
        str: ``ГГГГ-ММ-ДД``.
    """
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    msk = ZoneInfo("Europe/Moscow")
    now = now.astimezone(msk) if now is not None else datetime.now(msk)
    return (now.date() - timedelta(days=int(days_back))).isoformat()


@celery_app.task(bind=True, name="rm_daily_refresh_task", soft_time_limit=120, time_limit=180)
def rm_daily_refresh_task(self) -> Dict[str, Any]:
    """Ночная дозагрузка (16.12.2026): ставит ``rm_daily_task`` за вчерашнюю дату с ``refresh = True`` — то же, что
    ``POST /risk-monitoring/daily {"date": <вчера>, "refresh": true}`` для окружения установки (``DAILY_ENVIRONMENT``).

    Идущий прогон за эту дату второй раз не запустится (защита ``_daily_run``); продолжения при сбое — обычные.

    Returns:
        Dict[str, Any]: ``queued`` (id задачи) и ``date`` или ``skipped`` (причина).
    """
    from configs import settings

    if not getattr(settings, "DAILY_REFRESH_ENABLED", False):
        return {"skipped": "DAILY_REFRESH_ENABLED = False"}
    day = refresh_date(days_back=int(getattr(settings, "DAILY_REFRESH_DAYS_BACK", 1)))
    env = settings.DAILY_ENVIRONMENT
    task = rm_daily_task.apply_async(args=[env, day], kwargs={"refresh": True, "push": settings.DAILY_PUSH},
                                     queue="risk_monitoring")
    logger.info(f"Ночная дозагрузка за {day} ({env}): rm_daily_task[{task.id}]")
    return {"queued": task.id, "date": day, "env": env}


async def _run_alive(env: str, export_date: str) -> bool:
    """Идёт ли прогон за дату: блокировку ``rm_daily:<env>:<дата>`` держит живой процесс.

    Отметка «выполняется» со свежим пульсом остаётся и после перезапуска воркера — по ней продолжение ждало
    устаревания пульса (02.11.2026). Если блокировку проверить не удалось — считаем, что прогон идёт.
    """
    from configs.ai_repo import AIRepo

    try:
        async with AIRepo() as repo:
            async with repo.advisory_lock(f"rm_daily:{env}:{export_date}") as got:
                return not got
    except Exception as e:  # noqa: BLE001 — без проверки не запускаем второй прогон
        logger.warning(f"Блокировка прогона {export_date} не проверена: {type(e).__name__}: {e}")
        return True


@celery_app.task(bind=True, name="rm_daily_resume_task", soft_time_limit=300, time_limit=360)
def rm_daily_resume_task(self) -> Dict[str, Any]:
    """Страховка по расписанию (каждые ``DAILY_RESUME_EVERY_MIN`` минут): незавершённые ежедневные прогоны
    (``partial``, ``failed``, оборванный ``running``) за последние ``DAILY_RESUME_LOOKBACK_HOURS`` часов ставятся
    на продолжение — если продолжение после самого прогона не поставилось (перезапуск контейнера, потерянное
    сообщение).

    Не трогает: идущий прогон (свежий пульс), только что обновлённый (продолжение уже стоит в очереди), прогон,
    исчерпавший ``DAILY_CONTINUE_MAX_ATTEMPTS`` запусков.

    Returns:
        Dict[str, Any]: ``queued`` — даты, поставленные на продолжение; ``skipped`` — пропущенные с причиной.
    """
    from configs import settings

    if not settings.DAILY_CONTINUE_ENABLED:
        return {"skipped": "DAILY_CONTINUE_ENABLED = False"}

    async def run() -> Dict[str, Any]:
        """Незавершённые прогоны и решение по каждому."""
        from datetime import datetime, timezone

        from configs.ai_repo import AIRepo
        from risk_monitoring import daily

        env = settings.DAILY_ENVIRONMENT.lower()
        async with AIRepo() as repo:
            rows = await repo.list_rm_unfinished(env, daily.KIND, settings.DAILY_RESUME_LOOKBACK_HOURS)
        queued, skipped = [], []
        now = datetime.now(timezone.utc)
        for r in rows:
            ai = r["ai_analysis"] or {}
            d = ai.get("date") or daily.key_date(r["external_id"])
            pipe = ai.get("pipeline") or {}
            if r["status"] == "running" and await _run_alive(env, d):
                skipped.append({"date": d, "reason": "идёт"})
                continue
            age = (now - r["analyzed_at"]).total_seconds() if r.get("analyzed_at") else None
            if r["status"] != "running" and age is not None and age < settings.DAILY_RETRY_FAILED_DELAY_SEC + 300:
                skipped.append({"date": d, "reason": "продолжение уже запланировано"})
                continue
            if int(pipe.get("attempt") or 0) >= settings.DAILY_CONTINUE_MAX_ATTEMPTS:
                skipped.append({"date": d, "reason": f"запусков {pipe.get('attempt')} — нужен ручной запуск"})
                continue
            # срок жизни — до следующей проверки: если воркер занят и продолжение не взято, следующая проверка
            # поставит его снова, а не добавит второе (копились десятки одинаковых rm_daily_task)
            rm_daily_task.apply_async(kwargs={"environment": settings.DAILY_ENVIRONMENT, "export_date": d,
                                              "push": settings.DAILY_PUSH}, queue="risk_monitoring",
                                      expires=settings.DAILY_RESUME_EVERY_MIN * 60)
            queued.append(d)
        if queued:
            logger.info(f"Незавершённые ежедневные прогоны поставлены на продолжение: {queued}")
        return {"queued": queued, "skipped": skipped}

    return asyncio.run(run())


@celery_app.task(bind=True, name="rm_reparse_checks_task", soft_time_limit=10500, time_limit=10800)
def rm_reparse_checks_task(self, environment: str, since: str, push: bool = True, kind: str = "checks") -> Dict[str, Any]:
    """Пересборка фактов контрольных проверок за период без модели (18.11.2026).

    Факты проверок (``ai_analysis.facts``) строятся при анализе XML один раз, поэтому исправления разбора
    (``xml_events.check_facts``) не меняют факты уже загруженных документов — их нужно пересобрать. Задача не
    вызывает модель и меняет только ветку ``facts`` сохранённого ``ai_analysis`` у документов проверок
    (``risk_monitoring.reparse_checks``). Безопасна для повторного запуска.

    Args:
        environment: Окружение внешней системы (``X-API-Database``).
        since: Начало периода ``ГГГГ-ММ-ДД``.
        push: Записывать результат во внешнюю БД (``False`` — только подсчёт).
        kind: ``checks`` — документы проверок; ``executions`` — сведения об исполнении контрактов (даты подписания
            документов о приёмке, 21.12.2026).

    Returns:
        Dict[str, Any]: ``scanned``, ``updated``, ``unchanged``, ``errors``.
    """
    from celery_app import already_succeeded

    if already_succeeded(self):
        return self.AsyncResult(self.request.id).result
    from configs.http_client_manager import HTTPClientManager
    from risk_monitoring import reparse_checks
    from risk_monitoring.xml_event_analyzer import XmlEventAnalyzer

    async def run() -> Dict[str, Any]:
        """Создаёт анализатор без модели и пересобирает факты за период."""
        async with HTTPClientManager(timeout=180.0) as mgr:
            analyzer = XmlEventAnalyzer(mgr, environment, push_results=push, use_llm=False)
            try:
                return await reparse_checks.reparse(analyzer, since, push=push, kind=kind)
            finally:
                if getattr(analyzer, "own_archives", True):
                    analyzer.archives.close()

    out = asyncio.run(_pulsed(run(), self.name, self.request.id))
    logger.info(f"Риск-мониторинг, пересборка фактов ({kind}) с {since}: {out}")
    return out


# --- догрузка заявок итоговых протоколов в rm_bids (признаки сговора, 10.12.2026) ---------------------------------

BIDS_RUN_KIND = "bids_backfill_run"   # ai_rm_results: ход догрузки (одна строка на окружение, id 0)


async def bids_backfill_step(environment: str, after_id: int = 0) -> Dict[str, Any]:
    """Одна страница догрузки: XML итоговых протоколов и уклонения после ``after_id`` → строки ``rm_bids``.

    Только читает XML из архивов ЕИС и пишет внутреннюю таблицу: результаты XML и закупок, оценки и внешняя БД не
    меняются, поэтому режим отладки не нужен. Повторный запуск не дублирует строки (замена по XML).

    Args:
        environment: Окружение.
        after_id: id XML, после которого продолжать.

    Returns:
        Dict[str, Any]: ``xml`` (прочитано), ``rows`` (строк записано), ``errors``, ``after_id`` (последний id
        страницы; ``None`` — страниц больше нет).
    """
    from configs.ai_repo import AIRepo
    from configs.http_client_manager import HTTPClientManager
    from risk_monitoring import collusion, xml_events
    from risk_monitoring.xml_event_analyzer import XmlEventAnalyzer

    env = environment.lower()
    out = {"xml": 0, "rows": 0, "errors": 0, "after_id": None}
    async with HTTPClientManager(timeout=180.0) as mgr, AIRepo() as repo:
        an = XmlEventAnalyzer(mgr, environment, push_results=False, use_llm=False, repo=repo)
        try:
            ids = [int(r["id"]) for r in await an._query("bid_xml_ids.sql", head=[int(after_id)],
                                                          tags=sorted(collusion.EVASION_TAGS))]
            if not ids:
                return out
            out["after_id"] = ids[-1]
            for row in await an._meta(ids):
                try:
                    tag, _, body, _ = await an._parse(row)
                    facts = xml_events.extract_facts(tag, body)
                    rows = collusion.bid_rows(env, int(row["id"]), row.get("risk_monitoring_contract_id"), tag,
                                              facts.get("published_at") or facts.get("doc_date") or row.get("exact_date"),
                                              collusion.extract_bids(tag, body), collusion.evasion_party(tag, facts))
                    out["rows"] += await repo.replace_bids(env, int(row["id"]), rows)
                    out["xml"] += 1
                except Exception as e:  # noqa: BLE001 — один XML не останавливает догрузку
                    out["errors"] += 1
                    logger.warning(f"Заявки XML {row.get('id')} не догружены: {type(e).__name__}: {e}")
        finally:
            an.archives.close()
    return out


@celery_app.task(bind=True, name="rm_bids_backfill_task", soft_time_limit=10500, time_limit=10800)
def rm_bids_backfill_task(self, environment: str, after_id: int = 0) -> Dict[str, Any]:
    """Догрузка заявок в ``rm_bids`` по страницам: страница → следующая задача, пока XML не кончатся. Ход — в
    ``ai_rm_results`` (``BIDS_RUN_KIND``, id 0): ``after_id``, накопленные ``xml`` / ``rows`` / ``errors``."""
    out = asyncio.run(_pulsed(bids_backfill_step(environment, after_id), self.name, self.request.id))
    asyncio.run(_bids_progress(environment, out))
    if out.get("after_id"):
        rm_bids_backfill_task.apply_async(args=[environment, out["after_id"]], queue="risk_monitoring")
    else:
        logger.info(f"Догрузка заявок ({environment}) завершена")
    return out


async def _bids_progress(environment: str, step: Dict[str, Any]) -> None:
    """Накопленный ход догрузки заявок (``status``: ``running`` / ``done``)."""
    from configs.ai_repo import AIRepo

    env = environment.lower()
    async with AIRepo() as repo:
        state = ((await repo.get_rm_results(env, BIDS_RUN_KIND, [0])).get(0) or {}).get("ai_analysis") or {}
        for k in ("xml", "rows", "errors"):
            state[k] = int(state.get(k) or 0) + int(step.get(k) or 0)
        state.update(after_id=step.get("after_id") or state.get("after_id"), updated_at=_now_iso(),
                     status="running" if step.get("after_id") else "done")
        await repo.save_rm_result(env, BIDS_RUN_KIND, 0, state, False)


async def start_bids_backfill(environment: str, restart: bool = False) -> Dict[str, Any]:
    """Запуск догрузки заявок (эндпоинт): идущая не перезапускается без ``restart``; ``restart`` — с начала."""
    from configs.ai_repo import AIRepo

    env = environment.lower()
    async with AIRepo() as repo:
        state = ((await repo.get_rm_results(env, BIDS_RUN_KIND, [0])).get(0) or {}).get("ai_analysis") or {}
        if state.get("status") == "running" and not restart:
            return {**state, "started": False}
        after = 0 if restart or state.get("status") != "running" else int(state.get("after_id") or 0)
        state = {"status": "running", "xml": 0, "rows": 0, "errors": 0, "after_id": after,
                 "started_at": _now_iso(), "updated_at": _now_iso()}
        await repo.save_rm_result(env, BIDS_RUN_KIND, 0, state, False)
    rm_bids_backfill_task.apply_async(args=[environment, after], queue="risk_monitoring")
    return {**state, "started": True}


# --- выписки ЕГРЮЛ (risk_monitoring/egrul.py, связанность участников, 10.12.2026) ---------------------------------

EGRUL_RUN_KIND = "egrul_run"   # ai_rm_results: ход последнего прогона (id 0)


async def egrul_check(environment: str, inns: Optional[List[str]] = None, force: bool = False,
                      limit: Optional[int] = None, recalc_orgs: Optional[bool] = None) -> Dict[str, Any]:
    """Прогон выписок ЕГРЮЛ: запрос в ФНС через API внешней системы, разбор PDF, запись во внутреннюю БД
    (``rm_egrul``) и разбора — в ``egrul_extracts.ai_analysis`` внешней системы.

    Args:
        environment: Окружение; модуль работает только в ``EGRUL_ENVS``.
        inns: ИНН для проверки; ``None`` — кандидаты из профилей организаций (:func:`egrul.candidates`).
        force: Запросить и свежие выписки (моложе ``EGRUL_REFRESH_DAYS``).
        limit: Не больше выписок (по умолчанию ``EGRUL_MAX_PER_RUN``).
        recalc_orgs: Поставить в очередь пересчёт организаций, зависящих от новых выписок (:func:`egrul.dependents`);
            ``None`` — по ``EGRUL_RECALC_ORGS`` (16.12.2026).

    Returns:
        Dict[str, Any]: ``candidates``, ``requested`` (новых запросов в ФНС), ``reused`` (взята уже сохранённая во
        внешней системе выписка), ``fresh`` (пропущено: разбор свежий), ``not_found``,
        ``errors``, ``stopped`` (ФНС ограничила запросы — прогон прерван), ``inns`` (запрошенные),
        ``updated`` (ИНН с новым разбором), ``orgs_queued`` (организаций в очереди на пересчёт).
    """
    import asyncio as _asyncio

    from configs import settings
    from configs.ai_repo import AIRepo
    from configs.http_client_manager import HTTPClientManager
    from risk_monitoring import egrul
    from risk_monitoring.risk_monitoring_api import RiskMonitoringAPI

    env = environment.lower()
    if env not in tuple(getattr(settings, "EGRUL_ENVS", ())):
        return {"status": "disabled", "env": env}
    out: Dict[str, Any] = {"candidates": 0, "requested": 0, "fresh": 0, "not_found": 0, "errors": 0,
                           "stopped": None, "inns": []}
    recalc = bool(getattr(settings, "EGRUL_RECALC_ORGS", True)) if recalc_orgs is None else bool(recalc_orgs)
    async with HTTPClientManager(timeout=float(settings.EGRUL_TIMEOUT_SEC) + 15) as mgr, AIRepo() as repo:
        # профили организаций (внутренняя БД): кандидаты на выписку и зависимые организации для пересчёта
        orgs: List[Tuple[int, Dict[str, Any]]] = []
        if inns is None or recalc:
            after = 0
            while True:
                page = await repo.list_rm_page(env, "organisation", after, 500)
                if not page:
                    break
                orgs += [(int(r["external_id"]), r.get("ai_analysis") or {}) for r in page]
                after = int(page[-1]["external_id"])
        if inns is None:
            todo = egrul.candidates([ai for _, ai in orgs])
        else:
            todo = [(str(i).strip(), "по запросу") for i in inns if egrul.UL_INN_RE.match(str(i).strip())]
        out["candidates"] = len(todo)
        stored = await repo.egrul_rows(env, [i for i, _ in todo])
        client = egrul.EgrulClient(mgr, env, timeout=float(settings.EGRUL_TIMEOUT_SEC))
        api = RiskMonitoringAPI(mgr, env)
        # выписки, уже сохранённые во внешней системе (в т. ч. запрошенные через сайт): последняя по ИНН не старше
        # EGRUL_REFRESH_DAYS берётся вместо нового запроса в ФНС
        existing: Dict[str, Dict[str, Any]] = {}
        if not force and todo:
            try:
                existing = await _egrul_existing(mgr, env, [i for i, _ in todo], int(settings.EGRUL_REFRESH_DAYS))
            except Exception as e:  # noqa: BLE001 — без этого запроса просто запросим в ФНС
                logger.warning(f"ЕГРЮЛ: сохранённые выписки не прочитаны: {type(e).__name__}: {e}")
        out["reused"] = 0
        updated: List[str] = []
        cap = int(limit or settings.EGRUL_MAX_PER_RUN)
        for inn, why in todo:
            if out["requested"] >= cap:
                break
            # свежая у нас — пропуск, если только во внешней системе не появилась новая (запрошенная через сайт):
            # её разбираем без запроса в ФНС
            if not force and not egrul.is_due(stored.get(inn), int(settings.EGRUL_REFRESH_DAYS),
                                                retry_days=int(getattr(settings, "EGRUL_RETRY_DAYS", 1))) \
                    and not egrul.newer_available(stored.get(inn), existing.get(inn)):
                out["fresh"] += 1
                continue
            data = existing.get(inn)
            asked = data is None                 # запрос в ФНС (после него — пауза)
            if asked:
                out["requested"] += 1
                out["inns"].append(inn)
            else:
                out["reused"] += 1
            try:
                if data is None:
                    data = await client.request_extract(inn)
                doc = data.get("document") or {}
                text = ""
                try:
                    text = egrul.text_from_pdf(await client.download_pdf(int(data["id"]), doc.get("sha256")))
                except Exception as e:  # noqa: BLE001 — без PDF остаются краткие реквизиты ФНС
                    logger.warning(f"ЕГРЮЛ {inn}: PDF не прочитан: {type(e).__name__}: {e}")
                prof = egrul.parse_extract(text, data.get("source_data"))
                prof["reason"] = why
                await repo.save_egrul(env, inn, int(data["id"]), doc.get("sha256"), data.get("name"), prof, None)
                updated.append(inn)
                try:
                    await client.push_analysis(api, int(data["id"]), {
                        "summary": egrul.summary(prof, data.get("name")), "profile": prof,
                        "flags": egrul.flags(prof, young_months=int(settings.EGRUL_YOUNG_MONTHS)),
                        "analyzed_at": _now_iso()})
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"ЕГРЮЛ {inn}: разбор не записан во внешнюю систему: {type(e).__name__}: {e}")
            except egrul.EgrulError as e:
                if e.status == 404:
                    out["not_found"] += 1
                else:
                    out["errors"] += 1
                # ошибка не затирает выписку, полученную раньше (CAPTCHA при обновлении и т. п., 16.12.2026):
                # строка с ошибкой пишется, только если хорошей выписки по ИНН у нас нет
                if (stored.get(inn) or {}).get("extract_id") is None:
                    await repo.save_egrul(env, inn, None, None, None, None, str(e)[:500])
                else:
                    logger.warning(f"ЕГРЮЛ {inn}: обновить не удалось, остаётся прежняя выписка: {e}")
                if e.stop:
                    out["stopped"] = str(e)[:300]
                    logger.warning(f"ЕГРЮЛ: ФНС ограничила запросы, прогон прерван: {e}")
                    break
            except Exception as e:  # noqa: BLE001
                out["errors"] += 1
                logger.warning(f"ЕГРЮЛ {inn}: {type(e).__name__}: {e}")
            if asked:
                await _asyncio.sleep(float(settings.EGRUL_PAUSE_SEC))
        out["updated"] = len(updated)
        out["orgs_queued"] = 0
        if recalc and updated:
            ids = egrul.dependents(orgs, updated)
            chunk = max(1, int(getattr(settings, "EGRUL_RECALC_CHUNK", 200)))
            for i in range(0, len(ids), chunk):
                # меняются блок ЕГРЮЛ, связи и риски на калибровке; резюме — моделью (EGRUL_RECALC_USE_LLM), иначе
                # шаблон заменил бы резюме, написанное моделью
                rm_analyze_orgs_task.apply_async(
                    args=[ids[i:i + chunk], environment],
                    kwargs={"use_llm": bool(getattr(settings, "EGRUL_RECALC_USE_LLM", True))},
                    queue="risk_monitoring")
            out["orgs_queued"] = len(ids)
            if ids:
                logger.info(f"ЕГРЮЛ: новых разборов {len(updated)}, в очереди пересчёт организаций: {len(ids)}")
        await repo.save_rm_result(env, EGRUL_RUN_KIND, 0, {**out, "finished_at": _now_iso()}, False)
    return out


async def _egrul_existing(mgr: Any, env: str, inns: List[str], days: int) -> Dict[str, Dict[str, Any]]:
    """Последняя выписка по каждому ИНН из ``egrul_extracts`` внешней БД не старше ``days`` дней — в виде ``data``
    ответа API (``id``, ``name``, ``source_data``, ``document.sha256``)."""
    import json as _json
    from datetime import date as _date, timedelta as _td

    from configs.config import Config
    from configs.data_fetcher import DataFetcher
    from risk_monitoring import rm_sql

    db = Config().get_database_config(env)
    fetcher = DataFetcher(db.url, db.headers, mgr)
    since = (_date.today() - _td(days=days)).isoformat()
    out: Dict[str, Dict[str, Any]] = {}
    for r in await rm_sql.fetch_rows(fetcher, "egrul_extracts_by_inn.sql", head=[since], inns=inns):
        inn = str(r.get("inn") or "")
        if inn in out:          # строки отсортированы: первая по ИНН — самая свежая
            continue
        sd = r.get("source_data")
        if isinstance(sd, str):
            try:
                sd = _json.loads(sd)
            except ValueError:
                sd = None
        out[inn] = {"id": int(r["id"]), "name": r.get("name"), "source_data": sd or {},
                    "document": {"sha256": r.get("sha256")}}
    return out


@celery_app.task(bind=True, name="rm_egrul_task", soft_time_limit=21000, time_limit=21600)
def rm_egrul_task(self, environment: str, inns: Optional[List[str]] = None, force: bool = False,
                  limit: Optional[int] = None, recalc_orgs: Optional[bool] = None) -> Dict[str, Any]:
    """Фоновый прогон выписок ЕГРЮЛ (:func:`egrul_check`); затем — пересчёт зависимых организаций
    (``EGRUL_RECALC_ORGS``), после него связи видны в профилях."""
    return asyncio.run(_pulsed(egrul_check(environment, inns, force, limit, recalc_orgs), self.name,
                               self.request.id))


@celery_app.task(bind=True, name="rm_egrul_nightly_task", soft_time_limit=300, time_limit=360)
def rm_egrul_nightly_task(self) -> Dict[str, Any]:
    """Ночная задача ЕГРЮЛ (16.12.2026): для окружения установки, если оно в ``EGRUL_ENVS``, ставит прогон по
    кандидатам из профилей организаций — не больше ``EGRUL_NIGHTLY_LIMIT`` выписок, затем пересчёт зависимых
    организаций. Без этой задачи выписки появлялись только по ручному ``POST /egrul/check``.

    Returns:
        Dict[str, Any]: ``queued`` (id задачи) или ``skipped`` (причина).
    """
    from configs import settings

    if not getattr(settings, "EGRUL_NIGHTLY_ENABLED", False):
        return {"skipped": "EGRUL_NIGHTLY_ENABLED = False"}
    env = str(getattr(settings, "DAILY_ENVIRONMENT", "") or "").lower()
    if env not in tuple(getattr(settings, "EGRUL_ENVS", ())):
        return {"skipped": f"окружение {env!r} не в EGRUL_ENVS"}
    task = rm_egrul_task.apply_async(args=[env], kwargs={"limit": int(settings.EGRUL_NIGHTLY_LIMIT)},
                                     queue="risk_monitoring")
    return {"queued": task.id, "env": env, "limit": int(settings.EGRUL_NIGHTLY_LIMIT)}


@celery_app.task(bind=True, name="rm_recalc_scope_task", soft_time_limit=900, time_limit=1200)
def rm_recalc_scope_task(self, environment: str, scopes: List[str], force: bool = False, use_llm: bool = True,
                         dry_run: bool = False, portion: Optional[int] = None) -> Dict[str, Any]:
    """Разовый пересчёт карточек и организаций после исправлений расчёта (21.12.2026, реестр замечаний).

    Отбирает карточки и организации по охватам (:mod:`risk_monitoring.recalc_scope`) и ставит цепочку Celery:
    порции ``rm_analyze_contracts_task`` (``analyze_documents = False`` — только сборка по готовым результатам
    файлов и XML), последней — ``rm_analyze_orgs_task`` для организаций охвата ``customer_mismatch``. Цепочка — чтобы
    порции шли по очереди и профили организаций собирались уже по пересчитанным карточкам.

    Без ``force`` карточка с прежними входными данными (``input_hash``) не пересчитывается; после исправлений
    21.12.2026 входные данные паспорта меняются у всех карточек, поэтому ``force`` нужен только для повторного прогона
    с теми же данными. ``force`` проверяется в API (режим отладки).

    Args:
        environment: Окружение внешней системы (``X-API-Database``).
        scopes: Охваты: ``ctr017``, ``customer_mismatch``, ``all``.
        force: Пересчитать карточки даже с прежними входными данными.
        use_llm: Резюме карточек и организаций пишет модель (иначе — шаблон).
        dry_run: Только отобрать и посчитать, ничего не ставить в очередь.
        portion: Карточек в порции (по умолчанию ``settings.RM_RECALC_PORTION``).

    Returns:
        Dict[str, Any]: ``by_scope``, ``contracts``, ``organisations``, ``portions``; без ``dry_run`` — ``tasks``
        (id задач цепочки по порядку, последняя — последняя в цепочке) и ``status = scheduled``.
    """
    from celery import chain
    from configs import settings
    from configs.config import Config
    from configs.data_fetcher import DataFetcher
    from configs.http_client_manager import HTTPClientManager
    from risk_monitoring import recalc_scope

    async def pick() -> Dict[str, Any]:
        """Отбор id во внешней БД (только чтение)."""
        db = Config().get_database_config(environment)
        async with HTTPClientManager(timeout=180.0) as mgr:
            return await recalc_scope.select(DataFetcher(db.url, db.headers, mgr), scopes)

    sel = asyncio.run(pick())
    size = int(portion or getattr(settings, "RM_RECALC_PORTION", 100))
    portions = recalc_scope.chunks(sel["contracts"], size)
    out: Dict[str, Any] = {"by_scope": sel["by_scope"], "contracts": len(sel["contracts"]),
                           "organisations": len(sel["organisations"]), "organisation_ids": sel["organisations"][:200],
                           "portions": len(portions), "force": force}
    if dry_run:
        out["status"] = "dry_run"
        out["contract_ids_sample"] = sel["contracts"][:50]
        return out
    steps = [rm_analyze_contracts_task.si(p, environment, force, True, use_llm, False, False)
             .set(queue="risk_monitoring") for p in portions]
    if sel["organisations"]:
        steps.append(rm_analyze_orgs_task.si(sel["organisations"], environment, ("customer", "supplier"), None, True,
                                             use_llm, False, False).set(queue="risk_monitoring"))
    if not steps:
        out["status"] = "nothing"
        return out
    res = chain(*steps).apply_async()
    task_ids, r = [], res
    while r is not None:
        task_ids.append(r.id)
        r = r.parent
    out.update(status="scheduled", tasks=list(reversed(task_ids)), last_task=res.id)
    logger.info(f"Разовый пересчёт {scopes} ({environment}): карточек {out['contracts']}, порций {len(portions)}, "
                f"организаций {out['organisations']}, force={force}; последняя задача {res.id}")
    return out
