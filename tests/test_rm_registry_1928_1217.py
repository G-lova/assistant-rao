"""Реестр 19.28 КоАП: свежесть, дата появления записи, событие включения, досрочно снятые записи (17.12.2026).

Данные обезличены: ИНН, номера дел и даты условные.
"""
import unittest
from datetime import date
from pathlib import Path

from risk_monitoring import contract_package as cp
from risk_monitoring import registry_1928 as rg

INN = "7700000001"


class StatusTest(unittest.TestCase):
    def test_fresh_and_stale(self):
        row = {"last_ok_at": "2026-12-16 01:10:04", "publication_date": "2026-12-15",
               "first_publication_date": "2026-11-09", "last_error": "Файл не найден",
               "last_error_at": "2026-12-08 01:10:03"}
        st = rg.status(row, today=date(2026, 12, 17))
        self.assertEqual((st["days_since"], st["stale"]), (1, False))
        self.assertIsNone(st["last_error"])                     # ошибка раньше удачной загрузки — не показываем
        st = rg.status({**row, "last_ok_at": "2026-12-04 01:10:05", "last_error_at": "2026-12-08 01:10:03"},
                       today=date(2026, 12, 9))
        self.assertTrue(st["stale"])
        self.assertEqual(st["last_error"], "Файл не найден")
        self.assertFalse(rg.status(None)["known"])


class FirstSeenTest(unittest.TestCase):
    def test_merge(self):
        black = [{"id": 1, "inn": INN, "deal_number": "5-10/2026", "date_begin": "2026-11-20"},
                 {"id": 2, "inn": INN, "deal_number": "5-1/2025", "date_begin": "2025-03-01"}]
        first = [{"inn": INN, "deal_number": "5-10/2026", "date_begin": "2026-11-20", "first_seen": "2026-11-23"},
                 {"inn": INN, "deal_number": "5-1/2025", "date_begin": "2025-03-01", "first_seen": "2026-11-09"}]
        got = rg.merge_first_seen(black, first, "2026-11-09")
        # запись из первого загруженного файла — дата появления неизвестна
        self.assertEqual([b["first_seen"] for b in got], ["2026-11-23", None])

    def test_new_entries(self):
        rows = [{"inn": INN, "deal_number": "5-10/2026", "date_begin": "2026-11-20", "first_seen": "2026-12-16"},
                {"inn": "7700000002", "deal_number": "5-2", "date_begin": "2025-01-01", "first_seen": "2026-11-09"}]
        self.assertEqual([e["inn"] for e in rg.new_entries(rows, "2026-11-09")], [INN])


class EventsTest(unittest.TestCase):
    def test_contract_events(self):
        black = [{"id": 7, "inn": INN, "deal_number": "5-10/2026", "date_begin": "2026-11-20",
                  "first_seen": "2026-11-23"},
                 {"id": 8, "inn": INN, "deal_number": "5-1/2025", "date_begin": "2025-03-01"}]
        ev = rg.contract_events(black, INN, date(2026, 6, 1))
        # запись до контракта — это риск REG-001, не событие; после — событие с датой появления в реестре ЕИС
        self.assertEqual([(e["code"], e["event_at"], e["black_list_id"]) for e in ev],
                         [("RGP-001", "2026-11-23", 7)])
        self.assertIsNone(ev[0]["xml_id"])
        self.assertEqual(rg.contract_events(black, INN, None), [])

    def test_registry_risk_evidence(self):
        m = {"id": 1, "deal_number": "5-1", "date_begin": "2026-01-10", "sud": "суд",
             "first_seen": "2026-01-15", "registry_as_of": "2026-12-15"}
        ev = cp.registry_risks([m])[0]["evidence"][0]
        self.assertEqual((ev["first_seen"], ev["registry_as_of"]), ("2026-01-15", "2026-12-15"))


class QueryTest(unittest.TestCase):
    def test_black_list_drops_early_removed(self):
        sql = (Path(__file__).resolve().parents[1] / "queries" / "rm" / "black_list.sql").read_text(encoding="utf-8")
        self.assertIn("b.removed_at IS NULL OR b.removed_at >= DATE_ADD(b.date_begin, INTERVAL 2 YEAR)", sql)

    def test_catalog_event(self):
        from risk_monitoring import risk_catalog

        self.assertEqual(risk_catalog.EVENTS["RGP-001"]["group"], "registry")


if __name__ == "__main__":
    unittest.main()
