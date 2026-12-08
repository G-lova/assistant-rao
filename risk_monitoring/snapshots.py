"""Срезы оценки закупок и организаций на дату (этап 1 «анализа на дату», 30.11.2026).

Сейчас у закупки и организации хранится только последний результат (внешняя БД и ``ai_rm_results``), а история
балла во внешней системе (``risk_monitoring_ai_analysis_log``) ведётся по времени записи. Время записи — не дата
состояния: при дозагрузке организации вся история её закупок ложится на один день, исправление метода выглядит как
изменение риска, опоздавший пакет ЕИС попадает в день обработки.

Этот модуль готовит **срез** — короткую запись «какой была оценка и на какую дату данных», которая копится у нас
(таблица ``rm_snapshots``, миграция 017) рядом с каждым сохранением результата. Во внешнюю систему ничего не
пишется и формат ``ai_analysis`` не меняется: срез собирается из уже готового результата.

Даты среза:

* ``as_of`` — дата состояния. У закупки — дата самого позднего события ЕИС, учтённого в анализе
  (``events[0].event_at``: лента отсортирована от новых; если в документе даты нет, сервис ставит дату выгрузки).
  Для пересчётов без новых данных — затухания рисков и решений аналитиков — дата пересчёта: меняется не набор
  документов, а время или решение. У организации — дата расчёта (конец периода аналитики).
* ``recorded_at`` — когда срез записан (ставит БД).

Срез пишется, только если отличается от последнего по объекту (:func:`changed`): балл не меньше чем на
``RM_SNAPSHOT_MIN_SCORE_DELTA``, зона, стадия, набор кодов рисков, Псвод. Затухание сдвигает балл каждый день на
доли пункта — такие сдвиги срезов не порождают.

Чистые функции; запись — :meth:`configs.ai_repo.AIRepo.save_rm_snapshots`.
"""
from datetime import date, datetime
from typing import Any, Dict, Iterable, List, Optional

# виды результатов ai_rm_results, для которых ведутся срезы
KINDS = ("contract", "organisation")
SNAPSHOT_VERSION = 1


def _num(v: Any) -> Optional[float]:
    """Число или ``None``."""
    try:
        return None if v is None or v == "" else round(float(v), 1)
    except (TypeError, ValueError):
        return None


def _day(v: Any) -> Optional[str]:
    """Дата ``ГГГГ-ММ-ДД`` из даты, даты-времени или ISO-строки (с временем, поясом или без)."""
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v.date().isoformat()
    if isinstance(v, date):
        return v.isoformat()
    s = str(v).strip()[:10]
    try:
        return date.fromisoformat(s).isoformat()
    except ValueError:
        return None


def _later(a: Optional[str], b: Optional[str]) -> bool:
    """Момент ``a`` (ISO-строка) не раньше ``b``; сравнение строк по первым 19 знакам — без пояса и долей секунды."""
    return bool(a) and (not b or str(a)[:19] >= str(b)[:19])


def source_of(ai: Dict[str, Any]) -> str:
    """Чем вызван результат: ``analysis`` — анализ закупки, ``decisions`` — пересчёт по решениям аналитиков,
    ``decay`` — пересчёт затухания рисков. Пересчёты пишут свою отметку в ``pipeline`` и не меняют ``analyzed_at``,
    поэтому последней считается самая поздняя отметка."""
    pipe = ai.get("pipeline") or {}
    analyzed = ai.get("analyzed_at")
    marks = [(pipe.get("decisions_recalc_at"), "decisions"), (pipe.get("decay_recalc_at"), "decay")]
    marks = [(t, s) for t, s in marks if t and _later(t, analyzed)]
    if not marks:
        return "analysis"
    return max(marks, key=lambda m: str(m[0])[:19])[1]


def _risk_codes(ai: Dict[str, Any]) -> List[str]:
    """Коды рисков в балле (риски и составные риски), без повторов, по порядку."""
    items = list(ai.get("risks") or []) + list(ai.get("composite_risks") or [])
    return sorted({r.get("rule_id") for r in items if isinstance(r, dict) and r.get("rule_id")})


def _risk_weights(ai: Dict[str, Any]) -> Dict[str, float]:
    """``код → уровень × уверенность × затухание`` (самый сильный риск кода), с округлением до 0,001."""
    out: Dict[str, float] = {}
    for r in list(ai.get("risks") or []) + list(ai.get("composite_risks") or []):
        if not isinstance(r, dict) or not r.get("rule_id"):
            continue
        try:
            w = float(r.get("level") or 0) * float(r.get("confidence") or 0) * \
                float(1.0 if r.get("decay_factor") is None else r["decay_factor"])
        except (TypeError, ValueError):
            continue
        out[r["rule_id"]] = round(max(w, out.get(r["rule_id"], 0.0)), 3)
    return dict(sorted(out.items()))


