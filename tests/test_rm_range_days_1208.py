"""Сводка за произвольный период: «вошли в красную зону» по дням, как плитка дашборда и сводки месяца (08.12.2026)."""
import unittest

from risk_monitoring import range_summary as rs


def st(zone, score=50.0, as_of="2026-10-31"):
    """Состояние на дату."""
    return {"zone": zone, "score": score, "as_of": as_of, "risk_codes": []}


def row(day, zone, score=50.0, source="analysis"):
    """Срез за период (как ``snapshots_between``)."""
    return {"as_of": day, "zone": zone, "score": score, "source": source}


class DaysToRedTest(unittest.TestCase):
    """Переходы в красную зону внутри периода."""

    def test_rule(self):
        """Вошла и вышла — считается; новая сразу красная — считается; красная весь период — нет; два перехода —
        один раз, по первому; за день берётся последняя точка."""
        start = {1: st("yellow"), 2: st("red"), 4: st("green"), 5: st("green")}
        rows = {
            1: [row("2026-11-05", "red", 80), row("2026-11-20", "yellow", 40)],     # вошла и вышла
            2: [row("2026-11-10", "red", 90)],                                       # была красной
            3: [row("2026-11-15", "red", 75)],                                       # новая, первая оценка красная
            4: [row("2026-11-03", "red", 70), row("2026-11-04", "green", 10), row("2026-11-09", "red", 72)],
            5: [row("2026-11-07", "red", 71), row("2026-11-07", "yellow", 45)],    # за день — последняя точка
        }
        out = rs.days_to_red(start, rows)
        self.assertEqual(set(out), {1, 3, 4})
        self.assertEqual(out[4], {"on": "2026-11-03", "score": 70})

    def test_history_only(self):
        """У закупки с рядом «история на даты» живые срезы не учитываются (как в ``merge_states``)."""
        start = {1: st("yellow")}
        rows = {1: [row("2026-11-05", "red", 80, "analysis"), row("2026-11-05", "yellow", 40, "history")]}
        self.assertEqual(rs.days_to_red(start, rows, {1}), {})
        self.assertEqual(rs.days_to_red(start, rows), {})           # история есть в самом периоде

    def test_build(self):
        """``to_red`` по дням: в итоге и вышедшие к концу; ``net`` — по началу и концу; факт — с пояснением."""
        start = {1: st("yellow"), 2: st("green")}
        end = {1: st("yellow", 40, "2026-11-20"), 2: st("red", 77, "2026-11-25"), 3: st("red", 75, "2026-11-15")}
        entered = {1: {"on": "2026-11-05", "score": 80}, 2: {"on": "2026-11-25", "score": 77},
                   3: {"on": "2026-11-15", "score": 75}}
        out = rs.build(start, end, "2026-11-01", "2026-11-30", entered_red=entered)
        tr = out["to_red"]
        self.assertEqual((tr["total"], tr["still_red"], tr["net"], tr["rule"]), (3, 2, 2, "days"))
        self.assertEqual(tr["items"][0]["card_id"], 1)               # по баллу в день перехода
        self.assertEqual(tr["items"][0]["now"], "yellow")
        self.assertIn("перешли в красную зону или оказались в ней при первой оценке — 3 (на конец периода в ней 2)",
                      out["resume"])

    def test_build_without_days(self):
        """Без срезов за период — прежнее правило (начало и конец)."""
        out = rs.build({1: st("yellow")}, {1: st("red", 80, "2026-11-20")}, "2026-11-01", "2026-11-30")
        self.assertEqual((out["to_red"]["total"], out["to_red"]["rule"]), (1, "start_end"))
        self.assertIn("вошли в красную зону 1", out["resume"])


if __name__ == "__main__":
    unittest.main()
