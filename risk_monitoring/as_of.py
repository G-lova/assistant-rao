"""Входные данные закупки на дату (этап 2 «анализа на дату», 30.11.2026).

Оценка закупки на дату D строится только по тому, что было известно к концу дня D:

* **XML ЕИС** — с датой события не позже D (``event.event_at``; если в документе даты нет — дата выгрузки);
* **файлы** — приложенные к таким XML (``xml_source_id``). Файл без привязки к XML датировать нечем — он
  учитывается всегда (число таких файлов — в ``approximations``). Замена новой редакцией (``superseded_by``)
  действует, только если XML новой редакции уже был к дате D;
* **карточка** (``dataset``) — внешняя система хранит только текущее состояние. Разделы, которых к дате D ещё не
  было, убираются: контракт и поставщик — пока нет ни одного XML группы «контракт», протокол — пока нет протокола,
  исполнение — пока нет XML исполнения. Раздел убирается, только если у закупки вообще есть XML этой группы: если
  мониторинг начался позже заключения контракта, данных для датировки нет, и карточка остаётся как есть;
* **внеплановые проверки** — с датой решения не позже D.

Что остаётся текущим и честно помечается в срезе (``approximations``): значения правил внешней системы,
сведения карточки внутри раздела (цена после доп. соглашений), решения аналитиков, перепроверка правил моделью
(берётся из текущего результата), сравнение с похожими закупками (FIN-001, текущий набор похожих закупок) и
контракты заказчика по поставщикам (BEH-006, ``supplier_counts_current``).

Чистые функции; сборку по датам выполняет :meth:`risk_monitoring.contract_analyzer.ContractAnalyzer.history`.
"""
import copy
import json
from datetime import date
from typing import Any, Dict, List, Optional, Sequence, Tuple

from risk_monitoring import doc_kind

# разделы dataset по группам XML ЕИС, которые их порождают
CONTRACT_KEYS = ("contract_details", "ispolnenie", "supplier", "procedure")
CONTRACT_SUBKEYS = ("mod_reason_code", "penalty_fact")       # contract.* — изменения и пени
PROTOCOL_KEYS = ("protocol",)
EXECUTION_KEYS = ("procedure",)


def _json(v: Any) -> Any:
    """JSON-строка из выборки → объект."""
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError:
            return None
    return v


def _day(v: Any) -> Optional[date]:
    """Дата из ``date`` / ISO-строки (первые 10 знаков)."""
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v or "")[:10])
    except ValueError:
        return None


def xml_date(x: Dict[str, Any]) -> Optional[date]:
    """Дата XML: событие ЕИС, иначе дата выгрузки."""
    ev = _json(x.get("event")) or {}
    return _day(ev.get("event_at")) or _day(x.get("exact_date"))


def xml_dates(xmls: Sequence[Dict[str, Any]], until: Optional[date] = None) -> List[date]:
    """Даты событий закупки по возрастанию, без повторов (не позже ``until``)."""
    out = {d for d in (xml_date(x) for x in xmls) if d and (until is None or d <= until)}
    return sorted(out)


def _group(x: Dict[str, Any]) -> str:
    """Группа XML (``notice`` / ``protocol`` / ``contract`` / ``execution`` / ``other``)."""
    return doc_kind.xml_group(x.get("xml_tag"))


def dataset_on(dataset: Dict[str, Any], all_groups: set, groups_on: set) -> Tuple[Dict[str, Any], List[str]]:
    """Карточка без разделов, которых к дате ещё не было.

    Args:
        dataset: Текущий ``dataset`` карточки.
        all_groups: Группы всех XML закупки.
        groups_on: Группы XML, известных к дате.

    Returns:
        Tuple[Dict[str, Any], List[str]]: Карточка на дату и список убранных разделов.
    """
    ds = copy.deepcopy(dataset or {})
    removed: List[str] = []

    def drop(keys: Sequence[str]) -> None:
        """Убирает разделы карточки."""
        for k in keys:
            if ds.pop(k, None) is not None:
                removed.append(k)

    if "contract" in all_groups and "contract" not in groups_on:
        drop(CONTRACT_KEYS)
        sub = ds.get("contract") if isinstance(ds.get("contract"), dict) else {}
        for k in CONTRACT_SUBKEYS:
            if sub.pop(k, None) is not None:
                removed.append(f"contract.{k}")
    if "protocol" in all_groups and "protocol" not in groups_on:
        drop(PROTOCOL_KEYS)
    if "execution" in all_groups and "execution" not in groups_on:
        drop(EXECUTION_KEYS)
    return ds, removed


def _filled(v: Any) -> bool:
    """В разделе карточки есть хоть одно значение (пустые словари, списки, строки и ``None`` — нет)."""
    if isinstance(v, dict):
        return any(_filled(x) for x in v.values())
    if isinstance(v, (list, tuple)):
        return any(_filled(x) for x in v)
    return v not in (None, "")


# показатели правил портала по стадиям (префикс): процедура закупки известна из извещения, заключение и исполнение —
# только после контракта
RULE_STAGE_PREFIXES = {"pz_": None, "zc_": "contract", "ic_": "contract"}


