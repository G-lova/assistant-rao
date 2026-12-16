"""Выписки ЕГРЮЛ (10.12.2026): разбор текста выписки, отметки, связи, кандидаты, связи в профиле организации.
Данные вымышленные (ИНН, ФИО и адреса придуманы)."""
import json
import types
import unittest
from datetime import date, datetime, timedelta, timezone

from configs import settings
from risk_monitoring import egrul, org_profile

# фрагмент выписки ООО в раскладке pdftotext -layout выписки с egrul.nalog.ru (по образцу выписок 10.12.2026):
# номер и показатель через один пробел, значение — правая колонка, переносы — строки без номера, ФИО — три строки
# одного пункта, учредители нумеруются отдельными строками «1», «2», колонтитулы страниц. Данные вымышленные.
EXTRACT = """
№ п/п             Наименование показателя                   Значение показателя
                                        Наименование
   1      Полное наименование на русском языке   ОБЩЕСТВО С ОГРАНИЧЕННОЙ
                                                 ОТВЕТСТВЕННОСТЬЮ "АЛЬФА"
                               Место нахождения и адрес юридического лица
   5      Адрес юридического лица                                123456,
                                                                 Г.МОСКВА,
                                                                 УЛ. ЛЕСНАЯ,
                                                                 Д. 1,
                                                                 ПОМЕЩ. 5
   6      ГРН и дата внесения в ЕГРЮЛ записи,                    1027700000000
          содержащей указанные сведения                          01.02.2020
                                          Адрес электронной почты
   8      E-mail                                         INFO@EXAMPLE.RU

Выписка из ЕГРЮЛ
10.12.2026 14:12                                  ОГРН 1207700000000                      Страница 1 из 9
                                 Сведения о регистрации
  10    Способ образования                      Создание юридического лица
  11    ОГРН                                    1207700000000
  12    Дата присвоения ОГРН                    01.02.2020
 Сведения о лице, имеющем право без доверенности действовать от имени юридического
                                        лица
  20 ГРН и дата внесения в ЕГРЮЛ сведений о 2207700000001
      данном лице                            01.02.2020
  21    Фамилия                                    ПЕТРОВ
        Имя                                        ПЁТР
        Отчество                                   ПЕТРОВИЧ
  22    ИНН                                        770000000101
  24    Должность                                  ГЕНЕРАЛЬНЫЙ
                                                   ДИРЕКТОР
                 Сведения об участниках / учредителях юридического лица
                                          1
  29 ГРН и дата внесения в ЕГРЮЛ сведений о 2207700000001
      данном лице                            01.02.2020
  30    Фамилия                                    СИДОРОВ
        Имя                                        СИДОР
        Отчество                                   СИДОРОВИЧ
  31    ИНН                                        770000000202
  32    Номинальная стоимость доли (в рублях)      5000
  33    Размер доли (в процентах)                  50
                                          2
  34 ГРН и дата внесения в ЕГРЮЛ сведений о 2207700000001
      данном лице                            01.02.2020
  35    ОГРН                                       1027700000001
  36    ИНН                                        7700000003
  37    Полное наименование                        ОБЩЕСТВО С ОГРАНИЧЕННОЙ
                                                   ОТВЕТСТВЕННОСТЬЮ "БЕТА"
  38    Размер доли (в процентах)                  50
                            Сведения об учете в налоговом органе
  39    ИНН юридического лица                     7700000001
  Сведения о видах экономической деятельности по Общероссийскому классификатору
                          видов экономической деятельности
                       Сведения об основном виде деятельности
                              ОКВЭД ОК 029-2014 (КДЕС Ред. 2)
  40 Код и наименование вида деятельности     46.69 Торговля оптовая прочими
                                              машинами и оборудованием
  Сведения о записях, внесенных в Единый государственный реестр юридических лиц
                                       1
  50 Причина внесения записи в ЕГРЮЛ      Внесение сведений о недостоверности
                                          сведений о юридическом лице
"""


