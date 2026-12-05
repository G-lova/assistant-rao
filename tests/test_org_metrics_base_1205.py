"""Знаменатели долей в метриках организации (05.12.2026).

Блок «Метрики» показывал «С демпингом 23 · 31 %» рядом с «Закупок 171»: доля читалась от 171, а считалась от 74
закупок с известным снижением. Изменения и расторжения считались от всех закупок, хотя изменить или расторгнуть
можно только заключённый контракт.

Проверяется:
1. у долей есть знаменатели: ``single_application_base``, ``discount_base``, ``contracts_base``;
2. ``modified_share``, ``terminated_share``, ``penalties_share`` — от заключённых контрактов;
3. факты резюме называют знаменатели.
"""
import unittest

from risk_monitoring import org_profile as op


def _c(i, **kw):
    """Закупка организации (строка customer_contracts.sql)."""
    return {"id": i, "method": "EA", **kw}


CONTRACTS = [
    _c(1, contract_number="1", win_discount_pct=30, app_count=2, mod_reason_code="1", penalty_fact=1),
    _c(2, contract_number="2", win_discount_pct=10, app_count=1, term_code="2"),
    _c(3, contract_number="3", app_count=3),
    _c(4),                                   # не заключён: ни контракта, ни снижения
]


class BasesTest(unittest.TestCase):
    """Знаменатели и базы долей."""

    def setUp(self):
        self.m = op.common_metrics(CONTRACTS, 25)

    def test_bases(self):
        m = self.m
        self.assertEqual((m["discount_base"], m["demping"], m["demping_share"]), (2, 1, 0.5))
        self.assertEqual(m["contracts_base"], m["with_contract"])
        self.assertEqual(m["contracts_base"], 3)

    def test_shares_of_signed(self):
        """1 изменён и 1 расторгнут из 3 заключённых (было из 4 закупок)."""
        m = self.m
        self.assertEqual((m["modified_share"], m["terminated_share"], m["penalties_share"]), (0.333, 0.333, 0.333))

    def test_facts_name_bases(self):
        from configs import settings

        m = {**self.m, "contracts": 4}
        text = " ".join(op.resume_facts("customer", {"metrics": m, "top_suppliers": [], "risks": [], "score": 10.0, "zone": "green"}, settings))
        self.assertIn("из 2 закупок, где снижение известно", text)
        self.assertIn("Из 3 заключённых контрактов изменено 1 (33 %)", text)

if __name__ == "__main__":
    unittest.main()
