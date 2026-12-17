"""Тесты проверок первичного заключения (knowledge_store.primary_review)."""
import unittest
from datetime import date

from knowledge_store import primary_review as pr


class PrimaryReviewTests(unittest.TestCase):
    """Объективные дефекты заключений закупки и отчётных документов."""

    def test_clean_opinion_has_no_issues(self):
        """Заполненное заключение без нулей и заглушек замечаний не даёт."""
        data = {"documents": "Извещение, проект контракта, обоснование НМЦК", "field2_1_1": 1, "field2_1_2": 1,
                "field3": "", "field4": "На основании представленной документации целесообразно осуществить закупку."}
        self.assertEqual(pr.review_opinion(data), [])

    def test_zero_without_remarks_and_junk(self):
        """«0» при пустых замечаниях, пустой перечень документов и «тест» находятся."""
        data = {"documents": "", "field2_1_1": 0, "field2_1_2_text": "тест", "field3": "", "field4": "____"}
        codes = {i.code for i in pr.review_opinion(data)}
        self.assertEqual(codes, {"EMPTY_DOCS", "JUNK_TEXT", "ZERO_NO_REMARKS", "CONCLUSION_TEMPLATE"})

    def test_report_form(self):
        """Заключение по отчётным документам: нет позиций / позиция без названия."""
        self.assertIn("NO_ITEMS", {i.code for i in pr.review_opinion({"field1_1": "Акт от 01.02.2026 № 5", "field1_3": []})})
        data = {"field1_1": "Акт от 01.02.2026 № 5", "field1_3": [{"name": ""}]}
        self.assertIn("ITEM_NO_NAME", {i.code for i in pr.review_opinion(data)})

    def test_normalize(self):
        """Булевы и строковые значения приводятся к 1/0/2."""
        self.assertEqual([pr.normalize(v) for v in (True, "false", 2, "x", None)], [1, 0, 2, None, None])


class TestExpertsTests(unittest.TestCase):
    """Тестовые пользователи исключаются из обучения."""

    def test_is_test_expert(self):
        """Идентификаторы из настроек (в том числе строкой, как в CSV) — тестовые; остальные и мусор — нет."""
        from scripts.eval_primary_opinion import is_test_expert
        self.assertTrue(is_test_expert("3") and is_test_expert(1638) and is_test_expert("1538") and is_test_expert(1806))
        self.assertFalse(is_test_expert("7"))      # заглушки в профиле, но реальные заключения: оставлен
        self.assertFalse(is_test_expert("1645") or is_test_expert("NULL") or is_test_expert(None))


