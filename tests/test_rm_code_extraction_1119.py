"""Извлечение данных файлов РМ (19.11.2026): XML и платёжки — кодом, профиль полей по типу."""
import asyncio
import unittest
from unittest import mock

from configs import settings
from risk_monitoring import code_extraction as ce

# XML контракта ЕИС, прочитанный FileReader.read_xml_file («тег: значение»)
EIS_XML = """regNum: 1772401234525000123
number: 0373100029526000099
signDate: 2026-11-10
contractSubject: Поставка медицинских изделий для нужд учреждения
price: 1250000.50
startDate: 2026-11-10
endDate: 2026-12-31
fullName: ГОСУДАРСТВЕННОЕ БЮДЖЕТНОЕ УЧРЕЖДЕНИЕ ЗДРАВООХРАНЕНИЯ «БОЛЬНИЦА № 1»
INN: 7707083893
KPP: 770701001
fullName: ООО «Поставщик»
INN: 7736050003
KPP: 773601001
name: Шприц одноразовый
price: 12.30
number: 2
"""

PAYMENT = """ПЛАТЕЖНОЕ ПОРУЧЕНИЕ № 123
10.11.2026
Сумма 2076618-96
ИНН 7707083893
ГБУЗ Больница
ИНН 7736050003
ООО Поставщик
Оплата по контракту № 0373100029526000099 от 10.11.2026
"""


class ParseXmlTest(unittest.TestCase):
    """Реквизиты XML ЕИС кодом: первое вхождение — шапка документа."""

    def test_eis_contract(self):
        """Номер, реестровый номер, цена (не цена позиции), даты, срок, предмет, стороны с КПП."""
        raw = ce.parse_xml(EIS_XML)
        self.assertEqual(raw["contract_number"]["value"], "0373100029526000099")
        # общий тег price (у позиций, этапов) — не цена контракта (30.11.2026: ложный DOC-009)
        self.assertFalse([f for f in raw["finances"] if f["kind"] == "contract_price"])
        raw2 = ce.parse_xml(EIS_XML.replace("price: 1250000.50", "contractPrice: 1250000.50") + "amount: 375000\n")
        self.assertEqual([f["value"] for f in raw2["finances"] if f["kind"] == "contract_price"], [1250000.5])
        self.assertEqual({d["kind"]: d["value"] for d in raw["dates"]},
                         {"signing": "2026-11-10", "contract_start": "2026-11-10", "contract_end": "2026-12-31"})
        self.assertEqual(raw["planned_timeline"]["end_date"], "2026-12-31")
        self.assertIn("медицинских", raw["procurement_subject"]["description"])
        self.assertEqual([(o["inn"], o["kpp"]) for o in raw["organizations"]],
                         [("7707083893", "770701001"), ("7736050003", "773601001")])
        self.assertTrue(raw["organizations"][1]["name"].startswith("ООО"))
        self.assertTrue(any("Реестровый номер" in o["value"] for o in raw["other_data"]))

    def test_not_xml(self):
        """Обычный текст — не XML."""
        self.assertIsNone(ce.parse_xml("Контракт № 1\nНастоящий контракт заключён …\nСтороны договорились …"))
        self.assertFalse(ce.is_flat_xml("Контракт.pdf", EIS_XML))
        self.assertTrue(ce.is_flat_xml("Электронный контракт.xml", EIS_XML))

    def test_number_without_regnum(self):
        """Без реестрового номера общий тег number не принимается за номер контракта."""
        raw = ce.parse_xml("\n".join(["number: 15", "name: Позиция", "quantity: 3", "price: 100", "unit: шт"]))
        self.assertIsNone(raw)

    def test_merge_with_model(self):
        """Код поверх ответа модели: номер и цена из XML, описание модели сохраняется; без модели — шаблон."""
        model = {"readability": {"status": "allow"}, "raw_data": {"summary": "Контракт на поставку.", "finances": []}}
        out = ce.xml_extraction(model, ce.parse_xml(EIS_XML), "Электронный контракт.xml")
        self.assertEqual(out["source"], "xml_code")
        self.assertEqual(out["raw_data"]["summary"], "Контракт на поставку.")
        self.assertEqual(out["raw_data"]["contract_number"]["value"], "0373100029526000099")
        alone = ce.xml_extraction(None, ce.parse_xml(EIS_XML), "Электронный контракт.xml")
        self.assertIn("№ 0373100029526000099", alone["raw_data"]["summary"])
        self.assertEqual(alone["readability"]["status"], "allow")


class PaymentTest(unittest.TestCase):
    """Платёжное поручение — без модели."""

    def test_payment(self):
        """Номер, дата, сумма разобраны — результат кодом."""
        out = ce.payment_extraction(PAYMENT, "пп 123.pdf")
        self.assertEqual(out["source"], "payment_code")
        self.assertTrue(any(f["value"] == 2076618.96 for f in out["raw_data"]["finances"]))
        self.assertIsNone(ce.payment_extraction("Акт сдачи-приёмки работ", "акт.pdf"))


