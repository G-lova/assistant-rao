"""Признаки сговора на торгах (10.12.2026): разбор заявок итогового протокола, подставные предложения, пара
«уклонился — заключил», ротация победителей, сценарий, калибровка (не в балле). Данные вымышленные."""
import json
import types
import unittest
from datetime import date

from configs import settings
from risk_monitoring import collusion
from risk_monitoring import contract_package as cp
from risk_monitoring import org_profile


def _app(n, price, rating=None, admitted=True, offer=True):
    """Заявка итогового протокола аукциона в нормализованном виде (как после xml_events.parse_xml)."""
    a = {"commonInfo": {"appNumber": str(n), "appDT": "2026-11-01T10:00:00"}}
    if offer:
        a["lastPriceOffer"] = {"price": str(price), "date": "2026-11-03T10:00:00"}
    if admitted:
        a["admittedInfo"] = {"appAdmittedInfo": {"admitted": "true", "appRating": str(rating or n)}}
    else:
        a["admittedInfo"] = {"appNotAdmittedInfo": {"appRejectedReasonsInfo": {
            "appRejectedReasonInfo": {"explanation": "Не соответствует требованиям"}}}}
    return a


def _protocol(apps):
    return {"protocolInfo": {"applicationsInfo": {"applicationInfo": apps}}}


S = types.SimpleNamespace(**{k: getattr(settings, k) for k in dir(settings) if k.isupper()})


class ExtractBidsTest(unittest.TestCase):
    def test_auction_protocol(self):
        """Аукцион: цена — последнее предложение; недопущенная заявка — с причиной; ИНН нет."""
        out = collusion.extract_bids("epProtocolEF2020Final", _protocol([_app(1, 995), _app(2, 1000, offer=False),
                                                                       _app(3, 990, admitted=False)]))
        self.assertTrue(out["auction"])
        b = {x["app_number"]: x for x in out["bids"]}
        self.assertEqual(b["1"]["price"], 995.0)
        self.assertEqual(b["1"]["rating"], 1)
        self.assertIsNone(b["2"]["price"])
        self.assertFalse(b["3"]["admitted"])
        self.assertIn("требованиям", b["3"]["reject"])
        self.assertIsNone(b["1"]["inn"])

    def test_quotation_final_price(self):
        """Запрос котировок: цена — finalPrice; одиночная заявка (словарь, не список) разбирается."""
        app = {"commonInfo": {"appNumber": "7"}, "finalPrice": "1 234,50",
               "admittedInfo": {"appAdmittedInfo": {"admitted": "true", "appRating": "1"}}}
        out = collusion.extract_bids("epProtocolEZK2020Final", _protocol(app))
        self.assertFalse(out["auction"])
        self.assertEqual(out["bids"][0]["price"], 1234.5)

    def test_not_protocol(self):
        self.assertIsNone(collusion.extract_bids("epNotificationEF2020", _protocol([_app(1, 1)])))
        self.assertIsNone(collusion.extract_bids("epProtocolEF2020Final", {"protocolInfo": {}}))

    def test_evasion_party(self):
        self.assertEqual(collusion.evasion_party("epProtocolDeviation", {"supplier_inn": "7700000001"}), "7700000001")
        self.assertIsNone(collusion.evasion_party("epProtocolDeviation", {"supplier_inn": "abc"}))
        self.assertIsNone(collusion.evasion_party("epProtocolEF2020Final", {"supplier_inn": "7700000001"}))


def _rows(apps, xml_id=10, day="2026-11-05"):
    parsed = collusion.extract_bids("epProtocolEF2020Final", _protocol(apps))
    return collusion.bid_rows("stage", xml_id, 26, "epProtocolEF2020Final", day, parsed)


