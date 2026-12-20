"""Реестр лиц, привлечённых по ст. 19.28 КоАП РФ: свежесть, дата появления записи и событие включения (17.12.2026).

Портал каждую ночь скачивает файл реестра со страницы ЕИС (``rgp_import_runs`` → ``rgp_snapshots`` →
``rgp_entries``) и сверяет с ним ``zakupki_black_lists`` (``last_seen_at``, ``removed_at``). Сервис использует:

* ``zakupki_black_lists`` — записи для REG-001 (``black_list.sql``; снятые раньше двух лет — не учитываются);
* ``rgp_snapshots`` / ``rgp_import_runs`` — свежесть реестра (:func:`status`): дата последнего файла, давность
  удачной загрузки, последняя ошибка; реестр старше ``RGP_STALE_DAYS`` — пометка в сводке дня и оговорка у REG-001;
* ``rgp_entries`` — дата, когда запись впервые появилась в файле реестра ЕИС (:func:`merge_first_seen`): в
  доказательстве REG-001 и в событии RGP-001 «Поставщик включён в реестр 19.28 КоАП» (:func:`contract_events`).

Дата появления известна только для записей, появившихся после первой загрузки портала
(``first_publication_date``): записи из первого файла были в реестре и раньше — для них ``first_seen = None``.

Чистые функции — тесты ``tests/test_rm_registry_1928_1217.py``.
"""
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

EVENT_CODE = "RGP-001"


def _d(value: Any) -> Optional[date]:
    """Дата из значения БД (date / datetime / строка ``ГГГГ-ММ-ДД…``)."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "")[:10]
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def status(row: Optional[Dict[str, Any]], today: Optional[date] = None, stale_days: int = 3) -> Dict[str, Any]:
    """Свежесть реестра по ``rgp_status.sql``.

    Args:
        row: Строка запроса (``None`` — таблиц загрузок нет или запрос не выполнен).
        today: Дата проверки (для тестов).
        stale_days: Сколько дней без удачной загрузки — уже «устарел».

    Returns:
        Dict[str, Any]: ``publication_date`` (дата последнего файла реестра), ``last_ok_at``, ``days_since``
        (дней с последней удачной загрузки), ``stale``, ``last_error`` / ``last_error_at`` (если ошибка позже
        удачной загрузки), ``first_publication_date``; ``known = false`` — сведений о загрузках нет.
    """
    today = today or date.today()
    if not row or not (row.get("last_ok_at") or row.get("publication_date")):
        return {"known": False, "stale": None}
    ok = _d(row.get("last_ok_at"))
    days = (today - ok).days if ok else None
    err_at = row.get("last_error_at")
    error_after_ok = bool(row.get("last_error")) and (not ok or (_d(err_at) or date.min) >= ok)
    return {
        "known": True,
        "publication_date": str(_d(row.get("publication_date")) or "") or None,
        "first_publication_date": str(_d(row.get("first_publication_date")) or "") or None,
        "last_ok_at": str(row.get("last_ok_at") or "")[:19] or None,
        "days_since": days,
        "stale": days is None or days > stale_days,
        "last_error": row.get("last_error") if error_after_ok else None,
        "last_error_at": str(err_at or "")[:19] or None if error_after_ok else None,
    }


def _key(inn: Any, deal: Any, begin: Any) -> Tuple[str, str, str]:
    """Ключ записи реестра: ИНН, номер дела, дата начала."""
    return str(inn or "").strip(), str(deal or "").strip(), str(_d(begin) or "")


def merge_first_seen(black: Sequence[Dict[str, Any]], first_rows: Sequence[Dict[str, Any]],
                     first_publication_date: Optional[str]) -> List[Dict[str, Any]]:
    """Добавляет к записям ``black_list.sql`` дату появления в файле реестра ЕИС (``rgp_first_seen.sql``).

    Args:
        black: Записи ``zakupki_black_lists``.
        first_rows: ``inn``, ``deal_number``, ``date_begin``, ``first_seen``.
        first_publication_date: Дата первого загруженного файла реестра: запись, появившаяся в нём, была в реестре
            и раньше — ``first_seen = None``.

    Returns:
        List[Dict[str, Any]]: Копии записей с ``first_seen`` (``ГГГГ-ММ-ДД`` или ``None``).
    """
    first = {_key(r.get("inn"), r.get("deal_number"), r.get("date_begin")): _d(r.get("first_seen"))
             for r in first_rows}
    floor = _d(first_publication_date)
    out = []
    for b in black:
        seen = first.get(_key(b.get("inn"), b.get("deal_number"), b.get("date_begin")))
        known = seen if seen and (floor is None or seen > floor) else None
        out.append({**b, "first_seen": known.isoformat() if known else None})
    return out


def new_entries(rows: Sequence[Dict[str, Any]], first_publication_date: Optional[str]) -> List[Dict[str, Any]]:
    """Новые записи реестра (``rgp_new_entries.sql``) без записей первого файла (они не новые)."""
    floor = _d(first_publication_date)
    out = []
    for r in rows:
        seen = _d(r.get("first_seen"))
        if seen and (floor is None or seen > floor):
            out.append({"inn": str(r.get("inn") or "").strip(), "kpp": r.get("kpp"), "name": r.get("name"),
                        "deal_number": r.get("deal_number"), "date_begin": str(_d(r.get("date_begin")) or "") or None,
                        "first_seen": seen.isoformat()})
    return out


def contract_events(black: Sequence[Dict[str, Any]], supplier_inn: Optional[str],
                    contract_date: Optional[date]) -> List[Dict[str, Any]]:
    """События ленты закупки: поставщик включён в реестр 19.28 после заключения контракта.

    Запись, действовавшая на дату контракта, — это REG-001 (риск), а не событие. Событие — включение в реестр
    во время исполнения: дата события — появление в файле реестра ЕИС (``first_seen``), иначе ``date_begin``.

    Args:
        black: Записи реестра (с ``first_seen`` — :func:`merge_first_seen`).
        supplier_inn: ИНН поставщика.
        contract_date: Дата заключения контракта (``None`` — контракта нет, событий нет).

    Returns:
        List[Dict[str, Any]]: Элементы ``events`` (формат :func:`contract_package.events_feed`), ``xml_id = None``.
    """
    inn = str(supplier_inn or "").strip()
    if not inn or not contract_date:
        return []
    out = []
    for b in black:
        if str(b.get("inn") or "").strip() != inn:
            continue
        begin = _d(b.get("date_begin"))
        if not begin or begin < contract_date:
            continue
        when = b.get("first_seen") or begin.isoformat()
        out.append({
            "xml_id": None, "code": EVENT_CODE, "title": "Поставщик включён в реестр 19.28 КоАП",
            "importance": "high", "event_at": when, "eis_version": None,
            "summary": f"Поставщик включён в реестр лиц, привлечённых по ст. 19.28 КоАП РФ: дело "
                       f"{b.get('deal_number')}, действует с {begin.isoformat()}"
                       + (f", в реестре ЕИС с {b['first_seen']}" if b.get("first_seen") else "") + ".",
            "print_form_file_id": None, "black_list_id": b.get("id"), "source": "registry_1928",
        })
    return out
