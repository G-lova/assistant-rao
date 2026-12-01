"""Проверка, что все SQL-файлы, на которые ссылается код, лежат в каталоге ``queries/``."""
import re
import unittest
from pathlib import Path

from configs.config import Config

ROOT = Path(__file__).resolve().parent.parent


def python_files() -> list:
    """Файлы ``*.py`` репозитория (пути от корня), без служебных каталогов.

    Раньше список брался из ``git ls-files``, но в образе приложения git нет — тест падал с ``FileNotFoundError``
    при запуске в контейнере (``docker compose run … unittest``, CI перед деплоем).

    Returns:
        list: Пути вида ``configs/utils.py``.
    """
    out = []
    for p in ROOT.rglob("*.py"):
        rel = p.relative_to(ROOT)
        if any(part.startswith(".") or part == "__pycache__" for part in rel.parts):
            continue
        out.append(rel.as_posix())
    return sorted(out)


class SqlFilesTests(unittest.TestCase):
    """Согласованность путей к SQL-запросам."""

    def test_default_path_is_queries(self):
        """Путь по умолчанию — ``queries/`` (так принято в проекте)."""
        self.assertEqual(Config.SQL_QUERIES_PATH.rstrip("/"), "queries")

    def test_referenced_sql_files_exist(self):
        """Каждое имя ``*.sql`` из кода (кроме миграций) существует в ``queries/`` или ``queries/rm/`` (риск-мониторинг)."""
        names = set()
        for f in python_files():
            if f.startswith(("tests/", "scripts/", "migrations/", "knowledge_store/")):
                continue
            names |= set(re.findall(r"""["']([\w\-]+\.sql)["']""", (ROOT / f).read_text(encoding="utf-8")))
        names -= {"get_experts.sql", "init.sql"}  # примеры в docstring
        # текст миграции, который код выполняет сам (rm_snapshots создаётся до применения миграций, 30.11.2026)
        names -= {n for n in names if (ROOT / "migrations" / n).exists()}
        self.assertTrue(names, "в коде не найдено ссылок на SQL-файлы")
        for name in names:
            self.assertTrue((ROOT / "queries" / name).exists() or (ROOT / "queries" / "rm" / name).exists(),
                            f"нет queries/{name} и queries/rm/{name}")

    def test_no_sql_left_in_configs(self):
        """В ``configs/`` не осталось SQL-файлов."""
        self.assertEqual(list((ROOT / "configs").glob("*.sql")), [])


if __name__ == "__main__":
    unittest.main()
