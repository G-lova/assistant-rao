"""Ежедневный прогон риск-мониторинга за дату выгрузки ЕИС (S0–S4) и сводка.

Этапы (каждый сам пропускает уже проанализированное — повторный прогон за ту же дату дешёвый):

* **S0 охват** — XML ЕИС архивов с ``exact_date = D`` (``queries/rm/daily_xml.sql``); их предыдущие версии и файлы
  — пакетно по выбранным XML;
* **S1b файлы** — ещё не проанализированные файлы этих XML (вложения, печатные формы) — ``AIFileAnalyzer``;
* **S1a события** — XML как события — ``XmlEventAnalyzer`` (с результатами файлов);
* **S2–S3a закупки** — затронутые закупки/контракты — ``ContractAnalyzer`` (документы уже проанализированы выше);
* **S3b заказчики** — заказчики затронутых закупок — ``OrgAnalyzer``;
* **S4 сводка** — по закупкам системы: зоны, попавшие в красную зону, рост балла, важные события, реестр 19.28 и
  резюме (модель пересказывает готовые факты; без модели — шаблон).

Заказчик системы — Минобрнауки: все организации ``risk_monitoring_organisations`` (кроме поставщиков,
``is_external = 1``) — подведомственные, любая их закупка анализируется. ``monitoring = 1`` — организации с текущими
задачами мониторинга: в сводке выделяются, охват ими не ограничивается (``DAILY_MONITORED_ONLY = False``).

Сводка хранится у нас (``ai_rm_results``, ``kind = daily``, ``external_id = ГГГГММДД``) и пишется во внешнюю БД —
``risk_monitoring_daily_runs`` (``POST /api/risk-monitoring/daily-runs``, ТЗ 09.10.2026; ``DAILY_RUNS_PUSH_ENABLED``).
Отдаётся и ``GET /risk-monitoring/daily/{date}``.

Сбой этапа не останавливает прогон: этап получает ``status = failed``, следующие работают с тем, что есть.
"""
import asyncio
import json
import re
import time
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence

from configs.config import Config
from configs.logger import get_logger
from configs import settings
from risk_monitoring import passport, progress, rm_sql, text_format
from risk_monitoring.contract_analyzer import _none
from risk_monitoring.contract_package import stored_registry

logger = get_logger(__name__)

# Версия правил охвата и сводки: готовая сводка прежней версии считается устаревшей, и прогон за дату выполняется
# повторно без force (документы повторно не анализируются — только недостающее, отложенное и сводка).
# rm-daily-2 (23.10.2026): охват — все закупки системы, а не только monitoring = 1
# rm-daily-3 (23.10.2026): события XML без привязки к закупкам системы не входят в сводку; красная зона — в фактах
# rm-daily-4 (28.10.2026): события риска, приоритет проверки, индекс доверия
SCHEMA_VERSION = "rm-daily-4"
PROMPT_VERSION = "daily-resume-6"
KIND = "daily"
STAGES = ("files", "xml", "contracts", "customers", "suppliers", "summary")
# этапы после документов, ограниченные пределом прогона (settings.DAILY_STAGES_DEADLINE_SEC)
TIMED_STAGES = ("contracts", "customers", "suppliers")
RED = "red"
# «Выполняется» дольше этого — прогон считается оборванным (пересборка, падение воркера), его можно запустить заново
# Пульс идущего прогона: отметка «выполняется» обновляется у нас каждые HEARTBEAT_SECONDS; без обновления дольше
# RUNNING_STALE_SECONDS прогон считается оборванным (пересборка контейнера, падение воркера) — новый запуск за ту же
# дату не блокируется (раньше отметка без пульса блокировала повтор на 4 часа, 21.10.2026)
HEARTBEAT_SECONDS = 120
RUNNING_STALE_SECONDS = 10 * 60
DAILY_LOW_CONFIDENCE_TOP = 10      # среди скольких первых по приоритету отмечать низкое доверие

# Подсказка модели к фактам (раньше стояла в самом факте «Требуют внимания» и попадала в текст сводки шаблоном,
# 24.11.2026): пункты внимания перечислены не все
RESUME_NOTE = ("В факте «Требуют внимания» — точные числа по видам; пункты «Внимание: …» ниже перечислены не все — "
               "называй числа из факта, а не считай пункты.")

RESUME_SYSTEM = (
    "Ты — аналитик риск-мониторинга госзакупок организаций, подведомственных Минобрнауки России. Тебе дан список "
    "фактов ежедневной сводки за дату выгрузки ЕИС. Заказчиков с текущими задачами мониторинга упоминай особо. "
    "Напиши сводку для руководителя: до 8 предложений, по-русски, без вступлений — что "
    "пришло за сутки, что требует внимания в первую очередь (назови закупки и заказчиков из фактов), что проверить. "
    "Используй только эти факты: не добавляй цифр и выводов, которых в них нет. Если внимания ничего не требует — "
    "напиши «Ничего не требует внимания.» Пиши грамотно, без двойного отрицания. Не используй коды рисков и правил (вида DOC-002, FIN-004, BEH-005, pz_p1) — называй риски словами, понятными заказчику. " + text_format.instruction())


def key_date(key: int) -> str:
    """Дата выгрузки по id сводки: ``ГГГГММДД`` → ``ГГГГ-ММ-ДД``."""
    k = str(int(key))
    return f"{k[:4]}-{k[4:6]}-{k[6:8]}"


def run_key(d: str) -> int:
    """id сводки в ``ai_rm_results``: дата ``ГГГГ-ММ-ДД`` → ``ГГГГММДД``."""
    return int(parse_date(d).strftime("%Y%m%d"))


def parse_date(d: Any) -> date:
    """Дата выгрузки из строки ``ГГГГ-ММ-ДД`` (или ``date`` / ``datetime``).

    Raises:
        ValueError: Строка не в формате ``ГГГГ-ММ-ДД``.
    """
    if isinstance(d, datetime):
        return d.date()
    if isinstance(d, date):
        return d
    return datetime.strptime(str(d)[:10], "%Y-%m-%d").date()


def _num(v: Any) -> Optional[float]:
    """Число или ``None``."""
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


# Названия для заказчика там, где название каталога — профессиональный жаргон (аналитика организаций)
PLAIN_NAMES = {
    "BEH-001": "низкая конкуренция в закупках (одна заявка или единственный поставщик)",
    "BEH-002": "расторжения или систематический демпинг у поставщика",
    "BEH-005": "контракты сосредоточены у немногих поставщиков",
    "BEH-006": "большая доля контрактов у одного поставщика",
    "HIST-001": "одни и те же риски повторяются в закупках",
    "REG-001": "поставщик в реестре лиц, привлечённых по ст. 19.28 КоАП РФ",
    "REG-002": "поставщик в реестре недобросовестных поставщиков",
}


def risk_names(codes: Sequence[str]) -> str:
    """Названия рисков по каталогу вместо кодов: сводку читает заказчик («BEH-005» → «Аномальное распределение
    результатов»)."""
    from risk_monitoring import composite_risks, risk_catalog

    composite = composite_risks.titles()
    names = []
    for c in codes or []:
        t = PLAIN_NAMES.get(c) or composite.get(c) or risk_catalog.title(c) or "признак риска"
        if t not in names:
            names.append(t[:1].lower() + t[1:] if t[:2] != t[:2].upper() else t)
    return ", ".join(names)


def _sc(v: Optional[float]) -> str:
    """Балл без лишних нулей: 75.0 → «75», 66.5 → «66,5»."""
    return "—" if v is None else f"{v:g}".replace(".", ",")


def first_scored(item: Dict[str, Any]) -> bool:
    """Закупка пересчитана, прошлый балл 0, а новый — нет: первая оценка по документам, а не рост балла."""
    return bool(item.get("changed")) and item.get("previous_score") == 0 and bool(item.get("score"))


def event_date_note(event_at: Any, export_date: str, days: int = 7) -> str:
    """« (событие от ДД.ММ.ГГГГ)», если событие старше выгрузки больше чем на ``days`` дней: поздно выгруженное
    допсоглашение от 14.01 в сводке за 24.11 читалось как вчерашнее (24.11.2026)."""
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", str(event_at or ""))
    if not m:
        return ""
    try:
        gap = (date.fromisoformat(str(export_date)[:10]) - date(int(m[1]), int(m[2]), int(m[3]))).days
    except ValueError:
        return ""
    return f" (событие от {m[3]}.{m[2]}.{m[1]})" if gap > days else ""


def short_org_name(name: Any) -> Optional[str]:
    """Одно название организации вместо перечня вариантов из справочника.

    В ``risk_monitoring_organisations.short_name`` встречаются все варианты названия через «;» или «,»: «ФИЦ КНЦ
    СО РАН; КНЦ СО РАН», «ИРНИТУ, ФГБОУ ВО "ИРНИТУ", "ИРКУТСКИЙ ПОЛИТЕХ"» — в сводке они читались как перечень
    заказчиков (24.11.2026). Берётся первый вариант; запятая внутри кавычек («ООО "Ромашка, Плюс"») — не разделитель,
    а запятая — разделитель, только если все части похожи на варианты (в кавычках или прописными, до 80 символов), а не
    на части полного названия («…учреждение науки Институт химии, физики…»).
    """
    if not name:
        return None
    text = str(name).strip()
    seps = ";" if ";" in text else ";,"
    parts, buf, in_quotes, guill = [], "", False, 0
    for ch in text:
        if ch == '"':
            in_quotes = not in_quotes
        elif ch in "«“":
            guill += 1
        elif ch in "»”":
            guill = max(0, guill - 1)
        if ch in seps and not in_quotes and not guill:
            parts.append(buf.strip())
            buf = ""
        else:
            buf += ch
    parts.append(buf.strip())
    parts = [x for x in parts if x]
    def variant(x: str) -> bool:
        """Похоже на вариант названия из справочника: в кавычках или прописными (не часть полного названия)."""
        letters = [c for c in x if c.isalpha()]
        upper = sum(1 for c in letters if c.isupper()) / len(letters) if letters else 0
        return len(x) <= 80 and ('"' in x or "«" in x or upper >= 0.7)

    if len(parts) < 2 or (seps == ";," and not all(variant(x) for x in parts)):
        return text
    return parts[0]


