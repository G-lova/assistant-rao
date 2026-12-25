"""Анализ закупки/контракта (этап S2–S3a): паспорт, комплект, согласованность, сводные риски, профиль.

Чистые функции без обращений к БД и модели — их собирает :class:`risk_monitoring.contract_analyzer.ContractAnalyzer`.

Источники рисков закупки (документы повторно не анализируются — берутся сохранённые результаты):

* **файлы** (``files.ai_analysis.risks``) — только действующие редакции (без ``superseded_by``); риски, которые
  аналитик отклонил (``status = 2``) или отметил устранёнными (``4``), не учитываются, подтверждённые (``1``)
  весят больше;
* **события XML** (``xml_sources.ai_analysis.risks``) — по последней версии каждого документа ЕИС;
* **правила внешней системы** (``risk_monitoring_evaluation_results.values``) — показатель > 0 → риск каталога
  с этим показателем (``pz_p5`` → FIN-003);
* **реестр 19.28 КоАП** (``zakupki_black_lists``): поставщик в реестре на дату контракта → REG-001;
* **данные закупки** (``dataset``): одна заявка → PROC-001, расторжение → CTR-020;
* **согласованность**: цена контракта и НМЦК в документах против ЕИС → DOC-009;
* **комплектность**: нет описания объекта, проекта контракта или обоснования НМЦК у конкурентной закупки → DOC-015.

Риски одного кода объединяются (``passport.merge_risks``): уровень — максимум, ссылки на источники — в
``evidence[].src`` (``file:<id>``, ``xml:<id>``, ``rule:<показатель>``, ``black_list:<id>``, ``eis``).
"""
import hashlib
import json
import re
from datetime import date, datetime
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from risk_monitoring import passport, risk_catalog

SCHEMA_VERSION = "rm-contract-1"
# формат рисков закупки (находки, 12.11.2026): входит в input_hash — при смене закупки пересчитываются один раз
# 13.11.2026 findings-3: цитата на каждую находку (до 100), одна цитата — одна находка;
# 30.11.2026 findings-4: сверка с ЕИС без «цен» прежнего разбора XML по тегам price / amount (ложный DOC-009) —
# закупка с такими файлами пересобирается при следующем анализе без force
RESULT_FORMAT = "findings-5"   # 5 — сверка цены контракта без изменённых доп. соглашениями контрактов (02.12.2026)

# Показатель внешней системы → код каталога (FIN-003 ↔ pz_p5 …)
INDICATOR_TO_CODE: Dict[str, str] = {
    rec["indicator"]: code for code, rec in risk_catalog.RISKS.items() if rec.get("indicator")
}
CODE_TO_INDICATOR: Dict[str, str] = {code: key for key, code in INDICATOR_TO_CODE.items()}
RULES_FZ = 44   # показатели внешней системы написаны для 44-ФЗ («Описание формул РИСК-МОНИТОРИНГА (44-ФЗ)»)


def rule_decision(code: str, values: Optional[Dict[str, Any]], fz: Any = None,
                  suspect: Iterable[str] = ()) -> Optional[str]:
    """Что говорит показатель внешней системы о риске каталога ``code``.

    Args:
        code: Код риска каталога.
        values: Значения показателей закупки (``risk_monitoring_evaluation_results.values``).
        fz: Закон закупки.
        suspect: Показатели с известными ошибками в формуле (``RULE_SUSPECT_INDICATORS``).

    Returns:
        Optional[str]: ``fired`` — сработал; ``not_fired`` — посчитан и не сработал; ``None`` — правило не решает:
        у кода нет показателя, расчёта нет, закупка не по 44-ФЗ (формулы написаны для 44-ФЗ) или формула ошибочна.
    """
    key = CODE_TO_INDICATOR.get(code)
    if not key or not values or key not in values or key in set(suspect or ()):
        return None
    law = risk_catalog.normalize_fz(fz)
    if law is not None and law != RULES_FZ:
        return None
    v = values.get(key)
    fired = v is True or (num(v) or 0) > 0
    return "fired" if fired else "not_fired"


# Ожидаемые документы конкурентной закупки: группа → допустимые типы (detected_type)
EXPECTED_DOCS = {
    "Описание объекта закупки": {"docOpusObjectZacupFiles", "docTechDocFiles"},
    "Проект контракта": {"docProjContractFiles", "docContractPostTovarFiles", "docContractDoWorkFiles",
                         "docContractNIRFiles"},
    "Обоснование НМЦК": {"docObosnNMCKFiles", "docMaterialValidNMCKFiles"},
}
CONTRACT_DOC_TYPES = {"docContractPostTovarFiles", "docContractDoWorkFiles", "docContractNIRFiles",
                      "docProjContractFiles"}
NMCK_DOC_TYPES = {"docObosnNMCKFiles", "docMaterialValidNMCKFiles"}
# Закупка у единственного поставщика (в т. ч. по ч. 12 ст. 93 — EZTP20) и иные неконкурентные способы:
# комплект документов не обязателен, «одна заявка» не признак низкой конкуренции
NONCOMPETITIVE_RE = re.compile(r"^(EP|ZP|SZ|EZT)|единствен|стать\w*\s+93|ст\.\s*93", re.I)


def competitive(method_code: Any, method: Any) -> Optional[bool]:
    """Конкурентный ли способ: ``True`` / ``False``; ``None`` — способ неизвестен (контракт без извещения в БД)."""
    code, name = str(method_code or "").strip(), str(method or "").strip()
    if not code and not name:
        return None
    return not (NONCOMPETITIVE_RE.search(code) or NONCOMPETITIVE_RE.search(name))

NMCK_CTX_RE = re.compile(r"нмц|начальн\w*\s*\(?\s*максимальн", re.I)
PRICE_CTX_RE = re.compile(r"цен\w*\s+(контракт|договор)|стоимост\w*\s+(контракт|договор)|сумм\w*\s+(контракт|договор)", re.I)
# Суммы, которые разбор XML кодом до 30.11.2026 записал как «Цена контракта» по общим тегам price / amount (позиция,
# этап, обеспечение) — в сверке с ЕИС не участвуют (ложный DOC-009 у 0373100111326000004; файлы не переанализируются)
LEGACY_XML_PRICE_CTX_RE = re.compile(r"\(XML: (price|amount)\)")

# Уровни детерминированных рисков закупки. Правила внешней системы — флаги 0/1 по одному полю ЕИС (например,
# pz_n1 срабатывает на любую закупку лекарств), поэтому их уровень умеренный: балл поднимают сочетания признаков
# Уровень риска от сработавшего правила внешней системы — в configs/settings.py (RULE_RISK_LEVEL, RULE_VIOLATION_LEVEL)
SINGLE_APPLICATION_LEVEL = 0.35
TERMINATION_LEVEL = 0.5

IGNORED_RISK_STATUSES = {2, 4}     # отклонён, устранён
CONFIRMED_STATUS = 1
REJECTED_STATUS = 2


