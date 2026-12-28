"""Ссылки на файлы ЕИС: новый механизм скачивания публичных файлов (Альбом ТФФ 17.0, раздел 5.2).

С 23.12.2026 ссылки в XML ЕИС больше не ведут на открытую часть сайта, а с 01.01.2027 файлы отдаются только так:

    GET https://int.zakupki.gov.ru/eis-integration/filestore/public/file/<subsystem>/<uid>

без аутентификации; ``uid`` — 32 шестнадцатеричных символа. Ошибки (файл не найден, не опубликован, неверный uid)
приходят с **HTTP 200** и JSON ``{"status": "ERROR", "message": …}`` — такой ответ нельзя сохранять как файл
(:func:`error_message`).

Прежние ссылки вида ``https://zakupki.gov.ru/44fz/filestore/public/1.0/download/<subsystem>/file.html?uid=<uid>``
(``risk_monitoring_files.source_url``) переводятся на новый адрес (:func:`new_url`).
"""
import json
import re
from typing import Optional
from urllib.parse import parse_qs, urlsplit

NEW_BASE = "https://int.zakupki.gov.ru/eis-integration/filestore/public/file"
_UID_RE = re.compile(r"[0-9A-Fa-f]{32}")
_OLD_PATH_RE = re.compile(r"/filestore/public/[^/]+/download/([A-Za-z0-9_]+)/file\.html$")


def new_url(url: Optional[str]) -> Optional[str]:
    """Старая ссылка на файл ЕИС → новый адрес скачивания; прочие ссылки (печатные формы, хранилище) — как есть.

    Args:
        url: Ссылка из XML ЕИС (``source_url``).

    Returns:
        Optional[str]: ``…/eis-integration/filestore/public/file/<subsystem>/<uid>`` или исходная ссылка.
    """
    if not url:
        return url
    parts = urlsplit(url)
    if not parts.netloc.lower().endswith("zakupki.gov.ru"):
        return url
    m = _OLD_PATH_RE.search(parts.path)
    uid = (parse_qs(parts.query).get("uid") or [""])[0]
    if not m or not _UID_RE.fullmatch(uid):
        return url
    return f"{NEW_BASE}/{m.group(1).lower()}/{uid.upper()}"


def error_message(content: bytes, content_type: str = "") -> Optional[str]:
    """Текст ошибки, если тело ответа нового механизма — JSON ``{"status": "ERROR"}`` (приходит с HTTP 200).

    Args:
        content: Тело ответа.
        content_type: Заголовок ``Content-Type``.

    Returns:
        Optional[str]: ``message`` из ответа или ``None`` — это файл.
    """
    if len(content) > 4096 or not content.lstrip()[:1] == b"{":
        return None
    try:
        data = json.loads(content.decode("utf-8", "replace"))
    except ValueError:
        return None
    if isinstance(data, dict) and str(data.get("status")).upper() == "ERROR":
        return str(data.get("message") or "файл ЕИС недоступен")
    return None