def contract_item(card: Dict[str, Any], ai: Dict[str, Any], changed: bool) -> Dict[str, Any]:
    """Закупка для сводки: номер, заказчик, предмет, балл, зона, изменение балла, главные риски.

    Args:
        card: Строка ``daily_cards.sql``.
        ai: ``ai_analysis`` закупки.
        changed: Закупка пересчитана в этом прогоне (иначе ``delta`` относится к прошлому пересчёту и не показывается).
    """
    prof = ai.get("profile") or {}
    pas = ai.get("passport") or {}
    subject = pas.get("subject") or card.get("subject") or ""
    return {
        "card_id": int(card["id"]),
        "purchase_number": pas.get("purchase_number") or card.get("number"),
        "contract_number": pas.get("contract_number"),
        "customer": short_org_name(card.get("customer_name") or (pas.get("customer") or {}).get("name")),
        "organisation_id": card.get("organisation_id"),
        "customer_inn": (pas.get("customer") or {}).get("inn"),
        "customer_kpp": (pas.get("customer") or {}).get("kpp"),
        "monitoring": monitored(card),
        "subject": subject[:200],
        "score": _num(prof.get("score")),
        "zone": prof.get("zone"),
        "previous_score": _num(prof.get("previous_score")) if changed else None,
        "delta": _num(prof.get("delta")) if changed else None,
        "changed": changed,
        "top": [{"rule_id": f.get("rule_id"), "title": f.get("title")} for f in (prof.get("top_factors") or [])[:3]],
        "registry_1928": bool(stored_registry(ai)),
        "priority": _num((ai.get("priority") or {}).get("score")),
        "priority_reasons": (ai.get("priority") or {}).get("reasons") or [],
        "confidence": _num((ai.get("confidence") or {}).get("score")),
        "composite": [c.get("rule_id") for c in ai.get("composite_risks") or [] if c.get("rule_id")],
        "plan_passed_open": bool((ai.get("execution") or {}).get("plan_passed_open")),
        # события риска (концепция 11.7) — только если закупка пересчитана в этом прогоне
        "risk_changes": [{k: c.get(k) for k in ("code", "rule_id", "risk_title")}
                         for c in (ai.get("risk_changes") or [])] if changed else [],
    }


def event_item(xml_id: int, card: Optional[Dict[str, Any]], ai: Dict[str, Any]) -> Dict[str, Any]:
    """Событие XML для сводки: тип, важность, закупка, резюме, риски."""
    ev = ai.get("event") or {}
    return {
        "xml_id": int(xml_id),
        "card_id": int(card["id"]) if card else None,
        "purchase_number": (card or {}).get("number"),
        "customer": short_org_name((card or {}).get("customer_name")),
        "monitoring": monitored(card) if card else False,
        "code": ev.get("code"),
        "title": ev.get("title"),
        "importance": ev.get("importance"),
        "event_at": ev.get("event_at"),
        "resume": str(ai.get("resume") or "")[:500],
        "risks": [r.get("rule_id") for r in ai.get("risks") or [] if r.get("rule_id")],
    }


def supplier_rows(cards: Dict[int, Dict[str, Any]], monitored_only: bool = True) -> List[Dict[str, Any]]:
    """Поставщики закупок прогона (юридические лица: ИНН 10 цифр, КПП 9 — так их принимает API организаций).

    Args:
        cards: ``card_id →`` строка ``daily_cards.sql`` (``supplier_inn``, ``supplier_kpp``, ``supplier_name``).
        monitored_only: Только закупки заказчиков с задачами мониторинга (``monitoring = 1``).

    Returns:
        List[Dict[str, Any]]: ``inn``, ``kpp``, ``name``, ``short_name`` без повторов.
    """
    out: Dict[tuple, Dict[str, Any]] = {}
    for c in cards.values():
        if monitored_only and not monitored(c):
            continue
        inn, kpp = str(c.get("supplier_inn") or "").strip(), str(c.get("supplier_kpp") or "").strip()
        name = c.get("supplier_full_name") or c.get("supplier_name")
        if inn.isdigit() and len(inn) == 10 and kpp.isdigit() and len(kpp) == 9 and name:
            out.setdefault((inn, kpp), {"inn": inn, "kpp": kpp, "name": str(name), "short_name": c.get("supplier_name")})
    return list(out.values())


def monitored(card: Dict[str, Any]) -> bool:
    """У заказчика закупки текущие задачи мониторинга (``monitoring = 1``; из MySQL приходит 1, 1.0, "1" или
    ``True``). Это не граница охвата: анализируются закупки всех организаций системы."""
    try:
        return float(card.get("monitoring")) == 1
    except (TypeError, ValueError):
        return str(card.get("monitoring")).lower() == "true"


def choose_scope(total: int, cfg: Any = settings) -> str:
    """Охват анализа за дату: ``all`` — все XML; ``own`` — только XML, привязанные к закупкам системы
    (настройкой ``DAILY_SCOPE``); ``own_auto`` — XML больше ``DAILY_ALL_MAX_XML`` (массовая загрузка:
    2026-07-03 — 21 907 XML в 457 архивах при обычных 100–4000), анализ всех не уложится в сутки.

    Args:
        total: XML за дату.
        cfg: Настройки.

    Returns:
        str: ``all`` / ``own`` / ``own_auto``.
    """
    if cfg.DAILY_SCOPE in ("own", "monitored"):   # "monitored" — прежнее имя
        return "own"
    limit = getattr(cfg, "DAILY_ALL_MAX_XML", None)
    return "own_auto" if limit and total > limit else "all"


def _stage_states(stages: Dict[str, Any]) -> Dict[str, Any]:
    """Этапы для ``risk_monitoring_daily_runs.stages``: статус, длительность и счётчики без текста ошибок."""
    return {k: {kk: vv for kk, vv in (v or {}).items() if kk != "error"} for k, v in (stages or {}).items()}


def slim_event(ai: Dict[str, Any]) -> Dict[str, Any]:
    """Из ``ai_analysis`` события — только то, что нужно сводке (за день бывают десятки тысяч событий)."""
    return {"event": ai.get("event"), "resume": str(ai.get("resume") or "")[:500], "link": ai.get("link"),
            "risks": [{"rule_id": r.get("rule_id")} for r in ai.get("risks") or [] if r.get("rule_id")]}


def slim_file(ai: Dict[str, Any]) -> Dict[str, Any]:
    """Из ``ai_analysis`` файла — только то, что нужно событиям (тип, резюме, риск документа)."""
    return {"doc_type": {"detected_type": (ai.get("doc_type") or {}).get("detected_type")}, "resume": ai.get("resume"),
            "total_doc_risk": ai.get("total_doc_risk")}


def _add_counts(acc: Dict[str, Any], counts: Dict[str, Any]) -> None:
    """Складывает счётчики пачек (списки ошибок записи — без повторов, не больше трёх)."""
    for k, v in counts.items():
        if isinstance(v, list):
            acc[k] = list(dict.fromkeys((acc.get(k) or []) + v))[:3]
        else:
            acc[k] = acc.get(k, 0) + v


def _importance_rank(v: Optional[str]) -> int:
    """Ранг важности события (``low`` → 0 … ``critical`` → 3)."""
    from risk_monitoring.risk_catalog import IMPORTANCE_ORDER

    return IMPORTANCE_ORDER.index(v) if v in IMPORTANCE_ORDER else -1


