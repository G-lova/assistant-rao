"""Аналитика организации как заказчика и как поставщика (этапы S3b–S3c): метрики за период, риски, балл.

Чистые функции; данные собирает :class:`risk_monitoring.org_analyzer.OrgAnalyzer`.

Ключ агрегации: заказчик — пара ИНН/КПП (все строки ``risk_monitoring_organisations`` с этой парой, по годам и
дублям); поставщик — ИНН (филиалы вместе). Результат пишется в каноническую строку
(``xml_events.canonical_org``).

Поведенческие риски ставятся, только если закупок за период не меньше ``settings.ORG_MIN_CONTRACTS``:
на малой выборке доли случайны.

| Роль | Код | Условие |
|---|---|---|
| заказчик | BEH-001 | доля закупок у единственного поставщика или с одной заявкой ≥ ``CUSTOMER_LOW_COMPETITION_SHARE`` |
| заказчик | BEH-006 | «любимый поставщик»: доля контрактов у одного поставщика ≥ ``CUSTOMER_TOP_SUPPLIER_SHARE`` (и не меньше 3 контрактов) |
| заказчик | BEH-005 | концентрация сумм контрактов: HHI ≥ ``CUSTOMER_HHI`` |
| заказчик | HIST-001 | один и тот же риск в ``REPEAT_RISK_MIN`` и более закупках |
| заказчик | REG-001 | контракты с поставщиками из реестра 19.28 КоАП на дату контракта |
| поставщик | REG-001 | действующая запись в реестре 19.28 КоАП |
| поставщик | BEH-002 | доля расторгнутых контрактов ≥ ``SUPPLIER_TERMINATION_SHARE`` или доля демпинга ≥ 50 % |
| заказчик | BEH-005 | ротация победителей по классу ОКПД2 (``collusion.rotation``) |
| заказчик | BEH-003 | повторяющийся сценарий «подставные предложения + изменение контракта» (``collusion.scenario``) |
| поставщик | NET-003 | контракты после уклонения одного и того же участника (``collusion.evasion_pairs``) |

Признаки сговора (10.12.2026) — в блоке ``collusion`` секции; в риски и балл — только при ``COLLUSION_IN_SCORE``.
Раздел рынка (NET-004) отложен: нужны закупки всех заказчиков региона по предмету, а в БД — только заказчики на
мониторинге.
"""
from collections import Counter, defaultdict
from datetime import date
from typing import Any, Dict, Iterable, List, Optional, Sequence

from risk_monitoring import contract_package as cp
from risk_monitoring import passport, risk_catalog

SCHEMA_VERSION = "rm-org-1"
CUSTOMER_SCORE_VERSION = "customer-quality-1"



def _risk(code: str, description: str, level: float, evidence: List[Dict[str, Any]],
          verification: List[str], confidence: float = 0.8, source: Optional[str] = None) -> Dict[str, Any]:
    """Риск аналитики во внешнем формате (``source``: ``aggregate``, для REG-* — ``registry``)."""
    return {"rule_id": code, "title": risk_catalog.title(code), "description": description, "level": level,
            "confidence": confidence, "law": None, "evidence": evidence, "verification_needed": verification,
            "source": source or ("registry" if code.startswith("REG-") else "aggregate")}


def _share(part: int, total: int) -> Optional[float]:
    """Доля с округлением; ``None`` при пустом знаменателе."""
    return round(part / total, 3) if total else None


def _competitive(c: Dict[str, Any]) -> Optional[bool]:
    """Конкурентный способ закупки (``None`` — способ неизвестен)."""
    return cp.competitive(c.get("method_code"), c.get("method"))


def _price(c: Dict[str, Any]) -> float:
    """Цена контракта, иначе НМЦК, иначе 0."""
    return cp.num(c.get("contract_price")) or cp.num(c.get("nmck")) or 0.0


def _top(contracts: Sequence[Dict[str, Any]], inn_key: str, name_key: str, n: int = 5) -> List[Dict[str, Any]]:
    """Крупнейшие контрагенты: число контрактов, сумма, доля по числу (``share``) и по сумме (``share_sum``).

    29.11.2026: у ФГБУ «Роспатриотцентр» крупнейший поставщик — 32 % контрактов, но 73 % суммы (HHI 5 334);
    резюме по доле по числу писало «треть соглашений».
    """
    by: Dict[str, Dict[str, Any]] = {}
    for c in contracts:
        inn = str(c.get(inn_key) or "").strip()
        if not inn:
            continue
        b = by.setdefault(inn, {"inn": inn, "name": c.get(name_key), "contracts": 0, "sum": 0.0})
        b["contracts"] += 1
        b["sum"] += _price(c)
    total = sum(b["contracts"] for b in by.values())
    total_sum = sum(b["sum"] for b in by.values())
    out = sorted(by.values(), key=lambda b: (b["contracts"], b["sum"]), reverse=True)[:n]
    for b in out:
        b["share"] = _share(b["contracts"], total)
        b["share_sum"] = round(b["sum"] / total_sum, 3) if total_sum > 0 else None
        b["sum"] = round(b["sum"], 2)
    return out


def _hhi(contracts: Sequence[Dict[str, Any]], inn_key: str) -> Optional[float]:
    """Индекс Херфиндаля–Хиршмана по сумме контрактов (0–10 000)."""
    sums: Dict[str, float] = defaultdict(float)
    for c in contracts:
        inn = str(c.get(inn_key) or "").strip()
        if inn:
            sums[inn] += _price(c)
    total = sum(sums.values())
    return round(sum((v / total * 100) ** 2 for v in sums.values()), 1) if total else None


