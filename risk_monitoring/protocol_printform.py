"""Паспорт печатной формы протокола ЕИС по XML протокола, без модели (16.12.2026).

Печатная форма протокола (PDF «Печатная форма протокола … .pdf») — это изображение XML протокола. Предложения
участников, допуск и места в XML есть в структурированном виде, а по тексту PDF модель их не извлекала: в схеме
извлечения нет поля для заявок, и протокол шёл профилем «прочий документ» (закупка 0372100032726000030, протокол
подачи ценовых предложений: «извлечено значений: 3», ни одной цены).

Теперь паспорт собирается из XML так же, как паспорт печатной формы контракта (:mod:`contract_printform`):

* реквизиты протокола — название, номер, номер закупки, даты размещения и процедуры, организация, разместившая
  протокол;
* предложения участников — в ``finances`` с видом ``offer_price`` («Ценовое предложение, заявка № N, место M»);
  участник, не подавший ценового предложения («(нет)» в печатной форме), — тоже: его цена равна НМЦК;
* НМЦК (из карточки закупки) и снижение лучшего предложения от неё;
* допуск, места и причины отказа — в ``other_data``;
* полный список заявок — в ``raw_data.bids`` (тот же разбор, что у блока «Заявки» карточки закупки:
  :func:`collusion.extract_bids`).

Формат результата — как у :func:`printform_passport.build` и :func:`contract_printform.build`, поэтому дашборду
менять ничего не нужно. «Где в документе» (``evidence.section``) — раздел печатной формы; ключ XML, откуда взято
значение, — в ``evidence.xml_path``. ФИО членов комиссии из XML в паспорт не попадают.

Чистые функции — тесты ``tests/test_rm_protocol_printform_1216.py``.
"""
from typing import Any, Dict, List, Optional, Tuple

from risk_monitoring import collusion

SECTION = "XML ЕИС"
# Версия паспорта: выше сохранённой — пересборка без модели (2 — участники без предложения, НМЦК и снижение,
# раздел печатной формы и ключ XML в «Где в документе»; 3 — в «Где в документе» только раздел, 16.12.2026)
PASSPORT_VERSION = 3
SUBJECT_MAX_CHARS = 2000
# Названия протоколов по тегу XML (как в шапке печатной формы); иначе — из типа печатной формы
TITLES = (
    ("SubmitOffers", "Протокол подачи ценовых предложений"),
    ("FinalPart", "Протокол подведения итогов определения поставщика (части заявок)"),
    ("Final", "Протокол подведения итогов определения поставщика"),
)
# Разделы печатной формы — для «Где в документе»
SEC_HEAD = "Сведения о протоколе"
SEC_OFFERS = "Сведения о поданных ценовых предложениях участника закупки"
SEC_APPS = "Сведения о заявках участников"
SEC_PUBLISHER = "Организатор"
SEC_NMCK = "Начальная (максимальная) цена контракта"
MAX_BIDS = 50          # заявок в паспорте (finances / other_data); весь список — в raw_data.bids и bids_total
REJECT_MAX_CHARS = 300


def _get(node: Any, *path: str) -> Any:
    """Значение по пути ключей словаря (``None``, если пути нет)."""
    for key in path:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node


def _date(value: Any) -> Optional[str]:
    """``ГГГГ-ММ-ДД`` из даты / даты-времени XML."""
    text = str(value or "").strip()
    return text[:10] if len(text) >= 10 and text[4] == "-" and text[7] == "-" else None


def _money_str(value: float) -> str:
    """Сумма с пробелами между разрядами и запятой: ``28 675 866 979,30``."""
    return f"{value:,.2f}".replace(",", " ").replace(".", ",")


