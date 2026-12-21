"""Эндпоинты риск-мониторинга (новые; существующие эндпоинты ``main.py`` не меняются).

* ``POST /risk-monitoring/files/analysis`` — анализ файлов по id → AI-паспорт документа;
* ``POST /risk-monitoring/xml/analysis`` — анализ XML ЕИС по id → событие;
* ``POST /risk-monitoring/contracts/analysis`` — анализ закупки/контракта по id карточки → паспорт, комплект, риски, балл;
* ``POST /risk-monitoring/organisations/analysis`` — аналитика организации как заказчика и поставщика
  (принимается и написание ``/organizations/analysis``);
* ``POST /risk-monitoring/typal-clauses/load`` и ``/typal-clauses/xml`` — загрузка типовых положений (223-ФЗ);
* ``GET /risk-monitoring/typal-clauses/customer/{inn}`` — положение заказчика (собственное или типовое);
* ``POST /risk-monitoring/regulation-rules/load`` и ``/regulation-rules/xml`` — реестр правил нормирования ЕИС
  (ст. 19 44-ФЗ: перечни с предельными ценами, нормативные затраты);
* ``POST /risk-monitoring/legal-acts`` — загрузка редакции нормативного акта (PDF / HTML / TXT);
  ``GET /risk-monitoring/legal-acts`` — загруженные редакции; ``GET /risk-monitoring/legal-acts/check`` — проверка
  ссылки на норму;
* ``POST /risk-monitoring/daily`` — ежедневный прогон за дату выгрузки и сводка; ``GET /risk-monitoring/daily/{date}`` —
  готовая сводка;
* ``POST /risk-monitoring/summary/{week|month}`` — сводка за неделю / месяц из ежедневных сводок;
  ``GET /risk-monitoring/summary/{week|month}/{period}`` — готовая сводка (``2026-W43`` / ``2026-10``);
* ``GET /risk-monitoring/snapshots/{contract|organisation}/{id}`` — срезы оценки объекта по датам;
  ``POST /risk-monitoring/snapshots/seed`` — начальное заполнение срезов из сохранённых результатов;
* ``POST /risk-monitoring/contracts/history`` — история оценки закупок на даты их событий (только код, ряд срезов);
  ``POST /risk-monitoring/contracts/history/all`` — то же по всем проанализированным закупкам (фоном, страницами),
  ``GET /risk-monitoring/contracts/history/all`` — ход прохода;
* ``POST /risk-monitoring/decay/recalc`` — пересчёт затухания всех закупок вне расписания;
* ``POST /risk-monitoring/bids/backfill`` — догрузка заявок прошлых итоговых протоколов во внутреннюю таблицу
  ``rm_bids`` (признаки сговора), ``GET /risk-monitoring/bids/backfill`` — ход догрузки;
* ``POST /risk-monitoring/egrul/check`` — выписки ЕГРЮЛ по кандидатам (или по списку ИНН) и разбор,
  ``GET /risk-monitoring/egrul`` — итог последнего прогона и сохранённые выписки;
* ``POST /risk-monitoring/rules/recalc`` — разовая пересборка закупок, чьи правила портала расходятся с результатом;
* ``POST /risk-monitoring/organisations/history`` — аналитика организаций на каждый день (ряд срезов);
* ``GET /risk-monitoring/summary/range?since=&until=`` — сводка за произвольный период по срезам оценки;
* ``GET /risk-monitoring/organisations/{id}/profile?since=&until=`` (или ``months=``) — профиль организации за
  произвольный период, сразу в ответе, без модели и без записи;
* статус задачи — существующий ``GET /task/{task_id}``.

Окружение внешней системы — заголовок ``X-API-Database`` (как в остальных эндпоинтах).
Повторный анализ уже проанализированных документов (``force``, ``recompute``) разрешён только
в режиме отладки (``configs.settings.RISK_MONITORING_DEBUG``).
"""
from typing import Any, List, Optional

from fastapi import APIRouter, Header, HTTPException, Request, status
from pydantic import Field, field_validator

from configs.schemas import ApiModel as BaseModel  # pydantic v2, число в строковом поле — строка (как в v1)

from configs.config import Config
from configs.logger import get_logger

logger = get_logger(__name__)

router = APIRouter(prefix="/risk-monitoring", tags=["risk-monitoring"])

MAX_IDS = 500


class AnalysisRequest(BaseModel):
    """Запрос на анализ по списку id.

    Attributes:
        ids: id записей (``risk_monitoring_files`` или ``risk_monitoring_eis_xml_sources``).
        force: Повторно проанализировать уже проанализированные (только режим отладки).
        recompute: Игнорировать кэш LLM (только режим отладки, только для файлов).
        push: Записывать результат во внешнюю БД (``false`` — пробный прогон, результат в задаче).
        include_analysis: Вернуть ``ai_analysis`` в результате задачи.
        analyze_files: Только для XML — сначала проанализировать ещё не проанализированные файлы,
            указанные в XML (вложения, печатная форма) или привязанные к нему.
        retry_unavailable: Только для файлов — ещё одна попытка файлам, исчерпавшим попытки из-за недоступности
            (``download_failed``); не режим отладки: готовые анализы не переделываются.
    """

    ids: List[int] = Field(..., min_length=1)
    force: bool = False
    recompute: bool = False
    push: bool = True
    include_analysis: bool = False
    analyze_files: bool = False
    retry_unavailable: bool = False

    @field_validator("ids")
    @classmethod
    def _check_ids(cls, v: List[int]) -> List[int]:
        """Не больше ``MAX_IDS``, только положительные, без повторов."""
        v = list(dict.fromkeys(int(i) for i in v))
        if len(v) > MAX_IDS:
            raise ValueError(f"не больше {MAX_IDS} id за запрос")
        if any(i <= 0 for i in v):
            raise ValueError("id должны быть положительными")
        return v


def _check_debug(req: AnalysisRequest) -> None:
    """Запрещает повторный анализ вне режима отладки."""
    if (req.force or req.recompute) and not Config.risk_monitoring_debug():
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="Повторный анализ (force/recompute) доступен только в режиме отладки (RISK_MONITORING_DEBUG)")


@router.post("/files/analysis", status_code=status.HTTP_202_ACCEPTED)
async def analyze_files(req: AnalysisRequest, x_api_database: str = Header(default="dev", alias="X-API-Database")):
    """Ставит в очередь анализ файлов ``risk_monitoring_files``.

    Уже проанализированные файлы (``ai_analysis.pipeline.status = completed``) пропускаются.

    Args:
        req: Список id и режимы.
        x_api_database: Окружение внешней системы.

    Returns:
        dict: ``task_id`` (статус — ``GET /task/{task_id}``), ``count``.
    """
    _check_debug(req)
    from risk_monitoring.tasks import rm_analyze_files_task

    task = rm_analyze_files_task.apply_async(
        args=[req.ids, x_api_database],
        kwargs={"force": req.force, "recompute": req.recompute, "push": req.push,
                "include_analysis": req.include_analysis, "retry_unavailable": req.retry_unavailable},
        queue="risk_monitoring")
    return {"task_id": task.id, "count": len(req.ids), "status": "queued"}


class RetryUnavailableRequest(BaseModel):
    """Повтор файлов, не скачавшихся с даты (``POST /files/retry-unavailable``).

    Attributes:
        since: Последняя неудачная попытка не раньше этой даты (YYYY-MM-DD).
        limit: Не больше файлов за запуск (1–5000).
        analyze_contracts: Пересчитать закупки проанализированных файлов (без ``force``).
    """

    since: str
    limit: int = Field(2000, ge=1, le=5000)
    analyze_contracts: bool = True

    @field_validator("since")
    @classmethod
    def _check_since(cls, v: str) -> str:
        """Дата YYYY-MM-DD."""
        from datetime import date

        try:
            return date.fromisoformat(v).isoformat()
        except ValueError:
            raise ValueError("since — дата ГГГГ-ММ-ДД") from None


@router.post("/files/retry-unavailable", status_code=status.HTTP_202_ACCEPTED)
async def retry_unavailable_files(req: RetryUnavailableRequest,
                                  x_api_database: str = Header(default="dev", alias="X-API-Database")):
    """Ставит в очередь повтор файлов, анализ которых не удался из-за недоступности, и пересчёт их закупок.

    19.12.2026: хранилище портала отдавало 403 на часть файлов ЕИС (с 09.12 и раньше); после исправления прав файлы
    отдаются, но исчерпавшие попытки сами больше не берутся. Готовые анализы не переделываются — режим отладки не нужен.

    Returns:
        dict: ``task_id`` (статус — ``GET /task/{task_id}``).
    """
    from risk_monitoring.tasks import rm_retry_unavailable_task

    task = rm_retry_unavailable_task.apply_async(args=[x_api_database, req.since, req.limit, req.analyze_contracts],
                                                 queue="risk_monitoring")
    return {"task_id": task.id, "since": req.since, "limit": req.limit, "status": "queued"}


