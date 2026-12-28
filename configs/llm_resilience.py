"""Устойчивый вызов OpenAI-совместимой модели при перегрузке шлюза (504) — общий для экспертизы и риск-мониторинга.

* **потоковый ответ** (``stream=True``): шлюз (openresty / nginx) обрывает соединение, если ответа нет дольше
  своего таймаута (у ``llmhub`` — около 90 с); при потоке токены идут сразу, и долгая генерация не обрывается.
  Отключается константой ``STREAM`` в этом модуле;
* **без встроенных повторов SDK** (``max_retries=0``): SDK повторяет 504 через ~0,8 с, а модель тем
  временем продолжает считать оборванный запрос — нагрузка растёт лавиной. Повторы — свои, с паузой
  5 → 15 → 45 с и случайным разбросом;
* **общий лимит одновременных запросов** к одному серверу в процессе (``MAX_INFLIGHT``, 4);
* **предохранитель**: после 3 подряд сбоев сервера (5xx, таймаут, обрыв) все запросы процесса ждут
  30 с (затем 60, 120 … до 300 с), чтобы сервер разгрузился, а не получал повторы.
"""
import asyncio
import contextlib
import contextvars
import os
import random
import time
import weakref
from typing import Any, Dict, List, Optional, Tuple

from configs.logger import get_logger

logger = get_logger(__name__)


# Переключатели — в коде, не в .env
MAX_INFLIGHT = 4        # одновременных запросов к одному серверу модели в процессе
STREAM = True           # потоковый ответ в call_llm (шлюз не обрывает долгую генерацию)
# Попыток в ResilientClient по умолчанию. Это единственный слой повторов при сбоях сервера: исчерпав попытки, клиент
# помечает исключение (RETRIES_EXHAUSTED_ATTR), и async_retry вызывающего его больше не повторяет. Раньше было 2, а
# повторы перемножались: 5 попыток async_retry × 2 = до 10 запросов (в РМ 5 × 6 = до 30) на один вызов при перегрузке
PROXY_RETRIES = 4
RESILIENT = True        # оборачивать ли клиент get_llm() в ResilientClient
# Предел одного запроса к модели целиком, с. Таймаут клиента (300 с) — это пауза между порциями ответа: поток, который
# медленно идёт (модель зациклилась до max_tokens), им не обрывается, и задача «молчит» десятки минут (20.10.2026).
# По пределу запрос прерывается как временный сбой (asyncio.TimeoutError) — с записью в журнал и повтором.
REQUEST_DEADLINE = 420


RETRY_DELAYS = (5.0, 15.0, 45.0)    # паузы между попытками при сбое сервера, с
RETRIES_EXHAUSTED_ATTR = "llm_retries_exhausted"
"""Атрибут исключения: сбой сервера модели уже повторён здесь до исчерпания попыток (см. :func:`retries_exhausted`)."""
BREAKER_FAILS = 3                    # подряд сбоев до срабатывания предохранителя
BREAKER_PAUSE = (30.0, 300.0)        # пауза предохранителя: начальная и предельная, с
# Семафоры запросов: цикл событий → {сервер → семафор}. Раньше ключом был id(цикла) в обычном словаре: записи закрытых
# циклов (Celery запускает asyncio.run на каждую задачу) не удалялись, а id мог достаться новому циклу — и тогда он
# получал семафор, привязанный к закрытому циклу. WeakKeyDictionary удаляет записи вместе с циклом.
_gates: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[str, asyncio.Semaphore]]" = weakref.WeakKeyDictionary()
# счётчики запросов к модели в процессе: для сводки задачи и пульса (inflight — выполняются сейчас)
CALLS: Dict[str, int] = {"requests": 0, "failed": 0, "inflight": 0, "deadline": 0, "loop_cut": 0}
# Счётчики одного объекта анализа (файла риск-мониторинга и т. п.), см. scope(): сколько запросов к модели ушло на
# него, сколько из них упало, сколько секунд шли запросы (llm_sec) и сколько ждали места в очереди к серверу
# (gate_wait_sec, предел MAX_INFLIGHT). Словарь общий для дочерних задач asyncio.gather (контекст копируется со
# ссылкой на тот же словарь), поэтому параллельные блоки документа считаются в один счётчик. 17.11.2026
_SCOPE: contextvars.ContextVar = contextvars.ContextVar("llm_scope", default=None)


def _count(key: str, value: float = 1) -> None:
    """Прибавляет к счётчику процесса (``CALLS``, кроме секунд) и к счётчикам текущего объекта (:func:`scope`)."""
    if not key.endswith("_sec"):
        CALLS[key] = CALLS.get(key, 0) + value
    acc = _SCOPE.get()
    if acc is not None:
        acc[key] = round(acc.get(key, 0) + value, 1) if key.endswith("_sec") else acc.get(key, 0) + value


@contextlib.contextmanager
def scope():
    """Счётчики запросов к модели для одного объекта анализа: ``with llm_resilience.scope() as llm: …``.

    Yields:
        Dict[str, float]: ``requests``, ``failed``, ``deadline``, ``loop_cut`` — штук; ``llm_sec`` — суммарное время
        запросов (параллельные складываются), ``gate_wait_sec`` — ожидание места в очереди к серверу модели.
    """
    acc: Dict[str, float] = {"requests": 0, "failed": 0, "deadline": 0, "loop_cut": 0,
                             "llm_sec": 0.0, "gate_wait_sec": 0.0}
    token = _SCOPE.set(acc)
    try:
        yield acc
    finally:
        _SCOPE.reset(token)


def current_scope() -> Optional[Dict[str, float]]:
    """Счётчики текущего объекта (:func:`scope`) или ``None`` вне его."""
    return _SCOPE.get()