class ParseTest(unittest.TestCase):
    def test_parse(self):
        p = egrul.parse_extract(EXTRACT, {"r": "01.02.2020"})
        self.assertTrue(p["parsed"])
        self.assertEqual(p["director"], {"fio": "ПЕТРОВ ПЁТР ПЕТРОВИЧ", "inn": "770000000101",
                                         "position": "ГЕНЕРАЛЬНЫЙ ДИРЕКТОР"})
        self.assertEqual([f["inn"] for f in p["founders"]], ["770000000202", "7700000003"])
        self.assertEqual(p["founders"][0]["name"], "СИДОРОВ СИДОР СИДОРОВИЧ")
        self.assertEqual(p["founders"][0]["share_pct"], 50.0)
        self.assertEqual(p["founders"][1]["name"], 'ОБЩЕСТВО С ОГРАНИЧЕННОЙ ОТВЕТСТВЕННОСТЬЮ "БЕТА"')
        self.assertFalse(p["founders"][1]["public"])
        # пометка физлица (16.12.2026): ФИО → person, организация → нет
        self.assertEqual([f["person"] for f in p["founders"]], [True, False])
        self.assertEqual(p["parser"], egrul.PARSER_VERSION)
        self.assertEqual(p["address"], "123456, Г.МОСКВА, УЛ. ЛЕСНАЯ, Д. 1, ПОМЕЩ. 5")   # без e-mail
        self.assertEqual(p["address_key"], "г москва ул лесная д 1")                       # без индекса и помещения
        self.assertEqual(p["okved_main"], "46.69 Торговля оптовая прочими машинами и оборудованием")
        self.assertEqual(p["reg_date"], "2020-02-01")
        self.assertEqual(p["status"], "active")
        self.assertEqual(p["unreliable"], [])          # «недостоверность» в истории записей — не действующая отметка

    def test_public_founder(self):
        """Учредитель — Российская Федерация (через министерство) или федеральная служба: публичный, не связь."""
        text = """
                 Сведения об участниках / учредителях юридического лица
  29    Участник / учредитель                   Российская Федерация
        Сведения об органе государственной власти, органе местного самоуправления,
        юридическом лице, который выступает от имени участника / учредителя
  33    ИНН                                       9700000001
  34    Полное наименование                       МИНИСТЕРСТВО ТЕСТА
"""
        p = egrul.parse_extract(text)
        self.assertEqual(p["founders"], [{"name": "Российская Федерация", "inn": None, "share_pct": None,
                                          "public": True, "person": False}])
        other = {**_prof([("Российская Федерация", None)]), "founders": p["founders"]}
        self.assertEqual(egrul.link({**p, "inn": "1"}, {**other, "inn": "2"}), [])

    def test_source_data_fallback(self):
        """Без текста PDF — руководитель и дата регистрации из кратких реквизитов ФНС; прекращение — по ``e``."""
        p = egrul.parse_extract("", {"g": "ГЕНЕРАЛЬНЫЙ ДИРЕКТОР: Иванов Иван Иванович", "r": "05.01.2026",
                                     "e": "01.12.2026"})
        self.assertFalse(p["parsed"])
        self.assertEqual(p["director"]["fio"], "ИВАНОВ ИВАН ИВАНОВИЧ")
        self.assertEqual(p["status"], "terminated")
        fl = egrul.flags(p, on=date(2026, 12, 10))
        self.assertIn("зарегистрирована 11 мес. назад", fl)
        self.assertIn("деятельность прекращена", fl)

    def test_unreliable(self):
        text = EXTRACT.replace("   6      ГРН и дата внесения в ЕГРЮЛ записи,                    1027700000000",
                               "   6      Сведения о недостоверности адреса                      Сведения недостоверны")
        self.assertEqual(egrul.parse_extract(text)["unreliable"], ["адрес"])


def _prof(founders=(), director=None, address=None):
    return {"founders": [{"name": n, "inn": i, "share_pct": None, "public": False} for n, i in founders],
            "director": {"fio": director, "inn": None, "position": None} if director else None,
            "address_key": egrul.norm_address(address)}


