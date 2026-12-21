"""Аналитика организаций как заказчика и поставщика (этапы S3b–S3c) по id ``risk_monitoring_organisations``.

Организация бывает в обеих ролях, поэтому ``ai_analysis`` делится на секции ``customer`` и ``supplier``
(``org_profile``). Данные — закупки за ``settings.ORG_PERIOD_MONTHS`` месяцев (``dataset`` и уже рассчитанный
профиль закупок ``contracts.ai_analysis.profile``), реестр 19.28. Модель пишет только короткое резюме секции.

Куда пишется результат: каноническая строка группы (``xml_events.canonical_org``). Раньше внешняя система не
принимала ``ai_analysis`` организаций; по ТЗ 09.10.2026 колонка ``risk_monitoring_organisations.ai_analysis`` есть,
запись включена (``settings.ORG_PUSH_ENABLED``). Результат всегда сохраняется и у нас (``ai_rm_results``,
``kind = organisation``) и возвращается в задаче.
"""
import asyncio
import json
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Tuple

from configs.config import Config
from configs.logger import get_logger
from configs import settings
from risk_monitoring import control_checks, org_profile, passport, progress, rm_sql, text_format
from risk_monitoring.contract_analyzer import _none
from risk_monitoring.xml_events import canonical_org

logger = get_logger(__name__)

EXTERNAL_TABLE = "risk_monitoring_organisations"
PROMPT_VERSION = "org-resume-7"
ROLES = ("customer", "supplier")

RESUME_SYSTEM = (
    "Ты — аналитик риск-мониторинга госзакупок. Тебе дан список фактов об организации в роли {role} за период. "
    "Перескажи их резюме: до 6 предложений, по-русски, без вступлений — объём закупок, признаки риска "
    "(если есть), что проверить. Используй только эти факты: не добавляй цифр, сравнений и выводов, которых в них "
    "нет, не пересчитывай доли. Если признаков риска нет или данных мало — так и напиши, не ищи риски сам. "
    "Оценки «высокая», «значительная», «низкая» — только если они есть в факте (там, где факт сравнивает с порогом, "
    "повторяй его вывод); иначе называй число без оценки. "
    "Не используй коды рисков и правил (вида DOC-002, FIN-004, BEH-005, pz_p1) — называй риски словами, понятными заказчику. " + text_format.instruction())
ROLE_NAMES = {"customer": "заказчика", "supplier": "поставщика"}


def _key_customer(r: Dict[str, Any]) -> Tuple[str, str]:
    """Ключ заказчика: ИНН и КПП."""
    return (str(r.get("inn") or "").strip(), str(r.get("kpp") or "").strip())


def earliest_since(until: str, months: int = 60) -> str:
    """Самое раннее начало периода профиля организации при конце ``until`` (07.12.2026).

    Период — не длиннее ``months`` календарных месяцев вместе с днём конца: при конце 30.06.2026 начало не раньше
    01.07.2021 (так же даты проверяет карточка организации на дашбордах). Если такого дня в месяце нет (конец
    31.03 → 31.02), берётся последний день месяца.

    Args:
        until: Конец периода ``ГГГГ-ММ-ДД``.
        months: Длина периода, месяцев.

    Returns:
        str: Дата ``ГГГГ-ММ-ДД``.
    """
    import calendar
    from datetime import date as _date, timedelta as _td

    u = _date.fromisoformat(until)
    # тот же день на months месяцев раньше, затем следующий день: [since, until] — ровно months месяцев
    y, m = divmod(u.year * 12 + (u.month - 1) - months, 12)
    m += 1
    d = min(u.day, calendar.monthrange(y, m)[1])
    return (_date(y, m, d) + _td(days=1)).isoformat()


def split_foreign(rows: List[Dict[str, Any]], inn: Optional[str]) -> tuple:
    """Закупки организации и «чужие»: ИНН заказчика в данных закупки (``owner.zak_inn``) известен и не совпадает с
    ИНН организации, к которой внешняя система привязала карточку (21.12.2026, реестр замечаний — неверная
    привязка закупки к организации). Без ИНН в данных закупка остаётся своей.

    Returns:
        tuple: ``(свои, чужие)``.
    """
    own_inn = str(inn or "").strip()
    if not own_inn:
        return list(rows), []
    mine, foreign = [], []
    for r in rows:
        ci = str(r.get("customer_inn") or "").strip()
        (foreign if ci and ci != own_inn else mine).append(r)
    return mine, foreign


def in_window(rows: List[Dict[str, Any]], since: str) -> List[Dict[str, Any]]:
    """Закупки, опубликованные не раньше ``since``. Строка без ``date_public`` остаётся: SQL уже отобрал её по
    периоду (``customer_contracts.sql`` / ``supplier_contracts.sql``)."""
    return [r for r in rows if not r.get("date_public") or str(r["date_public"])[:10] >= since]


# поля риска в профиле за дополнительный период (без доказательств и находок — они в основном профиле)
COMPACT_RISK_KEYS = ("rule_id", "title", "category", "level", "confidence", "description", "law", "source",
                     "score_contribution", "behaviour_contribution")