def build_summary(*, export_date: str, environment: str, cards: Dict[int, Dict[str, Any]],
                  contracts: Dict[int, Dict[str, Any]], changed: Iterable[int], events: Dict[int, Dict[str, Any]],
                  xml_cards: Dict[int, Optional[int]], customers: Sequence[Dict[str, Any]], scope: Dict[str, Any],
                  stages: Dict[str, Any], cfg: Any = settings,
                  suppliers: Sequence[Dict[str, Any]] = ()) -> Dict[str, Any]:
    """Собирает сводку за дату без модели (резюме добавляет :class:`DailyRun`).

    Args:
        export_date: Дата выгрузки ``ГГГГ-ММ-ДД``.
        environment: Окружение.
        cards: ``card_id →`` строка ``daily_cards.sql`` (заказчик, ``monitoring``).
        contracts: ``card_id → ai_analysis`` закупки.
        changed: Закупки, пересчитанные в этом прогоне.
        events: ``xml_id → ai_analysis`` события.
        xml_cards: ``xml_id → card_id``.
        customers: Результаты ``OrgAnalyzer`` по заказчикам затронутых закупок.
        suppliers: Результаты ``OrgAnalyzer`` по поставщикам их закупок (роль поставщика).
        scope: Счётчики охвата.
        stages: Состояние этапов.
        cfg: Настройки (``DAILY_*``, ``SCORE_ZONES``).

    Returns:
        Dict[str, Any]: ``scope``, ``stages``, ``contracts``, ``events``, ``customers``, ``attention``.
    """
    changed = set(changed)
    watched = {cid for cid, c in cards.items() if not cfg.DAILY_MONITORED_ONLY or monitored(c)}
    items = [contract_item(cards[cid], ai, cid in changed) for cid, ai in contracts.items() if cid in watched and cid in cards]
    by_zone = {z: sum(1 for i in items if i["zone"] == z) for z in ("green", "yellow", "red")}
    red_line = cfg.SCORE_ZONES[1]
    became_red = [i for i in items if i["zone"] == RED and i["changed"]
                  and (i["previous_score"] is None or i["previous_score"] < red_line)]
    # прошлый балл 0 — закупка раньше оценивалась без документов (только карточка); «балл вырос на 63,1 — до 63,1»
    # — это первая оценка по документам, а не рост (24.11.2026: такие шли в «резкий рост балла»)
    first = sorted([i for i in items if (i["delta"] or 0) >= cfg.DAILY_SCORE_JUMP and first_scored(i)],
                   key=lambda i: -(i["score"] or 0))
    jumps = sorted([i for i in items if (i["delta"] or 0) >= cfg.DAILY_SCORE_JUMP and not first_scored(i)],
                   key=lambda i: -(i["delta"] or 0))
    red = sorted([i for i in items if i["zone"] == RED], key=lambda i: -(i["score"] or 0))
    registry = [i for i in items if i["registry_1928"]]

    ev_items = [event_item(xid, cards.get(xml_cards.get(xid)) if xml_cards.get(xid) else None, ai)
                for xid, ai in events.items()
                # только события закупок системы: XML без привязки (документы других заказчиков из региональных
                # архивов ЕИС) в сводку не входят (02.07.2026: 2965 из 2973 XML — «внимание» из чужих событий)
                if xml_cards.get(xid) in watched]
    by_code: Dict[str, int] = {}
    for e in ev_items:
        key = e["title"] or e["code"] or "неизвестно"
        by_code[key] = by_code.get(key, 0) + 1
    important = sorted([e for e in ev_items if e["importance"] in cfg.DAILY_EVENT_IMPORTANCE or e["risks"]],
                       key=lambda e: (-_importance_rank(e["importance"]), -len(e["risks"]), e["xml_id"]))

    attention: List[Dict[str, Any]] = []
    seen = set()

    def add(kind: str, item: Dict[str, Any], text: str) -> None:
        """Пункт «внимания» без повторов по закупке и виду."""
        key = (kind, item.get("card_id"), item.get("xml_id"))
        if key not in seen:
            seen.add(key)
            attention.append({"kind": kind, "card_id": item.get("card_id"), "xml_id": item.get("xml_id"),
                              "purchase_number": item.get("purchase_number"), "customer": item.get("customer"),
                              "monitoring": bool(item.get("monitoring")), "text": text})

    for i in registry:
        add("registry_1928", i, "Поставщик в реестре лиц, привлечённых по ст. 19.28 КоАП РФ")
    for i in became_red:
        if i["previous_score"] is None or first_scored(i):
            # первая оценка закупки — «перешла в красную зону» вводило в заблуждение (21.10.2026: все 17 — первые)
            add("red_first", i, f"В красной зоне при первой оценке: балл {_sc(i['score'])}")
        else:
            add("became_red", i, f"Закупка перешла в красную зону: балл {_sc(i['score'])} (был {_sc(i['previous_score'])})")
    for i in jumps:
        add("score_jump", i, f"Балл вырос на {_sc(i['delta'])} — до {_sc(i['score'])}")
    for i in first:
        add("first_scored", i, f"Первая оценка по документам: балл {_sc(i['score'])}")
    for e in important[:cfg.DAILY_TOP]:
        add("event", e, f"{e['title'] or 'событие ЕИС'}" + event_date_note(e.get("event_at"), export_date)
            + (f"; признаки риска: {risk_names(e['risks'][:4])}" if e["risks"] else ""))

    cust = []
    for r in customers:
        sec = ((r.get("ai_analysis") or {}).get("customer")) or {}
        org = (r.get("ai_analysis") or {}).get("organisation") or {}
        if sec:
            cust.append({"organisation_id": r.get("organisation_id"), "canonical_id": r.get("canonical_id"),
                         "name": org.get("name"), "score": sec.get("score"), "zone": sec.get("zone"),
                         "delta": sec.get("delta"), "quality_index": sec.get("quality_index"),
                         "risks": [x.get("rule_id") for x in sec.get("risks") or []]})
    cust.sort(key=lambda c: -(c.get("score") or 0))
    sups = []
    for r in suppliers:
        sec = ((r.get("ai_analysis") or {}).get("supplier")) or {}
        org = (r.get("ai_analysis") or {}).get("organisation") or {}
        if sec:
            sups.append({"organisation_id": r.get("organisation_id"), "canonical_id": r.get("canonical_id"),
                         "name": org.get("name"), "inn": org.get("inn"), "score": sec.get("score"),
                         "zone": sec.get("zone"), "risks": [x.get("rule_id") for x in sec.get("risks") or []]})
            if any(x.startswith("REG-") for x in sups[-1]["risks"]):
                add("supplier_registry", {"card_id": None, "xml_id": None, "customer": org.get("name")},
                    risk_names([x for x in sups[-1]["risks"] if x.startswith("REG-")]))
    sups.sort(key=lambda c: -(c.get("score") or 0))
    top = cfg.DAILY_TOP
    rsk: Dict[str, int] = {}
    for i in items:
        for c in i["risk_changes"]:
            rsk[c["code"]] = rsk.get(c["code"], 0) + 1
    new_risks = [(i, c) for i in items for c in i["risk_changes"] if c["code"] == "RSK-001"]
    closed_risks = [(i, c) for i in items for c in i["risk_changes"] if c["code"] == "RSK-004"]
    comp: Dict[str, int] = {}
    for i in items:
        for c in i["composite"]:
            comp[c] = comp.get(c, 0) + 1
    priorities = sorted((i for i in items if i.get("priority") is not None), key=lambda i: -(i["priority"] or 0))
    out = {
        "date": export_date,
        "environment": environment,
        "scope": {**scope, "contracts_in_scope": len(items), "events_in_scope": len(ev_items),
                  "customers_in_scope": len({i["organisation_id"] for i in items if i.get("organisation_id")}),
                  "contracts_monitored": sum(1 for i in items if i["monitoring"]),
                  "customers_monitored": len({i["organisation_id"] for i in items
                                              if i["monitoring"] and i.get("organisation_id")})},
        "stages": stages,
        "contracts": {"by_zone": by_zone, "changed": sum(1 for i in items if i["changed"]),
                      "became_red": became_red[:top], "score_jump": jumps[:top], "first_scored": first[:top],
                      "red": red[:top]},
        "events": {"total": len(ev_items), "by_type": dict(sorted(by_code.items(), key=lambda kv: -kv[1])),
                   "important": important[:top]},
        "customers": cust,
        "suppliers": sups,
        "attention": attention,
        # события риска за прогон (11.7) и приоритет проверки (10.14)
        "risk_changes": {"by_type": rsk,
                         "new": [{"card_id": i["card_id"], "purchase_number": i["purchase_number"],
                                  "customer": i["customer"], "rule_id": c["rule_id"], "title": c["risk_title"]}
                                 for i, c in new_risks[:top]],
                         "closed": [{"card_id": i["card_id"], "purchase_number": i["purchase_number"],
                                     "customer": i["customer"], "rule_id": c["rule_id"], "title": c["risk_title"]}
                                    for i, c in closed_risks[:top]]},
        # контракты, у которых плановый срок прошёл, а сведений о завершении в ЕИС нет (профиль исполнения)
        "execution_open_past_plan": sum(1 for i in items if i["plan_passed_open"]),
        "execution_open_past_plan_list": [i["purchase_number"] for i in items if i["plan_passed_open"]][:top],
        # составные риски (CR-*): сколько закупок с каждым сочетанием признаков
        "composite_risks": dict(sorted(comp.items(), key=lambda kv: -kv[1])),
        "priorities": [{k: i.get(k) for k in ("card_id", "purchase_number", "customer", "score", "zone", "priority",
                                              "priority_reasons", "confidence", "monitoring")} for i in priorities[:top]],
    }
    from risk_monitoring import resume_entities

    # организации из пунктов, которые получает модель, — для ссылок в тексте сводки (дашборды, 12.11.2026)
    out["resume_entities"] = resume_entities.for_daily(out, items, top)
    return out


def summary_facts(s: Dict[str, Any]) -> List[str]:
    """Факты сводки готовыми фразами — из них модель пишет текст, ничего не вычисляя сама.

    Args:
        s: Результат :func:`build_summary`.

    Returns:
        List[str]: Охват, зоны, внимание, заказчики, сбои этапов.
    """
    sc, c, ev = s["scope"], s["contracts"], s["events"]
    facts = [f"Выгрузка ЕИС за {s['date']}: документов XML {sc.get('xml', 0)}, файлов к анализу {sc.get('files', 0)}, "
             f"затронуто закупок системы {sc.get('contracts_in_scope', sc.get('contracts', 0))} "
             f"(заказчиков: {sc.get('customers_in_scope', 0)}), из них у заказчиков с текущими задачами мониторинга "
             f"{sc.get('contracts_monitored', 0)} (заказчиков: {sc.get('customers_monitored', 0)})."]
    if sc.get("xml_unlinked"):
        facts.append(f"XML без привязки к закупкам системы: {sc['xml_unlinked']} (извещения и документы других "
                     "заказчиков из региональных архивов ЕИС) — описаны правилами, в сводку не входят.")
    if not sc.get("xml") and sc.get("nearest_exports") is not None:
        near = [n for n in sc["nearest_exports"] if n.get("xml")]
        facts.append(f"Выгрузок ЕИС с датой {s['date']} нет (дата прогона — день выгрузки, а не публикации документов)"
                     + ("; ближайшие выгрузки с XML: " + ", ".join(f"{n['date']} (XML {n['xml']})" for n in near[:6])
                        if near else "; в соседние ±7 дней выгрузок с XML тоже нет") + ".")
    if sc.get("scope_mode") in ("own_auto", "monitored_auto"):
        facts.append(f"Выгрузка большая (XML {sc.get('xml_total')}): проанализированы только документы, привязанные к "
                     "закупкам системы, остальные — нет.")
    if not sc.get("contracts_in_scope", sc.get("contracts_monitored")) and not ev["total"]:
        facts.append("По закупкам системы за эту дату новых документов нет.")
    else:
        z = c["by_zone"]
        facts.append(f"Закупки по зонам риска: красная {z['red']}, жёлтая {z['yellow']}, "
                     f"зелёная {z['green']}; пересчитано в этом прогоне {c['changed']}.")
        if ev["total"]:
            types = "; ".join(f"{k} — {v}" for k, v in list(ev["by_type"].items())[:6])
            facts.append(f"Событий ЕИС по ним: {ev['total']} ({types}).")
    reg = s.get("registry_1928") or {}
    st = reg.get("status") or {}
    if st.get("known") and st.get("stale"):
        facts.append(f"Реестр 19.28 КоАП не обновлялся {st.get('days_since')} дн. (последний файл ЕИС от "
                     f"{st.get('publication_date')})" + (f": {st['last_error']}" if st.get("last_error") else "")
                     + " — совпадения с реестром могут быть неполными.")
    for e in (reg.get("new") or [])[:5]:
        facts.append(f"В реестр 19.28 КоАП включён поставщик {e.get('name')} (ИНН {e.get('inn')}, дело "
                     f"{e.get('deal_number')}, с {e.get('date_begin')}): закупок системы с ним {len(e['contracts'])}.")
    if c.get("red"):
        facts.append(f"В красной зоне (всего {c['by_zone']['red']}): " + "; ".join(
            f"закупка {i['purchase_number']}, {i['customer']} — балл {_sc(i['score'])}"
            + (" (заказчик с текущими задачами мониторинга)" if i.get("monitoring") else "")
            for i in c["red"][:5]) + ".")
    rc = s.get("risk_changes") or {}
    by = rc.get("by_type") or {}
    if by:
        names = {"RSK-001": "новых", "RSK-002": "усилилось", "RSK-003": "ослабло", "RSK-004": "снято",
                 "RSK-005": "подтверждено аналитиком", "RSK-006": "отклонено аналитиком"}
        facts.append("Изменения рисков в пересчитанных закупках: " + ", ".join(
            f"{names[k]} — {v}" for k, v in sorted(by.items()) if k in names) + ".")
        if rc.get("new"):
            # по закупке: одна закупка с четырьмя новыми рисками — одна строка, а не четыре (24.11.2026)
            grouped: Dict[str, List[str]] = {}
            for x in rc["new"]:
                grouped.setdefault(x["purchase_number"], []).append(x["rule_id"])
            facts.append("Новые риски: " + "; ".join(
                f"закупка {num} — {risk_names(codes)}" for num, codes in list(grouped.items())[:5]) + ".")
        if rc.get("closed"):
            facts.append("Сняты риски: " + "; ".join(
                f"{risk_names([x['rule_id']])} — закупка {x['purchase_number']}" for x in rc["closed"][:5]) + ".")
    if s.get("execution_open_past_plan"):
        nums = [n for n in s.get("execution_open_past_plan_list") or [] if n]
        facts.append(f"Плановый срок исполнения прошёл, а сведений о завершении в ЕИС нет — контрактов "
                     f"{s['execution_open_past_plan']}" + (f" (закупки {', '.join(nums[:5])})" if nums else "")
                     + ": проверить исполнение и полноту сведений в реестре контрактов.")
    comp = s.get("composite_risks") or {}
    if comp:
        facts.append("Сочетания признаков риска (опаснее, чем каждый признак по отдельности): " + "; ".join(
            f"{risk_names([k])} — закупок {v}" for k, v in list(comp.items())[:5]) + ".")
    pr = [x for x in s.get("priorities") or [] if x.get("priority")]
    if pr:
        facts.append("Проверить в первую очередь (приоритет проверки учитывает балл, его рост, сумму, новизну "
                     "событий и доверие к оценке): " + "; ".join(
                         f"закупка {x['purchase_number']}, {x['customer']} — приоритет {_sc(x['priority'])}"
                         + (f" ({', '.join(x['priority_reasons'])})" if x.get("priority_reasons") else "")
                         for x in pr[:5]) + ".")
    low = [x for x in pr[:DAILY_LOW_CONFIDENCE_TOP] if x.get("confidence") is not None and x["confidence"] < 60]
    if low:
        facts.append("Низкое доверие к оценке (нужна дополнительная проверка, а не категоричный вывод): "
                     + ", ".join(f"закупка {x['purchase_number']} — {_sc(x['confidence'])} %" for x in low) + ".")
    kinds = {}
    for a in s["attention"]:
        kinds[a["kind"]] = kinds.get(a["kind"], 0) + 1
    if kinds:
        names = {"registry_1928": "поставщик в реестре 19.28", "became_red": "перешли в красную зону",
                 "red_first": "в красной зоне при первой оценке", "score_jump": "резкий рост балла",
                 "first_scored": "первая оценка по документам",
                 "event": "важные события", "supplier_registry": "поставщики в реестрах"}
        facts.append("Требуют внимания (всего " + str(len(s["attention"])) + "): " +
                     "; ".join(f"{names.get(k, k)} — {v}" for k, v in kinds.items()) + ".")
    for a in s["attention"][:10]:
        who = ", ".join(x for x in (f"закупка {a['purchase_number']}" if a.get("purchase_number") else None,
                                    a.get("customer")) if x)
        facts.append(f"Внимание: {a['text']}" + (f" — {who}" if who else "")
                     + (" (заказчик с текущими задачами мониторинга)" if a.get("monitoring") else "") + ".")
    if not s["attention"]:
        facts.append("Закупок, перешедших в красную зону, резкого роста балла, важных событий и поставщиков из "
                     "реестра 19.28 нет.")
    zone_names = {"red": "красная зона", "yellow": "жёлтая зона", "green": "зелёная зона"}
    rated = [x for x in s["customers"] if x.get("quality_index") is not None]
    if rated:
        low = sorted((x for x in rated if x.get("zone") in ("red", "yellow")), key=lambda x: x["quality_index"])
        facts.append("Сводный показатель качества закупочной деятельности заказчиков (модель сводной аналитики, "
                     "100 — без замечаний): " + ("; ".join(
                         f"{x['name']} — {_sc(x['quality_index'])} ({zone_names.get(x['zone'], x['zone'])})"
                         for x in low[:5]) if low else f"у всех {len(rated)} — зелёная зона") + ".")
    risky = [x for x in s["customers"] if x.get("risks")]
    if risky:
        facts.append("Поведенческие признаки риска заказчиков: " + "; ".join(
            f"{x['name']} — {risk_names(x['risks'][:3])}" for x in risky[:5]) + ".")
    partial = {k: v for k, v in (s.get("stages") or {}).items() if (v or {}).get("status") == "partial"}
    if partial:
        left = max((v or {}).get("xml_left") or 0 for v in partial.values())
        facts.append(f"Обработаны ещё не все документы (осталось XML: {left}) — сводка предварительная, прогон "
                     "за эту дату продолжается автоматически.")
    deferred = [k for k, v in (s.get("stages") or {}).items() if (v or {}).get("status") == "deferred"]
    if deferred:
        names = {"customers": "заказчики", "suppliers": "поставщики"}
        carried = " (показаны по прошлому запуску за дату)" if (s.get("carried") or {}).get("blocks") else ""
        facts.append("Этапы " + ", ".join(names.get(k, k) for k in deferred) + " будут пересчитаны после обработки "
                     f"всех документов{carried}.")
    failed = [k for k, v in (s.get("stages") or {}).items() if (v or {}).get("status") == "failed"]
    if failed:
        facts.append("Не завершились этапы: " + ", ".join(failed) + " — сводка может быть неполной.")
    return facts


