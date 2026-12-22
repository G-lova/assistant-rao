"""Признаки сговора на торгах по открытым данным ЕИС (10.12.2026, план «признаки сговора на торгах»).

В открытом итоговом протоколе (``epProtocolEF2020Final`` — электронный аукцион, ``epProtocolEZK2020Final`` —
запрос котировок, ``epProtocolEOK2020Final`` — открытый конкурс в электронной форме и др.) по каждой заявке есть
номер, ценовое предложение, допуск и место, но нет ИНН участника: участники — только в протоколе «с информацией об
участниках» (``…FinalPart``), который получает заказчик и который в нашу выгрузку не попадает. Поэтому признаки
строятся без ИНН проигравших:

* **подставные предложения** (закупка, BEH-005) — два и более допущенных участника, а цена почти не снизилась;
  сильнее, если проигравшие в аукционе не подали ни одного предложения;
* **«уклонился — заключил второй»** (закупка, данные для NET-003 поставщика) — ИНН уклонившегося есть в протоколе
  (акте) признания уклонившимся, ИНН второго — в контракте;
* **ротация победителей** у заказчика (BEH-005) и **повторяющийся сценарий** (BEH-003) — по контрактам заказчика,
  :mod:`risk_monitoring.org_profile`.

Признак — не вывод о сговоре, а повод проверить закупку. Пороги — ``COLLUSION_*`` в ``configs/settings.py``; пока
``COLLUSION_IN_SCORE`` выключен, признаки закупки показываются, но в балл не входят (``not_in_score``, причина
``calibration``).

Модуль без ввода-вывода: разбор тела XML (:func:`extract_bids`, :func:`evasion_party`), строки для ``rm_bids``
(:func:`bid_rows`) и признаки по строкам (:func:`purchase_signals`).
"""
import re
from datetime import date
from typing import Any, Dict, Iterable, List, Optional, Sequence

# Итоговые протоколы с заявками и ценами (схемы 16.3–17.0, IntegrationEPTypes: applicationsInfo/applicationInfo).
# Протоколы «с информацией об участниках» (…FinalPart) — тот же разбор, ИНН участника берётся, если есть.
FINAL_PROTOCOL_RE = re.compile(r"^(ep|epClosed)Protocol(EF|EZK|EOK|EZT|EMZ|EZakA|EZakK|EZakP)?\d{4}Final(Part)?$")
# Протокол (акт, уведомление) признания участника уклонившимся (то же, что purchase_status.EVASION_BASIS_TAGS)
EVASION_TAGS = {"epProtocolDeviation", "pprf615ActDeviation", "pprf615ActEvasion", "cpNoticeDeviation",
                "cpNoticeEvasion"}
# Способ по тегу протокола: в аукционе есть ход торгов (предложения участников), в остальных — одна цена заявки
AUCTION_RE = re.compile(r"Protocol(EF|EZakA)\d{4}Final", re.I)


def _num(v: Any) -> Optional[float]:
    """Число из строки ЕИС (``1234.56`` / ``1 234,56``); пусто — ``None``."""
    if v is None or isinstance(v, (dict, list)):
        return None
    s = re.sub(r"[\s ]", "", str(v)).replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def _int(v: Any) -> Optional[int]:
    """Целое из строки; пусто — ``None``."""
    n = _num(v)
    return int(n) if n is not None else None


def _as_list(v: Any) -> List[Any]:
    """Повторяющийся элемент XML (``xmltodict``: один — словарь, несколько — список) → список."""
    if v is None:
        return []
    return v if isinstance(v, list) else [v]


def _get(d: Any, *path: str) -> Any:
    """Значение по пути в словаре (без списков)."""
    cur = d
    for p in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(p)
    return cur


