"""Аналитика организации на дату (этап 4 «анализа на дату», 30.11.2026; с 01.12.2026 — на каждый день).

Профиль организации (``OrgAnalyzer``) строится по её закупкам за период аналитики: признаки из карточек ЕИС
(``customer_contracts.sql``) и балл, зона и риски каждой закупки. Внешняя система хранит и то и другое только
текущим. На дату D профиль собирается так:

* **закупки** — опубликованные в окне ``[D − период, D]`` (``date_public``);
* **балл, зона и риски закупки** — из ряда «история на даты» (``rm_snapshots``, ``source = history``) на D. Нет
  среза на D (история не посчитана или к D событий ЕИС не было) — закупка считается не оценённой;
* **признаки контракта** — по стадии закупки на D из того же среза: до заключения контракта (стадии «определение
  поставщика», «заключение контракта», отмена, неудача) у закупки нет поставщика, цены, номера контракта,
  расторжения, пеней и изменений; на стадии «определение поставщика» ещё и сведений протокола (число заявок,
  одна заявка, снижение); сведения о расторжении — только если на D закупка уже расторгнута. Пени и изменения
  после заключения датировать нечем — они остаются текущими (``approximations``);
* **жалобы и проверки** — с датой не позже D.

Чистые функции; сборку выполняет :meth:`risk_monitoring.org_analyzer.OrgAnalyzer.history`.
"""
import calendar
import json
from datetime import date
from typing import Any, Dict, List, Optional, Sequence, Tuple

PRE_CONTRACT = {"notice", "award", "cancelled", "failed"}
CONTRACT_FIELDS = ("contract_number", "contract_price", "contract_date", "supplier_inn", "supplier_kpp",
                   "supplier_name", "supplier_status", "term_code", "penalty_fact", "mod_reason_code")
PROTOCOL_FIELDS = ("single_app_flag", "app_count", "win_discount_pct")


def month_ends(since: date, until: date) -> List[date]:
    """Последние дни месяцев от ``since`` до ``until`` включительно; последний — сам ``until``.

    Args:
        since: Начало ряда.
        until: Конец ряда.

    Returns:
        List[date]: Даты ряда по возрастанию.
    """
    out, y, m = [], since.year, since.month
    while True:
        d = date(y, m, calendar.monthrange(y, m)[1])
        if d >= until:
            break
        if d >= since:
            out.append(d)
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    out.append(until)
    return out


def days(since: date, until: date) -> List[date]:
    """Каждый день от ``since`` до ``until`` включительно."""
    from datetime import timedelta

    return [since + timedelta(days=i) for i in range((until - since).days + 1)] if until >= since else [until]


def series_dates(since: date, until: date, step: str = "day") -> List[date]:
    """Даты ряда организации: ``day`` — каждый день (по умолчанию, 01.12.2026: профиль меняется и без событий —
    закупки выходят из окна периода), ``month`` — конец каждого месяца (быстрее в 30 раз).

    Raises:
        ValueError: Неизвестный шаг.
    """
    if step == "day":
        return days(since, until)
    if step == "month":
        return month_ends(since, until)
    raise ValueError(f"шаг ряда — day или month, не {step!r}")


def window_start(on: date, months: int) -> date:
    """Начало окна аналитики на дату (как ``OrgAnalyzer.since``: 30,44 дня в месяце)."""
    from datetime import timedelta

    return on - timedelta(days=round(30.44 * months))


def _day(v: Any) -> Optional[date]:
    """Дата из строки или даты."""
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v or "")[:10])
    except ValueError:
        return None


def row_on(row: Dict[str, Any], snap: Optional[Dict[str, Any]]) -> Tuple[Dict[str, Any], bool]:
    """Строка закупки организации на дату: балл, зона и риски — из среза; признаки контракта — по стадии.

    Args:
        row: Строка ``customer_contracts.sql`` / ``supplier_contracts.sql``.
        snap: Срез закупки «история на даты» на дату или ``None``.

    Returns:
        Tuple[Dict[str, Any], bool]: Строка на дату и признак «датирована по срезу» (без среза — признаки
        карточки текущие, оценки нет).
    """
    r = dict(row)
    if not snap:
        for k in ("score", "zone", "risk_codes", "risk_levels", "risk_confidences", "risk_sources"):
            r[k] = None
        return r, False
    risks = [x for x in snap.get("risks") or [] if isinstance(x, dict)]
    if not risks and snap.get("risk_codes"):
        # срез до 30.11.2026 без подробностей риска: сила по весу (уверенность 1)
        w = snap.get("risk_weights") or {}
        risks = [{"rule_id": c, "level": w.get(c), "confidence": 1.0, "sources": None} for c in snap["risk_codes"]]
    r.update(score=snap.get("score"), zone=snap.get("zone"),
             risk_codes=json.dumps([x["rule_id"] for x in risks]),
             risk_levels=json.dumps([x.get("level") for x in risks]),
             risk_confidences=json.dumps([x.get("confidence") for x in risks]),
             risk_sources=json.dumps([x.get("sources") for x in risks]))
    stage = snap.get("stage")
    if stage in PRE_CONTRACT:
        for k in CONTRACT_FIELDS:
            r[k] = None
    if stage == "notice":
        for k in PROTOCOL_FIELDS:
            r[k] = None
    if stage != "terminated":
        r["term_code"] = None
    return r, True


def rows_on(rows: Sequence[Dict[str, Any]], snaps: Dict[int, Dict[str, Any]], on: date,
            months: int) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """Закупки организации на дату: окно публикации и строки на дату (:func:`row_on`).

    Args:
        rows: Строки закупок (текущие).
        snaps: Срезы закупок на дату (``id → срез``).
        on: Дата.
        months: Период аналитики, месяцев.

    Returns:
        Tuple[List[Dict[str, Any]], Dict[str, int]]: Строки и счётчики (``contracts``, ``dated`` — со срезом,
        ``undated`` — без среза).
    """
    start = window_start(on, months)
    out, dated = [], 0
    for row in rows:
        pub = _day(row.get("date_public"))
        if pub is None or pub < start or pub > on:
            continue
        r, ok = row_on(row, snaps.get(int(row["id"])) if row.get("id") is not None else None)
        dated += ok
        out.append(r)
    return out, {"contracts": len(out), "dated": dated, "undated": len(out) - dated}


def complaints_on(items: Sequence[Dict[str, Any]], on: date) -> List[Dict[str, Any]]:
    """Жалобы с датой не позже ``on`` (``org_profile.complaints``)."""
    return [c for c in items if (_day(c.get("date")) or date.max) <= on]
