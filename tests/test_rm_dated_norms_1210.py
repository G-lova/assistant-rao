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


class EisNews2026Test(unittest.TestCase):
    """20.12.2026: строки по новостям ЕИС за 2026 г. (279-ФЗ, НДС, ПП 1875/2604/1352, топливо)."""

    def test_279_thresholds(self):
        """Запрос котировок до 20 млн — 01.10.2026–31.12.2027; порог СМП 20 → 30 млн с 01.01.2027 (ч. 3 ст. 2 Закона)."""
        sep = norms.digest("docIzvejenieFiles", 44, "2026-09-30")
        self.assertNotIn("ч. 87 ст. 112", sep)
        self.assertIn("до 20 млн руб.;", sep)
        dec = norms.digest("docIzvejenieFiles", 44, "2026-12-20")
        self.assertIn("ч. 87 ст. 112", dec)
        self.assertNotIn("до 30 млн", dec)
        jan = norms.digest("docIzvejenieFiles", 44, "2027-01-01")
        self.assertIn("до 30 млн", jan)
        self.assertNotIn("ч. 87 ст. 112", norms.digest("docIzvejenieFiles", 44, "2028-01-01"))

    def test_contract_changes(self):
        """Лекарства ±30 %: ч. 65.2 ст. 112 до 2026, ст. 95 с 2027; основания ст. 95 — с 01.10.2026; НДС — до 01.10.2027."""
        d = norms.digest("docDopConsentContractFiles", 44, "2026-12-20")
        self.assertIn("ч. 65.2 ст. 112", d)
        self.assertIn("реквизитов счёта", d)
        self.assertIn("ставки НДС", d)
        d27 = norms.digest("docDopConsentContractFiles", 44, "2027-01-01")
        self.assertNotIn("ч. 65.2 ст. 112", d27)
        self.assertIn("п. 1.1 ч. 1 ст. 95", d27)
        self.assertNotIn("ставки НДС", norms.digest("docDopConsentContractFiles", 44, "2027-10-02"))
        self.assertNotIn("реквизитов счёта", norms.digest("docProjContractFiles", 44, "2026-09-30"))

    def test_request_nmck_223(self):
        """Деловая репутация (ПП 2604), запрет мебели с 2027 (ПП 1428), топливо до 31.12.2026, МСП по ПП 1352."""
        self.assertIn("деловая репутация", norms.digest("docPorViewOcenkFiles", 44, "2026-10-01"))
        self.assertNotIn("Мебел".lower(), norms.digest("docTrebContentRequestFiles", 44, "2026-12-31").lower())
        self.assertIn("мебели", norms.digest("docTrebContentRequestFiles", 44, "2027-01-01"))
        self.assertIn("моторного топлива", norms.digest("docObosnNMCKFiles", 44, "2026-12-31"))
        # ПП РФ № 1752 (19.12.2026): приостановка продлена до 30.06.2027
        self.assertIn("моторного топлива", norms.digest("docObosnNMCKFiles", 44, "2027-01-01"))
        self.assertNotIn("моторного топлива", norms.digest("docObosnNMCKFiles", 44, "2027-07-01"))
        self.assertIn("ПП РФ № 1493", norms.digest(None, 223, "2027-01-01"))
        self.assertNotIn("ПП РФ № 1493", norms.digest(None, 223, "2026-12-31"))


class Exclusions279Test(unittest.TestCase):
    """Исключения ст. 95 в ред. 279-ФЗ и по НДС; ссылки на 398-ФЗ вместо законопроекта."""

    def test_dates(self):
        cfg = rx.load_config()
        ids_sep = [e["id"] for e in rx.exclusions(cfg, "ic_p1", "2026-09-30")]
        ids_dec = [e["id"] for e in rx.exclusions(cfg, "ic_n1", "2026-12-20")]
        ids_28 = [e["id"] for e in rx.exclusions(cfg, "ic_p1", "2028-01-01")]
        self.assertNotIn("basis_95_279", ids_sep)
        self.assertIn("vat_increase_112", ids_sep)
        self.assertIn("basis_95_279", ids_dec)
        self.assertIn("basis_95_279", ids_28)
        self.assertNotIn("vat_increase_112", ids_28)
        norms_ = [e["norm"] for i in cfg["indicators"].values() for e in i["exclusions"]]
        norms_ += [e["norm"] for lst in cfg["data_exclusions"].values() for e in lst]
        self.assertFalse([n for n in norms_ if "32167-9" in n])