# ------------------------------------------------------------------ значения dataset
def num(v: Any) -> Optional[float]:
    """Число из значения ``dataset`` (строки «12100920», «10.5», числа); иначе ``None``."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = re.sub(r"[  ]", "", str(v)).replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def discount(v: Any, bounds: Sequence[float] = (0.0, 100.0)) -> Optional[float]:
    """Снижение цены победителем, %, если оно в допустимом диапазоне (``WIN_DISCOUNT_RANGE``); иначе ``None``.

    Отрицательное «снижение» даёт закупка с ценой за единицу: НМЦК — сумма цен единиц, цена контракта — максимальное
    значение (15.12.2026, −12 713 % у ЦОД Минобрнауки). Такое значение — не снижение, а другая база.
    """
    d = num(v)
    if d is None:
        return None
    lo, hi = bounds
    return d if lo <= d <= hi else None


def flag(v: Any) -> Optional[bool]:
    """Логическое значение ``dataset`` («true» / «false» / 1 / 0); иначе ``None``."""
    if isinstance(v, bool):
        return v
    if v is None:
        return None
    s = str(v).strip().lower()
    if s in ("true", "1", "да", "yes"):
        return True
    if s in ("false", "0", "нет", "no"):
        return False
    return None


def as_json(v: Any) -> Any:
    """JSON-колонка из ответа внешней БД: строка разбирается, остальное — как есть."""
    if isinstance(v, (bytes, str)):
        try:
            return json.loads(v)
        except ValueError:
            return None
    return v


def as_date(v: Any) -> Optional[date]:
    """Дата из «2024-11-12T17:04:17+03:00», «2024-11-22+03:00», «2024-12-26»; иначе ``None``."""
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", str(v or ""))
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def _g(d: Dict[str, Any], *path: str) -> Any:
    """Значение по пути в ``dataset`` (``None``, если чего-то нет)."""
    cur: Any = d
    for p in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(p)
    return cur


# ------------------------------------------------------------------ паспорт
def stage(dataset: Dict[str, Any], xmls: Sequence[Dict[str, Any]] = ()) -> str:
    """Стадия закупки (``purchase_status.stage``): ``notice`` / ``cancelled`` / ``failed`` / ``contract`` /
    ``execution`` / ``completed`` / ``terminated`` / ``annulled``."""
    from risk_monitoring import purchase_status

    return purchase_status.stage(dataset, xmls)["stage"]


def build_passport(card: Dict[str, Any], dataset: Dict[str, Any], files: Sequence[Dict[str, Any]],
                   xmls: Sequence[Dict[str, Any]] = ()) -> Dict[str, Any]:
    """Паспорт закупки/контракта — основа будущей экспертизы.

    Args:
        card: Строка ``risk_monitoring_contracts`` (``id``, ``number``, ``fz_type``, ``organisation_id``).
        dataset: ``dataset`` карточки.
        files: Файлы закупки (``id``, ``file_name``, ``detected_type``).
        xmls: XML закупки с событиями — стадия (отмена, неудача, расторжение) и наложенные состояния
            (приостановка по жалобе), ``purchase_status``.

    Returns:
        Dict[str, Any]: Паспорт.
    """
    from risk_monitoring import purchase_status

    st = purchase_status.stage(dataset, xmls)
    nmck, price = num(_g(dataset, "izvejenie", "nmck")), num(_g(dataset, "ispolnenie", "contr_zena"))
    return {
        "card_id": card.get("id"),
        "purchase_number": _g(dataset, "izvejenie", "izvech") or card.get("number"),
        "contract_number": _g(dataset, "contract_details", "num_contr"),
        "ikz": _g(dataset, "izvejenie", "ikz"),
        "law": f"{card.get('fz_type') or 44}-ФЗ",
        "fz": risk_catalog.normalize_fz(card.get("fz_type")),
        "stage": st["stage"],
        "stage_basis": st["basis"],
        "flags": purchase_status.flags(xmls, st["stage"]),
        "method_code": _g(dataset, "izvejenie", "vidz_code"),
        "method": _g(dataset, "izvejenie", "vidz"),
        "subject": _g(dataset, "contract_details", "predmet"),
        "okpd2": _g(dataset, "contract", "okpd2_code"),
        "okpd2_name": _g(dataset, "contract", "okpd2_name"),
        "nmck": nmck,
        "contract_price": price,
        "price_reduction_pct": round((1 - price / nmck) * 100, 2) if nmck and price and nmck > 0 else None,
        "winner_discount_pct": num(_g(dataset, "protocol", "win_discount_pct")),
        "applications": num(_g(dataset, "protocol", "app_count")),
        "single_application": flag(_g(dataset, "protocol", "single_app_flag")),
        "advance": _g(dataset, "izvejenie", "avans"),
        "security": {"application": _g(dataset, "izvejenie", "obesp_znach_zaivka"),
                     "contract": _g(dataset, "izvejenie", "obesp_znach_con"),
                     "warranty": _g(dataset, "izvejenie", "obesp_znach_gar")},
        # first_published — первая публикация извещения по XML (21.12.2026, реестр замечаний: дата карточки — дата
        # последней версии, у закупок конца года она попадает в следующий год); published — поле карточки
        "dates": {"published": _g(dataset, "izvejenie", "dt"), "first_published": first_published(xmls),
                  "applications_end": _g(dataset, "izvejenie", "dt_kon"),
                  "contract": _g(dataset, "contract_details", "contr_data"),
                  "execution_plan": _g(dataset, "ispolnenie", "d_contr_plan"),
                  "execution_fact": _g(dataset, "ispolnenie", "d_contr_fact")},
        "contract_status": _g(dataset, "contract_details", "contr_status"),
        # заказчик извещения ЕИС ≠ заказчик карточки (21.12.2026, реестр замечаний — неверная привязка закупки к
        # организации): сведения для сверки, не риск
        "customer_mismatch": customer_mismatch(_g(dataset, "owner", "zak_inn"), xmls),
        "customer": {"organisation_id": card.get("organisation_id"), "inn": _g(dataset, "owner", "zak_inn"),
                     "kpp": _g(dataset, "owner", "zak_kpp"), "name": _g(dataset, "owner", "zak_name_krat"),
                     "region": _g(dataset, "owner", "region")},
        "supplier": {"inn": _g(dataset, "supplier", "post_inn"), "kpp": _g(dataset, "supplier", "post_kpp"),
                     "name": _g(dataset, "supplier", "post_name_krat"), "status": _g(dataset, "supplier", "post_stat")},
        "modification": {"code": _g(dataset, "contract", "mod_reason_code"), "name": _g(dataset, "contract", "mod_reason_name"),
                         "date": _g(dataset, "contract", "mod_doc_date")} if _g(dataset, "contract", "mod_reason_code") else None,
        "termination": {"code": _g(dataset, "procedure", "term_code"), "name": _g(dataset, "procedure", "term_name"),
                        "date": _g(dataset, "procedure", "term_date")} if _g(dataset, "procedure", "term_code") else None,
        "paid": num(_g(dataset, "procedure", "paid_sum")),
        "documents": [{"file_id": f.get("id"), "doc_type": f.get("detected_type"), "name": f.get("file_name"),
                       "current": not f.get("superseded_by")} for f in files],
    }


# ------------------------------------------------------------------ риски из источников
# Причины, по которым риск документа не учтён в балле закупки (``ai_analysis.not_in_score``, 05.11.2026)
NOT_IN_SCORE_REASONS = {
    "rule_covered": "показатель внешней системы посчитан и не сработал — утверждение модели опровергнуто данными ЕИС",
    "quotes_rejected": "все цитаты риска отсеяны правилами отбора",
    "execution_document": "документ исполнения контракта (акт, УПД, счёт): риски документации в нём не ищутся",
    "service_document": "служебный документ (смета, платёжное поручение и т. п.): риски по тексту в нём не ищутся",
    "doc001_by_model": "«нет обязательного раздела» модели по части документа: раздел проверяется сервисом по "
                       "оглавлению всего документа",
    "security_within_law": "обеспечение исполнения по данным ЕИС в пределах закона с учётом антидемпинговых мер "
                           "(30 % цены, при снижении цены на 25 % и более — 45 %, ч. 6 ст. 96, ч. 1 ст. 37 44-ФЗ)",
    "post_award_document": "документ после заключения контракта (контракт, доп. соглашение): риски документации "
                           "закупки — товарный знак, требования к участникам и товару — в нём не ищутся",
    "same_quote": "та же цитата уже учтена в более сильном риске другого кода",
    "fine_by_scale": "штраф поставщика указан фиксированной суммой в процентах от цены контракта (этапа), и ставка "
                     "соответствует диапазону цены по шкале Правил, утв. ПП РФ № 1042 (п. 3, для СМП и СОНО — п. 4)",
    "collusion_calibration": "признак сговора по заявкам итогового протокола — на калибровке, в балл пока не входит "
                             "(COLLUSION_IN_SCORE)",
}


def _refs(risk: Dict[str, Any]) -> List[Tuple[str, int]]:
    """Строки документов, на которые ссылается риск: ``[("file", 5367), ("xml", 812)]`` по ``evidence[].src``."""
    out: List[Tuple[str, int]] = []
    for e in risk.get("evidence") or []:
        src = str((e or {}).get("src") or "") if isinstance(e, dict) else ""
        scope, _, rid = src.partition(":")
        if scope in ("file", "xml") and rid.isdigit() and (scope, int(rid)) not in out:
            out.append((scope, int(rid)))
    return out


def _not_counted(dropped: Optional[List[Dict[str, Any]]], risk: Dict[str, Any], reason: str) -> None:
    """Запись «риск документа не учтён в балле» для каждой строки документа, на которую ссылается риск."""
    if dropped is None or not risk.get("rule_id"):
        return
    for scope, rid in _refs(risk):
        dropped.append({"rule_id": risk["rule_id"], f"{scope}_id": rid, "reason": reason})


def not_in_score(dropped: Sequence[Dict[str, Any]], risks: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Итоговый список ``ai_analysis.not_in_score``: строки ``document_risks`` (файл или XML + код), риск которых
    сервис не учёл в балле закупки, с причиной (:data:`NOT_IN_SCORE_REASONS`).

    Строка, на которую ссылается учтённый риск того же кода, в список не попадает; у строки — первая причина.

    Args:
        dropped: Записи ``{rule_id, file_id | xml_id, reason}`` в порядке отсева.
        risks: Учтённые риски закупки.

    Returns:
        List[Dict[str, Any]]: Записи без повторов, по коду и строке.
    """
    counted = {(scope, rid, r.get("rule_id")) for r in risks for scope, rid in _refs(r)}
    out: Dict[Tuple[str, int, str], Dict[str, Any]] = {}
    for d in dropped:
        scope = "file" if "file_id" in d else "xml"
        key = (scope, int(d[f"{scope}_id"]), d["rule_id"])
        if key not in counted and key not in out:
            out[key] = d
    return [out[k] for k in sorted(out, key=lambda k: (k[2], k[0], k[1]))]


def _ev_src(risk: Dict[str, Any], src: str, **extra: Any) -> Dict[str, Any]:
    """Копия риска, у каждой цитаты которого указан источник (``file:<id>`` / ``xml:<id>``)."""
    r = dict(risk)
    evs = [dict(e, src=src, **extra) for e in (risk.get("evidence") or []) if isinstance(e, dict)]
    r["evidence"] = evs or [dict(src=src, **extra)]
    return r


ANTIDUMPING_REDUCTION_PCT = 25.0   # ч. 1 ст. 37 44-ФЗ: цена снижена на 25 % и более от НМЦК
ANTIDUMPING_FACTOR = 1.5           # … обеспечение в полтора раза больше указанного в извещении
SECURITY_MAX_PCT = 30.0            # ч. 6 ст. 96 44-ФЗ