def _ev(label: str, value: Any, section: str = SECTION, path: Optional[str] = None) -> Dict[str, Any]:
    """Доказательство «подпись значение»: раздел печатной формы и ключ XML, откуда взято значение.

    Args:
        label: Подпись значения.
        value: Значение (как в печатной форме).
        section: Раздел печатной формы.
        path: Ключ XML (``commonInfo/publishDTInEIS`` …); ``None`` — значение не из XML протокола.

    Returns:
        Dict[str, Any]: ``fragment``, ``section`` (раздел печатной формы — колонка «Где в документе»), ``page``,
        ``confidence``, ``xml_path`` (ключ XML отдельно, на экран не выводится; 16.12.2026 — в «Где в документе»
        оставлен только раздел).
    """
    return {"fragment": f"{label} {value}"[:300], "section": section, "page": None, "confidence": 1.0,
            "xml_path": path}


def _title(print_kind: Dict[str, Any], tag: str = "") -> str:
    """Название протокола: по тегу XML (как в шапке печатной формы), иначе из типа печатной формы
    («Печатная форма ЕИС: рассмотрены заявки …» → «Рассмотрены заявки …»)."""
    for key, title in TITLES:
        if key in (tag or ""):
            return title
    text = str(print_kind.get("type_decode") or "протокол").split(":", 1)[-1].strip()
    text = text.replace(" (изменение)", "")
    return (text[:1].upper() + text[1:]) if text else "Протокол"


