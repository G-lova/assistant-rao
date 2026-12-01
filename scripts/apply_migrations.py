"""Простой раннер SQL-миграций из каталога ``migrations/``.

Нужен потому, что ``init.sql`` в docker выполняется только на пустом томе. Применённые
миграции фиксируются в таблице ``schema_migrations``; повторный запуск ничего не меняет.

Запуск: ``python -m scripts.apply_migrations`` (параметры БД — из переменных ``DB_*``) или
``POST /admin/migrations/apply`` (``configs/admin_router.py``) — на проде, где запускать скрипты в контейнере нельзя.
"""
import asyncio
import hashlib
import os
import re
from pathlib import Path


MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"
FILE_RE = re.compile(r"^(\d{3})_.+\.sql$")


def render_sql(sql: str, embedding_dim: int, legacy_env: str = "dev") -> str:
    """Подставляет параметры в текст миграции.

    Args:
        sql: Исходный SQL с плейсхолдерами ``{{EMBEDDING_DIM}}`` и ``{{PE_LEGACY_ENV}}``.
        embedding_dim: Размерность вектора эмбеддинга.
        legacy_env: Окружение, к которому относятся строки ``pe_*``, записанные до миграции 004.

    Returns:
        str: SQL с подставленными значениями.

    Raises:
        ValueError: Недопустимое имя окружения (защита от подстановки в SQL).
    """
    if not re.match(r"^[a-z0-9_-]{1,32}$", legacy_env or ""):
        raise ValueError(f"Недопустимое PE_LEGACY_ENV: {legacy_env!r}")
    return sql.replace("{{EMBEDDING_DIM}}", str(int(embedding_dim))).replace("{{PE_LEGACY_ENV}}", legacy_env)


def list_migrations(directory: Path = MIGRATIONS_DIR) -> list:
    """Возвращает отсортированный список файлов миграций ``NNN_name.sql``.

    Args:
        directory: Каталог с миграциями.

    Returns:
        list[Path]: Файлы миграций по возрастанию номера.
    """
    return sorted(p for p in directory.iterdir() if FILE_RE.match(p.name))


MIGRATIONS_LOCK = 7213017   # pg_advisory_lock: два запуска (скрипт и эндпоинт) не применяют миграции одновременно
SQL_LEDGER = ("CREATE TABLE IF NOT EXISTS schema_migrations ("
              "name TEXT PRIMARY KEY, checksum TEXT NOT NULL, applied_at TIMESTAMPTZ DEFAULT NOW())")


async def connect():
    """Соединение с Postgres сервиса (переменные ``DB_*``)."""
    import asyncpg  # локальный импорт: вспомогательные функции модуля тестируются без asyncpg

    return await asyncpg.connect(
        host=os.getenv("DB_HOST"), port=int(os.getenv("DB_PORT", "5432")),
        database=os.getenv("DB_NAME"), user=os.getenv("DB_USER"), password=os.getenv("DB_PASSWORD"),
    )


def plan_rows(done: dict, applied_at: dict = None, directory: Path = MIGRATIONS_DIR) -> list:
    """Состояние каждой миграции по журналу ``schema_migrations``.

    Args:
        done: ``имя → контрольная сумма`` применённых.
        applied_at: ``имя → время применения``.
        directory: Каталог миграций.

    Returns:
        list[dict]: ``name``, ``status`` (``applied`` / ``pending`` / ``changed`` — файл изменён после применения),
        ``applied_at``.
    """
    out = []
    for path in list_migrations(directory):
        checksum = hashlib.sha256(path.read_text(encoding="utf-8").encode()).hexdigest()
        if path.name not in done:
            status = "pending"
        elif done[path.name] != checksum:
            status = "changed"
        else:
            status = "applied"
        out.append({"name": path.name, "status": status, "applied_at": (applied_at or {}).get(path.name)})
    return out


async def plan(conn=None) -> list:
    """Состояние миграций в базе сервиса (без изменений в базе, кроме создания журнала, если его нет).

    Returns:
        list[dict]: см. :func:`plan_rows`.
    """
    own = conn is None
    conn = conn or await connect()
    try:
        await conn.execute(SQL_LEDGER)
        rows = await conn.fetch("SELECT name, checksum, applied_at FROM schema_migrations")
        return plan_rows({r["name"]: r["checksum"] for r in rows},
                         {r["name"]: r["applied_at"].isoformat(timespec="seconds") if r["applied_at"] else None
                          for r in rows})
    finally:
        if own:
            await conn.close()


async def apply_all(conn=None, verbose: bool = True) -> list:
    """Применяет все ещё не применённые миграции, каждую в своей транзакции, под общей блокировкой.

    Если миграция уже применена, но её файл изменился (другая контрольная сумма), выбрасывается
    ``RuntimeError`` — изменённые миграции нужно оформлять новым файлом. Уже применённые до ошибки миграции остаются
    применёнными (каждая — своя транзакция).

    Args:
        conn: Соединение (по умолчанию — новое по ``DB_*``).
        verbose: Печатать применённые (скрипт).

    Returns:
        list[str]: Имена миграций, применённых в этом запуске.
    """
    dim = 1024  # значение для необязательного плейсхолдера {{EMBEDDING_DIM}} (в 001 размерность задана прямо)
    from configs import settings

    legacy_env = settings.PE_LEGACY_ENV.strip().lower()
    own = conn is None
    conn = conn or await connect()
    applied_now = []
    try:
        await conn.execute("SELECT pg_advisory_lock($1)", MIGRATIONS_LOCK)
        try:
            await conn.execute(SQL_LEDGER)
            done = {r["name"]: r["checksum"] for r in await conn.fetch("SELECT name, checksum FROM schema_migrations")}
            for path in list_migrations():
                raw = path.read_text(encoding="utf-8")
                sql = render_sql(raw, dim, legacy_env)
                # контрольная сумма — по исходному файлу: смена PE_LEGACY_ENV после применения не считается правкой
                checksum = hashlib.sha256(raw.encode()).hexdigest()
                if path.name in done:
                    if done[path.name] != checksum:
                        raise RuntimeError(f"Миграция {path.name} изменена после применения")
                    continue
                async with conn.transaction():
                    await conn.execute(sql)
                    await conn.execute("INSERT INTO schema_migrations (name, checksum) VALUES ($1, $2)",
                                       path.name, checksum)
                applied_now.append(path.name)
                if verbose:
                    print(f"применена: {path.name}")
        finally:
            await conn.execute("SELECT pg_advisory_unlock($1)", MIGRATIONS_LOCK)
    finally:
        if own:
            await conn.close()
    return applied_now


if __name__ == "__main__":
    asyncio.run(apply_all())
