"""Проверка моделей при старте API (28.12.2026)."""
import os
import unittest
from unittest import mock

from configs import model_check as mc

ENV = {"OPENAI_API_KEY": "k", "MODEL_API_URL": "https://h/v1/", "MODEL_NAME": "prod_big_llm",
       "M_MODEL_API_URL": "https://h/v1", "M_MODEL_NAME": "prod_multimodal_llm",
       "RM_REASONING_MODEL": "prod_big_llm", "RM_REASONING_API_URL": "",
       "EMBEDDING_URL": "https://h/v1/embeddings", "EMBEDDING_MODEL": "bge-m3-gguf"}


class ModelCheckTest(unittest.TestCase):
    def test_used_models_dedup_and_endpoints(self):
        with mock.patch.dict(os.environ, ENV):
            ms = mc.used_models()
        # смысловая модель совпала с основной на том же сервере — одна проверка
        self.assertEqual([(m["kind"], m["model"]) for m in ms],
                         [("chat", "prod_big_llm"), ("chat", "prod_multimodal_llm"), ("embedding", "bge-m3-gguf")])
        self.assertEqual(mc._endpoint(ms[0]), "https://h/v1/chat/completions")
        self.assertEqual(mc._endpoint(ms[2]), "https://h/v1/embeddings")

    def test_no_models(self):
        with mock.patch.dict(os.environ, {k: "" for k in ENV}):
            self.assertEqual(mc.used_models(), [])


if __name__ == "__main__":
    unittest.main()
