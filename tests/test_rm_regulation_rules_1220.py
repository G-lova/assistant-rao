"""Реестр правил нормирования ЕИС (ст. 19 44-ФЗ, RPNZ, 20.12.2026): разбор XML, выбор файлов, фрагменты, подбор к
заказчику и блок запроса. Реквизиты в примере вымышленные."""
import asyncio
import unittest
from datetime import date

from risk_monitoring import regulation_rules as rr
from risk_monitoring.document_risk_analyzer import context_blocks

RULES_XML = """<?xml version="1.0" encoding="UTF-8"?>
<export xmlns="http://zakupki.gov.ru/oos/export/1" xmlns:oos="http://zakupki.gov.ru/oos/types/1">
 <fcsRegulationRules schemeVersion="17.0">
  <oos:id>123</oos:id>
  <oos:docPublishDate>2026-11-25T10:00:00+03:00</oos:docPublishDate>
  <oos:registryNum>0000000000000000000001</oos:registryNum>
  <oos:publishOrg><oos:regNum>01000000001</oos:regNum><oos:fullName>Администрация условного округа</oos:fullName>
   <oos:INN>4000000001</oos:INN><oos:KPP>400001001</oos:KPP><oos:ogrn>1024000000001</oos:ogrn></oos:publishOrg>
  <oos:type>7</oos:type>
  <oos:approvedFrom><oos:publishOrg><oos:fullName>Администрация условного округа</oos:fullName>
   <oos:INN>4000000001</oos:INN><oos:ogrn>1024000000001</oos:ogrn></oos:publishOrg></oos:approvedFrom>
  <oos:approveFor><oos:central>true</oos:central><oos:territorial>false</oos:territorial>
   <oos:treasury>true</oos:treasury><oos:budgetary>true</oos:budgetary><oos:unitary>false</oos:unitary></oos:approveFor>
  <oos:baseDocument><oos:name>Об утверждении Перечня отдельных видов товаров</oos:name><oos:number>722</oos:number>
   <oos:date>2026-11-20T00:00:00+03:00</oos:date><oos:type>3</oos:type></oos:baseDocument>
  <oos:regions><oos:region><oos:code>40</oos:code><oos:municipalities>
   <oos:municipality><oos:code>29647000</oos:code><oos:name>Условный округ</oos:name></oos:municipality>
  </oos:municipalities></oos:region></oos:regions>
  <oos:documents>
   <oos:document><oos:type>1</oos:type><oos:fileName>Проект.docx</oos:fileName><oos:url>https://zakupki.gov.ru/f/1</oos:url></oos:document>
   <oos:document><oos:type>7</oos:type><oos:fileName>Перечень.pdf</oos:fileName><oos:url>https://zakupki.gov.ru/f/7</oos:url>
    <oos:contentUid>ABC</oos:contentUid></oos:document>
  </oos:documents>
  <oos:printFormDocuments><oos:printFormDocument><oos:type>7</oos:type>
   <oos:url>https://zakupki.gov.ru/pf/7</oos:url></oos:printFormDocument></oos:printFormDocuments>
  <oos:modification><oos:version>2</oos:version><oos:info>Новые предельные цены</oos:info></oos:modification>
 </fcsRegulationRules>
</export>""".encode("utf-8")

INVALID_XML = """<export><fcsRegulationRulesInvalid><id>124</id><docPublishDate>2026-12-10T10:00:00</docPublishDate>
<registryNum>0000000000000000000001</registryNum><revisionNumber>3</revisionNumber><type>7</type>
<invalidityInfo><date>2026-12-10T10:00:00</date><reason>Акт отменён</reason></invalidityInfo>
</fcsRegulationRulesInvalid></export>""".encode("utf-8")


class ParseTest(unittest.TestCase):
    """Разбор XML реестра нормирования."""

    def test_rules(self):
        r = rr.parse_rules_xml(RULES_XML)
        self.assertEqual(r["kind"], "rules")
        self.assertEqual((r["registry_num"], r["version"], r["rules_type"], r["eis_id"]),
                         ("0000000000000000000001", 2, 7, 123))
        self.assertEqual(r["approver"]["inn"], "4000000001")
        self.assertEqual(r["approve_for"], ["central", "treasury", "budgetary"])
        self.assertEqual(r["regions"], ["40"])
        self.assertEqual(r["oktmo"][0]["code"], "29647000")
        self.assertEqual(r["base_doc"]["number"], "722")
        self.assertEqual(len(r["files"]), 3)
        self.assertEqual([f["doc_type"] for f in r["data"]["all_files"]], [1, 7, 7])
        self.assertIn("baseDocument", r["data"]["keys"])

    def test_files_to_read(self):
        """Читается утверждённый акт (вид 7), не проект и не печатная форма; без вида 7 — вид 6."""
        r = rr.parse_rules_xml(RULES_XML)
        self.assertEqual([f["url"] for f in rr.files_to_read(r["files"])], ["https://zakupki.gov.ru/f/7"])
        six = [{"doc_type": 6, "url": "u6"}, {"doc_type": 2, "url": "u2"}]
        self.assertEqual([f["url"] for f in rr.files_to_read(six)], ["u6"])
        self.assertEqual(rr.files_to_read([{"doc_type": None, "url": "x"}, {"doc_type": 7, "url": "p", "print_form": True}]),
                         [{"doc_type": None, "url": "x"}])

    def test_project_and_mislabelled(self):
        """Проект на обсуждении (без номера, только вид 1 и 2) не утверждён и не читается; утверждённый акт без
        файла вида 7 — читается подписанный приказ под видом 1, но не проект и не пояснительная (стейдж 20.12.2026)."""
        proj = {"base_doc": {"number": None}, "rules_type": 9, "approver": {"inn": "1"},
                "files": [{"doc_type": 1, "file_name": "Проект Приказа.docx", "url": "a"},
                          {"doc_type": 2, "file_name": "Пояснительная.pdf", "url": "b"},
                          {"doc_type": None, "url": "pf", "print_form": True}]}
        self.assertFalse(rr.is_approved(proj))
        self.assertEqual(rr.files_to_read(proj["files"], rr.is_approved(proj)), [])
        self.assertFalse(rr.relevant(proj, {"1"}))
        signed = {"base_doc": {"number": "134-жкх"}, "rules_type": 9, "approver": {"inn": "1"},
                  "files": [{"doc_type": 1, "file_name": "Изм в приказ 54-жкх (окт 2026).doc", "url": "a"},
                            {"doc_type": 2, "file_name": "ПЗ к изм.docx", "url": "b"},
                            {"doc_type": 1, "file_name": "Приказ от 26.11.2026 № 134-жкх.pdf", "url": "c"},
                            {"doc_type": 1, "file_name": "Проект приказа.pdf", "url": "d"},
                            {"doc_type": 8, "file_name": "Пояснительная записка о неразмещении протокола.docx", "url": "e"}]}
        self.assertTrue(rr.relevant(signed, {"1"}))
        self.assertEqual([f["url"] for f in rr.files_to_read(signed["files"], True)], ["a", "c"])

    def test_invalid(self):
        r = rr.parse_rules_xml(INVALID_XML)
        self.assertEqual((r["kind"], r["version"]), ("invalid", 3))
        self.assertEqual(r["invalid"]["reason"], "Акт отменён")

    def test_not_rules(self):
        with self.assertRaises(ValueError):
            rr.parse_rules_xml(b"<export><contract><id>1</id></contract></export>")