def quiet_day(s: Dict[str, Any]) -> bool:
    """За дату по закупкам системы ничего нет: ни закупок, ни событий, ни поставщиков, ни пунктов внимания.

    Тогда текст сводки — шаблон из фактов, модель не вызывается: ей нечего обобщать, а на пустых данных она
    пишет неуклюже («Внимания требует ничего», прогон 29.06, 23.10.2026).
    """
    sc = s.get("scope") or {}
    return not any(sc.get(k) for k in ("contracts_in_scope", "events_in_scope", "customers_in_scope",
                                        "contracts_monitored", "events_monitored", "customers_monitored")) \
        and not s.get("attention") and not s.get("suppliers")


def make_own_filter(orgs: set) -> Any:
    """Фильтр «XML относится к закупке системы»: привязан к закупке (в строке XML или найденной привязкой «сироты»)
    либо привязкой найден заказчик — организация системы (``orgs``: ``is_external = 0``).
    """
    def ok(ctx: Dict[str, Any]) -> bool:
        """Нужна ли модель событию."""
        row, link = ctx.get("row") or {}, ctx.get("link") or {}
        if row.get("risk_monitoring_contract_id") is not None or link.get("risk_monitoring_contract_id") is not None:
            return True
        for v in (row.get("organisation_id"), link.get("organisation_id")):
            n = _num(v)
            if n is not None and int(n) in orgs:
                return True
        return False
    return ok


def default_resume(s: Dict[str, Any]) -> str:
    """Текст сводки шаблоном (без модели): первый факт — вывод, остальные — списком."""
    facts = summary_facts(s)
    return text_format.compose(facts[0], facts[1:]) if facts else ""


