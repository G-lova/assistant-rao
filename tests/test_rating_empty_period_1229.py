"""Рейтинг экспертов за период без оценок не должен падать (29.12.2026, запрос Александра)."""
import unittest

import pandas as pd

from search_experts.rating_dict import to_rating_dict


class EmptyPeriodRatingTest(unittest.TestCase):
    """to_rating_dict: NULL-рейтинги у всех экспертов, пустой результат, обычный случай."""

    def test_all_null(self):
        df = pd.DataFrame({"expert_id": [1, 2], "criterion_rating": [None, None]})
        self.assertEqual(df["criterion_rating"].dtype, object)
        self.assertEqual(to_rating_dict(df), {1: None, 2: None})

    def test_empty(self):
        self.assertEqual(to_rating_dict(pd.DataFrame(columns=["expert_id", "criterion_rating"])), {})

    def test_mixed(self):
        df = pd.DataFrame({"expert_id": [1, 2, 3], "criterion_rating": [4.567, None, "3.1"]})
        self.assertEqual(to_rating_dict(df), {1: 4.57, 2: None, 3: 3.1})


if __name__ == "__main__":
    unittest.main()