def values_on(values: Optional[Dict[str, Any]], all_groups: set, groups_on: set) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """Значения правил портала на дату по стадии показателя (``RM_HISTORY_RULES_BY_STAGE``).

    Портал хранит значения только текущими. Показатели процедуры (``pz_*``) учитываются всегда; заключения и
    исполнения (``zc_*``, ``ic_*``) — только если к дате был XML контракта. Нет ни одного XML контракта у закупки
    (мониторинг начат позже) — датировать нечем, значения как есть. Сработавшие показатели, убранные на дату,
    возвращаются списком.

    Args:
        values: ``показатель → значение``.
        all_groups: Группы всех XML закупки.
        groups_on: Группы XML, известных к дате.

    Returns:
        Tuple[Optional[Dict[str, Any]], List[str]]: Значения на дату и убранные сработавшие показатели.
    """
    from configs import settings

    if not values or not getattr(settings, "RM_HISTORY_RULES_BY_STAGE", True):
        return values, []
    out: Dict[str, Any] = {}
    dropped: List[str] = []
    for key, v in values.items():
        need = next((g for p, g in RULE_STAGE_PREFIXES.items() if str(key).startswith(p)), None)
        if need and need in all_groups and need not in groups_on:
            if v not in (0, None, False, "0"):
                dropped.append(key)
            continue
        out[key] = v
    return out, sorted(dropped)


def _superseded_on(f: Dict[str, Any], xml_ids_on: set, xml_ids_all: Optional[set] = None) -> Any:
    """``superseded_by`` файла на дату: замена действует, если XML новой редакции уже был.

    XML новой редакции нет среди XML закупки (не привязан к карточке) — датировать замену нечем, она действует, как
    в текущем результате: иначе заменённая редакция вернулась бы в оценку на всех датах.
    """
    sup = f.get("superseded_by")
    if not sup:
        return sup
    data = _json(sup)
    xml_id = data.get("xml_id") if isinstance(data, dict) else None
    if xml_id is None:
        return sup                      # датировать замену нечем — как сейчас
    try:
        xml_id = int(xml_id)
    except (TypeError, ValueError):
        return sup
    if xml_ids_all is not None and xml_id not in xml_ids_all:
        return sup
    return sup if xml_id in xml_ids_on else None


def _group_missing(section: str, all_groups: set) -> bool:
    """У закупки нет ни одного XML группы, которая порождает раздел карточки (датировать раздел нечем)."""
    need = {"contract_details": "contract", "protocol": "protocol", "procedure": "execution"}[section]
    return need not in all_groups


def inputs_on(item: Dict[str, Any], on: date, checks: Sequence[Dict[str, Any]] = ()) -> Dict[str, Any]:
    """Входные данные закупки на конец дня ``on``.

    Args:
        item: ``card``, ``files``, ``xmls``, ``values`` (как в :meth:`ContractAnalyzer._group`).
        on: Дата состояния.
        checks: Внеплановые проверки (``control_checks.normalize``).

    Returns:
        Dict[str, Any]: ``card`` (с карточкой на дату), ``files``, ``xmls``, ``values``, ``checks``,
        ``approximations`` (что осталось текущим).
    """
    xmls = list(item.get("xmls") or [])
    kept = [x for x in xmls if (xml_date(x) or date.max) <= on]
    kept_ids = {int(x["id"]) for x in kept if x.get("id") is not None}
    all_ids = {int(x["id"]) for x in xmls if x.get("id") is not None}
    all_groups = {_group(x) for x in xmls}
    groups_on = {_group(x) for x in kept}
    files: List[Dict[str, Any]] = []
    undated = 0
    for f in item.get("files") or []:
        src = f.get("xml_source_id")
        if src is None:
            undated += 1
        elif int(src) not in kept_ids:
            continue
        g = dict(f)
        g["superseded_by"] = _superseded_on(f, kept_ids, all_ids)
        files.append(g)
    card = dict(item.get("card") or {})
    ds = _json(card.get("dataset")) or {}
    ds_on, removed = dataset_on(ds, all_groups, groups_on)
    values, rules_dropped = values_on(item.get("values"), all_groups, groups_on)
    card["dataset"] = ds_on
    approx = ["rule_values_current", "analyst_decisions_current", "rule_checks_from_current", "benchmark_current"]
    if undated:
        approx.append(f"undated_files:{undated}")
    # разделы, которые датировать нечем (нет XML их группы), но в карточке они заполнены — сведения текущие;
    # пустые разделы (закупка ещё на стадии извещения) пометки не дают
    if any(_filled(ds_on.get(k)) and _group_missing(k, all_groups) for k in ("contract_details", "protocol", "procedure")):
        approx.append("dataset_current")
    if rules_dropped:
        removed = removed + [f"rules:{k}" for k in rules_dropped]
    return {"card": card, "files": files, "xmls": kept, "values": values,
            # надбавка за предписание — с даты предписания, если она позже решения (24.12.2026: акт 09.11,
            # actPrescription 14.12 — до 14.12 предписания ещё не было)
            "checks": [dict(c, prescription=False) if c.get("prescription") and c.get("prescription_date")
                       and (_day(c.get("prescription_date")) or date.min) > on else c
                       for c in checks if (_day(c.get("date")) or date.max) <= on],
            "removed": removed, "approximations": approx}