class DailyRun:
    """Ежедневный прогон за дату выгрузки.

    Args:
        http_manager: ``HTTPClientManager``.
        environment: Окружение внешней системы.
        repo: ``AIRepo`` (наше хранилище результатов и сводок).
        push_results: Записывать результаты этапов во внешнюю БД.
        use_llm: Резюме (закупок, организаций, сводки) пишет модель.
        stages: Какие этапы выполнять (по умолчанию все ``STAGES``).
    """

    def __init__(self, http_manager: Any, environment: str, repo: Any, push_results: bool = True,
                 use_llm: bool = True, stages: Optional[Sequence[str]] = None):
        """Создаёт доступ к внешней БД."""
        from configs.data_fetcher import DataFetcher

        cfg = Config()
        db = cfg.get_database_config(environment)
        self.http_manager = http_manager
        self.environment = environment
        self.env = (environment or cfg.APP_ENV).lower()
        self.storage_path = db.storage_path
        self.repo = repo
        self.push = push_results
        self.use_llm = use_llm
        self.stages_on = tuple(s for s in (stages or STAGES) if s in STAGES) or STAGES
        self.data_fetcher = DataFetcher(db.url, db.headers, http_manager)
        self.stages: Dict[str, Any] = {}
        self.llm_stats: Dict[str, Any] = {}
        # от начала прогона: этапы после документов не дольше DAILY_STAGES_DEADLINE_SEC (см. _stage)
        self.started_mono = time.monotonic()

    async def _query(self, name: str, head: List[Any] = (), **lists: List[Any]) -> List[Dict[str, Any]]:
        """Выполняет ``queries/rm/<name>``."""
        # длинные списки id — частями (08.12.2026: 422 «sql не длиннее 65 535 символов» на 33 080 файлах)
        return await rm_sql.fetch_rows(self.data_fetcher, name, head=head, conv=_none, **lists)

    async def _stage(self, name: str, coro_fn: Any) -> Any:
        """Выполняет этап: время, счётчики, сбой — ``status = failed`` без остановки прогона."""
        if name not in self.stages_on:
            self.stages[name] = {"status": "skipped"}
            return None
        start = time.monotonic()
        limited = name in TIMED_STAGES
        # начало прогона (объект, созданный без __init__, — с начала этапа)
        left = self.__dict__.get("started_mono", start) + settings.DAILY_STAGES_DEADLINE_SEC - start
        if limited and left <= 0:
            # время прогона вышло: этап — следующим запуском за ту же дату, а сводка записывается сейчас
            logger.warning(f"Ежедневный прогон, этап {name}: не начат — время прогона исчерпано "
                           f"({settings.DAILY_STAGES_DEADLINE_SEC} с), продолжение следующим запуском")
            self.stages[name] = {"status": "partial", "seconds": 0, "interrupted": True, "reason": "deadline"}
            return None
        try:
            async with progress.step(f"этап «{name}»"):
                if limited:
                    out, counts = await asyncio.wait_for(coro_fn(), timeout=left)
                else:
                    out, counts = await coro_fn()
            self.stages[name] = {"status": "completed", "seconds": round(time.monotonic() - start), **(counts or {})}
            return out
        except asyncio.TimeoutError as e:
            if not limited or time.monotonic() < start + left - 1:
                # таймаут внутри этапа (HTTP, БД), а не предел прогона — как прочие сбои этапа
                return self._stage_failed(name, start, e)
            # не уложился до предела: уже записанное во внешнюю БД остаётся, остальное — следующим запуском
            # (проанализированное пропускается); иначе задачу снимал лимит Celery и сводка не записывалась
            logger.warning(f"Ежедневный прогон, этап {name}: прерван через {time.monotonic() - start:.0f} с — "
                           f"время прогона исчерпано ({settings.DAILY_STAGES_DEADLINE_SEC} с), продолжение "
                           f"следующим запуском")
            self.stages[name] = {"status": "partial", "seconds": round(time.monotonic() - start),
                                 "interrupted": True, "reason": "deadline"}
            return None
        except Exception as e:  # noqa: BLE001 — сбой этапа не останавливает прогон
            return self._stage_failed(name, start, e)

    def _stage_failed(self, name: str, start: float, e: BaseException) -> None:
        """Сбой этапа: ``status = failed`` с ошибкой, прогон продолжается."""
        logger.error(f"Ежедневный прогон, этап {name}: {type(e).__name__}: {e}", exc_info=e)
        self.stages[name] = {"status": "failed", "seconds": round(time.monotonic() - start),
                             "error": f"{type(e).__name__}: {e}"[:500]}
        return None

    @staticmethod
    def _counts(results: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
        """Число результатов по статусам и записи во внешнюю БД (``pushed`` / ``push_failed`` и первые ошибки).

        Анализ мог пройти, а запись — нет (прогон 21.10.2026: закупок 76 «done», во внешней БД — 4): без этих
        счётчиков сводка показывала успех.
        """
        out: Dict[str, Any] = {"total": len(results)}
        errors: List[str] = []
        for r in results:
            out[r.get("status", "unknown")] = out.get(r.get("status", "unknown"), 0) + 1
            if r.get("pushed"):
                out["pushed"] = out.get("pushed", 0) + 1
            elif r.get("push_error"):
                out["push_failed"] = out.get("push_failed", 0) + 1
                err = str(r["push_error"])[:1500]
                if err not in errors and len(errors) < 3:
                    errors.append(err)
        if errors:
            out["push_errors"] = errors
        return out

    async def _internal(self, kind: str, ids: Sequence[int]) -> Dict[int, Dict[str, Any]]:
        """Наши сохранённые результаты (``ai_rm_results``) — ``id → ai_analysis`` завершённых."""
        if not ids or not hasattr(self.repo, "get_rm_results"):
            return {}
        try:
            rows = await self.repo.get_rm_results(self.env, kind, list(ids))
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Сохранённые результаты ({kind}) не получены: {type(e).__name__}: {e}")
            return {}
        return {i: r["ai_analysis"] for i, r in rows.items() if r.get("ai_analysis")}

    async def save(self, export_date: str, ai: Dict[str, Any]) -> None:
        """Сохраняет сводку (или отметку «выполняется») у нас и в ``risk_monitoring_daily_runs`` внешней БД.

        Внешняя БД (API daily-runs, 21.10.2026): ``POST /api/risk-monitoring/daily-runs`` — состояние прогона
        (статус, этапы, время с часовым поясом; upsert по дате выгрузки, ответ — ``id``), затем для готовой сводки —
        ``PATCH /api/risk-monitoring/ai-analysis`` с ``table = risk_monitoring_daily_runs`` и этим ``id``. Включается
        ``DAILY_RUNS_PUSH_ENABLED`` и записью результатов прогона; сбой записи не останавливает прогон — сводка у нас
        остаётся, ``pushed`` / ``push_error`` в ``ai_rm_results`` показывают, дошла ли она.
        """
        async with self._save_lock():
            await self._save(export_date, ai)
            if (ai.get("pipeline") or {}).get("status") not in (None, "running"):
                self._finished = True

    async def _save(self, export_date: str, ai: Dict[str, Any]) -> None:
        """Запись сводки или отметки (под блокировкой :meth:`save`)."""
        pipe = ai.get("pipeline") or {}
        pushed, error = False, None
        if self.push and settings.DAILY_RUNS_PUSH_ENABLED and self.http_manager is not None:
            try:
                api = self.__dict__.get("risk_api")
                if api is None:
                    from risk_monitoring.risk_monitoring_api import RiskMonitoringAPI

                    api = self.risk_api = RiskMonitoringAPI(self.http_manager, self.environment)
                status = pipe.get("status") or "running"
                done = status in ("completed", "failed", "partial")
                row = await api.upsert_daily_run(
                    export_date, status, stages=_stage_states(ai.get("stages")) if ai.get("stages") else None,
                    started_at=passport.iso_tz(pipe["started_at"]) if pipe.get("started_at") else None,
                    finished_at=passport.iso_tz(pipe["finished_at"]) if done and pipe.get("finished_at") else None)
                if done and row.get("id") is not None:
                    await api.patch_ai_analysis("risk_monitoring_daily_runs", int(row["id"]), ai)
                pushed = True
            except Exception as e:  # noqa: BLE001 — сводка остаётся у нас
                error = f"{type(e).__name__}: {e}"[:500]
                logger.warning(f"Сводка {export_date} не записана в risk_monitoring_daily_runs: {error}")
        if hasattr(self.repo, "save_rm_result"):
            await self.repo.save_rm_result(self.env, KIND, run_key(export_date), ai, pushed, error)

    async def run(self, export_date: str) -> Dict[str, Any]:
        """Выполняет этапы за дату и возвращает сводку.

        Args:
            export_date: Дата выгрузки ``ГГГГ-ММ-ДД``.

        Returns:
            Dict[str, Any]: Сводка (``ai_analysis`` с ``kind = daily``).
        """
        from risk_monitoring.llm_json import CALLS

        d = parse_date(export_date).isoformat()
        before = dict(CALLS)
        started = passport.now_iso()
        progress.subject(f"Ежедневный прогон {d} ({self.env})")
        # история запусков за дату: started_at / finished_at строки — последнего запуска, прежние — в pipeline.runs
        prev = (await self._internal(KIND, [run_key(d)])).get(run_key(d)) or {}
        self.runs = previous_runs(prev)
        # сводка прошлого запуска за дату: блоки заказчиков и поставщиков переносятся, пока их этапы отложены
        # (DAILY_DEFER_ORGS_UNTIL_DOCS_DONE, см. orgs_deferred)
        self.prev_summary = prev
        marker = {"date": d, "pipeline": {"schema_version": SCHEMA_VERSION, "stage": "S0-S4", "status": "running",
                                          "started_at": started, "heartbeat_at": started, "runs": self.runs,
                                          "attempt": len(self.runs) + 1}}
        await self.save(d, marker)
        beat = asyncio.ensure_future(self._heartbeat(d, marker))
        try:
            return await self._run_from_s0(d, started, before)
        except Exception as e:
            # прогон упал целиком (например, 401 внешней БД на S0): отметка «выполняется» не должна висеть —
            # сохраняем failed с причиной, повторный запуск за дату не блокируется
            failed = {"date": d, "pipeline": {**marker["pipeline"], "status": "failed", "finished_at": passport.now_iso(),
                                              "error": f"{type(e).__name__}: {str(e)[:500]}"}}
            failed["pipeline"]["runs"] = self.runs + [{"started_at": started, "finished_at": failed["pipeline"]["finished_at"],
                                                       "status": "failed"}]
            try:
                await self.save(d, failed)
            except Exception as se:  # noqa: BLE001
                logger.warning(f"Отметка о сбое прогона {d} не сохранена: {type(se).__name__}: {se}")
            raise
        finally:
            beat.cancel()

    async def _heartbeat(self, d: str, marker: Dict[str, Any]) -> None:
        """Пока прогон идёт — обновляет у нас ``pipeline.heartbeat_at`` отметки «выполняется» (во внешнюю БД не
        пишет). Итоговая сводка под той же блокировкой: пульс её не перезапишет."""
        while True:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            async with self._save_lock():
                if self.__dict__.get("_finished") or not hasattr(self.repo, "save_rm_result"):
                    return
                marker["pipeline"]["heartbeat_at"] = passport.now_iso()
                try:
                    await self.repo.save_rm_result(self.env, KIND, run_key(d), marker, False, None)
                except Exception as e:  # noqa: BLE001 — пульс не обязателен
                    logger.warning(f"Пульс прогона {d} не записан: {type(e).__name__}: {e}")

    def _save_lock(self) -> asyncio.Lock:
        """Блокировка записи отметки и сводки (создаётся в event loop прогона)."""
        lock = self.__dict__.get("_lock")
        if lock is None:
            lock = self._lock = asyncio.Lock()
        return lock

    async def _run_from_s0(self, d: str, started: str, before: Dict[str, int]) -> Dict[str, Any]:
        """S0 и дальнейшие этапы (см. :meth:`run`)."""
        async with progress.step("S0: XML за дату выгрузки") as st:
            xml_rows = await self._query("daily_xml.sql", head=[self.storage_path, d])
            total = len(xml_rows)
            mode = choose_scope(total, settings)
            if mode != "all":
                xml_rows = [r for r in xml_rows if r.get("risk_monitoring_contract_id") is not None]
            xml_ids = [int(r["id"]) for r in xml_rows]
            st["detail"] = f"XML {len(xml_ids)}" + (f" из {total} (охват {mode})" if mode != "all" else "")
        scope: Dict[str, Any] = {"xml": len(xml_ids), "files": 0, "contracts": 0, "xml_total": total,
                                 "scope_mode": mode}
        if not xml_ids:
            scope["nearest_exports"] = await self._nearest(d)
            progress.note(f"за дату выгрузки {d} XML нет; выгрузки рядом: {scope['nearest_exports']}")
        file_results: Dict[int, Dict[str, Any]] = {}

        from risk_monitoring.run_cache import RunCache

        # общий кэш прогона: каждый XML, его предыдущая версия, файлы и архив ЕИС — один раз для обоих анализаторов
        cache = self.cache = RunCache(self._make_archives())
        if xml_ids:
            await self._seed(d, xml_rows, xml_ids, cache)
        try:
            return await self._run(d, xml_rows, xml_ids, scope, file_results, cache, started, before)
        finally:
            cache.archives.close()

    async def _seed(self, d: str, xml_rows: List[Dict[str, Any]], xml_ids: List[int], cache: Any) -> None:
        """Сведения о XML (из запроса S0), их предыдущие версии и файлы — в кэш прогона, пакетно по выбранным XML:
        анализаторы файлов и событий берут их оттуда, не обращаясь к внешней БД.

        Только по XML, которые будут анализироваться (не по всей дате): запрос предыдущих версий по всей дате —
        соединение таблицы XML с собой — на выгрузке 2026-07-03 (21 907 XML) не уложился в таймаут шлюза (504),
        хотя анализировать нужно было 111 XML. Сбой не останавливает прогон: недостающее анализаторы дозапросят.
        """
        from risk_monitoring.run_cache import chunks

        async with progress.step("S0: предыдущие версии и файлы выбранных XML (пакетно)") as st:
            cache.seed("xml_meta.sql", xml_rows, "id", xml_ids)
            try:
                prev = await cache.keyed(self._query, "xml_previous.sql", xml_ids, "current_id", head=[self.storage_path],
                                         size=settings.RM_PREVIOUS_CHUNK)
            except Exception as e:  # noqa: BLE001 — запрошенные пачки остались в кэше, остальные дозапросит анализатор
                logger.warning(f"Ежедневный прогон {d}: предыдущие версии XML загружены не полностью "
                               f"({type(e).__name__}: {str(e)[:200]})")
                prev = {i: cache.rows.get("xml_previous.sql", {}).get(i, [])
                        for i in cache.fetched.get("xml_previous.sql", set())}
            try:
                prev_rows = [r for rows in prev.values() for r in rows]
                linked = {int(r["id"]) for r in xml_rows if r.get("risk_monitoring_contract_id") is not None}
                cards = sorted({int(r["risk_monitoring_contract_id"]) for r in xml_rows if int(r["id"]) in linked})
                files: List[Dict[str, Any]] = []
                id_parts, card_parts = chunks(xml_ids), chunks(cards)
                for n in range(max(len(id_parts), len(card_parts))):
                    cache.count("daily_files.sql")
                    files += await self._query("daily_files.sql", ids=id_parts[n] if n < len(id_parts) else [],
                                               cards=card_parts[n] if n < len(card_parts) else [])
                # файлы предыдущих версий привязанных XML — среди файлов тех же закупок
                prev_linked = [int(p["id"]) for p in prev_rows if p.get("id") is not None
                               and _num(p.get("current_id")) is not None and int(_num(p["current_id"])) in linked]
                cache.seed_files(files, list(xml_ids) + prev_linked, cards)
                cache.cover_xml(list(linked) + prev_linked)
                st["detail"] = f"XML {len(xml_ids)}, предыдущих версий {len(prev_rows)}, файлов {len(files)}"
            except Exception as e:  # noqa: BLE001 — анализаторы запросят сами
                logger.warning(f"Ежедневный прогон {d}: предварительная загрузка не выполнена ({type(e).__name__}: "
                               f"{str(e)[:200]}) — анализаторы запросят данные сами")
                st["detail"] = "не выполнена"
            cache.queries["daily_xml.sql"] = 1

    async def _own_filter(self, cache: Any) -> Any:
        """Фильтр событий для модели: XML закупки системы или подведомственной организации (см.
        :func:`make_own_filter`). Один запрос на прогон; при сбое — ``None`` (модель для всех).

        Returns:
            Callable[[Dict[str, Any]], bool] | None: ``ctx → нужна ли модель``.
        """
        try:
            cache.count("own_scope.sql")
            rows = await self._query("own_scope.sql")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Организации системы не получены ({type(e).__name__}: {e}) — модель разбирает все события")
            return None
        return make_own_filter({int(_num(r["organisation_id"])) for r in rows if _num(r.get("organisation_id")) is not None})

    async def _documents(self, xml_ids: List[int], xa: Any, cache: Any, scope: Dict[str, Any],
                         file_results: Dict[int, Dict[str, Any]], events: Dict[int, Dict[str, Any]]) -> None:
        """S1b файлы и S1a события пачками по ``DAILY_XML_BATCH`` XML: память под разобранные XML освобождается
        после каждой пачки (в выгрузке за день бывает больше 20 000 XML). Сбой пачки не останавливает прогон.

        Args:
            xml_ids: XML за дату.
            xa: ``XmlEventAnalyzer`` с общим кэшем.
            cache: ``RunCache``.
            scope: Счётчики охвата (``files``).
            file_results: Результаты файлов (сокращённые) для событий — дополняются.
            events: ``xml_id → сокращённый ai_analysis`` события — дополняется.
        """
        from risk_monitoring.run_cache import chunks

        st_files = {"status": "completed", "seconds": 0, "total": 0}
        st_xml = {"status": "completed", "seconds": 0, "total": 0}
        if "files" not in self.stages_on:
            st_files = {"status": "skipped"}
        if "xml" not in self.stages_on:
            st_xml = {"status": "skipped"}
        fa = None
        parts = chunks(xml_ids, max(1, int(settings.DAILY_XML_BATCH)))
        deadline = time.monotonic() + settings.DAILY_DOCUMENTS_BUDGET_SEC
        # жёсткий предел: пачка, начатая до исчерпания бюджета, прерывается, если не уложилась и в запас — иначе
        # задачу снимает лимит Celery и закупки со сводкой не собираются (прогон 06.07, 26.10.2026: пачка 1 —
        # 8555 с, пачка 2 — SoftTimeLimitExceeded на 13 500 с)
        stop_at = deadline + settings.DAILY_BATCH_OVERRUN_SEC

        async def bounded(coro: Any) -> Any:
            """Этап пачки не дольше оставшегося до жёсткого предела времени."""
            left_sec = stop_at - time.monotonic()
            if left_sec <= 0:
                coro.close()
                raise asyncio.TimeoutError()
            return await asyncio.wait_for(coro, timeout=left_sec)

        def cut(n: int, st: Dict[str, Any]) -> None:
            """Пачка прервана по времени: этап partial, остаток — следующим запуском за ту же дату."""
            st.update(status="partial", batches_left=len(parts) - n + 1, xml_left=sum(len(p) for p in parts[n - 1:]),
                      interrupted=True)
            # что выполнялось в момент прерывания (самое долгое первым): по этому видно, на каких файлах встала пачка
            # (13.11.2026: 6 файлов за 11 400 с, а какие — по сводке не узнать)
            st["active_at_cut"] = progress.active(10)
            logger.warning(f"Ежедневный прогон: пачка {n} прервана — время на документы исчерпано; "
                           f"повторите прогон за эту дату")

        for n, part in enumerate(parts, 1):
            if st_files.get("interrupted") or st_xml.get("interrupted"):
                break
            if time.monotonic() > deadline:
                # бюджет времени на документы исчерпан: остальное — следующим запуском за ту же дату (уже
                # проанализированное пропускается), а этот прогон успевает собрать закупки и сводку до предела задачи
                left = len(parts) - n + 1
                for st in (st_files, st_xml):
                    if st.get("status") == "completed":
                        st.update(status="partial", batches_left=left, xml_left=sum(len(p) for p in parts[n - 1:]))
                logger.warning(f"Ежедневный прогон: бюджет {settings.DAILY_DOCUMENTS_BUDGET_SEC} с на документы "
                               f"исчерпан, не обработано пачек {left} — повторите прогон за эту дату")
                break
            progress.subject(f"Ежедневный прогон, пачка XML {n}/{len(parts)}")
            if st_files.get("status") != "skipped":
                t = time.monotonic()
                try:
                    ids = await xa.pending_files(part)
                    scope["files"] += len(ids)
                    if ids:
                        if fa is None:
                            from risk_monitoring.ai_file_analyzer import AIFileAnalyzer

                            fa = AIFileAnalyzer(self.http_manager, self.environment, self.repo,
                                                push_results=self.push, run_cache=cache,
                                                concurrency=settings.RM_FILE_CONCURRENCY)
                        res = await bounded(fa.analyze_ids(ids))
                        _add_counts(st_files, self._counts(res))
                        file_results.update({int(r["file_id"]): slim_file(r["ai_analysis"]) for r in res
                                             if r.get("ai_analysis") and r.get("file_id") is not None})
                except asyncio.TimeoutError:
                    cut(n, st_files)
                    if st_xml.get("status") == "completed":
                        cut(n, st_xml)
                except Exception as e:  # noqa: BLE001 — сбой пачки не останавливает прогон
                    logger.error(f"Ежедневный прогон, файлы пачки {n}: {type(e).__name__}: {e}", exc_info=True)
                    st_files.update(status="failed", error=f"{type(e).__name__}: {e}"[:500])
                st_files["seconds"] += round(time.monotonic() - t)
            if st_xml.get("status") != "skipped" and not st_xml.get("interrupted"):
                t = time.monotonic()
                try:
                    xa.file_results = file_results
                    res = await bounded(xa.analyze_ids(part))
                    _add_counts(st_xml, self._counts(res))
                    events.update({int(r["xml_id"]): slim_event(r["ai_analysis"]) for r in res if r.get("ai_analysis")})
                except asyncio.TimeoutError:
                    cut(n, st_xml)
                except Exception as e:  # noqa: BLE001
                    logger.error(f"Ежедневный прогон, события пачки {n}: {type(e).__name__}: {e}", exc_info=True)
                    st_xml.update(status="failed", error=f"{type(e).__name__}: {e}"[:500])
                st_xml["seconds"] += round(time.monotonic() - t)
            cache.release_xml()
            logger.info(f"Ежедневный прогон: пачка {n}/{len(parts)} — файлы {st_files}, события {st_xml}; "
                        f"запросов к внешней БД {cache.queries}; внутренних обращений {cache.internal}")
        if fa is not None and fa.__dict__.get("timing_log"):
            st_files["timings"] = file_timings_summary(fa.timing_log)
        self.stages["files"], self.stages["xml"] = st_files, st_xml

    async def _supplier_ids(self, found: List[Dict[str, Any]]) -> Any:
        """id организаций-поставщиков: ``POST /api/risk-monitoring/organisations`` (upsert по году, ИНН и КПП).

        Returns:
            Tuple[List[int], int]: id и число поставщиков, для которых запрос не удался.
        """
        api = self.__dict__.get("risk_api")
        if api is None:
            from risk_monitoring.risk_monitoring_api import RiskMonitoringAPI

            api = self.risk_api = RiskMonitoringAPI(self.http_manager, self.environment)
        ids, failed = [], 0
        for s in found:
            try:
                row = await api.upsert_organisation(s["inn"], s["kpp"], s["name"], short_name=s.get("short_name"))
                if row.get("id") is not None:
                    ids.append(int(row["id"]))
            except Exception as e:  # noqa: BLE001 — поставщик без строки организации пропускается
                failed += 1
                logger.warning(f"Организация-поставщик {s['inn']}/{s['kpp']} не получена: {type(e).__name__}: {e}")
        return list(dict.fromkeys(ids)), failed

    def _make_archives(self) -> Any:
        """Общий загрузчик архивов ЕИС прогона (удаляет скачанное в конце прогона)."""
        from configs.parsing import CloudStorageParser
        from risk_monitoring.xml_event_analyzer import ArchiveCache

        return ArchiveCache(CloudStorageParser(self.http_manager, None))

    async def _registry_day(self, d: str) -> Dict[str, Any]:
        """Реестр 19.28 за дату прогона (17.12.2026): свежесть и новые записи по поставщикам системы.

        Новые — впервые появившиеся в файле реестра ЕИС с датой публикации ``d``; их поставщики ищутся среди
        закупок системы, эти закупки добавляются к пересчёту (REG-001 на дату контракта, событие RGP-001).

        Returns:
            Dict[str, Any]: ``block`` (``status``, ``new`` — записи с ``contracts``) и ``contract_ids``.
        """
        from risk_monitoring import registry_1928

        try:
            st_rows = await self._query("rgp_status.sql")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Свежесть реестра 19.28 не прочитана: {type(e).__name__}: {e}")
            return {"block": {"status": {"known": False}, "new": []}, "contract_ids": []}
        st = registry_1928.status(st_rows[0] if st_rows else None, today=date.fromisoformat(d) + timedelta(days=1),
                                  stale_days=int(getattr(settings, "RGP_STALE_DAYS", 3)))
        new: List[Dict[str, Any]] = []
        ids: List[int] = []
        if getattr(settings, "RGP_NEW_TO_DAILY", True) and st.get("known"):
            try:
                new = registry_1928.new_entries(await self._query("rgp_new_entries.sql", [d, d]),
                                                st.get("first_publication_date"))
                inns = sorted({e["inn"] for e in new if e["inn"]})
                rows = await self._query("contracts_by_supplier_inn.sql", inns=inns) if inns else []
                by_inn: Dict[str, List[int]] = {}
                for r in rows:
                    by_inn.setdefault(str(r.get("supplier_inn") or "").strip(), []).append(int(r["id"]))
                new = [{**e, "contracts": sorted(by_inn.get(e["inn"], []))} for e in new]
                ids = sorted({i for e in new for i in e["contracts"]})
            except Exception as e:  # noqa: BLE001
                logger.warning(f"Новые записи реестра 19.28 не прочитаны: {type(e).__name__}: {e}")
        # в сводку — только записи по поставщикам системы (остальные к закупкам системы не относятся)
        return {"block": {"status": st, "new": [e for e in new if e["contracts"]], "new_total": len(new)},
                "contract_ids": ids}

    async def _nearest(self, d: str, days: int = 7) -> List[Dict[str, Any]]:
        """Выгрузки ЕИС в окне ±``days`` дней (когда за дату XML нет: дата — это ``exact_date`` выгрузки, а не дата
        публикации документов)."""
        from datetime import timedelta

        day = parse_date(d)
        try:
            rows = await self._query("daily_dates_near.sql", head=[(day - timedelta(days=days)).isoformat(),
                                                                   (day + timedelta(days=days)).isoformat()])
        except Exception as e:  # noqa: BLE001 — только диагностика
            logger.warning(f"Выгрузки рядом с {d} не получены: {type(e).__name__}: {e}")
            return []
        return [{"date": str(r.get("exact_date"))[:10], "archives": int(_num(r.get("archives")) or 0),
                 "xml": int(_num(r.get("xml")) or 0)} for r in rows]

    async def _run(self, d: str, xml_rows: List[Dict[str, Any]], xml_ids: List[int], scope: Dict[str, Any],
                   file_results: Dict[int, Dict[str, Any]], cache: Any, started: str,
                   before: Dict[str, int]) -> Dict[str, Any]:
        """Этапы S1–S4 с общим кэшем прогона (см. :meth:`run`)."""
        from risk_monitoring.llm_json import CALLS
        from risk_monitoring.xml_event_analyzer import XmlEventAnalyzer

        xa = XmlEventAnalyzer(self.http_manager, self.environment, push_results=self.push, use_llm=self.use_llm,
                              results_repo=self.repo, run_cache=cache, concurrency=settings.RM_EVENT_CONCURRENCY)
        if settings.DAILY_EVENT_LLM_OWN_ONLY:
            xa.llm_filter = await self._own_filter(cache)

        events: Dict[int, Dict[str, Any]] = {}
        await self._documents(xml_ids, xa, cache, scope, file_results, events)
        events = {**await self._internal("xml", [i for i in xml_ids if i not in events]), **events}
        # закупка XML: привязка из внешней БД, иначе — найденная на этапе событий (ai_analysis.link) без нового запроса
        xml_cards: Dict[int, Optional[int]] = {}
        for r in xml_rows:
            card = r.get("card_id")
            if card is None:
                card = ((events.get(int(r["id"])) or {}).get("link") or {}).get("risk_monitoring_contract_id")
            xml_cards[int(r["id"])] = int(card) if card is not None else None
        card_ids = sorted({c for c in xml_cards.values() if c is not None})
        # внеплановая проверка охватывает много закупок, а XML привязан к одной: пересчитываются все закупки
        # системы из списка проверки (ai_analysis.facts.check_purchases)
        # 23.12.2026: и отмены результата / проверки, и закупки, выбывшие из новой редакции или снятые отменой
        # (их номера — в прежних редакциях за период CHECK_LOOKBACK_DAYS)
        from risk_monitoring import control_checks

        day_checks = [{"id": xid, **(ai.get("facts") or {})} for xid, ai in events.items()
                      if control_checks.is_check_row(ai.get("facts") or {})]
        if day_checks:
            from datetime import date as _date, timedelta as _td

            since = (_date.fromisoformat(str(d)[:10]) - _td(days=int(settings.CHECK_LOOKBACK_DAYS))).isoformat()
            try:
                history = await self._query("checks_recent.sql", head=[since])
            except Exception as e:  # noqa: BLE001 — без истории пересчитываем хотя бы закупки из документов дня
                logger.warning(f"История проверок не прочитана: {type(e).__name__}: {e}")
                history = []
            nums = control_checks.affected_purchases(day_checks, history)
            linked = []
            for i in range(0, len(nums), 500):
                linked += [int(r["id"]) for r in await self._query("link_by_number.sql", nums=nums[i:i + 500])]
            scope["check_contracts"] = len(set(linked) - set(card_ids))
            card_ids = sorted(set(card_ids) | set(linked))
        # реестр 19.28 (17.12.2026): свежесть и новые записи по поставщикам системы — их закупки пересчитываются
        registry = await self._registry_day(d)
        if registry.get("contract_ids"):
            scope["registry_contracts"] = len(set(registry["contract_ids"]) - set(card_ids))
            card_ids = sorted(set(card_ids) | set(registry["contract_ids"]))
        scope["contracts"] = len(card_ids)
        scope["xml_unlinked"] = sum(1 for c in xml_cards.values() if c is None)
        cards = {int(r["id"]): r for r in await self._query("daily_cards.sql", ids=card_ids)} if card_ids else {}
        changed: List[int] = []

        async def contracts() -> Any:
            """S2–S3a: затронутые закупки по уже проанализированным документам."""
            if not card_ids:
                return None, {"total": 0}
            from risk_monitoring.contract_analyzer import ContractAnalyzer

            ca = ContractAnalyzer(self.http_manager, self.environment, self.repo, push_results=self.push,
                                  use_llm=self.use_llm, analyze_documents=False)
            ca.extra_checks = day_checks
            res = await ca.analyze_ids(card_ids)
            changed.extend(int(r["card_id"]) for r in res if r.get("status") == "done")
            return None, self._counts(res)

        await self._stage("contracts", contracts)
        self._schedule_history(changed)
        contract_ai = await self._internal("contract", card_ids)
        monitored_orgs = sorted({int(c["organisation_id"]) for c in cards.values()
                                 if c.get("organisation_id") is not None
                                 and (not settings.DAILY_MONITORED_ONLY or monitored(c))})

        # заказчики и поставщики — один раз, в последнем запуске за дату (см. orgs_deferred)
        defer = self.orgs_deferred()
        if defer:
            progress.note(f"заказчики и поставщики отложены до последнего запуска за дату: {defer}")

        async def customers() -> Any:
            """S3b: заказчики затронутых закупок (все организации системы; при ``DAILY_MONITORED_ONLY`` — только
            с ``monitoring = 1``)."""
            if not monitored_orgs:
                return [], {"total": 0}
            from risk_monitoring.org_analyzer import OrgAnalyzer

            oa = OrgAnalyzer(self.http_manager, self.environment, self.repo, push_results=self.push,
                             use_llm=self.use_llm, roles=("customer",))
            res = await oa.analyze_ids(monitored_orgs)
            return res, self._counts(res)

        org_results = (await self._stage("customers", customers) or []) if not defer else self._deferred("customers", defer)

        async def suppliers() -> Any:
            """S3c: поставщики затронутых закупок — строка организации по API
            (существующая или новая, ``is_external = 1``), затем профиль поставщика (``OrgAnalyzer``)."""
            found = supplier_rows(cards, settings.DAILY_MONITORED_ONLY)
            if not found or not settings.DAILY_SUPPLIERS_ENABLED:
                return [], {"total": 0}
            ids, failed = await self._supplier_ids(found)
            if not ids:
                return [], {"total": len(found), "org_failed": failed}
            from risk_monitoring.org_analyzer import OrgAnalyzer

            oa = OrgAnalyzer(self.http_manager, self.environment, self.repo, push_results=self.push,
                             use_llm=self.use_llm, roles=("supplier",))
            res = await oa.analyze_ids(ids)
            return res, {**self._counts(res), "org_failed": failed}

        sup_results = (await self._stage("suppliers", suppliers) or []) if not defer else self._deferred("suppliers", defer)
        summary = build_summary(export_date=d, environment=self.env, cards=cards, contracts=contract_ai,
                                changed=changed, events=events, xml_cards=xml_cards, customers=org_results,
                                suppliers=sup_results,
                                scope=scope, stages=self.stages)
        summary["registry_1928"] = registry.get("block") or {"status": {"known": False}, "new": []}
        if defer:
            carry_org_blocks(summary, self.__dict__.get("prev_summary") or {})
        resume, used_llm = default_resume(summary), False
        # текст сводки моделью — тоже только в последнем запуске: промежуточная сводка обновится следующим
        if "summary" in self.stages_on and self.use_llm and settings.PACKAGE_LLM_RESUME and not quiet_day(summary) \
                and not defer:
            async with progress.step("S4: текст сводки (модель)"):
                resume, used_llm = await self._resume(summary)
        self.stages["summary"] = {"status": "completed", "llm": used_llm}
        summary["resume"] = text_format.normalize(resume)
        from risk_monitoring import resume_entities

        # упомянутые в тексте организации — первыми, с упоминаниями как в тексте (13.11.2026)
        summary["resume_entities"] = resume_entities.finalize(summary.get("resume_entities") or [], summary["resume"])
        summary["facts"] = summary_facts(summary)
        partial = any((v or {}).get("status") == "partial" for v in self.stages.values())
        summary["pipeline"] = {"schema_version": SCHEMA_VERSION, "stage": "S0-S4",
                               "status": "partial" if partial else "completed",
                               "started_at": started, "finished_at": passport.now_iso(),
                               "prompt_versions": {"daily_resume": PROMPT_VERSION} if used_llm else {},
                               "llm": {"requests": CALLS["requests"] - before.get("requests", 0),
                                       "failed": CALLS["failed"] - before.get("failed", 0)},
                               "external_queries": dict(cache.queries),
                               "internal_calls": dict(cache.internal)}
        summary["pipeline"]["runs"] = self.__dict__.get("runs", []) + [
            {"started_at": started, "finished_at": summary["pipeline"]["finished_at"],
             "status": summary["pipeline"]["status"], "stages": run_stage_brief(self.stages)}]
        summary["pipeline"]["attempt"] = len(summary["pipeline"]["runs"])
        await self.save(d, summary)
        logger.info(f"Ежедневный прогон {d}: {json.dumps(summary['scope'], ensure_ascii=False)}; "
                    f"этапы {json.dumps(self.stages, ensure_ascii=False, default=str)}")
        return summary

    def _schedule_history(self, card_ids: List[int]) -> None:
        """История оценки на даты (``rm_snapshots``, ``source = history``) пересчитанных закупок — отдельной задачей
        сразу после этапа закупок (``RM_HISTORY_AFTER_DAILY``): новые и опоздавшие документы меняют ряд задним
        числом. Только код, без модели; прогон её не ждёт. Сбой постановки не мешает прогону — ряд догонит
        ежедневное обновление (``rm_history_refresh_task``)."""
        if not card_ids or not getattr(settings, "RM_HISTORY_AFTER_DAILY", False):
            return
        try:
            from risk_monitoring.tasks import rm_contracts_history_task

            rm_contracts_history_task.apply_async(args=[self.environment], kwargs={"card_ids": sorted(set(card_ids))},
                                                  queue="risk_monitoring")
            progress.note(f"история оценки: поставлена для закупок {len(set(card_ids))}")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"История оценки после прогона не поставлена: {type(e).__name__}: {e}")

    def orgs_deferred(self) -> Optional[str]:
        """Отложить ли заказчиков, поставщиков и текст сводки моделью до последнего запуска за дату.

        Откладываются (``DAILY_DEFER_ORGS_UNTIL_DOCS_DONE``), если файлы или события не обработаны до конца
        (``partial``) **и** продолжение за дату ещё будет: ``DAILY_CONTINUE_ENABLED`` и номер запуска меньше
        ``DAILY_CONTINUE_MAX_ATTEMPTS`` (на последнем разрешённом запуске организации считаются — иначе не посчитались
        бы никогда). Этап закупок не откладывается: неизменившиеся закупки он пропускает по хэшу входных данных.

        Returns:
            Optional[str]: Причина (для журнала и ``stages``) или ``None`` — считать сейчас.
        """
        if not getattr(settings, "DAILY_DEFER_ORGS_UNTIL_DOCS_DONE", False) or not settings.DAILY_CONTINUE_ENABLED:
            return None
        docs = [k for k in ("files", "xml") if (self.stages.get(k) or {}).get("status") == "partial"]
        if not docs:
            return None
        attempt = len(self.__dict__.get("runs") or []) + 1
        if attempt >= int(settings.DAILY_CONTINUE_MAX_ATTEMPTS):
            return None
        return f"не обработаны до конца: {', '.join(docs)}; запуск {attempt} из {settings.DAILY_CONTINUE_MAX_ATTEMPTS}"

    def _deferred(self, name: str, reason: str) -> List[Dict[str, Any]]:
        """Этап отложен до последнего запуска за дату: ``status = deferred`` (сводка остаётся ``partial`` — документы
        не обработаны), результатов нет."""
        if name in self.stages_on:
            self.stages[name] = {"status": "deferred", "seconds": 0, "reason": reason}
        else:
            self.stages[name] = {"status": "skipped"}
        return []

    async def _resume(self, summary: Dict[str, Any]) -> Any:
        """Текст сводки моделью по фактам; при сбое — шаблон."""
        try:
            from configs.llm_client import get_llm
            from risk_monitoring.llm_json import LLMJson, reasoning_llm

            client, model = reasoning_llm(*get_llm())
            text = await LLMJson(client, model, concurrency=1).ask_text(
                RESUME_SYSTEM, json.dumps({"facts": summary_facts(summary), "note": RESUME_NOTE}, ensure_ascii=False),
                max_tokens=1500, temperature=0.2)
            return (text, True) if text else (default_resume(summary), False)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Текст сводки шаблоном: {type(e).__name__}: {e}")
            return default_resume(summary), False


