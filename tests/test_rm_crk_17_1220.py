"""Документы исполнения «большой закупки» в ЦРК (схемы 44-ФЗ 17.0, 20.12.2026): тип события и правило неустойки."""
import unittest

from risk_monitoring import risk_catalog, xml_events


def _event(tag):
    """Событие первой версии документа с тегом ``tag`` без изменений и сведений."""
    return xml_events.classify(tag, 0, False, [], {})


class CrkTagsTest(unittest.TestCase):
    """Теги ЦРК 17.0 не уходят в «Прочее событие» (OTH-000)."""

    def test_mapping(self):
        cases = {
            "ceContractExecutionPayment": "CON-005",
            "ceClosedContractExecutionDocAcceptance": "CON-005",
            "ceContractExecutionPenaltyAccrual": "CON-013",
            "ceClosedContractExecutionPenaltyWriteOff": "CON-013",
            "ceContractExecutionObligationGuarantee": "CON-013",
            "ceContractExecutionCancel": "CON-008",
            "ceClosedContractBankGuaranteeReturn": "CON-008",
            "cpContractTerminationSign": "CON-007",
            "cpClosedContractTerminationSign": "CON-007",
            "cpContractTerminationProject": "CON-008",
        }
        for tag, code in cases.items():
            with self.subTest(tag=tag):
                self.assertEqual(_event(tag)["code"], code)
        self.assertEqual(risk_catalog.event_card("CON-013")["importance"], "high")

    def test_rule_risks(self):
        """Неустойка → CTR-019; подписанное расторжение → CTR-020; гарантийный случай — без правила."""
        ev = _event("ceContractExecutionPenaltyHolding")
        risks = xml_events.rule_risks(ev, [], {})
        self.assertEqual([r["rule_id"] for r in risks], ["CTR-019"])
        self.assertIn("удержание", risks[0]["description"])
        term = xml_events.rule_risks(_event("cpContractTerminationSign"), [], {})
        self.assertEqual([r["rule_id"] for r in term], ["CTR-020"])
        self.assertEqual(xml_events.rule_risks(_event("ceContractExecutionObligationGuarantee"), [], {}), [])
        self.assertEqual(xml_events.rule_risks(_event("cpContractTerminationProject"), [], {}), [])


if __name__ == "__main__":
    unittest.main()


class CemTagsTest(unittest.TestCase):
    """Схемы 17.0 итерация 4: исполнение с префиксом cem — те же события, что ce (28.12.2026)."""

    def test_cem(self):
        from risk_monitoring import risk_catalog as rc
        from risk_monitoring import xml_events as xe

        self.assertEqual(rc.TAG_EVENTS["cemContractExecutionDocAcceptance"], "CON-005")
        self.assertEqual(rc.TAG_EVENTS["cemClosedContractExecutionPenaltyAccrual"], "CON-013")
        self.assertEqual(rc.TAG_EVENTS["cemContractExecutionDocAcceptanceCancel"], "CON-008")
        self.assertIn("cemContractExecutionPenaltyHolding", xe.PENALTY_TAGS)
