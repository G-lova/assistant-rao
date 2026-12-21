"""Отбор карточек и организаций для разового пересчёта после исправлений (21.12.2026, реестр замечаний Марии).

После исправлений расчёта (CTR-017 по дате подписания документа о приёмке, ``first_published``,
``customer_mismatch``, «чужие» закупки в профиле организации) старые результаты карточек остаются прежними, пока
по карточке нет новых событий. Модуль отбирает во внешней БД то, что нужно пересчитать, и ставит пересчёт в очередь
теми же задачами, что и API (``rm_analyze_contracts_task``, ``rm_analyze_orgs_task``) — порциями.

Охваты (``scopes``):

* ``ctr017`` — карточки с риском CTR-017 в сохранённом результате (``contracts_with_rule_ids.sql``);
* ``customer_mismatch`` — карточки, привязанные к организации с другим ИНН заказчика, и их организации
  (``contracts_customer_mismatch_ids.sql``);
* ``all`` — все карточки с баллом (``contracts_scored_ids.sql``, как ``scripts/recompute_contracts``).

Запросы только читают внешнюю БД; запись — в задачах пересчёта.
"""
from typing import Any, Dict, Iterable, List, Sequence

SCOPES = ("ctr017", "customer_mismatch", "all")


def chunks(ids: Sequence[int], size: int) -> List[List[int]]:
    """Делит список id на порции не длиннее ``size``.

    Args:
        ids: Id по порядку.
        size: Длина порции (не меньше 1).

    Returns:
        List[List[int]]: Порции.
    """
    size = max(1, int(size))
    return [list(ids[i:i + size]) for i in range(0, len(ids), size)]


def unique_ints(values: Iterable[Any]) -> List[int]:
    """Целые id без повторов и пустых значений, в порядке первого появления (``NaN`` из pandas отбрасывается)."""
    out: Dict[int, None] = {}
    for v in values:
        try:
            if v is None or v != v:  # NaN != NaN
                continue
            out[int(v)] = None
        except (TypeError, ValueError):
            continue
    return list(out)


async def select(fetcher: Any, scopes: Sequence[str]) -> Dict[str, Any]:
    """Отбирает id карточек и организаций по охватам.

    Args:
        fetcher: ``DataFetcher`` внешней БД.
        scopes: Охваты из :data:`SCOPES`.

    Returns:
        Dict[str, Any]: ``contracts`` (id карточек без повторов), ``organisations`` (id организаций — только для
        ``customer_mismatch``), ``by_scope`` (число карточек по каждому охвату).

    Raises:
        ValueError: Неизвестный охват.
    """
    from risk_monitoring import rm_sql

    bad = [s for s in scopes if s not in SCOPES]
    if bad:
        raise ValueError(f"неизвестные охваты: {bad}")
    contracts: List[int] = []
    orgs: List[int] = []
    by_scope: Dict[str, int] = {}
    for scope in dict.fromkeys(scopes):
        if scope == "ctr017":
            rows = await rm_sql.fetch_rows(fetcher, "contracts_with_rule_ids.sql", head=["CTR-017"])
        elif scope == "customer_mismatch":
            rows = await rm_sql.fetch_rows(fetcher, "contracts_customer_mismatch_ids.sql")
            orgs.extend(r.get("organisation_id") for r in rows)
        else:
            rows = await rm_sql.fetch_rows(fetcher, "contracts_scored_ids.sql")
        ids = unique_ints(r.get("id") for r in rows)
        by_scope[scope] = len(ids)
        contracts.extend(ids)
    return {"contracts": unique_ints(contracts), "organisations": unique_ints(orgs), "by_scope": by_scope}