@contextlib.asynccontextmanager
async def _gated(key: str):
    """Место в очереди запросов к серверу (:func:`_gate`) с учётом времени ожидания (``gate_wait_sec``)."""
    t = time.monotonic()
    async with _gate(key):
        _count("gate_wait_sec", time.monotonic() - t)
        yield
_breaker: Dict[str, Dict[str, float]] = {}


UNAVAILABLE_RE = __import__("re").compile(
    r"\b(404|500|502|503|504)\b|Gateway|Service Unavailable|Internal Server Error|timed out|Timeout", __import__("re").I)


# Переполнение контекста (vLLM, 400): «maximum context length is 16384 tokens. However, you requested 3000 output
# tokens and your prompt contains at least 13385 input tokens»
CONTEXT_RE = __import__("re").compile(
    r"maximum context length is (\d+) tokens.*?requested (\d+) output tokens.*?(?:prompt contains|messages resulted in)"
    r"\D*(\d+) input tokens", __import__("re").I | __import__("re").S)
MIN_OUTPUT_TOKENS = 1024     # меньше — ответ JSON не поместится, запрос делится вызывающим
CONTEXT_MARGIN = 32          # запас: сервер считает «at least» и добавляет служебные токены
MAX_FITS = 3                 # уменьшений ответа на один запрос, дальше — ContextOverflow (текст нужно делить)


class ContextOverflow(ValueError):
    """Запрос не помещается в контекст модели даже с уменьшенным ответом — текст нужно делить.

    Attributes:
        limit: Контекст модели (токенов).
        input_tokens: Токенов в запросе.
    """

    def __init__(self, limit: int, input_tokens: int, message: str):
        """Сохраняет размеры."""
        super().__init__(message)
        self.limit, self.input_tokens = limit, input_tokens


def context_overflow(error: BaseException) -> Optional[tuple]:
    """Размеры из ошибки переполнения контекста: ``(контекст, запрошено на ответ, токенов запроса)`` или ``None``."""
    if isinstance(error, ContextOverflow):
        return error.limit, 0, error.input_tokens
    if getattr(error, "status_code", None) not in (400, None):
        return None
    m = CONTEXT_RE.search(str(error))
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def fit_output(error: BaseException, kwargs: Dict[str, Any]) -> bool:
    """При переполнении контекста уменьшает ``max_tokens`` в ``kwargs``, если на ответ остаётся достаточно места.

    Args:
        error: Ошибка запроса.
        kwargs: Параметры ``chat.completions.create`` (меняются на месте).

    Returns:
        bool: ``True`` — повторить с новым ``max_tokens``.

    Raises:
        ContextOverflow: Запрос не помещается даже с ответом ``MIN_OUTPUT_TOKENS`` — текст нужно делить.
    """
    sizes = context_overflow(error)
    if not sizes:
        return False
    limit, requested, used = sizes
    current = int(kwargs.get("max_tokens") or requested or limit)
    fits = int(kwargs.pop("_fits", 0)) + 1
    # vLLM пишет «at least N input tokens», где N = контекст − запрошенный ответ + 1, — это нижняя граница, а не
    # длина запроса (20.10.2026: 8385 = 16384 − 8000 + 1, затем 8418, 8451… — уменьшение на 33 токена по кругу).
    # Тогда длина неизвестна, и ответ уменьшается вдвое.
    lower_bound = requested and used == limit - requested + 1
    room = current // 2 if lower_bound else limit - used - CONTEXT_MARGIN
    if fits <= MAX_FITS and MIN_OUTPUT_TOKENS <= room < current:
        logger.warning(f"LLM: запрос {'не меньше ' if lower_bound else ''}{used} токенов из {limit}, "
                       f"ответ уменьшен с {current} до {room}")
        kwargs["max_tokens"] = room
        kwargs["_fits"] = fits
        return True
    raise ContextOverflow(limit, used, f"запрос {used} токенов не помещается в контекст {limit}: разделите текст") from error


_THINKING_REJECTED: set = set()   # серверы, отклонившие chat_template_kwargs (400) — больше не отправляем
# Модели, на которых проверяется отказ от chat_template_kwargs по 5xx (28.12.2026): qwen4 на llmhub отвечает 503
# мгновенно на любой запрос с enable_thinking=false. Пробный повтор без параметра: удался — отказ подтверждён,
# снова сбой — сервер действительно недоступен, параметр возвращается
_THINKING_PROBE: set = set()
_THINKING_PROBED_AT: Dict[str, float] = {}   # когда модель последний раз проверялась (не чаще THINKING_REPROBE_SEC)
THINKING_REPROBE_SEC = 600


def _setting(name: str, default: Any) -> Any:
    """Настройка из ``configs.settings`` (модуль работает и без неё)."""
    try:
        from configs import settings
    except Exception:  # noqa: BLE001
        return default
    return getattr(settings, name, default)