@router.post("/xml/analysis", status_code=status.HTTP_202_ACCEPTED)
async def analyze_xml(req: AnalysisRequest, x_api_database: str = Header(default="dev", alias="X-API-Database")):
    """Ставит в очередь анализ XML ЕИС (``risk_monitoring_eis_xml_sources``) как событий.

    Уже проанализированные XML пропускаются.

    Args:
        req: Список id и режимы; ``analyze_files`` — сначала файлы событий (``recompute`` — для них).
        x_api_database: Окружение внешней системы.

    Returns:
        dict: ``task_id``, ``count``.
    """
    _check_debug(req)
    from risk_monitoring.tasks import rm_analyze_xml_task

    task = rm_analyze_xml_task.apply_async(
        args=[req.ids, x_api_database],
        kwargs={"force": req.force, "push": req.push, "include_analysis": req.include_analysis,
                "analyze_files": req.analyze_files, "recompute": req.recompute},
        queue="risk_monitoring")
    return {"task_id": task.id, "count": len(req.ids), "status": "queued"}


class PackageRequest(AnalysisRequest):
    """Запрос на анализ закупок/контрактов или организаций.

    Attributes:
        use_llm: Резюме пишет модель (иначе — шаблон).
        analyze_documents: Только для закупок — проанализировать файлы и XML, у которых нет результата ни во внешней
            БД, ни у нас (``false`` — только сборка по готовым результатам).
        roles: Только для организаций — секции ``customer`` и/или ``supplier``.
        period_months: Только для организаций — период аналитики, месяцев (по умолчанию 12).
        analyze_contracts: Только для организаций — сначала закупки организации за период: анализ файлов и XML без
            результата и сборка закупок (порциями, отдельными задачами), затем аналитика. Для новой организации
            (дозагрузка из ЕИС): без него аналитика собирается только из уже готовых результатов закупок. Уже
            проанализированное не пересчитывается. По умолчанию ``false`` — как раньше.
    """

    use_llm: bool = True
    analyze_documents: bool = True
    analyze_contracts: bool = False
    roles: List[str] = Field(default_factory=lambda: ["customer", "supplier"])
    period_months: Optional[int] = Field(default=None, ge=1, le=60)

    @field_validator("roles")
    @classmethod
    def _check_roles(cls, v: List[str]) -> List[str]:
        """Допустимые роли: ``customer``, ``supplier``."""
        bad = [r for r in v if r not in ("customer", "supplier")]
        if bad or not v:
            raise ValueError("roles: допустимо customer, supplier")
        return list(dict.fromkeys(v))


@router.post("/contracts/analysis", status_code=status.HTTP_202_ACCEPTED)
async def analyze_contracts(req: PackageRequest, x_api_database: str = Header(default="dev", alias="X-API-Database")):
    """Ставит в очередь анализ закупок/контрактов (``risk_monitoring_contracts``): паспорт, комплект,
    согласованность, сводные риски файлов, событий, правил и реестра 19.28, балл и резюме.

    Документы повторно не анализируются — берутся сохранённые результаты (внешняя БД, затем наше хранилище); файлы и
    XML без результата сначала анализируются (``analyze_documents``). Закупка пересчитывается, если изменились
    входные данные; ``force`` (только в режиме отладки) — пересчитать в любом случае.

    Args:
        req: id карточек и режимы (``push``, ``use_llm``, ``include_analysis``).
        x_api_database: Окружение внешней системы.

    Returns:
        dict: ``task_id``, ``count``.
    """
    _check_debug(req)
    from risk_monitoring.tasks import rm_analyze_contracts_task

    task = rm_analyze_contracts_task.apply_async(
        args=[req.ids, x_api_database],
        kwargs={"force": req.force, "push": req.push, "use_llm": req.use_llm, "include_analysis": req.include_analysis,
                "analyze_documents": req.analyze_documents},
        queue="risk_monitoring")
    return {"task_id": task.id, "count": len(req.ids), "status": "queued"}


@router.post("/organisations/analysis", status_code=status.HTTP_202_ACCEPTED)
@router.post("/organizations/analysis", status_code=status.HTTP_202_ACCEPTED, include_in_schema=False)
async def analyze_organisations(req: PackageRequest, x_api_database: str = Header(default="dev", alias="X-API-Database")):
    """Ставит в очередь аналитику организаций (``risk_monitoring_organisations``) как заказчика и поставщика.

    Результат — секции ``customer`` / ``supplier`` (метрики за период, риски, балл, резюме). Результат пишется в
    ``risk_monitoring_organisations.ai_analysis`` (``settings.ORG_PUSH_ENABLED``), хранится у нас и возвращается
    в задаче (``include_analysis``).

    ``analyze_contracts`` — дозагрузка организации: задача находит закупки организаций за период, ставит их анализ
    порциями по ``ORG_CONTRACTS_PORTION`` (с анализом недостающих файлов и XML; при незавершённом ежедневном прогоне
    порции ждут — ``ORG_BACKFILL_YIELD_TO_DAILY``), последней — аналитику организаций. Результат задачи —
    ``status = scheduled``, ``contracts``, ``portions``, ``organisations_task`` (id задачи аналитики) и ``tasks``.

    Args:
        req: id организаций, ``roles``, ``period_months`` и режимы.
        x_api_database: Окружение внешней системы.

    Returns:
        dict: ``task_id``, ``count``.
    """
    from risk_monitoring.tasks import rm_analyze_orgs_task

    task = rm_analyze_orgs_task.apply_async(
        args=[req.ids, x_api_database],
        kwargs={"roles": req.roles, "period_months": req.period_months, "push": req.push, "use_llm": req.use_llm,
                "include_analysis": req.include_analysis, "analyze_contracts": req.analyze_contracts},
        queue="risk_monitoring")
    return {"task_id": task.id, "count": len(req.ids), "status": "queued"}


class TypalLoadRequest(BaseModel):
    """Загрузка типовых положений из ЕИС.

    Attributes:
        regions: Коды регионов ФНС (две цифры); пусто — ``settings.TYPAL_REGIONS`` или регионы заказчиков
            на мониторинге.
        dates: Даты выгрузки ``ГГГГ-ММ-ДД``; пусто — последние ``settings.TYPAL_LOOKBACK_DAYS`` дней.
        read_files: Скачивать и читать файлы положений.
        kinds: ``typal`` (типовые, ``typalOrderClause``) и / или ``customer`` (положения заказчиков на мониторинге,
            ``orderClause``); пусто — оба (``customer`` — при ``ORDER_CLAUSE_LOAD_ENABLED``).
    """

    regions: List[str] = Field(default_factory=list)
    dates: List[str] = Field(default_factory=list, max_length=93)
    read_files: bool = True
    kinds: List[str] = Field(default_factory=list)

    @field_validator("kinds")
    @classmethod
    def _check_kinds(cls, v: List[str]) -> List[str]:
        """Вид положения — typal или customer (каждый элемент)."""
        for x in v:
            if x not in ("typal", "customer"):
                raise ValueError("kinds: typal или customer")
        return v

    @field_validator("regions", mode="before")
    @classmethod
    def _check_regions(cls, v):
        """Код региона — 1–2 цифры (ФНС), каждый элемент; число тоже принимается (``34`` → ``"34"``)."""
        if not isinstance(v, (list, tuple)):
            return v
        out = []
        for x in v:
            x = str(x).strip()
            if not x.isdigit() or len(x) > 2:
                raise ValueError("код региона ФНС — две цифры, например 34")
            out.append(x.zfill(2))
        return out

    @field_validator("dates")
    @classmethod
    def _check_dates(cls, v: List[str]) -> List[str]:
        """Даты ``ГГГГ-ММ-ДД`` (каждый элемент)."""
        from datetime import date

        return [date.fromisoformat(str(x)).isoformat() for x in v]


