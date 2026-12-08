"""Сводка за произвольный период по срезам оценки (этап 3 «анализа на дату», 30.11.2026).

Сводки дня, недели и месяца собираются из ежедневных прогонов (``daily``, ``period_summary``): за период, который
не совпадает с ними, сводки нет. Срезы (``rm_snapshots``) дают состояние каждой закупки на любую дату, поэтому
сводка за период ``[since, until]`` — это разница состояний:

* **на начало** — состояние на конец дня перед ``since``, **на конец** — на конец дня ``until``;
* состояние закупки на дату — ряд «история на даты» (``source = history``), если он посчитан, иначе последний
  живой срез;
* **изменения** — вошли в красную зону и вышли из неё, новые в мониторинге (на начало состояния не было), рост и
  снижение балла, коды рисков, появившиеся и снятые за период;
* **вошли в красную зону** (08.12.2026) — по дням, как плитка дашборда «Перешли в красную зону» и сводки дня,
  недели и месяца: закупка, которая хотя бы в один день периода перешла в красную зону (в том числе новая с первой
  оценкой в красной и вышедшая из неё к концу периода), — один раз. Без срезов за период — по началу и концу.

Только код и внутренняя БД; внешняя система не меняется. Чистые функции; данные готовит эндпоинт
``GET /risk-monitoring/summary/range``.
"""
from collections import Counter
from datetime import date, timedelta
from typing import Any, Dict, List, Optional

from risk_monitoring import risk_catalog

SCHEMA_VERSION = "rm-range-2"   # 08.12.2026: to_red по дням (rule, still_red, net)
ZONES = ("green", "yellow", "red")
ZONE_NAMES = {"green": "зелёная", "yellow": "жёлтая", "red": "красная"}


def day_before(d: str) -> str:
    """Дата накануне ``ГГГГ-ММ-ДД``."""
    return (date.fromisoformat(d) - timedelta(days=1)).isoformat()


def merge_states(history: Dict[int, Dict[str, Any]], any_source: Dict[int, Dict[str, Any]]) -> Dict[int, Dict[str, Any]]:
    """Состояние на дату: ряд «история на даты», где он есть, иначе любой последний срез."""
    out = dict(any_source)
    out.update(history)
    return out


def days_to_red(start: Dict[int, Dict[str, Any]], rows: Dict[int, List[Dict[str, Any]]],
                history_ids: Optional[set] = None) -> Dict[int, Dict[str, Any]]:
    """Закупки, которые хотя бы в один день периода перешли в красную зону (08.12.2026).

    Правило плитки «Перешли в красную зону» и сводок дня, недели и месяца: на дату — одна точка (рассчитанная
    последней); переход — точка красная, а предыдущая (или состояние на начало) не красная или её нет. У закупки с
    рядом «история на даты» берутся только его точки — так же состояние на дату выбирает :func:`merge_states`.

    Args:
        start: Состояние на конец дня перед началом периода (``id → срез``).
        rows: Срезы за период (``id → [{as_of, source, zone, score}]`` по дате и порядку записи).
        history_ids: Закупки, у которых состояние берётся из ряда «история на даты» (есть такой срез на начало).

    Returns:
        Dict[int, Dict[str, Any]]: ``id → {on, score}`` — день первого перехода в периоде и балл в этот день.
    """
    history_ids = history_ids or set()
    out: Dict[int, Dict[str, Any]] = {}
    for cid, items in rows.items():
        hist = cid in history_ids or any(r.get("source") == "history" for r in items)
        if hist:
            items = [r for r in items if r.get("source") == "history"]
        by_day: Dict[str, Dict[str, Any]] = {}
        for r in items:                       # по порядку записи: последняя за дату перезаписывает прежние
            by_day[r["as_of"]] = r
        prev = (start.get(cid) or {}).get("zone")
        for day in sorted(by_day):
            zone = by_day[day].get("zone")
            if zone == "red" and prev != "red":
                out[cid] = {"on": day, "score": by_day[day].get("score")}
                break                          # закупка считается один раз — по первому переходу
            prev = zone
    return out


def _zones(states: Dict[int, Dict[str, Any]]) -> Dict[str, int]:
    """Число закупок по зонам."""
    c = Counter(s.get("zone") for s in states.values())
    return {z: c.get(z, 0) for z in ZONES}


def _score(s: Optional[Dict[str, Any]]) -> Optional[float]:
    """Балл среза."""
    try:
        return None if not s or s.get("score") is None else float(s["score"])
    except (TypeError, ValueError):
        return None


