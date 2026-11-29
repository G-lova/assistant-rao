"""Аналитика заказчика, 29.11.2026 (ФГБУ «Роспатриотцентр»): зона не выше жёлтой при большой доле красных закупок,
доля крупнейшего поставщика по сумме, пени — по смыслу поля ЕИС, оценка доли одной заявки относительно порога."""
import types
import unittest

from risk_monitoring import org_profile as op

SETTINGS = types.SimpleNamespace(ORG_MIN_CONTRACTS=5, CUSTOMER_RED_SHARE_ALERT=0.25, CUSTOMER_LOW_COMPETITION_SHARE=0.5,
                                 DEMPING_PCT=25)


class RedShareAlertTest(unittest.TestCase):
    """Зона не меняется; при ≥ 25 % красных закупок и зелёной зоне — предупреждение."""

    def test_alert(self):
        """22 из 51 — предупреждение; 5 из 51, мало оценённых, не зелёная зона, выключено — нет."""
        alert = op.red_share_alert("green", {"analyzed": 51, "red_zone": 22, "red_zone_share": 0.431}, SETTINGS)
        self.assertEqual((alert["code"], alert["red_zone"], alert["analyzed"]), ("red_share", 22, 51))
        self.assertIsNone(op.red_share_alert("green", {"analyzed": 51, "red_zone_share": 0.098}, SETTINGS))
        self.assertIsNone(op.red_share_alert("green", {"analyzed": 3, "red_zone_share": 0.67}, SETTINGS))
        self.assertIsNone(op.red_share_alert("yellow", {"analyzed": 51, "red_zone_share": 0.431}, SETTINGS))
        off = types.SimpleNamespace(**{**vars(SETTINGS), "CUSTOMER_RED_SHARE_ALERT": None})
        self.assertIsNone(op.red_share_alert("green", {"analyzed": 51, "red_zone_share": 0.431}, off))


class TopShareTest(unittest.TestCase):
    """Крупнейшие контрагенты: доля по числу и по сумме."""

    def test_share_sum(self):
        """1 поставщик: 2 из 4 контрактов, 900 из 1 000 по сумме."""
        rows = [{"supplier_inn": "1", "supplier_name": "А", "contract_price": 450},
                {"supplier_inn": "1", "supplier_name": "А", "contract_price": 450},
                {"supplier_inn": "2", "supplier_name": "Б", "contract_price": 50},
                {"supplier_inn": "3", "supplier_name": "В", "contract_price": 50}]
        top = op._top(rows, "supplier_inn", "supplier_name")
        self.assertEqual((top[0]["inn"], top[0]["share"], top[0]["share_sum"]), ("1", 0.5, 0.9))


class FactsTest(unittest.TestCase):
    """Факты для резюме."""

    def _section(self):
        """Секция заказчика как у Роспатриотцентра."""
        m = {"contracts": 171, "with_contract": 158, "contract_sum": 2316092864.03, "nmck_sum": 2558419406.88,
             "nmck_missing": 0, "method_unknown": 0, "noncompetitive": 0, "single_application": 12,
             "single_application_share": 0.076, "avg_discount_pct": None, "demping": 0, "modified": 65,
             "terminated": 28, "penalties": 144, "with_supplier": 158, "analyzed": 51, "avg_score": 66.8,
             "red_zone": 22, "red_zone_share": 0.431}
        return {"metrics": m, "risks": [], "score": 10.6, "zone": "green", "alerts": [{"code": "red_share"}],
                "top_suppliers": [{"inn": "7325140324", "name": "ООО «КОННЕКТ»", "contracts": 51, "share": 0.323,
                                   "share_sum": 0.728},
                                  {"inn": "6671297304", "name": "ООО «ЕВЕРГРИН»", "contracts": 7, "share": 0.044,
                                   "share_sum": 0.02}],
                "score_model": {"quality_index": 89.4, "zone": "green", "blocks": {}}}

    def test_facts(self):
        """Порог одной заявки, пени, охват, доля по сумме, противоречие зоны."""
        text = "\n".join(op.resume_facts("customer", self._section(), SETTINGS))
        self.assertIn("ниже порога низкой конкуренции", text)
        self.assertIn("сведения о просрочке и расчёте пеней: 144 из 158", text)
        self.assertNotIn("начисленными неустойками", text)
        self.assertIn("51 из 171", text)
        self.assertIn("73 % суммы контрактов", text)
        self.assertIn("Несмотря на высокий сводный показатель, в красной зоне 22 из 51", text)
        self.assertIn("зелёная зона", text)


if __name__ == "__main__":
    unittest.main()