@router.post("/typal-clauses/load", status_code=status.HTTP_202_ACCEPTED)
async def load_typal_clauses(req: TypalLoadRequest, x_api_database: str = Header(default="dev", alias="X-API-Database")):
    """Ставит в очередь загрузку типовых положений о закупке (223-ФЗ, ``typalOrderClause``) из ЕИС.

    Args:
        req: Регионы, даты, чтение файлов.
        x_api_database: Окружение (для определения регионов заказчиков на мониторинге).

    Returns:
        dict: ``task_id``.
    """
    from risk_monitoring.tasks import rm_typal_clauses_task

    task = rm_typal_clauses_task.apply_async(
        kwargs={"environment": x_api_database, "regions": req.regions or None, "dates": req.dates or None,
                "read_files": req.read_files, "kinds": req.kinds or None}, queue="risk_monitoring")
    return {"task_id": task.id, "status": "queued"}


class RegulationLoadRequest(TypalLoadRequest):
    """Параметры загрузки реестра правил нормирования ЕИС (ст. 19 44-ФЗ): регионы, даты, чтение файлов — как у
    типовых положений (``kinds`` не используется).

    Attributes:
        read_pending: Дочитать файлы перечней и нормативных затрат заказчиков на мониторинге, сохранённых раньше
            без файлов.
    """

    read_pending: bool = True


@router.post("/regulation-rules/load", status_code=status.HTTP_202_ACCEPTED)
async def load_regulation_rules(req: RegulationLoadRequest,
                                x_api_database: str = Header(default="dev", alias="X-API-Database")):
    """Ставит в очередь загрузку реестра правил нормирования ЕИС (``fcsRegulationRules``, подсистема RPNZ).

    Args:
        req: Регионы, даты, чтение файлов.
        x_api_database: Окружение (регионы, заказчики на мониторинге, выписки ЕГРЮЛ).

    Returns:
        dict: ``task_id``.
    """
    from risk_monitoring.tasks import rm_regulation_rules_task

    task = rm_regulation_rules_task.apply_async(
        kwargs={"environment": x_api_database, "regions": req.regions or None, "dates": req.dates or None,
                "read_files": req.read_files, "read_pending": req.read_pending}, queue="risk_monitoring")
    return {"task_id": task.id, "status": "queued"}


@router.post("/regulation-rules/xml", status_code=status.HTTP_202_ACCEPTED)
async def upload_regulation_rules(request: Request, read_files: bool = True):
    """Ставит в очередь загрузку акта из XML ``fcsRegulationRules`` / ``fcsRegulationRulesInvalid`` (тело — XML).

    Raises:
        HTTPException: 400 — не документ реестра нормирования; 413 — больше 30 МБ.
    """
    import base64

    from risk_monitoring import regulation_rules
    from risk_monitoring.tasks import rm_regulation_rules_task

    raw = await request.body()
    if len(raw) > 30 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="XML больше 30 МБ")
    try:
        rule = regulation_rules.parse_rules_xml(raw)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    task = rm_regulation_rules_task.apply_async(
        kwargs={"xml_base64": base64.b64encode(raw).decode("ascii"), "read_files": read_files},
        queue="risk_monitoring")
    return {"task_id": task.id, "status": "queued", "registry_num": rule["registry_num"],
            "version": rule["version"], "kind": rule["kind"], "rules_type": rule.get("rules_type"),
            "approved": regulation_rules.is_approved(rule),
            "files": len(regulation_rules.files_to_read(rule["files"], regulation_rules.is_approved(rule)))}


@router.post("/typal-clauses/xml", status_code=status.HTTP_202_ACCEPTED)
async def upload_typal_clause(request: Request, read_files: bool = True):
    """Ставит в очередь загрузку положения из XML ``typalOrderClause`` или ``orderClause`` (положение заказчика;
    тело запроса — сам XML).

    Args:
        request: Запрос; тело — XML (до 30 МБ).
        read_files: Скачивать и читать файлы положения по ссылкам из XML.

    Returns:
        dict: ``task_id``, реестровый номер и версия.

    Raises:
        HTTPException: 400 — не ``typalOrderClause`` / ``orderClause``; 413 — больше 30 МБ.
    """
    import base64

    from risk_monitoring import typal_clauses
    from risk_monitoring.tasks import rm_typal_clauses_task

    raw = await request.body()
    if len(raw) > 30 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="XML больше 30 МБ")
    try:
        clauses = typal_clauses.parse_clause_xml(raw)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    task = rm_typal_clauses_task.apply_async(
        kwargs={"xml_base64": base64.b64encode(raw).decode("ascii"), "read_files": read_files}, queue="risk_monitoring")
    return {"task_id": task.id, "status": "queued",
            "versions": [{"registration_number": c["registration_number"], "version": c["version"],
                          "clause_type": c.get("clause_type") or "typal",
                          "head_registration_number": c.get("head_registration_number"),
                          "customers": len(c["customers"]), "files": len(c["files"])} for c in clauses]}


@router.get("/typal-clauses/customer/{inn}")
async def customer_typal_clause(inn: str, kpp: Optional[str] = None, on: Optional[str] = None):
    """Положение о закупке заказчика на дату: собственное (``orderClause``, в т. ч. присоединение к положению другой
    организации) или типовое, в котором он указан, — с самой поздней датой применения; файл-положение.

    Args:
        inn: ИНН заказчика.
        kpp: КПП (необязательно).
        on: Дата ``ГГГГ-ММ-ДД`` (по умолчанию сегодня).

    Returns:
        dict: Реквизиты редакции, ``clause_type`` (``typal`` / ``customer``), ``head`` (чьё положение при
        присоединении), ``agency_kind`` заказчика, ``files``, ``position``.

    Raises:
        HTTPException: 404 — заказчика нет ни в одном загруженном положении.
    """
    from configs.ai_repo import AIRepo
    from risk_monitoring.typal_clauses import TypalRepo

    if not inn.isdigit() or len(inn) not in (10, 12):
        raise HTTPException(status_code=400, detail="ИНН — 10 или 12 цифр")
    async with AIRepo() as repo:
        found = await TypalRepo(repo.pool).customer_clause(inn, kpp, on)
    if not found:
        raise HTTPException(status_code=404, detail="Заказчик не найден в загруженных положениях о закупке")
    return found