def common_metrics(contracts: Sequence[Dict[str, Any]], demping_pct: float,
                   discount_range: Sequence[float] = (0.0, 100.0)) -> Dict[str, Any]:
    """Метрики, общие для обеих ролей: объёмы, конкуренция, демпинг, изменения, расторжения.

    Args:
        contracts: Закупки организации.
        demping_pct: Снижение цены, %, с которого контракт демпинговый.
        discount_range: Допустимое снижение цены победителем (``WIN_DISCOUNT_RANGE``); значения вне него не входят в
            среднее снижение и демпинг, их число — ``discount_excluded`` (15.12.2026).
    """
    n = len(contracts)
    comp = [c for c in contracts if _competitive(c)]
    noncomp = [c for c in contracts if _competitive(c) is False]
    comp_apps = [c for c in comp if cp.num(c.get("app_count")) is not None or cp.flag(c.get("single_app_flag")) is not None]
    single_app = [c for c in comp_apps if cp.flag(c.get("single_app_flag")) or cp.num(c.get("app_count")) == 1]
    # снижение вне допустимого диапазона (закупки с ценой за единицу: −12 713 % у id 381) — не снижение
    raw_disc = [c.get("win_discount_pct") for c in contracts if cp.num(c.get("win_discount_pct")) is not None]
    disc = [d for d in (cp.discount(v, discount_range) for v in raw_disc) if d is not None]
    scores = [cp.num(c.get("score")) for c in contracts if cp.num(c.get("score")) is not None]
    # заключённые контракты — база для изменений, расторжений и пеней (05.12.2026: доли считались от всех закупок,
    # а изменить или расторгнуть можно только заключённый контракт)
    signed = [c for c in contracts if c.get("contract_number")]
    modified = sum(1 for c in signed if c.get("mod_reason_code"))
    terminated = sum(1 for c in signed if c.get("term_code"))
    demping = sum(1 for d in disc if d >= demping_pct)
    return {
        "contracts": n,
        "with_contract": len(signed),
        "nmck_sum": round(sum(cp.num(c.get("nmck")) or 0 for c in contracts), 2),
        "nmck_missing": sum(1 for c in contracts if cp.num(c.get("nmck")) is None),
        "contract_sum": round(sum(cp.num(c.get("contract_price")) or 0 for c in contracts), 2),
        "noncompetitive": len(noncomp),
        "noncompetitive_share": _share(len(noncomp), len(comp) + len(noncomp)),
        "method_unknown": n - len(comp) - len(noncomp),
        "single_application": len(single_app),
        "single_application_share": _share(len(single_app), len(comp_apps)),
        # знаменатели долей (05.12.2026): у каждой доли своя база, и «23 · 31 %» без неё читалось как доля от всех
        # закупок; дашборд показывает «N из база · доля»
        "single_application_base": len(comp_apps),       # конкурентные закупки с известным числом заявок
        "avg_discount_pct": round(sum(disc) / len(disc), 2) if disc else None,
        "discount_base": len(disc),                      # закупки с известным снижением цены (и для демпинга)
        "discount_excluded": len(raw_disc) - len(disc),  # снижение вне WIN_DISCOUNT_RANGE (цена за единицу и т. п.)
        "demping": demping,
        "demping_share": _share(demping, len(disc)),
        "modified": modified,
        "modified_share": _share(modified, len(signed)),
        "terminated": terminated,
        "terminated_share": _share(terminated, len(signed)),
        "penalties": sum(1 for c in signed if cp.flag(c.get("penalty_fact"))),
        "penalties_share": _share(sum(1 for c in signed if cp.flag(c.get("penalty_fact"))), len(signed)),
        "contracts_base": len(signed),                   # база изменений, расторжений и пеней = with_contract
        "analyzed": len(scores),
        "avg_score": round(sum(scores) / len(scores), 1) if scores else None,
        "red_zone": sum(1 for c in contracts if c.get("zone") == "red"),
        "red_zone_share": _share(sum(1 for c in contracts if c.get("zone") == "red"), len(scores)),
    }


def _risk_codes(contracts: Sequence[Dict[str, Any]]) -> Counter:
    """Сколько закупок содержат риск каждого кода (по ``contracts.ai_analysis.risks``)."""
    cnt: Counter = Counter()
    for c in contracts:
        for code in set(cp.as_json(c.get("risk_codes")) or []):
            if code:
                cnt[code] += 1
    return cnt


