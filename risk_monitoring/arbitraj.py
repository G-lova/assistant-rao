"""Арбитражные дела организации по данным модуля КАД портала (``arbitraj_*``), 17.12.2026.

Портал проверяет организации по ИНН в картотеке арбитражных дел (kad.arbitr.ru) и сохраняет дела, их стороны
с ИНН, предмет спора, сумму иска и судебные акты. Сервис по этим данным строит блок ``arbitration`` в секциях
``customer`` и ``supplier`` профиля организации:

* ``checked`` — когда и с каким итогом проверяли ИНН (без проверки блока нет: «дел нет» ≠ «не проверяли»);
* ``summary`` — дела за ``ARBITRAJ_YEARS`` лет: всего, истец / ответчик, споры с контрагентами по закупкам системы,
  суммы исков, проигранные иски, идущие дела;
* ``items`` — последние дела: номер, дата, роль, контрагент-организация, категория, предмет, сумма, исход, ссылка
  на карточку КАД и, если найден, контракт системы (по контрагенту и номеру контракта из предмета спора);
* ``signals`` — признаки на калибровке (в балл не входят, ``in_score = false``): поставщика часто судят заказчики
  (``BEH-002``), заказчика часто судят поставщики (``BEH-001``).

Персональные данные: стороны-физлица и ИП (ИНН из 12 цифр), третьи лица и судьи в блок не попадают —
только организации с ИНН из 10 цифр.

Чистые функции — тесты ``tests/test_rm_arbitraj_1217.py``.
"""
import re
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence

KAD_CARD_URL = "https://kad.arbitr.ru/Card/{case_id}"
MAIN_ROLES = ("plaintiff", "defendant")
ROLE_NAMES = {"plaintiff": "истец", "defendant": "ответчик"}

# «… контракта № 001/24-Э от 30.01.2024 …», «по контракту №0373…», «договор № 12-ОК от …»
CONTRACT_REF_RE = re.compile(
    r"(?:контракт|договор)\w*\s*(?:№|N|номер)\s*([0-9A-Za-zА-Яа-яЁё/_\-.]{2,40}?)(?=[\s,;:)]|$)"
    r"(?:\s+от\s+(\d{2}\.\d{2}\.\d{4}))?", re.IGNORECASE)


def _as_json(value: Any) -> Any:
    """JSON-поле строки БД: словарь/список или строка JSON."""
    if isinstance(value, (dict, list)) or value is None:
        return value
    import json

    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return None


def _num(value: Any) -> Optional[float]:
    """Число из значения БД; 0 и пусто — ``None`` (КАД ставит 0 вместо «нет данных»)."""
    try:
        v = float(str(value).replace(" ", "").replace(",", "."))
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


def _date(value: Any) -> Optional[str]:
    """``ГГГГ-ММ-ДД`` из даты БД или ``ДД.ММ.ГГГГ`` КАД."""
    if isinstance(value, (date, datetime)):
        return value.strftime("%Y-%m-%d")
    text = str(value or "").strip()
    if re.match(r"\d{4}-\d{2}-\d{2}", text):
        return text[:10]
    m = re.match(r"(\d{2})\.(\d{2})\.(\d{4})", text)
    return f"{m.group(3)}-{m.group(2)}-{m.group(1)}" if m else None


def is_org_inn(inn: Any) -> bool:
    """ИНН организации (10 цифр). ИНН физлица / ИП (12 цифр) — персональные данные, в блок не попадает."""
    return bool(re.fullmatch(r"\d{10}", str(inn or "").strip()))


def outcome(decision: Optional[str]) -> Optional[Dict[str, Any]]:
    """Исход по названию решения КАД.

    Args:
        decision: ``DecisionTypeName`` («Иск удовлетворить полностью», «В иске отказать полностью» …).

    Returns:
        Optional[Dict]: ``{"text", "claim_granted"}`` — ``claim_granted``: ``True`` (иск удовлетворён полностью или
        частично), ``False`` (отказано), ``None`` (прекращено, без рассмотрения, мировое и т. п.).
    """
    text = str(decision or "").strip()
    if not text or text.lower() == "null":
        return None
    low = text.lower()
    if "отказать" in low and "удовлетвор" not in low:
        granted: Optional[bool] = False
    elif "удовлетвор" in low or "привлечь" in low or "взыскать" in low:
        # «Привлечь к административной ответственности» — требование к ответчику удовлетворено
        granted = True
    else:
        granted = None
    return {"text": text, "claim_granted": granted}


def contract_refs(subject: Optional[str]) -> List[Dict[str, Optional[str]]]:
    """Номера и даты контрактов из предмета спора («… контракта № 001/24-Э от 30.01.2024 …»)."""
    out = []
    for m in CONTRACT_REF_RE.finditer(subject or ""):
        number = m.group(1).strip(".-/")
        if number and any(ch.isdigit() for ch in number):
            out.append({"number": number, "date": _date(m.group(2)) if m.group(2) else None})
    return out