def _sdk(kwargs: Dict[str, Any], key: Optional[str] = None) -> Dict[str, Any]:
    """Параметры запроса без служебных ключей (``_fits`` — счётчик уменьшений ответа, ``_boosted`` — лимит ответа
    увеличен после рассуждения).

    Длинный system-промпт переносится в сообщение user (:func:`_fold_system`, ``LLM_SYSTEM_AS_USER_CHARS``).

    Рассуждение модели выключается (``chat_template_kwargs.enable_thinking = false``, ``LLM_DISABLE_THINKING``):
    рассуждающая модель (02.11.2026: prod_multimodal_llm) тратила весь лимит ответа на рассуждение — около 10 тыс.
    символов при ``max_tokens = 3000`` — и возвращала пустой ответ. Явно заданное вызывающим значение не меняется;
    серверу, отклонившему параметр, он больше не отправляется.
    """
    out = {k: v for k, v in kwargs.items() if not k.startswith("_")}
    if "messages" in out:
        out["messages"] = _fold_system(out["messages"])   # длинный system-промпт → в сообщение user
        out["messages"] = _nonce_prefix(out["messages"])  # уникальное начало — мимо кэша префиксов сервера
    level = str(kwargs.get("_reasoning") or _setting("LLM_REASONING_DEFAULT", "none") or "none")
    param = _setting("LLM_REASONING_PARAM", "reasoning_effort")
    if key not in _THINKING_REJECTED and _setting("LLM_DISABLE_THINKING", True) and param:
        extra = dict(out.get("extra_body") or {})
        if param == "reasoning_effort":
            # уровень рассуждения задачи (28.12.2026): none — массовые, high — смысловые (LLM_REASONING_*)
            extra.setdefault("reasoning_effort", level)
        elif level == "none":
            # прежние модели: только выключение рассуждения через шаблон чата
            tpl = dict(extra.get("chat_template_kwargs") or {})
            tpl.setdefault("enable_thinking", False)
            extra["chat_template_kwargs"] = tpl
        out["extra_body"] = extra
    return out


def _fold_system(messages: Any) -> Any:
    """Длинные system-сообщения (≥ ``LLM_SYSTEM_AS_USER_CHARS`` символов) — в начало первого сообщения ``user``.

    Сервер prod_multimodal_llm (15.11.2026) на длинном system-промпте генерирует мусор («Register Register …»),
    а тот же текст в сообщении пользователя обрабатывает нормально и в 4–5 раз быстрее. По умолчанию порог 1 —
    переносятся все system-сообщения (мусор давал и 9-КБ фрагмент промпта). Список частей (текст + изображения)
    дополняется текстовой частью в начале.

    Args:
        messages: ``messages`` запроса.

    Returns:
        Any: Новый список сообщений (или исходный, если переносить нечего).
    """
    limit = int(_setting("LLM_SYSTEM_AS_USER_CHARS", 0) or 0)
    if not limit or not isinstance(messages, list):
        return messages
    long_sys = [m for m in messages if isinstance(m, dict) and m.get("role") == "system"
                and isinstance(m.get("content"), str) and len(m["content"]) >= limit]
    if not long_sys or not any(isinstance(m, dict) and m.get("role") == "user" for m in messages):
        return messages
    prefix = "\n\n".join(m["content"] for m in long_sys)
    out, folded = [], False
    for m in messages:
        if any(m is x for x in long_sys):
            continue
        if not folded and isinstance(m, dict) and m.get("role") == "user":
            content = m.get("content")
            if isinstance(content, list):
                content = [{"type": "text", "text": prefix}] + content
            else:
                content = f"{prefix}\n\n{content or ''}"
            m = {**m, "content": content}
            folded = True
        out.append(m)
    return out


def _nonce_prefix(messages: Any) -> Any:
    """Уникальная строка в начале первого сообщения (``LLM_PREFIX_NONCE``): запрос не совпадает началом с прежними.

    Сервер (vLLM) переиспользует посчитанное начало запроса (prefix caching). 15.11.2026 prod_multimodal_llm
    отвечал мусором («{ Register …», «{ductduct…») именно на началах, которые приложение уже отправляло — в любой
    роли и с любой схемой, — а те же промпты с другим началом обрабатывал нормально: похоже на испорченный кэш.
    Строка новая в каждом запросе, поэтому кэш не используется (сервер заново считает промпт).

    Args:
        messages: ``messages`` запроса.

    Returns:
        Any: Новый список сообщений (или исходный, если настройка выключена или сообщений нет).
    """
    if not _setting("LLM_PREFIX_NONCE", False) or not isinstance(messages, list) or not messages:
        return messages
    import uuid

    first = messages[0]
    if not isinstance(first, dict):
        return messages
    tag = f"Запрос {uuid.uuid4().hex[:12]}."
    content = first.get("content")
    if isinstance(content, list):
        content = [{"type": "text", "text": tag}] + content
    elif isinstance(content, str):
        content = f"{tag}\n\n{content}"
    else:
        return messages
    return [{**first, "content": content}] + list(messages[1:])


def _thinking_rejected(e: BaseException, key: str) -> bool:
    """Сервер отклонил ``chat_template_kwargs`` — запоминаем и повторяем без него (попытка не тратится).

    400 с упоминанием параметра — отказ сразу. 502/503 на запрос с параметром (28.12.2026: qwen4 на llmhub) —
    пробный повтор без него (:data:`_THINKING_PROBE`): результат фиксирует :func:`_thinking_probe_done`.

    Args:
        e: Исключение запроса.
        key: Ключ модели (сервер + модель).
    """
    msg = str(e)
    status = getattr(e, "status_code", None)
    if key in _THINKING_REJECTED or not _setting("LLM_DISABLE_THINKING", True):
        return False
    if status == 400 and ("chat_template_kwargs" in msg or "enable_thinking" in msg or "reasoning_effort" in msg):
        _THINKING_REJECTED.add(key)
        logger.warning(f"LLM {key}: сервер не принимает chat_template_kwargs — рассуждение не выключается")
        return True
    if status in (502, 503) and key not in _THINKING_PROBE \
            and time.monotonic() - _THINKING_PROBED_AT.get(key, -1e9) >= THINKING_REPROBE_SEC:
        _THINKING_PROBED_AT[key] = time.monotonic()
        _THINKING_PROBE.add(key)
        _THINKING_REJECTED.add(key)
        logger.warning(f"LLM {key}: {status} на запрос с enable_thinking=false — пробую без параметра")
        return True
    return False