class PurchaseSignalsTest(unittest.TestCase):
    def test_cover_bidding(self):
        """Два допущенных, снижение 0,5 % от НМЦК, второй без предложений → подставные, уровень 0,7."""
        sig = collusion.purchase_signals(_rows([_app(1, 995), _app(2, 1000, offer=False)]), 1000, None, S)
        self.assertEqual(sig["cover"]["drop_pct"], 0.5)
        self.assertEqual(sig["cover"]["level"], 0.7)
        self.assertEqual(sig["bids"]["admitted"], 2)

    def test_no_cover_real_competition(self):
        sig = collusion.purchase_signals(_rows([_app(1, 900), _app(2, 950)]), 1000, None, S)
        self.assertNotIn("cover", sig)
        self.assertEqual(sig["bids"]["drop_pct"], 10.0)
        self.assertIsNone(collusion.hash_part(sig))

    def test_single_admitted_not_cover(self):
        sig = collusion.purchase_signals(_rows([_app(1, 999), _app(2, 990, admitted=False)]), 1000, None, S)
        self.assertNotIn("cover", sig)

    def test_as_of_date(self):
        """История на дату: протокол позже даты не учитывается."""
        rows = _rows([_app(1, 995), _app(2, 1000)], day="2026-11-05")
        self.assertEqual(collusion.purchase_signals(rows, 1000, None, S, on=date(2026, 11, 1)), {})

    def test_latest_protocol(self):
        rows = _rows([_app(1, 900), _app(2, 950)], xml_id=10, day="2026-11-01") + \
            _rows([_app(1, 995), _app(2, 1000)], xml_id=11, day="2026-11-05")
        self.assertEqual(collusion.purchase_signals(rows, 1000, None, S)["bids"]["xml_id"], 11)

    def test_evasion_pair(self):
        ev = collusion.bid_rows("stage", 12, 26, "epProtocolDeviation", "2026-11-10", None, "7700000001")
        sig = collusion.purchase_signals(ev, 1000, "7700000002", S)
        self.assertEqual(sig["evasion_pair"], {"evaded_inn": "7700000001", "contract_inn": "7700000002",
                                               "on": "2026-11-10"})
        self.assertNotIn("evasion_pair", collusion.purchase_signals(ev, 1000, "7700000001", S))


DATASET = {
    "owner": {"zak_inn": "7700000010", "zak_kpp": "770001001", "zak_name_krat": "Заказчик"},
    "supplier": {"post_inn": "7700000002", "post_name_krat": "Поставщик"},
    "izvejenie": {"izvech": "0100000000026000001", "nmck": "1000", "vidz_code": "EAB20",
                  "vidz": "Электронный аукцион"},
    "protocol": {"app_count": 2, "win_discount_pct": 0.5},
    "ispolnenie": {"contr_zena": "995"},
    "contract_details": {"num_contr": "1", "contr_data": "2026-11-20", "predmet": "Поставка"},
    "contract": {"okpd2_code": "26.20"},
}
CARD = {"id": 26, "number": "0100000000026000001", "fz_type": "44", "organisation_id": 7,
        "dataset": json.dumps(DATASET)}


class ContractBuildTest(unittest.TestCase):
    def _build(self, in_score):
        cfg = types.SimpleNamespace(**{**vars(S), "COLLUSION_IN_SCORE": in_score})
        return cp.build_contract_analysis(card=CARD, files=[], xmls=[], values=None, black=[], statuses={},
                                          settings=cfg, bids=_rows([_app(1, 995), _app(2, 1000, offer=False)]))

    def test_calibration_not_in_score(self):
        """Калибровка: блок collusion есть, BEH-005 не в рисках, строка XML — в not_in_score."""
        out = self._build(False)
        self.assertTrue(out["collusion"]["cover"])
        self.assertFalse(out["collusion"]["in_score"])
        self.assertEqual(out["collusion"]["summary"], {"admitted": 2, "drop_pct": 0.5, "cover": True})
        self.assertNotIn("BEH-005", [r["rule_id"] for r in out["risks"]])
        self.assertIn({"rule_id": "BEH-005", "xml_id": 10, "reason": "collusion_calibration"}, out["not_in_score"])

    def test_in_score(self):
        out = self._build(True)
        self.assertIn("BEH-005", [r["rule_id"] for r in out["risks"]])

    def test_hash_unchanged_without_signal(self):
        """Сводка заявок без признака не меняет отпечаток."""
        base = cp.build_contract_analysis(card=CARD, files=[], xmls=[], values=None, black=[], statuses={},
                                          settings=S)
        calm = cp.build_contract_analysis(card=CARD, files=[], xmls=[], values=None, black=[], statuses={},
                                          settings=S, bids=_rows([_app(1, 800), _app(2, 900)]))
        self.assertEqual(base["input_hash"], calm["input_hash"])
        self.assertIsNone(base["collusion"])
        self.assertNotEqual(base["input_hash"], self._build(False)["input_hash"])


