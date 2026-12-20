"""PROC-013: закупка 223-ФЗ по положению о закупке, не обновлённому после Закона № 398-ФЗ (17.12.2026).

Реквизиты положений условные.
"""
import unittest
from types import SimpleNamespace

from risk_monitoring import contract_package as cp
from risk_monitoring import risk_catalog

S = SimpleNamespace(CLAUSE_398_ENABLED=True, CLAUSE_398_FROM="2027-03-01", CLAUSE_398_LAW_DATE="2026-12-16")
OLD = {"registration_number": "1000000001", "version": 3, "clause_type": "customer",
       "approve_date": "2025-04-10", "use_for_base_date": "2025-04-15", "url_eis": None}


def passport(fz=223, published="2027-03-05"):
    """Паспорт с законом и датой извещения."""
    return {"fz": fz, "dates": {"published": published}}


class ClauseRiskTest(unittest.TestCase):
    def test_old_clause_after_deadline(self):
        risks = cp.clause_risks(OLD, passport(), S)
        self.assertEqual([r["rule_id"] for r in risks], ["PROC-013"])
        self.assertEqual(risks[0]["evidence"][0]["src"], "clause:1000000001:3")

    def test_no_risk(self):
        # до 01.03.2027, 44-ФЗ, новая редакция, положение не найдено, выключено
        self.assertEqual(cp.clause_risks(OLD, passport(published="2027-02-27"), S), [])
        self.assertEqual(cp.clause_risks(OLD, passport(fz=44), S), [])
        self.assertEqual(cp.clause_risks({**OLD, "approve_date": "2027-01-20"}, passport(), S), [])
        self.assertEqual(cp.clause_risks(None, passport(), S), [])
        self.assertEqual(cp.clause_risks(OLD, passport(), SimpleNamespace(**{**vars(S), "CLAUSE_398_ENABLED": False})), [])

    def test_catalog(self):
        r = risk_catalog.RISKS["PROC-013"]
        self.assertTrue(r["applicable_223"])
        self.assertEqual(r["kind"], "risk")


if __name__ == "__main__":
    unittest.main()
