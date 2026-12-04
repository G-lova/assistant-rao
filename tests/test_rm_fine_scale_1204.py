"""Штраф по шкале ПП РФ № 1042 — не FIN-016 (04.12.2026).

Контракт № 06-ОК/Б-2026: «I этап штраф составит 5 (Пять) % от стоимости этапа: 1 475 000 … рублей 00 копеек».
Модель поставила FIN-016 «по ПП № 1042 штраф — фиксированная сумма, а не процент». Цена этапа I — 29,5 млн руб.,
этапа II — 45 469 666,67 руб.: обе в диапазоне 3–50 млн, ставка 5 % верна.

Проверяется:
1. разбор «N % от цены (стоимости) этапа (контракта): сумма» с копейками словами и цифрами;
2. сверка ставки со шкалой п. 3 и п. 4 Правил;
3. FIN-016, все цитаты которого — штрафы по шкале, не идёт в балл (``not_in_score``: ``fine_by_scale``);
   риск с цитатой о другом и подтверждённый аналитиком остаются.
"""
import unittest

from risk_monitoring import contract_package as cp

STAGE_I = ("I этап штраф составит 5 (Пять) % от стоимости этапа: 1 475 000 (Один миллион четыреста семьдесят пять "
           "тысяч) рублей 00 копеек")
STAGE_II = ("- II этап штраф составит 5 (Пять) % от стоимости этапа: 2 273 483 (Два миллиона двести семьдесят три "
            "тысячи четыреста восемьдесят три) рубля 33 копейки")


class FineByScaleTest(unittest.TestCase):
    """Разбор штрафа и сверка со шкалой."""

    def test_contract_06(self):
        """Обе суммы контракта 06-ОК/Б-2026 — 5 % от цены этапа в диапазоне 3–50 млн."""
        res = cp.fine_by_scale(STAGE_I + "; " + STAGE_II)
        self.assertEqual([(x["pct"], x["amount"], x["ok"]) for x in res],
                         [(5.0, 1_475_000.0, True), (5.0, 2_273_483.33, True)])
        self.assertAlmostEqual(res[1]["base"], 45_469_666.6, places=0)

    def test_wrong_rate(self):
        """10 % при цене этапа 29,5 млн — ставка не по шкале."""
        res = cp.fine_by_scale("штраф 10 % от цены этапа: 2 950 000,00 руб.")
        self.assertFalse(res[0]["ok"])

    def test_smp_scale(self):
        """2 % при цене 5 млн — шкала п. 4 (СМП и СОНО)."""
        self.assertTrue(cp.fine_by_scale("2 % цены контракта: 100 000 рублей")[0]["ok"])

    def test_small_and_large(self):
        """10 % до 3 млн включительно, 1 % — 50–100 млн."""
        self.assertTrue(cp.fine_by_scale("10 % от цены контракта – 300 000,00 ₽")[0]["ok"])
        self.assertTrue(cp.fine_by_scale("1 (один) процент цены контракта: 749 696,67 руб.")[0]["ok"])

    def test_no_amount(self):
        """Процент без суммы — разбирать нечего."""
        self.assertIsNone(cp.fine_by_scale("штраф 5 % от цены контракта"))
        self.assertIsNone(cp.fine_by_scale("пени в размере 1/300 ключевой ставки"))


class DropFineByScaleTest(unittest.TestCase):
    """FIN-016 модели вне балла, если все цитаты — штрафы по шкале."""

    @staticmethod
    def _risk(*frags):
        """FIN-016 из файла 5 с цитатами."""
        return {"rule_id": "FIN-016", "evidence": [{"src": "file:5", "fragment": f} for f in frags]}

    def test_dropped(self):
        dropped = []
        kept = cp.drop_fine_by_scale([self._risk(STAGE_I + STAGE_II), {"rule_id": "DOC-007"}], set(), dropped)
        self.assertEqual([r["rule_id"] for r in kept], ["DOC-007"])
        self.assertEqual(dropped, [{"rule_id": "FIN-016", "file_id": 5, "reason": "fine_by_scale"}])
        self.assertIn("fine_by_scale", cp.NOT_IN_SCORE_REASONS)

    def test_other_quote_keeps_risk(self):
        """Вторая цитата — о штрафе заказчика без суммы по шкале: риск остаётся."""
        r = self._risk(STAGE_I, "Заказчик несёт ответственность в размере 100 рублей")
        self.assertEqual(len(cp.drop_fine_by_scale([r], set())), 1)

    def test_confirmed_keeps_risk(self):
        self.assertEqual(len(cp.drop_fine_by_scale([self._risk(STAGE_I)], {"FIN-016"})), 1)

    def test_wrong_rate_keeps_risk(self):
        r = self._risk("штраф 10 % от цены этапа: 2 950 000,00 руб.")
        self.assertEqual(len(cp.drop_fine_by_scale([r], set())), 1)


if __name__ == "__main__":
    unittest.main()