def compact_section(sec: Dict[str, Any]) -> Dict[str, Any]:
    """Секция профиля за дополнительный период: без доказательств и находок рисков и без ссылок резюме."""
    out = {k: v for k, v in sec.items() if k not in ("risks", "top_factors", "resume_entities")}
    out["risks"] = [{k: r.get(k) for k in COMPACT_RISK_KEYS if k in r} for r in sec.get("risks") or []]
    return out


class OrgAnalyzer:
    """Аналитика организаций.

    Args:
        http_manager: ``HTTPClientManager``.
        environment: Окружение внешней системы.
        repo: ``AIRepo`` (хранилище результатов и прошлых баллов).
        push_results: Записывать во внешнюю БД (только при ``settings.ORG_PUSH_ENABLED``).
        use_llm: Резюме пишет модель.
        roles: Какие секции считать (``customer``, ``supplier``).
        period_months: Период, месяцев (по умолчанию ``settings.ORG_PERIOD_MONTHS``).
    """

    def __init__(self, http_manager: Any, environment: str, repo: Any = None, push_results: bool = True,
                 use_llm: bool = True, roles: Tuple[str, ...] = ROLES, period_months: Optional[int] = None):
        """Создаёт доступ к внешней БД, клиент записи и модель для резюме."""
        from configs.data_fetcher import DataFetcher
        from risk_monitoring.risk_monitoring_api import RiskMonitoringAPI

        cfg = Config()
        db = cfg.get_database_config(environment)
        self.env = (environment or cfg.APP_ENV).lower()
        self.repo = repo
        self.push_results = push_results and settings.ORG_PUSH_ENABLED
        self.roles = tuple(r for r in roles if r in ROLES) or ROLES
        self.period_months = int(period_months or settings.ORG_PERIOD_MONTHS)
        self.data_fetcher = DataFetcher(db.url, db.headers, http_manager)
        self.risk_api = RiskMonitoringAPI(http_manager, environment)
        self.llm, self.model = None, None
        if use_llm and settings.PACKAGE_LLM_RESUME:
            from configs.llm_client import get_llm
            from risk_monitoring.llm_json import LLMJson, reasoning_llm

            client, self.model = reasoning_llm(*get_llm())
            self.llm = LLMJson(client, self.model, concurrency=2)
        self.stats: Dict[str, Any] = {"llm_resume": 0}

    async def _query(self, name: str, head: List[Any] = (), **lists: List[Any]) -> List[Dict[str, Any]]:
        """Выполняет ``queries/rm/<name>``."""
        # длинные списки id — частями (08.12.2026: 422 «sql не длиннее 65 535 символов» на 33 080 файлах)
        return await rm_sql.fetch_rows(self.data_fetcher, name, head=head, conv=_none, **lists)

    def _arbitration(self, sec: Dict[str, Any], inn: str, role: str, contracts: List[Dict[str, Any]]) -> None:
        """Блок ``arbitration`` секции (арбитражные дела КАД, 17.12.2026): ИНН проверялся в КАД или дела нашлись
        проверками его контрагентов (``coverage = partial``).

        Признаки блока на калибровке и в балл не входят (``in_score = false``).
        """
        check = (getattr(self, "arbitraj_checks", None) or {}).get(inn)
        cases = (getattr(self, "arbitraj", None) or {}).get(inn, [])
        if not check and not cases:
            return
        from risk_monitoring import arbitraj

        block = arbitraj.section(inn, role, cases, check, contracts, settings)
        if block:
            sec["arbitration"] = block

    async def _safe_query(self, name: str, head: List[Any] = (), **lists: List[Any]) -> List[Dict[str, Any]]:
        """Запрос, сбой которого не останавливает анализ."""
        try:
            return await self._query(name, head, **lists)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Запрос {name} не выполнен: {type(e).__name__}: {e}")
            return []

    def since(self, today: Optional[date] = None) -> str:
        """Начало периода аналитики (``ГГГГ-ММ-ДД``)."""
        return ((today or date.today()) - timedelta(days=round(30.44 * self.period_months))).isoformat()

    # ------------------------------------------------------------------ вход
    async def _resolve(self, ids: List[int]) -> Tuple[Dict[int, Dict[str, Any]], Dict[int, Dict[str, Any]], Dict[int, int]]:
        """Строки организаций и их группы (строки по годам, дубли) → каноническая организация.

        Returns:
            Tuple: ``rows`` (id → строка), ``targets`` (канонический id → строка, ``customer_rows``,
            ``supplier_rows``, ``inn``), ``result_for`` (запрошенный id → канонический).
        """
        async with progress.step("чтение организаций и их строк по годам"):
            rows = {int(r["id"]): r for r in await self._query("org_rows.sql", ids=ids)}
        inns = sorted({str(r.get("inn")).strip() for r in rows.values() if r.get("inn")})
        group = await self._query("org_group.sql", inns=inns) if inns else []
        year = date.today().year
        targets: Dict[int, Dict[str, Any]] = {}
        result_for: Dict[int, int] = {}
        for oid, r in rows.items():
            inn = str(r.get("inn") or "").strip()
            if not inn:
                continue
            cust_rows = [g for g in group if _key_customer(g) == _key_customer(r)]
            sup_rows = [g for g in group if str(g.get("inn") or "").strip() == inn]
            canon = canonical_org(cust_rows or [r], year) or r
            targets.setdefault(int(canon["id"]), {"row": canon, "customer_rows": cust_rows or [r], "inn": inn,
                                                  "supplier_rows": sup_rows or [r]})
            result_for[oid] = int(canon["id"])
        return rows, targets, result_for

    async def contract_ids(self, org_ids: List[int]) -> List[int]:
        """id карточек закупок организаций за период аналитики — те же, что войдут в аналитику (по ``roles``):
        как заказчика (``customer_contracts.sql``, все строки группы) и как поставщика (``supplier_contracts.sql``,
        по ИНН). Для ``analyze_contracts`` (25.11.2026): сначала анализируются закупки, потом организация.

        Returns:
            List[int]: id ``risk_monitoring_contracts`` по дате публикации (старые первыми), без повторов.
        """
        ids = list(dict.fromkeys(int(i) for i in org_ids))
        _, targets, _ = await self._resolve(ids)
        since = self.since()
        cards: List[Dict[str, Any]] = []
        cust_ids = sorted({int(g["id"]) for t in targets.values() for g in t["customer_rows"]})
        if "customer" in self.roles and cust_ids:
            cards += await self._query("customer_contracts.sql", head=[since], ids=cust_ids)
        sup_inns = sorted({t["inn"] for t in targets.values()})
        if "supplier" in self.roles and sup_inns:
            cards += await self._query("supplier_contracts.sql", head=[since], inns=sup_inns)
        cards.sort(key=lambda c: (str(c.get("date_public") or ""), int(c["id"])))
        return list(dict.fromkeys(int(c["id"]) for c in cards if c.get("id") is not None))

    async def analyze_ids(self, org_ids: List[int], since: Optional[str] = None,
                          until: Optional[str] = None) -> List[Dict[str, Any]]:
        """Аналитика организаций по id.

        Args:
            org_ids: id ``risk_monitoring_organisations`` (любая строка группы — по году или дубль).
            since: Начало периода ``ГГГГ-ММ-ДД`` вместо «сегодня минус ``period_months``» (профиль за произвольный
                период, ``GET /organisations/{id}/profile``, 07.12.2026).
            until: Конец периода (включительно): закупки, опубликованные позже, и более поздние жалобы не входят.

        Returns:
            List[Dict[str, Any]]: ``organisation_id``, ``canonical_id``, ``status``, баллы секций, ``ai_analysis``.
        """
        ids = list(dict.fromkeys(int(i) for i in org_ids))
        progress.subject(f"Организации ({len(ids)})")
        rows, targets, result_for = await self._resolve(ids)
        custom = bool(since or until)
        since = since or self.since(date.fromisoformat(until) if until else None)
        self.until = until
        # дополнительные периоды карточки (с начала года, ORG_EXTRA_PERIODS, 07.12.2026): закупки читаются один раз —
        # за самый длинный период, основной профиль считается по своему окну
        periods = [] if custom else self.extra_periods()
        fetch_since = min([since] + [p["since"] for p in periods])
        async with progress.step(f"чтение закупок заказчиков и контрактов поставщиков с {fetch_since}") as st:
            cust_ids = sorted({int(g["id"]) for t in targets.values() for g in t["customer_rows"]})
            customer_contracts = await self._query("customer_contracts.sql", head=[fetch_since], ids=cust_ids) \
                if "customer" in self.roles and cust_ids else []
            sup_inns = sorted({t["inn"] for t in targets.values()})
            supplier_contracts = await self._query("supplier_contracts.sql", head=[fetch_since], inns=sup_inns) \
                if "supplier" in self.roles and sup_inns else []
            black_inns = sorted({str(c.get("supplier_inn")).strip() for c in customer_contracts if c.get("supplier_inn")} | set(sup_inns))
            black = await self._safe_query("black_list.sql", inns=black_inns) if black_inns else []
            rnp = await self._safe_query("rnp_entries.sql", inns=sorted(sup_inns)) if sup_inns and "supplier" in self.roles else []
            # жалобы: заявитель раскрывается только в жалобе — по ИНН заказчиков и поставщиков
            org_inns = sorted({t["inn"] for t in targets.values()})
            nums = sorted({str(c["number"]) for c in customer_contracts if c.get("number")})
            rows_c = await self._safe_query("complaints_by_inn.sql", head=[fetch_since], inns=org_inns, inns2=org_inns,
                                            nums=nums) if org_inns else []
            # отзыв, решение и приостановка той же жалобы — без ИНН заявителя, по номеру жалобы
            numbers = sorted({str(r["complaint_number"]) for r in rows_c if r.get("complaint_number")})
            more = await self._safe_query("complaints_by_number.sql", nums=numbers) if numbers else []
            self.complaint_rows = rows_c + more
            check_since = (date.today() - timedelta(days=settings.CHECK_LOOKBACK_DAYS)).isoformat()
            self.checks = control_checks.normalize(await self._safe_query("checks_recent.sql", [check_since])) \
                if "customer" in self.roles else []
            # выписки ЕГРЮЛ (rm_egrul): связи победителей, пар уклонения, заказчика и поставщика (10.12.2026)
            self.egrul = {}
            if self.repo is not None and hasattr(self.repo, "egrul_profiles") \
                    and self.env in tuple(getattr(settings, "EGRUL_ENVS", ())):
                try:
                    self.egrul = await self.repo.egrul_profiles(self.env)
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"Выписки ЕГРЮЛ не прочитаны: {type(e).__name__}: {e}")
            # арбитражные дела (модуль КАД портала, 17.12.2026): блок arbitration; нет таблиц / ошибка — без блока
            self.arbitraj, self.arbitraj_checks = {}, {}
            if getattr(settings, "ARBITRAJ_ENABLED", False):
                from risk_monitoring import arbitraj

                try:
                    # своя переменная: since выше — начало окна профиля
                    arb_since = (date.today() - timedelta(days=365 * int(settings.ARBITRAJ_YEARS))).isoformat()
                    self.arbitraj_checks = arbitraj.checks_by_inn(await self._query("arbitraj_checks.sql"))
                    if self.arbitraj_checks:
                        self.arbitraj = arbitraj.by_inn(arbitraj.normalize(
                            await self._query("arbitraj_cases.sql", [arb_since]),
                            await self._query("arbitraj_acts.sql")))
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"Арбитражные дела не прочитаны: {type(e).__name__}: {e}")
                    self.arbitraj, self.arbitraj_checks = {}, {}
            if until:
                customer_contracts = [c for c in customer_contracts if str(c.get("date_public") or "")[:10] <= until]
                supplier_contracts = [c for c in supplier_contracts if str(c.get("date_public") or "")[:10] <= until]
            # профиль за произвольный период не сравнивается с сохранённым за 12 месяцев: изменения балла нет
            stored = {} if custom else await self._internal(list(targets))
            st["detail"] = f"как заказчик {len(customer_contracts)}, как поставщик {len(supplier_contracts)}, реестр {len(black)}"

        done: Dict[int, Dict[str, Any]] = {}
        sem = asyncio.Semaphore(3)

        async def one(cid: int, t: Dict[str, Any]) -> None:
            """Одна организация с обработкой ошибок."""
            async with sem:
                try:
                    done[cid] = await self._analyze(cid, t, in_window(customer_contracts, since),
                                                    in_window(supplier_contracts, since), black, rnp,
                                                    stored.get(cid), since,
                                                    extra=(periods, customer_contracts, supplier_contracts))
                except Exception as e:  # noqa: BLE001
                    logger.error(f"Ошибка аналитики организации {cid}: {e}", exc_info=True)
                    done[cid] = {"status": "error", "error": f"{type(e).__name__}: {e}", "pushed": False}

        await asyncio.gather(*(one(cid, t) for cid, t in targets.items()))
        out = []
        for oid in ids:
            if oid not in rows:
                out.append({"organisation_id": oid, "status": "not_found"})
            elif oid not in result_for:
                out.append({"organisation_id": oid, "status": "skipped", "reason": "no_inn"})
            else:
                cid = result_for[oid]
                out.append({"organisation_id": oid, "canonical_id": cid, **done[cid],
                            **({"duplicate_of": cid} if oid != cid and cid in ids else {})})
        return out

    async def _analyze(self, cid: int, t: Dict[str, Any], customer_contracts: List[Dict[str, Any]],
                       supplier_contracts: List[Dict[str, Any]], black: List[Dict[str, Any]], rnp: List[Dict[str, Any]],
                       stored: Optional[Dict[str, Any]], since: str,
                       extra: Optional[Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]] = None
                       ) -> Dict[str, Any]:
        """Секции одной организации, резюме, сохранение и запись.

        ``extra`` — дополнительные периоды (:meth:`extra_periods`) и закупки за самый длинный из них: секции за эти
        периоды кладутся в ``ai_analysis.periods`` (:meth:`_periods`)."""
        prev = (stored or {}).get("ai_analysis") or {}
        name = t["row"].get("short_name") or t["row"].get("name")
        progress.subject(f"Организация {cid} «{name or ''}»")
        ai: Dict[str, Any] = {"organisation": {"canonical_id": cid, "inn": t["inn"], "kpp": t["row"].get("kpp"),
                                               "name": name, "rows": sorted(int(g["id"]) for g in t["customer_rows"])},
                              "period": {"since": since, "months": self.period_months}}
        until = getattr(self, "until", None)
        if until:
            ai["period"]["until"] = until
        summary: Dict[str, Any] = {}
        from risk_monitoring import resume_entities

        # организация и её крупнейшие контрагенты — для ссылок в тексте модели (дашборды, 12.11.2026)
        own = {"name": t["row"].get("name") or name, "short_name": t["row"].get("short_name"), "inn": t["inn"],
               "kpp": t["row"].get("kpp"), "organisation_id": cid}
        if "customer" in self.roles:
            ids = {int(g["id"]) for g in t["customer_rows"]}
            mine = [c for c in customer_contracts if c.get("organisation_id") is not None and int(c["organisation_id"]) in ids]
            # закупки, привязанные к организации, но с другим заказчиком в данных ЕИС (21.12.2026, реестр замечаний:
            # 16 подтверждённых случаев «ИНН заказчика в извещении ≠ ИНН организации карточки»): в профиль
            # заказчика не берутся, номера — в foreign_purchases для сверки
            mine, foreign = split_foreign(mine, t["inn"])
            if foreign:
                progress.note(f"чужих закупок (заказчик по ЕИС — другой ИНН): {len(foreign)}")
            if mine:
                sec = org_profile.customer_section(mine, black, settings, org_profile.previous_customer_score(prev),
                                                   complaint_items=self._until(org_profile.complaints(
                                                       getattr(self, "complaint_rows", []), t["inn"], "customer",
                                                       [c.get("number") for c in mine])),
                                                   check_metrics=control_checks.customer_metrics(
                                                       getattr(self, "checks", []), t["inn"],
                                                       [c.get("number") for c in mine]),
                                                   egrul_profiles=getattr(self, "egrul", None), inn=t["inn"])
                if foreign:
                    sec["foreign_purchases"] = [{"card_id": c.get("id"), "number": c.get("number"),
                                                 "customer_inn": c.get("customer_inn")} for c in foreign[:50]]
                    sec["foreign_purchases_total"] = len(foreign)
                self._arbitration(sec, t["inn"], "customer", mine)
                progress.note(f"заказчик: закупок {len(mine)}, рисков {len(sec['risks'])}, балл {sec['score']}")
                async with progress.step("резюме заказчика"):
                    sec["resume"] = await self._resume("customer", name, sec)
                sec["resume_entities"] = resume_entities.finalize(
                    resume_entities.for_organisation("customer", own, sec), sec.get("resume"))
                ai["customer"] = sec
                summary["customer_score"] = sec["score"]
        if "supplier" in self.roles:
            mine = [c for c in supplier_contracts if str(c.get("supplier_inn") or "").strip() == t["inn"]]
            sup_black = [b for b in black if str(b.get("inn") or "").strip() == t["inn"]]
            sup_rnp = [e for e in rnp if str(e.get("inn") or "").strip() == t["inn"]]
            filed = self._until(org_profile.complaints(getattr(self, "complaint_rows", []), t["inn"], "supplier"))
            if mine or sup_black or sup_rnp or filed:
                sec = org_profile.supplier_section(mine, sup_black, t["inn"], settings,
                                                   (prev.get("supplier") or {}).get("score"), rnp=sup_rnp,
                                                   complaint_items=filed,
                                                   egrul_profiles=getattr(self, "egrul", None))
                self._arbitration(sec, t["inn"], "supplier", mine)
                progress.note(f"поставщик: контрактов {len(mine)}, рисков {len(sec['risks'])}, балл {sec['score']}")
                async with progress.step("резюме поставщика"):
                    sec["resume"] = await self._resume("supplier", name, sec)
                sec["resume_entities"] = resume_entities.finalize(
                    resume_entities.for_organisation("supplier", own, sec), sec.get("resume"))
                ai["supplier"] = sec
                summary["supplier_score"] = sec["score"]
        if extra and extra[0] and (ai.get("customer") or ai.get("supplier")):
            async with progress.step("профиль за другие периоды"):
                ai["periods"] = self._periods(t, name, extra, black, rnp, prev)
        pipeline = passport.pipeline_block("S3", "completed", self.model if self.llm else None,
                                           {"org_resume": PROMPT_VERSION} if self.llm else {})
        pipeline["schema_version"] = org_profile.SCHEMA_VERSION
        ai["pipeline"] = pipeline
        ai["as_of"] = until or date.today().isoformat()   # дата состояния профиля (01.12.2026) — для истории Псвод на дашбордах
        result = {"status": "done" if (ai.get("customer") or ai.get("supplier")) else "no_data", "pushed": False,
                  **summary, "ai_analysis": ai}
        if self.push_results and result["status"] == "done":
            try:
                async with progress.step("запись результата во внешнюю БД"):
                    await self._push(cid, ai)
                result["pushed"] = True
            except Exception as e:  # noqa: BLE001
                logger.error(f"Не удалось записать ai_analysis организации {cid}: {e}")
                result["push_error"] = str(e)
        if self.repo is not None and hasattr(self.repo, "save_rm_result"):
            try:
                async with progress.step("сохранение результата во внутренней БД"):
                    await self.repo.save_rm_result(self.env, "organisation", cid, ai, result["pushed"], result.get("push_error"))
            except Exception as e:  # noqa: BLE001
                logger.warning(f"Результат организации {cid} не сохранён: {type(e).__name__}: {e}")
        return result

    # ------------------------------------------------------------------ аналитика на даты (этап 4, 30.11.2026)
    async def history(self, org_ids: List[int], since: Optional[str] = None, until: Optional[str] = None,
                      save: bool = True, include_series: bool = False, step: str = "day") -> List[Dict[str, Any]]:
        """Профиль организации на каждый день ``[since, until]`` (``step = month`` — на конец каждого месяца) —
        ряд срезов (:mod:`org_history`).

        На каждую дату — закупки, опубликованные в окне периода аналитики до неё, с баллом, зоной и рисками из ряда
        «история на даты» закупок и признаками контракта по стадии на эту дату. Без модели, без резюме. Результат
        организации во внешней БД и у нас не меняется: ряд пишется в ``rm_snapshots`` (``kind = organisation``,
        ``source = history``) и заменяет прежний ряд. Ряд закупок нужно посчитать раньше
        (``contracts/history``): закупка без среза на дату считается не оценённой.

        Args:
            org_ids: id организаций (любая строка группы).
            since: Первая дата ряда ``ГГГГ-ММ-ДД`` (по умолчанию — ``until`` минус период аналитики).
            until: Последняя дата ряда (по умолчанию — сегодня).
            save: Записать ряд.
            include_series: Вернуть ряд в ответе.
            step: ``day`` / ``month``. Ряд прореживается: записываются только точки, где Псвод или балл
                изменились не меньше чем на ``RM_SNAPSHOT_MIN_SCORE_DELTA`` или сменилась зона.

        Returns:
            List[Dict[str, Any]]: По организации: ``organisation_id``, ``canonical_id``, ``status``, ``dates``,
            ``written``, ``first`` и ``last`` (дата, Псвод, балл, зона), ``series`` по запросу.
        """
        from risk_monitoring import org_history as oh
        from risk_monitoring import snapshots

        ids = list(dict.fromkeys(int(i) for i in org_ids))
        until_d = date.fromisoformat(until) if until else date.today()
        since_d = date.fromisoformat(since) if since else oh.window_start(until_d, self.period_months)
        dates = oh.series_dates(since_d, until_d, step)
        first_window = oh.window_start(dates[0], self.period_months).isoformat()
        progress.subject(f"История организаций ({len(ids)})")
        rows, targets, result_for = await self._resolve(ids)
        async with progress.step(f"чтение закупок с {first_window}") as st:
            cust_ids = sorted({int(g["id"]) for t in targets.values() for g in t["customer_rows"]})
            customer_contracts = await self._query("customer_contracts.sql", head=[first_window], ids=cust_ids) \
                if "customer" in self.roles and cust_ids else []
            sup_inns = sorted({t["inn"] for t in targets.values()})
            supplier_contracts = await self._query("supplier_contracts.sql", head=[first_window], inns=sup_inns) \
                if "supplier" in self.roles and sup_inns else []
            black_inns = sorted({str(c.get("supplier_inn")).strip() for c in customer_contracts if c.get("supplier_inn")}
                                | set(sup_inns))
            black = await self._safe_query("black_list.sql", inns=black_inns) if black_inns else []
            rnp = await self._safe_query("rnp_entries.sql", inns=sup_inns) if sup_inns and "supplier" in self.roles else []
            nums = sorted({str(c["number"]) for c in customer_contracts if c.get("number")})
            rows_c = await self._safe_query("complaints_by_inn.sql", head=[first_window], inns=sup_inns, inns2=sup_inns,
                                            nums=nums) if sup_inns else []
            numbers = sorted({str(r["complaint_number"]) for r in rows_c if r.get("complaint_number")})
            complaint_rows = rows_c + (await self._safe_query("complaints_by_number.sql", nums=numbers) if numbers else [])
            check_since = (date.today() - timedelta(days=settings.CHECK_LOOKBACK_DAYS)).isoformat()
            checks = control_checks.normalize(await self._safe_query("checks_recent.sql", [check_since])) \
                if "customer" in self.roles else []
            st["detail"] = f"как заказчик {len(customer_contracts)}, как поставщик {len(supplier_contracts)}"
        card_ids = sorted({int(c["id"]) for c in customer_contracts + supplier_contracts if c.get("id") is not None})
        series: Dict[int, List[Dict[str, Any]]] = {cid: [] for cid in targets}
        for d in dates:
            snaps = await self.repo.snapshots_at(self.env, "contract", d.isoformat(), card_ids, source="history") \
                if self.repo is not None and card_ids else {}
            for cid, t in targets.items():
                snap = self._history_point(t, d, customer_contracts, supplier_contracts, black, rnp, complaint_rows,
                                           checks, snaps)
                if snap is not None:
                    series[cid].append(snap)
        out = []
        for oid in ids:
            if oid not in rows:
                out.append({"organisation_id": oid, "status": "not_found"})
                continue
            if oid not in result_for:
                out.append({"organisation_id": oid, "status": "skipped", "reason": "no_inn"})
                continue
            cid = result_for[oid]
            ser = series.get(cid) or []
            written = 0
            if save and ser and self.repo is not None and hasattr(self.repo, "replace_history_snapshots"):
                written = await self.repo.replace_history_snapshots(self.env, "organisation", cid, ser,
                                                                    float(settings.RM_SNAPSHOT_MIN_SCORE_DELTA))
            pushed = None
            if save and ser:
                from risk_monitoring import history_push, snapshots

                # окно ряда: заменяются только его дни, обе роли сразу (06.12.2026)
                pushed = await history_push.push(getattr(self, "risk_api", None), self.env, "organisation", cid,
                                                 snapshots.thin(ser, float(settings.RM_SNAPSHOT_MIN_SCORE_DELTA)),
                                                 since=ser[0]["as_of"], through=ser[-1]["as_of"])
            brief = lambda s: {"as_of": s["as_of"], "quality_index": (s.get("customer") or {}).get("quality_index"),  # noqa: E731
                               "score": s.get("score"), "zone": s.get("zone")}
            res = {"organisation_id": oid, "canonical_id": cid, "status": "done" if ser else "no_data",
                   "dates": len(dates), "written": written, "pushed": pushed,
                   "first": brief(ser[0]) if ser else None, "last": brief(ser[-1]) if ser else None}
            if include_series:
                res["series"] = [{**brief(s), "contracts": s.get("contracts"), "supplier": s.get("supplier"),
                                  "approximations": s.get("approximations")} for s in ser]
            out.append(res)
        return out

    def _history_point(self, t: Dict[str, Any], d: date, customer_contracts: List[Dict[str, Any]],
                       supplier_contracts: List[Dict[str, Any]], black: List[Dict[str, Any]],
                       rnp: List[Dict[str, Any]], complaint_rows: List[Dict[str, Any]],
                       checks: List[Dict[str, Any]], snaps: Dict[int, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """Срез одной организации на дату ``d`` (:meth:`history`)."""
        from risk_monitoring import org_history as oh
        from risk_monitoring import snapshots

        ai: Dict[str, Any] = {"analyzed_at": d.isoformat(), "pipeline": {"status": "completed",
                                                                          "schema_version": org_profile.SCHEMA_VERSION},
                              "period": {"since": oh.window_start(d, self.period_months).isoformat(),
                                         "months": self.period_months}}
        counts: Dict[str, Any] = {}
        if "customer" in self.roles:
            ids = {int(g["id"]) for g in t["customer_rows"]}
            mine = [c for c in customer_contracts if c.get("organisation_id") is not None and int(c["organisation_id"]) in ids]
            rows_d, cnt = oh.rows_on(mine, snaps, d, self.period_months)
            if rows_d:
                numbers = [c.get("number") for c in rows_d]
                ai["customer"] = org_profile.customer_section(
                    rows_d, black, settings, None,
                    complaint_items=oh.complaints_on(org_profile.complaints(complaint_rows, t["inn"], "customer",
                                                                           numbers), d),
                    check_metrics=control_checks.customer_metrics(
                        [c for c in checks if str(c.get("date") or "9999")[:10] <= d.isoformat()], t["inn"], numbers))
                counts["customer"] = cnt
        if "supplier" in self.roles:
            mine = [c for c in supplier_contracts if str(c.get("supplier_inn") or "").strip() == t["inn"]]
            rows_d, cnt = oh.rows_on(mine, snaps, d, self.period_months)
            rows_d = [r for r in rows_d if str(r.get("supplier_inn") or "").strip() == t["inn"]]  # до контракта — не его
            sup_black = [b for b in black if str(b.get("inn") or "").strip() == t["inn"]]
            sup_rnp = [e for e in rnp if str(e.get("inn") or "").strip() == t["inn"]
                       and str(e.get("published_at") or "9999")[:10] <= d.isoformat()]
            filed = oh.complaints_on(org_profile.complaints(complaint_rows, t["inn"], "supplier"), d)
            if rows_d or sup_rnp or filed:
                ai["supplier"] = org_profile.supplier_section(rows_d, sup_black, t["inn"], settings, None, today=d,
                                                              rnp=sup_rnp, complaint_items=filed)
                counts["supplier"] = {**cnt, "contracts": len(rows_d)}
        snap = snapshots.organisation_snapshot(ai)
        if snap is None:
            return None
        undated = sum(c.get("undated", 0) for c in counts.values())
        approx = ["penalties_and_changes_current", "checks_window_current"]
        if undated:
            approx.append(f"contracts_without_history:{undated}")
        snap.update(as_of=d.isoformat(), source="history", contracts=counts, approximations=approx)
        return snap

    async def _push(self, cid: int, ai: Dict[str, Any]) -> None:
        """Запись «прочитать → слить секции → записать»: секция другой роли, посчитанная раньше, не теряется."""
        from risk_monitoring import risk_monitoring_api

        risk_monitoring_api.ALLOWED_TABLES.add(EXTERNAL_TABLE)
        current = {}
        try:
            rec = await self.risk_api.get_record(EXTERNAL_TABLE, cid)
            current = rec.get("ai_analysis") or {}
            current = json.loads(current) if isinstance(current, str) else current
        except Exception as e:  # noqa: BLE001 — нет записи или поля: пишем как есть
            logger.info(f"ai_analysis организации {cid} не прочитан ({type(e).__name__}): пишем без слияния")
        await self.risk_api.patch_ai_analysis(EXTERNAL_TABLE, cid, {**(current or {}), **ai})

    async def _internal(self, ids: List[int]) -> Dict[int, Dict[str, Any]]:
        """Прошлые результаты организаций у нас."""
        if not ids or self.repo is None or not hasattr(self.repo, "get_rm_results"):
            return {}
        try:
            return await self.repo.get_rm_results(self.env, "organisation", ids)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Прошлые результаты организаций не получены: {type(e).__name__}: {e}")
            return {}

    def _until(self, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Жалобы с датой не позже конца периода (``until``; без него — все)."""
        until = getattr(self, "until", None)
        return [c for c in items if str(c.get("date") or "")[:10] <= until] if until else items

    def extra_periods(self, today: Optional[date] = None) -> List[Dict[str, Any]]:
        """Дополнительные периоды профиля для фильтра карточки организации (07.12.2026).

        ``ORG_EXTRA_PERIODS``: число месяцев (``"24"``, ``"36"``) или ``"ytd"`` — с 1 января текущего года.
        Период, совпадающий с основным (``period_months``), не повторяется.

        Returns:
            List[Dict[str, Any]]: ``key``, ``since`` (``ГГГГ-ММ-ДД``), ``months`` (для ``ytd`` — ``None``).
        """
        if not getattr(self, "include_periods", True):
            return []
        today = today or date.today()
        out = []
        for key in getattr(settings, "ORG_EXTRA_PERIODS", ()) or ():
            key = str(key)
            if key == "ytd":
                out.append({"key": "ytd", "since": date(today.year, 1, 1).isoformat(), "months": None})
            elif key.isdigit() and int(key) != self.period_months:
                out.append({"key": key, "since": (today - timedelta(days=round(30.44 * int(key)))).isoformat(),
                            "months": int(key)})
        return out

    def _periods(self, t: Dict[str, Any], name: str,
                 extra: Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]],
                 black: List[Dict[str, Any]], rnp: List[Dict[str, Any]], prev: Dict[str, Any]) -> Dict[str, Any]:
        """Профиль заказчика и поставщика за дополнительные периоды — для фильтра по периоду на карточке.

        Считается тем же кодом, что основной профиль, по закупкам, опубликованным с начала периода; жалобы — с той же
        даты. Без модели: резюме шаблонное (``org_profile.default_resume``). Без подробностей рисков (доказательства,
        находки) — карточке хватает кода, названия, уровня и описания; полные — в основном профиле.

        Returns:
            Dict[str, Any]: ``key → {"since", "until", "months", "customer"?, "supplier"?}``.
        """
        periods, cust_all, sup_all = extra
        until = date.today().isoformat()
        prev_periods = prev.get("periods") or {}
        out: Dict[str, Any] = {}
        ids = {int(g["id"]) for g in t["customer_rows"]}
        filed_all = getattr(self, "complaint_rows", [])
        for per in periods:
            since = per["since"]
            item: Dict[str, Any] = {"since": since, "until": until, "months": per["months"]}
            old = prev_periods.get(per["key"]) or {}
            if "customer" in self.roles:
                mine = [c for c in in_window(cust_all, since)
                        if c.get("organisation_id") is not None and int(c["organisation_id"]) in ids]
                if mine:
                    sec = org_profile.customer_section(
                        mine, black, settings, (old.get("customer") or {}).get("score"),
                        complaint_items=[c for c in org_profile.complaints(filed_all, t["inn"], "customer",
                                                                           [m.get("number") for m in mine])
                                         if str(c.get("date") or "")[:10] >= since],
                        check_metrics=control_checks.customer_metrics(getattr(self, "checks", []), t["inn"],
                                                                      [m.get("number") for m in mine]))
                    sec["resume"] = org_profile.default_resume("customer", name, sec, settings)
                    item["customer"] = compact_section(sec)
            if "supplier" in self.roles:
                mine = [c for c in in_window(sup_all, since) if str(c.get("supplier_inn") or "").strip() == t["inn"]]
                sup_black = [b for b in black if str(b.get("inn") or "").strip() == t["inn"]]
                sup_rnp = [e for e in rnp if str(e.get("inn") or "").strip() == t["inn"]]
                filed = [c for c in org_profile.complaints(filed_all, t["inn"], "supplier")
                         if str(c.get("date") or "")[:10] >= since]
                if mine or sup_black or sup_rnp or filed:
                    sec = org_profile.supplier_section(mine, sup_black, t["inn"], settings,
                                                       (old.get("supplier") or {}).get("score"), rnp=sup_rnp,
                                                       complaint_items=filed)
                    sec["resume"] = org_profile.default_resume("supplier", name, sec, settings)
                    item["supplier"] = compact_section(sec)
            if item.get("customer") or item.get("supplier"):
                out[per["key"]] = item
        return out

    async def _resume(self, role: str, name: str, sec: Dict[str, Any]) -> str:
        """Резюме секции моделью или шаблоном."""
        fallback = org_profile.default_resume(role, name, sec, settings)
        if self.llm is None:
            return fallback
        payload = {"organisation": name, "facts": org_profile.resume_facts(role, sec, settings)}
        try:
            text = await self.llm.ask_text(RESUME_SYSTEM.format(role=ROLE_NAMES[role]),
                                           json.dumps(payload, ensure_ascii=False, default=str),
                                           max_tokens=1200, temperature=0.2)
            self.stats["llm_resume"] += 1
            return text_format.normalize(text or fallback)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Резюме организации {name} шаблоном: {type(e).__name__}: {e}")
            return fallback
