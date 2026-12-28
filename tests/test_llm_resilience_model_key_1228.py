"""Предохранитель LLM — по модели, а не по адресу сервера (28.12.2026)."""
import unittest

from configs import llm_resilience as lr


class ModelBreakerTest(unittest.TestCase):
    def setUp(self):
        lr._breaker.clear()

    def test_one_model_down_does_not_pause_other(self):
        srv = "https://llmhub.example/v1/"
        big = lr._model_key(srv, {"model": "prod_big_llm"})
        mm = lr._model_key(srv, {"model": "prod_multimodal_llm"})
        self.assertNotEqual(big, mm)
        for _ in range(lr.BREAKER_FAILS):
            lr._breaker_record(big, False)
        self.assertGreater(lr._breaker[big]["open_until"], 0)
        self.assertNotIn(mm, lr._breaker)  # у другой модели паузы нет
        self.assertEqual(lr._model_key(srv, {}), srv)


if __name__ == "__main__":
    unittest.main()