def normalize(case_rows: Sequence[Dict[str, Any]],
              act_rows: Sequence[Dict[str, Any]] = ()) -> List[Dict[str, Any]]:
    """Дела из ``arbitraj_cases.sql`` и ``arbitraj_acts.sql``: одно дело — одна запись, стороны — организации.

    Returns:
        List[Dict[str, Any]]: ``case_id``, ``number``, ``registered_at``, ``status``, ``active``, ``category``,
        ``claim_amount``, ``subject``, ``next_hearing_at``, ``checked_at``, ``parties`` (``inn``, ``name``,
        ``role`` — только организации в роли истца или ответчика), ``outcome`` (последний акт первой инстанции,
        иначе последний акт), ``contract_refs``.
    """
    acts: Dict[str, List[Dict[str, Any]]] = {}
    for a in act_rows:
        acts.setdefault(str(a.get("case_id")), []).append(a)
    cases: Dict[str, Dict[str, Any]] = {}
    for r in case_rows:
        cid = str(r.get("case_id") or "")
        if not cid:
            continue
        search = _as_json(r.get("search_data")) or {}
        parties = []
        for p in search.get("parties") or []:
            if p.get("role") in MAIN_ROLES and is_org_inn(p.get("inn")):
                parties.append({"inn": str(p["inn"]).strip(), "name": p.get("name"), "role": p["role"]})
        known = cases.get(cid)
        if known:
            # дело нашлось ещё одной проверкой — добавляем стороны, которых не было
            have = {(p["inn"], p["role"]) for p in known["parties"]}
            known["parties"] += [p for p in parties if (p["inn"], p["role"]) not in have]
            continue
        case_acts = sorted(acts.get(cid, []), key=lambda a: str(a.get("document_date") or ""))
        first = [a for a in case_acts if str(a.get("instance_level") or "") == "1"]
        last = (first or case_acts)[-1] if case_acts else None
        subject = (r.get("dispute_subject") or "").strip() or None
        cases[cid] = {
            "case_id": cid,
            "number": r.get("number"),
            "registered_at": _date(r.get("registered_at")) or _date(search.get("registered")),
            "status": r.get("status_text"),
            "active": None if r.get("is_active") is None else bool(int(r["is_active"])),
            "category": r.get("category") if r.get("category") not in (None, "null") else None,
            "claim_amount": _num(r.get("claim_amount")),
            "subject": subject,
            "next_hearing_at": _date(r.get("next_hearing_at")),
            "checked_at": str(r.get("checked_at") or "")[:19] or None,
            "parties": parties,
            "outcome": outcome(last.get("decision")) if last else None,
            "contract_refs": contract_refs(subject),
        }
    return list(cases.values())


