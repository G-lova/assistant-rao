"""Нормы с датой начала и окончания действия (10.12.2026: изменения 44-ФЗ и 223-ФЗ из новостей ЕИС)."""
import unittest
from unittest import mock

from risk_monitoring import norms
from risk_monitoring import rule_exclusions as rx


class DatedNormsTest(unittest.TestCase):
    """Выжимка норм для анализа документов."""

    def test_contract(self):
        """ч. 65.1 ст. 112 — до конца 2027; срок +10 % к объёму — с 01.04.2027; версия меняется на границе."""
        d26 = norms.digest("docProjContractFiles", 44, "2026-12-10")
        self.assertIn("ч. 65.1 ст. 112", d26)
        self.assertNotIn("в пределах 10 %", d26)
        d27 = norms.digest("docDopConsentContractFiles", 44, "2027-04-01")
        self.assertIn("в пределах 10 %", d27)
        self.assertIn("357-ФЗ", d27)
        self.assertNotIn("ч. 65.1 ст. 112", norms.digest("docProjContractFiles", 44, "2028-01-01"))
        self.assertNotEqual(norms.version("docProjContractFiles", 44, "2027-03-31"),
                            norms.version("docProjContractFiles", 44, "2027-04-01"))

    def test_notice_and_223(self):
        """Извещение получает строки своих блоков (нацрежим из требований к заявке); 223-ФЗ — с 01.01.2027."""
        self.assertIn("ПП РФ № 1608", norms.digest("docIzvejenieFiles", 44, "2026-12-10"))
        self.assertNotIn("ПП РФ № 1608", norms.digest("docIzvejenieFiles", 44, "2027-05-01"))
        self.assertNotIn("СМП", norms.digest(None, 223, "2026-12-31").split("положение о закупке")[-1])
        self.assertIn("не менее 7 дней", norms.digest(None, 223, "2027-01-01"))


class DatedExclusionsTest(unittest.TestCase):
    """Исключения правил с датами действия."""

    def test_active(self):
        cfg = rx.load_config()
        if True:
            ids26 = [e["id"] for e in rx.exclusions(cfg, "ic_p2", "2026-12-10")]
            ids27 = [e["id"] for e in rx.exclusions(cfg, "ic_p2", "2027-06-01")]
            ids28 = [e["id"] for e in rx.exclusions(cfg, "ic_p2", "2028-01-01")]
        self.assertIn("independent_circumstances_112", ids26)
        self.assertNotIn("term_with_volume_10", ids26)
        self.assertIn("term_with_volume_10", ids27)
        self.assertNotIn("independent_circumstances_112", ids28)
        self.assertEqual(rx.exclusions(cfg, "pc_n4", "2026-12-10"), [])
        self.assertEqual([e["id"] for e in rx.exclusions(cfg, "pc_n4", "2027-02-01")], ["reserve_fund_lbo_2027"])

    def test_fired_without_active(self):
        """Показатель без действующих исключений модели не отправляется (оплата из резервного фонда — только 2027)."""
        with mock.patch.object(rx, "active", lambda exc, on=None: not exc.get("valid_from")):
            self.assertNotIn("pc_n4", rx.fired_with_exclusions({"pc_n4": 1, "ic_p2": 1}))

    def test_quotation_antidumping(self):
        """Демпинг (pz_p5) в запросе котировок до 2028 года — исключение по способу, без модели."""
        real = rx.active
        with mock.patch.object(rx, "active", lambda exc, on=None: real(exc, "2026-12-10")):
            out = rx.data_checks({"pz_p5": 1}, {"method_code": "EZK20", "method": "Запрос котировок в электронной форме"})
        self.assertEqual(out["pz_p5"]["exclusion_id"], "quotation_no_antidumping")
        with mock.patch.object(rx, "active", lambda exc, on=None: real(exc, "2028-01-01")):
            self.assertNotIn("pz_p5", rx.data_checks({"pz_p5": 1}, {"method_code": "EZK20", "method": "котировок"}))
        self.assertNotIn("pz_p5", rx.data_checks({"pz_p5": 1}, {"method_code": "EA20", "method": "Электронный аукцион"}))


if __name__ == "__main__":
    unittest.main()


class DatedHashTest(unittest.TestCase):
    """Отпечаток закупки: только исключения с периодом действия."""

    def test_hash_part(self):
        from risk_monitoring.contract_package import _dated_exclusions

        real = rx.active
        quote = {"method_code": "EZK20", "method": "Запрос котировок в электронной форме"}
        with mock.patch.object(rx, "active", lambda exc, on=None: real(exc, "2026-12-10")):
            self.assertEqual(_dated_exclusions({"pz_p5": 1}, quote), (["pz_p5:quotation_no_antidumping"],))
            # исключение без периода (FIN-005 при ЕП) в отпечаток не входит — отпечатки таких закупок прежние
            self.assertEqual(_dated_exclusions({"pz_p2": 1}, {"method_code": "EP44", "method": "единственный"}), ())
        with mock.patch.object(rx, "active", lambda exc, on=None: real(exc, "2028-01-01")):
            self.assertEqual(_dated_exclusions({"pz_p5": 1}, quote), ())