def _percentile(values: Sequence[float], q: float) -> float:
    """Перцентиль ``q`` (0–1) по ближайшему рангу; пустой список — 0."""
    vals = sorted(values)
    if not vals:
        return 0.0
    import math

    return float(vals[min(len(vals) - 1, max(0, math.ceil(q * len(vals)) - 1))])


def file_timings_summary(records: Sequence[Dict[str, Any]], slowest: int = 10) -> Dict[str, Any]:
    """Сводка времени файлов прогона (``stages.files.timings``) по журналу анализатора (``AIFileAnalyzer.timing_log``).

    Учитываются файлы, которые действительно анализировались (не пропуски и не взятые из внутренней БД — те в
    журнал не попадают); прерванные по времени пачки — со ``status = interrupted``.

    Returns:
        Dict[str, Any]: ``analyzed``, ``interrupted``, ``p50_sec`` / ``p95_sec`` / ``max_sec`` / ``sum_sec`` (время
        файла с начала анализа), ``queue_p95_sec`` (ожидание места среди параллельных файлов), ``llm`` — запросов
        на файл в среднем, упавших, прерванных по пределу, секунд запросов и ожидания очереди к серверу модели
        (``gate_share`` — доля ожидания), ``steps_sec`` — секунды по этапам за все файлы (8 самых долгих),
        ``slowest`` — самые долгие файлы с тремя главными этапами.
    """
    recs = [r for r in records if isinstance(r, dict)]
    secs = [float(r.get("seconds") or 0) for r in recs]
    llm_tot: Dict[str, float] = {}
    steps: Dict[str, float] = {}
    for r in recs:
        for k, v in (r.get("llm") or {}).items():
            llm_tot[k] = llm_tot.get(k, 0) + float(v or 0)
        for k, v in (r.get("steps") or {}).items():
            steps[k] = steps.get(k, 0) + float(v or 0)
    n = len(recs)
    wait, busy = llm_tot.get("gate_wait_sec", 0.0), llm_tot.get("llm_sec", 0.0)
    out: Dict[str, Any] = {
        "analyzed": n,
        "interrupted": sum(1 for r in recs if r.get("status") == "interrupted"),
        "p50_sec": round(_percentile(secs, 0.5), 1), "p95_sec": round(_percentile(secs, 0.95), 1),
        "max_sec": round(max(secs), 1) if secs else 0.0, "sum_sec": round(sum(secs)),
        "queue_p95_sec": round(_percentile([float(r.get("queue_sec") or 0) for r in recs], 0.95), 1),
        "llm": {"requests_per_file": round(llm_tot.get("requests", 0) / n, 1) if n else 0.0,
                "requests": int(llm_tot.get("requests", 0)), "failed": int(llm_tot.get("failed", 0)),
                "deadline": int(llm_tot.get("deadline", 0)), "loop_cut": int(llm_tot.get("loop_cut", 0)),
                "llm_sec": round(busy), "gate_wait_sec": round(wait),
                "gate_share": round(wait / (wait + busy), 2) if wait + busy else 0.0},
        "steps_sec": {k: round(v) for k, v in sorted(steps.items(), key=lambda kv: -kv[1])[:8]},
    }
    # извлечение по профилю / источнику (19.11.2026): файлов и секунд извлечения моделью — эффект профилей и кода
    by_ex: Dict[str, List[float]] = {}
    for r in recs:
        if r.get("extraction"):
            acc = by_ex.setdefault(r["extraction"], [0, 0.0])
            acc[0] += 1
            acc[1] += float((r.get("steps") or {}).get("извлечение данных: модель") or 0)
    if by_ex:
        out["extraction"] = {k: {"files": int(v[0]), "model_sec": round(v[1]),
                                 "avg_sec": round(v[1] / v[0], 1) if v[0] else 0.0}
                             for k, v in sorted(by_ex.items(), key=lambda kv: -kv[1][1])[:12]}
    top = sorted(recs, key=lambda r: -float(r.get("seconds") or 0))[:slowest]
    out["slowest"] = [{"file_id": r.get("file_id"), "name": r.get("name"), "status": r.get("status"),
                       "sec": r.get("seconds"),
                       "llm_requests": int((r.get("llm") or {}).get("requests", 0)),
                       "steps": dict(sorted((r.get("steps") or {}).items(), key=lambda kv: -kv[1])[:3])}
                      for r in top]
    return out