def bids_of(tag: str, body: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Заявки любого протокола с заявками: итогового и промежуточных (подача ценовых предложений и т. п.).

    Args:
        tag: Тег корня XML протокола.
        body: Нормализованное тело XML.

    Returns:
        Optional[Dict[str, Any]]: ``{"auction", "bids"}`` (:func:`collusion.extract_bids`) или ``None``.
    """
    return collusion.extract_bids(tag, body, final_only=False)


def is_protocol_xml(tag: Optional[str], body: Any) -> bool:
    """XML протокола с заявками: паспорт по нему строится (иначе — по тексту печатной формы)."""
    return isinstance(body, dict) and bool(tag) and "Protocol" in str(tag) and bool(bids_of(str(tag), body))


def build(tag: str, body: Dict[str, Any], print_kind: Dict[str, Any],
          row: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Извлечённые данные и паспорт печатной формы протокола по XML протокола.

    Args:
        tag: Тег корня XML протокола.
        body: Нормализованное тело XML (:func:`xml_events.parse_xml`).
        print_kind: :func:`doc_kind.print_form_kind`.
        row: Строка ``files_meta.sql`` (номер и предмет закупки, если в XML их нет).

    Returns:
        Tuple[Dict, Dict]: ``extraction`` (``readability``, ``raw_data``) и ``profile`` — как у
        :func:`contract_printform.build`.
    """
    common = body.get("commonInfo") or {}
    parsed = bids_of(tag, body) or {"auction": False, "bids": []}
    bids: List[Dict[str, Any]] = parsed["bids"]
    number = common.get("docNumberExternal") or common.get("docNumber")
    purchase_number = common.get("purchaseNumber") or row.get("purchase_number")
    title = _title(print_kind, tag) + (f" № {number}" if number else "")
    nmck = None
    try:
        nmck = float(str(row.get("purchase_nmck")).replace(" ", "").replace(",", ".")) \
            if row.get("purchase_nmck") not in (None, "") else None
    except ValueError:
        nmck = None
    subject = (row.get("purchase_subject") or "")[:SUBJECT_MAX_CHARS] or None

    dates = []
    for label, kind, path in (
            ("Дата размещения протокола в ЕИС", "publication", "commonInfo/publishDTInEIS"),
            ("Дата проведения процедуры", "protocol", "commonInfo/procedureDT"),
            ("Начало подачи ценовых предложений", "bidding", "protocolInfo/procedureInfo/startDT"),
            ("Окончание подачи ценовых предложений", "bidding", "protocolInfo/procedureInfo/endDT"),
            ("Дата подписания протокола", "signing", "commonInfo/signDT")):
        value = _get(body, *path.split("/"))
        if _date(value):
            dates.append({"value": _date(value), "context": label, "kind": kind,
                          "evidence": _ev(label, _date(value), SEC_HEAD, path)})

    # заявки по месту (без места — в конце, по номеру заявки), как в таблице блока «Заявки»
    ordered = sorted(bids, key=lambda b: (b.get("rating") is None, b.get("rating") or 0, str(b.get("app_number") or "")))
    finances, other = [], []
    if nmck is not None:
        finances.append({"value": nmck, "currency": "RUB", "context": "Начальная (максимальная) цена контракта",
                         "kind": "nmck", "evidence": _ev("НМЦК", _money_str(nmck), SEC_NMCK + " (извещение)")})
    sec = SEC_OFFERS if "SubmitOffers" in (tag or "") else SEC_APPS
    apps_path = "protocolInfo/applicationsInfo/applicationInfo"
    for b in ordered[:MAX_BIDS]:
        place = f", место {b['rating']}" if b.get("rating") is not None else ""
        name = f"заявка № {b.get('app_number') or '—'}{place}"
        num_key = f"[appNumber={b.get('app_number')}]"
        if b.get("price") is not None:
            label = f"Ценовое предложение, {name}"
            src = str(b.get("price_src") or "applicationInfo/priceOffer/price").replace("applicationInfo",
                                                                                      "applicationInfo" + num_key, 1)
            finances.append({"value": float(b["price"]), "currency": "RUB", "context": label, "kind": "offer_price",
                             "evidence": _ev(label + ":", _money_str(float(b["price"])), sec,
                                             "protocolInfo/applicationsInfo/" + src)})
        elif nmck is not None:
            # ценового предложения нет («(нет)» в печатной форме): цена заявки — НМЦК (как в блоке «Заявки»)
            label = f"Ценовое предложение не подано, {name} (цена заявки — НМЦК)"
            finances.append({"value": nmck, "currency": "RUB", "context": label, "kind": "offer_price",
                             "evidence": _ev(label + ":", "(нет)", sec, f"{apps_path}{num_key} (нет priceOffer)")})
        else:
            text = f"{name[:1].upper() + name[1:]} — ценовое предложение не подано"
            other.append({"value": text, "evidence": _ev("", text, sec, f"{apps_path}{num_key}")})
        if b.get("admitted") is not None or b.get("reject"):
            status = "допущена" if b.get("admitted") else "отклонена"
            reason = f": {str(b['reject'])[:REJECT_MAX_CHARS]}" if b.get("reject") else ""
            text = f"{name[:1].upper() + name[1:]} — {status}{reason}"
            other.append({"value": text, "evidence": _ev("", text, SEC_APPS, f"{apps_path}{num_key}/admittedInfo")})
    priced = [b for b in bids if b.get("price") is not None]
    top = min(priced, key=lambda b: float(b["price"])) if priced else None
    drop = round((1 - float(top["price"]) / nmck) * 100, 2) if top and nmck else None
    if drop is not None and 0 <= drop <= 100:
        text = f"Снижение лучшего предложения от НМЦК: {drop:.2f} %".replace(".", ",")
        src = str(top.get("price_src") or "applicationInfo/priceOffer/price").replace(
            "applicationInfo", f"applicationInfo[appNumber={top.get('app_number')}]", 1)
        other.append({"value": text, "evidence": _ev("", text, sec, "protocolInfo/applicationsInfo/" + src)})

    organizations = []
    org = _get(body, "protocolPublisherInfo", "publisherOrg") or {}
    if isinstance(org, dict) and (org.get("fullName") or org.get("INN")):
        role = "заказчик" if _get(body, "protocolPublisherInfo", "publisherRole") == "CU" else "организатор"
        organizations.append({"role": role, "name": org.get("fullName"), "inn": org.get("INN"),
                              "kpp": org.get("KPP"), "ogrn": None, "address": org.get("postAddress"),
                              "evidence": _ev("Протокол разместил", org.get("fullName") or org.get("INN"),
                                              SEC_PUBLISHER, "protocolPublisherInfo/publisherOrg")})

    admitted = sum(1 for b in bids if b.get("admitted"))
    silent = sum(1 for b in bids if b.get("price") is None)
    winner = next((b for b in ordered if b.get("rating") == 1), None)
    summary = ". ".join(x for x in [
        title + (f" по закупке {purchase_number}" if purchase_number else ""),
        f"Заявок: {len(bids)}" + (f", допущено: {admitted}" if any(b.get("admitted") is not None for b in bids) else "")
        + (f", без ценового предложения: {silent}" if silent else ""),
        (f"Первое место — заявка № {winner.get('app_number')}, предложение {_money_str(float(winner['price']))} руб"
         if winner and winner.get("price") is not None else None),
    ] if x) + "."

    raw_data = {
        "document_name": {"value": title, "confidence": 1.0},
        "summary": summary,
        "contract_number": {"value": None, "evidence": None},
        "purchase_number": purchase_number,
        "protocol_number": number,
        "dates": dates,
        "finances": finances,
        "organizations": organizations,
        "procurement_subject": {"description": subject or "", "evidence": None, "items": []},
        "other_data": other,
        # полный разбор заявок — тот же, что у блока «Заявки» карточки закупки
        "bids": [{k: b.get(k) for k in ("app_number", "price", "last_offer_at", "admitted", "rating", "reject",
                                         "price_src")}
                 for b in ordered],
        "bids_total": len(bids),
        "auction": bool(parsed.get("auction")),
        "xml_tag": tag,
        "source": "print_form_xml",
        "passport_version": PASSPORT_VERSION,
    }
    extraction = {"readability": {"status": "allow", "readability_score": 1.0, "main_language": "ru", "issues": []},
                  "raw_data": raw_data}
    key_conditions = [{"name": d["context"], "value": d["value"], "section": d["evidence"]["section"]}
                      for d in dates] + \
                     [{"name": f["context"], "value": f"{_money_str(f['value'])} RUB", "section": f["evidence"]["section"]}
                      for f in finances]
    profile = {
        "resume": summary,
        "purpose": subject or title,
        "structure": {"main_sections": [], "has_tables": bool(bids), "has_appendices": False, "appendices": []},
        "key_conditions": key_conditions,
        "semantics": {"topics": [], "keywords": [], "classification": {}},
        "technical_objects": {"brands": [], "models": [], "manufacturers": [], "standards": []},
        "assessment": {},
        "recommendations": [],
        "confidence": 1.0,
        "source": "print_form_xml",
    }
    return extraction, profile


def is_stale(ai_analysis: Optional[Dict[str, Any]], row: Dict[str, Any]) -> bool:
    """Сохранённый паспорт печатной формы протокола, собранный не по XML (моделью или правилами по тексту) или по XML
    прошлой версией паспорта.

    Такой результат пересобирается без модели (:meth:`AIFileAnalyzer._needs_rebuild`). Если XML протокола
    при пересборке не найдётся или заявок в нём нет, паспорт снова строится по тексту и помечается
    ``raw_data.protocol_xml = false`` — повторно не пересобирается.

    Args:
        ai_analysis: Результат из ``ai_rm_results``.
        row: Строка ``files_meta.sql``.

    Returns:
        bool: ``True`` — печатная форма протокола, связанная с XML, с паспортом не из XML или из XML старой
        версии (``raw_data.passport_version`` < ``PASSPORT_VERSION``).
    """
    if not isinstance(ai_analysis, dict) or not row.get("xml_source_id"):
        return False
    raw = ai_analysis.get("raw_data")
    if not isinstance(raw, dict) or raw.get("protocol_xml") is False:
        return False
    from risk_monitoring import doc_kind

    # сначала — что это печатная форма протокола (паспорт контракта из XML тоже source = print_form_xml)
    kind = doc_kind.print_form_kind(row) if doc_kind.is_print_form(row) else None
    if not kind or kind.get("group") != "protocol":
        return False
    if raw.get("source") == "print_form_xml":
        # паспорт из XML, но старой версии — пересобрать (новые поля, «Где в документе»)
        return int(raw.get("passport_version") or 1) < PASSPORT_VERSION
    return True