@router.post("/legal-acts", status_code=status.HTTP_202_ACCEPTED)
async def upload_legal_act(request: Request, name: Optional[str] = None, edition_date: Optional[str] = None):
    """Ставит в очередь загрузку редакции нормативного акта (тело запроса — файл сводной редакции).

    Акт (44-ФЗ, 223-ФЗ, НК РФ, постановление Правительства) распознаётся по тексту; текст разбирается по статьям,
    частям, пунктам и подпунктам и сохраняется как редакция на ``edition_date``. Повторная загрузка того же текста
    ничего не пересчитывает.

    Args:
        request: Запрос; тело — PDF, HTML или TXT (до 50 МБ).
        name: Имя файла (расширение; «ред. от 04.08.2026» в имени — дата редакции).
        edition_date: Дата редакции ``YYYY-MM-DD`` — обязательна, если её нет в имени файла: в выгрузках
            КонсультантПлюс без шапки даты редакции в тексте нет.

    Returns:
        dict: ``task_id``, акт, дата редакции, число норм.

    Raises:
        HTTPException: 400 — акт не распознан, текст не извлечён, неверная дата; 413 — больше 50 МБ.
    """
    import os
    import tempfile
    from datetime import date as _date

    from risk_monitoring import legal_acts
    from risk_monitoring.tasks import rm_legal_act_task

    raw = await request.body()
    if len(raw) > 50 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Файл больше 50 МБ")
    if edition_date:
        try:
            _date.fromisoformat(edition_date)
        except ValueError:
            raise HTTPException(status_code=400, detail="edition_date — дата YYYY-MM-DD")
    suffix = os.path.splitext(name or "")[1] or ".bin"
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as fh:
        fh.write(raw)
        path = fh.name
    try:
        text = legal_acts.read_source(path, name)
        act = legal_acts.parse_act(text, name, edition_date)
    except (ValueError, OSError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:  # noqa: BLE001 — иначе APIKeyMiddleware отвечает «Internal server error during authentication»
        logger.exception(f"Разбор нормативного акта {name} не выполнен")
        raise HTTPException(status_code=422, detail=f"Разбор не выполнен: {type(e).__name__}: {str(e)[:300]}")
    finally:
        os.unlink(path)
    task = rm_legal_act_task.apply_async(kwargs={"text": text, "source_name": name, "edition_date": edition_date},
                                         queue="risk_monitoring")
    out = {"task_id": task.id, "status": "queued", "act_key": act["act_key"], "title": act.get("title"),
           "edition_date": act["edition_date"], "edition_source": act["edition_source"], "norms": len(act["norms"])}
    if act["edition_source"] in ("amendments", "act_date"):
        out["warning"] = "Дата редакции не указана и не найдена в имени файла — передайте edition_date"
    if act.get("warnings"):
        out["warnings"] = act["warnings"]
    return out


@router.get("/legal-acts")
async def list_legal_acts():
    """Загруженные редакции нормативных актов."""
    from configs.ai_repo import AIRepo
    from risk_monitoring.legal_acts import LegalActsRepo

    async with AIRepo() as repo:
        return {"editions": await LegalActsRepo(repo.pool).editions()}


@router.get("/legal-acts/check")
async def check_legal_ref(law: str, fz: Optional[int] = None, on: Optional[str] = None):
    """Проверка ссылки на норму по тексту редакции, действующей на дату.

    Args:
        law: Ссылка, как её пишет модель («ч. 6 ст. 96 44-ФЗ; пп. "а" п. 3 Правил ПП № 1042»).
        fz: Закон закупки (44 / 223) — акт для ссылок без названия закона.
        on: Дата ``YYYY-MM-DD`` (по умолчанию сегодня).

    Returns:
        dict: ``status`` и ``refs`` (адрес и начало нормы для найденных).
    """
    from configs.ai_repo import AIRepo
    from risk_monitoring.legal_refs import LawChecker

    async with AIRepo() as repo:
        return await LawChecker(repo.pool).check(law, f"{fz}-ФЗ" if fz in (44, 223) else None, on)


class DailyRequest(BaseModel):
    """Ежедневный прогон за дату выгрузки ЕИС.

    Attributes:
        date: Дата выгрузки ``ГГГГ-ММ-ДД`` (``risk_monitoring_eis_archives.exact_date``).
        stages: Этапы (``files``, ``xml``, ``contracts``, ``customers``, ``summary``); пусто — все.
        force: Пересобрать готовую сводку (только в режиме отладки; документы повторно не анализируются).
        refresh: Дозагрузка за уже обработанную дату (01.12.2026): прогон выполняется, даже если сводка готова, —
            анализируются только новые документы, пересобираются затронутые закупки и сводка за дату (по всем
            документам даты, старым и новым). Режим отладки не нужен.
        push: Записывать результаты этапов во внешнюю БД; ``None`` — ``settings.DAILY_PUSH``.
        use_llm: Резюме пишет модель.
    """

    date: str
    stages: List[str] = Field(default_factory=list)
    force: bool = False
    refresh: bool = False
    push: Optional[bool] = None
    use_llm: bool = True

    @field_validator("date")
    @classmethod
    def _check_date(cls, v: str) -> str:
        """Дата ``ГГГГ-ММ-ДД``."""
        from datetime import date

        return date.fromisoformat(str(v)[:10]).isoformat()

    @field_validator("stages")
    @classmethod
    def _check_stages(cls, v: List[str]) -> List[str]:
        """Этапы из списка ``daily.STAGES`` (каждый элемент)."""
        from risk_monitoring.daily import STAGES

        for x in v:
            if x not in STAGES:
                raise ValueError(f"этап — один из {', '.join(STAGES)}")
        return v


@router.post("/daily", status_code=status.HTTP_202_ACCEPTED)
async def run_daily(req: DailyRequest, x_api_database: str = Header(default="dev", alias="X-API-Database")):
    """Ставит в очередь ежедневный прогон за дату выгрузки: файлы и события XML за дату, затронутые закупки,
    заказчики на мониторинге, сводка (``risk_monitoring.daily``).

    Вызывается Laravel-командой после загрузки ЕИС; повторный вызов за ту же дату вернёт готовую сводку, а идущий
    прогон второй раз не запустит. Если вызова не было, прогон запускает расписание (``rm_daily_watchdog_task``).

    Args:
        req: Дата, этапы, режимы.
        x_api_database: Окружение внешней системы.

    Returns:
        dict: ``task_id``, ``date``.
    """
    if req.force and not Config.risk_monitoring_debug():
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="Пересборка готовой сводки (force) доступна только в режиме отладки (RISK_MONITORING_DEBUG)")
    from risk_monitoring.tasks import rm_daily_task

    task = rm_daily_task.apply_async(
        args=[x_api_database, req.date],
        kwargs={"force": req.force, "push": req.push, "use_llm": req.use_llm, "stages": req.stages or None,
                "refresh": req.refresh},
        queue="risk_monitoring")
    return {"task_id": task.id, "date": req.date, "status": "queued"}


@router.get("/daily/{export_date}")
async def get_daily(export_date: str, x_api_database: str = Header(default="dev", alias="X-API-Database")):
    """Сводка ежедневного прогона за дату выгрузки (или отметка, что прогон идёт).

    Args:
        export_date: Дата ``ГГГГ-ММ-ДД``.
        x_api_database: Окружение внешней системы.

    Returns:
        dict: Сводка (``scope``, ``contracts``, ``events``, ``customers``, ``attention``, ``resume``, ``pipeline``).

    Raises:
        HTTPException: 400 — неверная дата; 404 — прогона за дату не было.
    """
    from configs.ai_repo import AIRepo
    from risk_monitoring import daily

    try:
        key = daily.run_key(export_date)
    except ValueError:
        raise HTTPException(status_code=400, detail="Дата — ГГГГ-ММ-ДД")
    async with AIRepo() as repo:
        stored = (await repo.get_rm_results(x_api_database.lower(), daily.KIND, [key])).get(key)
    if not stored:
        raise HTTPException(status_code=404, detail="Прогона за эту дату не было")
    return stored["ai_analysis"]


class PeriodRequest(BaseModel):
    """Сводка за неделю или месяц.

    Attributes:
        period: ``2026-W43`` (неделя) / ``2026-10`` (месяц); пусто — последний завершившийся период.
        force: Пересобрать готовую сводку с теми же данными (только в режиме отладки).
        use_llm: Текст пишет модель.
    """

    period: Optional[str] = None
    force: bool = False
    use_llm: bool = True


def _check_period(kind: str, period: Optional[str]) -> None:
    """Вид и обозначение периода (400 при ошибке)."""
    from risk_monitoring import period_summary

    if kind not in period_summary.KINDS:
        raise HTTPException(status_code=400, detail="Вид периода — week или month")
    if period:
        try:
            period_summary.period_bounds(kind, period)
        except (ValueError, TypeError):
            raise HTTPException(status_code=400, detail="Период — ГГГГ-Wнн (неделя) или ГГГГ-ММ (месяц)")


@router.post("/summary/{kind}", status_code=status.HTTP_202_ACCEPTED)
async def run_period_summary(kind: str, req: PeriodRequest,
                             x_api_database: str = Header(default="dev", alias="X-API-Database")):
    """Ставит в очередь сводку за неделю или месяц (``risk_monitoring.period_summary``).

    Args:
        kind: ``week`` / ``month``.
        req: Период и режимы.
        x_api_database: Окружение внешней системы.

    Returns:
        dict: ``task_id``, ``kind``, ``period``.
    """
    _check_period(kind, req.period)
    if req.force and not Config.risk_monitoring_debug():
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="Пересборка готовой сводки (force) доступна только в режиме отладки (RISK_MONITORING_DEBUG)")
    from risk_monitoring import period_summary
    from risk_monitoring.tasks import rm_period_task

    period = period_summary.normalize_period(kind, req.period) if req.period else None   # 2026-W2 → 2026-W02
    task = rm_period_task.apply_async(kwargs={"environment": x_api_database, "kinds": [kind], "period": period,
                                              "use_llm": req.use_llm, "force": req.force}, queue="risk_monitoring")
    return {"task_id": task.id, "kind": kind, "period": period, "status": "queued"}


@router.get("/summary/{kind}/{period}")
async def get_period_summary(kind: str, period: str,
                             x_api_database: str = Header(default="dev", alias="X-API-Database")):
    """Готовая сводка за неделю или месяц.

    Args:
        kind: ``week`` / ``month``.
        period: ``2026-W43`` / ``2026-10``.
        x_api_database: Окружение внешней системы.

    Returns:
        dict: Сводка (``period``, ``days``, ``events``, ``contracts``, ``risk_changes``, ``priorities``, ``resume``).

    Raises:
        HTTPException: 400 — неверный период; 404 — сводки нет.
    """
    _check_period(kind, period)
    from configs.ai_repo import AIRepo
    from risk_monitoring import period_summary

    key = period_summary.period_key(kind, period)
    async with AIRepo() as repo:
        stored = (await repo.get_rm_results(x_api_database.lower(), period_summary.KINDS[kind], [key])).get(key)
    if not stored:
        raise HTTPException(status_code=404, detail="Сводки за этот период нет")
    return stored["ai_analysis"]