def _black_on(contract: Dict[str, Any], black: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Записи реестра 19.28, действующие для поставщика контракта на дату контракта."""
    return cp.registry_matches(black, {"inn": contract.get("supplier_inn"), "kpp": contract.get("supplier_kpp")},
                               cp.as_date(contract.get("contract_date")) or cp.as_date(contract.get("date_public")))


# ------------------------------------------------------------------ жалобы
# Итог рассмотрения: решение важнее уведомления о приёме (по жалобе приходит несколько XML)
COMPLAINT_RANK = {"justified": 5, "partly": 4, "unfounded": 3, "returned": 2, "withdrawn": 2, None: 0}


def complaints(rows: Sequence[Dict[str, Any]], inn: str, role: str,
               purchases: Iterable[str] = ()) -> List[Dict[str, Any]]:
    """Жалобы организации — одна запись на жалобу: документы одной жалобы (жалоба, отзыв, решение,
    приостановка) сводятся по номеру жалобы, итог — по самому весомому документу (решение важнее приёма).

    Args:
        rows: Строки ``complaints_by_inn.sql`` и ``complaints_by_number.sql``.
        inn: ИНН организации.
        role: ``customer`` — жалобы на её закупки (ИНН заказчика из ИКЗ или номер её закупки), ``supplier`` —
            поданные ею.
        purchases: Номера закупок заказчика (для ``customer``).

    Returns:
        List[Dict[str, Any]]: ``key``, ``purchase_number``, ``complainant_inn``, ``complainant_name``,
        ``customer_inn``, ``target``, ``subject``, ``result``, ``date``, ``xml_ids``.
    """
    purchases = {str(p) for p in purchases if p}
    groups: Dict[str, Dict[str, Any]] = {}
    for r in rows or []:
        key = str(r.get("complaint_number") or f"{r.get('purchase_number')}|{r.get('complainant_inn')}")
        c = groups.setdefault(key, {"key": key, "purchase_number": None, "complainant_inn": None,
                                    "complainant_name": None, "customer_inn": None, "target": None, "subject": None,
                                    "result": None, "date": None, "xml_ids": []})
        if r.get("id") in c["xml_ids"]:
            continue
        c["xml_ids"].append(r.get("id"))
        for k, src in (("purchase_number", "purchase_number"), ("complainant_inn", "complainant_inn"),
                       ("complainant_name", "complainant_name"), ("customer_inn", "customer_inn"),
                       ("target", "complaint_target"), ("subject", "complaint_subject")):
            c[k] = c[k] or (str(r[src]).strip() if r.get(src) else None)
        res = r.get("complaint_result") or None
        if COMPLAINT_RANK.get(res, 0) > COMPLAINT_RANK.get(c["result"], 0):
            c["result"] = res
        d = str(r.get("event_at") or "")[:10] or None
        c["date"] = min(x for x in (c["date"], d) if x) if (c["date"] or d) else None
    if role == "customer":
        mine = [c for c in groups.values() if c["customer_inn"] == inn or (c["purchase_number"] in purchases)]
    else:
        mine = [c for c in groups.values() if c["complainant_inn"] == inn]
    return sorted(mine, key=lambda c: c["date"] or "")


def complaint_metrics(items: Sequence[Dict[str, Any]], contracts: Sequence[Dict[str, Any]] = (),
                      role: str = "customer") -> Dict[str, Any]:
    """Метрики жалоб.

    Args:
        items: :func:`complaints`.
        contracts: Закупки организации за период (заказчик — доля закупок с жалобами; поставщик — победы после
            собственной жалобы).
        role: ``customer`` / ``supplier``.

    Returns:
        Dict[str, Any]: ``total``, ``purchases``, ``justified`` (в т. ч. частично), ``unfounded``, ``withdrawn``
        (отозваны или возвращены), ``pending``, ``justified_share`` (от рассмотренных), ``purchases_share`` или
        ``customers``, ``won_after_complaint``.
    """
    n = len(items)
    # жалоба на оператора площадки (indicted = EP) — не о действиях заказчика: в обоснованные заказчика не входит
    operator = sum(1 for c in items if c.get("target") == "EP")
    just = sum(1 for c in items if c["result"] in ("justified", "partly")
               and not (role == "customer" and c.get("target") == "EP"))
    unf = sum(1 for c in items if c["result"] == "unfounded")
    wd = sum(1 for c in items if c["result"] in ("withdrawn", "returned"))
    decided = just + unf
    purchases = {c["purchase_number"] for c in items if c.get("purchase_number")}
    m = {"total": n, "purchases": len(purchases), "justified": just, "unfounded": unf, "withdrawn": wd,
         "pending": max(0, n - just - unf - wd), "justified_share": _share(just, decided), "against_operator": operator}
    if role == "customer":
        m["purchases_share"] = _share(len(purchases), len(contracts)) if contracts else None
    else:
        m["customers"] = len({c["customer_inn"] for c in items if c.get("customer_inn")})
        won = {str(c.get("number") or "") for c in contracts}
        m["won_after_complaint"] = len({p for p in purchases if p in won})
    return m


def _complaint_risks(m: Dict[str, Any], role: str, settings: Any) -> List[Dict[str, Any]]:
    """Риски по жалобам: заказчик — обоснованные жалобы (BEH-001), поставщик — массовые необоснованные жалобы
    (BEH-002: возможное давление на заказчиков и затягивание закупок)."""
    if role == "customer" and m["justified"] >= settings.CUSTOMER_COMPLAINTS_JUSTIFIED_MIN:
        return [_risk("BEH-001", f"Жалобы на закупки заказчика признаны обоснованными (полностью или частично): "
                                 f"{m['justified']} из {m['justified'] + m['unfounded']} рассмотренных, закупок с "
                                 f"жалобами {m['purchases']}", 0.5,
                      [{"src": "aggregate", "complaints": m["total"], "justified": m["justified"]}],
                      ["Изучить решения контрольного органа и устранение нарушений в документации"])]
    if role == "supplier" and m["total"] >= settings.SUPPLIER_COMPLAINTS_MIN \
            and (m["justified_share"] is not None and 1 - m["justified_share"] >= settings.SUPPLIER_UNFOUNDED_SHARE):
        return [_risk("BEH-002", f"Поставщик часто подаёт жалобы, которые признаются необоснованными: "
                                 f"{m['unfounded']} из {m['total']} жалоб (заказчиков: {m['customers']})", 0.3,
                      [{"src": "aggregate", "complaints": m["total"], "unfounded": m["unfounded"]}],
                      ["Проверить, не используются ли жалобы для затягивания закупок или давления на заказчиков"])]
    return []


def _collusion(role: str, contracts: Sequence[Dict[str, Any]], settings: Any,
               egrul_profiles: Optional[Dict[str, Dict[str, Any]]] = None, inn: Optional[str] = None,
               top: Sequence[Dict[str, Any]] = ()) -> Dict[str, Any]:
    """Блок ``collusion`` секции и риски по признакам сговора (:mod:`risk_monitoring.collusion`).

    С выписками ЕГРЮЛ (``egrul_profiles``: ИНН → профиль, :mod:`risk_monitoring.egrul`, 10.12.2026) добавляются
    связи: у группы ротации — ``links`` и NET-004 «связанные победители»; у пары уклонения — ``links`` и уровень
    NET-003 выше; заказчик и крупнейшие поставщики (``top``) — NET-001; отметки ЕГРЮЛ самой организации
    (``egrul_flags``: молодая, ликвидация, недостоверные сведения).

    Returns:
        Dict[str, Any]: ``block`` (для дашборда: ``bids``, ``rotation`` / ``scenario`` или ``evasion_pairs``,
        ``signals`` — риски, ``in_score``) и ``risks`` (в балл; пусто, пока ``COLLUSION_IN_SCORE`` выключен).
    """
    from risk_monitoring import collusion

    risks: List[Dict[str, Any]] = []
    block: Dict[str, Any] = {"bids": collusion.cover_stats(contracts)}
    if role == "customer":
        rot = collusion.rotation(contracts, settings, _competitive)
        sc = collusion.scenario(contracts, settings)
        block.update(rotation=rot, scenario=sc)
        for g in rot[:3]:
            names = ", ".join(w.get("name") or w["inn"] for w in g["winners"])
            risks.append(_risk("BEH-005", f"Ротация победителей по ОКПД2 {g['okpd2']}: {len(g['winners'])} поставщика "
                                          f"({names}) выиграли {round(100 * g['share'])} % из {g['purchases']} закупок "
                                          f"по очереди, средняя скидка {g['avg_discount_pct']:.2f} %",
                               0.6, [{"src": "aggregate", "signal": "rotation", **{k: g[k] for k in
                                      ("okpd2", "purchases", "share", "max_streak", "avg_discount_pct", "winners")}}],
                               ["Проверить связи победителей (адреса, руководители, учредители, IP-адреса подачи)",
                                "Сравнить заявки проигравших: не подаются ли они «для вида»"], confidence=0.7))
        if egrul_profiles:
            from risk_monitoring import egrul

            for g in rot:
                g["links"] = egrul.links([w["inn"] for w in g["winners"]], egrul_profiles)
            for g in [g for g in rot if g["links"]][:3]:
                risks.append(_risk("NET-004", f"Победители группы ротации по ОКПД2 {g['okpd2']} связаны по выпискам "
                                              f"ЕГРЮЛ: " + " | ".join(x["text"] for x in g["links"][:3]),
                                   0.8 if egrul.strong(g["links"]) else 0.5,
                                   [{"src": "egrul", "signal": "linked_winners", "okpd2": g["okpd2"],
                                     "links": g["links"]}],
                                   ["Проверить, не подконтрольны ли победители одному лицу",
                                    "Сравнить заявки связанных победителей в общих закупках"], confidence=0.8))
            mine = egrul_profiles.get(str(inn or ""))
            if mine:
                ties = egrul.links([str(inn)] + [t["inn"] for t in top], egrul_profiles)
                ties = [x for x in ties if str(inn) in x["inns"] and egrul.strong([x])]
                block["supplier_links"] = ties
                for x in ties[:3]:
                    other = next(i for i in x["inns"] if i != str(inn))
                    name = next((t.get("name") for t in top if t["inn"] == other), None) or other
                    risks.append(_risk("NET-001", f"Заказчик и поставщик {name} связаны по выпискам ЕГРЮЛ: {x['text']}",
                                       0.7, [{"src": "egrul", "signal": "customer_supplier", **x}],
                                       ["Проверить конфликт интересов и закупки у этого поставщика"],
                                       confidence=0.8))
        if sc:
            risks.append(_risk("BEH-003", f"Повторяющийся сценарий: в {len(sc)} закупках при нескольких допущенных "
                                          f"заявках цена почти не снизилась, а затем контракт изменён",
                               0.5, [{"src": f"contract:{h['contract_id']}", "signal": "scenario", **h} for h in sc[:5]],
                               ["Проверить основания изменения контрактов и победителей этих закупок"], confidence=0.7))
    else:
        pairs = collusion.evasion_pairs(contracts, settings)
        block["evasion_pairs"] = pairs
        if egrul_profiles and inn:
            from risk_monitoring import egrul

            for pr in pairs:
                pr["links"] = egrul.links([str(inn), pr["evaded_inn"]], egrul_profiles)
        for pr in pairs[:3]:
            tie = pr.get("links") or []
            risks.append(_risk("NET-003", f"Контракт заключён после уклонения участника ИНН {pr['evaded_inn']} — "
                                          f"{pr['times']} раза"
                                          + (f"; по выпискам ЕГРЮЛ участники связаны: {tie[0]['text']}" if tie else ""),
                               0.8 if tie else 0.6,
                               [{"src": f"contract:{c['contract_id']}", "signal": "evasion_pair",
                                 "evaded_inn": pr["evaded_inn"]} for c in pr["contracts"][:5]]
                               + ([{"src": "egrul", "signal": "linked_pair", "links": tie}] if tie else []),
                               ["Проверить связь поставщика с уклонившимся участником"], confidence=0.7))
    if egrul_profiles and inn and egrul_profiles.get(str(inn)):
        from risk_monitoring import egrul

        block["egrul_flags"] = egrul.flags(egrul_profiles[str(inn)],
                                           young_months=int(getattr(settings, "EGRUL_YOUNG_MONTHS", 12)))
    in_score = bool(getattr(settings, "COLLUSION_IN_SCORE", False))
    block.update(signals=risks, in_score=in_score)
    return {"block": block, "risks": risks if in_score else []}


def customer_section(contracts: Sequence[Dict[str, Any]], black: Sequence[Dict[str, Any]], settings: Any,
                     previous_score: Optional[float] = None,
                     complaint_items: Sequence[Dict[str, Any]] = (),
                     check_metrics: Optional[Dict[str, Any]] = None,
                     egrul_profiles: Optional[Dict[str, Dict[str, Any]]] = None,
                     inn: Optional[str] = None) -> Dict[str, Any]:
    """Секция ``customer``: метрики, риски, балл заказчика.

    ``egrul_profiles`` / ``inn`` — выписки ЕГРЮЛ (ИНН → профиль) и ИНН заказчика: связи в блоке ``collusion``.

    Args:
        contracts: Закупки заказчика за период.
        black: Записи реестра 19.28 по ИНН его поставщиков.
        settings: Пороги (``configs.settings``).
        previous_score: Прошлый балл.
        complaint_items: Жалобы на закупки заказчика (:func:`complaints`) → ``metrics.complaints``, BEH-001.
        check_metrics: Внеплановые проверки (``control_checks.customer_metrics``) → ``metrics.control_checks``,
            BEH-001 при нарушениях у самого заказчика.

    Returns:
        Dict[str, Any]: ``metrics``, ``top_suppliers``, ``risks``, ``score``, ``zone``, ``delta``, ``top_factors``.
    """
    m = common_metrics(contracts, settings.DEMPING_PCT, getattr(settings, "WIN_DISCOUNT_RANGE", (0.0, 100.0)))
    with_supplier = [c for c in contracts if c.get("supplier_inn")]
    top = _top(with_supplier, "supplier_inn", "supplier_name")
    m["suppliers"] = len({str(c["supplier_inn"]).strip() for c in with_supplier})
    m["with_supplier"] = len(with_supplier)
    m["hhi"] = _hhi(with_supplier, "supplier_inn")
    m["top_supplier_share"] = top[0]["share"] if top else None
    m["top_supplier_share_sum"] = max((t.get("share_sum") or 0 for t in top), default=None) if top else None
    repeated = {code: n for code, n in _risk_codes(contracts).items() if n >= settings.REPEAT_RISK_MIN}
    m["repeated_risks"] = dict(sorted(repeated.items(), key=lambda kv: -kv[1]))
    black_contracts = [(c, b) for c in with_supplier for b in _black_on(c, black)]
    m["registry_1928_contracts"] = len({c["id"] for c, _ in black_contracts})

    risks: List[Dict[str, Any]] = []
    enough = m["contracts"] >= settings.ORG_MIN_CONTRACTS
    low = max(m["noncompetitive_share"] or 0, m["single_application_share"] or 0)
    if enough and low >= settings.CUSTOMER_LOW_COMPETITION_SHARE:
        risks.append(_risk("BEH-001", f"Низкая конкуренция в закупках заказчика: у единственного поставщика "
                                      f"{m['noncompetitive']} из {m['contracts']}, с одной заявкой {m['single_application']}",
                           0.5, [{"src": "aggregate", "noncompetitive_share": m["noncompetitive_share"],
                                  "single_application_share": m["single_application_share"]}],
                           ["Проверить основания закупок у единственного поставщика и требования документации"]))
    if len(with_supplier) >= settings.ORG_MIN_CONTRACTS and top and top[0]["contracts"] >= 3 \
            and (top[0]["share"] or 0) >= settings.CUSTOMER_TOP_SUPPLIER_SHARE:
        t = top[0]
        risks.append(_risk("BEH-006", f"«Любимый поставщик»: {t['name'] or t['inn']} — {t['contracts']} из "
                                      f"{len(with_supplier)} контрактов заказчика ({round(100 * t['share'])} %)",
                           0.6, [{"src": "aggregate", "supplier_inn": t["inn"], "share": t["share"], "hhi": m["hhi"]}],
                           ["Проверить конкуренцию в закупках, где побеждает этот поставщик, связи сторон и дробление закупок"]))
    if len(with_supplier) >= settings.ORG_MIN_CONTRACTS and m["suppliers"] >= 2 and (m["hhi"] or 0) >= settings.CUSTOMER_HHI:
        risks.append(_risk("BEH-005", f"Высокая концентрация сумм контрактов заказчика (HHI {m['hhi']:.0f})",
                           0.4, [{"src": "aggregate", "hhi": m["hhi"], "suppliers": m["suppliers"]}],
                           ["Проверить, не распределяются ли крупные контракты между узким кругом поставщиков"]))
    if repeated:
        top_codes = list(m["repeated_risks"].items())[:5]
        risks.append(_risk("HIST-001", "Повторяющиеся риски в закупках заказчика: " +
                           ", ".join(f"{c} {risk_catalog.title(c)} — {n}" for c, n in top_codes),
                           0.4, [{"src": "aggregate", "codes": dict(top_codes)}],
                           ["Проверить, не воспроизводится ли один и тот же шаблон документации"], confidence=0.9))
    if black_contracts:
        risks.append(_risk("REG-001", f"Контракты с поставщиками из реестра 19.28 КоАП: {m['registry_1928_contracts']}",
                           0.8, [{"src": f"contract:{c['id']}", "black_list_id": b.get("id"), "supplier_inn": c.get("supplier_inn")}
                                 for c, b in black_contracts[:5]],
                           ["Проверить даты заключения контрактов и действие записи реестра"], confidence=1.0))
    if complaint_items:
        m["complaints"] = complaint_metrics(complaint_items, contracts, "customer")
        risks += _complaint_risks(m["complaints"], "customer", settings)
    if check_metrics:
        from risk_monitoring import control_checks

        m["control_checks"] = check_metrics
        risks += control_checks.customer_risks(check_metrics, settings)
    coll = _collusion("customer", contracts, settings, egrul_profiles, inn, top)
    risks += coll["risks"]
    sec = _finish(m, risks, previous_score, settings, top_suppliers=top, collusion=coll["block"])
    if getattr(settings, "CUSTOMER_SCORE_MODEL", "aggregate") == "quality":
        model = customer_quality(contracts, sec["score"], settings)
        sec["behaviour_score"] = sec["score"]
        sec["score_model"] = {"version": CUSTOMER_SCORE_VERSION, **model}
        if model["quality_index"] is not None:
            sec["quality_index"] = model["quality_index"]
            sec["score"] = model["score"]
            sec["zone"] = model["zone"]   # зона — строго по баллу (сводному показателю)
            alert = red_share_alert(model["zone"], sec["metrics"], settings)
            if alert:
                sec["alerts"] = [alert]
            sec["delta"] = round(model["score"] - previous_score, 1) if previous_score is not None else None
            # признаки по совокупности закупок в балл модели качества не входят (CUSTOMER_BEHAVIOUR_WEIGHT): их вклад
            # — в поведенческий балл, а score_contribution у рисков показывал вклад в балл, которого нет (29.11.2026)
            if not settings.CUSTOMER_BEHAVIOUR_WEIGHT:
                for r in sec["risks"]:
                    r["behaviour_contribution"] = r.get("score_contribution")
                    r["score_contribution"] = 0.0
        else:
            # Псвод не посчитан — заказчик не оценён: зона по поведенческому баллу почти всегда «зелёная» и вводила
            # в заблуждение (14 из 154 заказчиков прода, 05.11.2026); поведенческий балл остаётся в behaviour_score
            sec["zone"] = None
    return sec


def supplier_section(contracts: Sequence[Dict[str, Any]], black: Sequence[Dict[str, Any]], inn: str, settings: Any,
                     previous_score: Optional[float] = None, today: Optional[date] = None,
                     rnp: Sequence[Dict[str, Any]] = (),
                     complaint_items: Sequence[Dict[str, Any]] = (),
                     egrul_profiles: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Секция ``supplier``: метрики, риски, балл поставщика.

    ``egrul_profiles`` — выписки ЕГРЮЛ (ИНН → профиль): связи пар уклонения и отметки в блоке ``collusion``.

    Участники процедур в ЕИС скрыты: о поставщике известны только его контракты (победы) и поданные им жалобы
    (заявитель раскрывается в жалобе) — ``metrics.complaints``, ``metrics.known_participations``.

    Args:
        contracts: Контракты поставщика за период.
        black: Записи реестра 19.28 по ИНН поставщика.
        inn: ИНН поставщика.
        settings: Пороги.
        previous_score: Прошлый балл.
        today: Дата проверки реестра (по умолчанию — сегодня).
        rnp: Записи РНП по ИНН поставщика → REG-002 (действующие на сегодня).
        complaint_items: Жалобы, поданные поставщиком (:func:`complaints`).

    Returns:
        Dict[str, Any]: Как у :func:`customer_section`, с ``top_customers`` и ``registry``.
    """
    m = common_metrics(contracts, settings.DEMPING_PCT, getattr(settings, "WIN_DISCOUNT_RANGE", (0.0, 100.0)))
    top = _top(contracts, "customer_inn", "customer_name")
    m["customers"] = len({str(c.get("customer_inn")).strip() for c in contracts if c.get("customer_inn")})
    m["with_customer"] = sum(1 for c in contracts if c.get("customer_inn"))
    m["top_customer_share"] = top[0]["share"] if top else None
    m["smp"] = next((c.get("supplier_status") for c in contracts if c.get("supplier_status")), None)
    active = cp.registry_matches(black, {"inn": inn}, today)

    risks: List[Dict[str, Any]] = []
    if active:
        risks.append(_risk("REG-001", f"Поставщик в реестре лиц, привлечённых по ст. 19.28 КоАП РФ "
                                      f"(с {str(active[0].get('date_begin'))[:10]})", 0.9,
                           [{"src": f"black_list:{b.get('id')}", "deal_number": b.get("deal_number"),
                             "date_begin": str(b.get("date_begin"))[:10]} for b in active],
                           ["Проверить, не заключались ли контракты в период действия записи"], confidence=1.0))
    rnp_active = cp.rnp_matches(rnp, {"inn": inn}, today)
    if rnp_active:
        e = rnp_active[0]
        risks.append(_risk("REG-002", f"Поставщик в реестре недобросовестных поставщиков (запись {e.get('reg_number')}, "
                                      f"с {str(e.get('first_published_at') or e.get('published_at') or '')[:10]})", 0.8,
                           [{"src": f"rnp:{x.get('id')}", "reg_number": x.get("reg_number"), "fz": x.get("fz")}
                            for x in rnp_active],
                           ["Проверить контракты, заключённые в период включения в РНП"], confidence=1.0))
    enough = m["contracts"] >= settings.ORG_MIN_CONTRACTS
    # «Любимый поставщик» (BEH-006) — поведение заказчика, считается в его секции; здесь только метрика
    # top_customer_share (в БД — закупки заказчиков на мониторинге, поэтому у поставщика она завышена)
    if m["contracts_base"] >= 3 and (m["terminated_share"] or 0) >= settings.SUPPLIER_TERMINATION_SHARE:
        risks.append(_risk("BEH-002", f"Расторгнуто {m['terminated']} из {m['contracts_base']} контрактов поставщика",
                           0.6, [{"src": "aggregate", "terminated_share": m["terminated_share"]}],
                           ["Проверить причины расторжений и наличие записей в РНП"]))
    if enough and (m["demping_share"] or 0) >= 0.5:
        risks.append(_risk("BEH-002", f"Систематический демпинг: снижение ≥ {settings.DEMPING_PCT} % в {m['demping']} "
                                      f"контрактах", 0.4, [{"src": "aggregate", "demping_share": m["demping_share"]}],
                           ["Проверить исполнение демпинговых контрактов и антидемпинговые меры"]))
    if complaint_items:
        m["complaints"] = complaint_metrics(complaint_items, contracts, "supplier")
        risks += _complaint_risks(m["complaints"], "supplier", settings)
        # известное участие: закупки, где поставщик победил или подал жалобу
        m["known_participations"] = len({str(c.get("number")) for c in contracts if c.get("number")}
                                        | {c["purchase_number"] for c in complaint_items if c.get("purchase_number")})
    coll = _collusion("supplier", contracts, settings, egrul_profiles, inn)
    risks += coll["risks"]
    return _finish(m, risks, previous_score, settings, top_customers=top, collusion=coll["block"],
                   registry=[{"black_list_id": b.get("id"), "deal_number": b.get("deal_number"),
                              "date_begin": str(b.get("date_begin"))[:10]} for b in active],
                   rnp=[{"rnp_entry_id": e.get("id"), "reg_number": e.get("reg_number"), "fz": e.get("fz"),
                         "published_at": str(e.get("published_at") or "")[:10]} for e in rnp_active])


def contract_risks(c: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Риски закупки из строки ``customer_contracts.sql``: параллельные массивы ``risk_codes``, ``risk_levels``,
    ``risk_confidences``, ``risk_sources`` (``ai_analysis.risks[*]``)."""
    codes = cp.as_json(c.get("risk_codes")) or []
    levels = cp.as_json(c.get("risk_levels")) or []
    confs = cp.as_json(c.get("risk_confidences")) or []
    sources = cp.as_json(c.get("risk_sources")) or []
    out = []
    for i, code in enumerate(codes):
        if not code:
            continue
        out.append({"rule_id": code, "level": levels[i] if i < len(levels) else None,
                    "confidence": confs[i] if i < len(confs) and confs[i] is not None else 1.0,
                    "sources": sources[i] if i < len(sources) else None})
    return out


def _stage_weight(r: Dict[str, Any], settings: Any) -> float:
    """Вес риска закупки в блоке стадии: ``level × confidence``; нарушение × ``CUSTOMER_VIOLATION_WEIGHT``;
    найденный только моделью × ``AI_UNCONFIRMED_WEIGHT``; не больше 1."""
    w = (passport.clamp01(r.get("level")) or 0.0) * (passport.clamp01(r.get("confidence")) or 0.0)
    if risk_catalog.kind(r["rule_id"]) == "violation":
        w *= settings.CUSTOMER_VIOLATION_WEIGHT
    elif r.get("sources") and set(r["sources"]) <= cp.AI_SOURCES:
        w *= settings.AI_UNCONFIRMED_WEIGHT
    return min(1.0, w)


def _has_contract(c: Dict[str, Any]) -> bool:
    """Контракт по закупке заключён (номер контракта или цена контракта в данных ЕИС)."""
    return bool(c.get("contract_number")) or cp.num(c.get("contract_price")) is not None


def red_share_alert(zone: Optional[str], metrics: Dict[str, Any], settings: Any) -> Optional[Dict[str, Any]]:
    """Предупреждение: зона по сводному показателю зелёная, а большая доля оценённых закупок — в красной зоне.

    Зона не меняется — она строго следует баллу. Сводный показатель весит этапы (заключение 0,2, исполнение 0,5,
    приёмка 0,3), а риски документации почти все приходятся на заключение: у ФГБУ «Роспатриотцентр» (29.11.2026) —
    зелёная зона при 22 из 51 оценённой закупки в красной. Если таких закупок не меньше ``CUSTOMER_RED_SHARE_ALERT``
    (и оценённых — не меньше ``ORG_MIN_CONTRACTS``), секция получает предупреждение (``alerts``), а резюме —
    факт о противоречии, чтобы не писать «высокое качество, низкий риск».

    Returns:
        Optional[Dict[str, Any]]: ``code = red_share``, ``red_zone``, ``analyzed``, ``share``, ``text`` или ``None``.
    """
    cap = getattr(settings, "CUSTOMER_RED_SHARE_ALERT", None)
    analyzed = metrics.get("analyzed") or 0
    share = metrics.get("red_zone_share")
    if zone == "green" and cap and share is not None and analyzed >= settings.ORG_MIN_CONTRACTS and share >= cap:
        return {"code": "red_share", "red_zone": metrics.get("red_zone"), "analyzed": analyzed, "share": share,
                "text": f"При зелёной зоне по сводному показателю в красной зоне {metrics.get('red_zone')} из "
                        f"{analyzed} оценённых закупок ({round(100 * share)} %)"}
    return None


def quality_zone(q: Optional[float], zones: Sequence[float]) -> Optional[str]:
    """Зона сводного показателя (чем выше, тем лучше): ``red`` < zones[0] ≤ ``yellow`` < zones[1] ≤ ``green``."""
    if q is None:
        return None
    return "red" if q < zones[0] else "yellow" if q < zones[1] else "green"


def previous_customer_score(prev_ai: Dict[str, Any]) -> Optional[float]:
    """Прошлый балл заказчика для изменения (``delta``) — только если он посчитан той же моделью: балл прежней
    модели (поведенческие признаки) с новым не сравним (02.07.2026: «−23,5» у РАНХиГС из-за смены модели)."""
    prev = (prev_ai or {}).get("customer") or {}
    current = CUSTOMER_SCORE_VERSION if _model_on() else None
    return prev.get("score") if (prev.get("score_model") or {}).get("version") == current else None


def _model_on() -> bool:
    """Включена ли модель сводной аналитики (``CUSTOMER_SCORE_MODEL = "quality"``)."""
    from configs import settings

    return getattr(settings, "CUSTOMER_SCORE_MODEL", "aggregate") == "quality"


def customer_quality(contracts: Sequence[Dict[str, Any]], behaviour_score: float, settings: Any) -> Dict[str, Any]:
    """Сводный показатель заказчика по «Модели сводной аналитики» (РАО, 2025).

    ``Псвод = Σ Пблок``, ``Пблок = (Σ k_i × П_i) × 100 × Кблок``. Показатель организации ``П_i`` — среднее по её
    проанализированным закупкам; показатель закупки — ``1 − интенсивность`` рисков каталога, отнесённых к показателю
    (``CUSTOMER_QUALITY_BLOCKS``), «шумовым ИЛИ» с затуханием, как балл закупки; нарушения весят
    ``CUSTOMER_VIOLATION_WEIGHT``. Нет рисков — 1. Блоки реализации и приёмки — только по закупкам с заключённым
    контрактом; блок без таких закупок не оценивается, и веса оценённых блоков пересчитываются на 100.

    Args:
        contracts: Закупки заказчика за период (строки ``customer_contracts.sql``).
        behaviour_score: Балл поведенческих признаков заказчика (0–100), учитывается с ``CUSTOMER_BEHAVIOUR_WEIGHT``.
        settings: Модель и веса.

    Returns:
        Dict[str, Any]: ``quality_index`` (Псвод), ``score`` (100 − Псвод), ``zone``, ``blocks`` (по блоку:
        ``value`` — Пблок, ``quality`` — Σ k·П × 100, ``weight``, ``contracts``, ``indicators``), ``analyzed``.
    """
    analyzed = [c for c in contracts if cp.num(c.get("score")) is not None]
    risks = {id(c): contract_risks(c) for c in analyzed}
    blocks: Dict[str, Any] = {}
    for b in settings.CUSTOMER_QUALITY_BLOCKS:
        pool = analyzed if b["applies"] == "all" else [c for c in analyzed if _has_contract(c)]
        inds = []
        for code, title, k, codes in b["indicators"]:
            values, failed, found = [], 0, Counter()
            for c in pool:
                rs = [r for r in risks[id(c)] if r["rule_id"] in codes]
                x = cp.decayed_or([_stage_weight(r, settings) for r in rs], settings.SCORE_DECAY)
                values.append(1 - x)
                if rs:
                    failed += 1
                    found.update({r["rule_id"] for r in rs})
            inds.append({"code": code, "title": title, "weight": k,
                         "value": round(sum(values) / len(values), 3) if values else None,
                         "contracts_with_risks": failed, "assessed": bool(codes),
                         "top": [{"rule_id": r, "title": risk_catalog.title(r), "contracts": n}
                                 for r, n in found.most_common(3)]})
        # показатели, которым в риск-мониторинге не сопоставлен ни один риск (П32, П33), не оцениваются: их вес
        # делится между оценёнными, иначе блок получал бы «соответствует» за отсутствие данных
        rated_inds = [i for i in inds if i["assessed"]]
        kw = sum(i["weight"] for i in rated_inds) or 1.0
        quality = round(100 * sum(i["weight"] * i["value"] for i in rated_inds) / kw, 1) if pool and rated_inds else None
        blocks[b["name"]] = {"title": b["title"], "weight": b["weight"], "contracts": len(pool), "quality": quality,
                             "value": round(quality * b["weight"], 1) if quality is not None else None,
                             "indicators": inds}
    rated = [v for v in blocks.values() if v["quality"] is not None]
    q = None
    if rated:
        q = sum(v["quality"] * v["weight"] for v in rated) / (sum(v["weight"] for v in rated) or 1.0)
        q *= 1 - settings.CUSTOMER_BEHAVIOUR_WEIGHT * (behaviour_score or 0) / 100
        q = round(q, 1)
    return {"quality_index": q, "score": round(100 - q, 1) if q is not None else None,
            "zone": quality_zone(q, settings.CUSTOMER_QUALITY_ZONES), "blocks": blocks, "analyzed": len(analyzed),
            "behaviour": {"score": behaviour_score, "weight": settings.CUSTOMER_BEHAVIOUR_WEIGHT},
            "rated_blocks": [k for k, v in blocks.items() if v["quality"] is not None]}


def _finish(metrics: Dict[str, Any], risks: List[Dict[str, Any]], previous_score: Optional[float], settings: Any,
            **extra: Any) -> Dict[str, Any]:
    """Объединение рисков, балл и зона секции."""
    merged = passport.merge_risks(risks)
    prof = cp.profile(merged, previous_score, (), settings.CONFIRMED_WEIGHT, tuple(settings.SCORE_ZONES),
                      settings.SCORE_DECAY, settings.AI_UNCONFIRMED_WEIGHT)
    return {"metrics": metrics, **extra, "risks": merged, "score": prof["score"], "zone": prof["zone"],
            "delta": prof["delta"], "previous_score": previous_score, "components": prof["components"],
            "top_factors": prof["top_factors"]}


def _num(v: Any) -> str:
    """Число для текста по-русски: 43.2 → «43,2»."""
    return str(v).replace(".", ",")


def _pct(share: Optional[float]) -> str:
    """Доля в процентах без лишних знаков: 0.333 → «33 %»."""
    return f"{round(100 * (share or 0))} %"


def resume_facts(role: str, section: Dict[str, Any], settings: Any) -> List[str]:
    """Факты секции готовыми фразами — из них модель пишет резюме, ничего не вычисляя сама.

    По сырым метрикам модель путала смысл: «способ закупки не указан» — как «закупка без конкурса», три поставщика
    с равной долей — как «доминирует первый», а при трёх контрактах делала выводы о концентрации (20.10.2026).

    Args:
        role: ``customer`` / ``supplier``.
        section: Секция (``metrics``, ``top_suppliers`` / ``top_customers``, ``risks``, ``score``).
        settings: Пороги (``ORG_MIN_CONTRACTS``).

    Returns:
        List[str]: Фразы в порядке: объём, конкуренция, цены, исполнение, контрагенты, риски, балл.
    """
    m = section["metrics"]
    n = m["contracts"]
    facts = [f"Закупок за период: {n}, из них с заключённым контрактом: {m['with_contract']}; сумма контрактов "
             f"{cp.money(m['contract_sum'])} руб., сумма НМЦК {cp.money(m['nmck_sum'])} руб"
             + (f" (закупок без НМЦК в данных: {m['nmck_missing']} — суммы не сопоставимы)" if m.get("nmck_missing") else "")
             + "."]
    known = n - m["method_unknown"]
    if known:
        facts.append("Все закупки с известным способом — конкурентные." if not m["noncompetitive"] else
                     f"У единственного поставщика: {m['noncompetitive']} из {known} закупок с известным способом.")
    if m["method_unknown"]:
        facts.append(f"Закупок, у которых способ в данных не указан: {m['method_unknown']} (это не означает закупку "
                     "без конкурса).")
    if m["single_application_share"] is not None:
        # с готовой оценкой относительно порога: модель называла 7,6 % «высокой долей» (29.11.2026)
        level = ("выше" if m["single_application_share"] >= settings.CUSTOMER_LOW_COMPETITION_SHARE else "ниже")
        facts.append(f"Конкурентных закупок с одной заявкой: {m['single_application']}"
                     + (f" из {m['single_application_base']} с известным числом заявок"
                        if m.get("single_application_base") else "")
                     + f" ({_pct(m['single_application_share'])}"
                     f" — {level} порога низкой конкуренции {_pct(settings.CUSTOMER_LOW_COMPETITION_SHARE)}).")
    if m["avg_discount_pct"] is not None:
        facts.append(f"Среднее снижение цены победителем {m['avg_discount_pct']} %; снижение ≥ {settings.DEMPING_PCT} % "
                     f"(антидемпинговые меры) — {m['demping']} из {m.get('discount_base') or 'тех'} закупок, где снижение "
                     f"известно (среднее посчитано по ним же).")
    if m["modified"] or m["terminated"]:
        base = m.get("contracts_base") or m.get("with_contract")
        def _of(k: str) -> str:
            """« (38 %)» — доля, если она есть в метриках."""
            return f" ({_pct(m[k + '_share'])})" if m.get(k + "_share") is not None else ""

        facts.append((f"Из {base} заключённых контрактов изменено" if base else "Контрактов изменено")
                     + f" {m['modified']}{_of('modified')}, расторгнуто {m['terminated']}{_of('terminated')}.")
    if m["penalties"]:
        # dataset.contract.penalty_fact: в XML контракта ЕИС есть payingPenaltiesInfo — просрочка и расчёт пеней
        # (ответ разработчика 29.11.2026); раньше — «с начисленными неустойками»
        facts.append(f"Контрактов, по которым в ЕИС есть сведения о просрочке и расчёте пеней: {m['penalties']} из "
                     f"{m['with_contract']}.")
    cm = m.get("complaints")
    if cm and cm["total"]:
        if role == "customer":
            facts.append(f"Жалоб на закупки заказчика: {cm['total']} (закупок с жалобами {cm['purchases']}); признаны "
                         f"обоснованными полностью или частично — {cm['justified']}, необоснованными — {cm['unfounded']}, "
                         f"отозваны или возвращены — {cm['withdrawn']}, без решения в данных — {cm['pending']}"
                         + (f"; на оператора электронной площадки (не о действиях заказчика) — {cm['against_operator']}"
                            if cm.get("against_operator") else "") + ".")
        else:
            facts.append(f"Жалоб, поданных поставщиком: {cm['total']} (заказчиков: {cm['customers']}); "
                         f"обоснованных — {cm['justified']}, необоснованных — {cm['unfounded']}"
                         + (f"; закупок, где после своей жалобы он заключил контракт: {cm['won_after_complaint']}"
                            if cm.get("won_after_complaint") else "") + ".")
    ck = m.get("control_checks")
    if ck:
        if ck["as_subject"]:
            facts.append(f"Внеплановых проверок контрольных органов, где заказчик — субъект проверки: {ck['as_subject']}, "
                         f"нарушения выявлены в {ck['as_subject_violations']}, предписаний — {ck['prescriptions']}.")
        if ck["via_purchases"]:
            facts.append(f"Проверок организаций, проводивших закупки заказчика (уполномоченный орган, специализированная "
                         f"организация): {ck['via_purchases']}, с нарушениями — {ck['via_purchases_violations']}; "
                         f"закупок заказчика в этих проверках — {ck['purchases_checked']}.")
    if role == "supplier" and m.get("known_participations"):
        facts.append(f"Известное участие в закупках (победы и собственные жалобы — остальные участники в ЕИС скрыты): "
                     f"{m['known_participations']}.")
    top = section.get("top_suppliers") if role == "customer" else section.get("top_customers")
    linked = m.get("with_supplier") if role == "customer" else m.get("with_customer")
    other = "поставщик" if role == "customer" else "заказчик"
    if top and linked:
        if linked < settings.ORG_MIN_CONTRACTS:
            facts.append(f"{other.capitalize()} указан в данных только у {linked} из {n} закупок — для выводов о концентрации и "
                         f"«любимом {other}е» данных мало (нужно не меньше {settings.ORG_MIN_CONTRACTS}).")
        elif len(top) > 1 and top[0]["contracts"] == top[1]["contracts"]:
            facts.append(f"Контрагентов: {len(top)}; у нескольких одинаковое число контрактов — ни один не преобладает.")
        else:
            t = top[0]
            by_sum = max(top, key=lambda x: x.get("share_sum") or 0)
            line = f"Крупнейший {other} — {t['name'] or t['inn']}: {t['contracts']} из {linked} контрактов ({_pct(t['share'])})"
            if by_sum is t and t.get("share_sum") is not None:
                line += f", {_pct(t['share_sum'])} суммы контрактов"
            elif by_sum.get("share_sum") is not None:
                line += f"; по сумме крупнейший — {by_sum['name'] or by_sum['inn']}: {_pct(by_sum['share_sum'])} суммы"
            facts.append(line + ".")
    if m.get("analyzed"):
        facts.append(f"Проанализировано по документам закупок: {m['analyzed']} из {n}, средний балл {_num(m['avg_score'])}, "
                     f"в красной зоне {m['red_zone']}" + (f" ({_pct(m['red_zone_share'])} оценённых)"
                                                          if m.get("red_zone_share") is not None else "") + ".")
    if section["risks"]:
        facts.append("Признаки риска: " + "; ".join(f"{r['title']}: {r['description']}" if r.get("description") else str(r["title"])
                                                   for r in section["risks"][:4]) + ".")
    else:
        facts.append("Признаков риска по правилам не выявлено.")
    zones = {"green": "зелёная зона", "yellow": "жёлтая зона", "red": "красная зона"}
    model = section.get("score_model")
    if model and model.get("quality_index") is not None:
        parts = []
        for b in model["blocks"].values():
            if b["quality"] is None:
                parts.append(f"{b['title']} — не оценивалось (нет закупок с заключённым контрактом)")
                continue
            weak = [i for i in b["indicators"] if i["contracts_with_risks"]]
            parts.append(f"{b['title']} — {_num(b['quality'])} из 100" + (
                " (замечания: " + ", ".join(f"{i['title']} — в {i['contracts_with_risks']} из {b['contracts']} закупок"
                                            for i in weak[:3]) + ")" if weak else ", замечаний нет"))
        facts.append("Сводный показатель качества закупочной деятельности по модели сводной аналитики: "
                     f"{_num(model['quality_index'])} из 100 ({zones.get(model['zone'], model['zone'])}). По блокам: "
                     + "; ".join(parts) + ".")
        if section.get("behaviour_score"):
            facts.append(f"Поведенческие признаки по совокупности закупок оценены отдельно: {_num(section['behaviour_score'])}.")
        if any(a.get("code") == "red_share" for a in section.get("alerts") or []):
            # противоречие называется прямо, чтобы модель не сгладила его в «высокое качество, низкий риск»
            facts.append(f"Несмотря на высокий сводный показатель, в красной зоне {m['red_zone']} из {m['analyzed']} "
                         "оценённых закупок: риски выявлены в основном в документации (этап заключения), а он весит в "
                         "сводном показателе меньше исполнения и приёмки.")
    if section.get("zone"):
        facts.append(f"Балл риска {_num(section['score'])} ({zones.get(section['zone'], section['zone'])}).")
    else:
        facts.append("Качество закупочной деятельности не оценено (нет закупок для расчёта сводного показателя); "
                     f"поведенческий балл {_num(section['score'])}.")
    return facts


def default_resume(role: str, name: str, section: Dict[str, Any], settings: Any = None) -> str:
    """Резюме секции шаблоном (без модели): название и факты :func:`resume_facts`."""
    if settings is None:
        from configs import settings
    from risk_monitoring import text_format

    who = "Заказчик" if role == "customer" else "Поставщик"
    facts = resume_facts(role, section, settings)
    # факты — списком, итоговый балл — отдельным абзацем (формат заключений ИИ)
    return text_format.compose(f"{who} {name}. {facts[-1]}", facts[:-1], intro="Основное:") if facts else f"{who} {name}."
