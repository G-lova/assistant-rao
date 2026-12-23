"""Повторный разбор фактов XML без модели: контрольные проверки (18.11.2026) и сведения об исполнении контрактов
(21.12.2026, даты подписания документов о приёмке для CTR-017 — ``kind = executions``).

Зачем. Факты проверок (``ai_analysis.facts``: номер, список закупок, ИНН заказчиков, результат, предписание)
строятся при анализе XML один раз. Исправления разбора (``xml_events.check_facts``) не меняют факты уже
загруженных документов — их нужно пересобрать. Пересборка не требует модели и не трогает остальной анализ:
``risk_monitoring.control_checks`` читает только ``ai_analysis.facts`` этих XML.

Что делает. Для документов ``checkResult`` / ``unplannedCheck`` / ``unplannedCheckCancel`` / ``eventResult`` за
период: читает XML из архива ЕИС, заново строит факты (:func:`xml_events.extract_facts`) и перезаписывает только
ветку ``facts`` в сохранённом ``ai_analysis``, оставляя остальное без изменений. Идемпотентно: повторный запуск
даёт тот же результат. Модель и эмбеддинги не вызываются.

Запуск — через эндпоинт ``POST /risk-monitoring/checks/reparse`` или задачу ``rm_reparse_checks_task`` (окружение —
как у остального API, заголовком ``X-API-Database``), поэтому выкладка через CI/CD достаточна: отдельный скрипт в
контейнере прода не нужен.
"""
import asyncio
import json
import time
from typing import Any, Dict, Optional

from risk_monitoring import progress, xml_events
from risk_monitoring.xml_event_analyzer import EXTERNAL_TABLE


def rebuilt_ai_analysis(current: Any, tag: str, body: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Пересобирает ветку ``facts`` в сохранённом ``ai_analysis`` по заново разобранному XML.

    Перезаписывается только ``facts``; все остальные ветки (``pipeline``, ``event``, ``risks`` …) сохраняются как
    есть. Если по XML фактов нет (например, извещение без закупок) — ветка ``facts`` удаляется. Возвращает ``None``,
    когда перезаписывать нечего (факты не изменились, либо их нет и в сохранённом анализе не было): лишнюю запись
    не делаем.

    Args:
        current: Текущий ``ai_analysis`` — словарь или строка JSON (или ``None`` / пусто).
        tag: Тег документа (:func:`xml_events.parse_xml`).
        body: Нормализованное тело XML.

    Returns:
        Optional[Dict[str, Any]]: Новый ``ai_analysis`` словарём или ``None``, если изменений не требуется.
    """
    if isinstance(current, str):
        try:
            ai = json.loads(current) if current else {}
        except (TypeError, ValueError):
            ai = {}
    else:
        ai = current if isinstance(current, dict) else {}
    facts = xml_events.extract_facts(tag, body)
    old = ai.get("facts") if isinstance(ai.get("facts"), dict) else {}
    if facts == old:
        return None  # ничего не изменилось
    if not facts and not old:
        return None
    new = dict(ai)
    if facts:
        new["facts"] = facts
    else:
        new.pop("facts", None)
    return new


def _now() -> float:
    """Монотонные часы (отдельной функцией — подменяется в тестах, не трогая часы цикла asyncio)."""
    return time.monotonic()


QUERIES = {"checks": "checks_for_reparse.sql", "executions": "executions_for_reparse.sql"}


async def reparse(analyzer: Any, since: str, *, push: bool = True, kind: str = "checks",
                  budget_sec: Optional[float] = None, concurrency: Optional[int] = None) -> Dict[str, Any]:
    """Пересобирает факты XML за период и записывает изменившиеся обратно.

    Переиспользует низкоуровневые средства :class:`xml_event_analyzer.XmlEventAnalyzer`: ``_query`` (чтение из
    внешней БД), ``_parse`` (чтение и разбор XML из архива) и ``risk_api.patch_ai_analysis`` (запись только
    ``ai_analysis``). Своего транспорта и SQL не заводит. Анализатор создавать с ``use_llm=False``.

    23.12.2026: XML обрабатываются параллельно (``concurrency``, по умолчанию ``RM_REPARSE_CONCURRENCY``), разобранное
    тело XML сразу освобождается, а по исчерпании ``budget_sec`` пересборка останавливается и возвращает счётчики
    с ``stopped = True`` вместо падения задачи по лимиту времени. Каждый XML записывается сразу, поэтому повторный
    запуск продолжает: для ``executions`` уже пересобранные XML отбираются запросом заново не будут.

    Args:
        analyzer: Экземпляр ``XmlEventAnalyzer``.
        since: Начало периода ``ГГГГ-ММ-ДД``.
        push: Записывать результат (``False`` — только посчитать, для проверки).
        kind: Какие XML: ``checks`` — документы проверок, ``executions`` — сведения об исполнении контрактов.
        budget_sec: Время на пересборку, с (``None`` — без ограничения).
        concurrency: Сколько XML обрабатывать одновременно.

    Returns:
        Dict[str, Any]: ``total`` (отобрано), ``scanned`` (просмотрено), ``updated`` (переписано), ``unchanged``,
        ``errors``, ``stopped`` (остановлено по времени), ``left`` (не просмотрено).
    """
    from configs import settings

    # два позиционных биндинга без list-маркеров: префикс пути архива (CONCAT) и начало периода
    if kind not in QUERIES:
        raise ValueError(f"неизвестный вид пересборки: {kind}")
    rows = await analyzer._query(QUERIES[kind], head=[analyzer.storage_path, since])
    cnt = {"scanned": 0, "updated": 0, "unchanged": 0, "errors": 0}
    deadline = _now() + budget_sec if budget_sec else None
    stopped = False
    sem = asyncio.Semaphore(max(1, int(concurrency or getattr(settings, "RM_REPARSE_CONCURRENCY", 8))))
    progress.subject(f"пересборка фактов ({kind}) с {since} ({len(rows)})")

    async def one(r: Dict[str, Any]) -> None:
        """Один XML: разбор, сравнение фактов, запись изменившегося."""
        nonlocal stopped
        async with sem:
            if deadline is not None and _now() > deadline:
                stopped = True
                return
            cnt["scanned"] += 1
            try:
                tag, _, body, _ = await analyzer._parse(r)
                new_ai = rebuilt_ai_analysis(r.get("ai_analysis"), tag, body)
                if new_ai is None:
                    cnt["unchanged"] += 1
                    return
                if push:
                    await analyzer.risk_api.patch_ai_analysis(EXTERNAL_TABLE, int(r["id"]), new_ai)
                cnt["updated"] += 1
            except Exception as e:  # noqa: BLE001 — один битый XML не должен останавливать пересборку
                cnt["errors"] += 1
                progress.note(f"XML {r.get('id')}: {e}")
            finally:
                # тело XML больше не нужно: без этого за прогон в памяти копятся все разобранные XML
                cache = getattr(analyzer, "_cache", None)
                if callable(cache):
                    getattr(cache(), "parsed", {}).pop(int(r["id"]), None)
                r.pop("ai_analysis", None)

    await asyncio.gather(*(one(r) for r in rows))
    return {"total": len(rows), **cnt, "stopped": stopped, "left": len(rows) - cnt["scanned"]}