class ReparseChecksRequest(BaseModel):
    """Повторная сборка фактов контрольных проверок за период (без модели).

    Attributes:
        since: Начало периода ``ГГГГ-ММ-ДД`` — пересобираются документы проверок не раньше этой даты.
        push: Записывать изменившиеся факты во внешнюю БД (``False`` — только подсчёт, для проверки).
    """

    since: str
    push: bool = True

    @field_validator("since")
    @classmethod
    def _check_since(cls, v: str) -> str:
        """Дата ``ГГГГ-ММ-ДД``."""
        from datetime import date

        return date.fromisoformat(str(v)[:10]).isoformat()


@router.post("/checks/reparse", status_code=status.HTTP_202_ACCEPTED)
async def reparse_checks_endpoint(req: ReparseChecksRequest,
                                  x_api_database: str = Header(default="dev", alias="X-API-Database")):
    """Ставит в очередь пересборку фактов контрольных проверок (``checkResult`` / ``unplannedCheck`` /
    ``unplannedCheckCancel`` / ``eventResult``) за период.

    Нужна после исправлений разбора ``xml_events.check_facts``: факты уже загруженных XML иначе остаются
    посчитанными старым разбором. Задача не вызывает модель и меняет только ветку ``ai_analysis.facts``
    (``risk_monitoring.reparse_checks``), поэтому безопасна и идемпотентна. Окружение — заголовком
    ``X-API-Database``, как у остального API.

    Args:
        req: Начало периода и режим записи.
        x_api_database: Окружение внешней системы.

    Returns:
        dict: ``task_id``, ``since``; счётчики (``scanned``, ``updated``, ``unchanged``, ``errors``) — в
        результате задачи по ``GET /task/{task_id}``.
    """
    from risk_monitoring.tasks import rm_reparse_checks_task

    task = rm_reparse_checks_task.apply_async(
        kwargs={"environment": x_api_database, "since": req.since, "push": req.push}, queue="risk_monitoring")
    return {"task_id": task.id, "since": req.since, "status": "queued"}


class ReparseFactsRequest(ReparseChecksRequest):
    """Повторная сборка фактов XML без модели (21.12.2026).

    Attributes:
        kind: ``executions`` — сведения об исполнении контрактов (даты подписания документов о приёмке для
            фактической просрочки CTR-017); ``checks`` — документы контрольных проверок (как ``/checks/reparse``).
    """

    kind: str = "executions"

    @field_validator("kind")
    @classmethod
    def _check_kind(cls, v: str) -> str:
        """Допустимые виды."""
        if v not in ("executions", "checks"):
            raise ValueError("kind: executions или checks")
        return v


@router.post("/xml/reparse-facts", status_code=status.HTTP_202_ACCEPTED)
async def reparse_facts_endpoint(req: ReparseFactsRequest,
                                 x_api_database: str = Header(default="dev", alias="X-API-Database")):
    """Ставит в очередь пересборку фактов XML за период без модели (меняется только ``ai_analysis.facts``).

    ``kind = executions`` нужен после 21.12.2026: факты сведений об исполнении, разобранных раньше, не содержат
    дат подписания документов о приёмке, и без них просрочка исполнения (CTR-017) не считается. После пересборки —
    пересчёт оценок карточек (ежедневный прогон или ``force``).

    Args:
        req: Начало периода, режим записи, вид XML.
        x_api_database: Окружение внешней системы.

    Returns:
        dict: ``task_id``, ``since``, ``kind``.
    """
    from risk_monitoring.tasks import rm_reparse_checks_task

    task = rm_reparse_checks_task.apply_async(
        kwargs={"environment": x_api_database, "since": req.since, "push": req.push, "kind": req.kind},
        queue="risk_monitoring")
    return {"task_id": task.id, "since": req.since, "kind": req.kind, "status": "queued"}


class RecalcRequest(BaseModel):
    """Разовый пересчёт карточек и организаций после исправлений расчёта (21.12.2026).

    Attributes:
        scopes: Охваты: ``ctr017`` — карточки с риском CTR-017; ``customer_mismatch`` — карточки, привязанные к
            организации с другим ИНН заказчика, и их организации; ``all`` — все карточки с баллом.
        force: Пересчитать и карточки с прежними входными данными (только в режиме отладки).
        use_llm: Резюме пишет модель (иначе — шаблон, быстрее).
        dry_run: Только отобрать и посчитать (в результате задачи — числа и примеры id), без пересчёта.
        portion: Карточек в порции цепочки (по умолчанию ``RM_RECALC_PORTION``).
    """

    scopes: List[str] = Field(default_factory=lambda: ["ctr017", "customer_mismatch"])
    force: bool = False
    use_llm: bool = True
    dry_run: bool = False
    portion: Optional[int] = Field(default=None, ge=1, le=MAX_IDS)

    @field_validator("scopes")
    @classmethod
    def _check_scopes(cls, v: List[str]) -> List[str]:
        """Допустимые охваты, без повторов, хотя бы один."""
        from risk_monitoring.recalc_scope import SCOPES

        bad = [x for x in v if x not in SCOPES]
        if bad or not v:
            raise ValueError(f"scopes: допустимо {', '.join(SCOPES)}")
        return list(dict.fromkeys(v))


@router.post("/contracts/recalc", status_code=status.HTTP_202_ACCEPTED)
async def recalc_contracts(req: RecalcRequest, x_api_database: str = Header(default="dev", alias="X-API-Database")):
    """Ставит в очередь разовый пересчёт карточек и организаций, затронутых исправлениями расчёта.

    Карточки отбираются во внешней БД по охватам и пересобираются по готовым результатам файлов и XML (без их
    повторного анализа) цепочкой порций, последней — аналитика организаций охвата ``customer_mismatch``. Нужен на
    проде, где нет доступа к контейнеру (аналог ``scripts/recompute_contracts``). Перед пересчётом CTR-017 —
    ``POST /xml/reparse-facts`` с ``kind = executions``, иначе даты приёмки в фактах XML ещё старые.

    Args:
        req: Охваты и режимы.
        x_api_database: Окружение внешней системы.

    Returns:
        dict: ``task_id`` (итог — ``GET /task/{task_id}``: ``by_scope``, ``contracts``, ``organisations``,
        ``portions``, ``tasks``, ``last_task``).
    """
    if req.force and not Config.risk_monitoring_debug():
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="Пересчёт с force доступен только в режиме отладки (RISK_MONITORING_DEBUG)")
    from risk_monitoring.tasks import rm_recalc_scope_task

    task = rm_recalc_scope_task.apply_async(
        kwargs={"environment": x_api_database, "scopes": req.scopes, "force": req.force, "use_llm": req.use_llm,
                "dry_run": req.dry_run, "portion": req.portion},
        queue="risk_monitoring")
    return {"task_id": task.id, "scopes": req.scopes, "force": req.force, "dry_run": req.dry_run, "status": "queued"}


# ---------------------------------------------------------------- срезы оценки на дату (этап 1, 30.11.2026)
class SnapshotsSeedRequest(BaseModel):
    """Начальное заполнение срезов оценки.

    Attributes:
        kinds: Виды: ``contract``, ``organisation`` (по умолчанию оба).
    """

    kinds: Optional[List[str]] = None


@router.post("/snapshots/seed", status_code=status.HTTP_202_ACCEPTED)
async def seed_snapshots(req: SnapshotsSeedRequest,
                         x_api_database: str = Header(default="dev", alias="X-API-Database")):
    """Ставит в очередь начальное заполнение срезов оценки (``rm_snapshots``) из сохранённых у нас результатов.

    Объектам без срезов добавляется срез текущего состояния (``source = seed``); повторный запуск ничего не
    дублирует. Только внутренняя БД сервиса, без модели и без записи во внешнюю систему.

    Args:
        req: Виды объектов.
        x_api_database: Окружение внешней системы.

    Returns:
        dict: ``task_id`` (статус — ``GET /task/{task_id}``).

    Raises:
        HTTPException: 400 — неизвестный вид.
    """
    from risk_monitoring import snapshots
    from risk_monitoring.tasks import rm_snapshots_seed_task

    bad = [k for k in (req.kinds or []) if k not in snapshots.KINDS]
    if bad:
        raise HTTPException(status_code=400, detail=f"Неизвестный вид: {', '.join(bad)}; допустимы: "
                                                    f"{', '.join(snapshots.KINDS)}")
    task = rm_snapshots_seed_task.apply_async(args=[x_api_database, req.kinds], queue="risk_monitoring")
    return {"task_id": task.id, "status": "queued"}


