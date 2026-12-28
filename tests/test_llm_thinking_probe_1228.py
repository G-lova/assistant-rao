"""503 на запрос с enable_thinking=false — пробный повтор без параметра (28.12.2026, qwen4 на llmhub)."""
import unittest

from configs import llm_resilience as lr


class Err(Exception):
    def __init__(self, status):
        super().__init__(f"Error code: {status}")
        self.status_code = status


class ThinkingProbeTest(unittest.TestCase):
    def setUp(self):
        for x in (lr._THINKING_REJECTED, lr._THINKING_PROBE, lr._THINKING_PROBED_AT):
            x.clear()

    def test_probe_confirmed(self):
        k = "srv [prod_multimodal_llm]"
        self.assertTrue(lr._thinking_rejected(Err(503), k))
        self.assertNotIn("chat_template_kwargs", lr._sdk({"messages": []}, k).get("extra_body", {}))
        lr._thinking_probe_done(k, True)
        self.assertIn(k, lr._THINKING_REJECTED)          # параметр больше не отправляется
        self.assertFalse(lr._thinking_rejected(Err(503), k))

    def test_probe_failed_restores_and_waits(self):
        k = "srv [m]"
        self.assertTrue(lr._thinking_rejected(Err(503), k))
        lr._thinking_probe_done(k, False)
        self.assertNotIn(k, lr._THINKING_REJECTED)       # сервер недоступен сам по себе — параметр вернулся
        self.assertFalse(lr._thinking_rejected(Err(503), k))  # повторная проверка — не раньше чем через 10 мин
        self.assertIn("chat_template_kwargs", lr._sdk({"messages": []}, k)["extra_body"])


if __name__ == "__main__":
    unittest.main()