class FindTestExpertsTests(unittest.TestCase):
    """Поиск тестовых экспертов по косвенным признакам."""

    def test_signals(self):
        """Имя «Тест», заглушки в реквизитах, «Моя работа» и повторяющиеся буквы находятся; обычный эксперт — нет."""
        from scripts.find_test_experts import find_candidates, is_placeholder
        plain = {"id": "10", "role": "expert", "name": "Иванова Анна", "email": "a@mail.ru", "inn": "123456789012", "phone": "79161234567"}
        fake = {"id": "7", "role": "raoExpert", "name": "Кулешова С.", "phone": "71111111111", "inn": "111111111111"}
        named = {"id": "8", "role": "expert", "name": "Тестовый"}
        junk = {"id": "9", "role": "expert", "name": "Ковалёва gggggggggg"}
        got = find_candidates([plain, fake, named, junk, {"id": "1", "role": "expertise", "name": "Тест"}])
        self.assertEqual(got, {"7": ["profile"], "8": ["name"], "9": ["junk-name"]})
        self.assertTrue(is_placeholder("11111111111") and not is_placeholder("79161234567"))

    def test_method_mismatch(self):
        """Иной метод НМЦК — методологическая ошибка; пустое значение, одинаковый метод и отчётные документы — нет."""
        base = {"field2_1_1": 1}
        self.assertEqual(pr.compare_method({**base, "field2_2_2_0": 3}, {**base, "field2_2_2_0": "1"}).code, "METHOD_MISMATCH")
        self.assertIsNone(pr.compare_method({**base, "field2_2_2_0": "1"}, {**base, "field2_2_2_0": 1}))
        self.assertIsNone(pr.compare_method(base, {**base, "field2_2_2_0": 1}))

    def test_report_facts_and_penalty(self):
        """Анкетные факты и суммы неустойки отчётных документов сравниваются отдельно от критериев."""
        base = {"field1_3": [], "field5_0": False, "field5_0_1": False, "field5_1_11": True, "field5_1_4": 241.04, "field5_1_7": "1 288,97",
                "field5_1_10": 3000, "field6_1_4_1": "", "field5_1_8_0": True}
        # одинаковые данные — замечаний нет; служебное поле (автозаполнение) не сравнивается
        self.assertEqual(pr.compare_report_facts(base, {**base, "field5_1_8_0": False}), [])
        # в товарах field5_0_1 — скрытый флаг «заполнить автоматически» (нет маркера формы работ field6_0_0): не сравнивается
        self.assertEqual(pr.compare_report_facts({**base, "field5_0_1": True, "field6_0_1": True}, base), [])
        # в работах/НИР field5_0_1 — «исполнитель — СМП?»: сравнивается, если родитель field5_0 «да» у обоих
        smp = {"field1_3": [], "field6_0_0": "", "field5_0": True, "field5_0_1": True}
        self.assertEqual([i.code for i in pr.compare_report_facts({**smp, "field5_0_1": False}, smp)], ["FACT_MISMATCH"])
        # родитель «нет» у одного заключения: названо только расхождение родителя, зависимый вопрос не сравнивается
        got = pr.compare_report_facts({**smp, "field5_0": False, "field5_0_1": False}, smp)
        self.assertEqual([i.keys for i in got], [["field5_0"]])
        # неверный ответ о требовании субподряда из СМП → FACT_MISMATCH с названием поля
        got = pr.compare_report_facts({**base, "field5_0": True}, base)
        self.assertEqual([i.code for i in got], ["FACT_MISMATCH"])
        self.assertIn("СМП", got[0].message)
        # сумма пеней отличается больше допуска (1 руб.) → PENALTY_MISMATCH; в пределах допуска — нет
        got = pr.compare_report_facts({**base, "field5_1_4": 300}, base)
        self.assertEqual([i.code for i in got], ["PENALTY_MISMATCH"])
        self.assertEqual(pr.compare_report_facts({**base, "field5_1_4": 241.9}, base), [])
        # сумма не заполнена у первичного: так и сказано («не заполнено»), без точки на конце (её снимает build_comment)
        got = pr.compare_report_facts({k: v for k, v in base.items() if k != "field5_1_4"}, base)
        self.assertIn("не заполнено", got[0].message)
        self.assertFalse(got[0].message.endswith("."))
        # сумма заказчика: пусто = 0; работы/НИР хранят суммы под field6_1_*
        self.assertEqual(len(pr.compare_report_facts({**base, "field6_1_4_1": "500,00"}, base)), 1)
        works = {"field1_3": [], "field6_1_11": True, "field6_1_4": 100, "field6_1_7": 0, "field6_1_10": 0}
        self.assertEqual([i.code for i in pr.compare_report_facts({**works, "field6_1_4": 150}, works)], ["PENALTY_MISMATCH"])
        # расчёт не требуется у одного заключения: суммы не сверяются, остаётся только расхождение факта
        got = pr.compare_report_facts({**base, "field5_1_11": False, "field5_1_4": 0}, base)
        self.assertEqual([i.code for i in got], ["FACT_MISMATCH"])
        # закупки и пустые значения — без замечаний
        self.assertEqual(pr.compare_report_facts({"field2_1_1": 1}, {"field2_1_1": 0}), [])
        self.assertEqual(pr.compare_report_facts({"field1_3": [], "field5_0": None}, {"field1_3": [], "field5_0": True}), [])

    def test_issue_penalty(self):
        """Штраф за замечания: только серьёзные, вычет в п. п., оценка снижается лишь у порога и не более чем на ступень."""
        mk = lambda code, sev=pr.MAJOR: pr.Issue(code, sev, "x", [])
        spec = {"thresholds": [71.1, 86.9, 93.2]}
        # без процента или модели штрафа нет
        self.assertEqual(pr.issue_penalty(1.0, [mk("FACT_MISMATCH")], None, spec), (1.0, 0.0, 0))
        self.assertEqual(pr.issue_penalty(None, [mk("FACT_MISMATCH")], 94.0, spec), (None, 0.0, 0))
        # далеко от порога: вычет есть, оценка прежняя
        self.assertEqual(pr.issue_penalty(1.0, [mk("FACT_MISMATCH")], 99.0, spec), (1.0, 3.0, 0))
        # у порога: замечание «добивает» пограничную оценку
        self.assertEqual(pr.issue_penalty(1.0, [mk("FACT_MISMATCH")], 94.0, spec), (0.75, 3.0, 1))
        # мелкие замечания и замечания модели на оценку не влияют
        self.assertEqual(pr.issue_penalty(1.0, [mk("JUNK_TEXT", pr.MINOR), mk("LLM_X", pr.MINOR)], 94.0, spec), (1.0, 0.0, 0))
        # замечания одного кода считаются один раз; сумма вычетов ограничена пределом
        self.assertEqual(pr.issue_penalty(1.0, [mk("FACT_MISMATCH")] * 3, 94.0, spec)[1], 3.0)
        self.assertEqual(pr.issue_penalty(1.0, [mk("FACT_MISMATCH"), mk("PENALTY_MISMATCH")], 94.0, spec)[1], 5.0)
        # не больше одной ступени, даже если процент ушёл через два порога
        self.assertEqual(pr.issue_penalty(1.0, [mk("FACT_MISMATCH")], 84.5, {"thresholds": [80, 82, 84]}), (0.75, 3.0, 1))
        # оценка не повышается
        self.assertEqual(pr.issue_penalty(0.5, [mk("FACT_MISMATCH")], 99.0, spec)[0], 0.5)


