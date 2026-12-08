"""Отправка ряда «история оценки на даты» в журнал внешней системы (06.12.2026).

Ряд закупки и организации копится у нас (``rm_snapshots``, ``source = history``). Журнал внешней системы
(``risk_monitoring_ai_analysis_log``) получает его методом Артура ``PUT /api/risk-monitoring/ai-analysis-log/history``:
точки ``{as_of, ai_analysis}`` заменяют ранее загруженные точки записи в границах ``since`` / ``through``; обычные
записи журнала (``PATCH ai-analysis``) не трогаются.

* **закупка** — ``profile.score``, ``profile.zone``, ``passport.stage`` на каждую дату ряда: события ЕИС, решения
  аналитиков, пересчёты затухания (:meth:`ContractAnalyzer.history`); заменяется вся загруженная история закупки, при
  ``until`` — по эту дату;
* **организация** — ``customer.quality_index`` / ``score`` / ``zone`` и ``supplier.score`` / ``zone``; замена — в
  окне ряда (``since`` … ``through``), обе роли сразу.

Отправка включена только в окружениях ``RM_HISTORY_PUSH_ENVS`` (метод выложен на stage). Сбой не выбрасывается:
ряд у нас уже записан, отправку можно повторить пересборкой истории.
"""
from typing import Any, Dict, List, Optional, Sequence

from configs import settings
from configs.logger import get_logger

logger = get_logger(__name__)

TABLES = {"contract": "risk_monitoring_contracts", "organisation": "risk_monitoring_organisations"}
FIRST_DAY = "2000-01-01"   # начало замены для первой пачки длинного ряда (без since API заменяет всю историю)


def enabled(env: str) -> bool:
    """Отправлять ли ряд в окружении ``env``."""
    return str(env or "").lower() in {e.lower() for e in (settings.RM_HISTORY_PUSH_ENVS or ())}


def row(kind: str, snap: Dict[str, Any]) -> Dict[str, Any]:
    """Точка журнала из среза.

    Args:
        kind: ``contract`` / ``organisation``.
        snap: Срез ``rm_snapshots`` (:mod:`risk_monitoring.snapshots`).

    Returns:
        Dict[str, Any]: ``{"as_of", "ai_analysis"}``; в ``ai_analysis`` — те же поля, что журнал берёт из ``PATCH``,
        и ``as_of``.
    """
    if kind == "contract":
        ai = {"profile": {"score": snap.get("score"), "zone": snap.get("zone")},
              "passport": {"stage": snap.get("stage")}}
    else:
        cust, supp = snap.get("customer") or {}, snap.get("supplier") or {}
        ai = {}
        if cust:
            ai["customer"] = {"quality_index": cust.get("quality_index"), "score": cust.get("score"),
                              "zone": cust.get("zone")}
        if supp:
            ai["supplier"] = {"score": supp.get("score"), "zone": supp.get("zone")}
    ai["as_of"] = snap["as_of"]
    return {"as_of": snap["as_of"], "ai_analysis": ai}


def batches(rows: Sequence[Dict[str, Any]], since: Optional[str], through: Optional[str],
            size: int) -> List[Dict[str, Any]]:
    """Пакеты ``PUT`` с непересекающимися границами, покрывающими всё окно замены.

    Один пакет — границы как заданы. Несколько — первый с ``since`` (или ``FIRST_DAY``) по дату своей последней точки,
    следующие — со дня после неё; последний — по ``through`` (без него — «с этой даты и дальше»). Пустой ряд — один
    пакет без точек: загруженная история в окне очищается.

    Args:
        rows: Точки по возрастанию ``as_of``.
        since: Начало окна или ``None``.
        through: Конец окна или ``None``.
        size: Точек в пакете.

    Returns:
        List[Dict[str, Any]]: ``{"rows", "since", "through"}``.
    """
    from datetime import date, timedelta

    size = max(1, int(size))
    if len(rows) <= size:
        return [{"rows": list(rows), "since": since, "through": through if since else None}]
    out, start = [], since or FIRST_DAY
    for i in range(0, len(rows), size):
        part = list(rows[i:i + size])
        last = i + size >= len(rows)
        end = through if last else part[-1]["as_of"]
        out.append({"rows": part, "since": start, "through": end})
        if not last:
            start = (date.fromisoformat(part[-1]["as_of"]) + timedelta(days=1)).isoformat()
    return out


async def push(api: Any, env: str, kind: str, record_id: int, series: Sequence[Dict[str, Any]],
               since: Optional[str] = None, through: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Отправляет ряд записи в журнал внешней системы.

    Args:
        api: ``RiskMonitoringAPI`` (с ``put_history``).
        env: Окружение.
        kind: ``contract`` / ``organisation``.
        record_id: id записи во внешней БД.
        series: Прореженный ряд срезов по возрастанию ``as_of`` (:func:`snapshots.thin`).
        since: Начало окна замены.
        through: Конец окна замены.

    Returns:
        Optional[Dict[str, Any]]: ``{"deleted", "inserted", "batches"}``, ``{"error": …}`` или ``None`` — отправка
        выключена в окружении.
    """
    if not enabled(env) or api is None or not hasattr(api, "put_history"):
        return None
    rows = [row(kind, s) for s in series if s.get("as_of")]
    total = {"deleted": 0, "inserted": 0, "batches": 0}
    try:
        for b in batches(rows, since, through, settings.RM_HISTORY_PUSH_BATCH):
            res = await api.put_history(TABLES[kind], record_id, b["rows"], b["since"], b["through"])
            data = res.get("data") if isinstance(res.get("data"), dict) else res
            if not isinstance(data, dict) or ("deleted" not in data and "inserted" not in data):
                # 200 без счётчиков (08.12.2026: stage отвечал так на весь полный проход, а в журнале — ни строки) —
                # не успех: текст ответа — в ошибку, чтобы было видно, что вернул метод
                raise ValueError(f"ответ без deleted/inserted: {str(res)[:300]}")
            total["deleted"] += int(data.get("deleted") or 0)
            total["inserted"] += int(data.get("inserted") or 0)
            total["batches"] += 1
    except Exception as e:  # noqa: BLE001 — ряд у нас записан, сбой отправки не останавливает пересборку
        logger.warning(f"История {kind} {record_id} не отправлена в журнал: {type(e).__name__}: {e}")
        return {**total, "error": f"{type(e).__name__}: {e}"}
    return total
