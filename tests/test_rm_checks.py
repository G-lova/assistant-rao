"""Внеплановые проверки контрольных органов (``risk_monitoring.control_checks``)."""
import unittest
from pathlib import Path

from configs import settings
from risk_monitoring import control_checks as cc
from risk_monitoring import xml_events as xe

DATA = Path(__file__).parent / "data" / "rm"


def _facts(name):
    """Сведения XML из ``tests/data/rm``."""
    tag, _, body = xe.parse_xml((DATA / name).read_bytes())
    return xe.extract_facts(tag, body)


class CheckFactsTest(unittest.TestCase):
    """Разбор результата проверки ФАС России от 27.10.2026 (реальный XML без подписей)."""

    def test_facts(self):
        """Номер, нарушения, предписание, субъект — специализированная организация, все закупки и заказчики."""
        f = _facts("checkResult_unplanned.xml")
        self.assertEqual((f["check_number"], f["check_result"], f["check_prescription"]),
                         ("202600100161017921", "violations", True))
        self.assertEqual(f["check_subjects"][0]["role"], "specialized")
        self.assertEqual(len(f["check_purchases"]), 50)
        self.assertIn("0711200012826000689", f["check_purchases"])
        self.assertGreater(len(f["check_customer_inns"]), 30)

    def test_joint_purchase_codes(self):
        """Совместная закупка: несколько ``purchaseCode`` (список) — ИНН всех заказчиков, а не только первого."""
        xml = (b'<ns3:export xmlns:ns3="http://zakupki.gov.ru/oos/export/1"><ns3:checkResult>'
               b'<commonInfo><regNumber>202600100161099999</regNumber><versionNumber>1</versionNumber></commonInfo>'
               b'<base><unplannedCheck><regNumber>202600100161088888</regNumber>'
               b'<orders><purchase><purchaseNumber>0111200000126000001</purchaseNumber><purchaseCodes>'
               b'<purchaseCode>262111111111177100100100010010000244</purchaseCode>'
               b'<purchaseCode>262222222222277100100100010010000244</purchaseCode>'
               b'</purchaseCodes></purchase></orders>'
               b'<checkResult>VIOLATIONS</checkResult></unplannedCheck></base></ns3:checkResult></ns3:export>')
        tag, _, body = xe.parse_xml(xml)
        f = xe.extract_facts(tag, body)
        self.assertEqual(set(f["check_customer_inns"]), {"1111111111", "2222222222"})

    def test_cyrillic_number_and_act_date(self):
        """Номер с кириллической «А» распознаётся; дата берётся из акта при отсутствии решения."""
        f = _facts("checkResult_act_cyr_number.xml")
        self.assertEqual(f["check_number"], "2026452А3086001084")
        self.assertEqual(f["check_result"], "no_violations")
        self.assertEqual(f["check_decision_date"], "2026-10-30")


class ReparseTest(unittest.TestCase):
    """Пересборка ветки ``facts`` в сохранённом ``ai_analysis`` (``risk_monitoring.reparse_checks``)."""

    XML = (b'<ns3:export xmlns:ns3="http://zakupki.gov.ru/oos/export/1"><ns3:checkResult>'
           b'<commonInfo><regNumber>202600100161099999</regNumber><versionNumber>1</versionNumber></commonInfo>'
           b'<base><unplannedCheck><regNumber>202600100161088888</regNumber>'
           b'<orders><purchase><purchaseNumber>0111200000126000001</purchaseNumber><purchaseCodes>'
           b'<purchaseCode>262111111111177100100100010010000244</purchaseCode>'
           b'<purchaseCode>262222222222277100100100010010000244</purchaseCode>'
           b'</purchaseCodes></purchase></orders>'
           b'<checkResult>VIOLATIONS</checkResult></unplannedCheck></base></ns3:checkResult></ns3:export>')

    def test_rebuilt_replaces_facts_and_keeps_rest(self):
        """Меняется только ``facts``; остальные ветки сохранены; повторный вызов возвращает ``None``."""
        from risk_monitoring import reparse_checks as rp

        tag, _, body = xe.parse_xml(self.XML)
        current = {"pipeline": {"status": "done"}, "facts": {"check_number": "202600100161088888",
                                                             "check_customer_inns": ["1111111111"]}}
        new = rp.rebuilt_ai_analysis(current, tag, body)
        self.assertIsNotNone(new)
        self.assertEqual(new["pipeline"], {"status": "done"})  # не тронуто
        self.assertEqual(set(new["facts"]["check_customer_inns"]), {"1111111111", "2222222222"})
        self.assertIsNone(rp.rebuilt_ai_analysis(new, tag, body))  # идемпотентность

    def test_rebuilt_accepts_json_string(self):
        """``ai_analysis`` строкой JSON тоже принимается."""
        import json

        from risk_monitoring import reparse_checks as rp

        tag, _, body = xe.parse_xml(self.XML)
        new = rp.rebuilt_ai_analysis(json.dumps({"facts": {}}), tag, body)
        self.assertEqual(len(new["facts"]["check_customer_inns"]), 2)


