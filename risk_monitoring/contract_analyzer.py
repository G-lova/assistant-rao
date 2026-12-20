"""Анализ закупки/контракта по карточке ``risk_monitoring_contracts`` (этапы S2–S3a) и запись ``ai_analysis``.

Документы повторно не анализируются: берутся сохранённые результаты файлов и XML — во внешней БД, а если их там нет,
у нас (``ai_rm_results``). Файлы и XML закупки, у которых результата нет ни там, ни там, анализируются
(``analyze_documents``): сначала файлы, затем XML (событие получает резюме и риски файлов). Затем — значения правил,
реестр 19.28 и ``dataset`` (правила сборки — ``contract_package``).
Модель пишет только резюме (``settings.PACKAGE_LLM_RESUME``), один короткий запрос на закупку.

Закупка — сводный объект, его анализ пересчитывается при каждом запросе. Если входные данные не изменились
(``pipeline.input_hash``), пересчёт пропускается (``status = unchanged``), кроме режима отладки (``force``).
"""
import asyncio
import copy
from collections import defaultdict
from typing import Any, Dict, List, Optional, Sequence, Tuple

from configs.config import Config
from configs.logger import get_logger
from risk_monitoring import contract_package as cp
from configs import settings
from risk_monitoring import passport, progress, risk_catalog, rm_sql, text_format

logger = get_logger(__name__)

EXTERNAL_TABLE = "risk_monitoring_contracts"
STAGE = "S2"
PROMPT_VERSION = "contract-resume-6"

RESUME_SYSTEM = (
    "Ты — аналитик риск-мониторинга госзакупок (44-ФЗ, 223-ФЗ). По паспорту закупки, её рискам и событиям напиши "
    "резюме для аналитика: до 7 предложений, по-русски, без вступлений. Что закупают и на какой стадии, главные риски "
    "со ссылкой на источник (документ, событие ЕИС, правило, реестр), что проверить в первую очередь. Не придумывай "
    "фактов, которых нет во входных данных; не делай вывод о нарушении — только о признаках риска. Не используй коды рисков и правил (вида DOC-002, FIN-004, BEH-005, pz_p1) — называй риски словами, понятными заказчику. Если у риска указано possible_exclusion — скажи, что по "
    "документам возможно законное исключение и его стоит проверить. Если есть composite_risks — назови это "
    "сочетание признаков (оно опаснее каждого признака по отдельности) и из каких признаков оно сложилось. "
    "execution — исполнение контракта (просрочка, доли исполнения и оплаты), benchmark — сравнение снижения цены и "
    "числа заявок с похожими закупками системы: упомяни, если есть заметное отличие. "
    + text_format.instruction())
RESUME_SCHEMA = {"type": "object", "properties": {"resume": {"type": "string"}}, "required": ["resume"]}


def _none(v: Any) -> Any:
    """NaN/NaT из DataFrame и JSON ``null`` → ``None``.

    ``JSON_UNQUOTE(JSON_EXTRACT(...))`` над значением ``null`` возвращает строку ``"null"``: без замены она
    считалась признаком изменения/расторжения контракта и «поставщиком» с ИНН ``null`` (аналитика организаций
    20.10.2026: изменено и расторгнуто 60 % контрактов у всех трёх заказчиков, HHI по поставщику ``null``).
    """
    if isinstance(v, str) and v.strip().lower() == "null":
        return None
    try:
        import pandas as pd

        return None if (not isinstance(v, (list, dict, str, bytes)) and pd.isna(v)) else v
    except (TypeError, ValueError, ImportError):
        return v


def _counts(results: List[Dict[str, Any]]) -> Dict[str, int]:
    """Счётчики результатов анализа документов по статусам."""
    out: Dict[str, int] = {}
    for r in results:
        out[r.get("status", "unknown")] = out.get(r.get("status", "unknown"), 0) + 1
    return out


def snapshots_as_of(built: Dict[str, Any]) -> str:
    """Дата состояния результата закупки ``ГГГГ-ММ-ДД``: дата самого позднего учтённого события ЕИС (лента
    ``events`` — от новых), без событий — сегодня."""
    from datetime import date

    events = [e for e in built.get("events") or [] if isinstance(e, dict) and e.get("event_at")]
    day = str(events[0]["event_at"])[:10] if events else ""
    try:
        return date.fromisoformat(day).isoformat()
    except ValueError:
        return date.today().isoformat()


def rescore(built: Dict[str, Any], cfg: Any = settings) -> None:
    """Пересчёт порядка рисков, балла, зоны и интегрального риска после изменения уровней (исключения по
    документам, затухание). Прошлый балл для изменения — прежний ``profile.previous_score``."""
    built["risks"].sort(key=lambda r: (r.get("level") or 0) * (r.get("confidence") or 0), reverse=True)
    # составные риски (CR-*) — ещё один фактор балла, хранятся отдельно от risks
    scored = list(built["risks"]) + list(built.get("composite_risks") or [])
    built["profile"] = cp.profile(scored, built["profile"].get("previous_score"),
                                  built.get("confirmed_codes") or (), cfg.CONFIRMED_WEIGHT, tuple(cfg.SCORE_ZONES),
                                  cfg.SCORE_DECAY, cfg.AI_UNCONFIRMED_WEIGHT)
    built["total_risk"] = passport.total_risk(scored)


async def history_origins(repo: Any, env: str, ids: List[int]) -> Dict[int, Dict[str, str]]:
    """Дата появления рисков закупок по ряду «история на даты» (08.12.2026).

    Последняя точка истории закупки хранит ``risk_first`` — дату первого выявления каждого риска, посчитанную по
    событиям ЕИС. Текущая оценка и еженедельный пересчёт затухания считают затухание от неё, а не от момента, когда
    сервис впервые нашёл риск: иначе у закупок, проанализированных с опозданием (или пересчитанных массово), текущий
    балл выше последней точки истории (stage, 08.12: 312 закупок из 1 510).

    Args:
        repo: ``AIRepo`` (``snapshots_at``); нет — пусто.
        env: Окружение.
        ids: id закупок.

    Returns:
        Dict[int, Dict[str, str]]: ``id → {код: дата}``; закупки без истории — нет в ответе.
    """
    from datetime import date as _date

    if repo is None or not hasattr(repo, "snapshots_at") or not ids:
        return {}
    try:
        snaps = await repo.snapshots_at(env, "contract", _date.today().isoformat(), ids, source="history")
    except Exception as e:  # noqa: BLE001 — без истории затухание считается как раньше
        logger.warning(f"Даты появления рисков по истории не прочитаны: {type(e).__name__}: {e}")
        return {}
    return {int(k): v.get("risk_first") for k, v in (snaps or {}).items() if (v or {}).get("risk_first")}


