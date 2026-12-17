"""Арбитражные дела в профиле организации (модуль КАД портала, 17.12.2026).

Данные обезличены: ИНН, номера дел и суммы условные; физлица (ИНН из 12 цифр) в блок не попадают.
"""
import json
import unittest
from datetime import date
from types import SimpleNamespace

from risk_monitoring import arbitraj as ar

SUP, CUST, OTHER, PERSON = "7700000001", "7700000002", "7700000003", "770000000099"
CFG = SimpleNamespace(ARBITRAJ_YEARS=3, ARBITRAJ_SIGNAL_MIN=2, ARBITRAJ_ITEMS_MAX=20, ARBITRAJ_SUBJECT_MAX=300)
TODAY = date(2026, 12, 17)


def case_row(cid, number, registered, plaintiff, defendant, subject=None, amount=None, extra=()):
    """Строка arbitraj_cases.sql: стороны — в search_data, как у портала."""
    parties = [{"inn": plaintiff, "name": f"ОРГ {plaintiff}", "role": "plaintiff"},
               {"inn": defendant, "name": f"ОРГ {defendant}", "role": "defendant"}, *extra]
    return {"case_id": cid, "number": number, "status_text": "Рассмотрение дела завершено", "is_active": None,
            "registered_at": registered, "claim_amount": amount, "next_hearing_at": None, "dispute_subject": subject,
            "checked_at": "2026-11-05 12:00:00", "category": "экономические споры",
            "search_data": json.dumps({"parties": parties})}


ROWS = [
    # заказчик судится с поставщиком по контракту; иск удовлетворён — поставщик проиграл
    case_row("c1", "А00-1/2026", "2026-03-01", CUST, SUP, "о взыскании неустойки по контракту № 15/26-ОК от 10.01.2026",
             "120000.00", extra=[{"inn": PERSON, "name": "Иванов И. И.", "role": "other"}]),
    case_row("c2", "А00-2/2025", "2025-05-01", CUST, SUP, "о взыскании штрафа", "30000.00"),
    # поставщик — истец к другой организации
    case_row("c3", "А00-3/2025", "2025-02-01", SUP, OTHER, "о взыскании задолженности", "0"),
    # старое дело — вне окна 3 лет
    case_row("c4", "А00-4/2020", "2020-01-01", CUST, SUP),
]
ACTS = [{"case_id": "c1", "document_date": "2026-05-01", "decision": "Иск удовлетворить частично", "instance_level": 1},
        {"case_id": "c2", "document_date": "2025-07-01", "decision": "Иск удовлетворить полностью", "instance_level": 1},
        {"case_id": "c3", "document_date": "2025-04-01", "decision": "В иске отказать полностью", "instance_level": 1}]
CONTRACTS = [{"id": 501, "number": "0300000000026000001", "contract_number": "15/26-ОК", "customer_inn": CUST,
              "supplier_inn": SUP}]


class ParseTest(unittest.TestCase):
    def test_outcome(self):
        self.assertTrue(ar.outcome("Иск удовлетворить частично")["claim_granted"])
        self.assertFalse(ar.outcome("В иске отказать полностью")["claim_granted"])
        self.assertTrue(ar.outcome("Привлечь к административной ответственности")["claim_granted"])
        self.assertIsNone(ar.outcome("Прекратить производство по делу")["claim_granted"])
        self.assertIsNone(ar.outcome(None))

    def test_contract_refs(self):
        self.assertEqual(ar.contract_refs("о признании недействительным отказа от исполнения контракта № 001/24-Э "
                                          "от 30.01.2024 на оказание охранных услуг"),
                         [{"number": "001/24-Э", "date": "2024-01-30"}])
        self.assertEqual(ar.contract_refs("о взыскании 712725 руб."), [])

    def test_normalize_drops_persons_and_dedupes(self):
        rows = ROWS + [ROWS[0]]                                   # дело нашлось второй проверкой
        cases = ar.normalize(rows, ACTS)
        self.assertEqual(len(cases), 4)
        c1 = next(c for c in cases if c["case_id"] == "c1")
        self.assertNotIn(PERSON, json.dumps(c1, ensure_ascii=False))
        self.assertNotIn("Иванов", json.dumps(c1, ensure_ascii=False))
        self.assertEqual(c1["outcome"]["text"], "Иск удовлетворить частично")
        self.assertIsNone(next(c for c in cases if c["case_id"] == "c3")["claim_amount"])   # 0 — нет данных


class SectionTest(unittest.TestCase):
    def setUp(self):
        self.idx = ar.by_inn(ar.normalize(ROWS, ACTS))
        self.check = {"status": "complete", "finished_at": "2026-11-05 12:10:00"}

    def test_supplier(self):
        sec = ar.section(SUP, "supplier", self.idx[SUP], self.check, CONTRACTS, CFG, today=TODAY)
        s = sec["summary"]
        self.assertEqual((s["total"], s["as_defendant"], s["as_plaintiff"]), (3, 2, 1))   # c4 вне окна
        self.assertEqual((s["defendant_vs_partners"], s["lost"], s["claims_as_defendant"]), (2, 3, 150000.0))
        self.assertEqual(sec["coverage"], "full")
        self.assertFalse(sec["in_score"])
        # дело по контракту системы привязано по контрагенту и номеру контракта
        self.assertEqual(sec["items"][0]["contract"]["contract_id"], 501)
        self.assertEqual(sec["items"][0]["kad_url"], "https://kad.arbitr.ru/Card/c1")
        self.assertEqual([x["rule_id"] for x in sec["signals"]], ["BEH-002"])
        self.assertEqual(sec["signals"][0]["level"], 0.6)                                   # оба иска проиграны

    def test_customer_partial(self):
        """Заказчик сам не проверялся — дела из проверки поставщика, список неполный; признака нет (он истец)."""
        sec = ar.section(CUST, "customer", self.idx[CUST], None, CONTRACTS, CFG, today=TODAY)
        self.assertEqual(sec["coverage"], "partial")
        self.assertEqual(sec["summary"]["as_plaintiff"], 2)
        self.assertEqual(sec["signals"], [])

    def test_no_check_no_cases(self):
        self.assertIsNone(ar.section("7799999999", "supplier", [], None, [], CFG, today=TODAY))

    def test_checked_without_cases(self):
        sec = ar.section("7799999999", "supplier", [], self.check, [], CFG, today=TODAY)
        self.assertEqual(sec["summary"]["total"], 0)
        self.assertEqual(sec["items"], [])


if __name__ == "__main__":
    unittest.main()
