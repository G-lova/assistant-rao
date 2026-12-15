"""Снижение цены победителем вне допустимого диапазона и полный список ``to_red`` (15.12.2026).

1. У ЦОД Минобрнауки (id 381) среднее снижение цены было −12 713 %: у закупок с ценой за единицу (ч. 24 ст. 22
   44-ФЗ) НМЦК — сумма цен единиц, а цена контракта — максимальное значение. Такие значения не входят в среднее
   снижение, демпинг и ротацию, их число — ``discount_excluded``.
2. ``GET /summary/range?top=…`` отдавал только 10 закупок: второй вызов ``build`` (с реквизитами) шёл без ``top``.
"""
import unittest
from pathlib import Path
from types import SimpleNamespace

from risk_monitoring import collusion
from risk_monitoring import contract_package as cp
from risk_monitoring import org_profile as op


class DiscountTest(unittest.TestCase):
    """Отбор снижения цены по диапазону."""

    def test_helper(self):
        self.assertEqual(cp.discount("12,5"), 12.5)
        self.assertEqual(cp.discount(0), 0.0)
        self.assertIsNone(cp.discount("-12713.44"))
        self.assertIsNone(cp.discount(150))
        self.assertIsNone(cp.discount(None))
        self.assertEqual(cp.discount(-0.5, (-1.0, 100.0)), -0.5)

    def test_metrics(self):
        rows = [{"id": 1, "win_discount_pct": "-12713.44"}, {"id": 2, "win_discount_pct": 30},
                {"id": 3, "win_discount_pct": 10}, {"id": 4}]
        m = op.common_metrics(rows, 25)
        self.assertEqual(m["avg_discount_pct"], 20.0)
        self.assertEqual((m["discount_base"], m["discount_excluded"], m["demping"]), (2, 1, 1))

    def test_rotation_ignores_bad_discount(self):
        """Ротация не проходит порог «среднее снижение ≤ 3 %» за счёт отрицательного «снижения»."""
        cfg = SimpleNamespace(COLLUSION_ROTATION_MIN_PURCHASES=6, COLLUSION_ROTATION_SHARE=0.8,
                              COLLUSION_ROTATION_MAX_STREAK=2, COLLUSION_ROTATION_MAX_DROP_PCT=3.0,
                              COLLUSION_ROTATION_MAX_GROUP=5, WIN_DISCOUNT_RANGE=(0.0, 100.0))
        rows = []
        for i, inn in enumerate(["1", "2", "1", "2", "1", "2"]):
            # у одной закупки «−5000 %», у остальных 10 %: со старым средним (−825) ротация срабатывала бы
            rows.append({"id": i, "supplier_inn": inn, "okpd2_code": "32.50.13", "method": "EA",
                         "win_discount_pct": -5000 if i == 0 else 10, "date_public": f"2026-0{i + 1}-01"})
        self.assertEqual(collusion.rotation(rows, cfg, lambda c: True), [])


class RangeTopTest(unittest.TestCase):
    """``top`` доходит до обоих вызовов ``build`` в ``summary/range``."""

    def test_top_passed_twice(self):
        # роутер читается как текст: его импорт тянет FastAPI-зависимости, которых в тестовом окружении может не быть
        path = Path(__file__).resolve().parents[1] / "risk_monitoring" / "router.py"
        src = path.read_text(encoding="utf-8")
        self.assertEqual(src.count("entered_red=entered, top=max(1, min(int(top), 5000))"), 2)


if __name__ == "__main__":
    unittest.main()
