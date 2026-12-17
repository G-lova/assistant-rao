"""Паспорт печатной формы протокола из XML и ссылки на печатные формы событий ЕИС (16.12.2026).

Данные обезличены: номера и суммы условные, членов комиссии нет (в реальном XML — ФИО; в паспорт не попадают).
"""
import unittest

from risk_monitoring import collusion, contract_package as cp, protocol_printform as pp

# протокол подачи ценовых предложений (epProtocolEF2020SubmitOffers): место — в commonInfo, цена — priceOffer
SUBMIT = {
    "commonInfo": {"purchaseNumber": "0300000000026000001", "docNumberExternal": "0300000000026000001-1",
                   "publishDTInEIS": "2026-07-01T12:55:18+03:00", "procedureDT": "2026-07-01T12:43:35+03:00",
                   "signDT": "2026-07-01+03:00"},
    "protocolPublisherInfo": {"publisherOrg": {"fullName": "ФГБУ ТЕСТ", "INN": "7700000001", "KPP": "770001001"},
                              "publisherRole": "CU"},
    "protocolInfo": {"procedureInfo": {"startDT": "2026-07-01T12:00:00+03:00", "endDT": "2026-07-01T12:43:35+03:00"},
                     "applicationsInfo": {"applicationInfo": [
                         {"commonInfo": {"appNumber": "173", "appRating": "2"},
                          "priceOffer": {"price": "120000.50", "date": "2026-07-01T12:17:14+03:00"}},
                         {"commonInfo": {"appNumber": "222", "appRating": "1"},
                          "priceOffer": {"price": "100000", "date": "2026-07-01T12:29:09+03:00"}}]}},
}
# итоговый протокол: допуск и отказ
FINAL = {
    "commonInfo": {"purchaseNumber": "0300000000026000001", "docNumber": "ИЭА1",
                   "publishDTInEIS": "2026-07-03T12:20:16+03:00"},
    "protocolInfo": {"applicationsInfo": {"applicationInfo": [
        {"commonInfo": {"appNumber": "222"}, "admittedInfo": {"appAdmittedInfo": {"admitted": "true", "appRating": "1"}},
         "lastPriceOffer": {"price": "100000"}},
        {"commonInfo": {"appNumber": "173"},
         "admittedInfo": {"appNotAdmittedInfo": {"appRejectedReasonsInfo": {
             "appRejectedReasonInfo": {"explanation": "Несоответствие требованиям"}}}},
         "lastPriceOffer": {"price": "120000.50"}}]}},
}
KIND = {"type_decode": "Печатная форма ЕИС: протокол подачи ценовых предложений", "group": "protocol"}


class BidsTest(unittest.TestCase):
    def test_submit_offers_only_for_passport(self):
        """Протокол подачи предложений не попадает в признаки сговора (только итоговый), но разбирается в паспорт."""
        self.assertIsNone(collusion.extract_bids("epProtocolEF2020SubmitOffers", SUBMIT))
        got = collusion.extract_bids("epProtocolEF2020SubmitOffers", SUBMIT, final_only=False)
        self.assertEqual([(b["app_number"], b["price"], b["rating"]) for b in got["bids"]],
                         [("173", 120000.5, 2), ("222", 100000.0, 1)])