class CheckDedupTest(unittest.TestCase):
    """Детерминированный выбор актуальной редакции при повторе номера проверки."""

    def test_latest_version_wins(self):
        """При двух строках с одним номером побеждает большая редакция независимо от порядка строк."""
        v1 = {"id": 1, "check_number": "N1", "check_version": 1, "check_result": "no_violations",
              "check_purchases": '["P1"]', "check_customer_inns": '["111"]'}
        v2 = {"id": 2, "check_number": "N1", "check_version": 2, "check_result": "violations",
              "check_purchases": '["P1", "P2"]', "check_customer_inns": '["111"]'}
        for rows in ([v1, v2], [v2, v1]):
            out = cc.normalize(rows)
            self.assertEqual(len(out), 1)
            self.assertEqual((out[0]["result"], out[0]["xml_id"]), ("violations", 2))


class CheckRisksTest(unittest.TestCase):
    """Риски закупки и заказчика."""

    def setUp(self):
        """Проверка из реального XML и проверка самого заказчика."""
        self.real = cc.normalize([{"id": 9, **_facts("checkResult_unplanned.xml")}])
        self.own = cc.normalize([{"id": 10, "check_number": "202600100161000001", "check_result": "violations",
                                  "check_prescription": "false", "check_subjects": '[{"role": "customer", "inn": "111"}]',
                                  "check_purchases": '["P1", "P2"]', "check_customer_inns": '["111"]'}])

    def test_other_subject_weak(self):
        """Проверяли организацию, проводившую закупку, — слабый риск, закупка одна из 50."""
        r = cc.check_risks(self.real, "0711200012826000689", "1655018240", settings)
        self.assertEqual(r[0]["rule_id"], "PROC-008")
        self.assertEqual(r[0]["level"], round(settings.CHECK_RISK_LEVELS["other"] + settings.CHECK_PRESCRIPTION_BONUS, 2))
        self.assertIn("одна из 50", r[0]["description"])
        self.assertEqual(cc.check_risks(self.real, "0000000000000000000", "1", settings), [])

    def test_own_subject_strong(self):
        """Проверяли самого заказчика — сильный риск; у заказчика — BEH-001."""
        r = cc.check_risks(self.own, "P1", "111", settings)
        self.assertEqual(r[0]["level"], settings.CHECK_RISK_LEVELS["customer"])
        m = cc.customer_metrics(self.own + self.real, "111", ["P1"])
        self.assertEqual((m["as_subject"], m["as_subject_violations"], m["via_purchases"]), (1, 1, 0))
        self.assertEqual([x["rule_id"] for x in cc.customer_risks(m, settings)], ["BEH-001"])

    def test_customer_via_purchases_no_risk(self):
        """Проверка организации, проводившей закупки заказчика, — метрика без риска."""
        m = cc.customer_metrics(self.real, "1655018240", ["0711200012826000689"])
        self.assertEqual((m["as_subject"], m["via_purchases"], m["purchases_checked"]), (0, 1, 1))
        self.assertEqual(cc.customer_risks(m, settings), [])
        self.assertIsNone(cc.customer_metrics(self.real, "0000000000", []))

    def test_in_contract_analysis(self):
        """Закупка из списка проверки получает PROC-008 и блок control_checks."""
        from tests.test_rm_package import CARD
        from risk_monitoring import contract_package as cp

        chk = cc.normalize([{"id": 11, "check_number": "202600100161000002", "check_result": "violations",
                             "check_purchases": ["0354100008624000011"], "check_subjects": []}])
        b = cp.build_contract_analysis(card=CARD, files=[], xmls=[], values=None, black=[], statuses={}, checks=chk)
        self.assertIn("PROC-008", [r["rule_id"] for r in b["risks"]])
        self.assertEqual(b["control_checks"][0]["number"], "202600100161000002")


if __name__ == "__main__":
    unittest.main()


def _xml(tag, result_num, check_num=None, ver=1, purchases=("0111200000126000001",), result="VIOLATIONS"):
    """XML результата / отмены проверки (схема 16.3, сокращённо)."""
    orders = "".join(f"<purchase><purchaseNumber>{p}</purchaseNumber></purchase>" for p in purchases)
    base = (f"<base><unplannedCheck><regNumber>{check_num}</regNumber><orders>{orders}</orders>"
            f"<checkResult>{result}</checkResult></unplannedCheck></base>") if check_num else ""
    return (f'<ns3:export xmlns:ns3="http://zakupki.gov.ru/oos/export/1"><ns3:{tag}>'
            f"<commonInfo><regNumber>{result_num}</regNumber><versionNumber>{ver}</versionNumber></commonInfo>"
            f"{base}</ns3:{tag}></ns3:export>").encode()


