"""Реестр замечаний риск-мониторинга (21.12.2026): фактическая дата исполнения по документу о приёмке, первая
публикация извещения, расхождение заказчика карточки и извещения, «чужие» закупки в профиле организации."""
import unittest
from datetime import date

from risk_monitoring import contract_package as cp
from risk_monitoring import xml_events
from risk_monitoring.org_analyzer import split_foreign


class AcceptanceTest(unittest.TestCase):
    """RM-001 / RM-002: дата подписания документа о приёмке из XML вместо даты размещения."""

    def test_facts(self):
        body = {"publishDate": "2026-05-21T10:00:00",
                "executions": {"execution": [
                    {"docAcceptance": {"documentDate": "2026-02-19", "deliveryAcceptDate": "2026-04-24+03:00"}},
                    {"docAcceptance": {"documentDate": "2026-05-05", "deliveryAcceptDate": "2026-05-08"}}]}}
        f = xml_events.acceptance_facts(body)
        self.assertEqual(f["accept_date"], "2026-05-08")
        self.assertEqual(f["accept_dates"], ["2026-04-24", "2026-05-08"])
        self.assertEqual(f["accept_date_source"], "deliveryAcceptDate")
        only_doc = xml_events.acceptance_facts({"executions": {"execution": {"docExecution": {"documentDate": "2025-12-01"}}}})
        self.assertEqual((only_doc["accept_date"], only_doc["accept_date_source"]), ("2025-12-01", "documentDate"))
        self.assertEqual(xml_events.acceptance_facts({"publishDate": "2026-05-21"}), {})
        self.assertIn("accept_date", xml_events.extract_facts("contractProcedure", body))

    def test_from_xml(self):
        xmls = [{"id": 1, "accept_date": "2026-04-24", "accept_date_source": "deliveryAcceptDate"},
                {"id": 2, "accept_date": "2026-06-01"}, {"id": 3}]
        self.assertEqual(cp.acceptance_from_xml(xmls)["xml_id"], 2)
        self.assertEqual(cp.acceptance_from_xml(xmls, date(2026, 5, 1))["date"], "2026-04-24")
        self.assertIsNone(cp.acceptance_from_xml([{"id": 3}]))


class NoticeTest(unittest.TestCase):
    """Первая публикация извещения и заказчик извещения."""

    XMLS = [{"id": 10, "xml_tag": "epNotificationEF2020", "published_at": "2026-01-13T10:00:00+03:00",
             "fact_customer_inn": "7724085040"},
            {"id": 9, "xml_tag": "epNotificationEF2020", "published_at": "2025-12-30T09:00:00+03:00",
             "fact_customer_inn": "7724085040"},
            {"id": 11, "xml_tag": "epNotificationCancel", "published_at": "2025-12-01T09:00:00"},
            {"id": 12, "xml_tag": "contract", "published_at": "2025-11-01T09:00:00", "fact_customer_inn": "1"}]

    def test_first_published(self):
        """RM-020: закупка с первым извещением 30.12.2025 и версией 13.01.2026 — дата первой публикации 2025-12-30."""
        self.assertEqual(cp.first_published(self.XMLS), "2025-12-30")
        self.assertIsNone(cp.first_published([{"xml_tag": "contract", "published_at": "2026-01-01"}]))

    def test_customer_mismatch(self):
        """RM-003: ИНН заказчика извещения ≠ ИНН карточки."""
        m = cp.customer_mismatch("7704030124", self.XMLS)
        self.assertEqual((m["notice_inn"], m["xml_id"]), ("7724085040", 9))
        self.assertIsNone(cp.customer_mismatch("7724085040", self.XMLS))
        self.assertIsNone(cp.customer_mismatch(None, self.XMLS))

    def test_split_foreign(self):
        mine, foreign = split_foreign([{"id": 1, "customer_inn": "7704030124"}, {"id": 2, "customer_inn": "7724085040"},
                                       {"id": 3, "customer_inn": None}], "7704030124")
        self.assertEqual(([r["id"] for r in mine], [r["id"] for r in foreign]), ([1, 3], [2]))


if __name__ == "__main__":
    unittest.main()


class NoticeCustomerByIkzTest(unittest.TestCase):
    """Заказчик извещения — по ИКЗ, а не первый ИНН по пути «customer» (28.12.2026, запрос 1 на проде)."""

    def test_ikz_wins(self):
        from risk_monitoring import xml_events as xe

        xml = ('<ns3:export xmlns:ns3="http://zakupki.gov.ru/oos/export/1"><ns3:epNotificationEF2020>'
               '<commonInfo><purchaseNumber>0372100021926000001</purchaseNumber></commonInfo>'
               '<customerRequirementsInfo><customerRequirementInfo><guaranteeAccount><INN>9710062939</INN>'
               '</guaranteeAccount><IKZ>263781020732778100100100010010000244</IKZ></customerRequirementInfo>'
               '</customerRequirementsInfo></ns3:epNotificationEF2020></ns3:export>').encode()
        tag, _, body = xe.parse_xml(xml)
        f = xe.extract_facts(tag, body)
        self.assertEqual(f["customer_inn"], "7810207327")