class LinksTest(unittest.TestCase):
    def test_links(self):
        profiles = {"7700000001": _prof([("СИДОРОВ", "770000000202")], "ПЕТРОВ П П", "Москва, ул. Лесная, 1, оф. 3"),
                    "7700000002": _prof([("СИДОРОВ", "770000000202")], "ИВАНОВ И И", "Москва, ул. Лесная, 1, оф. 7"),
                    "7700000003": _prof([], "ПЕТРОВ П П", "Тверь")}
        found = egrul.links(["7700000001", "7700000002", "7700000003", "7700000009"], profiles)
        kinds = {tuple(f["inns"]): {x["kind"] for x in f["links"]} for f in found}
        self.assertEqual(kinds[("7700000001", "7700000002")], {"common_founder", "common_address"})
        self.assertEqual(kinds[("7700000001", "7700000003")], {"common_director"})
        self.assertNotIn(("7700000002", "7700000003"), kinds)
        self.assertTrue(egrul.strong(found))
        only_addr = egrul.links(["a", "b"], {"a": _prof(address="Тверь, Пушкина 1"),
                                             "b": _prof(address="Тверь, Пушкина 1")})
        self.assertFalse(egrul.strong(only_addr))

    def test_is_founder(self):
        found = egrul.link({**_prof([("ООО Б", "7700000002")]), "inn": "7700000001"},
                           {**_prof(), "inn": "7700000002"})
        self.assertEqual(found, [{"kind": "is_founder", "value": "7700000002"}])

    def test_is_due(self):
        now = datetime(2026, 12, 10, tzinfo=timezone.utc)
        self.assertTrue(egrul.is_due(None, 90, now))
        self.assertFalse(egrul.is_due({"extract_id": 1, "requested_at": now - timedelta(days=10)}, 90, now))
        self.assertTrue(egrul.is_due({"extract_id": 1, "requested_at": now - timedelta(days=91)}, 90, now))


class CandidatesTest(unittest.TestCase):
    def test_order_and_filter(self):
        orgs = [
            {"organisation": {"inn": "7700000010"},
             "customer": {"risks": [{"rule_id": "BEH-006"}], "top_suppliers": [{"inn": "7700000005"}],
                          "collusion": {"rotation": [{"winners": [{"inn": "7700000001"}, {"inn": "770000000101"}]}]}}},
            {"organisation": {"inn": "7700000002"},
             "supplier": {"collusion": {"evasion_pairs": [{"evaded_inn": "7700000003"}]}}},
        ]
        got = [i for i, _ in egrul.candidates(orgs)]
        # ИП (12 цифр) не запрашиваются; ротация → пары → заказчик и поставщик
        self.assertEqual(got, ["7700000001", "7700000002", "7700000003", "7700000010", "7700000005"])


S = types.SimpleNamespace(**{k: getattr(settings, k) for k in dir(settings) if k.isupper()})


def _c(i, inn, day):
    return {"id": i, "number": str(i), "supplier_inn": inn, "supplier_name": f"П{inn[-1]}", "okpd2_code": "26.20",
            "date_public": day, "win_discount_pct": 1.0, "method_code": "EAB20", "method": "Электронный аукцион",
            "collusion": None, "mod_reason_code": None, "customer_inn": "7700000010", "price": 100}


class OrgLinksTest(unittest.TestCase):
    def test_rotation_linked(self):
        """Победители ротации с общим учредителем → NET-004 «связанные победители» (на калибровке — в signals)."""
        inns = ["7700000001", "7700000002", "7700000003"] * 2
        rows = [_c(i, inn, f"2026-0{i + 1}-01") for i, inn in enumerate(inns)]
        profiles = {"7700000001": _prof([("СИДОРОВ", "770000000202")]),
                    "7700000002": _prof([("СИДОРОВ", "770000000202")])}
        out = org_profile._collusion("customer", rows, S, profiles, "7700000010")
        codes = [r["rule_id"] for r in out["block"]["signals"]]
        self.assertEqual(codes, ["BEH-005", "NET-004"])
        self.assertEqual(out["block"]["rotation"][0]["links"][0]["inns"], ["7700000001", "7700000002"])
        self.assertEqual(out["risks"], [])

    def test_customer_supplier(self):
        """Руководитель заказчика — учредитель поставщика → NET-001."""
        profiles = {"7700000010": _prof([], "ПЕТРОВ П П"), "7700000005": _prof([("ПЕТРОВ П П", None)])}
        out = org_profile._collusion("customer", [], S, profiles, "7700000010",
                                     [{"inn": "7700000005", "name": "ООО Пять"}])
        self.assertEqual([r["rule_id"] for r in out["block"]["signals"]], ["NET-001"])
        self.assertIn("ООО Пять", out["block"]["signals"][0]["description"])

    def test_supplier_pair_and_flags(self):
        ev = {"admitted": 2, "drop_pct": 5, "cover": False, "evaded_inn": "7700000009"}
        rows = [{**_c(i, "7700000001", "2026-01-01"), "collusion": json.dumps(ev)} for i in range(2)]
        profiles = {"7700000001": {**_prof([], "ПЕТРОВ П П"), "reg_date": "2026-06-01", "status": "active",
                                   "unreliable": []},
                    "7700000009": _prof([("ПЕТРОВ П П", None)])}
        out = org_profile._collusion("supplier", rows, S, profiles, "7700000001")
        risk = out["block"]["signals"][0]
        self.assertEqual(risk["rule_id"], "NET-003")
        self.assertIn("связаны", risk["description"])
        self.assertTrue(any(f.startswith("зарегистрирована") for f in out["block"]["egrul_flags"]))

    def test_without_egrul_unchanged(self):
        out = org_profile._collusion("supplier", [], S)
        self.assertNotIn("egrul_flags", out["block"])