def build(start: Dict[int, Dict[str, Any]], end: Dict[int, Dict[str, Any]], since: str, until: str,
          cards: Optional[Dict[int, Dict[str, Any]]] = None, top: int = 10, min_delta: float = 5.0,
          entered_red: Optional[Dict[int, Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Сводка за период из состояний на начало и на конец.

    Args:
        start: Состояние закупок на конец дня перед ``since`` (``id → срез``).
        end: Состояние на конец дня ``until``.
        since: Начало периода ``ГГГГ-ММ-ДД``.
        until: Конец периода.
        cards: Реквизиты закупок для списков (``number``, ``customer_name``, ``subject``).
        top: Сколько закупок в списках.
        min_delta: Рост или снижение балла не меньше стольких пунктов — в списки изменений.
        entered_red: Переходы в красную зону по дням (:func:`days_to_red`). Задан — ``to_red`` считается по нему
            (правило плитки и сводок месяца), иначе — красные на конец и не красные на начало.

    Returns:
        Dict[str, Any]: ``period``, ``contracts`` (на начало, на конец, новые, изменились), ``zones`` (на начало и
        на конец), ``to_red``, ``from_red``, ``score_up``, ``score_down``, ``new_risks``, ``closed_risks`` (по кодам),
        ``facts``, ``resume``.
    """
    cards = cards or {}

    def item(cid: int, **extra: Any) -> Dict[str, Any]:
        """Строка списка закупок."""
        c = cards.get(cid) or {}
        return {"card_id": cid, "number": c.get("number"), "customer": c.get("customer_name"),
                "subject": c.get("subject"), **extra}

    changed, new, to_red, from_red, up, down = [], [], [], [], [], []
    new_codes, closed_codes = Counter(), Counter()
    for cid, e in end.items():
        s = start.get(cid)
        if s is None:
            new.append(cid)
        if s is not None and e.get("as_of") == s.get("as_of") and e.get("score") == s.get("score"):
            continue
        if s is not None:
            changed.append(cid)
        was, now = (s or {}).get("zone"), e.get("zone")
        if now == "red" and was != "red":
            to_red.append(item(cid, score_from=_score(s), score_to=_score(e), was=was, new=s is None))
        if was == "red" and now != "red":
            from_red.append(item(cid, score_from=_score(s), score_to=_score(e), now=now))
        a, b = _score(s), _score(e)
        if a is not None and b is not None and abs(b - a) >= min_delta:
            (up if b > a else down).append(item(cid, score_from=a, score_to=b, delta=round(b - a, 1)))
        old_set, new_set = set((s or {}).get("risk_codes") or []), set(e.get("risk_codes") or [])
        new_codes.update(new_set - old_set)
        closed_codes.update(old_set - new_set)
    net_to_red = len(to_red)
    rule = "start_end"
    if entered_red is not None:
        # переходы по дням (08.12.2026): в списке и вышедшие к концу периода; зона на конец — в ``now``
        rule = "days"
        to_red = [item(cid, score_from=_score(start.get(cid)), score_to=_score(end.get(cid)),
                       was=(start.get(cid) or {}).get("zone"), new=cid not in start, on=v["on"],
                       score_red=v.get("score"), now=(end.get(cid) or {}).get("zone"))
                  for cid, v in entered_red.items()]
    up.sort(key=lambda x: -x["delta"])
    down.sort(key=lambda x: x["delta"])
    to_red.sort(key=lambda x: -(x.get("score_red") or x["score_to"] or 0))

    def codes(c: Counter) -> List[Dict[str, Any]]:
        """Коды рисков с числом закупок, по убыванию."""
        return [{"rule_id": k, "title": risk_catalog.title(k), "contracts": n} for k, n in c.most_common(top)]

    out = {
        "schema_version": SCHEMA_VERSION,
        "period": {"since": since, "until": until, "start_state_on": day_before(since)},
        "contracts": {"start": len(start), "end": len(end), "new": len(new), "changed": len(changed)},
        "zones": {"start": _zones(start), "end": _zones(end)},
        # rule: days — хотя бы раз за период по дням (как плитка), start_end — по началу и концу;
        # still_red — из них красные на конец; net — красные на конец и не красные на начало
        "to_red": {"total": len(to_red), "items": to_red[:top], "rule": rule,
                   "still_red": sum(1 for x in to_red if (end.get(x["card_id"]) or {}).get("zone") == "red"),
                   "net": net_to_red},
        "from_red": {"total": len(from_red), "items": from_red[:top]},
        "score_up": {"total": len(up), "items": up[:top]},
        "score_down": {"total": len(down), "items": down[:top]},
        "new_risks": codes(new_codes),
        "closed_risks": codes(closed_codes),
    }
    out["facts"] = facts(out)
    out["resume"] = " ".join(out["facts"])
    return out


def _n(x: int) -> str:
    """Число с пробелами-разделителями тысяч."""
    return f"{x:,}".replace(",", " ")


def facts(s: Dict[str, Any]) -> List[str]:
    """Факты сводки готовыми фразами (они же — шаблонное резюме)."""
    p, c, z = s["period"], s["contracts"], s["zones"]
    d1 = date.fromisoformat(p["since"]).strftime("%d.%m.%Y")
    d2 = date.fromisoformat(p["until"]).strftime("%d.%m.%Y")
    out = [f"За период {d1}–{d2}: закупок с оценкой на начало {_n(c['start'])}, на конец {_n(c['end'])}; "
           f"новых {_n(c['new'])}, оценка изменилась у {_n(c['changed'])}."]
    tr = s["to_red"]
    if tr.get("rule") == "days":
        # по дням, как плитка «Перешли в красную зону» и сводки месяца (08.12.2026)
        out.append(f"В красной зоне: на начало {_n(z['start']['red'])}, на конец {_n(z['end']['red'])}; "
                   f"перешли в красную зону или оказались в ней при первой оценке — {_n(tr['total'])} "
                   f"(на конец периода в ней {_n(tr['still_red'])}); вышли из неё к концу периода "
                   f"{_n(s['from_red']['total'])}.")
    else:
        out.append(f"В красной зоне: на начало {_n(z['start']['red'])}, на конец {_n(z['end']['red'])}; "
                   f"вошли в красную зону {_n(tr['total'])}, вышли из неё {_n(s['from_red']['total'])}.")
    if s["score_up"]["total"] or s["score_down"]["total"]:
        out.append(f"Балл вырос у {_n(s['score_up']['total'])} закупок, снизился у {_n(s['score_down']['total'])}.")
    if s["new_risks"]:
        out.append("Чаще всего появлялись риски: " + "; ".join(
            f"{r['title'] or r['rule_id']} — {_n(r['contracts'])}" for r in s["new_risks"][:3]) + ".")
    return out