def history_decay_dates(first: Any, last: Any) -> List[Any]:
    """Дни пересчёта затухания в ряду истории — как у живого пересчёта (``rm_decay_task``, по понедельникам).

    Args:
        first: Первая дата ряда (первое событие ЕИС).
        last: Последняя дата ряда.

    Returns:
        List[Any]: Даты (``date``) по возрастанию; пусто, если ``RM_HISTORY_DECAY_WEEKDAY`` = ``None``.
    """
    from datetime import timedelta as _td

    wd = settings.RM_HISTORY_DECAY_WEEKDAY
    if wd is None or first is None or last is None or last <= first:
        return []
    d = first + _td(days=(int(wd) - first.weekday()) % 7 or 7)
    out = []
    while d <= last:
        out.append(d)
        d += _td(days=7)
    return out


class ContractAnalyzer:
    """Анализ закупок/контрактов по id карточек.

    Args:
        http_manager: ``HTTPClientManager``.
        environment: Окружение внешней системы (``X-API-Database``).
        repo: ``AIRepo`` — внутреннее хранилище результатов (``ai_rm_results``); ``None`` — без него.
        push_results: Записывать ``ai_analysis`` во внешнюю БД.
        force: Пересчитать, даже если входные данные не изменились (режим отладки).
        use_llm: Резюме пишет модель (иначе — шаблон); также ``EventAnalyzer`` для непроанализированных XML.
        analyze_documents: Анализировать файлы и XML закупки, у которых нет результата ни во внешней БД, ни у нас.
    """

    def __init__(self, http_manager: Any, environment: str, repo: Any = None, push_results: bool = True,
                 force: bool = False, use_llm: bool = True, analyze_documents: bool = True):
        """Создаёт доступ к внешней БД, клиент записи и (при ``use_llm``) модель для резюме."""
        from configs.data_fetcher import DataFetcher
        from risk_monitoring.risk_monitoring_api import RiskMonitoringAPI

        cfg = Config()
        db = cfg.get_database_config(environment)
        self.env = (environment or cfg.APP_ENV).lower()
        self.repo = repo
        self.http_manager = http_manager
        self.environment = environment
        self.use_llm = use_llm
        self.analyze_documents = analyze_documents
        self.push_results = push_results
        self.force = force
        self.data_fetcher = DataFetcher(db.url, db.headers, http_manager)
        self.risk_api = RiskMonitoringAPI(http_manager, environment)
        self.llm = None
        self.model = None
        if use_llm and settings.PACKAGE_LLM_RESUME:
            from configs.llm_client import get_llm
            from risk_monitoring.llm_json import LLMJson, reasoning_llm

            base_client, base_model = get_llm()
            client, self.model = reasoning_llm(base_client, base_model)
            self.llm = LLMJson(client, self.model, concurrency=2)
            # запасная модель для JSON-ответов, если отдельная модель «с мышлением» его не дала
            self.llm.fallback = LLMJson(base_client, base_model, concurrency=2) if self.model != base_model else None
        self.stats: Dict[str, Any] = {"llm_resume": 0}
        self.documents: Dict[str, Any] = {}

    async def _query(self, name: str, head: List[Any] = (), **lists: List[Any]) -> List[Dict[str, Any]]:
        """Выполняет ``queries/rm/<name>`` и возвращает строки как словари."""
        # длинные списки id — частями (08.12.2026: 422 «sql не длиннее 65 535 символов» на 33 080 файлах)
        return await rm_sql.fetch_rows(self.data_fetcher, name, head=head, conv=_none, **lists)

    async def _safe_query(self, name: str, head: List[Any] = (), **lists: List[Any]) -> List[Dict[str, Any]]:
        """Запрос, сбой которого не останавливает анализ (таблицы может не быть в окружении)."""
        try:
            return await self._query(name, head, **lists)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Запрос {name} не выполнен: {type(e).__name__}: {e}")
            return []

    async def _internal(self, kind: str, ids: List[int]) -> Dict[int, Dict[str, Any]]:
        """Сохранённые у нас результаты (``ai_rm_results``)."""
        if not ids or self.repo is None or not hasattr(self.repo, "get_rm_results"):
            return {}
        try:
            return await self.repo.get_rm_results(self.env, kind, ids)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Внутренние результаты ({kind}) не получены: {type(e).__name__}: {e}")
            return {}

    # ------------------------------------------------------------------ сбор входных данных
    async def _fill_from_internal(self, files: List[Dict[str, Any]]) -> None:
        """Файлы без результата во внешней БД получают тип, резюме, риски и суммы из нашего хранилища."""
        missing = [int(f["id"]) for f in files if f.get("rm_status") != "completed"]
        stored = await self._internal("file", missing)
        for f in files:
            s = stored.get(int(f["id"]))
            if not s or s.get("status") != "completed":
                continue
            ai = s["ai_analysis"] or {}
            f.update(rm_status="completed", source="internal", detected_type=(ai.get("doc_type") or {}).get("detected_type"),
                     resume=ai.get("resume"), total_doc_risk=ai.get("total_doc_risk"), risks=ai.get("risks"),
                     finances=(ai.get("raw_data") or {}).get("finances") if isinstance(ai.get("raw_data"), dict) else None,
                     superseded_by=ai.get("superseded_by"), content_sha256=ai.get("content_sha256"))

    async def _texts(self, files: List[Dict[str, Any]]) -> Dict[int, str]:
        """Тексты действующих документов закупки из нашего хранилища (``ai_documents`` по ``content_sha256``).

        Документ без хэша, с удалённым политикой хранения текстом или при сбое БД пропускается.

        Returns:
            Dict[int, str]: ``file_id → текст``.
        """
        if self.repo is None or not hasattr(self.repo, "get_document_by_sha"):
            return {}
        out: Dict[int, str] = {}
        for f in files:
            sha = f.get("content_sha256")
            if f.get("superseded_by") or not sha or sha == "null":
                continue
            try:
                row = await self.repo.get_document_by_sha(str(sha))
            except Exception as e:  # noqa: BLE001
                logger.warning(f"Текст файла {f.get('id')} не получен: {type(e).__name__}: {e}")
                continue
            if row and row["text"]:
                out[int(f["id"])] = row["text"]
        return out

    async def _registry_dates(self, black: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Дата появления записей реестра 19.28 в файле реестра ЕИС (загрузки портала ``rgp_*``, 17.12.2026).

        Нет таблиц загрузок или ошибка — записи как есть (``first_seen`` не заполняется): REG-001 от этого не зависит.
        """
        from risk_monitoring import registry_1928

        try:
            st = await self._query("rgp_status.sql")
            first = await self._query("rgp_first_seen.sql", inns=sorted({str(b.get("inn")) for b in black}))
            row = st[0] if st else {}
            merged = registry_1928.merge_first_seen(black, first, row.get("first_publication_date"))
            # дата последнего файла реестра ЕИС — оговорка «реестр на дату …» в доказательстве REG-001
            as_of = str(row.get("publication_date") or "")[:10] or None
            return [{**b, "registry_as_of": as_of} for b in merged]
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Даты появления записей реестра 19.28 не прочитаны: {type(e).__name__}: {e}")
            return black

    async def _clauses(self, by: Dict[int, Dict[str, Any]]) -> Dict[int, Dict[str, Any]]:
        """Положения о закупке заказчиков 223-ФЗ на дату извещения — для риска PROC-013 (17.12.2026).

        Запрашиваются только закупки 223-ФЗ с извещением не раньше ``CLAUSE_398_FROM``; положения лежат в наших
        таблицах типовых положений (``rm_typal_clauses``). Сбой (нет таблиц, нет пула) — без риска.

        Returns:
            Dict[int, Dict[str, Any]]: ``id карточки → положение`` (``TypalRepo.customer_clause``).
        """
        if not getattr(settings, "CLAUSE_398_ENABLED", True) or getattr(self.repo, "pool", None) is None:
            return {}
        since = str(getattr(settings, "CLAUSE_398_FROM", "2027-03-01"))
        out: Dict[int, Dict[str, Any]] = {}
        try:
            from risk_monitoring.typal_clauses import TypalRepo

            typal = TypalRepo(self.repo.pool)
            for cid, item in by.items():
                card = item["card"]
                if risk_catalog.normalize_fz(card.get("fz_type")) != 223:
                    continue
                ds = cp.as_json(card.get("dataset")) or {}
                published = str(((ds.get("izvejenie") or {}).get("dt")) or "")[:10]
                inn = str(((ds.get("owner") or {}).get("zak_inn")) or "").strip()
                if not inn or not published or published < since:
                    continue
                found = await typal.customer_clause(inn, ((ds.get("owner") or {}).get("zak_kpp")) or None, published)
                if found:
                    out[cid] = found
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Положения заказчиков для PROC-013 не прочитаны: {type(e).__name__}: {e}")
        return out

    async def _fill_xml_from_internal(self, xmls: List[Dict[str, Any]]) -> None:
        """XML без результата во внешней БД получают событие, резюме и риски из нашего хранилища."""
        missing = [int(x["id"]) for x in xmls if x.get("rm_status") != "completed"]
        stored = await self._internal("xml", missing)
        for x in xmls:
            s = stored.get(int(x["id"]))
            if s and s.get("status") == "completed":
                ai = s["ai_analysis"] or {}
                x.update(rm_status="completed", source="internal", event=ai.get("event"), resume=ai.get("resume"),
                         risks=ai.get("risks"))

    async def _analyze_missing(self, data: Dict[str, Any]) -> bool:
        """Анализирует файлы и XML закупок, у которых нет результата ни во внешней БД, ни у нас.

        Файлы — ``AIFileAnalyzer`` (уже проанализированные и исчерпавшие попытки он сам пропускает), затем XML —
        ``XmlEventAnalyzer`` со свежими результатами файлов. Результаты пишутся во внешнюю БД (``push``) и у нас.

        Returns:
            bool: Что-то проанализировано — входные данные нужно перечитать.
        """
        file_ids = [int(f["id"]) for f in data["files"] if f.get("rm_status") != "completed"]
        xml_ids = [int(x["id"]) for x in data["xmls"] if x.get("rm_status") != "completed"]
        if not (file_ids or xml_ids) or self.repo is None:
            progress.note("все файлы и XML закупок уже проанализированы")
            return False
        logger.info(f"Закупки: анализ недостающих документов — файлов {len(file_ids)}, XML {len(xml_ids)}")
        fresh: Dict[int, Dict[str, Any]] = {}
        if file_ids:
            from risk_monitoring.ai_file_analyzer import AIFileAnalyzer

            fa = AIFileAnalyzer(self.http_manager, self.environment, self.repo, push_results=self.push_results)
            f_res = await fa.analyze_ids(file_ids)
            fresh = {int(r["file_id"]): r["ai_analysis"] for r in f_res if r.get("ai_analysis") and r.get("file_id") is not None}
            self.documents["files"] = _counts(f_res)
            self.documents["files_stats"] = fa.stats
        if xml_ids:
            from risk_monitoring.xml_event_analyzer import XmlEventAnalyzer

            xa = XmlEventAnalyzer(self.http_manager, self.environment, push_results=self.push_results,
                                  use_llm=self.use_llm, results_repo=self.repo)
            xa.file_results = fresh
            self.documents["xml"] = _counts(await xa.analyze_ids(xml_ids))
            self.documents["xml_stats"] = getattr(xa, "stats", {})
        return True

    async def _load(self, ids: List[int]) -> Dict[str, Any]:
        """Все входные данные по карточкам одним набором запросов."""
        cards = await self._query("contract_cards.sql", ids=ids)
        files = await self._query("contract_files.sql", ids=ids)
        await self._fill_from_internal(files)
        xmls = await self._query("contract_xml.sql", ids=ids)
        await self._fill_xml_from_internal(xmls)
        rules = await self._safe_query("contract_rules.sql", ids=ids)
        statuses_rows = await self._safe_query("file_risk_statuses.sql", ids=[int(f["id"]) for f in files]) if files else []
        # решения аналитиков по всем строкам рисков закупки (закупка, файлы, события) — 05.11.2026
        decisions = await self._safe_query("risk_decisions.sql", ids=ids)
        inns = sorted({str(i) for i in ((cp.as_json(c.get("dataset")) or {}).get("supplier", {}).get("post_inn") for c in cards) if i})
        black = await self._safe_query("black_list.sql", inns=inns) if inns else []
        if black:
            black = await self._registry_dates(black)
        rnp = await self._safe_query("rnp_entries.sql", inns=inns) if inns else []
        supplier_counts = await self._supplier_counts(cards)
        return {"cards": cards, "files": files, "xmls": xmls, "rules": rules, "statuses": statuses_rows, "black": black, "rnp": rnp,
                "supplier_counts": supplier_counts, "decisions": decisions}

    async def _supplier_counts(self, cards: List[Dict[str, Any]]) -> Dict[int, Dict[str, int]]:
        """Контракты заказчика каждой закупки за период по поставщикам (для BEH-006 «любимый поставщик»).

        Заказчик — все строки ``risk_monitoring_organisations`` с его ИНН/КПП (по годам и дубли).

        Returns:
            Dict[int, Dict[str, int]]: ``id карточки → {ИНН поставщика: число контрактов}``.
        """
        from datetime import date, timedelta

        org_ids = sorted({int(c["organisation_id"]) for c in cards if c.get("organisation_id") is not None})
        if not org_ids:
            return {}
        rows = await self._safe_query("org_rows.sql", ids=org_ids)
        inns = sorted({str(r["inn"]).strip() for r in rows if r.get("inn")})
        group = await self._safe_query("org_group.sql", inns=inns) if inns else []
        key = {int(r["id"]): (str(r.get("inn") or "").strip(), str(r.get("kpp") or "").strip()) for r in rows + group}
        all_ids = sorted({i for i, k in key.items() if k in {key.get(o) for o in org_ids}})
        since = (date.today() - timedelta(days=round(30.44 * settings.ORG_PERIOD_MONTHS))).isoformat()
        counts_rows = await self._safe_query("customer_supplier_counts.sql", head=[since], ids=all_ids) if all_ids else []
        by_key: Dict[Tuple[str, str], Dict[str, int]] = defaultdict(lambda: defaultdict(int))
        for r in counts_rows:
            k = key.get(int(r["organisation_id"])) if r.get("organisation_id") is not None else None
            inn = str(r.get("supplier_inn") or "").strip()
            if k and inn:
                by_key[k][inn] += int(cp.num(r.get("contracts")) or 0)
        return {int(c["id"]): dict(by_key.get(key.get(int(c["organisation_id"])), {}))
                for c in cards if c.get("organisation_id") is not None}

    @staticmethod
    def _group(data: Dict[str, Any]) -> Dict[int, Dict[str, Any]]:
        """Раскладывает входные данные по карточкам."""
        by: Dict[int, Dict[str, Any]] = {int(c["id"]): {"card": c, "files": [], "xmls": [], "values": None}
                                         for c in data["cards"]}
        for f in data["files"]:
            if f.get("card_id") is not None and int(f["card_id"]) in by:
                by[int(f["card_id"])]["files"].append(f)
        for x in data["xmls"]:
            if x.get("card_id") is not None and int(x["card_id"]) in by:
                by[int(x["card_id"])]["xmls"].append(x)
        for r in data["rules"]:  # отсортированы по убыванию даты расчёта — берём первый
            k = int(r["card_id"])
            if k in by and by[k]["values"] is None:
                by[k]["values"] = cp.as_json(r.get("rule_values")) or {}
        return by

    # ------------------------------------------------------------------ вход
    async def analyze_ids(self, card_ids: List[int]) -> List[Dict[str, Any]]:
        """Анализирует закупки по id карточек.

        Args:
            card_ids: id ``risk_monitoring_contracts``.

        Returns:
            List[Dict[str, Any]]: По одному результату на id: ``status`` (``done`` / ``unchanged`` / ``not_found`` /
            ``error``), ``pushed``, ``ai_analysis``.
        """
        ids = list(dict.fromkeys(int(i) for i in card_ids))
        progress.subject(f"Закупки ({len(ids)})")
        async with progress.step("чтение закупок, файлов, XML, правил и реестра 19.28") as st:
            data = await self._load(ids)
            st["detail"] = (f"закупок {len(data['cards'])}, файлов {len(data['files'])}, XML {len(data['xmls'])}, "
                            f"расчётов правил {len(data['rules'])}")
        if self.analyze_documents and await self._analyze_missing(data):
            progress.subject(f"Закупки ({len(ids)})")
            async with progress.step("повторное чтение данных закупок после анализа документов"):
                data = await self._load(ids)   # результаты документов — во внешней БД или у нас
        by = self._group(data)
        # положения заказчиков 223-ФЗ на дату извещения — риск PROC-013 (Закон № 398-ФЗ, 17.12.2026)
        self.clauses = await self._clauses(by)
        # прошлые результаты закупок — для событий риска и даты первого выявления (затухание)
        self.previous = await self._internal("contract", ids)
        self.history_origins = await history_origins(self.repo, self.env, ids)
        await self._load_peers()
        await self._load_checks()
        await self._load_bids(ids)
        statuses: Dict[Tuple[int, str], int] = {}
        for s in data["statuses"]:
            try:
                statuses[(int(s["file_id"]), s["rule_id"])] = int(s["status"])
            except (TypeError, ValueError):
                continue
        from risk_monitoring import risk_decisions

        self.decisions = risk_decisions.group_rows(data.get("decisions") or [])
        black_by_inn: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for b in data["black"]:
            black_by_inn[str(b.get("inn") or "").strip()].append(b)
        self.rnp_by_inn: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for e in data.get("rnp") or []:
            self.rnp_by_inn[str(e.get("inn") or "").strip()].append(e)
        sem = asyncio.Semaphore(3)

        async def one(cid: int) -> Dict[str, Any]:
            """Одна карточка с обработкой ошибок."""
            async with sem:
                try:
                    return await self._analyze_card(by[cid], statuses, black_by_inn,
                                                    data.get("supplier_counts", {}).get(cid))
                except Exception as e:  # noqa: BLE001 — сбой одной закупки не останавливает остальные
                    logger.error(f"Ошибка анализа закупки {cid}: {e}", exc_info=True)
                    return {"card_id": cid, "status": "error", "error": f"{type(e).__name__}: {e}", "pushed": False}

        results = await asyncio.gather(*(one(i) for i in ids if i in by))
        return list(results) + [{"card_id": i, "status": "not_found"} for i in ids if i not in by]

    async def _analyze_card(self, item: Dict[str, Any], statuses: Dict[Tuple[int, str], int],
                            black_by_inn: Dict[str, List[Dict[str, Any]]],
                            supplier_counts: Optional[Dict[str, int]] = None) -> Dict[str, Any]:
        """Анализ одной закупки: сборка, резюме, запись."""
        card = item["card"]
        cid = int(card["id"])
        progress.subject(f"Закупка {cid} ({card.get('number') or ''})")
        dataset = cp.as_json(card.get("dataset")) or {}
        inn = str((dataset.get("supplier") or {}).get("post_inn") or "").strip()
        texts: Optional[Dict[int, str]] = None
        if cp.absence_claims(item["files"]):
            async with progress.step("проверка «отсутствует …» по текстам документов закупки") as st:
                texts = await self._texts(item["files"])
                n = cp.drop_absence_contradicted(item["files"], texts, statuses)
                st["detail"] = f"текстов {len(texts)}, снято рисков {n}"
        built = cp.build_contract_analysis(card=card, files=item["files"], xmls=item["xmls"], values=item["values"],
                                           black=black_by_inn.get(inn, []), statuses=statuses,
                                           previous_score=cp.num(card.get("prev_score")),
                                           supplier_counts=supplier_counts,
                                           rnp=getattr(self, "rnp_by_inn", {}).get(inn, []),
                                           checks=getattr(self, "checks", []),
                                           bids=(getattr(self, "bids", None) or {}).get(cid, []),
                                           clause=(getattr(self, "clauses", None) or {}).get(cid))
        h = built.pop("input_hash")
        from risk_monitoring import risk_decisions

        decided = (getattr(self, "decisions", None) or {}).get(cid)
        if decided and any(st != risk_decisions.PENDING for st in (decided.get("rows") or {}).values()):
            # решения по рискам правил и событий тоже меняют результат; строки «на рассмотрении» — нет
            # (без решений отпечаток прежний, повторного анализа с моделью не будет)
            h = cp.input_hash(h, risk_decisions.decisions_hash(decided))
        progress.note(f"сборка: рисков {len(built['risks'])}, балл {built['profile']['score']} ({built['profile']['zone']})")
        if not self.force and card.get("rm_status") == "completed" and card.get("prev_hash") == h:
            progress.note("входные данные не изменились — пересчёт не нужен")
            return {"card_id": cid, "status": "unchanged", "pushed": False}
        prev_ai = ((getattr(self, "previous", {}) or {}).get(cid) or {}).get("ai_analysis") or {}
        self._benchmark(built)
        checks = await self._rule_checks(built, item, texts)
        # затухание — от даты появления риска по событиям ЕИС, как в истории (08.12.2026)
        self._dynamics(built, item, prev_ai, origin=(getattr(self, "history_origins", None) or {}).get(cid))
        async with progress.step("резюме закупки" + (" (модель)" if self.llm else " (шаблон)")):
            resume, used_llm = await self._resume(built)
            resume = text_format.normalize(resume)
        versions = {"contract_resume": PROMPT_VERSION} if used_llm else {}
        if built.get("composite_risks"):
            from risk_monitoring import composite_risks as cr

            versions["composite_risks"] = cr.load_config().get("version")
        if checks:
            from risk_monitoring.rule_exclusions import load_config

            versions["rule_exclusions"] = load_config().get("version")
        pipeline = passport.pipeline_block(STAGE, "completed", self.model if (used_llm or checks) else None,
                                           versions, debug=self.force)
        pipeline.update(schema_version=cp.SCHEMA_VERSION, input_hash=h, decisions_hash=built.pop("decisions_hash", None),
                        inputs={"files": len(item["files"]), "xml": len(item["xmls"]),
                                "rules": bool(item["values"]), "black_list": len(black_by_inn.get(inn, []))})
        from risk_monitoring import resume_entities

        ai = {**built, "resume": resume, "pipeline": pipeline, "analyzed_at": passport.now_iso(),
              # дата состояния (01.12.2026): самое позднее учтённое событие ЕИС — для истории балла на дашбордах
              # (журнал ai_analysis_log строит точки по ней, а не по времени записи)
              "as_of": snapshots_as_of(built),
              # заказчик и поставщик — для ссылок на организации в тексте модели (дашборды, 12.11.2026)
              "resume_entities": resume_entities.finalize(resume_entities.for_purchase(built.get("passport")),
                                                          resume)}
        result = {"card_id": cid, "status": "done", "pushed": False, "score": built["profile"]["score"],
                  "zone": built["profile"]["zone"], "risks": len(built["risks"]), "ai_analysis": ai}
        if self.push_results:
            try:
                async with progress.step("запись результата во внешнюю БД"):
                    await self.risk_api.patch_ai_analysis(EXTERNAL_TABLE, cid, ai)
                result["pushed"] = True
            except Exception as e:  # noqa: BLE001 — результат сохранён у нас
                logger.error(f"Не удалось записать ai_analysis закупки {cid}: {e}")
                result["push_error"] = str(e)
        async with progress.step("сохранение результата во внутренней БД"):
            await self._save_internal(cid, ai, result["pushed"], result.get("push_error"))
        return result

    # ------------------------------------------------------------------ история оценки на даты (этап 2, 30.11.2026)
    async def history(self, card_ids: List[int], until: Optional[str] = None, save: bool = True,
                      include_series: bool = False) -> List[Dict[str, Any]]:
        """Оценка закупок на даты их событий ЕИС — ряд срезов (:mod:`risk_monitoring.as_of`, :mod:`snapshots`).

        Для каждой даты события закупка собирается заново только из того, что было известно к концу дня
        (:func:`as_of.inputs_on`); затухание рисков считается на эту дату, дата первого выявления риска переносится
        из предыдущей даты ряда. Без модели: резюме не пишется, перепроверка правил моделью берётся из текущего
        результата. Результат закупки во внешней БД и у нас (``ai_rm_results``) **не меняется**: ряд пишется только в
        ``rm_snapshots`` (``source = history``), прежний ряд закупки заменяется.

        Args:
            card_ids: id карточек.
            until: Последняя дата ряда ``ГГГГ-ММ-ДД`` (по умолчанию — все события).
            save: Записать ряд в ``rm_snapshots``.
            include_series: Вернуть ряд в ответе.

        Returns:
            List[Dict[str, Any]]: По закупке: ``card_id``, ``status`` (``done`` / ``no_events`` / ``not_found`` /
            ``error``), ``dates``, ``written``, ``first`` и ``last`` (дата, балл, зона), ``series`` по запросу.
        """
        from datetime import date as _date

        ids = list(dict.fromkeys(int(i) for i in card_ids))
        until_d = _date.fromisoformat(until) if until else None
        progress.subject(f"История оценки закупок ({len(ids)})")
        async with progress.step("чтение закупок, файлов, XML, правил и реестров"):
            data = await self._load(ids)
        by = self._group(data)
        self.previous = await self._internal("contract", ids)   # текущий результат — для перепроверки правил
        await self._load_checks()
        await self._load_bids(ids)
        # сравнение с похожими закупками (FIN-001) — как в текущей оценке (07.12.2026): без него последняя точка
        # истории расходилась с текущим баллом
        await self._load_peers()
        self.history_supplier_counts = data.get("supplier_counts") or {}
        statuses: Dict[Tuple[int, str], int] = {}
        for s in data["statuses"]:
            try:
                statuses[(int(s["file_id"]), s["rule_id"])] = int(s["status"])
            except (TypeError, ValueError):
                continue
        from risk_monitoring import risk_decisions

        self.decisions = risk_decisions.group_rows(data.get("decisions") or [])
        # даты решений: журнал смен статуса (с 04.12.2026) и status_changed_at строк без записи в журнале (06.12.2026)
        self.decision_events = risk_decisions.add_status_dates(
            risk_decisions.group_events(await self._safe_query("risk_decision_events.sql", ids=ids)),
            await self._safe_query("risk_decision_dates.sql", ids=ids))
        black_by_inn: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for b in data["black"]:
            black_by_inn[str(b.get("inn") or "").strip()].append(b)
        rnp_by_inn: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for e in data.get("rnp") or []:
            rnp_by_inn[str(e.get("inn") or "").strip()].append(e)
        out: List[Dict[str, Any]] = []
        for cid in ids:
            if cid not in by:
                out.append({"card_id": cid, "status": "not_found"})
                continue
            try:
                out.append(await self._history_card(by[cid], statuses, black_by_inn, rnp_by_inn, until_d, save,
                                                    include_series))
            except Exception as e:  # noqa: BLE001 — сбой одной закупки не останавливает остальные
                logger.error(f"История оценки закупки {cid}: {e}", exc_info=True)
                out.append({"card_id": cid, "status": "error", "error": f"{type(e).__name__}: {e}"})
        return out

    async def _history_card(self, item: Dict[str, Any], statuses: Dict[Tuple[int, str], int],
                            black_by_inn: Dict[str, List[Dict[str, Any]]], rnp_by_inn: Dict[str, List[Dict[str, Any]]],
                            until: Optional[Any], save: bool, include_series: bool) -> Dict[str, Any]:
        """Ряд срезов одной закупки по датам её событий (:meth:`history`)."""
        from datetime import datetime as _dt, time as _time, timezone as _tz

        from risk_monitoring import as_of, snapshots
        from risk_monitoring import rule_exclusions as rx

        from datetime import date as _date

        from risk_monitoring import risk_decisions

        cid = int(item["card"]["id"])
        progress.subject(f"История закупки {cid}")
        eis_dates = as_of.xml_dates(item["xmls"], until)
        last = until or _date.today()
        first_reason = "eis"
        if not eis_dates:
            # закупка без событий ЕИС, только с файлами (08.12.2026): ряд с даты публикации карточки — все файлы на
            # эту дату уже есть (недатированные), дальше — решения аналитиков и затухание. Без ряда плитка дашборда
            # брала точки журнала, а сводка сервиса — нет, и «перешли в красную зону» расходились
            card_day = as_of._day(item["card"].get("date_public"))
            if card_day is None or card_day > last:
                return {"card_id": cid, "status": "no_events", "dates": 0, "written": 0}
            eis_dates, first_reason = [card_day], "card"
        # кроме дат событий ЕИС — дни решений аналитиков и пересчётов затухания (06.12.2026): балл меняется и без
        # новых документов, а точка ряда должна стоять на дату пересчёта, как у живого результата
        events = (getattr(self, "decision_events", None) or {}).get(cid) or {}
        reasons: Dict[Any, str] = {d: first_reason for d in eis_dates}
        for d in history_decay_dates(eis_dates[0], last):
            reasons.setdefault(d, "decay")
        for day in risk_decisions.decision_days(events):
            d = _date.fromisoformat(day)
            if eis_dates[0] <= d <= last:
                reasons[d] = "decision" if reasons.get(d) != "eis" else "eis"
        dates = sorted(reasons)
        texts: Optional[Dict[int, str]] = None
        if cp.absence_claims(item["files"]):
            texts = await self._texts(item["files"])
        current = ((getattr(self, "previous", {}) or {}).get(cid) or {}).get("ai_analysis") or {}
        stored_checks = current.get("rule_checks") or {}
        counts = (getattr(self, "history_supplier_counts", None) or {}).get(cid)
        prev: Dict[str, Any] = {}
        series: List[Dict[str, Any]] = []
        base: Optional[Tuple[Dict[str, Any], Dict[str, Any]]] = None
        base_statuses: Optional[Dict[Tuple[int, str], int]] = None
        for d in dates:
            # статусы строк рисков файлов на дату: «Отклонён» / «Не относится» снимают риск документа при сборке
            st_on = risk_decisions.file_statuses_on(statuses, events, d.isoformat())
            if reasons[d] in ("eis", "card") or base is None or st_on != base_statuses:
                base_statuses = st_on
                inp = as_of.inputs_on(item, d, getattr(self, "checks", None) or [])
                ds = inp["card"]["dataset"]
                inn = str((ds.get("supplier") or {}).get("post_inn") or "").strip()
                if texts:
                    cp.drop_absence_contradicted(inp["files"], texts, st_on)
                built = cp.build_contract_analysis(card=inp["card"], files=inp["files"], xmls=inp["xmls"],
                                                   values=inp["values"], black=black_by_inn.get(inn, []) if inn else [],
                                                   statuses=st_on,
                                                   previous_score=(prev.get("profile") or {}).get("score"),
                                                   # BEH-006 «любимый поставщик» — по текущим контрактам
                                                   # заказчика, как в текущей оценке (07.12.2026)
                                                   supplier_counts=counts,
                                                   rnp=rnp_by_inn.get(inn, []) if inn else [],
                                                   checks=inp["checks"], on=d,
                                                   # заявки — протоколы до даты (purchase_signals(on=d))
                                                   bids=(getattr(self, "bids", None) or {}).get(cid, []))
                built.pop("input_hash", None)
                # FIN-001 по текущему набору похожих закупок; без протокола (нет снижения цены) риск не возникает
                self._benchmark(built)
                # перепроверка правил: по полям паспорта — кодом, найденное моделью — из текущего результата
                checks = {**stored_checks, **rx.data_checks(inp["values"], built.get("passport"))}
                if checks and settings.RULE_EXCLUSION_CHECK_ENABLED:
                    rx.apply_checks(built["risks"], checks, settings)
                base = (inp, copy.deepcopy(built))
            else:
                # день решения или затухания без событий ЕИС: данные те же, что на последнее событие, — сборка не
                # повторяется, меняются только решения и момент затухания
                inp, built = base[0], copy.deepcopy(base[1])
            end_of_day = _dt.combine(d, _time(23, 59, 59), tzinfo=_tz.utc)
            decided = risk_decisions.entry_on((getattr(self, "decisions", None) or {}).get(cid), events, d.isoformat())
            self._dynamics(built, {"card": inp["card"], "files": inp["files"], "values": inp["values"]}, prev,
                           now=end_of_day, decided=decided, use_decided=True)
            ai_like = {**built, "analyzed_at": d.isoformat(),
                       "pipeline": {"status": "completed", "schema_version": cp.SCHEMA_VERSION,
                                    "catalog_version": risk_catalog.CATALOG_VERSION}}
            snap = snapshots.contract_snapshot(ai_like)
            if snap is not None:
                snap.update(as_of=d.isoformat(), source="history", reason=reasons[d],
                            # решения по датам журнала смен (06.12.2026); без записей — текущие
                            approximations=[("analyst_decisions_by_date" if events else a)
                                            if a == "analyst_decisions_current" else a
                                            for a in inp["approximations"]]
                                           + (["supplier_counts_current"] if counts else []),
                            removed_sections=inp["removed"], files=len(inp["files"]), xml=len(inp["xmls"]))
                series.append(snap)
            prev = built
        written = 0
        if save and self.repo is not None and hasattr(self.repo, "replace_history_snapshots"):
            written = await self.repo.replace_history_snapshots(self.env, "contract", cid, series,
                                                                float(settings.RM_SNAPSHOT_MIN_SCORE_DELTA))
        pushed = None
        if save:
            from risk_monitoring import history_push

            # без until — вся загруженная история закупки; с until — по эту дату (точки после неё не трогаются)
            pushed = await history_push.push(getattr(self, "risk_api", None), self.env, "contract", cid,
                                             snapshots.thin(series, float(settings.RM_SNAPSHOT_MIN_SCORE_DELTA)),
                                             since=history_push.FIRST_DAY if until else None,
                                             through=until.isoformat() if until else None)
        brief = lambda s: {"as_of": s["as_of"], "score": s["score"], "zone": s["zone"]}  # noqa: E731
        res = {"card_id": cid, "status": "done", "dates": len(dates), "written": written, "pushed": pushed,
               "first": brief(series[0]) if series else None, "last": brief(series[-1]) if series else None}
        if include_series:
            res["series"] = [{k: s.get(k) for k in ("as_of", "reason", "score", "zone", "stage", "risk_codes",
                                                    "risk_weights",
                                                    "files", "xml",
                                                    "removed_sections", "approximations")} for s in series]
        progress.note(f"история: дат {len(dates)}, срезов записано {written}")
        return res

    async def _load_bids(self, ids: Sequence[int]) -> None:
        """Заявки итоговых протоколов и уклонившиеся по закупкам (``rm_bids``, признаки сговора, 10.12.2026).

        Внутренняя таблица; нет таблицы или хранилища — пусто, признаки не считаются."""
        self.bids = {}
        if self.repo is not None and hasattr(self.repo, "bids_for_cards"):
            try:
                self.bids = await self.repo.bids_for_cards(self.env, ids)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"Заявки не прочитаны: {type(e).__name__}: {e}")

    async def _load_checks(self) -> None:
        """Внеплановые проверки контрольных органов за ``CHECK_LOOKBACK_DAYS`` (``checks_recent.sql``) и проверки
        текущего прогона (``extra_checks`` — ещё не записанные во внешнюю БД). Один запрос на запуск анализатора;
        сбой не мешает анализу."""
        from datetime import date, timedelta

        from risk_monitoring import control_checks

        if getattr(self, "checks", None) is not None and getattr(self, "_checks_loaded", False):
            return
        since = (date.today() - timedelta(days=settings.CHECK_LOOKBACK_DAYS)).isoformat()
        rows = await self._safe_query("checks_recent.sql", [since])
        self.checks = control_checks.normalize(list(rows) + list(getattr(self, "extra_checks", None) or []))
        self._checks_loaded = True
        if self.checks:
            progress.note(f"внеплановых проверок за {settings.CHECK_LOOKBACK_DAYS} дн.: {len(self.checks)}")

    async def _load_peers(self) -> None:
        """Похожие закупки системы для сравнения (один запрос на запуск анализатора, ``benchmark_peers.sql``).

        Сбой запроса не мешает анализу — сравнение просто не выполняется.
        """
        from datetime import date, timedelta

        self.peers: List[Dict[str, Any]] = []
        if not settings.BENCHMARK_ENABLED:
            return
        since = (date.today() - timedelta(days=settings.BENCHMARK_LOOKBACK_DAYS)).isoformat()
        async with progress.step("похожие закупки для сравнения") as st:
            self.peers = await self._safe_query("benchmark_peers.sql", [since])
            st["detail"] = f"закупок {len(self.peers)}"

    def _benchmark(self, built: Dict[str, Any]) -> None:
        """Сравнение закупки с похожими (``ai_analysis.benchmark``) и риск «аномальная цена» (FIN-001) при
        аномально малом снижении цены. Балл пересчитывается позже (``_dynamics``)."""
        from risk_monitoring import purchase_profiles as pp

        peers = getattr(self, "peers", None) or []
        b = pp.benchmark(built["passport"], peers, settings) if peers else None
        built["benchmark"] = b
        extra = pp.benchmark_risks(b, built["passport"], settings)
        if extra:
            built["risks"] = passport.merge_risks(built["risks"], extra, fz=built["passport"].get("fz"))
            progress.note(extra[0]["description"])

    async def _rule_checks(self, built: Dict[str, Any], item: Dict[str, Any],
                           texts: Optional[Dict[int, str]]) -> Dict[str, Dict[str, Any]]:
        """Перепроверка сработавших показателей внешней системы по документам закупки (``rule_exclusions``).

        Найденное исключение понижает уровень и уверенность риска (риск не снимается); балл и зона пересчитываются.
        Сбой модели не мешает анализу закупки.

        Returns:
            Dict[str, Dict[str, Any]]: ``показатель → rule_check`` (пусто — не проверялось).
        """
        from risk_monitoring import rule_exclusions as rx

        if not settings.RULE_EXCLUSION_CHECK_ENABLED:
            return {}
        # Исключения по полям паспорта (например, FIN-005 при ЕП) — без модели; такие показатели модели не отправляются
        by_data = rx.data_checks(item.get("values"), built.get("passport"))
        if by_data:
            rx.apply_checks(built["risks"], by_data, settings)
            built["rule_checks"] = dict(by_data)
        values = {k: v for k, v in (item.get("values") or {}).items() if k not in by_data}
        if self.llm is None or not rx.fired_with_exclusions(values, suspect=settings.RULE_SUSPECT_INDICATORS):
            return by_data
        try:
            async with progress.step("перепроверка сработавших правил по документам (исключения)") as st:
                if texts is None:
                    texts = await self._texts(item["files"])
                names = {int(f["id"]): f.get("file_name") for f in item["files"] if f.get("id") is not None}
                titles = {k: risk_catalog.title(c) for k, c in cp.INDICATOR_TO_CODE.items()}
                checks = await rx.check_rules(self.llm, values, texts, names, settings, titles)
                lowered = rx.apply_checks(built["risks"], checks, settings)
                st["detail"] = f"показателей {len(checks)}, исключений {lowered}"
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Перепроверка правил не выполнена: {type(e).__name__}: {e}")
            return by_data
        checks = {**checks, **by_data}
        if checks:
            built["rule_checks"] = checks
        return checks

    def _dynamics(self, built: Dict[str, Any], item: Dict[str, Any], prev_ai: Dict[str, Any],
                  now: Optional[Any] = None, decided: Optional[Dict[str, Any]] = None,
                  use_decided: bool = False, origin: Optional[Dict[str, Any]] = None) -> None:
        """Динамика риска (концепция 10.10, 10.14, 10.15, 11.7): затухание, пересчёт балла, события риска,
        индекс доверия и приоритет проверки — в ``built``.

        Args:
            built: Результат ``build_contract_analysis`` (меняется на месте).
            item: Входные данные закупки (``files``, ``values``).
            prev_ai: Прошлый ``ai_analysis`` закупки из нашего хранилища (пусто — первая оценка).
            now: Момент расчёта затухания (анализ на дату — конец дня даты; ``None`` — сейчас).
            decided: Решения аналитиков на дату (история оценки, :func:`risk_decisions.entry_on`).
            use_decided: Брать ``decided`` вместо текущих решений закупки.
            origin: Дата появления рисков по ряду «история на даты» (:func:`history_origins`); только для текущей
                оценки — сама история считает затухание от своих дат.
        """
        from risk_monitoring import risk_decisions
        from risk_monitoring import risk_dynamics as rd

        prev = prev_ai.get("risks") or []
        cid = int((item.get("card") or {}).get("id") or 0)
        entry = decided if use_decided else (getattr(self, "decisions", None) or {}).get(cid)
        # решения аналитика по всем строкам кода: снятые риски — в rejected_risks, подтверждённые весят больше
        risk_decisions.apply(built, entry, prev_ai.get("rejected_risks") or ())
        confirmed = set(built.get("confirmed_codes") or [])
        for r in built["risks"]:
            if r.get("rule_id") in confirmed:
                r["analyst_confirmed"] = True
        rd.apply_decay(built["risks"], prev, settings.RISK_HALF_LIFE_DAYS, now, origin)
        if settings.COMPOSITE_RISKS_ENABLED:
            from risk_monitoring import composite_risks as cr

            built["composite_risks"] = [c for c in cr.detect(built["risks"], built.get("rejected_codes") or (),
                                                             prev=prev_ai.get("composite_risks") or ())
                                        if not risk_decisions.excluded(c, entry)]
            if built["composite_risks"]:
                progress.note("составные риски: " + ", ".join(c["title"] for c in built["composite_risks"]))
        rescore(built, settings)
        built["risk_changes"] = rd.risk_changes(
            list(prev) + list(prev_ai.get("composite_risks") or []),
            list(built["risks"]) + list(built.get("composite_risks") or []),
            prev_ai.get("confirmed_codes") or (), confirmed,
            prev_ai.get("rejected_codes") or (), built.get("rejected_codes") or (), settings.RISK_CHANGE_THRESHOLD)
        built["confidence"] = rd.confidence_index(built["passport"], built["package"], built["risks"], item["files"],
                                                  bool(item.get("values")))
        built["priority"] = rd.priority(built["profile"].get("score"), built["profile"].get("delta"),
                                        built["passport"].get("nmck"), built["risk_changes"],
                                        built["confidence"]["score"], settings.PRIORITY_WEIGHTS)
        if built["risk_changes"]:
            progress.note("события риска: " + ", ".join(f"{c['title'].lower()} {c['rule_id']}"
                                                         for c in built["risk_changes"][:6]))

    async def _resume(self, built: Dict[str, Any]) -> Tuple[str, bool]:
        """Резюме закупки: модель (короткий запрос) или шаблон при её недоступности."""
        fallback = cp.default_resume(built["passport"], built["profile"], built["risks"], built["events"])
        if self.llm is None:
            return fallback, False
        p = built["passport"]
        payload = {
            "passport": {k: p.get(k) for k in ("purchase_number", "contract_number", "law", "stage", "method", "subject",
                                               "nmck", "contract_price", "price_reduction_pct", "applications",
                                               "customer", "supplier", "modification", "termination")},
            "profile": {k: built["profile"].get(k) for k in ("score", "zone", "delta", "components")},
            "risks": [{"title": r.get("title"), "description": (r.get("description") or "")[:300],
                       "level": r.get("level"), "sources": r.get("sources"),
                       **({"possible_exclusion": r["rule_check"].get("exclusion")}
                          if (r.get("rule_check") or {}).get("status") == "excluded" else {})}
                      for r in built["risks"][:10]],
            "composite_risks": [{"title": c["title"], "description": c.get("description"),
                                 "components": [x.get("title") for x in c.get("components") or []]}
                                for c in built.get("composite_risks") or []],
            "execution": {k: (built.get("execution") or {}).get(k)
                          for k in ("status", "delay_days", "executed_share", "paid_share", "notes")}
            if built.get("execution") else None,
            "benchmark": built.get("benchmark"),
            "events": [{k: e.get(k) for k in ("title", "importance", "event_at")} for e in built["events"][:8]],
            "completeness": built["package"]["completeness"], "consistency": built["package"]["consistency"][:3],
            "registry": built["registry"],
        }
        import json

        try:
            text = await self.llm.ask_text(RESUME_SYSTEM, json.dumps(payload, ensure_ascii=False, default=str),
                                           max_tokens=1500, temperature=0.2)
            self.stats["llm_resume"] += 1
            return (text, True) if text else (fallback, False)
        except Exception as e:  # noqa: BLE001 — резюме не обязательно
            logger.warning(f"Резюме закупки {p.get('card_id')} шаблоном: {type(e).__name__}: {e}")
            return fallback, False

    async def _save_internal(self, cid: int, ai: Dict[str, Any], pushed: bool, error: Optional[str]) -> None:
        """Сохраняет результат у нас (``ai_rm_results``, ``kind = contract``)."""
        if self.repo is None or not hasattr(self.repo, "save_rm_result"):
            return
        try:
            await self.repo.save_rm_result(self.env, "contract", cid, ai, pushed, error)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Результат закупки {cid} не сохранён во внутренней БД: {type(e).__name__}: {e}")