class ClientTokenTest(unittest.TestCase):
    """14.12.2026: у выписок свой ключ EGRUL_API_TOKEN; без него — общий токен API анализа."""

    def _client(self, token):
        import os
        from unittest import mock

        cfg = {"url": "https://rao.example/api/risk-monitoring/ai-analysis",
               "headers": {"Authorization": "Bearer COMMON", "Content-Type": "application/json"}}
        env = {"EGRUL_API_TOKEN": token} if token else {}
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch("configs.config.Config.get_risk_api_config", return_value=cfg):
            if not token:
                os.environ.pop("EGRUL_API_TOKEN", None)
            return egrul.EgrulClient(None, "stage")

    def test_own_token(self):
        c = self._client("EGRUL")
        self.assertEqual(c.headers["Authorization"], "Bearer EGRUL")
        self.assertEqual(c.base, "https://rao.example/api/risk-monitoring")
        self.assertNotIn("Content-Type", c.headers)

    def test_fallback(self):
        self.assertEqual(self._client(None).headers["Authorization"], "Bearer COMMON")


class NewerAvailableTest(unittest.TestCase):
    """Новая выписка во внешней системе подхватывается без запроса в ФНС (15.12.2026)."""

    def test_rules(self):
        from risk_monitoring import egrul as eg

        self.assertFalse(eg.newer_available({"extract_id": 4}, None))
        self.assertTrue(eg.newer_available(None, {"id": 4}))
        self.assertFalse(eg.newer_available({"extract_id": 4, "profile": {"parsed": True,
                                                                          "parser": eg.PARSER_VERSION}}, {"id": 4}))
        self.assertTrue(eg.newer_available({"extract_id": 1, "profile": {"parsed": False}}, {"id": 4}))
        self.assertTrue(eg.newer_available({"extract_id": 1, "profile": {"parsed": True}}, {"id": 4}))
        self.assertFalse(eg.newer_available({"extract_id": 5, "profile": {"parsed": True}}, {"id": 4}))
        # та же выписка, разобранная старой версией, — разобрать заново; текущей версией — нет
        self.assertTrue(eg.newer_available({"extract_id": 4, "profile": {"parsed": True}}, {"id": 4}))
        self.assertFalse(eg.newer_available({"extract_id": 4, "profile": {"parsed": True,
                                                                          "parser": eg.PARSER_VERSION}}, {"id": 4}))
        self.assertFalse(eg.newer_available({"extract_id": 4, "profile": {"parsed": False}}, {"id": 4}))


