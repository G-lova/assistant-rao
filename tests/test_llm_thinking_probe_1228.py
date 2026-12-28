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
        self.assertNotIn("reasoning_effort", lr._sdk({"messages": []}, k).get("extra_body", {}))
        lr._thinking_probe_done(k, True)
        self.assertIn(k, lr._THINKING_REJECTED)          # параметр больше не отправляется
        self.assertFalse(lr._thinking_rejected(Err(503), k))

    def test_probe_failed_restores_and_waits(self):
        k = "srv [m]"
        self.assertTrue(lr._thinking_rejected(Err(503), k))
        lr._thinking_probe_done(k, False)
        self.assertNotIn(k, lr._THINKING_REJECTED)       # сервер недоступен сам по себе — параметр вернулся
        self.assertFalse(lr._thinking_rejected(Err(503), k))  # повторная проверка — не раньше чем через 10 мин
        self.assertEqual(lr._sdk({"messages": []}, k)["extra_body"]["reasoning_effort"], "none")


if __name__ == "__main__":
    unittest.main()


class ProbeRaceTest(unittest.TestCase):
    """Проба решается только запросом без параметра (28.12.2026: параллельный 503 с параметром её отменял)."""

    def setUp(self):
        for x in (lr._THINKING_REJECTED, lr._THINKING_PROBE, lr._THINKING_PROBED_AT):
            x.clear()

    def test_parallel_failure_with_param_does_not_cancel(self):
        import asyncio
        import types
        from unittest import mock

        seen = []

        async def create(**kw):
            has = lr._has_thinking_param(kw)
            seen.append(has)
            if has:
                raise Err(503)   # qwen4: 503 на любой запрос с enable_thinking
            return types.SimpleNamespace(choices=[types.SimpleNamespace(
                message=types.SimpleNamespace(content="ok"), finish_reason="stop")])

        raw = types.SimpleNamespace(base_url="http://qwen4-test",
                                    chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=create)))
        client = lr.ResilientClient(raw, retries=2)
        with mock.patch.object(lr, "RETRY_DELAYS", (0.0,)), mock.patch.object(lr, "BREAKER_FAILS", 100):
            resp = asyncio.run(client.chat.completions.create(model="m", messages=[{"role": "user", "content": "x"}]))
        self.assertEqual(resp.choices[0].message.content, "ok")
        self.assertEqual(seen, [True, False])
        self.assertIn("http://qwen4-test [m]", lr._THINKING_REJECTED)   # отказ подтверждён


class ReasoningLevelTest(unittest.TestCase):
    """Уровень рассуждения: none по умолчанию, high — у клиента смысловых задач (28.12.2026)."""

    def setUp(self):
        for x in (lr._THINKING_REJECTED, lr._THINKING_PROBE, lr._THINKING_PROBED_AT):
            x.clear()

    def test_levels(self):
        self.assertEqual(lr._sdk({"messages": []}, "k")["extra_body"], {"reasoning_effort": "none"})
        self.assertEqual(lr._sdk({"messages": [], "_reasoning": "high"}, "k")["extra_body"]["reasoning_effort"], "high")

    def test_semantic_client_level_reaches_request(self):
        import asyncio
        import types

        from risk_monitoring.llm_json import ReasoningClient

        sent = []

        async def create(**kw):
            sent.append(kw)
            return types.SimpleNamespace(choices=[types.SimpleNamespace(
                message=types.SimpleNamespace(content="ok"), finish_reason="stop")])

        raw = types.SimpleNamespace(base_url="http://lvl-test",
                                    chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=create)))
        client = ReasoningClient(raw, "high")
        from unittest import mock
        with mock.patch.object(lr, "STREAM", False):
            asyncio.run(lr.call_llm(client, model="m", messages=[{"role": "user", "content": "x"}]))
        self.assertEqual(sent[0]["extra_body"]["reasoning_effort"], "high")


class ThinkingCutTest(unittest.TestCase):
    """Рассуждение исчерпало лимит: смысловая задача — повтор без рассуждения, массовая — с бо́льшим лимитом."""

    def setUp(self):
        lr._THINKING_REJECTED.clear()

    def test_semantic_retries_without_reasoning(self):
        kw = {"max_tokens": 3000, "_reasoning": "low"}
        self.assertTrue(lr._boost_after_thinking(kw, "k"))
        self.assertEqual((kw["_reasoning"], kw["max_tokens"]), ("none", 3000))
        self.assertEqual(lr._sdk(dict(kw, messages=[]), "k")["extra_body"]["reasoning_effort"], "none")
        self.assertTrue(lr._boost_after_thinking(kw, "k"))   # и без рассуждения пусто — больший лимит
        self.assertGreater(kw["max_tokens"], 3000)

    def test_mass_task_boosts(self):
        kw = {"max_tokens": 3000}
        self.assertTrue(lr._boost_after_thinking(kw, "k"))
        self.assertGreater(kw["max_tokens"], 3000)