def run_stage_brief(stages: Dict[str, Any]) -> Dict[str, Any]:
    """Кратко об этапах запуска для истории ``pipeline.runs``: ``{этап: [статус, секунды]}`` (+ P95 файлов).

    Раньше в истории были только время и статус запуска, и по выгрузке нельзя было понять, на что уходили прежние
    продолжения (17.11.2026).
    """
    out: Dict[str, Any] = {}
    for k, v in (stages or {}).items():
        if isinstance(v, dict) and v.get("status") and v.get("status") != "skipped":
            out[k] = [v.get("status"), v.get("seconds")]
    p95 = (((stages or {}).get("files") or {}).get("timings") or {}).get("p95_sec")
    if p95 is not None:
        out["files_p95_sec"] = p95
    return out


def carry_org_blocks(summary: Dict[str, Any], prev: Dict[str, Any]) -> None:
    """Этапы заказчиков и поставщиков отложены: в промежуточную сводку переносятся их блоки из сводки прошлого
    запуска за ту же дату (если там они есть) — чтобы сводка не «теряла» организации между продолжениями.

    Переносятся только блоки ``customers`` / ``suppliers``; пункты «внимания» по организациям и счётчики охвата
    считаются заново в последнем запуске. В ``summary["carried"]`` — что перенесено и из какого запуска.
    """
    carried = []
    for key in ("customers", "suppliers"):
        if not summary.get(key) and (prev or {}).get(key):
            summary[key] = prev[key]
            carried.append(key)
    if carried:
        summary["carried"] = {"blocks": carried,
                              "from_finished_at": ((prev or {}).get("pipeline") or {}).get("finished_at")}