def _row(xml_id, xml):
    """Строка как из checks_recent.sql: id + facts."""
    tag, _, body = xe.parse_xml(xml)
    return {"id": xml_id, **xe.extract_facts(tag, body)}


class ResultsAndCancelsTest(unittest.TestCase):
    """Ключ по номеру результата и отмены результата / проверки (23.12.2026, ТЗ «ЦРК и проверки ЕИС»)."""

    CHECK = "202600100161017928"
    R1, R2 = "202600100161018156", "202600100161018157"

    def test_result_number_and_cancel_facts(self):
        f = _row(1, _xml("checkResult", self.R1, self.CHECK))
        self.assertEqual((f["check_number"], f["check_result_number"]), (self.CHECK, self.R1))
        c = _row(2, _xml("checkResultCancel", self.R1))
        self.assertEqual((c["check_cancel"], c["check_result_number"]), ("result", self.R1))
        u = _row(3, _xml("unplannedCheckCancel", self.CHECK))
        self.assertEqual((u["check_cancel"], u["check_number"]), ("check", self.CHECK))

    def test_two_results_of_one_check_kept(self):
        rows = [_row(1, _xml("checkResult", self.R1, self.CHECK)), _row(2, _xml("checkResult", self.R2, self.CHECK))]
        self.assertEqual({c["number"] for c in cc.normalize(rows)}, {self.R1, self.R2})

    def test_result_cancel_removes_only_that_result_in_any_order(self):
        res = [_row(1, _xml("checkResult", self.R1, self.CHECK)), _row(2, _xml("checkResult", self.R2, self.CHECK))]
        cancel = _row(3, _xml("checkResultCancel", self.R1))
        for rows in (res + [cancel], [cancel] + res):
            self.assertEqual([c["number"] for c in cc.normalize(rows)], [self.R2])

    def test_check_cancel_removes_all_results(self):
        rows = [_row(1, _xml("checkResult", self.R1, self.CHECK)), _row(2, _xml("checkResult", self.R2, self.CHECK)),
                _row(3, _xml("unplannedCheckCancel", self.CHECK))]
        self.assertEqual(cc.normalize(rows), [])

    def test_new_version_replaces_list_and_conflict(self):
        v1 = _row(1, _xml("checkResult", self.R1, self.CHECK, 1, ("0111200000126000001", "0111200000126000002")))
        v2 = _row(2, _xml("checkResult", self.R1, self.CHECK, 2, ("0111200000126000002",)))
        got = cc.normalize([v2, v1])
        self.assertEqual(got[0]["purchases"], {"0111200000126000002"})  # 2 → 1 закупка, поздняя редакция старше
        other = _row(3, _xml("checkResult", self.R1, self.CHECK, 2, ("0111200000126000003",)))
        self.assertEqual(cc.normalize([v1, v2, other]), [])  # два разных XML версии 2 — не учитываем
        v3 = _row(4, _xml("checkResult", self.R1, self.CHECK, 3, ("0111200000126000003",)))
        self.assertEqual(len(cc.normalize([v1, v2, other, v3])), 1)  # более высокая редакция разрешает
        self.assertEqual(len(cc.normalize([v1, dict(v1, id=9)])), 1)  # тот же XML из другого архива

    def test_old_facts_without_result_number(self):
        """Факты до 23.12.2026 (без номера результата): ключ — номер проверки, как раньше."""
        old = {"id": 1, "check_number": self.CHECK, "check_result": "violations", "check_purchases": ["1"]}
        self.assertEqual(cc.normalize([old])[0]["number"], self.CHECK)


class AffectedPurchasesTest(unittest.TestCase):
    """Закупки к пересчёту по документам проверок дня: выбывшие из редакции и снятые отменой (23.12.2026)."""

    def test_dropped_and_cancelled(self):
        R, C = "202600100161018156", "202600100161017928"
        v1 = _row(1, _xml("checkResult", R, C, 1, ("0111200000126000001", "0111200000126000002")))
        v2 = _row(2, _xml("checkResult", R, C, 2, ("0111200000126000002",)))
        self.assertEqual(cc.affected_purchases([v2], [v1, v2]), ["0111200000126000001", "0111200000126000002"])
        cancel = _row(3, _xml("checkResultCancel", R))
        self.assertEqual(cc.affected_purchases([cancel], [v1]), ["0111200000126000001", "0111200000126000002"])
        whole = _row(4, _xml("unplannedCheckCancel", C))
        self.assertEqual(cc.affected_purchases([whole], [v2]), ["0111200000126000002"])
        self.assertTrue(cc.is_check_row(cancel) and cc.is_check_row(whole) and not cc.is_check_row({"x": 1}))


