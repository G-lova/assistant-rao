"""Разовый пересчёт после исправлений 21.12.2026: отбор карточек и организаций (risk_monitoring.recalc_scope)."""
import asyncio

import pandas as pd
import pytest

from risk_monitoring import recalc_scope


class FakeFetcher:
    """Отдаёт строки по имени файла запроса (узнаётся по характерному фрагменту текста)."""

    def __init__(self):
        self.calls = []

    async def fetch_async_expertise_data(self, sql, bindings=None):
        self.calls.append((sql, list(bindings or [])))
        if "JSON_QUOTE(?)" in sql:  # contracts_with_rule_ids.sql
            return pd.DataFrame({"id": [5, 3, 5]})
        if "organisation_id" in sql:  # contracts_customer_mismatch_ids.sql
            return pd.DataFrame({"id": [3, 7], "organisation_id": [11, float("nan")]})
        return pd.DataFrame({"id": [1, 2, 3]})  # contracts_scored_ids.sql


def test_select_merges_scopes_without_duplicates():
    f = FakeFetcher()
    sel = asyncio.run(recalc_scope.select(f, ["ctr017", "customer_mismatch"]))
    assert sel["contracts"] == [5, 3, 7]
    assert sel["organisations"] == [11]          # NaN отброшен
    assert sel["by_scope"] == {"ctr017": 2, "customer_mismatch": 2}
    assert f.calls[0][1] == ["CTR-017"]          # rule_id — биндингом


def test_select_all_and_unknown_scope():
    assert asyncio.run(recalc_scope.select(FakeFetcher(), ["all"]))["contracts"] == [1, 2, 3]
    with pytest.raises(ValueError):
        asyncio.run(recalc_scope.select(FakeFetcher(), ["nope"]))


def test_chunks():
    assert recalc_scope.chunks([1, 2, 3, 4, 5], 2) == [[1, 2], [3, 4], [5]]
    assert recalc_scope.chunks([], 10) == []
    assert recalc_scope.chunks([1], 0) == [[1]]


def test_request_validation():
    pytest.importorskip("fastapi")
    from risk_monitoring.router import RecalcRequest

    assert RecalcRequest().scopes == ["ctr017", "customer_mismatch"]
    assert RecalcRequest(scopes=["all", "all"]).scopes == ["all"]
    with pytest.raises(Exception):
        RecalcRequest(scopes=["bad"])
    with pytest.raises(Exception):
        RecalcRequest(scopes=[])