def _has_thinking_param(request: Dict[str, Any]) -> bool:
    """В запросе есть ``chat_template_kwargs`` (отправлен с выключением рассуждения)."""
    extra = request.get("extra_body") or {}
    return any(k in extra or k in request for k in ("chat_template_kwargs", "reasoning_effort"))


def _thinking_probe_done(key: str, ok: bool) -> None:
    """Итог пробного повтора без ``chat_template_kwargs``: удался — параметр больше не отправляется этой модели;
    не удался — сервер недоступен сам по себе, параметр возвращается (следующий 5xx снова проверит)."""
    if key not in _THINKING_PROBE or key not in _THINKING_REJECTED:
        return
    if ok:
        logger.warning(f"LLM {key}: без enable_thinking ответ получен — модель не принимает параметр, рассуждение "
                       f"не выключается (уровень задаётся промптом)")
        _THINKING_PROBE.discard(key)
    else:
        _THINKING_REJECTED.discard(key)
        _THINKING_PROBE.discard(key)


def _boost_after_thinking(kwargs: Dict[str, Any], key: str) -> bool:
    """Пустой ответ из-за рассуждения (``finish_reason = length``): один повтор с бо́льшим лимитом ответа
    (``LLM_THINKING_RETRY_MAX_TOKENS``). Возвращает ``True``, если лимит увеличен."""
    # 28.12.2026 (qwen4): смысловая задача с уровнем рассуждения израсходовала лимит — повтор без рассуждения
    # (reasoning_effort = none), а не с тройным лимитом: на документах модель рассуждала и 9000 токенов (30 тыс.
    # символов) и всё равно отвечала пусто
    level = str(kwargs.get("_reasoning") or _setting("LLM_REASONING_DEFAULT", "none") or "none")
    if (level != "none" and _setting("LLM_REASONING_PARAM", "reasoning_effort") == "reasoning_effort"
            and key not in _THINKING_REJECTED and not kwargs.get("_unthinked")):
        kwargs["_reasoning"] = "none"
        kwargs["_unthinked"] = True
        logger.warning(f"LLM {key}: рассуждение ({level}) исчерпало лимит {kwargs.get('max_tokens')}; повтор без "
                       f"рассуждения")
        return True
    cap = int(_setting("LLM_THINKING_RETRY_MAX_TOKENS", 12000) or 0)
    cur = int(kwargs.get("max_tokens") or 0)
    if kwargs.get("_boosted") or not cap or cur >= cap:
        return False
    kwargs["max_tokens"] = min(cap, max(cur * 3, cur + 4000))
    kwargs["_boosted"] = True
    logger.warning(f"LLM {key}: ответ пуст — модель рассуждала до лимита {cur}; повтор с max_tokens={kwargs['max_tokens']}")
    return True


class _Text(str):
    """Текст ответа с признаками «пусто, потому что рассуждение исчерпало лимит» (``thinking_cut``) и «поток оборван
    на зацикливании» (``loop_cut``)."""
    thinking_cut = False
    loop_cut = False