class ReconciliationExamplesTest(unittest.TestCase):
    """Примеры сверки РАО от 24.12.2026 (сокращённые XML по описанию оригиналов на stage)."""

    @staticmethod
    def _f(inner, tag="checkResult", common="<commonInfo><regNumber>{}</regNumber><versionNumber>1</versionNumber></commonInfo>", num=""):
        xml = (f'<ns3:export xmlns:ns3="http://zakupki.gov.ru/oos/export/1"><ns3:{tag}>'
               f'{common.format(num) if common else ""}{inner}</ns3:{tag}></ns3:export>').encode()
        tag, _, body = xe.parse_xml(xml)
        return xe.extract_facts(tag, body)

    def test_183433_letters_in_numbers(self):
        f = self._f("<base><unplannedCheck><regNumber>2026113ИЧ6Ц9000007</regNumber><orders><purchase>"
                    "<purchaseNumber>0124600008526000006</purchaseNumber></purchase></orders>"
                    "<checkResult>VIOLATIONS</checkResult></unplannedCheck></base>", num="2026113ИЧ6Ц9000008")
        self.assertEqual((f["check_number"], f["check_result_number"]), ("2026113ИЧ6Ц9000007", "2026113ИЧ6Ц9000008"))

    def test_179680_act_prescription(self):
        f = self._f("<base><unplannedCheck><regNumber>202600100000000001</regNumber>"
                    "<checkResult>VIOLATIONS</checkResult><act><actDate>2026-11-09</actDate>"
                    "<actPrescription><prescriptionNumber>1</prescriptionNumber><prescriptionDate>2026-12-14"
                    "</prescriptionDate></actPrescription></act></unplannedCheck></base>", num="202600100000000002")
        self.assertTrue(f["check_prescription"])
        self.assertEqual((f["check_prescription_date"], f["check_decision_date"]), ("2026-12-14", "2026-11-09"))

    def test_179527_unplanned_by_complaint(self):
        f = self._f("<base><unplannedCheckComplaint><regNumber>202600146382003707</regNumber>"
                    "<unplannedCheckRegNumber>202600146382003751</unplannedCheckRegNumber>"
                    "<checkResult>VIOLATIONS</checkResult><prescription><prescriptionDate>2026-12-09</prescriptionDate>"
                    "</prescription></unplannedCheckComplaint></base>"
                    "<checkedObject><purchase><purchaseNumber>0111200000126000009</purchaseNumber></purchase></checkedObject>",
                    num="202600146382003877")
        self.assertEqual((f["check_type"], f["check_number"], f["check_result_number"], f["check_complaint_number"]),
                         ("unplanned_complaint", "202600146382003751", "202600146382003877", "202600146382003707"))
        self.assertTrue(f["check_prescription"])
        self.assertEqual(f["check_purchases"], ["0111200000126000009"])

    def test_179355_planned_not_scored(self):
        f = self._f("<base><plannedCheck><checkNumber>2026343ИJ9Н70000010006</checkNumber>"
                    "<checkResult>VIOLATIONS</checkResult><purchaseNumber>0141300034424000038</purchaseNumber>"
                    "</plannedCheck></base>", num="2026343ИJ9Н7000007")
        self.assertEqual((f["check_type"], f["check_number"], f["check_result_number"]),
                         ("planned", "2026343ИJ9Н70000010006", "2026343ИJ9Н7000007"))
        self.assertEqual(cc.normalize([{"id": 1, **f}]), [])

    def test_180000_cancel_number_in_root(self):
        f = self._f("<regNumber>2026943D0688000030</regNumber>", tag="unplannedCheckCancel", common="")
        self.assertEqual((f["check_cancel"], f["check_number"]), ("check", "2026943D0688000030"))


class PrescriptionDateAsOfTest(unittest.TestCase):
    """Надбавка за предписание в истории — с даты предписания (24.12.2026, пример 179680)."""

    def test_bonus_from_prescription_date(self):
        from datetime import date

        from risk_monitoring import as_of

        c = {"number": "1", "date": "2026-11-09", "prescription": True, "prescription_date": "2026-12-14",
             "purchases": {"1"}, "result": "violations", "subjects": [], "customer_inns": set()}
        item = {"card": {}, "files": [], "xmls": []}
        before = as_of.inputs_on(item, date(2026, 12, 1), [c])["checks"]
        after = as_of.inputs_on(item, date(2026, 12, 15), [c])["checks"]
        self.assertEqual((before[0]["prescription"], after[0]["prescription"]), (False, True))