@router.get("/snapshots/{kind}/{external_id}")
async def get_snapshots(kind: str, external_id: int, since: Optional[str] = None, until: Optional[str] = None,
                        x_api_database: str = Header(default="dev", alias="X-API-Database")):
    """Срезы оценки закупки или организации по дате состояния (старые первыми).

    Args:
        kind: ``contract`` (id карточки закупки) или ``organisation`` (id организации).
        external_id: id во внешней БД.
        since: С даты ``ГГГГ-ММ-ДД`` включительно.
        until: По дату ``ГГГГ-ММ-ДД`` включительно.
        x_api_database: Окружение внешней системы.

    Returns:
        dict: ``kind``, ``id``, ``snapshots`` — срезы (``as_of``, ``source``, ``score``, ``zone``, ``stage``,
        ``risk_codes``, ``recorded_at`` …).

    Raises:
        HTTPException: 400 — неизвестный вид или неверная дата; 503 — срезы ещё не ведутся (нет таблицы).
    """
    from datetime import date

    from configs.ai_repo import AIRepo, _undefined_table
    from risk_monitoring import snapshots

    if kind not in snapshots.KINDS:
        raise HTTPException(status_code=400, detail=f"Вид — {' или '.join(snapshots.KINDS)}")
    for v in (since, until):
        if v:
            try:
                date.fromisoformat(v)
            except ValueError:
                raise HTTPException(status_code=400, detail="Дата — ГГГГ-ММ-ДД")
    async with AIRepo() as repo:
        try:
            # staging → stage, production → prod: срезы пишутся под коротким именем (08.12.2026)
            from configs.settings import normalize_env

            rows = await repo.rm_snapshots(normalize_env(x_api_database), kind, external_id, since, until)
        except Exception as e:  # noqa: BLE001
            if _undefined_table(e):
                raise HTTPException(status_code=503, detail="Срезы оценки ещё не ведутся: нет таблицы rm_snapshots")
            raise
    return {"kind": kind, "id": external_id, "snapshots": rows}


class HistoryRequest(BaseModel):
    """История оценки закупок на даты событий.

    Attributes:
        ids: id карточек закупок.
        organisation_ids: Организации — все их закупки за период аналитики.
        period_months: Период для организаций, месяцев (по умолчанию 12).
        until: Последняя дата ряда ``ГГГГ-ММ-ДД`` (по умолчанию — все события).
        include_series: Вернуть ряды в результате задачи.
    """

    ids: List[int] = Field(default_factory=list)
    organisation_ids: List[int] = Field(default_factory=list)
    period_months: Optional[int] = Field(default=None, ge=1, le=60)
    until: Optional[str] = None
    include_series: bool = False


@router.post("/contracts/history", status_code=status.HTTP_202_ACCEPTED)
async def contracts_history(req: HistoryRequest, x_api_database: str = Header(default="dev", alias="X-API-Database")):
    """Ставит в очередь расчёт истории оценки закупок на даты их событий ЕИС (этап 2 «анализа на дату»).

    На каждую дату события закупка собирается заново из того, что было известно к концу дня, с затуханием рисков на
    эту дату. Без модели. Результат закупок во внешней БД и у нас не меняется; ряд срезов —
    ``GET /risk-monitoring/snapshots/contract/{id}`` (``source = history``).

    Args:
        req: Закупки и/или организации, дата окончания ряда.
        x_api_database: Окружение внешней системы.

    Returns:
        dict: ``task_id`` (статус и итог — ``GET /task/{task_id}``).

    Raises:
        HTTPException: 400 — нет ни закупок, ни организаций; слишком много id; неверная дата.
    """
    from datetime import date

    from risk_monitoring.tasks import rm_contracts_history_task

    if not req.ids and not req.organisation_ids:
        raise HTTPException(status_code=400, detail="Нужны ids закупок или organisation_ids")
    if len(req.ids) > MAX_IDS or len(req.organisation_ids) > MAX_IDS:
        raise HTTPException(status_code=400, detail=f"Не больше {MAX_IDS} id за запрос")
    if req.until:
        try:
            date.fromisoformat(req.until)
        except ValueError:
            raise HTTPException(status_code=400, detail="until — ГГГГ-ММ-ДД")
    task = rm_contracts_history_task.apply_async(
        args=[x_api_database], kwargs={"card_ids": req.ids, "organisation_ids": req.organisation_ids,
                                       "period_months": req.period_months, "until": req.until,
                                       "include_series": req.include_series},
        queue="risk_monitoring")
    return {"task_id": task.id, "status": "queued", "contracts": len(req.ids),
            "organisations": len(req.organisation_ids)}


class HistoryAllRequest(BaseModel):
    """Полный проход истории оценки.

    Attributes:
        until: Последняя дата рядов ``ГГГГ-ММ-ДД`` (по умолчанию — все события).
        restart: Начать заново, даже если проход идёт.
    """

    until: Optional[str] = None
    restart: bool = False


@router.post("/contracts/history/all", status_code=status.HTTP_202_ACCEPTED)
async def contracts_history_all(req: HistoryAllRequest,
                                x_api_database: str = Header(default="dev", alias="X-API-Database")):
    """Запускает историю оценки по всем закупкам, у которых есть результат анализа (фоном, страницами по
    ``RM_HISTORY_ALL_PAGE``). Без модели; ждёт, пока ежедневный прогон не доделан. Идущий проход без ``restart`` не
    перезапускается — возвращается его ход.

    Args:
        req: Дата окончания рядов, перезапуск.
        x_api_database: Окружение внешней системы.

    Returns:
        dict: Ход прохода (``run_id``, ``status``, ``after_id``, ``totals``), ``started``.

    Raises:
        HTTPException: 400 — неверная дата.
    """
    from datetime import date

    from risk_monitoring.tasks import start_history_all

    if req.until:
        try:
            date.fromisoformat(req.until)
        except ValueError:
            raise HTTPException(status_code=400, detail="until — ГГГГ-ММ-ДД")
    return await start_history_all(x_api_database, req.until, req.restart)


@router.get("/contracts/history/all")
async def contracts_history_all_state(x_api_database: str = Header(default="dev", alias="X-API-Database")):
    """Ход полного прохода истории оценки: ``status`` (``running`` / ``done``), ``after_id`` — последний обработанный
    id закупки, ``totals`` — закупок, со срезами, без событий, ошибок, срезов записано.

    Raises:
        HTTPException: 404 — проход не запускался.
    """
    from risk_monitoring.tasks import history_all_state

    state = await history_all_state(x_api_database)
    if not state:
        raise HTTPException(status_code=404, detail="Полный проход истории не запускался")
    return state


class RulesRecalcRequest(BaseModel):
    """Разовая пересборка закупок после пересчёта правил портала.

    Attributes:
        portion: Закупок к пересборке за шаг (по умолчанию ``RM_RULES_RECALC_PORTION``).
    """

    portion: Optional[int] = Field(default=None, ge=1, le=500)


@router.post("/rules/recalc", status_code=status.HTTP_202_ACCEPTED)
async def rules_recalc(req: RulesRecalcRequest, x_api_database: str = Header(default="dev", alias="X-API-Database")):
    """Ставит в очередь разовую пересборку закупок, у которых сработавшие правила портала
    (``risk_monitoring_evaluation_results``) расходятся с учтёнными в их результате.

    Для выравнивания после пересчёта правил вне порядка «загрузка → правила → ежедневный анализ»: закупки,
    собранные до пересчёта, смена формул на портале. Совпадающие закупки только помечаются, без модели; расходящиеся
    пересобираются порциями, пока они есть, но не дольше ``RM_RULES_RECALC_MANUAL_SEC`` за вызов — остаток берёт
    повторный вызов. Ждёт ежедневный прогон (иначе ``skipped``).

    Args:
        req: Порция.
        x_api_database: Окружение внешней системы.

    Returns:
        dict: ``task_id`` (итог — ``GET /task/{task_id}``: ``checked``, ``consistent``, ``stale``, ``processed``,
        ``left``).
    """
    from risk_monitoring.tasks import rm_rules_recalc_task

    task = rm_rules_recalc_task.apply_async(args=[x_api_database], kwargs={"portion": req.portion, "manual": True},
                                            queue="risk_monitoring")
    return {"task_id": task.id, "status": "queued"}


