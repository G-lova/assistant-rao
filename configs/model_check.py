"""Проверка доступности всех моделей, которые использует сервис (28.12.2026, просьба Антона).

При старте API в журнал пишется по строке на модель: доступна ли она, код ответа и время. Список моделей берётся из
тех же переменных, по которым сервис их вызывает:

* ``MODEL_NAME`` на ``MODEL_API_URL`` — основная модель (анализ документов, экспертизы);
* ``M_MODEL_NAME`` на ``M_MODEL_API_URL`` — мультимодальная (OCR, распознавание сканов);
* ``RM_REASONING_MODEL`` на ``RM_REASONING_API_URL`` (или на ``MODEL_API_URL``) — смысловые задачи риск-мониторинга;
* ``EMBEDDING_MODEL`` на ``EMBEDDING_URL`` — эмбеддинги.

Проверка — минимальный запрос (1 токен ответа, рассуждение выключено; эмбеддинг одного слова). Ошибка проверки не
останавливает запуск: это диагностика. Тот же результат отдаёт ``GET /health/models``. Ключи в журнал и ответ не
попадают, адрес — только хост.
"""
import asyncio
import logging
import os
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse


logger = logging.getLogger(__name__)

TIMEOUT_SEC = 60  # холодная модель может отвечать долго; дольше — считаем недоступной


def used_models() -> List[Dict[str, str]]:
    """Модели сервиса без повторов: ``role``, ``kind`` (``chat`` / ``embedding``), ``url``, ``model``, ``key``.

    Returns:
        List[Dict[str, str]]: Только модели, у которых заданы и адрес, и имя.
    """
    base_key = os.getenv("OPENAI_API_KEY") or ""
    chat_url = (os.getenv("MODEL_API_URL") or "").rstrip("/")
    items = [
        ("основная", "chat", chat_url, os.getenv("MODEL_NAME"), base_key),
        ("мультимодальная (OCR)", "chat", (os.getenv("M_MODEL_API_URL") or "").rstrip("/"), os.getenv("M_MODEL_NAME"),
         base_key),
        ("смысловые задачи РМ", "chat", (os.getenv("RM_REASONING_API_URL") or chat_url).rstrip("/"),
         os.getenv("RM_REASONING_MODEL"), os.getenv("RM_REASONING_API_KEY") or base_key),
        ("эмбеддинги", "embedding", (os.getenv("EMBEDDING_URL") or "").rstrip("/"), os.getenv("EMBEDDING_MODEL"),
         base_key),
    ]
    out, seen = [], set()
    for role, kind, url, model, key in items:
        model = (model or "").strip()
        if not url or not model or (kind, url, model) in seen:
            continue
        seen.add((kind, url, model))
        out.append({"role": role, "kind": kind, "url": url, "model": model, "key": key})
    return out


def _endpoint(m: Dict[str, str]) -> str:
    """Адрес запроса: для чата — ``…/chat/completions``; ``EMBEDDING_URL`` уже полный (``…/v1/embeddings``)."""
    if m["kind"] == "embedding":
        return m["url"] if m["url"].endswith("/embeddings") else f"{m['url']}/embeddings"
    return f"{m['url']}/chat/completions"


async def _probe(session: Any, m: Dict[str, str]) -> Dict[str, Any]:
    """Один минимальный запрос к модели.

    Returns:
        Dict[str, Any]: ``role``, ``model``, ``host``, ``ok``, ``status`` (HTTP-код или ``None``), ``ms``,
        ``error`` (кратко, без ключа).
    """
    headers = {"Authorization": f"Bearer {m['key']}"} if m.get("key") else {}
    if m["kind"] == "embedding":
        bodies = [{"model": m["model"], "input": ["проверка"]}]
    else:
        msg = {"model": m["model"], "messages": [{"role": "user", "content": "ok"}], "max_tokens": 1}
        # рассуждение выключаем; сервер, не принимающий chat_template_kwargs (400), проверяем без него
        bodies = [dict(msg, chat_template_kwargs={"enable_thinking": False}), msg]
    res = {"role": m["role"], "model": m["model"], "host": urlparse(m["url"]).netloc, "ok": False, "status": None,
           "ms": None, "error": None}
    start = time.monotonic()
    for i, body in enumerate(bodies):
        try:
            async with session.post(_endpoint(m), json=body, headers=headers) as r:
                res["status"] = r.status
                text = (await r.text())[:200]
            # 400 или 502/503 на запрос с enable_thinking=false (qwen4 на llmhub, 28.12.2026) — проверяем без него
            if r.status in (400, 502, 503) and i + 1 < len(bodies):
                res["thinking_param_rejected"] = True
                continue
            res["ok"] = 200 <= r.status < 300
            if not res["ok"]:
                res["error"] = " ".join(text.split())
        except asyncio.TimeoutError:
            res["error"] = f"нет ответа за {TIMEOUT_SEC} с"
        except Exception as e:  # noqa: BLE001 — диагностика не должна падать
            res["error"] = f"{type(e).__name__}: {e}"[:200]
        break
    res["ms"] = int((time.monotonic() - start) * 1000)
    return res


async def check_models(models: Optional[List[Dict[str, str]]] = None) -> List[Dict[str, Any]]:
    """Проверяет все модели параллельно и пишет итог в журнал.

    Args:
        models: Список моделей (по умолчанию :func:`used_models`).

    Returns:
        List[Dict[str, Any]]: Результат по каждой модели (см. :func:`_probe`).
    """
    models = used_models() if models is None else models
    if not models:
        logger.warning("Проверка моделей: в .env не заданы адреса и имена моделей")
        return []
    import aiohttp  # здесь, а не в начале модуля: список моделей нужен и без HTTP-клиента

    timeout = aiohttp.ClientTimeout(total=TIMEOUT_SEC)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        results = await asyncio.gather(*(_probe(session, m) for m in models))
    for r in results:
        line = f"Модель {r['model']} ({r['role']}, {r['host']}): "
        if r["ok"]:
            logger.info(f"✅ {line}доступна, HTTP {r['status']}, {r['ms']} мс")
        else:
            logger.error(f"❌ {line}НЕДОСТУПНА, HTTP {r['status']}, {r['ms']} мс: {r['error']}")
    bad = [r["model"] for r in results if not r["ok"]]
    logger.info(f"Проверка моделей: доступно {len(results) - len(bad)} из {len(results)}"
                + (f"; недоступны: {', '.join(bad)}" if bad else ""))
    return results