def security_within_law(p: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Обеспечение исполнения контракта в пределах закона с учётом антидемпинговых мер — по данным ЕИС.

    Контракт 501 (09.11.2026): обеспечение 554 346,84 руб. = 45 % цены контракта 1 231 881,88 руб. Это 30 % ×
    1,5: цена снижена на 45,5 % от НМЦК, и по ч. 1 ст. 37 44-ФЗ обеспечение увеличено в полтора раза. Модель
    сравнила 45 % с пределом 30 % ч. 6 ст. 96 и назвала это превышением.

    Предел считается от цены контракта и от НМЦК (база уточняется у методиста — берётся бо́льший):
    30 %, при снижении цены на 25 % и более — 45 %.

    Args:
        p: Паспорт закупки (``security.contract``, ``contract_price``, ``nmck``, ``price_reduction_pct``).

    Returns:
        Optional[Dict[str, Any]]: ``within`` (в пределах закона), доли от цены и НМЦК, предел, признак
        антидемпинга; ``None`` — данных не хватает.
    """
    sec = num(((p or {}).get("security") or {}).get("contract"))
    price, nmck = num(p.get("contract_price")), num(p.get("nmck"))
    if not sec or sec <= 0 or not (price or nmck):
        return None
    reduction = p.get("price_reduction_pct")
    if reduction is None and price and nmck:
        reduction = (1 - price / nmck) * 100
    antidumping = reduction is not None and reduction >= ANTIDUMPING_REDUCTION_PCT
    factor = ANTIDUMPING_FACTOR if antidumping else 1.0
    limit = max(b for b in (price, nmck) if b) * SECURITY_MAX_PCT / 100 * factor
    return {"within": sec <= limit + 1.0, "antidumping": antidumping, "limit": round(limit, 2),
            "pct_price": round(sec / price * 100, 2) if price else None,
            "pct_nmck": round(sec / nmck * 100, 2) if nmck else None,
            "reduction_pct": round(reduction, 2) if reduction is not None else None}


def drop_security_within_law(risks: List[Dict[str, Any]], p: Dict[str, Any], confirmed: set,
                             dropped: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """FIN-007 модели («обеспечение превышает законный максимум») не учитывается, если по данным ЕИС обеспечение
    в пределах закона с учётом антидемпинговых мер (:func:`security_within_law`). Подтверждённый аналитиком
    риск остаётся."""
    check = security_within_law(p)
    if not check or not check["within"] or "FIN-007" in confirmed:
        return risks
    out = []
    for r in risks:
        if r.get("rule_id") == "FIN-007":
            _not_counted(dropped, r, "security_within_law")
            continue
        out.append(r)
    return out


# ------------------------------------------------------------------ штрафы по шкале ПП РФ № 1042 (04.12.2026)
# Шкала штрафа поставщика «за каждый факт неисполнения или ненадлежащего исполнения» (кроме просрочки):
# (верхняя граница цены контракта (этапа) включительно, руб.; ставка, %). Нижняя граница — предыдущая строка.
FINE_SCALE_P3 = ((3e6, 10.0), (50e6, 5.0), (100e6, 1.0), (500e6, 0.5), (1e9, 0.4), (2e9, 0.3), (5e9, 0.25),
                 (10e9, 0.2), (float("inf"), 0.1))
# п. 4 Правил: контракт по закупке среди СМП и СОНО (ч. 3 ст. 30 44-ФЗ)
FINE_SCALE_P4 = ((3e6, 3.0), (10e6, 2.0), (20e6, 1.0))
# коды модели про размер штрафов, которые снимаются, если все цитаты — штрафы по шкале
FINE_SCALE_CODES = {"FIN-016"}

_NUM = r"\d{1,3}(?:[   ]\d{3})+|\d+"
# «5 (Пять) % от стоимости этапа: 1 475 000 (Один миллион …) рублей 00 копеек»
_FINE_RE = re.compile(
    r"(?P<pct>\d+(?:[.,]\d+)?)\s*(?:\([^)]{0,40}\)\s*)?(?:%|процент\w*)"
    r"[^%:;]{0,80}?(?:цен\w*|стоимост\w*)\s+(?:(?:этапа|контракта|договора)\b[^:;\d]{0,40}?)"
    r"[:\-–—=]?\s*(?:составляет\s*|составит\s*)?"
    r"(?P<rub>" + _NUM + r")(?:[.,](?P<kop1>\d{2}))?\s*(?:\([^)]{0,200}\)\s*)?(?:руб\w*|₽)"
    r"(?:\s*(?P<kop2>\d{2})\s*коп\w*)?",
    re.IGNORECASE)


def _rate_by_scale(base: float, scale: Sequence[Tuple[float, float]]) -> Optional[float]:
    """Ставка штрафа по шкале для цены контракта (этапа) ``base``; ``None`` — цена вне шкалы (п. 4 — до 20 млн)."""
    for upper, rate in scale:
        if base <= upper:
            return rate
    return None


def fine_by_scale(text: str) -> Optional[List[Dict[str, Any]]]:
    """Штрафы «N % от цены контракта (этапа): сумма» из текста и их соответствие шкале ПП РФ № 1042.

    Контракт № 06-ОК/Б-2026 (04.12.2026): «I этап штраф составит 5 (Пять) % от стоимости этапа: 1 475 000 … рублей
    00 копеек». Модель (FIN-016) решила, что по ПП № 1042 штраф нельзя указывать в процентах. Правила требуют
    фиксированную сумму, которая **рассчитывается** в процентах от цены контракта (этапа) по шкале п. 3: этап
    29,5 млн руб. — диапазон 3–50 млн, 5 % — верно.

    Цена этапа восстанавливается из суммы и ставки (сумма ÷ ставка) и сверяется с диапазоном ставки по п. 3, а для
    контрактов с СМП и СОНО — по п. 4 (по тексту одной цитаты не понять, какой пункт применяется, поэтому
    подходит любой).

    Args:
        text: Цитата из документа.

    Returns:
        Optional[List[Dict[str, Any]]]: По штрафу ``pct``, ``amount``, ``base`` (цена контракта (этапа)), ``ok``
        (ставка по шкале); ``None`` — штрафов «процент + сумма» в тексте нет.
    """
    out = []
    for m in _FINE_RE.finditer(text or ""):
        pct = float(m.group("pct").replace(",", "."))
        rub = re.sub(r"\D", "", m.group("rub"))
        kop = m.group("kop1") or m.group("kop2") or "0"
        amount = int(rub) + int(kop) / 100
        if pct <= 0 or amount <= 0:
            continue
        base = amount * 100 / pct
        ok = any(r is not None and abs(r - pct) < 1e-9
                 for r in (_rate_by_scale(base, FINE_SCALE_P3), _rate_by_scale(base, FINE_SCALE_P4)))
        out.append({"pct": pct, "amount": round(amount, 2), "base": round(base, 2), "ok": ok})
    return out or None


def drop_fine_by_scale(risks: List[Dict[str, Any]], confirmed: set,
                       dropped: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """FIN-016 модели не учитывается, если каждая его цитата — штраф «N % от цены контракта (этапа): сумма» и
    ставка соответствует шкале ПП РФ № 1042 (:func:`fine_by_scale`).

    Риск остаётся, если хоть одна цитата о другом (пени, штраф заказчика, ставка вне шкалы, нет суммы) или риск
    подтверждён аналитиком.
    """
    out = []
    for r in risks:
        if r.get("rule_id") in FINE_SCALE_CODES and r["rule_id"] not in confirmed:
            frags = [e.get("fragment") for e in r.get("evidence") or [] if isinstance(e, dict) and e.get("fragment")]
            checks = [fine_by_scale(f) for f in frags]
            if frags and all(c and all(x["ok"] for x in c) for c in checks):
                _not_counted(dropped, r, "fine_by_scale")
                continue
        out.append(r)
    return out


def file_risks(files: Sequence[Dict[str, Any]], statuses: Dict[Tuple[int, str], int],
               dropped: Optional[List[Dict[str, Any]]] = None) -> Tuple[List[Dict[str, Any]], set]:
    """Риски действующих редакций файлов без отклонённых и устранённых аналитиком.

    Args:
        files: Файлы (``id``, ``file_name``, ``risks``, ``superseded_by``).
        statuses: ``(file_id, rule_id) → status`` из ``risk_monitoring_document_risks``.
        dropped: Куда дописать риски, не учтённые сервисом (документ исполнения, служебный документ, риск
            документации закупки в документе после заключения контракта, цитаты отсеяны) — для ``not_in_score``;
            ``None`` — не собирать.

    Returns:
        Tuple[List[Dict[str, Any]], set]: Риски (``source = ai_file``) и коды, подтверждённые аналитиком.
    """
    from risk_monitoring.doc_kind import POST_AWARD_EXCLUDED, is_execution_document, is_post_award, no_risk_by_name
    from risk_monitoring.doc_sections import is_service_risk as is_service_doc001
    from risk_monitoring.document_risk_analyzer import rejected_by_rules, soften

    out, confirmed = [], set()
    for f in files:
        if f.get("superseded_by"):
            continue
        # акт монтажа, смета, платёжка, документы исполнения (contractProcedure): риски по тексту в них больше
        # не ищутся, старый результат не учитывается
        execution = is_execution_document(f)
        skip_by_name = execution or no_risk_by_name(f.get("file_name"))
        # контракт, доп. соглашение и их приложения: риски документации закупки (DOC-002 …) в них больше не
        # ищутся, старый результат не учитывается (06.11.2026)
        post_award = is_post_award(f, f.get("detected_type"))
        for r in as_json(f.get("risks")) or []:
            code = r.get("rule_id")
            st = statuses.get((int(f["id"]), code))
            if not code or st in IGNORED_RISK_STATUSES:
                continue
            # CTR-017 (просрочка) ставит только правило по дате подписания документа о приёмке; риск модели по тексту
            # файла не учитывается, в том числе сохранённый ранее (25.12.2026)
            if code == "CTR-017" and st != CONFIRMED_STATUS:
                _not_counted(dropped, {"rule_id": code, "evidence": [{"src": f"file:{f['id']}"}]}, "rule_only_code")
                continue
            if skip_by_name and st != CONFIRMED_STATUS:
                _not_counted(dropped, {"rule_id": code, "evidence": [{"src": f"file:{f['id']}"}]},
                             "execution_document" if execution else "service_document")
                continue
            # DOC-001 «нет раздела» модели (видела часть документа) не учитывается; учитывается DOC-001 сервиса по
            # оглавлению всего документа (doc_sections, 06.11.2026)
            if code == "DOC-001" and st != CONFIRMED_STATUS and not is_service_doc001(r):
                _not_counted(dropped, {"rule_id": code, "evidence": [{"src": f"file:{f['id']}"}]}, "doc001_by_model")
                continue
            if post_award and code in POST_AWARD_EXCLUDED and st != CONFIRMED_STATUS:
                _not_counted(dropped, {"rule_id": code, "evidence": [{"src": f"file:{f['id']}"}]}, "post_award_document")
                continue
            # файл мог быть проанализирован до уточнения правил отбора: риск, все цитаты которого правила
            # отбрасывают, в закупку не идёт (подтверждённый аналитиком — остаётся)
            evs = [e for e in (r.get("evidence") or []) if isinstance(e, dict) and e.get("fragment")]
            if st != CONFIRMED_STATUS and evs and all(
                    rejected_by_rules({"code": code, "title": r.get("title"), "explanation": r.get("description"),
                                       "evidence": {"fragment": e["fragment"]}}) for e in evs):
                _not_counted(dropped, {"rule_id": code, "evidence": [{"src": f"file:{f['id']}"}]}, "quotes_rejected")
                continue
            if st == CONFIRMED_STATUS:
                confirmed.add(code)
            item = dict(_ev_src(r, f"file:{f['id']}", file_name=f.get("file_name")), source="ai_file")
            # уровень — из базового уровня кода и оценки модели (risk_levels.json), в том числе у рисков,
            # сохранённых по прежней шкале 0,3 / 0,6 / 0,9 (09.11.2026)
            if item.get("severity") and st != CONFIRMED_STATUS:
                severity = item["severity"]
                if severity == "high" and item.get("level_scale") != risk_catalog.LEVELS.get("version"):
                    severity = "medium"   # high без критериев в промпте (результат до 09.11.2026)
                item["level"] = risk_catalog.model_level(code, severity, item.get("level"))
            # AI-001 без производителя, DOC-002 — возможное законное исключение: уровень не выше low, в том числе у
            # рисков, сохранённых до правила (09.11.2026); подтверждённый аналитиком — без изменений
            note = soften(item) if st != CONFIRMED_STATUS else None
            if note:
                item["level"] = min(float(item.get("level") or 0.3), risk_catalog.model_level(code, "low"))
                item["verification_needed"] = list(dict.fromkeys(list(item.get("verification_needed") or []) + [note]))
            out.append(item)
    return out, confirmed


def absence_claims(files: Sequence[Dict[str, Any]]) -> bool:
    """Есть ли среди рисков действующих файлов утверждение «в документе отсутствует …» об известной теме
    (оплата, приёмка, гарантии, обеспечение, ответственность) — тогда анализатору нужны тексты документов."""
    from risk_monitoring.document_risk_analyzer import absence_topics

    return any(absence_topics(r) for f in files if not f.get("superseded_by") for r in as_json(f.get("risks")) or [])


def drop_absence_contradicted(files: Sequence[Dict[str, Any]], texts: Dict[int, str],
                              statuses: Dict[Tuple[int, str], int]) -> int:
    """Снимает с файлов риски «отсутствует …», если названное есть в документах закупки.

    Закупка — комплект: раздел о гарантиях может быть в проекте контракта, а «нет раздела о гарантиях» модель
    находит в дополнительных условиях (1399, 20.10.2026: при этом в комплекте есть и «Гарантии.pdf»). Проверка
    по объединённому тексту всех документов; подтверждённые аналитиком риски не трогаются.

    Args:
        files: Файлы закупки (``risks`` изменяются на месте).
        texts: ``file_id → текст`` (документы без текста не участвуют).
        statuses: Статусы рисков у аналитика.

    Returns:
        int: Сколько рисков снято.
    """
    from risk_monitoring.document_risk_analyzer import absence_contradicted

    corpus = "\n".join(t for t in texts.values() if t)
    if not corpus:
        return 0
    dropped = 0
    for f in files:
        risks = as_json(f.get("risks")) or []
        keep = [r for r in risks if statuses.get((int(f["id"]), r.get("rule_id"))) == CONFIRMED_STATUS
                or not absence_contradicted(r, corpus)]
        if len(keep) < len(risks):
            dropped += len(risks) - len(keep)
            f["risks"] = keep
    return dropped


def _norm_fragment(e: Dict[str, Any]) -> str:
    """Цитата для сравнения: без пробельных различий, первые 300 символов."""
    return re.sub(r"\s+", " ", str(e.get("fragment") or "")).strip().lower()[:300]


def drop_same_quote(risks: Sequence[Dict[str, Any]], confirmed: Iterable[str] = (),
                    dropped: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """Риск модели, все цитаты которого уже приведены в более сильном риске, не учитывается отдельно.

    Модель ставит на одну цитату два кода (1387: устаревшие инструкции Госарбитража — DOC-006 и DOC-010; 1001:
    перечень телеканалов — DOC-002 и DOC-005), и балл растёт за один и тот же факт. Код-дубль переносится в
    ``related_codes`` сохранённого риска. Риски правил, событий и подтверждённые аналитиком не трогаются.

    Args:
        risks: Риски закупки после ``merge_risks`` (по убыванию значимости).
        confirmed: Коды, подтверждённые аналитиком.
        dropped: Куда дописать снятые дубли (причина ``same_quote``) — для ``not_in_score``.

    Returns:
        List[Dict[str, Any]]: Риски без дублей по цитатам.
    """
    keep_codes = set(confirmed)
    out: List[Dict[str, Any]] = []
    for r in sorted(risks, key=lambda x: -((x.get("level") or 0) * (x.get("confidence") or 0))):
        frags = {_norm_fragment(e) for e in r.get("evidence") or [] if isinstance(e, dict) and e.get("fragment")}
        only_ai = set(r.get("sources") or []) == {"ai_file"}
        if only_ai and frags and r.get("rule_id") not in keep_codes:
            host = next((k for k in out if set(k.get("sources") or []) & {"ai_file"}
                         and frags <= {_norm_fragment(e) for e in k.get("evidence") or [] if isinstance(e, dict)}),
                        None)
            if host is not None:
                host.setdefault("related_codes", []).append(r["rule_id"])
                _not_counted(dropped, r, "same_quote")
                continue
        out.append(r)
    order = {id(r): i for i, r in enumerate(risks)}
    return sorted(out, key=lambda r: order[id(r)])


def _xml_key(x: Dict[str, Any]) -> Tuple[str, str]:
    """Документ ЕИС, версиями которого являются строки XML: тег и номер."""
    return (str(x.get("xml_tag") or ""), str(x.get("purchase_number") or x.get("contract_number") or x.get("id")))


def latest_xml(xmls: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Последняя версия каждого документа ЕИС (по ``eis_version``, затем ``id``)."""
    best: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for x in xmls:
        k = _xml_key(x)
        cur = best.get(k)
        rank = (num(x.get("eis_version")) or -1, int(x.get("id") or 0))
        if cur is None or rank > (num(cur.get("eis_version")) or -1, int(cur.get("id") or 0)):
            best[k] = x
    return list(best.values())


NOTICE_TAG_RE = re.compile(r"^(epNotification|fcsNotification|purchaseNotice)(?!.*Cancel)", re.I)


def first_published(xmls: Sequence[Dict[str, Any]]) -> Optional[str]:
    """Дата первой публикации извещения: минимальная дата размещения среди всех версий извещения карточки (без
    отмен). ``None`` — XML извещения нет (реестр замечаний: «не найдено исходное извещение»)."""
    days = sorted(str(x.get("published_at"))[:10] for x in xmls or []
                  if NOTICE_TAG_RE.match(str(x.get("xml_tag") or "")) and as_date(str(x.get("published_at") or "")[:10]))
    return days[0] if days else None


def customer_mismatch(card_inn: Any, xmls: Sequence[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Заказчик первой версии извещения по XML отличается от ИНН заказчика карточки.

    Returns:
        Optional[Dict[str, Any]]: ``card_inn``, ``notice_inn``, ``xml_id``; ``None`` — совпадает или сравнить не с чем.
    """
    ci = str(card_inn or "").strip()
    notices = sorted((x for x in xmls or [] if NOTICE_TAG_RE.match(str(x.get("xml_tag") or "")) and x.get("fact_customer_inn")),
                     key=lambda x: (str(x.get("published_at") or ""), int(x.get("id") or 0)))
    if not ci or not notices:
        return None
    first = notices[0]
    ni = str(first.get("fact_customer_inn")).strip()
    return None if ni == ci else {"card_inn": ci, "notice_inn": ni, "xml_id": first.get("id")}


def acceptance_from_xml(xmls: Sequence[Dict[str, Any]], on: Optional[date] = None) -> Optional[Dict[str, Any]]:
    """Последняя дата подписания документа о приёмке по XML сведений об исполнении (21.12.2026, RM-001 / RM-002).

    Берётся максимум ``facts.accept_date`` среди всех версий XML карточки (сведения об исполнении размещаются по
    каждому документу о приёмке; следующая версия не всегда повторяет прежние); с датой анализа ``on`` — только
    даты не позже неё.

    Returns:
        Optional[Dict[str, Any]]: ``date``, ``source``, ``xml_id``; ``None`` — дат приёмки в XML нет (XML разобраны до
        21.12.2026 — пересобрать факты: ``POST /risk-monitoring/xml/reparse-facts``).
    """
    best = None
    for x in xmls:
        d = as_date(str(x.get("accept_date") or "")[:10])
        if not d or (on and d > on):
            continue
        if best is None or d > best[0]:
            best = (d, x.get("accept_date_source"), x.get("id"))
    if not best:
        return None
    return {"date": best[0].isoformat(), "source": best[1] or "deliveryAcceptDate", "xml_id": best[2]}


# Коды, которые в закупку попадают только от правил сервиса: найденные одной моделью (по файлам, событиям, сравнению
# редакций) отбрасываются на итоговой сборке, какой бы ни был источник (25.12.2026: CTR-017 модели на stage —
# поздняя публикация, возврат этапа, расхождение дат — не просрочка; правило — по документу о приёмке)
MODEL_FORBIDDEN = {"CTR-017"}


def drop_model_only(risks: List[Dict[str, Any]], confirmed: Iterable[str], dropped: Optional[List] = None) -> List[Dict[str, Any]]:
    """Убирает риски :data:`MODEL_FORBIDDEN`, у которых все источники — модель и аналитик их не подтвердил.

    Args:
        risks: Риски после ``passport.merge_risks``.
        confirmed: Коды, подтверждённые аналитиком.
        dropped: Куда записать неучтённые (для ``not_counted``).

    Returns:
        List[Dict[str, Any]]: Оставшиеся риски.
    """
    conf, out = set(confirmed or ()), []
    for r in risks:
        srcs = set(r.get("sources") or ([r["source"]] if r.get("source") else []))
        if r.get("rule_id") in MODEL_FORBIDDEN and r["rule_id"] not in conf and srcs and srcs <= AI_SOURCES:
            _not_counted(dropped, r, "rule_only_code")
            continue
        out.append(r)
    return out


def event_risks(xmls: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Риски событий по последним версиям документов ЕИС (``source = ai_event`` / ``rule``)."""
    out = []
    from risk_monitoring.xml_events import RULE_ONLY_CODES

    for x in latest_xml(xmls):
        for r in as_json(x.get("risks")) or []:
            if r.get("rule_id"):
                src = (r.get("sources") or ["ai_event"])[0]
                # риск модели с кодом, который ставят только правила (CTR-017 и др.), сохранённый до запрета,
                # в закупку не идёт (25.12.2026)
                if (r.get("source") or src) == "ai_event" and "rule" not in (r.get("sources") or []) \
                        and r["rule_id"] in RULE_ONLY_CODES:
                    continue
                out.append(dict(_ev_src(r, f"xml:{x['id']}"), source=src))
    return out


def print_forms_by_xml(files: Sequence[Dict[str, Any]]) -> Dict[int, int]:
    """Файл печатной формы ЕИС для каждого XML закупки: ``{xml_id: file_id}`` (16.12.2026).

    Печатная форма — файл «Печатная форма …» / ``print_form*`` с ``xml_source_id`` этого XML
    (:func:`doc_kind.is_print_form`). Из нескольких — не заменённый новой редакцией, затем с большим id.

    Args:
        files: Файлы закупки (``contract_files.sql``).

    Returns:
        Dict[int, int]: id XML → id файла печатной формы.
    """
    from risk_monitoring.doc_kind import is_print_form

    best: Dict[int, Tuple[bool, int]] = {}
    for f in files:
        xid, fid = f.get("xml_source_id"), f.get("id")
        if not xid or not fid or not is_print_form(f):
            continue
        key = (not f.get("superseded_by"), int(fid))
        if int(xid) not in best or key > best[int(xid)]:
            best[int(xid)] = key
    return {xid: key[1] for xid, key in best.items()}


SUBMIT_OFFERS_TAG = "SubmitOffers"


def bids_print_form(bids: Dict[str, Any], xmls: Sequence[Dict[str, Any]],
                    forms: Dict[int, int]) -> Dict[str, Any]:
    """Печатная форма для ссылки из блока «Заявки» (17.12.2026).

    Своя печатная форма протокола заявок — она. У итогового протокола электронного аукциона
    (``epProtocolEF2020Final``) печатной формы в ЕИС нет (на stage — ни у одного из 749): тогда — печатная форма
    протокола подачи ценовых предложений той же закупки (``…SubmitOffers``; самый поздний по времени события ЕИС,
    при равенстве — с большим id),
    в её паспорте те же предложения участников (:mod:`protocol_printform`).

    Args:
        bids: Блок ``collusion.bids`` (``xml_id`` протокола заявок).
        xmls: XML закупки (``contract_xml.sql``: ``id``, ``xml_tag``, ``exact_date``).
        forms: :func:`print_forms_by_xml`.

    Returns:
        Dict[str, Any]: ``print_form_file_id`` (или ``None``) и ``print_form_kind``: ``protocol`` — своя печатная
        форма, ``submit_offers`` — протокола подачи ценовых предложений (подсказка у ссылки может это назвать).
    """
    own = forms.get(int(bids["xml_id"]))
    if own:
        return {"print_form_file_id": own, "print_form_kind": "protocol"}
    submits = [x for x in xmls if SUBMIT_OFFERS_TAG in str(x.get("xml_tag") or "") and x.get("id")
               and forms.get(int(x["id"]))]
    if submits:
        # самый поздний — по времени события ЕИС, при равенстве — загруженный позже (как у дашборда, решение 26
        # отчёта от 17.12.2026); дата выгрузки — только если события нет
        def when(x: Dict[str, Any]) -> str:
            ev = as_json(x.get("event")) or {}
            return str(ev.get("event_at") or x.get("exact_date") or "")

        last = max(submits, key=lambda x: (when(x), int(x["id"])))
        return {"print_form_file_id": forms[int(last["id"])], "print_form_kind": "submit_offers"}
    return {"print_form_file_id": None, "print_form_kind": None}


def events_feed(xmls: Sequence[Dict[str, Any]], limit: int = 50,
                print_forms: Optional[Dict[int, int]] = None) -> List[Dict[str, Any]]:
    """Лента событий закупки по всем версиям XML (новые — первыми).

    ``print_form_file_id`` — файл печатной формы XML события (:func:`print_forms_by_xml`): по нему дашборд открывает
    паспорт документа (16.12.2026; раньше у события был только ``xml_id``, и документ из «Истории» не открывался).
    """
    items = []
    forms = print_forms or {}
    for x in xmls:
        ev = as_json(x.get("event")) or {}
        if not ev:
            continue
        items.append({"xml_id": x.get("id"), "code": ev.get("code"), "title": ev.get("title"),
                      "importance": ev.get("importance"), "event_at": ev.get("event_at") or str(x.get("exact_date") or ""),
                      "eis_version": x.get("eis_version"), "summary": x.get("resume"),
                      "print_form_file_id": forms.get(int(x["id"])) if x.get("id") else None})
    items.sort(key=lambda e: (str(e.get("event_at") or ""), int(e.get("xml_id") or 0)), reverse=True)
    return items[:limit]


def drop_rule_covered(risks: Sequence[Dict[str, Any]], values: Optional[Dict[str, Any]],
                      confirmed: Iterable[str] = (), fz: Any = None, suspect: Iterable[str] = (),
                      dropped: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """Риски модели по кодам, которые проверяет показатель внешней системы (FIN-004 ↔ pz_p1, FIN-005 ↔ pz_p2 …).

    По концепции ИИ работает поверх правил и не заменяет их (2.8, 2.9):

    * показатель посчитан и не сработал (44-ФЗ) — данные ЕИС утверждению модели противоречат, риск модели снимается
      (закупка 1399, 20.10.2026: «нет обеспечения исполнения» при pz_p2 = 0);
    * показатель сработал — находка модели остаётся подтверждением: её цитаты добавляются к риску правила, уровень —
      уровень правила (у подтверждения уровень 0, описание пустое), источник риска — «правило»;
    * правило не решает (223-ФЗ, нет расчёта, формула на проверке) — риск модели остаётся как есть («ИИ»).

    Подтверждённые аналитиком риски не трогаются.

    Args:
        risks: Риски файлов.
        values: Значения правил закупки.
        confirmed: Коды, подтверждённые аналитиком.
        fz: Закон закупки.
        suspect: Показатели с известными ошибками (``RULE_SUSPECT_INDICATORS``).
        dropped: Куда дописать опровергнутые правилом риски (причина ``rule_covered``) — для ``not_in_score``.

    Returns:
        List[Dict[str, Any]]: Риски модели без опровергнутых правилами; подтверждающие правило — как доказательства.
    """
    keep = set(confirmed)
    out = []
    for r in risks:
        code = r.get("rule_id")
        decision = None if code in keep else rule_decision(code, values, fz, suspect)
        if decision == "not_fired":
            _not_counted(dropped, r, "rule_covered")
            continue
        if decision == "fired":
            r = {**r, "level": 0.0, "description": "", "law": None, "corroborates_rule": CODE_TO_INDICATOR[code]}
        out.append(r)
    return out


def rule_level(kind: Optional[str]) -> float:
    """Уровень риска сработавшего правила: нарушение — ``RULE_VIOLATION_LEVEL``, признак риска —
    ``RULE_RISK_LEVEL`` (по методике сводной аналитики нарушения весят больше рисков: много рисков при малом числе
    нарушений — жёлтая зона)."""
    from configs import settings

    return settings.RULE_VIOLATION_LEVEL if kind == "violation" else settings.RULE_RISK_LEVEL


def rule_values_risks(values: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Риски по сработавшим правилам внешней системы (значение показателя > 0 или истина).

    Args:
        values: ``{result_key: value}`` последнего расчёта.

    Returns:
        List[Dict[str, Any]]: Риски (``source = rule``, уверенность 1.0).
    """
    out = []
    for key, value in (values or {}).items():
        code = INDICATOR_TO_CODE.get(key)
        v = 1.0 if value is True else num(value)
        if not code or not v or v <= 0:
            continue
        kind = risk_catalog.kind(code)
        out.append({"rule_id": code, "title": risk_catalog.title(code),
                    "description": f"Сработал показатель {key} = {value}",
                    "level": rule_level(kind), "confidence": 1.0, "law": None,
                    "evidence": [{"src": f"rule:{key}", "value": value}],
                    "verification_needed": [], "source": "rule"})
    return out


def _add_years(d: date, years: int) -> date:
    """Дата через ``years`` лет (29 февраля → 28 февраля)."""
    try:
        return d.replace(year=d.year + years)
    except ValueError:
        return d.replace(year=d.year + years, day=28)


def registry_matches(black: Sequence[Dict[str, Any]], supplier: Dict[str, Any], on: Optional[date]) -> List[Dict[str, Any]]:
    """Записи реестра 19.28 КоАП, действующие на дату (два года с ``date_begin``), для поставщика.

    Совпадение — по ИНН и, если в записи реестра и у поставщика указан КПП, по КПП.

    Args:
        black: Строки ``zakupki_black_lists`` с ИНН поставщика.
        supplier: ``inn``, ``kpp``.
        on: Дата (контракта; ``None`` — сегодня).

    Returns:
        List[Dict[str, Any]]: Действующие записи.
    """
    inn, kpp = str(supplier.get("inn") or "").strip(), str(supplier.get("kpp") or "").strip()
    on = on or date.today()
    out = []
    for b in black:
        if str(b.get("inn") or "").strip() != inn or not inn:
            continue
        if kpp and str(b.get("kpp") or "").strip() and str(b["kpp"]).strip() != kpp:
            continue
        begin = as_date(b.get("date_begin"))
        if begin and begin <= on < _add_years(begin, 2):
            out.append(b)
    return out


def registry_risks(matches: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """REG-001 по действующим записям реестра 19.28 КоАП."""
    if not matches:
        return []
    return [{"rule_id": "REG-001", "title": risk_catalog.title("REG-001"),
             "description": f"Поставщик в реестре лиц, привлечённых по ст. 19.28 КоАП РФ (дело {m.get('deal_number')}, "
                            f"с {str(m.get('date_begin'))[:10]})",
             "level": 0.9, "confidence": 1.0, "law": None,
             # first_seen — когда запись появилась в файле реестра ЕИС (rgp_*, 17.12.2026); None — была в первом
             # загруженном файле, дата появления неизвестна
             "evidence": [{"src": f"black_list:{m.get('id')}", "deal_number": m.get("deal_number"),
                           "date_begin": str(m.get("date_begin"))[:10], "sud": m.get("sud"),
                           "first_seen": m.get("first_seen"), "registry_as_of": m.get("registry_as_of")}],
             "verification_needed": ["Проверить, распространяется ли запрет на дату заключения контракта"],
             "source": "registry"} for m in matches]


def clause_risks(clause: Optional[Dict[str, Any]], p: Dict[str, Any], settings: Any) -> List[Dict[str, Any]]:
    """PROC-013: закупка 223-ФЗ по положению о закупке, не обновлённому после Закона № 398-ФЗ (17.12.2026).

    Положение, не приведённое в соответствие с 223-ФЗ в редакции Закона от 16.12.2026 № 398-ФЗ до 01.03.2027,
    считается неразмещённым (ст. 5 закона), и заказчик должен применять 44-ФЗ (ч. 5.1 ст. 8 223-ФЗ). Риск — если
    извещение размещено не раньше ``CLAUSE_398_FROM``, а действующая на его дату редакция положения заказчика
    утверждена (и применяется) раньше ``CLAUSE_398_LAW_DATE``. Это признак, а не нарушение: старая редакция могла
    не противоречить новым нормам.

    Args:
        clause: Положение заказчика на дату извещения (``TypalRepo.customer_clause``); ``None`` — не найдено.
        p: Паспорт закупки (``fz``, ``dates.published``).
        settings: ``CLAUSE_398_ENABLED``, ``CLAUSE_398_FROM``, ``CLAUSE_398_LAW_DATE``.

    Returns:
        List[Dict[str, Any]]: Ноль или один риск.
    """
    if not clause or p.get("fz") != 223 or not getattr(settings, "CLAUSE_398_ENABLED", True):
        return []
    dates = p.get("dates") or {}
    published = as_date(str(dates.get("first_published") or dates.get("published") or "")[:10])
    since = as_date(getattr(settings, "CLAUSE_398_FROM", "2027-03-01"))
    law = as_date(getattr(settings, "CLAUSE_398_LAW_DATE", "2026-12-16"))
    if not published or published < since:
        return []
    # дата редакции — поздняя из «утверждено» и «применяется с»: обе раньше закона — редакция старая
    edition = max([d for d in (as_date(str(clause.get(k) or "")[:10]) for k in ("approve_date", "use_for_base_date")) if d],
                  default=None)
    if edition is None or edition >= law:
        return []
    kind = {"customer": "собственное положение", "typal": "типовое положение"}.get(clause.get("clause_type"), "положение")
    return [{"rule_id": "PROC-013", "title": risk_catalog.title("PROC-013"),
             "description": f"Закупка с извещением от {published.isoformat()} проведена по редакции положения о закупке "
                            f"от {edition.isoformat()} ({kind}, рег. № {clause.get('registration_number')}, версия "
                            f"{clause.get('version')}): после Закона от 16.12.2026 № 398-ФЗ редакция не обновлялась",
             "level": 0.6, "confidence": 0.7, "law": None,
             "evidence": [{"src": f"clause:{clause.get('registration_number')}:{clause.get('version')}",
                           "registration_number": clause.get("registration_number"), "version": clause.get("version"),
                           "clause_type": clause.get("clause_type"), "approve_date": clause.get("approve_date"),
                           "use_for_base_date": clause.get("use_for_base_date"), "url": clause.get("url_eis")}],
             "verification_needed": ["Проверить, соответствует ли редакция положения 223-ФЗ в редакции Закона № 398-ФЗ "
                                     "(неустойка по договорам с СМП, сроки аукциона, порог запроса котировок)"],
             "source": "clause"}]


def _as_day(v: Any) -> Optional[date]:
    """Дата из даты/времени РНП (``2026-07-03 10:00:00.000`` → ``date``)."""
    return as_date(str(v)[:10]) if v not in (None, "") else None


def rnp_matches(entries: Sequence[Dict[str, Any]], supplier: Dict[str, Any], on: Optional[date]) -> List[Dict[str, Any]]:
    """Записи реестра недобросовестных поставщиков (``risk_monitoring_rnp_entries``), действующие на дату.

    Действующая — включение есть (``has_inclusion``), опубликована не позже даты, не исключена до неё (``excluded_at``)
    и плановая дата исключения не наступила. Совпадение — по ИНН и, если оба указаны, по КПП.

    Args:
        entries: Строки ``rnp_entries.sql`` с ИНН поставщика.
        supplier: ``inn``, ``kpp``.
        on: Дата (контракта; ``None`` — сегодня).

    Returns:
        List[Dict[str, Any]]: Действующие записи.
    """
    inn, kpp = str(supplier.get("inn") or "").strip(), str(supplier.get("kpp") or "").strip()
    on = on or date.today()
    out = []
    for e in entries:
        if not inn or str(e.get("inn") or "").strip() != inn:
            continue
        if kpp and str(e.get("kpp") or "").strip() and str(e["kpp"]).strip() != kpp:
            continue
        if not flag(e.get("has_inclusion")) and str(e.get("status") or "").lower() != "active":
            continue
        start = _as_day(e.get("first_published_at")) or _as_day(e.get("published_at"))
        end = _as_day(e.get("excluded_at")) or _as_day(e.get("planned_exclusion_date"))
        if (start is None or start <= on) and (end is None or on < end):
            out.append(e)
    return out


def rnp_risks(matches: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """REG-002 по действующим записям РНП (нарушение — только если заказчик установил требование ч. 1.1 ст. 31)."""
    return [{"rule_id": "REG-002", "title": risk_catalog.title("REG-002"),
             "description": f"Поставщик в реестре недобросовестных поставщиков (запись {m.get('reg_number')}, "
                            f"с {str(m.get('first_published_at') or m.get('published_at') or '')[:10]})",
             "level": 0.6, "confidence": 1.0, "law": None,
             "evidence": [{"src": f"rnp:{m.get('id')}", "reg_number": m.get("reg_number"), "fz": m.get("fz"),
                           "reason_code": m.get("reason_code"), "published_at": str(m.get("published_at") or "")[:10],
                           "planned_exclusion_date": str(m.get("planned_exclusion_date") or "")[:10] or None}],
             "verification_needed": ["Проверить, установлено ли в извещении требование об отсутствии участника в РНП "
                                     "(ч. 1.1 ст. 31 44-ФЗ / положение о закупке)"],
             "source": "registry"} for m in matches]


def dataset_risks(p: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Риски по данным ЕИС закупки: одна заявка → PROC-001, расторжение → CTR-020."""
    out = []
    if competitive(p.get("method_code"), p.get("method")) and (p.get("single_application") or p.get("applications") == 1):
        out.append({"rule_id": "PROC-001", "title": risk_catalog.title("PROC-001"),
                    "description": "На участие в конкурентной закупке подана одна заявка",
                    "level": SINGLE_APPLICATION_LEVEL, "confidence": 1.0, "law": None,
                    "evidence": [{"src": "eis", "path": "protocol.app_count", "value": p.get("applications")}],
                    "verification_needed": ["Проверить, не ограничивали ли требования документации круг участников"],
                    "source": "rule"})
    if p.get("termination"):
        t = p["termination"]
        out.append({"rule_id": "CTR-020", "title": risk_catalog.title("CTR-020"),
                    "description": f"Контракт расторгнут: {t.get('name') or t.get('code')} ({str(t.get('date') or '')[:10]})",
                    "level": TERMINATION_LEVEL, "confidence": 1.0, "law": None,
                    "evidence": [{"src": "eis", "path": "procedure.term_code", "value": t.get("code")}],
                    "verification_needed": ["Проверить основание расторжения и исполнение обязательств"],
                    "source": "rule"})
    return out


# ------------------------------------------------------------------ комплект и согласованность
def completeness(p: Dict[str, Any], files: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Комплектность документов закупки по типам файлов.

    Проверяется только у конкурентной закупки с хотя бы одним проанализированным файлом: если файлов нет,
    комплект неизвестен (не скачан), а не неполон.

    Returns:
        Dict[str, Any]: ``checked``, ``expected``, ``present``, ``missing``.
    """
    types = {f.get("detected_type") for f in files if f.get("detected_type")}
    comp = competitive(p.get("method_code"), p.get("method"))
    if not comp or not types:
        return {"checked": False, "reason": "no_files" if comp else "noncompetitive" if comp is False else "unknown_method",
                "present": sorted(types)}
    missing = [name for name, allowed in EXPECTED_DOCS.items() if not (types & allowed)]
    return {"checked": True, "expected": list(EXPECTED_DOCS), "present": sorted(types), "missing": missing}


def completeness_risks(comp: Dict[str, Any], enabled: bool = True) -> List[Dict[str, Any]]:
    """DOC-015 по недостающим группам документов."""
    if not enabled or not comp.get("checked") or not comp.get("missing"):
        return []
    return [{"rule_id": "DOC-015", "title": risk_catalog.title("DOC-015"),
             "description": "В комплекте закупки не найдено: " + ", ".join(comp["missing"]),
             "level": 0.4, "confidence": 0.6, "law": None,
             "evidence": [{"src": "package", "missing": comp["missing"]}],
             "verification_needed": ["Проверить комплект в ЕИС: файл мог не скачаться или иметь другой тип"],
             "source": "package"}]


def _amounts(finances: Any, ctx_re: "re.Pattern", exclude_re: Optional["re.Pattern"] = None) -> List[float]:
    """Суммы из ``raw_data.finances`` файла с подходящим контекстом."""
    out = []
    for f in as_json(finances) or []:
        if not isinstance(f, dict):
            continue
        ctx = str(f.get("context") or "")
        v = num(f.get("value") if not isinstance(f.get("value"), dict) else f["value"].get("value"))
        if v and v > 0 and ctx_re.search(ctx) and not (exclude_re and exclude_re.search(ctx)):
            out.append(v)
    return out


def _amounts_ctx(finances: Any, ctx_re: "re.Pattern", exclude_re: Optional["re.Pattern"] = None) -> List[tuple]:
    """Как :func:`_amounts`, но пары ``(сумма, контекст)``."""
    out = []
    for f in as_json(finances) or []:
        if not isinstance(f, dict):
            continue
        ctx = str(f.get("context") or "")
        v = num(f.get("value") if not isinstance(f.get("value"), dict) else f["value"].get("value"))
        if v and v > 0 and ctx_re.search(ctx) and not (exclude_re and exclude_re.search(ctx)):
            out.append((v, ctx))
    return out


def contract_modified(p: Dict[str, Any], xmls: Sequence[Dict[str, Any]] = ()) -> bool:
    """Контракт изменялся после заключения: основание изменения в карточке (``modification``) или событие ЕИС
    «Дополнительное соглашение к контракту» (CON-004)."""
    if p.get("modification"):
        return True
    for x in xmls or []:
        if (as_json(x.get("event")) or {}).get("code") == "CON-004":
            return True
    return False


def other_contract_files(p: Dict[str, Any], files: Sequence[Dict[str, Any]],
                         xmls: Sequence[Dict[str, Any]] = ()) -> set:
    """Файлы, приложенные к XML другого контракта той же закупки (``xml_source_id`` → ``contract_number`` XML не
    совпадает с текущим реестровым номером контракта карточки).

    Закупка 321 (стейдж, 02.12.2026): первый контракт (1770409751326000005, 4 417 443 ₽) расторгнут, заключён второй
    (…0023, 5 144 364 ₽); карточка хранит второй, а «Электронный контракт.xml» первого давал ложный DOC-009.
    """
    current = str(p.get("contract_number") or "").strip()
    # сравниваются только реестровые номера (19–25 цифр): номер «01-ЭА/Б-2026» в другом поле не значит «другой
    # контракт», и все документы выпали бы из сверки
    reg = re.compile(r"\d{19,25}")
    if not reg.fullmatch(current):
        return set()
    by_xml = {int(x["id"]): str(x.get("contract_number") or "").strip() for x in xmls or [] if x.get("id") is not None}
    out = set()
    for f in files or []:
        src = f.get("xml_source_id")
        try:
            num = by_xml.get(int(src)) if src is not None else None
        except (TypeError, ValueError):
            num = None
        if num and reg.fullmatch(num) and num != current and f.get("id") is not None:
            out.add(int(f["id"]))
    return out


def consistency(p: Dict[str, Any], files: Sequence[Dict[str, Any]], tolerance: float = 0.01,
                modified: bool = False, other_contract: Iterable[int] = ()) -> List[Dict[str, Any]]:
    """Сверка сумм документов с ЕИС: цена контракта (контракт / проект) и НМЦК (обоснование НМЦК).

    Расхождение — если ни одна сумма документа нужного контекста не совпадает с ЕИС с точностью ``tolerance``.

    Цена контракта не сверяется, если контракт изменялся (``modified``): в ЕИС — цена после доп. соглашений, а
    «Электронный контракт.xml» и другие документы контракта — в редакции на дату заключения. Стейдж 02.12.2026:
    1011 ложных DOC-009 у изменённых контрактов (148 122,40 в документе против 162 934,64 в ЕИС после +10 %).
    Документы другого контракта той же закупки (``other_contract``: расторгнутого первого контракта) с ценой
    текущего контракта тоже не сверяются.

    Returns:
        List[Dict[str, Any]]: ``field``, ``eis``, ``documents`` (``file_id``, ``values``), ``issue``.
    """
    checks = [("contract_price", "Цена контракта", p.get("contract_price"), CONTRACT_DOC_TYPES, PRICE_CTX_RE, NMCK_CTX_RE),
              ("nmck", "НМЦК", p.get("nmck"), NMCK_DOC_TYPES, NMCK_CTX_RE, None)]
    out = []
    for field, label, eis, types, ctx_re, excl in checks:
        if not eis or (field == "contract_price" and modified):
            continue
        for f in files:
            if f.get("superseded_by") or f.get("detected_type") not in types:
                continue
            if field == "contract_price" and f.get("id") is not None and int(f["id"]) in set(other_contract):
                continue
            # проект контракта до торгов содержит НМЦК, а не цену контракта — сверяем его только с НМЦК
            if field == "contract_price" and f.get("detected_type") == "docProjContractFiles" and p.get("stage") == "notice":
                continue
            vals = _amounts(f.get("finances"), ctx_re, excl)
            if field == "contract_price":
                vals = [v for v, c in _amounts_ctx(f.get("finances"), ctx_re, excl) if not LEGACY_XML_PRICE_CTX_RE.search(c)]
            if not vals or any(abs(v - eis) <= tolerance * eis for v in vals):
                continue
            out.append({"field": field, "label": label, "eis": eis,
                        "documents": [{"file_id": f.get("id"), "file_name": f.get("file_name"), "values": vals[:5]}],
                        "issue": f"{label} в документе «{f.get('file_name')}» ({'; '.join(money(v) for v in vals[:3])}) "
                                 f"не совпадает с ЕИС ({money(eis)})"})
    return out


def consistency_risks(items: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """DOC-009 «Несоответствие документа данным ЕИС» по расхождениям сумм."""
    return [{"rule_id": "DOC-009", "title": risk_catalog.title("DOC-009"), "description": c["issue"],
             "level": 0.6, "confidence": 0.7, "law": None,
             "evidence": [{"src": f"file:{d['file_id']}", "file_name": d.get("file_name"), "values": d["values"]}
                          for d in c["documents"]] + [{"src": "eis", "field": c["field"], "value": c["eis"]}],
             "verification_needed": ["Сверить сумму в документе и в ЕИС: возможна ошибка извлечения или иная редакция"],
             "source": "package"} for c in items]


# ------------------------------------------------------------------ профиль и балл
# Источники «только модель». ``ai`` — упрощённая метка (passport.primary_source при RISK_SOURCE_LABELS = "simple"),
# которую merge_risks добавляет в sources: без неё скидка AI_UNCONFIRMED_WEIGHT не применялась (03.11.2026)
AI_SOURCES = {"ai_file", "ai_event", "version_diff", "ai"}


def _weight(r: Dict[str, Any], confirmed: Iterable[str], confirmed_weight: float, ai_weight: float = 1.0) -> float:
    """Вес риска в балле: ``level × confidence``; подтверждённый аналитиком × ``confirmed_weight``; найденный
    только моделью и не подтверждённый × ``ai_weight`` (его ещё нужно проверить); × ``decay_factor`` (затухание);
    не больше 1."""
    w = (passport.clamp01(r.get("level")) or 0.0) * (passport.clamp01(r.get("confidence")) or 0.0)
    if r.get("rule_id") in set(confirmed):
        w *= confirmed_weight
    elif r.get("sources") and set(r["sources"]) <= AI_SOURCES:
        w *= ai_weight
    # затухание во времени (концепция 10.10; risk_dynamics.apply_decay)
    w *= float(r.get("decay_factor") if r.get("decay_factor") is not None else 1.0)
    return min(1.0, w)


def decayed_or(weights: Iterable[float], decay: float) -> float:
    """«Шумовое ИЛИ» с затуханием: веса по убыванию, i-й умножается на ``decay ** i``.

    Обычное «ИЛИ» по многим средним рискам насыщается до 100 (закупка 1387: 9 рисков по 0,4–0,5 → 99,6).
    С затуханием главный риск задаёт балл, остальные добавляют всё меньше: 0,9 → 90; пять рисков по 0,5 → ≈ 69.
    """
    p = 1.0
    for i, w in enumerate(sorted(weights, reverse=True)):
        p *= 1 - w * (decay ** i)
    return 1 - p


def score_contributions(weights: Sequence[float], decay: float) -> List[float]:
    """Вклад каждого фактора в балл: ``балл − балл без фактора``, пунктов (0–100, одна десятая).

    Из-за затухания вклады не складываются в балл: без главного риска его место занимает следующий.

    Args:
        weights: Веса факторов (уровень × уверенность × множители).
        decay: Затухание :func:`decayed_or`.

    Returns:
        List[float]: Вклады в порядке ``weights``.
    """
    ws = list(weights)
    total = 100 * decayed_or(ws, decay)
    return [round(total - 100 * decayed_or(ws[:i] + ws[i + 1:], decay), 1) for i in range(len(ws))]


def money(v: Optional[float]) -> str:
    """Сумма с пробелами между разрядами: 5 684 136,00."""
    return f"{v:,.2f}".replace(",", " ").replace(".", ",") if v is not None else "—"


def zone(score: Optional[float], zones: Tuple[int, int] = (40, 70)) -> Optional[str]:
    """Зона балла: ``green`` / ``yellow`` / ``red``."""
    if score is None:
        return None
    return "green" if score < zones[0] else "yellow" if score < zones[1] else "red"


def profile(risks: Sequence[Dict[str, Any]], previous_score: Optional[float] = None, confirmed: Iterable[str] = (),
            confirmed_weight: float = 1.5, zones: Tuple[int, int] = (40, 70), decay: float = 0.5,
            ai_weight: float = 0.6) -> Dict[str, Any]:
    """Балл 0–100 «шумовым ИЛИ» с затуханием (:func:`decayed_or`), компоненты по категориям, зона, изменение и
    главные факторы. Риски, найденные только моделью и не подтверждённые аналитиком, весят ``ai_weight``.

    Args:
        risks: Сводные риски.
        previous_score: Прошлый балл (из текущего ``ai_analysis``).
        confirmed: Коды, подтверждённые аналитиком.
        confirmed_weight: Множитель подтверждённых.
        zones: Пороги зон.

    Каждому риску ставится ``score_contribution`` — вклад в балл, пунктов: насколько балл упадёт без этого риска
    (:func:`score_contributions`).

    Returns:
        Dict[str, Any]: ``score``, ``zone``, ``delta``, ``previous_score``, ``components``, ``top_factors``.
    """
    confirmed = set(confirmed)
    weights = {id(r): _weight(r, confirmed, confirmed_weight, ai_weight) for r in risks}
    for r, c in zip(risks, score_contributions([weights[id(r)] for r in risks], decay)):
        r["score_contribution"] = c
    by_cat: Dict[str, List[float]] = {}
    for r in risks:
        by_cat.setdefault(risk_catalog.category(r.get("rule_id", "")), []).append(weights[id(r)])
    comps = {cat: decayed_or(ws, decay) for cat, ws in by_cat.items()}
    score = round(100 * decayed_or(weights.values(), decay), 1)
    top = sorted(risks, key=lambda r: weights[id(r)], reverse=True)[:5]
    return {
        "score": score, "zone": zone(score, zones),
        "previous_score": previous_score,
        "delta": round(score - previous_score, 1) if previous_score is not None else None,
        "components": {k: round(100 * v, 1) for k, v in sorted(comps.items())},
        "top_factors": [{"rule_id": r["rule_id"], "title": r.get("title"), "level": r.get("level"),
                         "confidence": r.get("confidence"), "confirmed": r["rule_id"] in confirmed,
                         "sources": r.get("sources"),
                         **({"rule_check": r["rule_check"].get("status")} if r.get("rule_check") else {}),
                         "refs": list(dict.fromkeys(e.get("src") for e in r.get("evidence") or [] if e.get("src")))[:5]}
                        for r in top],
    }


def _dated_exclusions(values: Optional[Dict[str, Any]], p: Dict[str, Any]) -> Tuple[List[str], ...]:
    """Часть отпечатка: исключения по полям паспорта с периодом действия (пусто — отпечаток прежний; 10.12.2026)."""
    from risk_monitoring.rule_exclusions import dated_data_exclusions

    dated = dated_data_exclusions(values, p)
    return (dated,) if dated else ()


def input_hash(*parts: Any) -> str:
    """Хэш входных данных анализа: если он не изменился, закупку не пересчитываем."""
    raw = json.dumps(parts, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def default_resume(p: Dict[str, Any], prof: Dict[str, Any], risks: Sequence[Dict[str, Any]],
                   events: Sequence[Dict[str, Any]]) -> str:
    """Резюме закупки шаблоном (без модели)."""
    from risk_monitoring.purchase_status import STAGE_NAMES as stage_names

    parts = [f"Закупка № {p.get('purchase_number')} ({p.get('law')}), «{(p.get('subject') or '')[:150]}»; "
             f"стадия: {stage_names.get(p.get('stage'), p.get('stage'))}."]
    for key, fl in (p.get("flags") or {}).items():
        since = fl.get("since") or fl.get("last")
        parts.append(f"{fl.get('title') or key}" + (f" (с {since})" if since else "") + ".")
    if p.get("nmck"):
        parts.append(f"НМЦК {money(p['nmck'])} руб"
                     + (f", цена контракта {money(p['contract_price'])} руб" if p.get("contract_price") else "")
                     + (f" (снижение {p['price_reduction_pct']} %)" if p.get("price_reduction_pct") else "") + ".")
    parts.append(f"Балл риска {prof['score']} ({ {'green': 'зелёная', 'yellow': 'жёлтая', 'red': 'красная'}.get(prof['zone'], '') } зона)"
                 + (f", изменение {prof['delta']:+}" if prof.get("delta") else "") + ".")
    from risk_monitoring import text_format

    tail = (f"Последнее событие: {events[0].get('title')} ({str(events[0].get('event_at') or '')[:10]})."
            if events else "")
    # абзацы и список — в формате заключений ИИ (text_format)
    return text_format.compose(" ".join(parts), [str(r.get('title') or r['rule_id']) for r in risks[:3]], tail,
                               intro="Основные факторы:")


def favourite_supplier(p: Dict[str, Any], counts: Optional[Dict[str, int]], settings: Any) -> Optional[Dict[str, Any]]:
    """Доля поставщика закупки среди контрактов её заказчика за период и признак «любимого поставщика».

    «Любимый поставщик» — поставщик закупки является крупнейшим у заказчика, у него не меньше 3 контрактов и доля
    не меньше ``CUSTOMER_TOP_SUPPLIER_SHARE`` при не менее ``ORG_MIN_CONTRACTS`` контрактах заказчика.

    Args:
        p: Паспорт закупки.
        counts: ``ИНН поставщика → число контрактов заказчика за период`` (все строки заказчика по годам).
        settings: Пороги.

    Returns:
        Optional[Dict[str, Any]]: ``total``, ``supplier_contracts``, ``share``, ``rank``, ``favourite`` или ``None``.
    """
    inn = str((p.get("supplier") or {}).get("inn") or "").strip()
    if not inn or not counts:
        return None
    total = sum(counts.values())
    mine = int(counts.get(inn, 0))
    rank = 1 + sum(1 for k, v in counts.items() if k != inn and v > mine)
    share = round(mine / total, 3) if total else None
    favourite = bool(total >= settings.ORG_MIN_CONTRACTS and mine >= 3 and rank == 1
                     and (share or 0) >= settings.CUSTOMER_TOP_SUPPLIER_SHARE)
    return {"total": total, "supplier_contracts": mine, "share": share, "rank": rank, "suppliers": len(counts),
            "months": settings.ORG_PERIOD_MONTHS, "favourite": favourite}


def favourite_risks(p: Dict[str, Any], fav: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """BEH-006 «любимый поставщик» на уровне закупки."""
    if not fav or not fav.get("favourite"):
        return []
    sup = p.get("supplier") or {}
    return [{"rule_id": "BEH-006", "title": risk_catalog.title("BEH-006"),
             "description": f"Поставщик {sup.get('name') or sup.get('inn')} — крупнейший у заказчика: "
                            f"{fav['supplier_contracts']} из {fav['total']} контрактов за {fav['months']} мес. "
                            f"({round(100 * fav['share'])} %)",
             "level": 0.5, "confidence": 0.8, "law": None,
             "evidence": [{"src": f"customer:{(p.get('customer') or {}).get('inn')}", "supplier_inn": sup.get("inn"),
                           "supplier_contracts": fav["supplier_contracts"], "total": fav["total"], "share": fav["share"]}],
             "verification_needed": ["Проверить конкуренцию в закупках, где побеждает этот поставщик, и связи сторон"],
             "source": "aggregate"}]


def stored_registry(ai: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Совпадения с реестром 19.28 из ``ai_analysis`` закупки — и нового формата (список), и прежнего
    (``{"checked", "matches", "rnp"}``, результаты до 23.10.2026)."""
    reg = (ai or {}).get("registry")
    if isinstance(reg, dict):
        return list(reg.get("matches") or [])
    return list(reg or [])


def normalize_registry(ai: Dict[str, Any]) -> Dict[str, Any]:
    """Приводит ``registry`` сохранённого результата к формату API (список совпадений); ``checked`` и ``rnp``
    переносит в ``registry_checked`` и ``rnp``. Меняет ``ai`` на месте и возвращает его."""
    reg = (ai or {}).get("registry") if isinstance(ai, dict) else None
    if isinstance(reg, dict):
        ai["registry"] = list(reg.get("matches") or [])
        ai.setdefault("registry_checked", bool(reg.get("checked")))
        ai.setdefault("rnp", list(reg.get("rnp") or []))
    return ai


def build_contract_analysis(*, card: Dict[str, Any], files: Sequence[Dict[str, Any]], xmls: Sequence[Dict[str, Any]],
                            values: Optional[Dict[str, Any]], black: Sequence[Dict[str, Any]],
                            statuses: Dict[Tuple[int, str], int], previous_score: Optional[float] = None,
                            settings: Any = None, supplier_counts: Optional[Dict[str, int]] = None,
                            rnp: Sequence[Dict[str, Any]] = (),
                            checks: Sequence[Dict[str, Any]] = (), on: Optional[date] = None,
                            bids: Sequence[Dict[str, Any]] = (),
                            clause: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Собирает ``ai_analysis`` закупки/контракта без модели (резюме добавляет анализатор).

    Args:
        card: Карточка (``id``, ``number``, ``fz_type``, ``organisation_id``, ``dataset``).
        files: Файлы закупки с кратким результатом анализа.
        xmls: XML закупки с событиями и рисками.
        values: Значения правил внешней системы.
        black: Записи реестра 19.28 по ИНН поставщика.
        statuses: Статусы рисков файлов у аналитика.
        supplier_counts: Контракты заказчика за период по ИНН поставщиков (для BEH-006); ``None`` — не проверять.
        rnp: Записи РНП по ИНН поставщика (``risk_monitoring_rnp_entries``) → REG-002.
        checks: Внеплановые проверки контрольных органов (``control_checks.normalize``) → PROC-008, если закупка в
            списке проверки с нарушениями.
        previous_score: Прошлый балл.
        settings: Модуль ``configs.settings`` (пороги).
        bids: Строки ``rm_bids`` закупки (заявки итогового протокола, уклонившийся) → блок ``collusion`` и BEH-005
            «подставные предложения» (в балле — только при ``COLLUSION_IN_SCORE``), 10.12.2026.
        on: Дата оценки (анализ на дату, :mod:`risk_monitoring.as_of`): «сегодня» для исполнения и реестров, если
            даты контракта нет. ``None`` — сегодня, как в обычном анализе.

    Returns:
        Dict[str, Any]: ``passport``, ``package``, ``registry``, ``events``, ``risks``, ``profile``, ``total_risk``,
        ``input_hash`` (служебный, переносится в ``pipeline``).
    """
    if settings is None:
        from configs import settings
    dataset = as_json(card.get("dataset")) or {}
    p = build_passport(card, dataset, files, xmls)
    fz = p["fz"]
    comp = completeness(p, files)
    cons = consistency(p, files, settings.CONSISTENCY_TOLERANCE, contract_modified(p, xmls),
                       other_contract_files(p, files, xmls))
    matches = registry_matches(black, p["supplier"], as_date(p["dates"]["contract"]) or on)
    rnp_found = rnp_matches(rnp, p["supplier"], as_date(p["dates"]["contract"]) or on)
    # наложенные состояния — с проверками контрольных органов и РНП (их нет при сборке паспорта)
    from risk_monitoring import purchase_status

    p["flags"] = purchase_status.flags(xmls, p["stage"], checks, p.get("purchase_number"), rnp_found)
    dropped: List[Dict[str, Any]] = []
    f_risks, confirmed = file_risks(files, statuses, dropped)
    f_risks = drop_security_within_law(f_risks, p, confirmed, dropped)
    f_risks = drop_fine_by_scale(f_risks, confirmed, dropped)
    file_ids = {int(f["id"]) for f in files if f.get("id") is not None}
    rejected = {code for (fid, code), st in statuses.items() if st == REJECTED_STATUS and fid in file_ids}
    f_risks = drop_rule_covered(f_risks, values, confirmed, fz, getattr(settings, "RULE_SUSPECT_INDICATORS", ()),
                                dropped)
    fav = favourite_supplier(p, supplier_counts, settings)
    from risk_monitoring import control_checks, purchase_profiles

    execution = purchase_profiles.execution_profile(dataset, on, acceptance_from_xml(xmls, on))
    # признаки сговора по заявкам итогового протокола (collusion.py, 10.12.2026); на дату — протоколы до неё
    from risk_monitoring import collusion

    coll = collusion.purchase_signals(bids, p.get("nmck"), (p.get("supplier") or {}).get("inn"), settings, on)
    cover = [collusion.cover_risk(coll["cover"], coll["bids"])] if coll.get("cover") else []
    if cover and not getattr(settings, "COLLUSION_IN_SCORE", False):
        _not_counted(dropped, cover[0], "collusion_calibration")
        cover = []
    risks = passport.merge_risks(
        cover, rule_values_risks(values), f_risks, event_risks(xmls), registry_risks(matches), rnp_risks(rnp_found), dataset_risks(p),
        favourite_risks(p, fav), purchase_profiles.execution_risks(execution, settings),
        control_checks.check_risks(checks, p.get("purchase_number"), (p.get("customer") or {}).get("inn"), settings),
        consistency_risks(cons), completeness_risks(comp, settings.COMPLETENESS_RISK),
        clause_risks(clause, p, settings), fz=fz)
    risks = drop_same_quote(risks, confirmed, dropped)
    risks = drop_model_only(risks, confirmed, dropped)
    prof = profile(risks, previous_score, confirmed, settings.CONFIRMED_WEIGHT, tuple(settings.SCORE_ZONES),
                   settings.SCORE_DECAY, settings.AI_UNCONFIRMED_WEIGHT)
    forms = print_forms_by_xml(files)
    events = events_feed(xmls, print_forms=forms)
    from risk_monitoring import registry_1928

    # включение поставщика в реестр 19.28 после заключения контракта — событие ленты (17.12.2026)
    reg_events = registry_1928.contract_events(black, p["supplier"].get("inn"), as_date(p["dates"]["contract"]))
    if reg_events:
        events = sorted(events + reg_events, key=lambda e: str(e.get("event_at") or ""), reverse=True)
    if coll and isinstance(coll.get("bids"), dict) and coll["bids"].get("xml_id"):
        # печатная форма протокола заявок — ссылка из блока «Заявки» на паспорт документа (16.12.2026)
        coll["bids"].update(bids_print_form(coll["bids"], xmls, forms))
    files_brief = [{"file_id": f.get("id"), "file_name": f.get("file_name"), "detected_type": f.get("detected_type"),
                    "total_doc_risk": num(f.get("total_doc_risk")), "analyzed": f.get("rm_status") == "completed",
                    "superseded": bool(f.get("superseded_by")), "source": f.get("source")} for f in files]
    return {
        "passport": p,
        "package": {"completeness": comp, "consistency": cons, "files": files_brief,
                    "files_analyzed": sum(1 for f in files_brief if f["analyzed"]), "files_total": len(files_brief)},
        # API: registry — список совпадений с реестром 19.28 (у каждого black_list_id), 422 от 23.10.2026;
        # признак проверки и РНП — отдельными полями
        "registry": [{"black_list_id": m.get("id"), "deal_number": m.get("deal_number"),
                      "date_begin": str(m.get("date_begin"))[:10], "name": m.get("name")} for m in matches],
        "registry_checked": bool(p["supplier"].get("inn")),
        "rnp": [{"rnp_entry_id": m.get("id"), "reg_number": m.get("reg_number"), "fz": m.get("fz"),
                 "published_at": str(m.get("published_at") or "")[:10],
                 "planned_exclusion_date": str(m.get("planned_exclusion_date") or "")[:10] or None}
                for m in rnp_found],
        "customer_supplier": fav,
        # профиль исполнения контракта (purchase_profiles.execution_profile)
        "execution": execution,
        # внеплановые проверки, в список закупок которых входит закупка
        "control_checks": [{"number": c["number"], "date": c["date"], "result": c["result"],
                            "prescription": c["prescription"], "subjects": [x.get("name") for x in c["subjects"][:2]]}
                           for c in checks if p.get("purchase_number") and str(p["purchase_number"]) in c["purchases"]],
        "events": events,
        # заявки итогового протокола и признаки сговора (без ИНН проигравших — их нет в открытом протоколе)
        "collusion": ({**coll, "summary": collusion.summary_row(coll),
                       "in_score": bool(getattr(settings, "COLLUSION_IN_SCORE", False))} if coll else None),
        "risks": risks,
        # строки рисков документов, которые сервис не учёл в балле, с причиной (05.11.2026)
        "not_in_score": not_in_score(dropped, risks),
        "total_risk": passport.total_risk(risks),
        "profile": prof,
        "confirmed_codes": sorted(confirmed),
        "rejected_codes": sorted(rejected),
        "input_hash": input_hash(p, [(r["rule_id"], r.get("level"), r.get("confidence")) for r in risks],
                                 # событие реестра 19.28 без XML — по id записи реестра (17.12.2026)
                                 [e.get("xml_id") or f"reg:{e.get('black_list_id')}" for e in events],
                                 sorted(confirmed), RESULT_FORMAT,
                                 *_dated_exclusions(values, p),
                                 *([c] if (c := collusion.hash_part(coll)) else [])),
    }