class PassportTest(unittest.TestCase):
    def test_submit(self):
        ex, prof = pp.build("epProtocolEF2020SubmitOffers", SUBMIT, KIND, {})
        raw = ex["raw_data"]
        self.assertEqual(raw["source"], "print_form_xml")
        self.assertEqual(raw["document_name"]["value"],
                         "Протокол подачи ценовых предложений № 0300000000026000001-1")
        # предложения — по месту, видом offer_price
        self.assertEqual([(f["context"], f["value"], f["kind"]) for f in raw["finances"]],
                         [("Ценовое предложение, заявка № 222, место 1", 100000.0, "offer_price"),
                          ("Ценовое предложение, заявка № 173, место 2", 120000.5, "offer_price")])
        # «Где в документе» — только раздел печатной формы; ключ XML — отдельно
        self.assertEqual(raw["finances"][0]["evidence"]["section"],
                         "Сведения о поданных ценовых предложениях участника закупки")
        self.assertEqual(raw["finances"][0]["evidence"]["xml_path"],
                         "protocolInfo/applicationsInfo/applicationInfo[appNumber=222]/priceOffer/price")
        self.assertEqual(raw["dates"][0]["evidence"]["xml_path"], "commonInfo/publishDTInEIS")
        self.assertIn("Окончание подачи ценовых предложений", [d["context"] for d in raw["dates"]])
        self.assertEqual(raw["organizations"][0]["role"], "заказчик")
        self.assertIn("Первое место — заявка № 222, предложение 100 000,00 руб", raw["summary"])
        self.assertEqual(prof["source"], "print_form_xml")

    def test_silent_bidder_and_nmck(self):
        """Участник без ценового предложения («(нет)» в печатной форме) — с ценой НМЦК; НМЦК и снижение — в паспорте
        (0372100032726000030: в паспорте было только предложение победителя)."""
        body = {**SUBMIT, "protocolInfo": {"applicationsInfo": {"applicationInfo": [
            {"commonInfo": {"appNumber": "1", "appRating": "1"}, "priceOffer": {"price": "99500"}},
            {"commonInfo": {"appNumber": "2", "appRating": "2"}}]}}}
        ex, _ = pp.build("epProtocolEF2020SubmitOffers", body, KIND, {"purchase_nmck": "100000"})
        raw = ex["raw_data"]
        self.assertEqual([(f["kind"], f["value"]) for f in raw["finances"]],
                         [("nmck", 100000.0), ("offer_price", 99500.0), ("offer_price", 100000.0)])
        self.assertIn("не подано, заявка № 2, место 2", raw["finances"][2]["context"])
        self.assertIn("Снижение лучшего предложения от НМЦК: 0,50 %", [o["value"] for o in raw["other_data"]])
        self.assertIn("без ценового предложения: 1", raw["summary"])

    def test_final_admission(self):
        ex, _ = pp.build("epProtocolEF2020Final", FINAL, KIND, {})
        other = [o["value"] for o in ex["raw_data"]["other_data"]]
        self.assertEqual(other, ["Заявка № 222, место 1 — допущена",
                                 "Заявка № 173 — отклонена: Несоответствие требованиям"])
        self.assertIn("допущено: 1", ex["raw_data"]["summary"])

    def test_is_protocol_xml(self):
        self.assertTrue(pp.is_protocol_xml("epProtocolEF2020SubmitOffers", SUBMIT))
        self.assertFalse(pp.is_protocol_xml("epNotificationEF2020", SUBMIT))
        self.assertFalse(pp.is_protocol_xml("epProtocolEF2020Final", {"commonInfo": {}}))

    def test_is_stale(self):
        row = {"xml_source_id": 5, "file_name": "Печатная форма протокола подачи предложений.pdf",
               "source_xml_tag": "epProtocolEF2020SubmitOffers"}
        self.assertTrue(pp.is_stale({"raw_data": {"finances": []}}, row))               # моделью
        self.assertTrue(pp.is_stale({"raw_data": {"source": "print_form_xml"}}, row))   # из XML, версия 1
        self.assertFalse(pp.is_stale({"raw_data": {"source": "print_form_xml",
                                                   "passport_version": pp.PASSPORT_VERSION}}, row))
        self.assertFalse(pp.is_stale({"raw_data": {"protocol_xml": False}}, row))       # XML без заявок — не повторять
        self.assertFalse(pp.is_stale({"raw_data": {}}, {**row, "xml_source_id": None}))
        self.assertFalse(pp.is_stale({"raw_data": {}}, {**row, "source_xml_tag": "epNotificationEF2020",
                                                        "file_name": "Печатная форма извещения.pdf"}))


class PrintFormLinksTest(unittest.TestCase):
    def test_by_xml_and_feed(self):
        files = [{"id": 10, "xml_source_id": 5, "file_name": "Печатная форма протокола.pdf"},
                 {"id": 12, "xml_source_id": 5, "file_name": "Печатная форма протокола.pdf", "superseded_by": 13},
                 {"id": 11, "xml_source_id": 5, "file_name": "Приложение.docx"},
                 {"id": 20, "xml_source_id": 6, "file_name": "print_form_6.pdf"}]
        forms = cp.print_forms_by_xml(files)
        self.assertEqual(forms, {5: 10, 6: 20})       # заменённая редакция (12) уступает действующей
        feed = cp.events_feed([{"id": 5, "event": {"code": "PUR-010", "title": "Протокол"}},
                               {"id": 7, "event": {"code": "PUR-001", "title": "Извещение"}}], print_forms=forms)
        self.assertEqual({e["xml_id"]: e["print_form_file_id"] for e in feed}, {5: 10, 7: None})


class BidsPrintFormTest(unittest.TestCase):
    """У итогового протокола аукциона печатной формы нет — ссылка на протокол подачи предложений (17.12.2026)."""

    def test_fallback(self):
        xmls = [{"id": 100, "xml_tag": "epProtocolEF2020Final", "exact_date": "2026-08-07"},
                {"id": 90, "xml_tag": "epProtocolEF2020SubmitOffers", "exact_date": "2026-08-06"},
                {"id": 80, "xml_tag": "epNotificationEF2020", "exact_date": "2026-07-29"}]
        forms = {90: 29840, 80: 29700}
        self.assertEqual(cp.bids_print_form({"xml_id": 100}, xmls, forms),
                         {"print_form_file_id": 29840, "print_form_kind": "submit_offers"})
        self.assertEqual(cp.bids_print_form({"xml_id": 100}, xmls, {**forms, 100: 30000}),
                         {"print_form_file_id": 30000, "print_form_kind": "protocol"})
        # два протокола подачи предложений: позднее по времени события, хотя выгружен раньше
        two = xmls + [{"id": 95, "xml_tag": "epProtocolEF2020SubmitOffers", "exact_date": "2026-08-05",
                       "event": {"event_at": "2026-08-06T15:00:00"}}]
        two[1] = {**two[1], "event": {"event_at": "2026-08-06T12:00:00"}}
        self.assertEqual(cp.bids_print_form({"xml_id": 100}, two, {**forms, 95: 29900})["print_form_file_id"], 29900)
        self.assertEqual(cp.bids_print_form({"xml_id": 100}, xmls[:1], forms),
                         {"print_form_file_id": None, "print_form_kind": None})


if __name__ == "__main__":
    unittest.main()