def _find_applications(body: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Заявки протокола: ``protocolInfo/applicationsInfo/applicationInfo`` (в разных схемах — на разной глубине)."""
    stack = [body]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if "applicationsInfo" in node and isinstance(node["applicationsInfo"], (dict, list)):
                apps = []
                for block in _as_list(node["applicationsInfo"]):
                    apps += [a for a in _as_list(_get(block, "applicationInfo")) if isinstance(a, dict)]
                if apps:
                    return apps
            stack.extend(v for v in node.values() if isinstance(v, (dict, list)))
        elif isinstance(node, list):
            stack.extend(node)
    return []


def _participants(body: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Участники по номеру заявки — только в протоколе «с информацией об участниках» (``appParticipantsInfo``)."""
    out: Dict[str, Dict[str, Any]] = {}
    stack = [body]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if "appParticipantInfo" in node:
                for p in _as_list(node["appParticipantInfo"]):
                    if not isinstance(p, dict) or not p.get("appNumber"):
                        continue
                    inn = None
                    for k in ("INN", "inn"):
                        stack2 = [p.get("participantInfo")]
                        while stack2 and not inn:
                            n2 = stack2.pop()
                            if isinstance(n2, dict):
                                if isinstance(n2.get(k), str):
                                    inn = n2[k]
                                stack2.extend(v for v in n2.values() if isinstance(v, (dict, list)))
                            elif isinstance(n2, list):
                                stack2.extend(n2)
                    out[str(p["appNumber"])] = {"inn": inn}
            stack.extend(v for v in node.values() if isinstance(v, (dict, list)))
        elif isinstance(node, list):
            stack.extend(node)
    return out


def extract_bids(tag: str, body: Dict[str, Any], final_only: bool = True) -> Optional[Dict[str, Any]]:
    """Заявки итогового протокола: номер, цена, последнее предложение, допуск, место, причина отказа.

    Args:
        tag: Тег документа.
        body: Нормализованное тело XML (:func:`xml_events.parse_xml`).
        final_only: Только итоговый протокол (признаки сговора, ``rm_bids``). ``False`` — любой протокол с
            заявками, например протокол подачи ценовых предложений (``priceOffer``): для паспорта печатной формы
            протокола (:mod:`protocol_printform`, 16.12.2026).

    Returns:
        Optional[Dict[str, Any]]: ``{"auction": bool, "bids": [...]}`` или ``None`` — не итоговый протокол или
        заявок в нём нет. Заявка: ``app_number``, ``app_at``, ``price`` (сумма предложения; в аукционе — последнее
        предложение, если суммы нет), ``last_offer`` и ``last_offer_at`` (аукцион), ``admitted`` (``True`` /
        ``False`` / ``None`` — не указано), ``rating``, ``reject`` (причины отказа, до 300 знаков), ``inn``
        (только в протоколе с участниками).
    """
    if final_only and not FINAL_PROTOCOL_RE.match(tag or ""):
        return None
    apps = _find_applications(body)
    if not apps:
        return None
    parties = _participants(body)
    bids: List[Dict[str, Any]] = []
    for a in apps:
        common = a.get("commonInfo") or {}
        number = common.get("appNumber") or a.get("appNumber")
        admitted_info = a.get("admittedInfo") or {}
        adm = admitted_info.get("appAdmittedInfo") or admitted_info.get("singleAppAdmittedInfo")
        not_adm = admitted_info.get("appNotAdmittedInfo")
        # итоговый протокол — lastPriceOffer; протокол подачи ценовых предложений — priceOffer (в итоговом его нет)
        offer_key = "lastPriceOffer" if a.get("lastPriceOffer") else ("priceOffer" if a.get("priceOffer") else None)
        offer = a.get(offer_key) if offer_key else {}
        price = _num(a.get("finalPrice"))
        # ключ XML, из которого взята цена, — для «Где в документе» паспорта печатной формы (16.12.2026)
        price_src = "applicationInfo/finalPrice" if price is not None else None
        if price is None and isinstance(adm, dict):
            price = _num(adm.get("finalPrice"))
            price_src = "applicationInfo/admittedInfo/appAdmittedInfo/finalPrice" if price is not None else None
        last = _num(offer.get("price")) if isinstance(offer, dict) else None
        if price is None and last is not None:
            price_src = f"applicationInfo/{offer_key}/price"
        admitted: Optional[bool] = None
        if isinstance(adm, dict):
            flag = adm.get("admitted")
            admitted = (str(flag).lower() != "false") if flag is not None else True
        if not_adm is not None:
            admitted = False
        reasons = []
        for r in _as_list(_get(not_adm, "appRejectedReasonsInfo", "appRejectedReasonInfo")):
            text = r if isinstance(r, str) else " ".join(str(v) for v in (r or {}).values() if isinstance(v, str))
            if text:
                reasons.append(text)
        bids.append({
            "app_number": str(number) if number is not None else None,
            "app_at": common.get("appDT"),
            "price": price if price is not None else last,
            "last_offer": last,
            "last_offer_at": offer.get("date") if isinstance(offer, dict) else None,
            "admitted": admitted,
            # место: у допущенной заявки итогового протокола; в протоколе подачи предложений — в commonInfo
            "rating": (_int(adm.get("appRating")) if isinstance(adm, dict) else None) or _int(common.get("appRating")),
            "reject": "; ".join(reasons)[:300] or None,
            "inn": (parties.get(str(number)) or {}).get("inn"),
            "price_src": price_src,
        })
    return {"auction": bool(AUCTION_RE.search(tag)), "bids": bids}


def evasion_party(tag: str, facts: Dict[str, Any]) -> Optional[str]:
    """ИНН участника, признанного уклонившимся (из сведений протокола/акта уклонения), или ``None``."""
    if tag not in EVASION_TAGS:
        return None
    inn = str(facts.get("supplier_inn") or "").strip()
    return inn if re.fullmatch(r"\d{10}|\d{12}", inn) else None


def bid_rows(env: str, xml_id: int, card_id: Optional[int], tag: str, protocol_at: Any,
             parsed: Optional[Dict[str, Any]], evaded_inn: Optional[str] = None) -> List[Dict[str, Any]]:
    """Строки ``rm_bids`` по одному XML: заявки протокола (``kind = bid``) или уклонившийся (``kind = evasion``).

    Args:
        env: Окружение.
        xml_id: id XML (``risk_monitoring_eis_xml_sources``).
        card_id: Закупка.
        tag: Тег XML.
        protocol_at: Дата протокола.
        parsed: Результат :func:`extract_bids`.
        evaded_inn: Результат :func:`evasion_party`.
    """
    day = str(protocol_at or "")[:10] or None
    base = {"env": env, "xml_id": int(xml_id), "card_id": int(card_id) if card_id else None, "xml_tag": tag,
            "protocol_at": day}
    if evaded_inn:
        return [{**base, "kind": "evasion", "participant_inn": evaded_inn}]
    if not parsed:
        return []
    auction = bool(parsed.get("auction"))
    return [{**base, "kind": "bid", "auction": auction, "app_number": b.get("app_number"), "price": b.get("price"),
             "last_offer": b.get("last_offer"), "admitted": b.get("admitted"), "rating": b.get("rating"),
             "reject": b.get("reject"), "participant_inn": b.get("inn")} for b in parsed.get("bids") or []]


def _latest_protocol(rows: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Заявки последнего итогового протокола закупки (по дате, затем по id XML)."""
    bids = [r for r in rows if r.get("kind") == "bid"]
    if not bids:
        return []
    last = max(bids, key=lambda r: (str(r.get("protocol_at") or ""), int(r.get("xml_id") or 0)))
    return [r for r in bids if r.get("xml_id") == last.get("xml_id")]


def purchase_signals(rows: Sequence[Dict[str, Any]], nmck: Optional[float], supplier_inn: Optional[str],
                     cfg: Any, on: Optional[date] = None) -> Dict[str, Any]:
    """Признаки закупки по строкам ``rm_bids``.

    Args:
        rows: Строки ``rm_bids`` закупки.
        nmck: НМЦК.
        supplier_inn: ИНН поставщика по контракту (для пары «уклонился — заключил»).
        cfg: Настройки (``COLLUSION_*``).
        on: Дата состояния (история на дату): протоколы позже не учитываются.

    Returns:
        Dict[str, Any]: ``bids`` (сводка заявок для карточки закупки), ``cover`` (подставные предложения или
        ``None``), ``evasion_pair`` (``{evaded_inn, contract_inn}`` или ``None``). Пусто — данных нет.
    """
    if on is not None:
        rows = [r for r in rows if not r.get("protocol_at") or str(r["protocol_at"])[:10] <= on.isoformat()]
    out: Dict[str, Any] = {}
    apps = _latest_protocol(rows)
    if apps:
        auction = any(r.get("auction") for r in apps)
        # допущенные с ценой; в аукционе участник без ценовых предложений остался при начальной цене:
        # его цена — НМЦК (так и проверяем «проигравшие не торговались»)
        admitted = []
        for r in apps:
            if r.get("admitted") is False:
                continue
            price = r.get("price") if r.get("price") is not None else (nmck if auction else None)
            if price is not None:
                admitted.append({**r, "price": price})
        admitted.sort(key=lambda r: (r.get("rating") or 10 ** 6, r.get("price") or 0))
        win = admitted[0] if admitted else None
        drop = round((nmck - win["price"]) / nmck * 100, 2) if win and nmck else None
        gap = (round((admitted[1]["price"] - win["price"]) / win["price"] * 100, 2)
               if len(admitted) > 1 and win and win["price"] else None)
        # проигравшие в аукционе без предложений: последнего предложения нет
        silent = sum(1 for r in admitted[1:] if auction and r.get("last_offer") is None)
        out["bids"] = {
            "xml_id": apps[0].get("xml_id"), "protocol_at": apps[0].get("protocol_at"), "auction": auction,
            "total": len(apps), "admitted": len(admitted), "drop_pct": drop, "gap_pct": gap, "silent": silent,
            "items": [{"app_number": r.get("app_number"), "price": r.get("price"), "rating": r.get("rating"),
                       "admitted": r.get("admitted"), "reject": r.get("reject")}
                      for r in sorted(apps, key=lambda r: (r.get("rating") or 10 ** 6, r.get("price") or 0))][:30],
        }
        min_apps = int(getattr(cfg, "COLLUSION_MIN_ADMITTED", 2))
        max_drop = float(getattr(cfg, "COLLUSION_COVER_MAX_DROP_PCT", 1.0))
        if len(admitted) >= min_apps and drop is not None and 0 <= drop <= max_drop:
            out["cover"] = {"drop_pct": drop, "admitted": len(admitted), "gap_pct": gap, "silent": silent,
                            "level": 0.7 if silent and silent == len(admitted) - 1 else 0.5}
    ev = [r for r in rows if r.get("kind") == "evasion" and r.get("participant_inn")]
    if ev and supplier_inn and str(ev[-1]["participant_inn"]) != str(supplier_inn):
        out["evasion_pair"] = {"evaded_inn": str(ev[-1]["participant_inn"]), "contract_inn": str(supplier_inn),
                               "on": ev[-1].get("protocol_at")}
    return out


def _cover_fragment(signal: Dict[str, Any]) -> str:
    """Короткая строка доказательства подставных предложений: «допущено 3, снижение 0,40 %, разрыв 0,10 %»."""
    parts = [f"допущено {signal['admitted']}", f"снижение {signal['drop_pct']:.2f} %".replace(".", ",")]
    if signal.get("gap_pct") is not None:
        parts.append(f"разрыв {signal['gap_pct']:.2f} %".replace(".", ","))
    if signal.get("silent"):
        parts.append(f"без ценовых предложений {signal['silent']}")
    return ", ".join(parts)


def cover_risk(signal: Dict[str, Any], bids: Dict[str, Any]) -> Dict[str, Any]:
    """Риск BEH-005 «подставные предложения» во внешнем формате (доказательство — заявки протокола)."""
    from risk_monitoring import risk_catalog

    text = (f"Допущено заявок: {signal['admitted']}, а цена снижена всего на {signal['drop_pct']:.2f} % от НМЦК"
            + (f"; проигравшие не подали ни одного ценового предложения ({signal['silent']})" if signal.get("silent")
               else "")
            + (f"; разрыв между 1-м и 2-м местом {signal['gap_pct']:.2f} %" if signal.get("gap_pct") is not None else "")
            + ".")
    return {"rule_id": "BEH-005", "title": risk_catalog.title("BEH-005"), "description": text,
            "level": signal["level"], "confidence": 0.8, "law": None, "source": "rule", "signal": "cover_bidding",
            # fragment — та же суть строкой (15.12.2026): панель риска дашборда показывает цитату, а таблицу bids
            # не умеет; строка — запасной вид доказательства, пока таблица не сделана
            "evidence": [{"src": f"xml:{bids.get('xml_id')}", "protocol_at": bids.get("protocol_at"),
                          "fragment": _cover_fragment(signal), "bids": bids.get("items")}],
            "verification_needed": ["Сравнить предложения участников и ход торгов; проверить, не связаны ли "
                                    "участники (адреса, руководители, учредители)",
                                    "Проверить, не повторяется ли такой исход у заказчика по тому же предмету"]}


def summary_row(signals: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Компактный блок ``collusion`` результата закупки (читает аналитика организации через ``*_contracts.sql``)."""
    if not signals:
        return None
    bids = signals.get("bids") or {}
    out = {"admitted": bids.get("admitted"), "drop_pct": bids.get("drop_pct"), "cover": bool(signals.get("cover"))}
    if signals.get("evasion_pair"):
        out["evaded_inn"] = signals["evasion_pair"]["evaded_inn"]
    return out


def hash_part(signals: Dict[str, Any]) -> Optional[List[Any]]:
    """Часть отпечатка закупки: только сработавшие признаки (``None`` — отпечаток прежний).

    Сводка заявок без признака в отпечаток не входит: иначе после догрузки протоколов пересобирались бы все
    конкурентные закупки (и модель заново писала бы резюме)."""
    part = []
    if signals.get("cover"):
        # печатная форма протокола для ссылки из «Заявок» (17.12.2026): закупки с признаком пересчитываются один раз
        # и получают ссылку; остальные — при обычном пересчёте (до того дашборд ищет печатную форму сам)
        pf = (signals.get("bids") or {}).get("print_form_file_id")
        part.append(["cover", signals["cover"]["drop_pct"], signals["cover"]["admitted"]] + ([pf] if pf else []))
    if signals.get("evasion_pair"):
        part.append(["evasion", signals["evasion_pair"]["evaded_inn"]])
    return part or None


# ------------------------------------------------------------------ признаки организации (org_profile)

def _row_summary(c: Dict[str, Any]) -> Dict[str, Any]:
    """Сводка ``collusion.summary`` строки контракта (``*_contracts.sql``; JSON-строка или словарь)."""
    import json

    v = c.get("collusion")
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            v = None
    return v if isinstance(v, dict) else {}


def rotation(contracts: Sequence[Dict[str, Any]], cfg: Any, competitive: Any) -> List[Dict[str, Any]]:
    """Ротация победителей у заказчика (BEH-005): по классу ОКПД2 (2 знака) узкая группа поставщиков выигрывает
    почти все конкурентные закупки по очереди и с малой скидкой.

    Условия (``COLLUSION_ROTATION_*``): закупок с победителем ≥ ``MIN_PURCHASES``; в группе 2…``GROUP_MAX``
    победителей, выигравших ≥ ``SHARE`` закупок; один победитель подряд — не больше ``MAX_STREAK`` раз (по дате
    размещения); средняя скидка группы ≤ ``MAX_DROP_PCT``.

    Args:
        contracts: Контракты заказчика (строки ``customer_contracts.sql``).
        cfg: Настройки.
        competitive: Функция «конкурентный способ» (строка → ``True`` / ``False`` / ``None``).

    Returns:
        List[Dict[str, Any]]: По группе ОКПД2: ``okpd2``, ``purchases``, ``winners`` (``inn``, ``name``, ``wins``),
        ``share``, ``max_streak``, ``avg_discount_pct``, ``contract_ids``, ``contract_winners`` — по каждой закупке
        из ``contract_ids`` (тот же порядок): ``contract_id``, ``supplier_inn``, ``date_public`` (22.12.2026: лента
        побед дашборда без ожидания анализа карточек; победитель — из данных карточки, как и в расчёте ротации).
    """
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for c in contracts:
        okpd = re.sub(r"\D", "", str(c.get("okpd2_code") or ""))[:2]
        if okpd and c.get("supplier_inn") and competitive(c):
            groups.setdefault(okpd, []).append(c)
    out = []
    for okpd, rows in sorted(groups.items()):
        if len(rows) < int(getattr(cfg, "COLLUSION_ROTATION_MIN_PURCHASES", 6)):
            continue
        rows = sorted(rows, key=lambda c: (str(c.get("date_public") or ""), int(c.get("id") or 0)))
        wins: Dict[str, int] = {}
        names: Dict[str, str] = {}
        for c in rows:
            inn = str(c["supplier_inn"]).strip()
            wins[inn] = wins.get(inn, 0) + 1
            names.setdefault(inn, c.get("supplier_name") or "")
        group = sorted(wins, key=lambda i: -wins[i])[:int(getattr(cfg, "COLLUSION_ROTATION_GROUP_MAX", 5))]
        group = [i for i in group if wins[i] >= 2]   # «группа» — победители не единожды
        if len(group) < 2:
            continue
        share = sum(wins[i] for i in group) / len(rows)
        streak = best = 0
        prev = None
        for c in rows:
            inn = str(c["supplier_inn"]).strip()
            streak = streak + 1 if inn == prev else 1
            best, prev = max(best, streak), inn
        # снижение вне WIN_DISCOUNT_RANGE (цена за единицу: «−12 713 %») не в счёт — иначе среднее уходит в минус
        # и ротация проходит порог «среднее снижение ≤ 3 %» на мусорном значении (15.12.2026)
        lo, hi = getattr(cfg, "WIN_DISCOUNT_RANGE", (0.0, 100.0))
        disc = [d for d in (_num(c.get("win_discount_pct")) for c in rows
                            if str(c["supplier_inn"]).strip() in group) if d is not None and lo <= d <= hi]
        avg = round(sum(disc) / len(disc), 2) if disc else None
        if share >= float(getattr(cfg, "COLLUSION_ROTATION_SHARE", 0.8)) \
                and best <= int(getattr(cfg, "COLLUSION_ROTATION_MAX_STREAK", 2)) \
                and avg is not None and avg <= float(getattr(cfg, "COLLUSION_ROTATION_MAX_DROP_PCT", 3.0)):
            out.append({"okpd2": okpd, "purchases": len(rows), "share": round(share, 3), "max_streak": best,
                        "avg_discount_pct": avg,
                        "winners": [{"inn": i, "name": names.get(i), "wins": wins[i]} for i in group],
                        "contract_ids": [c.get("id") for c in rows][:30],
                        "contract_winners": [{"contract_id": c.get("id"),
                                              "supplier_inn": str(c["supplier_inn"]).strip(),
                                              "date_public": str(c.get("date_public") or "")[:10] or None}
                                             for c in rows][:30]})
    return out


def scenario(contracts: Sequence[Dict[str, Any]], cfg: Any) -> List[Dict[str, Any]]:
    """Повторяющийся сценарий у заказчика (BEH-003): «подставные предложения» в закупке, а затем контракт изменён
    (основание изменения есть) — не меньше ``COLLUSION_SCENARIO_MIN`` закупок."""
    hits = [{"contract_id": c.get("id"), "number": c.get("number"), "supplier_inn": c.get("supplier_inn"),
             "drop_pct": _row_summary(c).get("drop_pct"), "mod_reason_code": c.get("mod_reason_code")}
            for c in contracts if _row_summary(c).get("cover") and c.get("mod_reason_code")]
    return hits if len(hits) >= int(getattr(cfg, "COLLUSION_SCENARIO_MIN", 3)) else []


def evasion_pairs(contracts: Sequence[Dict[str, Any]], cfg: Any) -> List[Dict[str, Any]]:
    """Поставщик (NET-003): контракты, заключённые после того, как один и тот же участник уклонился, — не меньше
    ``COLLUSION_EVASION_PAIRS_MIN`` раз (контракты поставщика, ``supplier_contracts.sql``)."""
    by: Dict[str, List[Dict[str, Any]]] = {}
    for c in contracts:
        ev = _row_summary(c).get("evaded_inn")
        if ev:
            by.setdefault(str(ev), []).append({"contract_id": c.get("id"), "number": c.get("number"),
                                               "customer_inn": c.get("customer_inn")})
    need = int(getattr(cfg, "COLLUSION_EVASION_PAIRS_MIN", 2))
    return [{"evaded_inn": inn, "times": len(rows), "contracts": rows[:10]}
            for inn, rows in sorted(by.items(), key=lambda kv: -len(kv[1])) if len(rows) >= need]


def cover_stats(contracts: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Сводка заявок по контрактам организации (блок дашборда «Заявки»)."""
    rows = [_row_summary(c) for c in contracts]
    with_bids = [r for r in rows if r.get("admitted") is not None]
    cover = sum(1 for r in rows if r.get("cover"))
    return {"with_bids": len(with_bids), "cover": cover,
            "cover_share": round(cover / len(with_bids), 3) if with_bids else None,
            "avg_admitted": round(sum(r["admitted"] for r in with_bids) / len(with_bids), 2) if with_bids else None}


def iter_tags() -> Iterable[str]:
    """Теги XML, у которых есть строки ``rm_bids`` (для запроса догрузки: префиксы итоговых протоколов и уклонение)."""
    yield from sorted(EVASION_TAGS)
