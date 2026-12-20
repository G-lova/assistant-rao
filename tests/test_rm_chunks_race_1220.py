"""Гонка записи чанков РМ одного документа двумя воркерами (20.12.2026, файл 355644): анализ не падает."""
import asyncio
import sys
import types
import unittest

import numpy as np

from risk_monitoring.ai_file_analyzer import AIFileAnalyzer


class _UniqueViolation(Exception):
    """Как asyncpg.UniqueViolationError: имя класса и текст ограничения."""


_UniqueViolation.__name__ = "UniqueViolationError"


class _Repo:
    async def has_chunks(self, document_id, model):
        return self.saved

    async def save_chunks(self, *a, **k):
        self.saved = True       # чанки записал «другой воркер»
        raise _UniqueViolation('duplicate key value violates unique constraint "ai_document_chunks_doc_chunker_model_no_key"')


class _Emb:
    async def get_embeddings(self, chunks, strict=True):
        return np.zeros((len(chunks), 3))


class ChunksRaceTest(unittest.TestCase):
    def test_race(self):
        a = AIFileAnalyzer.__new__(AIFileAnalyzer)
        a.repo, a.embedder, a.embedding_model, a.recompute = _Repo(), _Emb(), "emb", False
        a.repo.saved = False
        # configs.utils (нарезка) тянет python-magic и tiktoken, которых может не быть в окружении тестов
        fake = types.ModuleType("configs.utils")
        fake.split_large_text = lambda text, max_chunk_size=800: [text[:100], text[100:200]]
        from unittest import mock

        with mock.patch.dict(sys.modules, {"configs.utils": fake}):
            self.assertTrue(asyncio.run(a._ensure_embeddings(1, "текст документа " * 50)))


if __name__ == "__main__":
    unittest.main()