def split_halves(text: str) -> List[str]:
    """Делит текст на две части по границе абзаца или строки ближе к середине (для :class:`ContextOverflow`).

    Args:
        text: Текст блока.

    Returns:
        List[str]: Две непустые части или исходный текст одним элементом, если делить нечего.
    """
    text = text or ""
    if len(text) < 200:
        return [text]
    mid = len(text) // 2
    cut = -1
    for sep in ("\n\n", "\n", ". ", " "):
        left, right = text.rfind(sep, 0, mid), text.find(sep, mid)
        cands = [c for c in (left, right) if c > len(text) // 5 and c < len(text) - len(text) // 5]
        if cands:
            cut = min(cands, key=lambda c: abs(c - mid)) + len(sep)
            break
    cut = cut if cut > 0 else mid
    return [p for p in (text[:cut], text[cut:]) if p.strip()]


def unavailable_text(text: str) -> bool:
    """Похожа ли текстовая причина отказа на недоступность сервера модели (для сводок без исключения)."""
    return bool(UNAVAILABLE_RE.search(text or ""))


def transient(error: BaseException) -> bool:
    """Временный сбой сервера: 5xx, 408/409/429, таймаут, обрыв соединения, а также 404 шлюза на
    ``/chat/completions`` — модель снята с шлюза на время перезапуска (в логах 12.10.2026: 504 → 500 → 503 → 404,
    после чего модель вернулась).

    Args:
        error: Исключение клиента.

    Returns:
        bool: ``True`` — имеет смысл повторить позже.
    """
    status = getattr(error, "status_code", None) or getattr(getattr(error, "response", None), "status_code", None)
    if isinstance(status, int):
        return status >= 500 or status in (404, 408, 409, 429)
    name = type(error).__name__.lower()
    return isinstance(error, (asyncio.TimeoutError, ConnectionError)) or any(
        k in name for k in ("timeout", "connection", "remoteprotocol", "readerror"))


class ModelUnavailable(RuntimeError):
    """Модель недоступна (5xx/таймаут после всех повторов): результат шага не получен из-за сервера, а не документа.

    Поднимается там, где «пустой» результат сохранился бы как окончательный (извлечение данных файла РМ): файл
    получает ``pipeline.status = failed`` и берётся повторно, а не записывается без данных навсегда.

    Поднимается после всех повторов клиента — поэтому всегда «повторы исчерпаны» (``async_retry`` его не повторяет).
    """

    llm_retries_exhausted = True


def mark_exhausted(error: BaseException) -> BaseException:
    """Помечает исключение: временный сбой сервера уже повторён до исчерпания попыток.

    ``configs.retry_utils.async_retry`` такое исключение больше не повторяет — иначе повторы перемножаются.

    Args:
        error: Последняя ошибка.

    Returns:
        BaseException: То же исключение.
    """
    try:
        setattr(error, RETRIES_EXHAUSTED_ATTR, True)
    except Exception:  # noqa: BLE001 — исключение без __dict__: повторы снаружи останутся как раньше
        pass
    return error


def retries_exhausted(error: BaseException) -> bool:
    """Повторял ли уже этот слой временный сбой сервера до исчерпания попыток (см. :func:`mark_exhausted`)."""
    return bool(getattr(error, RETRIES_EXHAUSTED_ATTR, False))


def _server_key(client: Any) -> str:
    """Ключ сервера модели для лимита и предохранителя (базовый URL клиента)."""
    return str(getattr(client, "base_url", "") or id(client))


def _model_key(key: str, kwargs: Dict[str, Any]) -> str:
    """Ключ предохранителя: сервер + модель (28.12.2026).

    llmhub отдаёт несколько моделей с одного адреса. Предохранитель по одному адресу ставил на паузу все модели, когда
    503 отдавала одна (prod_multimodal_llm отвечала, а очередь стояла по 300 с), и в журнале не было видно, какая
    модель недоступна. Лимит одновременных запросов (:func:`_gate`) остаётся общим на сервер.
    """
    model = kwargs.get("model")
    return f"{key} [{model}]" if model else key


def _gate(key: str) -> asyncio.Semaphore:
    """Семафор одновременных запросов к серверу в текущем цикле событий (Celery запускает новый цикл на задачу)."""
    per_loop = _gates.setdefault(asyncio.get_running_loop(), {})
    sem = per_loop.get(key)
    if sem is None:
        sem = per_loop[key] = asyncio.Semaphore(max(1, int(MAX_INFLIGHT)))
    return sem


async def _breaker_wait(key: str) -> None:
    """Ждёт, если предохранитель сервера сработал."""
    state = _breaker.get(key)
    if state and state.get("open_until", 0) > time.monotonic():
        wait = state["open_until"] - time.monotonic()
        logger.warning(f"LLM {key}: сервер перегружен, пауза {wait:.0f} с")
        await asyncio.sleep(wait)


def _breaker_record(key: str, ok: bool) -> None:
    """Учитывает результат запроса: успех сбрасывает счётчик, серия сбоев открывает паузу."""
    state = _breaker.setdefault(key, {"fails": 0, "pause": BREAKER_PAUSE[0], "open_until": 0.0})
    if ok:
        state.update(fails=0, pause=BREAKER_PAUSE[0])
        return
    state["fails"] += 1
    if state["fails"] >= BREAKER_FAILS:
        state["open_until"] = time.monotonic() + state["pause"]
        logger.warning(f"LLM {key}: {state['fails']} сбоя подряд — пауза {state['pause']:.0f} с")
        state["pause"] = min(state["pause"] * 2, BREAKER_PAUSE[1])
        state["fails"] = 0


class _Obj:
    """Простой объект ответа: атрибуты из ключевых аргументов (как у ответа SDK — ``choices[0].message.content``)."""

    def __init__(self, **kw: Any):
        """Атрибуты объекта."""
        self.__dict__.update(kw)

    def __repr__(self) -> str:   # pragma: no cover — для отладки
        return f"_Obj({self.__dict__!r})"


def _compress_ratio(text: str) -> float:
    """Степень сжатия текста zlib: у повторяющегося текста — десятки, у обычного JSON — 4–6."""
    import zlib

    data = text.encode("utf-8")
    return len(data) / max(1, len(zlib.compress(data, 6)))


class _LoopWatch:
    """Признак зацикливания потокового ответа: хвост ответа сжимается слишком хорошо два раза подряд."""

    def __init__(self):
        """Настройки — из ``configs.settings`` (``LLM_LOOP_*``)."""
        self.window = int(_setting("LLM_LOOP_WINDOW_CHARS", 3000))
        self.step = max(200, int(_setting("LLM_LOOP_STEP_CHARS", 1000)))
        self.ratio = float(_setting("LLM_LOOP_RATIO", 12.0))
        self.next_at = self.window
        self.hits = 0
        self.last_ratio = 0.0

    def check(self, total: int, tail: str) -> bool:
        """``True`` — хвост ответа повторяется. Проверка раз в ``step`` символов, начиная с ``window``.

        Args:
            total: Сколько символов ответа (и рассуждения) уже пришло.
            tail: Последние символы ответа (не меньше ``window``).
        """
        if total < self.next_at:
            return False
        self.next_at = total + self.step
        self.last_ratio = _compress_ratio(tail[-self.window:])
        self.hits = self.hits + 1 if self.last_ratio >= self.ratio else 0
        return self.hits >= 2


async def _create_streamed(raw: Any, kwargs: Dict[str, Any], key: str = "") -> Any:
    """``chat.completions.create`` потоком (``stream=True``), собранный в ответ того же вида, что без потока.

    Шлюз llmhub отвечает 504, если ответ не начался за 90 с; в потоке первые токены приходят сразу, и длинная
    генерация (извлечение до 4000 токенов) не обрывается шлюзом (``LLM_STREAM_RESPONSES``).

    Зацикливание (``LLM_LOOP_CUT``, :class:`_LoopWatch`) обрывает поток: ответ — то, что пришло, с
    ``finish_reason = "length"`` и ``loop_cut = True`` (вызывающий повторяет запрос со штрафом за повторы).

    Если клиент вернул не поток (заглушки тестов, сервер без потоков) — ответ возвращается как есть.

    Returns:
        Any: Объект с ``choices[0].message.content`` / ``reasoning_content``, ``choices[0].finish_reason``,
        ``usage``, ``model``, ``id``, ``loop_cut``.
    """
    stream = await raw.chat.completions.create(**{**kwargs, "stream": True})
    if hasattr(stream, "choices") or not hasattr(stream, "__aiter__"):
        return stream
    content: List[str] = []
    reasoning: List[str] = []
    finish = None
    usage = model = rid = None
    watch = _LoopWatch() if _setting("LLM_LOOP_CUT", False) else None
    tail = ""          # последние символы ответа и рассуждения — для проверки зацикливания
    total = 0
    loop_cut = False
    async for chunk in stream:
        usage = getattr(chunk, "usage", None) or usage
        model = getattr(chunk, "model", None) or model
        rid = getattr(chunk, "id", None) or rid
        for ch in getattr(chunk, "choices", None) or []:
            delta = getattr(ch, "delta", None)
            if delta is not None:
                piece = ""
                if getattr(delta, "content", None):
                    content.append(delta.content)
                    piece += delta.content
                r = getattr(delta, "reasoning_content", None) or getattr(delta, "reasoning", None)
                if r:
                    reasoning.append(r)
                    piece += r
                if piece and watch is not None:
                    total += len(piece)
                    tail = (tail + piece)[-watch.window * 2:]
                    loop_cut = watch.check(total, tail)
            finish = getattr(ch, "finish_reason", None) or finish
        if loop_cut:
            _count("loop_cut")
            logger.warning(f"LLM {key}: модель зациклилась — поток оборван на {total} символах "
                           f"(сжатие хвоста {watch.last_ratio:.0f}×)")
            close = getattr(stream, "close", None)
            if close is not None:
                try:
                    await close()   # закрыть соединение: сервер прекращает генерацию
                except Exception:  # noqa: BLE001 — ответ уже собран
                    pass
            finish = "length"
            break
    message = _Obj(role="assistant", content="".join(content), reasoning_content="".join(reasoning) or None,
                   tool_calls=None)
    return _Obj(id=rid, model=model, usage=usage, object="chat.completion", loop_cut=loop_cut,
                choices=[_Obj(index=0, message=message, finish_reason=finish)])


async def _bounded(coro: Any, what: str) -> Any:
    """Выполняет запрос к модели не дольше ``REQUEST_DEADLINE``; учитывает выполняющиеся запросы (``inflight``).

    Raises:
        asyncio.TimeoutError: Запрос превысил предел (временный сбой — вызывающий повторяет его).
    """
    CALLS["inflight"] += 1
    t = time.monotonic()
    try:
        return await asyncio.wait_for(coro, timeout=REQUEST_DEADLINE)
    except asyncio.TimeoutError:
        _count("deadline")
        logger.warning(f"LLM {what}: запрос дольше {REQUEST_DEADLINE} с — прерван")
        raise
    finally:
        CALLS["inflight"] -= 1
        _count("llm_sec", time.monotonic() - t)


async def _create(client: Any, stream: bool, kwargs: Dict[str, Any]) -> str:
    """Один запрос ``chat.completions.create`` без повторов SDK; при потоке собирает текст из чанков."""
    c = client.with_options(max_retries=0) if hasattr(client, "with_options") else client
    if not stream:
        resp = await c.chat.completions.create(**kwargs)
        return _log_empty(kwargs, resp.choices[0].message.content or "", resp.choices[0])
    parts: List[str] = []
    resp = await c.chat.completions.create(**kwargs, stream=True)
    if not hasattr(resp, "__aiter__"):  # сервер или обёртка вернули обычный ответ
        return _log_empty(kwargs, resp.choices[0].message.content or "", resp.choices[0])
    finish, reasoning = None, 0
    # Зацикливание (LLM_LOOP_CUT): без обрыва модель писала «{ductductduct…» до лимита — 12 тыс. символов
    # за 60–75 с на каждую попытку анализа рисков (15.11.2026; раньше проверка была только в _Completions.create)
    watch = _LoopWatch() if _setting("LLM_LOOP_CUT", False) else None
    tail, total, loop_cut = "", 0, False
    async for chunk in resp:
        if getattr(chunk, "choices", None):
            choice = chunk.choices[0]
            finish = getattr(choice, "finish_reason", None) or finish
            delta = getattr(choice, "delta", None)
            if delta is None:
                continue
            piece = ""
            if getattr(delta, "content", None):
                parts.append(delta.content)
                piece += delta.content
            r = getattr(delta, "reasoning_content", None) or getattr(delta, "reasoning", None)
            if isinstance(r, str):
                reasoning += len(r)
                piece += r
            if piece and watch is not None:
                total += len(piece)
                tail = (tail + piece)[-watch.window * 2:]
                loop_cut = watch.check(total, tail)
        if loop_cut:
            _count("loop_cut")
            logger.warning(f"LLM {kwargs.get('model')}: модель зациклилась — поток оборван на {total} символах "
                           f"(сжатие хвоста {watch.last_ratio:.0f}×)")
            close = getattr(resp, "close", None)
            if close is not None:
                try:
                    await close()   # закрыть соединение: сервер прекращает генерацию
                except Exception:  # noqa: BLE001 — ответ уже собран
                    pass
            out = _Text("".join(parts))
            out.loop_cut = True
            return out
    return _log_empty(kwargs, "".join(parts), None, finish, reasoning)


def _log_empty(kwargs: Dict[str, Any], text: str, choice: Any = None, finish: Any = None,
               reasoning: int = 0) -> str:
    """Возвращает текст ответа; пустой ответ записывает в журнал с причиной окончания и длиной рассуждения.

    Пустой ``content`` при ``finish_reason = length`` и длинном рассуждении — модель потратила лимит
    ``max_tokens`` на рассуждение; ``stop`` без рассуждения — сервер не применил схему ответа или модель ответила
    пусто (02.11.2026: prod_multimodal_llm, около половины ответов пустые).

    Args:
        kwargs: Параметры запроса (``model``, ``max_tokens``, схема).
        text: Текст ответа.
        choice: ``choices[0]`` обычного ответа (из него берутся причина и рассуждение).
        finish: Причина окончания потокового ответа.
        reasoning: Длина рассуждения в потоковом ответе.

    Returns:
        str: ``text``; пустой — :class:`_Text` с признаком ``thinking_cut``.
    """
    if not text:
        if choice is not None:
            finish = getattr(choice, "finish_reason", None)
            msg = getattr(choice, "message", None)
            r = getattr(msg, "reasoning_content", None) or getattr(msg, "reasoning", None)
            reasoning = len(r) if isinstance(r, str) else 0
        logger.warning(f"LLM {kwargs.get('model')}: пустой ответ (finish_reason={finish}, рассуждение {reasoning} "
                       f"симв., max_tokens={kwargs.get('max_tokens')}, схема={'да' if _has_schema(kwargs) else 'нет'})")
        out = _Text(text)
        out.thinking_cut = finish == "length" and reasoning > 0
        return out
    return text


def _has_schema(kwargs: Dict[str, Any]) -> bool:
    """Запрос со схемой ответа (``guided_json`` / ``response_format``)."""
    extra = kwargs.get("extra_body") or {}
    return bool(extra.get("guided_json") or kwargs.get("response_format") or extra.get("response_format"))


async def call_llm(client: Any, retries: int = len(RETRY_DELAYS) + 1, **kwargs: Any) -> str:
    """Запрос к модели, устойчивый к перегрузке: поток, лимит, предохранитель, паузы между попытками.

    Ошибки, не связанные с перегрузкой (400 и т. п.), не повторяются и пробрасываются сразу.

    Args:
        client: OpenAI-совместимый асинхронный клиент.
        retries: Число попыток при временных сбоях сервера.
        **kwargs: Параметры ``chat.completions.create``.

    Returns:
        str: Текст ответа.

    Raises:
        Exception: Постоянная ошибка или последняя временная после исчерпания попыток.
    """
    # уровень рассуждения клиента смысловых задач (llm_json.reasoning_llm, 28.12.2026)
    if getattr(client, "reasoning_level", None) and "_reasoning" not in kwargs:
        kwargs = {**kwargs, "_reasoning": client.reasoning_level}
    client = getattr(client, "inner_client", client)
    client = getattr(client, "raw_client", client)   # ResilientClient: без вложенных повторов
    kwargs = dict(kwargs)
    key = _server_key(client)
    bkey = _model_key(key, kwargs)   # предохранитель и журнал — по модели
    stream = bool(STREAM)
    last: Optional[BaseException] = None
    retries = max(1, retries)
    extra = 0   # смена потока / уменьшение ответа — не считаются попытками
    for attempt in range(retries + 5):
        if attempt - extra >= retries:
            break
        await _breaker_wait(bkey)
        _count("requests")
        sent_param = True   # до сборки запроса — как с параметром (проба не решается)
        try:
            async with _gated(key):
                # запрос собирается после ожидания очереди: проба могла убрать параметр, пока ждали.
                # Пробу «без enable_thinking» решает только запрос, ушедший без параметра (28.12.2026: параллельные
                # запросы с параметром, отправленные до пробы, отменяли её своим 503)
                request = _sdk(kwargs, bkey)
                sent_param = _has_thinking_param(request)
                text = await _bounded(_create(client, stream, request), key)
            _breaker_record(bkey, True)
            if not sent_param:
                _thinking_probe_done(bkey, True)
            if getattr(text, "thinking_cut", False) and _boost_after_thinking(kwargs, bkey):
                extra += 1
                continue
            if getattr(text, "loop_cut", False) and not kwargs.get("_penalized"):
                # поток оборван на зацикливании — один повтор со штрафом за повторяющиеся токены;
                # повторное зацикливание возвращается как есть (разбор ответа решит, повторять ли дальше)
                from configs.llm_repetition import penalized

                kwargs = {**penalized(kwargs), "_penalized": True}
                logger.warning(f"LLM {key}: повтор запроса со штрафом за повторы после зацикливания")
                extra += 1
                continue
            return str(text)
        except Exception as e:  # noqa: BLE001
            if _thinking_rejected(e, bkey):
                extra += 1
                continue
            if stream and getattr(e, "status_code", None) == 400 and "stream" in str(e).lower():
                logger.warning(f"LLM {key}: поток не поддерживается, перехожу на обычный ответ")
                stream = False
                extra += 1
                continue
            _count("failed")
            if fit_output(e, kwargs):   # переполнение контекста: меньший ответ или ContextOverflow
                extra += 1
                continue
            if not transient(e):
                raise
            last = e
            _breaker_record(bkey, False)
            if not sent_param:
                _thinking_probe_done(bkey, False)
            if attempt - extra < retries - 1:
                delay = RETRY_DELAYS[min(attempt - extra, len(RETRY_DELAYS) - 1)] * random.uniform(0.8, 1.3)
                logger.warning(f"LLM {bkey}: {type(e).__name__} ({getattr(e, 'status_code', '')}), "
                               f"попытка {attempt - extra + 1}/{retries}, ждём {delay:.0f} с")
                await asyncio.sleep(delay)
    raise mark_exhausted(last) if last else RuntimeError("LLM: попытки исчерпаны")


class _Completions:
    """``chat.completions`` с устойчивым ``create``: лимит, предохранитель, паузы между попытками."""

    def __init__(self, raw: Any, retries: Optional[int] = None):
        """Запоминает исходный клиент (без повторов SDK) и число попыток (``None`` — ``PROXY_RETRIES``)."""
        self._raw = raw
        self._retries = retries

    async def create(self, **kwargs: Any) -> Any:
        """Как ``AsyncOpenAI.chat.completions.create``, но 504 / 5xx / таймауты повторяются с паузой (по умолчанию
        4 попытки с паузами 5 → 15 → 45 с, ``PROXY_RETRIES``), не больше ``MAX_INFLIGHT`` запросов
        одновременно, при серии сбоев — общая пауза всех запросов процесса. Последняя ошибка помечается
        (:func:`mark_exhausted`), и ``async_retry`` вызывающего её не повторяет.

        Потоковый запрос (``stream=True``) передаётся как есть (повторяет его вызывающий, например ``call_llm``).

        Returns:
            Any: Ответ SDK (тот же тип, что у исходного клиента).
        """
        if kwargs.get("stream"):
            return await self._raw.chat.completions.create(**kwargs)
        kwargs = dict(kwargs)
        key = _server_key(self._raw)
        bkey = _model_key(key, kwargs)   # предохранитель и журнал — по модели
        # Сбои сервера повторяются только здесь (PROXY_RETRIES): исчерпав попытки, исключение помечается, и
        # async_retry вызывающего (вызовы экспертизы) его не повторяет — повторы не перемножаются
        retries = max(1, int(self._retries if self._retries is not None else PROXY_RETRIES))
        last: Optional[BaseException] = None
        extra = 0   # повторы из-за уменьшения ответа (не считаются попытками)
        for attempt in range(retries + 4):
            if attempt - extra >= retries:
                break
            await _breaker_wait(bkey)
            _count("requests")
            sent_param = True   # до сборки запроса — как с параметром (проба не решается)
            try:
                async with _gated(key):
                    request = _sdk(kwargs, bkey)
                    sent_param = _has_thinking_param(request)   # см. первый вызов: пробу решает запрос без параметра
                    # потоком: шлюз не обрывает длинную генерацию по таймауту начала ответа (504 через 90 с)
                    call = (_create_streamed(self._raw, request, key) if _setting("LLM_STREAM_RESPONSES", False)
                            else self._raw.chat.completions.create(**request))
                    resp = await _bounded(call, key)
                _breaker_record(bkey, True)
                if not sent_param:
                    _thinking_probe_done(bkey, True)
                choice = (getattr(resp, "choices", None) or [None])[0]
                text = _log_empty(kwargs, getattr(getattr(choice, "message", None), "content", None) or "", choice) \
                    if choice is not None else "-"
                if getattr(text, "thinking_cut", False) and _boost_after_thinking(kwargs, bkey):
                    extra += 1
                    continue
                if getattr(resp, "loop_cut", False) and not kwargs.get("_penalized"):
                    # поток оборван на зацикливании — один повтор со штрафом за повторяющиеся токены
                    from configs.llm_repetition import penalized

                    kwargs = {**penalized(kwargs), "_penalized": True}
                    logger.warning(f"LLM {key}: повтор запроса со штрафом за повторы после зацикливания")
                    extra += 1
                    continue
                return resp
            except Exception as e:  # noqa: BLE001
                if _thinking_rejected(e, bkey):
                    extra += 1
                    continue
                _count("failed")
                if fit_output(e, kwargs):   # переполнение контекста: меньший ответ (попытка не тратится)
                    extra += 1
                    continue
                if not transient(e):
                    raise
                last = e
                _breaker_record(bkey, False)
                if not sent_param:
                    _thinking_probe_done(bkey, False)
                if attempt - extra < retries - 1:
                    delay = RETRY_DELAYS[min(attempt - extra, len(RETRY_DELAYS) - 1)] * random.uniform(0.8, 1.3)
                    logger.warning(f"LLM {bkey}: {type(e).__name__} ({getattr(e, 'status_code', '')}), "
                                   f"попытка {attempt - extra + 1}/{retries}, ждём {delay:.0f} с")
                    await asyncio.sleep(delay)
        raise mark_exhausted(last) if last else RuntimeError("LLM: попытки исчерпаны")


class ResilientClient:
    """Обёртка ``AsyncOpenAI`` для всего сервиса: ``chat.completions.create`` устойчив к перегрузке шлюза,
    встроенные повторы SDK (через ~0,5–1 с) отключены. Остальные атрибуты — от исходного клиента.

    Args:
        raw: ``AsyncOpenAI``.
        retries: Попыток на запрос при 5xx / 404 перезапуска модели / таймауте (``None`` — ``PROXY_RETRIES``,
            по умолчанию 4). Ночной риск-мониторинг ждёт дольше (``configs.settings.LLM_PROXY_RETRIES``, 6): перезапуск
            модели длится минуты, и с двумя попытками страницы OCR и блоки извлечения терялись.
    """

    def __init__(self, raw: Any, retries: Optional[int] = None):
        """Отключает повторы SDK и подменяет ``chat.completions``."""
        raw = getattr(raw, "raw_client", raw)
        self.raw_client = raw.with_options(max_retries=0) if hasattr(raw, "with_options") else raw
        self.retries = retries
        self.chat = type("Chat", (), {})()
        self.chat.completions = _Completions(self.raw_client, retries)

    def with_options(self, **kwargs: Any) -> "ResilientClient":
        """Копия с другими параметрами SDK (повторы SDK остаются выключенными)."""
        kwargs["max_retries"] = 0
        return ResilientClient(self.raw_client.with_options(**kwargs), self.retries)

    def __getattr__(self, name: str) -> Any:
        """Прочие атрибуты (``base_url``, ``models`` …) — от исходного клиента."""
        return getattr(self.raw_client, name)


def resilient(client: Any) -> Any:
    """Оборачивает клиент в ``ResilientClient`` (если ``RESILIENT``)."""
    if isinstance(client, ResilientClient) or not RESILIENT:
        return client
    return ResilientClient(client)
