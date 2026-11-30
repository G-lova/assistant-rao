"""Служебные эндпоинты сервиса: миграции базы Postgres сервиса (30.11.2026).

На проде запускать скрипты в контейнере может только девопс, поэтому миграции можно посмотреть и применить через
API — тем же кодом, что ``python -m scripts.apply_migrations``:

* ``GET /admin/migrations`` — состояние каждой миграции: ``applied`` / ``pending`` / ``changed`` (файл изменён после
  применения — так быть не должно, изменения оформляются новым файлом);
* ``POST /admin/migrations/apply`` с ``{"confirm": true}`` — применить все ожидающие по порядку, каждую в своей
  транзакции. Два запуска одновременно не идут (блокировка в Postgres). Если есть ``changed`` — ничего не
  применяется.

Доступ — как ко всем эндпоинтам, по ``X-API-Key`` (``APIKeyMiddleware``); выключатель — ``MIGRATIONS_API_ENABLED``
в ``configs/settings.py``. Окружение (``X-API-Database``) не нужно: у установки одна своя база.
"""
from fastapi import APIRouter, HTTPException

from configs.logger import get_logger
from configs.schemas import ApiModel as BaseModel

logger = get_logger(__name__)

router = APIRouter(prefix="/admin", tags=["admin"])


def _enabled() -> None:
    """403, если эндпоинты миграций выключены."""
    from configs import settings

    if not getattr(settings, "MIGRATIONS_API_ENABLED", False):
        raise HTTPException(status_code=403, detail="Эндпоинты миграций выключены (MIGRATIONS_API_ENABLED)")


def _summary(rows: list) -> dict:
    """Ответ: миграции и число по статусам."""
    counts = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    return {"counts": counts, "migrations": rows}


@router.get("/migrations")
async def migrations_state():
    """Состояние миграций базы сервиса.

    Returns:
        dict: ``counts`` (``applied``, ``pending``, ``changed``) и ``migrations`` (``name``, ``status``, ``applied_at``).
    """
    from scripts import apply_migrations as am

    _enabled()
    return _summary(await am.plan())


class ApplyRequest(BaseModel):
    """Применение миграций.

    Attributes:
        confirm: Подтверждение — без него ничего не применяется.
    """

    confirm: bool = False


@router.post("/migrations/apply")
async def migrations_apply(req: ApplyRequest):
    """Применяет все ожидающие миграции базы сервиса.

    Тяжёлые миграции (индексы по большим таблицам) выполняются в этом запросе — ответ может прийти через минуты.

    Args:
        req: ``confirm = true``.

    Returns:
        dict: ``applied`` — применённые сейчас, затем состояние, как у ``GET /admin/migrations``.

    Raises:
        HTTPException: 400 — нет подтверждения; 409 — есть изменённые после применения миграции (ничего не
        применено); 500 — ошибка миграции (применённые до неё остаются, текст ошибки — в ответе).
    """
    from scripts import apply_migrations as am

    _enabled()
    if not req.confirm:
        raise HTTPException(status_code=400, detail="Нужно confirm: true; ожидающие — GET /admin/migrations")
    conn = await am.connect()
    try:
        before = await am.plan(conn)
        changed = [r["name"] for r in before if r["status"] == "changed"]
        if changed:
            raise HTTPException(status_code=409, detail=f"Изменены после применения: {', '.join(changed)}")
        try:
            applied = await am.apply_all(conn, verbose=False)
        except Exception as e:  # noqa: BLE001 — показываем, на чём остановились
            logger.error(f"Миграции: ошибка {type(e).__name__}: {e}")
            state = _summary(await am.plan(conn))
            raise HTTPException(status_code=500, detail={"error": f"{type(e).__name__}: {e}", **state})
        logger.info(f"Миграции через API: применены {applied or 'нет ожидающих'}")
        return {"applied": applied, **_summary(await am.plan(conn))}
    finally:
        await conn.close()