if __name__ == "__main__":
    unittest.main()


class KeyRateCheckTest(unittest.TestCase):
    """Калькулятор пеней по ключевой ставке ЦБ (bank_rate, 17.12.2026)."""

    RATES = [(date(2025, 12, 22), 16.0), (date(2026, 2, 16), 15.5), (date(2026, 3, 23), 15.0),
             (date(2026, 4, 27), 14.5), (date(2026, 6, 22), 14.25), (date(2026, 7, 27), 14.0)]

    def calc(self, **kw):
        """Отчётные данные поставки с калькулятором (цена 300 000, исполнено 0, 10 дней, 14 %)."""
        base = {"field1_3": [], "field5_1_11": True, "field5_1_0": 10, "field5_1_1": 14, "field5_1_2": 300000,
                "field5_1_3": "0", "field5_1_4": 1400.0}
        return {**base, **kw}

    def test_ok(self):
        self.assertEqual(pr.check_penalty_calc(self.calc(), self.calc(), self.RATES, date(2026, 9, 1)), [])

    def test_rate_from_delay_period_is_allowed(self):
        # просрочка 60 дней до 01.08.2026 захватывает 14,25 %
        data = self.calc(field5_1_0=60, field5_1_1=14.25, field5_1_4=round(300000 * 0.1425 / 300 * 60, 2))
        self.assertEqual(pr.check_penalty_calc(data, self.calc(), self.RATES, date(2026, 8, 1)), [])

    def test_wrong_rate(self):
        data = self.calc(field5_1_1=16, field5_1_4=1600.0)
        got = pr.check_penalty_calc(data, self.calc(), self.RATES, date(2026, 9, 1))
        self.assertEqual([i.code for i in got], ["KEY_RATE_MISMATCH"])
        # итоговое заключение с той же ставкой — не ошибка первичного
        self.assertEqual(pr.check_penalty_calc(data, data, self.RATES, date(2026, 9, 1)), [])

    def test_formula(self):
        got = pr.check_penalty_calc(self.calc(field5_1_4=2000), self.calc(), self.RATES, date(2026, 9, 1))
        self.assertEqual([i.code for i in got], ["PENALTY_FORMULA"])
        self.assertEqual(got[0].severity, pr.MINOR)

    def test_not_required_or_no_rates(self):
        self.assertEqual(pr.check_penalty_calc(self.calc(field5_1_11=False, field5_1_4=5), self.calc(),
                                               self.RATES, date(2026, 9, 1)), [])
        self.assertEqual(pr.check_penalty_calc(self.calc(field5_1_1=16, field5_1_4=1600.0), self.calc(), [], None), [])

    def test_parse_rates(self):
        from conclusion.primary_review_pipeline import parse_key_rates

        rows = [{"rate": "14.25", "updateDate": "2026-06-22"}, {"rate": None, "updateDate": "2026-07-27"}]
        self.assertEqual(parse_key_rates(rows), [(date(2026, 6, 22), 14.25)])