class ExtractTest(unittest.TestCase):
    """AIFileAnalyzer._extract: профиль, XML — только первые блоки модели, платёжка — без модели, кэш."""

    def _fa(self):
        """Анализатор с подменой модели и кэша."""
        from tests.stubs import stubbed_import

        ctx = stubbed_import("risk_monitoring.ai_file_analyzer")
        m = ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)
        fa = m.AIFileAnalyzer.__new__(m.AIFileAnalyzer)
        fa.versions = {"data_extraction": "v1"}
        fa.recompute = False
        fa.extraction_model = "m"
        calls, saved, cache = [], [], {}

        class Extractor:
            """Модель извлечения: запоминает блоки и профиль."""

            async def extract_data_from_document(self, chunks, filename, profile=None, hint="", **kw):
                """Ответ модели."""
                calls.append({"chunks": list(chunks), "profile": profile, "hint": hint})
                return {"readability": {"status": "allow"}, "raw_data": {"summary": "из модели"}}

        class Repo:
            """Кэш ai_document_analysis в памяти."""

            async def get_analysis(self, doc, kind, version, model):
                """Чтение."""
                return cache.get((doc, kind, version))

            async def save_analysis(self, doc, kind, version, model, result, compact, conf):
                """Запись."""
                saved.append(version)
                cache[(doc, kind, version)] = {"result": result}

        fa.extractor, fa.repo = Extractor(), Repo()
        return fa, calls, saved, cache

    def _run(self, fa, *a, **kw):
        """Вызов _extract с включёнными профилями и кодом."""
        with mock.patch.object(settings, "RM_EXTRACTION_PROFILES", True), \
                mock.patch.object(settings, "RM_CODE_EXTRACTION", True), \
                mock.patch.object(settings, "RM_XML_MODEL_CHUNKS", 1):
            return asyncio.run(fa._extract(*a, **kw))

    def test_profile(self):
        """Допсоглашение: профиль supplement, подсказка модели, версия кэша с профилем."""
        fa, calls, saved, _ = self._fa()
        res, meta = self._run(fa, 1, ["текст"], "текст", "ДС 2.docx", 1, None, "docDopConsentContractFiles",
                              "Дополнительное соглашение")
        self.assertEqual(calls[0]["profile"], "supplement")
        self.assertIn("Заполняй только поля", calls[0]["hint"])
        self.assertEqual(saved, ["v1:p=supplement"])
        self.assertEqual((meta["source"], meta["profile"]), ("model", "supplement"))

    def test_full_schema_cache_reused(self):
        """Результат полной схемы в кэше годится для профиля — без запроса к модели."""
        fa, calls, saved, cache = self._fa()
        cache[(1, "data_extraction", "v1")] = {"result": {"raw_data": {"summary": "полная схема"}}}
        res, _ = self._run(fa, 1, ["текст"], "текст", "ДС.docx", 1, None, "docDopConsentContractFiles", "ДС")
        self.assertEqual(res["raw_data"]["summary"], "полная схема")
        self.assertEqual(calls, [])

    def test_xml_first_chunk_only(self):
        """XML: модели — первый блок из трёх, реквизиты — кодом."""
        fa, calls, saved, _ = self._fa()
        res, meta = self._run(fa, 2, [EIS_XML, "b2", "b3"], EIS_XML, "Электронный контракт.xml", 1, None,
                              "docContractPostTovarFiles", "Контракт")
        self.assertEqual(calls[0]["chunks"], [EIS_XML])
        self.assertEqual((meta["source"], meta["model_chunks"], meta["chunks"]), ("xml_code", 1, 3))
        self.assertEqual(res["raw_data"]["contract_number"]["value"], "0373100029526000099")
        self.assertEqual(saved, ["v1:p=contract:xml1"])

    def test_payment_without_model(self):
        """Платёжка — без модели."""
        fa, calls, _, _ = self._fa()
        res, meta = self._run(fa, 3, [PAYMENT], PAYMENT, "пп 123.pdf", 1, None, "docDopMaterialsFiles", "Прочее")
        self.assertEqual(calls, [])
        self.assertEqual(meta["source"], "payment_code")

    def test_switch_off(self):
        """Выключено — полная схема всех блоков, версия кэша прежняя."""
        fa, calls, saved, _ = self._fa()
        with mock.patch.object(settings, "RM_EXTRACTION_PROFILES", False), \
                mock.patch.object(settings, "RM_CODE_EXTRACTION", False):
            res, meta = asyncio.run(fa._extract(4, [EIS_XML, "b2"], EIS_XML, "Электронный контракт.xml", 1, None))
        self.assertEqual((calls[0]["profile"], len(calls[0]["chunks"])), (None, 2))
        self.assertEqual(saved, ["v1"])


if __name__ == "__main__":
    unittest.main()