def previous_runs(prev: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Прежние запуски прогона за дату из сохранённой сводки (или отметки оборванного запуска).

    Args:
        prev: Сохранённый ``ai_analysis`` за дату.

    Returns:
        List[Dict[str, Any]]: ``started_at``, ``finished_at``, ``status`` по порядку; оборванный — ``status = aborted``.
    """
    pipe = (prev or {}).get("pipeline") or {}
    runs = [dict(r) for r in pipe.get("runs") or []]
    if pipe.get("started_at") and not any(r.get("started_at") == pipe["started_at"] for r in runs):
        runs.append({"started_at": pipe["started_at"], "finished_at": pipe.get("finished_at") or pipe.get("heartbeat_at"),
                     "status": "aborted" if pipe.get("status") == "running" else pipe.get("status")})
    return runs


def running_fresh(stored: Optional[Dict[str, Any]], now: Optional[datetime] = None) -> bool:
    """Прогон за дату уже идёт: отметка «выполняется» с пульсом (``heartbeat_at``, иначе ``started_at``) моложе
    ``RUNNING_STALE_SECONDS``."""
    pipe = ((stored or {}).get("ai_analysis") or {}).get("pipeline") or {}
    if pipe.get("status") != "running":
        return False
    try:
        started = datetime.fromisoformat(str(pipe.get("heartbeat_at") or pipe.get("started_at")))
    except ValueError:
        return False
    now = now or (datetime.now(started.tzinfo) if started.tzinfo else datetime.now())
    return (now - started).total_seconds() < RUNNING_STALE_SECONDS


def completed(stored: Optional[Dict[str, Any]]) -> bool:
    """Сводка за дату уже готова и собрана по текущим правилам (``SCHEMA_VERSION``): сводка прежней версии
    устарела — повторный запуск её пересобирает."""
    pipe = (((stored or {}).get("ai_analysis") or {}).get("pipeline") or {})
    return pipe.get("status") == "completed" and pipe.get("schema_version") == SCHEMA_VERSION