@router.post("/decay/recalc", status_code=status.HTTP_202_ACCEPTED)
async def decay_recalc(x_api_database: str = Header(default="dev", alias="X-API-Database")):
    """Ставит в очередь пересчёт затухания рисков всех закупок вне расписания (08.12.2026) — то же, что
    еженедельная задача ``rm_decay_task``: балл, зона и приоритет без нового анализа документов; изменившиеся
    закупки записываются во внешнюю БД. Затухание считается от даты появления риска по ряду «история на даты»,
    поэтому после пересчёта истории текущая оценка совпадает с последней точкой ряда.

    Args:
        x_api_database: Окружение внешней системы.

    Returns:
        dict: ``task_id``. Итог (``checked``, ``updated``, ``pushed``, ``errors``) — в журнале воркера строкой
        «Пересчёт затухания рисков: …»: результат задачи не хранится (``NO_RESULT_TASKS``).
    """
    from risk_monitoring.tasks import rm_decay_task

    task = rm_decay_task.apply_async(args=[x_api_database], queue="risk_monitoring")
    return {"task_id": task.id, "status": "queued"}


@router.post("/bids/backfill", status_code=status.HTTP_202_ACCEPTED)
async def bids_backfill(restart: bool = False,
                        x_api_database: str = Header(default="dev", alias="X-API-Database")):
    """Догрузка заявок прошлых итоговых протоколов и уклонившихся участников в ``rm_bids`` (10.12.2026).

    Новые протоколы попадают в ``rm_bids`` при анализе XML; этот проход читает уже загруженные XML (страницами по
    500, фоном). Оценки, результаты XML и внешняя БД не меняются, поэтому режим отладки не нужен; признаки появятся
    в закупках при следующем анализе (``POST /contracts/analysis`` с ``analyze_documents: false``).

    Args:
        restart: Начать сначала, даже если проход идёт.
        x_api_database: Окружение внешней системы.

    Returns:
        dict: Ход прохода (``status``, ``xml``, ``rows``, ``errors``, ``after_id``) и ``started``.
    """
    from risk_monitoring.tasks import start_bids_backfill

    return await start_bids_backfill(x_api_database, restart=restart)


@router.get("/bids/backfill")
async def bids_backfill_status(x_api_database: str = Header(default="dev", alias="X-API-Database")):
    """Ход догрузки заявок: ``status`` (``running`` / ``done``), ``xml``, ``rows``, ``errors``, ``after_id``."""
    from configs.ai_repo import AIRepo
    from risk_monitoring.tasks import BIDS_RUN_KIND

    env = x_api_database.lower()   # как в задаче и анализаторах
    async with AIRepo() as repo:
        got = (await repo.get_rm_results(env, BIDS_RUN_KIND, [0])).get(0) or {}
    return got.get("ai_analysis") or {"status": "never"}


class EgrulCheckRequest(BaseModel):
    """Тело ``POST /egrul/check``: ИНН юрлиц (пусто — кандидаты из профилей организаций), ``force`` — запросить и
    свежие выписки, ``limit`` — не больше выписок за прогон."""
    inns: Optional[List[str]] = None
    force: bool = False
    limit: Optional[int] = None
    # после прогона — пересчёт организаций, зависящих от новых выписок; None — по EGRUL_RECALC_ORGS (16.12.2026)
    recalc_orgs: Optional[bool] = None


@router.post("/egrul/check", status_code=status.HTTP_202_ACCEPTED)
async def egrul_check(req: EgrulCheckRequest = None,
                      x_api_database: str = Header(default="dev", alias="X-API-Database")):
    """Выписки ЕГРЮЛ (10.12.2026): запрос в ФНС через API внешней системы, разбор PDF, связи участников.

    Без ``inns`` проверяются кандидаты из профилей организаций: победители групп ротации, стороны пар «уклонился —
    заключил», заказчики с «любимым поставщиком» и их крупнейший поставщик. Выписка по ИНН запрашивается не чаще
    ``EGRUL_REFRESH_DAYS``. Работает только в окружениях ``EGRUL_ENVS``. Оценки не меняются; связи появятся в
    профилях организаций после их пересчёта.

    Returns:
        dict: ``task_id`` фоновой задачи или ``status: disabled``.
    """
    from configs import settings
    from risk_monitoring.tasks import rm_egrul_task

    env = x_api_database.lower()
    if env not in tuple(getattr(settings, "EGRUL_ENVS", ())):
        return {"status": "disabled", "env": env, "detail": "ЕГРЮЛ не включён для окружения (EGRUL_ENVS)"}
    req = req or EgrulCheckRequest()
    task = rm_egrul_task.apply_async(args=[x_api_database, req.inns, req.force, req.limit],
                                     kwargs={"recalc_orgs": req.recalc_orgs}, queue="risk_monitoring")
    return {"status": "accepted", "task_id": task.id}


@router.get("/egrul")
async def egrul_status(inn: Optional[str] = None,
                       x_api_database: str = Header(default="dev", alias="X-API-Database")):
    """Итог последнего прогона ЕГРЮЛ и сохранённые выписки (``inn`` — одна организация с профилем)."""
    from configs.ai_repo import AIRepo
    from risk_monitoring.tasks import EGRUL_RUN_KIND

    env = x_api_database.lower()
    async with AIRepo() as repo:
        run = ((await repo.get_rm_results(env, EGRUL_RUN_KIND, [0])).get(0) or {}).get("ai_analysis")
        rows = await repo.egrul_rows(env, [inn] if inn else None)
    if inn:
        r = rows.get(inn)
        return {"run": run, "extract": {**r, "requested_at": str(r["requested_at"])} if r else None}
    return {"run": run, "extracts": len(rows), "with_profile": sum(1 for r in rows.values() if r.get("profile")),
            "with_error": sum(1 for r in rows.values() if r.get("error"))}


class OrgHistoryRequest(BaseModel):
    """Аналитика организаций на даты.

    Attributes:
        ids: id организаций.
        period_months: Период аналитики, месяцев (по умолчанию 12).
        since: Первая дата ряда ``ГГГГ-ММ-ДД`` (по умолчанию — ``until`` минус период).
        until: Последняя дата ряда (по умолчанию — сегодня).
        include_series: Вернуть ряды в результате задачи.
        with_contracts: Сначала пересчитать историю закупок организаций (по умолчанию да).
        step: ``day`` — каждый день (по умолчанию), ``month`` — конец месяца (быстрее в 30 раз).
    """

    ids: List[int]
    period_months: Optional[int] = Field(default=None, ge=1, le=60)
    since: Optional[str] = None
    until: Optional[str] = None
    include_series: bool = False
    with_contracts: bool = True
    step: str = Field(default="day", pattern="^(day|month)$")


def _check_dates(*values: Optional[str]) -> None:
    """400, если дата не ``ГГГГ-ММ-ДД``."""
    from datetime import date

    for v in values:
        if v:
            try:
                date.fromisoformat(v)
            except ValueError:
                raise HTTPException(status_code=400, detail="Дата — ГГГГ-ММ-ДД")


@router.post("/organisations/history", status_code=status.HTTP_202_ACCEPTED)
@router.post("/organizations/history", status_code=status.HTTP_202_ACCEPTED, include_in_schema=False)
async def organisations_history(req: OrgHistoryRequest,
                                x_api_database: str = Header(default="dev", alias="X-API-Database")):
    """Ставит в очередь аналитику организаций на каждый день (этап 4 «анализа на дату»; ``step = month`` — на конец
    месяца).

    Профиль на дату — закупки, опубликованные в окне периода до неё, с баллом и рисками из ряда «история на даты»
    закупок (сначала он пересчитывается, ``with_contracts``) и признаками контракта по стадии на эту дату. Без
    модели. Результат организаций во внешней БД и у нас не меняется; ряд —
    ``GET /risk-monitoring/snapshots/organisation/{id}`` (``source = history``).

    Raises:
        HTTPException: 400 — нет id, слишком много id, неверная дата.
    """
    from risk_monitoring.tasks import rm_orgs_history_task

    if not req.ids or len(req.ids) > MAX_IDS:
        raise HTTPException(status_code=400, detail=f"Нужно от 1 до {MAX_IDS} id")
    _check_dates(req.since, req.until)
    task = rm_orgs_history_task.apply_async(
        args=[x_api_database, req.ids],
        kwargs={"period_months": req.period_months, "since": req.since, "until": req.until,
                "include_series": req.include_series, "with_contracts": req.with_contracts, "step": req.step},
        queue="risk_monitoring")
    return {"task_id": task.id, "status": "queued", "organisations": len(req.ids)}