class PersonMaskTest(unittest.TestCase):
    """ФИО и ИНН физлиц не попадают в связи, текст связи и описание риска (16.12.2026, ответ 4б по ТЗ)."""

    def test_mask(self):
        from risk_monitoring import egrul as eg

        # обезличенные данные: физлицо-учредитель и руководитель, учредитель-организация, общий адрес
        a = {"inn": "7700000001", "address_key": "г москва ул тестовая д 1",
             "director": {"fio": "ТЕСТОВ ТЕСТ ТЕСТОВИЧ", "inn": "770000000011"},
             "founders": [{"inn": "770000000022", "name": "ПРИМЕРОВ П П", "public": False},
                          {"inn": "7700000099", "name": "ООО ХОЛДИНГ", "public": False}]}
        b = {"inn": "7700000002", "address_key": "г москва ул тестовая д 1",
             "director": {"fio": "ТЕСТОВ ТЕСТ ТЕСТОВИЧ", "inn": "770000000011"},
             "founders": [{"inn": "770000000022", "name": "ПРИМЕРОВ П П", "public": False},
                          {"inn": "7700000099", "name": "ООО ХОЛДИНГ", "public": False}]}
        found = eg.link(a, b)
        text = repr(found) + eg.links(["7700000001", "7700000002"],
                                      {"7700000001": a, "7700000002": b})[0]["text"]
        for pd in ("ТЕСТОВ", "ПРИМЕРОВ", "770000000011", "770000000022"):
            self.assertNotIn(pd, text)
        kinds = {(x["kind"], x["value"]) for x in found}
        self.assertIn(("common_founder", "7700000099"), kinds)        # организация остаётся
        self.assertIn(("common_founder", eg.PERSON_LABEL), kinds)
        self.assertIn(("common_director", eg.PERSON_LABEL), kinds)
        self.assertIn(("common_address", "г москва ул тестовая д 1"), kinds)
        self.assertEqual(len(found), len(kinds))                       # повторы после замены схлопнуты
        self.assertTrue(eg.strong([{"links": found}]))
        # пометка person из разбора важнее догадки по ИНН: иностранная организация без ИНН — не физлицо
        c = {"inn": "7700000003", "founders": [{"inn": None, "name": "FOREIGN LTD", "public": False, "person": False}]}
        d = {"inn": "7700000004", "founders": [{"inn": None, "name": "FOREIGN LTD", "public": False, "person": False}]}
        self.assertEqual(eg.link(c, d), [{"kind": "common_founder", "value": "FOREIGN LTD"}])


class RetryDueTest(unittest.TestCase):
    """Неудачный запрос выписки повторяется через EGRUL_RETRY_DAYS, а не через 90 дней (16.12.2026)."""

    def test_retry(self):
        from datetime import datetime, timezone
        from risk_monitoring import egrul as eg

        now = datetime(2026, 12, 16, tzinfo=timezone.utc)
        failed = {"extract_id": None, "requested_at": datetime(2026, 12, 14, tzinfo=timezone.utc), "error": "401"}
        ok = {"extract_id": 9, "requested_at": datetime(2026, 12, 14, tzinfo=timezone.utc)}
        self.assertTrue(eg.is_due(failed, 90, now=now))
        self.assertFalse(eg.is_due(failed, 90, now=now, retry_days=3))
        self.assertFalse(eg.is_due(ok, 90, now=now))


class DependentsTest(unittest.TestCase):
    """Какие организации пересчитать после новых выписок (16.12.2026)."""

    def test_dependents(self):
        from risk_monitoring import egrul as eg

        orgs = [
            (1, {"organisation": {"inn": "7700000001"}}),                                   # сама организация
            (2, {"organisation": {"inn": "7700000002"},                                      # заказчик ротации
                 "customer": {"collusion": {"rotation": [{"winners": [{"inn": "7700000001"}]}]}}}),
            (3, {"organisation": {"inn": "7700000003"},                                      # крупнейший поставщик
                 "customer": {"top_suppliers": [{"inn": "7700000001"}]}}),
            (4, {"organisation": {"inn": "7700000004"},                                      # пара «уклонился»
                 "supplier": {"collusion": {"evasion_pairs": [{"evaded_inn": "7700000001"}]}}}),
            (5, {"organisation": {"inn": "7700000005"}, "customer": {"top_suppliers": [{}]}}),  # не связана
            (6, None),
        ]
        self.assertEqual(eg.dependents(orgs, ["7700000001"]), [1, 2, 3, 4])
        self.assertEqual(eg.dependents(orgs, []), [])


class SettingsTest(unittest.TestCase):
    """Ночная задача ЕГРЮЛ — до ежедневного прогона, с небольшим лимитом (CAPTCHA ФНС)."""

    def test_nightly(self):
        from configs import settings

        self.assertLess(settings.EGRUL_NIGHTLY_HOUR, 5)
        self.assertLessEqual(settings.EGRUL_NIGHTLY_LIMIT, 50)
        self.assertTrue(settings.EGRUL_RECALC_ORGS)


if __name__ == "__main__":
    unittest.main()