class LegacyXmlPriceTest(unittest.TestCase):
    """Сверка с ЕИС не берёт «цены контракта», записанные прежним разбором XML по тегам price / amount."""

    def test_consistency(self):
        """Старые контексты «(XML: price)» / «(XML: amount)» — без DOC-009; однозначный тег — со сверкой."""
        from risk_monitoring import contract_package as cp

        p = {"contract_price": 74969666.67, "stage": "execution"}
        legacy = {"id": 1, "file_name": "Электронный контракт.xml", "detected_type": "docContractDoWorkFiles",
                  "finances": [{"value": 2500000.0, "context": "Цена контракта (XML: price)"},
                               {"value": 22490900.0, "context": "Цена контракта (XML: amount)"}]}
        self.assertEqual(cp.consistency(p, [legacy]), [])
        new = dict(legacy, finances=[{"value": 2500000.0, "context": "Цена контракта (XML: contractprice)"}])
        self.assertEqual(len(cp.consistency(p, [new])), 1)


class CpElectronicContractTest(unittest.TestCase):
    """«Электронный контракт.xml» (cpElectronicContract, закупка 0373100111326000004; контактные данные заменены):
    цена — из contractPriceInfo, а не первой позиции или обеспечения; срок — контракта, а не этапа; regNum заказчика —
    не реестровый номер; руководитель (ИНН физлица) — не сторона."""

    def _flat(self):
        """Текст, как его даёт FileReader.read_xml_file: «тег: значение» по концам элементов."""
        import os
        import xml.etree.ElementTree as ET

        path = os.path.join(os.path.dirname(__file__), "data", "rm_cp_electronic_contract.xml")
        lines = []
        for _, el in ET.iterparse(path, events=("end",)):
            text = (el.text or "").strip()
            if text:
                lines.append(f"{el.tag.split('}')[-1]}: {text}")
        return "\n".join(lines)

    def test_parse(self):
        """Цена 74 969 666,67; срок до 25.01.2027 без даты начала этапа II; стороны — заказчик и исполнитель."""
        from risk_monitoring import contract_package as cp

        raw = ce.parse_xml(self._flat())
        prices = [f["value"] for f in raw["finances"] if f["kind"] == "contract_price"]
        self.assertEqual(prices, [74969666.67])
        dates = {d["kind"]: d["value"] for d in raw["dates"]}
        self.assertEqual(dates.get("contract_end"), "2027-01-25")
        self.assertNotIn("contract_start", dates)                   # 2026-08-03 — начало этапа II
        self.assertEqual(raw["contract_number"]["value"], "06-ОК/Б-2026")
        self.assertFalse(any(str(o.get("value")).endswith(": 03731001113") for o in raw["other_data"]))
        self.assertEqual([o["inn"] for o in raw["organizations"]], ["7704097513", "7725649444"])
        # сверка с ЕИС: расхождения нет
        f = {"id": 1, "file_name": "Электронный контракт.xml", "detected_type": "docContractDoWorkFiles",
             "finances": raw["finances"]}
        self.assertEqual(cp.consistency({"contract_price": 74969666.67, "stage": "execution"}, [f]), [])


class ModifiedContractConsistencyTest(unittest.TestCase):
    """02.12.2026: цена контракта после доп. соглашений не сверяется с документом в первоначальной редакции."""

    def test_modified_skipped(self):
        """Изменённый контракт (карточка или событие CON-004) — без DOC-009; неизменённый — расхождение есть."""
        from risk_monitoring import contract_package as cp

        files = [{"id": 1, "file_name": "Электронный контракт.xml", "detected_type": "docContractPostTovarFiles",
                  "finances": [{"kind": "contract_price", "value": 148122.4,
                                "context": "Цена контракта (XML: contractPriceInfo)"}]}]
        p = {"contract_price": 162934.64, "nmck": None, "stage": "execution", "modification": None}
        self.assertEqual(len(cp.consistency(p, files)), 1)
        self.assertEqual(cp.consistency(p, files, modified=True), [])
        self.assertTrue(cp.contract_modified({"modification": {"code": "012"}}))
        self.assertTrue(cp.contract_modified({}, [{"event": '{"code": "CON-004"}'}]))
        self.assertFalse(cp.contract_modified({}, [{"event": '{"code": "CON-001"}'}]))


class OtherContractConsistencyTest(unittest.TestCase):
    """02.12.2026, закупка 321: документ расторгнутого первого контракта не сверяется с ценой второго."""

    def test_other_contract_skipped(self):
        """Файл XML первого контракта — без DOC-009; файл XML текущего контракта — расхождение есть."""
        from risk_monitoring import contract_package as cp

        def f(fid, xml_id, value):
            return {"id": fid, "file_name": "Электронный контракт.xml", "detected_type": "docContractDoWorkFiles",
                    "xml_source_id": xml_id,
                    "finances": [{"kind": "contract_price", "value": value,
                                  "context": "Цена контракта (XML: contractPriceInfo)"}]}

        files = [f(255895, 10, 4417443.0), f(765968, 20, 5000000.0)]
        xmls = [{"id": 10, "contract_number": "1770409751326000005"},
                {"id": 20, "contract_number": "1770409751326000023"}]
        p = {"contract_price": 5144364, "nmck": None, "stage": "terminated", "modification": None,
             "contract_number": "1770409751326000023"}
        other = cp.other_contract_files(p, files, xmls)
        self.assertEqual(other, {255895})
        out = cp.consistency(p, files, other_contract=other)
        self.assertEqual([d["file_id"] for c in out for d in c["documents"]], [765968])