def by_inn(cases: Iterable[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    """Дела по ИНН сторон-организаций."""
    out: Dict[str, List[Dict[str, Any]]] = {}
    for c in cases:
        for inn in {p["inn"] for p in c["parties"]}:
            out.setdefault(inn, []).append(c)
    return out


def checks_by_inn(rows: Sequence[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Последняя проверка КАД по ИНН (``arbitraj_checks.sql``)."""
    return {str(r["inn"]).strip(): {"status": r.get("status"), "error_code": r.get("error_code"),
                                    "finished_at": str(r.get("finished_at") or "")[:19] or None,
                                    "period_from": r.get("period_from") if r.get("period_from") != "null" else None,
                                    "period_to": r.get("period_to") if r.get("period_to") != "null" else None}
            for r in rows if r.get("inn")}


def _link(case: Dict[str, Any], counter_inn: Optional[str],
          contracts: Sequence[Dict[str, Any]], counter_key: str) -> Optional[Dict[str, Any]]:
    """Контракт системы, о котором спор: тот же контрагент и номер контракта из предмета спора."""
    if not counter_inn or not case["contract_refs"]:
        return None
    numbers = {re.sub(r"\s+", "", r["number"]).lower() for r in case["contract_refs"]}
    for c in contracts:
        if str(c.get(counter_key) or "").strip() != counter_inn:
            continue
        num = re.sub(r"\s+", "", str(c.get("contract_number") or "")).lower()
        if num and (num in numbers or any(n.endswith(num) or num.endswith(n) for n in numbers if len(n) >= 4)):
            return {"contract_id": c.get("id"), "number": c.get("number"), "contract_number": c.get("contract_number")}
    return None


def section(inn: str, role: str, cases: Sequence[Dict[str, Any]], check: Optional[Dict[str, Any]],
            contracts: Sequence[Dict[str, Any]], settings: Any,
            today: Optional[date] = None) -> Optional[Dict[str, Any]]:
    """Блок ``arbitration`` секции ``customer`` или ``supplier``.

    Args:
        inn: ИНН организации.
        role: ``customer`` или ``supplier`` — контрагенты по закупкам системы: для заказчика — его поставщики,
            для поставщика — его заказчики.
        cases: Дела, где организация — сторона (:func:`by_inn`).
        check: Последняя проверка КАД по ИНН (:func:`checks_by_inn`). ``None`` — ИНН не проверяли: блок есть,
            только если дела нашлись проверками других организаций (``coverage = partial`` — список неполный).
        contracts: Закупки секции (``customer_contracts.sql`` / ``supplier_contracts.sql``).
        settings: ``ARBITRAJ_YEARS``, ``ARBITRAJ_SIGNAL_MIN``, ``ARBITRAJ_ITEMS_MAX``, ``ARBITRAJ_SUBJECT_MAX``.
        today: Дата расчёта (для тестов).

    Returns:
        Optional[Dict[str, Any]]: ``checked``, ``coverage`` (``full`` — ИНН проверен, ``partial`` — дела из
        проверок других организаций), ``summary``, ``items``, ``signals``, ``in_score``; ``None`` — ни проверки,
        ни дел.
    """
    if not check and not any(p["inn"] == inn for c in cases for p in c["parties"]):
        return None
    today = today or date.today()
    years = int(getattr(settings, "ARBITRAJ_YEARS", 3))
    since = (today - timedelta(days=365 * years)).isoformat()
    counter_key = "supplier_inn" if role == "customer" else "customer_inn"
    partners = {str(c.get(counter_key) or "").strip() for c in contracts} - {""}
    rows = []
    for c in cases:
        mine = [p for p in c["parties"] if p["inn"] == inn]
        if not mine or (c["registered_at"] and c["registered_at"] < since):
            continue
        my_role = mine[0]["role"]
        others = [p for p in c["parties"] if p["inn"] != inn and p["role"] != my_role]
        counter = others[0] if others else None
        partner = bool(counter and counter["inn"] in partners)
        granted = (c.get("outcome") or {}).get("claim_granted")
        rows.append({**c, "my_role": my_role, "counter": counter, "partner": partner,
                     # проиграл: ответчик при удовлетворённом иске, истец при отказе
                     "lost": (my_role == "defendant" and granted is True) or (my_role == "plaintiff" and granted is False),
                     "contract": _link(c, counter["inn"] if counter else None, contracts, counter_key)})
    rows.sort(key=lambda r: str(r["registered_at"] or ""), reverse=True)

    def total(sel: Iterable[Dict[str, Any]]) -> float:
        return round(sum(r["claim_amount"] or 0 for r in sel), 2)

    defendant = [r for r in rows if r["my_role"] == "defendant"]
    vs_partners = [r for r in defendant if r["partner"]]
    summary = {
        "years": years,
        "since": since,
        "total": len(rows),
        "as_plaintiff": sum(1 for r in rows if r["my_role"] == "plaintiff"),
        "as_defendant": len(defendant),
        "with_partners": sum(1 for r in rows if r["partner"]),
        "defendant_vs_partners": len(vs_partners),
        "claims_as_defendant": total(defendant),
        "lost": sum(1 for r in rows if r["lost"]),
        "active": sum(1 for r in rows if r.get("active") or r.get("next_hearing_at")),
        "linked_contracts": sum(1 for r in rows if r["contract"]),
    }
    subject_max = int(getattr(settings, "ARBITRAJ_SUBJECT_MAX", 300))
    items = [{
        "number": r["number"],
        "registered_at": r["registered_at"],
        "role": r["my_role"],
        "role_name": ROLE_NAMES[r["my_role"]],
        "counterparty": ({"inn": r["counter"]["inn"], "name": r["counter"]["name"], "partner": r["partner"]}
                         if r["counter"] else None),
        "category": r["category"],
        "subject": (r["subject"] or "")[:subject_max] or None,
        "claim_amount": r["claim_amount"],
        "status": r["status"],
        "outcome": (r.get("outcome") or {}).get("text"),
        "lost": r["lost"],
        "next_hearing_at": r["next_hearing_at"],
        "contract": r["contract"],
        "kad_url": KAD_CARD_URL.format(case_id=r["case_id"]),
    } for r in rows[:int(getattr(settings, "ARBITRAJ_ITEMS_MAX", 20))]]

    signals = []
    minimum = int(getattr(settings, "ARBITRAJ_SIGNAL_MIN", 2))
    if len(vs_partners) >= minimum:
        who = "заказчики системы судились с поставщиком" if role == "supplier" \
            else "поставщики системы судились с заказчиком"
        signals.append({
            "rule_id": "BEH-002" if role == "supplier" else "BEH-001",
            "signal": "arbitration_defendant",
            "level": 0.6 if sum(1 for r in vs_partners if r["lost"]) >= minimum else 0.4,
            "title": ("Иски заказчиков к поставщику" if role == "supplier" else "Иски поставщиков к заказчику")
                     + f": {len(vs_partners)} за {years} г.",
            "description": f"За {years} г. {who} {len(vs_partners)} раз (ответчик), "
                           f"проиграно {sum(1 for r in vs_partners if r['lost'])}, "
                           f"сумма исков {total(vs_partners):,.2f} руб".replace(",", " "),
            "cases": [r["number"] for r in vs_partners[:10]],
        })
    if not check and not rows:
        return None
    return {
        "checked": check,
        # partial: ИНН сам не проверялся, дела найдены проверками его контрагентов — список неполный
        "coverage": "full" if check else "partial",
        "summary": summary,
        "items": items,
        "signals": signals,
        "in_score": False,          # признаки на калибровке: в балл не входят
        "source": "kad",
    }
