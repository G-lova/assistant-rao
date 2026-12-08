"""SQL-запросы риск-мониторинга к внешней БД (MySQL через ``DataFetcher``): загрузка и подстановка списков.

Запросы лежат в ``queries/rm/*.sql``. Списки значений для ``IN (...)`` задаются маркерами ``{ids}``,
``{urls}``, ``{nums}`` и раскрываются в нужное число плейсхолдеров ``?`` (значения уходят биндингами,
а не подставляются в текст запроса).
"""
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parent.parent
QUERIES_DIR = ROOT / "queries" / "rm"


@lru_cache(maxsize=None)
def load(name: str) -> str:
    """Текст запроса ``queries/rm/<name>`` без комментариев-строк.

    Args:
        name: Имя файла (``files_meta.sql``).

    Returns:
        str: Текст SQL.
    """
    text = (QUERIES_DIR / name).read_text(encoding="utf-8")
    return "\n".join(line for line in text.splitlines() if not line.strip().startswith("--")).strip()


def markers(sql: str) -> List[str]:
    """Имена маркеров списков в тексте запроса (``{ids}``, ``{ids2}``, ``{urls}`` …).

    Args:
        sql: Текст запроса.

    Returns:
        List[str]: Имена без повторов в порядке появления.
    """
    return list(dict.fromkeys(re.findall(r"\{(\w+)\}", sql)))


def render(name: str, head: Sequence[Any] = (), **lists: Sequence[Any]) -> Tuple[str, List[Any]]:
    """Готовит запрос и биндинги: раскрывает маркеры списков в плейсхолдеры.

    Биндинги идут в порядке: сначала ``head`` (одиночные параметры до списков, например
    ``storage_path``), затем списки в порядке появления маркеров в тексте.

    Args:
        name: Имя файла запроса.
        head: Параметры, стоящие в запросе до первого списка.
        **lists: Списки значений по именам маркеров (``ids=[...]``).

    Returns:
        Tuple[str, List[Any]]: Текст запроса и биндинги.

    Пустой список раскрывается в ``IN (NULL)`` — запрос валиден и ничего не находит.

    Raises:
        ValueError: Если в запросе есть маркер, для которого не передан список.
    """
    sql = load(name)
    bindings: List[Any] = list(head)
    order = sorted(((sql.find("{" + k + "}"), k) for k in lists if "{" + k + "}" in sql))
    missing = [k for k in markers(sql) if k not in lists]
    if missing:
        raise ValueError(f"{name}: не переданы списки {missing}")
    fmt: Dict[str, str] = {}
    for _, key in order:
        values = list(lists[key])
        if not values:
            values = [None]  # IN (NULL) — пустое совпадение вместо синтаксической ошибки
        fmt[key] = ",".join("?" for _ in values)
        bindings.extend(values)
    return sql.format(**fmt), bindings


# Не больше стольких значений одного списка в запросе (08.12.2026): API внешней БД принимает текст запроса до 65 535
# символов, а каждое значение — «?,» (2 символа); 33 080 id файлов пачки из 500 закупок давали 422
LIST_CHUNK = 10000


def render_parts(name: str, head: Sequence[Any] = (), limit: int = LIST_CHUNK,
                 **lists: Sequence[Any]) -> List[Tuple[str, List[Any]]]:
    """Как :func:`render`, но самый длинный список длиннее ``limit`` делится на части — по запросу на часть.

    Для запросов «строки по id» (``IN ({ids})``): строки частей складываются. Запросы, считающие итог по всему списку
    (сумма, ``LIMIT``), делить нельзя — у них списки короткие, и до ``limit`` делёж не включается.

    Args:
        name: Имя файла запроса.
        head: Параметры до первого списка.
        limit: Значений одного списка в запросе.
        **lists: Списки по именам маркеров.

    Returns:
        List[Tuple[str, List[Any]]]: Запросы с биндингами (один, если делить не нужно).
    """
    longest = max(lists, key=lambda k: len(lists[k]), default=None)
    if longest is None or len(lists[longest]) <= limit:
        return [render(name, head=head, **lists)]
    values = list(lists[longest])
    return [render(name, head=head, **{**lists, longest: values[i:i + limit]})
            for i in range(0, len(values), limit)]


async def fetch_rows(fetcher: Any, name: str, head: Sequence[Any] = (), conv: Optional[Callable[[Any], Any]] = None,
                     **lists: Sequence[Any]) -> List[Dict[str, Any]]:
    """Выполняет ``queries/rm/<name>`` (частями, :func:`render_parts`) и возвращает строки как словари.

    Args:
        fetcher: ``DataFetcher`` (``fetch_async_expertise_data``).
        name: Имя файла запроса.
        head: Параметры до первого списка.
        conv: Преобразование значения (``NaN`` → ``None`` и т. п. — своё у каждого модуля); нет — как есть.
        **lists: Списки по именам маркеров.

    Returns:
        List[Dict[str, Any]]: Строки всех частей.
    """
    out: List[Dict[str, Any]] = []
    for sql, bindings in render_parts(name, head=head, **lists):
        df = await fetcher.fetch_async_expertise_data(sql, bindings=bindings)
        if df is None or df.empty:
            continue
        rows = df.to_dict("records")
        out.extend(({k: conv(v) for k, v in r.items()} for r in rows) if conv else rows)
    return out