def _c(i, inn, day, disc=1.0, okpd="26.20.1", coll=None, mod=None):
    return {"id": i, "number": str(i), "supplier_inn": inn, "supplier_name": f"П{inn[-1]}", "okpd2_code": okpd,
            "date_public": day, "win_discount_pct": disc, "method_code": "EAB20", "method": "Электронный аукцион",
            "collusion": json.dumps(coll) if coll else None, "mod_reason_code": mod, "customer_inn": "7700000010"}


class OrgSignalsTest(unittest.TestCase):
    def test_rotation(self):
        """Три поставщика по очереди выигрывают 6 закупок со скидкой 1 % → ротация."""
        inns = ["7700000001", "7700000002", "7700000003"] * 2
        rows = [_c(i, inn, f"2026-0{i + 1}-01") for i, inn in enumerate(inns)]
        rot = collusion.rotation(rows, S, org_profile._competitive)
        self.assertEqual(len(rot), 1)
        self.assertEqual(rot[0]["okpd2"], "26")
        self.assertEqual(rot[0]["max_streak"], 1)
        # победитель по каждой закупке группы — рядом с contract_ids, в том же порядке (22.12.2026)
        self.assertEqual([w["contract_id"] for w in rot[0]["contract_winners"]], rot[0]["contract_ids"])
        self.assertEqual(rot[0]["contract_winners"][0],
                         {"contract_id": 0, "supplier_inn": "7700000001", "date_public": "2026-01-01"})

    def test_no_rotation_when_streak_or_discount(self):
        inns = ["7700000001"] * 3 + ["7700000002"] * 3
        rows = [_c(i, inn, f"2026-0{i + 1}-01") for i, inn in enumerate(inns)]
        self.assertEqual(collusion.rotation(rows, S, org_profile._competitive), [])
        inns = ["7700000001", "7700000002"] * 3
        rows = [_c(i, inn, f"2026-0{i + 1}-01", disc=15) for i, inn in enumerate(inns)]
        self.assertEqual(collusion.rotation(rows, S, org_profile._competitive), [])

    def test_scenario_and_pairs(self):
        cover = {"admitted": 2, "drop_pct": 0.5, "cover": True}
        rows = [_c(i, "7700000001", "2026-01-01", coll=cover, mod="1") for i in range(3)]
        self.assertEqual(len(collusion.scenario(rows, S)), 3)
        self.assertEqual(collusion.scenario(rows[:2], S), [])
        ev = {"admitted": 2, "drop_pct": 5, "cover": False, "evaded_inn": "7700000009"}
        pairs = collusion.evasion_pairs([_c(i, "7700000001", "2026-01-01", coll=ev) for i in range(2)], S)
        self.assertEqual(pairs[0]["times"], 2)

    def test_org_block_calibration(self):
        """Калибровка: признаки — в блоке collusion.signals, но не в рисках секции."""
        inns = ["7700000001", "7700000002", "7700000003"] * 2
        rows = [_c(i, inn, f"2026-0{i + 1}-01") for i, inn in enumerate(inns)]
        off = org_profile._collusion("customer", rows, S)
        self.assertEqual([r["rule_id"] for r in off["block"]["signals"]], ["BEH-005"])
        self.assertEqual(off["risks"], [])
        on = org_profile._collusion("customer", rows, types.SimpleNamespace(**{**vars(S), "COLLUSION_IN_SCORE": True}))
        self.assertEqual([r["rule_id"] for r in on["risks"]], ["BEH-005"])


if __name__ == "__main__":
    unittest.main()