@router.get("/organisations/{organisation_id}/profile")
@router.get("/organizations/{organisation_id}/profile", include_in_schema=False)
async def organisation_profile(organisation_id: int, since: Optional[str] = None, until: Optional[str] = None,
                               months: Optional[int] = None, role: Optional[str] = None,
                               x_api_database: str = Header(default="dev", alias="X-API-Database")):
    """Профиль организации за произвольный период — сразу в ответе (фильтр периода на карточке, 07.12.2026).

    Тот же расчёт, что у ``POST /organisations/analysis``, по закупкам, опубликованным в периоде: Псвод и зона
    заказчика, балл поставщика, метрики со знаменателями, концентрация, поведенческие риски, предупреждения. Без
    модели — резюме шаблонное. Ничего не записывает ни во внешнюю БД, ни к нам; изменения балла (``delta``) нет.

    Период: ``since`` … ``until`` (по умолчанию ``until`` — сегодня) или ``months`` месяцев до ``until``
    (по умолчанию ``ORG_PERIOD_MONTHS``). Не длиннее 60 месяцев.

    Args:
        organisation_id: id ``risk_monitoring_organisations`` (любая строка группы).
        since: Начало периода ``ГГГГ-ММ-ДД``.
        until: Конец периода ``ГГГГ-ММ-ДД`` (включительно).
        months: Длина периода, месяцев (1–60), если ``since`` не задан.
        role: ``customer`` / ``supplier`` — только одна секция (быстрее); по умолчанию обе.
        x_api_database: Окружение внешней системы.

    Returns:
        dict: ``organisation_id``, ``canonical_id``, ``status`` (``done`` / ``no_data`` / ``not_found`` / ``skipped``)
        и ``ai_analysis`` в формате результата организации: ``period`` (``since``, ``until``), ``customer``,
        ``supplier``, ``as_of``.

    Raises:
        HTTPException: 400 — неверные даты, ``since`` > ``until``, период длиннее 60 месяцев, неизвестная роль.
    """
    from datetime import date

    from configs.http_client_manager import HTTPClientManager
    from risk_monitoring.org_analyzer import ROLES, OrgAnalyzer, earliest_since

    _check_dates(since, until)
    if months is not None and not 1 <= months <= 60:
        raise HTTPException(status_code=400, detail="months — от 1 до 60")
    if role and role not in ROLES:
        raise HTTPException(status_code=400, detail=f"role — {' или '.join(ROLES)}")
    until = until or date.today().isoformat()
    if since and since > until:
        raise HTTPException(status_code=400, detail="Нужно since ≤ until")
    # 60 календарных месяцев вместе с днём конца — как проверяет карточка на дашбордах (07.12.2026)
    earliest = earliest_since(until)
    if since and since < earliest:
        raise HTTPException(status_code=400, detail=f"Период не длиннее 60 месяцев: начало не раньше {earliest}")
    async with HTTPClientManager(timeout=120.0) as mgr:
        oa = OrgAnalyzer(mgr, x_api_database, None, push_results=False, use_llm=False,
                         roles=(role,) if role else ROLES, period_months=months)
        oa.include_periods = False
        res = await oa.analyze_ids([organisation_id], since=since, until=until)
    out = res[0] if res else {"organisation_id": organisation_id, "status": "not_found"}
    if out.get("status") == "not_found":
        raise HTTPException(status_code=404, detail="Организация не найдена")
    if since and out.get("ai_analysis"):
        # заданы даты — длина периода в месяцах не определена
        out["ai_analysis"]["period"]["months"] = None
    return out


@router.get("/summary/range")
async def summary_range(since: str, until: str, organisation_id: Optional[int] = None, top: int = 10,
                        x_api_database: str = Header(default="dev", alias="X-API-Database")):
    """Сводка за произвольный период по срезам оценки (этап 3 «анализа на дату»), сразу в ответе.

    Состояние закупок на конец дня перед ``since`` и на конец дня ``until`` (ряд «история на даты», где он
    посчитан, иначе последний живой срез) и разница: вошли в красную зону и вышли из неё, новые, рост и снижение
    балла, появившиеся и снятые коды рисков. Без модели.

    Args:
        since: Начало периода ``ГГГГ-ММ-ДД``.
        until: Конец периода ``ГГГГ-ММ-ДД``.
        organisation_id: Только закупки этой организации как заказчика (все строки группы).
        top: Сколько закупок в списках (``to_red``, ``from_red``, ``score_up``, ``score_down``); по умолчанию 10, до
            5000 — полный список для сверки с дашбордом (14.12.2026).
        x_api_database: Окружение внешней системы.

    Returns:
        dict: см. :func:`risk_monitoring.range_summary.build`.

    Raises:
        HTTPException: 400 — неверные даты.
    """
    from configs.ai_repo import AIRepo
    from configs.http_client_manager import HTTPClientManager
    from risk_monitoring import range_summary as rs

    _check_dates(since, until)
    if not since or not until or since > until:
        raise HTTPException(status_code=400, detail="Нужны since ≤ until")
    from configs.settings import normalize_env

    # staging → stage, production → prod: срезы пишутся под коротким именем; без этого сводка по
    # «staging» читала пустое окружение и отдавала нули (08.12.2026)
    env = normalize_env(x_api_database)
    async with HTTPClientManager(timeout=120.0) as mgr, AIRepo() as repo:
        from risk_monitoring.org_analyzer import OrgAnalyzer

        oa = OrgAnalyzer(mgr, x_api_database, repo, push_results=False, use_llm=False, roles=("customer",),
                         period_months=600)
        ids = await oa.contract_ids([organisation_id]) if organisation_id else None
        prev = rs.day_before(since)
        start_hist = await repo.snapshots_at(env, "contract", prev, ids, source="history")
        start = rs.merge_states(start_hist, await repo.snapshots_at(env, "contract", prev, ids))
        end = rs.merge_states(await repo.snapshots_at(env, "contract", until, ids, source="history"),
                              await repo.snapshots_at(env, "contract", until, ids))
        # «вошли в красную зону» — по дням периода, как плитка дашборда и сводки месяца (08.12.2026)
        entered = rs.days_to_red(start, await repo.snapshots_between(env, "contract", since, until, ids),
                                 set(start_hist))
        # карточки, удалённые из внешней БД, не в счёт (15.12.2026): их срезы остаются у нас, а дашборд их не видит —
        # на проде за ноябрь это дало 42 лишних перехода в красную зону. С organisation_id ids уже из внешней БД
        deleted = 0
        if not organisation_id:
            alive = await _existing_contract_ids(oa, set(start) | set(end) | set(entered))
            if alive is not None:
                gone = (set(start) | set(end) | set(entered)) - alive
                deleted = len(gone)
                start = {k: v for k, v in start.items() if k not in gone}
                end = {k: v for k, v in end.items() if k not in gone}
                entered = {k: v for k, v in entered.items() if k not in gone}
        out = rs.build(start, end, since, until, entered_red=entered, top=max(1, min(int(top), 5000)))
        listed = sorted({x["card_id"] for k in ("to_red", "from_red", "score_up", "score_down") for x in out[k]["items"]})
        if listed:
            cards = {int(r["id"]): r for r in await oa._safe_query("daily_cards.sql", ids=listed)}
            # top передаётся и сюда: без него второй проход (с реквизитами) снова обрезал списки до 10 (15.12.2026)
            out = rs.build(start, end, since, until, cards, entered_red=entered, top=max(1, min(int(top), 5000)))
    if organisation_id:
        out["organisation_id"] = organisation_id
    else:
        out["contracts"]["deleted_excluded"] = deleted   # удалены из внешней БД — не учтены нигде в сводке
    return out


async def _existing_contract_ids(oa: Any, ids: set, chunk: int = 5000) -> Optional[set]:
    """Какие карточки закупок есть во внешней БД (``existing_contract_ids.sql``, порциями).

    Args:
        oa: ``OrgAnalyzer`` (его подключение к внешней БД).
        ids: id карточек из срезов.
        chunk: Размер порции ``IN (…)``.

    Returns:
        Optional[set]: id существующих карточек; ``None`` — запрос не выполнен (тогда сводка считается без отбора,
        а не обнуляется).
    """
    found: set = set()
    todo = sorted(int(i) for i in ids)
    try:
        for i in range(0, len(todo), chunk):
            rows = await oa._query("existing_contract_ids.sql", ids=todo[i:i + chunk])
            found.update(int(r["id"]) for r in rows)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Проверка существования карточек не выполнена: {type(e).__name__}: {e}")
        return None
    return found