def _risk_first(ai: Dict[str, Any]) -> Dict[str, str]:
    """Дата первого выявления рисков закупки (``first_detected_at``), без составных."""
    return {r["rule_id"]: r["first_detected_at"] for r in ai.get("risks") or []
            if isinstance(r, dict) and r.get("rule_id") and r.get("first_detected_at")}


def _risk_details(ai: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Риски закупки (без составных): код, уровень, уверенность, источники — как ``ai_analysis.risks[*]``."""
    out = []
    for r in ai.get("risks") or []:
        if isinstance(r, dict) and r.get("rule_id"):
            out.append({"rule_id": r["rule_id"], "level": r.get("level"), "confidence": r.get("confidence"),
                        "sources": r.get("sources")})
    return out


def contract_snapshot(ai: Dict[str, Any], today: Optional[date] = None) -> Optional[Dict[str, Any]]:
    """Срез закупки из её ``ai_analysis``.

    Args:
        ai: Результат анализа закупки (как во внешней БД).
        today: Дата пересчёта для затухания и решений (по умолчанию сегодня).

    Returns:
        Optional[Dict[str, Any]]: Срез или ``None``, если результат не завершён или в нём нет балла.
    """
    if not isinstance(ai, dict) or (ai.get("pipeline") or {}).get("status") != "completed":
        return None
    prof = ai.get("profile") or {}
    score = _num(prof.get("score"))
    if score is None:
        return None
    pipe = ai.get("pipeline") or {}
    events = [e for e in (ai.get("events") or []) if isinstance(e, dict)]
    last_event = _day(events[0].get("event_at")) if events else None
    source = source_of(ai)
    recalc = pipe.get("decisions_recalc_at") if source == "decisions" else pipe.get("decay_recalc_at")
    if source == "analysis":
        as_of = last_event or _day(ai.get("analyzed_at")) or (today or date.today()).isoformat()
    else:
        as_of = _day(recalc) or (today or date.today()).isoformat()
    return {
        "as_of": as_of,
        "source": source,
        "score": score,
        "zone": prof.get("zone"),
        "stage": (ai.get("passport") or {}).get("stage"),
        "risk_codes": _risk_codes(ai),
        # сила каждого риска в балле: уровень × уверенность × затухание — для сверки ряда с текущим результатом
        "risk_weights": _risk_weights(ai),
        # дата первого выявления каждого риска (08.12.2026): в ряду «история на даты» — по дате события ЕИС; от неё
        # текущая оценка считает затухание (risk_dynamics.apply_decay, origin)
        "risk_first": _risk_first(ai),
        # риски в объёме строки customer_contracts.sql — для аналитики организации на дату (org_history)
        "risks": _risk_details(ai),
        "last_event_date": last_event,
        "events": len(events),
        "analyzed_at": ai.get("analyzed_at"),
        "input_hash": pipe.get("input_hash"),
        # версия метода: при смене каталога или формата скачок балла — артефакт метода, а не изменение риска
        "method": {k: pipe.get(k) for k in ("schema_version", "catalog_version") if pipe.get(k)},
        "debug": bool(pipe.get("debug")),
        "v": SNAPSHOT_VERSION,
    }


def organisation_snapshot(ai: Dict[str, Any], today: Optional[date] = None) -> Optional[Dict[str, Any]]:
    """Срез организации: Псвод, балл и зона заказчика, балл и зона поставщика.

    Args:
        ai: Результат анализа организации.
        today: Дата расчёта, если в результате её нет.

    Returns:
        Optional[Dict[str, Any]]: Срез или ``None``, если нет ни одной секции с баллом.
    """
    if not isinstance(ai, dict) or (ai.get("pipeline") or {}).get("status") != "completed":
        return None
    cust, supp = ai.get("customer") or {}, ai.get("supplier") or {}
    if _num(cust.get("score")) is None and _num(supp.get("score")) is None:
        return None
    pipe = ai.get("pipeline") or {}
    return {
        "as_of": _day(ai.get("analyzed_at")) or _day(pipe.get("analyzed_at")) or (today or date.today()).isoformat(),
        "source": "analysis",
        "score": _num(cust.get("score")) if _num(cust.get("score")) is not None else _num(supp.get("score")),
        "zone": cust.get("zone") if cust else supp.get("zone"),
        "customer": {"quality_index": _num(cust.get("quality_index")), "score": _num(cust.get("score")),
                     "zone": cust.get("zone")} if cust else None,
        "supplier": {"score": _num(supp.get("score")), "zone": supp.get("zone")} if supp else None,
        "period": ai.get("period"),
        "method": {k: pipe.get(k) for k in ("schema_version", "catalog_version") if pipe.get(k)},
        "debug": bool(pipe.get("debug")),
        "v": SNAPSHOT_VERSION,
    }


def snapshot(kind: str, ai: Dict[str, Any], today: Optional[date] = None) -> Optional[Dict[str, Any]]:
    """Срез результата вида ``kind`` (``contract`` / ``organisation``); для прочих видов — ``None``."""
    if kind == "contract":
        return contract_snapshot(ai, today)
    if kind == "organisation":
        return organisation_snapshot(ai, today)
    return None


def _key(snap: Dict[str, Any]) -> tuple:
    """Поля, изменение которых (кроме балла) даёт новый срез."""
    cust = snap.get("customer") or {}
    supp = snap.get("supplier") or {}
    return (snap.get("as_of"), snap.get("zone"), snap.get("stage"), tuple(snap.get("risk_codes") or ()),
            cust.get("zone"), cust.get("quality_index"), supp.get("zone"), tuple(sorted((snap.get("method") or {}).items())))


def _scores(snap: Dict[str, Any]) -> List[Optional[float]]:
    """Баллы среза: общий, заказчика, поставщика."""
    return [snap.get("score"), (snap.get("customer") or {}).get("score"), (snap.get("supplier") or {}).get("score")]


def changed(prev: Optional[Dict[str, Any]], new: Dict[str, Any], min_delta: float = 1.0,
            ignore_date: bool = False) -> bool:
    """Нужен ли новый срез.

    Новый — если прошлого нет, изменились дата состояния, зона, стадия, коды рисков, Псвод, версия метода или любой
    балл сдвинулся не меньше чем на ``min_delta``.

    Args:
        prev: Последний записанный срез объекта.
        new: Новый срез.
        min_delta: Порог изменения балла, пунктов.
        ignore_date: Не считать изменением другую дату состояния — для ряда «история на даты», где даты разные у
            всех срезов, а между срезами значение считается неизменным (график ступенькой).

    Returns:
        bool: Записывать ли срез.
    """
    if not prev:
        return True
    a, b = _key(prev), _key(new)
    if ignore_date:
        a, b = a[1:], b[1:]
    if a != b:
        return True
    for a, b in zip(_scores(prev), _scores(new)):
        if (a is None) != (b is None):
            return True
        if a is not None and abs(float(a) - float(b)) >= float(min_delta):
            return True
    return False


def to_write(kind: str, items: Iterable[tuple], last: Dict[int, Dict[str, Any]], min_delta: float = 1.0,
             today: Optional[date] = None) -> List[tuple]:
    """Срезы, которые нужно записать: ``(external_id, срез)``.

    Args:
        kind: Вид результата.
        items: ``(external_id, ai_analysis)``.
        last: Последний срез по ``external_id``.
        min_delta: Порог изменения балла.
        today: Дата пересчёта.

    Returns:
        List[tuple]: ``(external_id, срез)``; несколько результатов одного объекта в пачке — по последнему.
    """
    out: Dict[int, Dict[str, Any]] = {}
    for eid, ai in items:
        snap = snapshot(kind, ai, today)
        if snap is None:
            continue
        eid = int(eid)
        prev = out.get(eid) or last.get(eid)
        if changed(prev, snap, min_delta):
            out[eid] = snap
    return list(out.items())


def thin(series: Iterable[Dict[str, Any]], min_delta: float = 1.0) -> List[Dict[str, Any]]:
    """Ряд «история на даты» без срезов, не отличающихся от предыдущего в ряду (график ступенькой).

    Тем же рядом пишутся ``rm_snapshots`` (:meth:`configs.ai_repo.AIRepo.replace_history_snapshots`) и точки журнала
    внешней системы (:mod:`risk_monitoring.history_push`).
    """
    kept: List[Dict[str, Any]] = []
    for snap in series:
        if changed(kept[-1] if kept else None, snap, min_delta, ignore_date=True):
            kept.append(snap)
    return kept