class HelpersTest(unittest.TestCase):
    """Фрагменты, учредители, отбор актов, блок запроса."""

    def test_split_chunks(self):
        text = "\n".join(f"{i}. Автомобиль легковой | мощность не более 200 л.с. | цена не более 2,5 млн руб."
                         for i in range(1, 80))
        chunks = rr.split_chunks(text, limit=500)
        self.assertGreater(len(chunks), 5)
        self.assertTrue(all(len(c["text"]) <= 500 for c in chunks))
        self.assertTrue(chunks[0]["point"].startswith("1. Автомобиль"))
        self.assertEqual(len(rr.split_chunks("x" * 1200, limit=500)), 3)

    def test_founders_and_relevant(self):
        prof = {"founders": [{"inn": "4000000001"}, {"inn": "400000000012"}, {"inn": None}]}
        self.assertEqual(rr.founder_inns(prof), ["4000000001"])
        r = rr.parse_rules_xml(RULES_XML)
        self.assertTrue(rr.relevant(r, {"4000000001"}))
        self.assertFalse(rr.relevant(r, {"4000000002"}))
        self.assertFalse(rr.relevant({**r, "rules_type": 5}, {"4000000001"}))

    def test_format_and_context(self):
        rules = [{"registry_num": "R1", "version": 2, "rules_type": 7, "approver_name": "Администрация",
                  "base_doc": {"name": "Перечень", "number": "722", "date": "2026-11-20"}, "document_id": 5}]
        text = rr.format_rules(rules, [{"document_id": 5, "text": "Автомобиль | не более 2,5 млн руб."}])
        self.assertIn("ведомственный перечень", text)
        self.assertIn("№ 722 от 2026-11-20", text)
        self.assertIn("фрагмент: Автомобиль", text)
        block = context_blocks({"regulation": text})
        self.assertIn("Нормирование заказчика (ст. 19 44-ФЗ)", block)


class _Pool:
    """Пул-заглушка: выписка ЕГРЮЛ, акты, ближайшие фрагменты."""

    def __init__(self):
        self.calls = []

    async def fetchrow(self, sql, *args):
        self.calls.append(("fetchrow", args))
        return {"profile": {"founders": [{"inn": "4000000001"}]}}

    async def fetch(self, sql, *args):
        self.calls.append(("fetch", args))
        if "rm_regulation_rules" in sql:
            return [{"id": 1, "registry_num": "R1", "version": 2, "rules_type": 7, "base_doc": '{"number": "722"}',
                     "approver_inn": "4000000001", "approver_name": "Администрация", "published_at": None,
                     "document_id": 5}]
        return [{"document_id": 5, "heading": "1.", "text": "Автомобиль | 2,5 млн", "similarity": 0.8},
                {"document_id": 5, "heading": "2.", "text": "Мебель", "similarity": 0.3}]


class ForRegulationTest(unittest.TestCase):
    """Подбор нормирования к документу: акт учредителя по выписке ЕГРЮЛ, только близкие фрагменты."""

    def test_for_regulation(self):
        from risk_monitoring.law_context import LawContext

        pool = _Pool()
        ctx = LawContext(pool, "emb")
        res = asyncio.run(ctx.for_regulation(10, "4000000099", date(2026, 12, 20), "stage", "docOpusObjectZacupFiles"))
        self.assertEqual(res["rules"], [["R1", 2]])
        self.assertEqual(res["fragments"], 1)
        self.assertIn("Автомобиль", res["text"])
        self.assertNotIn("Мебель", res["text"])
        inns = [a for kind, a in pool.calls if kind == "fetch"][0][0]
        self.assertEqual(inns, ["4000000001", "4000000099"])
        # протокол и другие документы — без нормирования
        self.assertIsNone(asyncio.run(ctx.for_regulation(10, "4000000099", None, "stage", "docProtocolFiles")))


if __name__ == "__main__":
    unittest.main()
