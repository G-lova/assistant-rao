"""Сборка ``ai_analysis`` для внешней БД: AI-паспорт документа и общий формат рисков.

Чистые функции без сети и БД — их покрывают тесты ``tests/test_rm_passport.py``.

Формат согласован с паспортом документа во внешней системе (ветка ``feature/rm-document-passport``):
интерфейс читает ``doc_type``, ``readability``, ``analyzed_at``, ``model``, ``resume``, ``confidence``,
``raw_data`` (с ``evidence``), ``total_doc_risk``, ``risks[]`` (``rule_id``, ``title``, ``description``,
``level``, ``confidence``, ``law``, ``evidence``, ``verification_needed``) и ``similar_doc_ids[]``
(``id``, ``similarity``). Остальные блоки (``passport``, ``version_changes``, ``risk_profile``,
``pipeline``) — расширение по концепции риск-мониторинга (гл. 6.4.6.10, 18.4–18.12); интерфейс
их пока не показывает и собирает в ``unknown_keys``.

Эмбеддинги во внешнюю БД не отправляются (хранятся в Postgres сервиса, ``ai_document_chunks``).
"""
import datetime
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence

from risk_monitoring import risk_catalog

SCHEMA_VERSION_FILE = "rm-file-1"
SCHEMA_VERSION_XML = "rm-xml-1"

MAX_EVIDENCE_PER_RISK = 5
# цитат у риска с несколькими находками: по одной на каждую находку, но не больше этого числа. Было 20 — находки
# сверх 20-й оставались без цитаты («цитат нет» в панели риска; DOC-010 закупки 0346100001325000019: 59 находок,
# 20 цитат), 13.11.2026
MAX_EVIDENCE_MULTI = 100


def _quote_key(ev: Any) -> str:
    """Цитата для сравнения находок: нижний регистр, без пунктуации и лишних пробелов; короче 15 символов — пусто."""
    frag = ev.get("fragment") if isinstance(ev, dict) else None
    key = " ".join(re.sub(r"[^\w]+", " ", str(frag or "").lower()).split())
    return key if len(key) >= 15 else ""


def now_iso() -> str:
    """Текущее время в ISO-формате (секунды, локальное время сервиса)."""
    return datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def iso_tz(value: Optional[str] = None) -> Optional[str]:
    """Время ISO 8601 с часовым поясом сервиса (API daily-runs требует пояс): ``2026-10-21T14:00:00`` →
    ``2026-10-21T14:00:00+03:00``; без значения — текущее время; уже с поясом — как есть."""
    if value is None:
        return datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    dt = datetime.datetime.fromisoformat(str(value))
    return (dt if dt.tzinfo else dt.astimezone()).isoformat(timespec="seconds")


def as_text_list(value: Any) -> List[str]:
    """Список строк из ответа модели: модель иногда отдаёт число, строку или ``null`` вместо массива
    (XML 3209, 15.10.2026: ``verification_needed = 1`` → ``TypeError: 'int' object is not iterable``).

    Args:
        value: Значение поля.

    Returns:
        List[str]: Непустые строки.
    """
    if value is None or isinstance(value, bool):
        return []
    if isinstance(value, (list, tuple, set)):
        return [str(v).strip() for v in value if v is not None and str(v).strip()]
    text = str(value).strip()
    return [text] if text and not re.fullmatch(r"\d+(\.\d+)?", text) else []


def clamp01(value: Any) -> Optional[float]:
    """Приводит число к диапазону 0–1; проценты (> 1) делит на 100.

    Args:
        value: Число, строка с числом или ``None``.

    Returns:
        Optional[float]: Значение 0–1 (4 знака) или ``None``.
    """
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if v > 1:
        v = v / 100.0
    return round(min(1.0, max(0.0, v)), 4)


def pipeline_block(stage: str, status: str, model: Optional[str], prompt_versions: Optional[Dict[str, str]] = None,
                   previous_scope_id: Optional[int] = None, debug: bool = False, attempt: int = 1,
                   result: Optional[str] = None, error: Optional[str] = None,
                   export_date: Optional[str] = None) -> Dict[str, Any]:
    """Служебный блок ``pipeline``: по нему пайплайн понимает, что документ уже проанализирован.

    Args:
        stage: Этап (``S1a`` — XML-событие, ``S1b`` — файл).
        status: ``completed`` / ``failed`` / ``skipped``.
        model: Модель LLM.
        prompt_versions: Версии промптов по видам анализа.
        previous_scope_id: id предыдущей версии документа (файла или XML), если она найдена.
        debug: Повторный анализ в режиме отладки.
        attempt: Номер попытки.
        result: Уточнение результата (``no_text`` и т. п.).
        error: Текст ошибки для ``failed``.
        export_date: Дата выгрузки ЕИС (для ночного прогона).

    Returns:
        Dict[str, Any]: Блок ``pipeline``.
    """
    block = {
        "schema_version": SCHEMA_VERSION_FILE if stage == "S1b" else SCHEMA_VERSION_XML,
        "catalog_version": risk_catalog.CATALOG_VERSION,
        "stage": stage,
        "status": status,
        "attempt": attempt,
        "debug": bool(debug),
        "previous_scope_id": previous_scope_id,
        "model": model,
        "prompt_versions": prompt_versions or {},
        "analyzed_at": now_iso(),
    }
    if result:
        block["result"] = result
    if error:
        block["error"] = error[:500]
    if export_date:
        block["export_date"] = export_date
    return block


# ------------------------------------------------------------------------------ риски

def to_external_risks(compact_risks: Iterable[Dict[str, Any]], source: str = "ai_file", fz: Any = None) -> List[Dict[str, Any]]:
    """Переводит риски ``DocumentRiskAnalyzer.to_compact`` во внешний формат ``risks[]``.

    Несколько фрагментов одного кода объединяются в один риск: во внешней БД уникальность
    по ``(file_id, rule_id)``. Уровень — максимальный, цитаты — списком (до 5).

    Args:
        compact_risks: Риски с полями ``code``, ``severity``, ``title``, ``explanation``, ``fragment``,
            ``section``, ``page``, ``confidence``, ``law``, ``verification_needed``.
        source: Источник риска (``ai_file``, ``version_diff``, ``rule``, ``ai_event``).
        fz: Закон закупки (44 / 223) — для выбора нормы из каталога.

    Returns:
        List[Dict[str, Any]]: Риски во внешнем формате.
    """
    items = []
    for r in compact_risks or []:
        code = r.get("code") or r.get("rule_id")
        if not code:
            continue
        level = risk_catalog.model_level(code, r.get("severity"), clamp01(r.get("level")) or 0.3)
        items.append({
            "rule_id": code,
            "title": r.get("title") or risk_catalog.title(code),
            "description": r.get("explanation") or r.get("description") or "",
            "level": level,
            "confidence": clamp01(r.get("confidence")) or 0.0,
            "law": r.get("law"),
            "evidence": [{
                "fragment": r.get("fragment"),
                "section": r.get("section"),
                "page": r.get("page"),
                "confidence": clamp01(r.get("confidence")),
                "quote_verified": True,
            }] if r.get("fragment") else list(r.get("evidence") or []),
            "verification_needed": as_text_list(r.get("verification_needed")),
            "severity": r.get("severity"),
            # шкала уровня (risk_levels.json): high прежних результатов (без критериев в промпте) не повышает уровень
            "level_scale": r.get("level_scale") or risk_catalog.LEVELS.get("version"),
            "source": source,
        })
        if r.get("law_check"):
            # проверка нормы модели по тексту закона (legal_refs); при замене нормы каталожной относится к law_model
            items[-1]["law_check"] = r["law_check"]
    return merge_risks(items, fz=fz)


def apply_catalog(risk: Dict[str, Any], fz: Any = None) -> Dict[str, Any]:
    """Дополняет риск сведениями каталога: вид, показатель внешней системы, закон, норма.

    Норма берётся из каталога по закону закупки (модель могла указать норму 44-ФЗ для закупки
    по 223-ФЗ). Если в каталоге нормы нет — остаётся норма модели. Норма модели, отличная
    от каталожной, сохраняется в ``law_model``.

    Args:
        risk: Риск во внешнем формате.
        fz: Закон закупки (44 / 223 / ``None``).

    Returns:
        Dict[str, Any]: Тот же словарь с полями ``kind``, ``indicator``, ``fz``, ``law``.
    """
    code = risk.get("rule_id", "")
    catalog_law = risk_catalog.default_law(code, fz)
    model_law = risk.get("law")
    if catalog_law:
        risk["law"] = catalog_law
        if model_law and model_law != catalog_law:
            risk["law_model"] = model_law
    risk["kind"] = risk_catalog.kind(code)
    risk["indicator"] = risk_catalog.indicator(code)
    risk["fz"] = risk_catalog.normalize_fz(fz)
    return risk


# Источник риска для ``risk_monitoring_document_risks.source`` (ТЗ 09.10.2026): один на риск, по надёжности
SOURCE_PRIORITY = ("registry", "rule", "package", "aggregate", "ai_event", "ai_file")
SOURCE_ALIASES = {"print_form": "rule", "version_diff": "ai_file", "eis": "rule"}
AI_ONLY_SOURCES = {"ai_file", "ai_event", "ai"}


def primary_source(sources: Iterable[str]) -> Optional[str]:
    """Источник риска для колонки ``source``: при ``RISK_SOURCE_LABELS = "simple"`` — ``rule`` / ``ai``, иначе главный
    из ``sources``: реестр → правило → комплект → аналитика → событие → файл.

    Args:
        sources: Источники риска (``ai_file``, ``rule``, ``print_form`` …).

    Returns:
        Optional[str]: Значение из ``SOURCE_PRIORITY`` или ``None``, если источников нет.
    """
    norm = {SOURCE_ALIASES.get(s, s) for s in sources or [] if s}
    if not norm:
        return None
    from configs import settings

    if getattr(settings, "RISK_SOURCE_LABELS", "detailed") == "simple":
        # «правило» — нашло правило (в т. ч. вместе с моделью), «ai» — только модель (решение 27.10.2026)
        return "ai" if norm <= AI_ONLY_SOURCES else "rule"
    return next((s for s in SOURCE_PRIORITY if s in norm), next(iter(sorted(norm)), None))


def _model_only(r: Dict[str, Any]) -> bool:
    """Риск найден только моделью (все его источники — ``ai_file`` / ``ai_event`` / ``ai`` / ``version_diff``).

    Риск без источников считается не модельным: так ведут себя риски правил, у которых источник не указан.

    Args:
        r: Риск во внешнем формате.

    Returns:
        bool: ``True``, если других источников нет.
    """
    srcs = {s for s in list(r.get("sources") or []) + [r.get("source")] if s}
    return bool(srcs) and srcs <= AI_ONLY_SOURCES | {"version_diff"}


NUMBERED_HEAD_RE = re.compile(r"^Находок:\s*\d+\.\s*$")
NUMBERED_ITEM_RE = re.compile(r"^(\d+)\.\s+(.+)$")


def split_numbered(description: Any) -> List[str]:
    """Описания находок из объединённого описания «Находок: N.\n1. …\n2. …» (пусто — описание обычное)."""
    lines = [x.strip() for x in str(description or "").split("\n") if x.strip()]
    if len(lines) < 3 or not NUMBERED_HEAD_RE.match(lines[0]):
        return []
    items = [NUMBERED_ITEM_RE.match(x) for x in lines[1:]]
    return [m.group(2) for m in items if m] if all(items) else []


def apply_findings(risk: Dict[str, Any], findings: Sequence[Dict[str, Any]]) -> None:
    """Несколько находок одного кода: ``findings`` (номер, описание, норма), описание — нумерованным списком,
    нормы — без повторов. Одна находка — риск как раньше (``findings`` из одной записи, у доказательств ``finding_no = 1``).

    Описание с несколькими находками — строки «1. …», «2. …» через перевод строки (показывать с сохранением
    переводов строк); доказательство относится к находке по ``evidence[].finding_no``.
    """
    clean = [{k: v for k, v in f.items() if not k.startswith("_")} for f in findings]
    if not clean:
        return
    risk["findings"] = clean
    if len(clean) > 1:
        # доказательства по очереди из каждой находки — чтобы обрезка до MAX_EVIDENCE_PER_RISK не оставила находку
        # без цитаты
        groups: Dict[Any, List[Any]] = {}
        for ev in risk.get("evidence") or []:
            groups.setdefault(ev.get("finding_no") if isinstance(ev, dict) else None, []).append(ev)
        ordered: List[Any] = []
        while any(groups.values()):
            for g in groups.values():
                if g:
                    ordered.append(g.pop(0))
        risk["evidence"] = ordered
        risk["description"] = f"Находок: {len(clean)}.\n" + "\n".join(f"{f['no']}. {f['description']}" for f in clean)
        laws = list(dict.fromkeys(str(f["law"]).strip() for f in clean if f.get("law")))
        if laws:
            risk["law"] = "; ".join(laws)


def shorten_description(text: str, limit: int, findings: Optional[Sequence[Dict[str, Any]]] = None) -> str:
    """Описание риска не длиннее ``limit`` символов — для записи во внешнюю БД (API отклоняет длиннее 16 000).

    Описание из нескольких находок («Находок: N.» и строки «1. …») сокращается по целым находкам: первые, сколько
    помещается, и строка «… ещё K находок — полный список в findings». Иначе (или если не помещается даже первая
    находка) — обрезка по границе слова с «…».

    Args:
        text: Описание.
        limit: Наибольшая длина, символов.
        findings: ``risk["findings"]`` (номер и описание находки), если есть.

    Returns:
        str: Описание не длиннее ``limit`` (короткое — без изменений).
    """
    text = text or ""
    if limit <= 0 or len(text) <= limit:
        return text
    items = [f for f in (findings or []) if isinstance(f, dict) and f.get("description")]
    if len(items) > 1:
        head = f"Находок: {len(items)}."
        lines: List[str] = []
        size = len(head)
        for i, f in enumerate(items):
            line = f"{f.get('no', i + 1)}. {f['description']}"
            rest = len(items) - i - 1
            tail = f"… ещё {rest} — полный список в findings" if rest else ""
            # строка находки + (если останутся находки) строка-хвост должны поместиться
            need = size + 1 + len(line) + (1 + len(tail) + 8 if rest else 0)
            if need > limit:
                break
            lines.append(line)
            size += 1 + len(line)
        if lines:
            left = len(items) - len(lines)
            out = "\n".join([head, *lines])
            if left:
                out += f"\n… ещё {left} — полный список в findings"
            return out[:limit]
    cut = text[:max(0, limit - 1)]
    space = cut.rfind(" ")
    if space > limit * 0.9:
        cut = cut[:space]
    return cut.rstrip() + "…"


def fit_external_descriptions(ai: Any, limit: int) -> Any:
    """Копия ``ai_analysis`` для внешней БД с ``risks[].description`` не длиннее ``limit`` (:func:`shorten_description`).

    Исходный словарь не меняется (он же сохраняется во внутренней БД — там описание полное). Если сокращать нечего,
    возвращается тот же объект.
    """
    if not isinstance(ai, dict) or limit <= 0 or not isinstance(ai.get("risks"), list):
        return ai
    long_ = [i for i, r in enumerate(ai["risks"])
             if isinstance(r, dict) and isinstance(r.get("description"), str) and len(r["description"]) > limit]
    if not long_:
        return ai
    risks = list(ai["risks"])
    for i in long_:
        r = dict(risks[i])
        r["description"] = shorten_description(r["description"], limit, r.get("findings"))
        risks[i] = r
    return {**ai, "risks": risks}


def merge_risks(*lists: Iterable[Dict[str, Any]], fz: Any = None) -> List[Dict[str, Any]]:
    """Объединяет списки рисков по ``rule_id`` и дополняет их сведениями каталога.

    Уровень — максимум по рискам правил (реестр, правило, комплект, аналитика), если такие есть: ИИ работает поверх
    правил и не повышает их уровень (событие «цена контракта изменена на 3 %» — правило 0,5, модель ставила 0,9;
    03.11.2026). Если правил по коду нет — максимум по рискам модели. Уверенность — максимум;
    разные описания — находки (:func:`apply_findings`): ``findings``, нумерованное описание, ``evidence[].finding_no``;
    цитаты и действия эксперта — объединение без повторов; ``sources`` — все источники риска, ``source`` — главный
    из них (:func:`primary_source`).
    Риски, неприменимые к закону закупки (ст. 111 44-ФЗ для 223-ФЗ), отбрасываются.

    Args:
        *lists: Списки рисков во внешнем формате.
        fz: Закон закупки (44 / 223 / ``None``) — для нормы и применимости.

    Returns:
        List[Dict[str, Any]]: По одному риску на код, по убыванию ``level × confidence``.
    """
    merged: Dict[str, Dict[str, Any]] = {}
    rule_levels: Dict[str, float] = {}
    findings: Dict[str, List[Dict[str, Any]]] = {}
    # цитата → номер находки по коду: одна и та же цитата с разными формулировками описания — одна находка
    # (модель перефразирует ту же ссылку в разных проходах и файлах), 13.11.2026
    quote_no: Dict[str, Dict[str, int]] = {}
    for lst in lists:
        for r in lst or []:
            code = r.get("rule_id")
            if not code:
                continue
            # находка: описание и норма этого риска; доказательства помечаются номером своей находки — иначе при
            # объединении нескольких находок одного кода описание оставалось только у первой (11.11.2026, DOC-007:
            # 5 цитат про наименование, сроки и цену при описании только про наименование)
            r = dict(r)
            fl = findings.setdefault(code, [])
            qn = quote_no.setdefault(code, {})

            def register(desc: str, law: Any, verification: Any, evs: Sequence[Any] = ()) -> int:
                """Номер находки в объединённом риске: та же по тексту описания, та же по цитате или новая."""
                key = " ".join(desc.lower().split())
                f = next((x for x in fl if x["_key"] == key), None)
                if f is None:
                    no = next((qn[q] for q in map(_quote_key, evs) if q and q in qn), None)
                    f = next((x for x in fl if x["no"] == no), None) if no is not None else None
                if f is None:
                    f = {"no": len(fl) + 1, "description": desc, "law": law, "verification_needed": [], "_key": key}
                    fl.append(f)
                for v in as_text_list(verification):
                    if v not in f["verification_needed"]:
                        f["verification_needed"].append(v)
                for q in map(_quote_key, evs):
                    if q:
                        qn.setdefault(q, f["no"])
                return f["no"]

            legacy = split_numbered(r.get("description"))
            if legacy and len(r.get("findings") or []) <= 1:
                # результаты до 12.11.2026: находки склеены в одну с описанием «Находок: N.\n1. …\n2. …», а цитаты
                # уже с номерами 1…N — восстанавливаем находки из описания
                r["findings"] = [{"no": i + 1, "description": d, "law": r.get("law"),
                                  "verification_needed": as_text_list(r.get("verification_needed")) if i == 0 else []}
                                 for i, d in enumerate(legacy)]
            if r.get("findings"):
                # риск уже объединённый (to_external_risks объединяет риски файла, затем паспорт файла и закупка
                # объединяют ещё раз): находки разворачиваются, номера цитат пересчитываются — иначе находки
                # склеивались в одну с описанием «Находок: N…» (12.11.2026)
                by_no: Dict[Any, List[Any]] = {}
                for ev in r.get("evidence") or []:
                    if isinstance(ev, dict):
                        by_no.setdefault(ev.get("finding_no"), []).append(ev)
                remap = {f.get("no"): register(str(f.get("description") or "").strip(), f.get("law"),
                                               f.get("verification_needed"), by_no.get(f.get("no")) or ())
                         for f in r["findings"] if str(f.get("description") or "").strip()}
                first = next(iter(remap.values()), None)
                r["evidence"] = [({**ev, "finding_no": remap.get(ev.get("finding_no"), first)}
                                  if isinstance(ev, dict) and first is not None else ev)
                                 for ev in (r.get("evidence") or [])]
            elif str(r.get("description") or "").strip():
                # находка: описание и норма этого риска; доказательства помечаются номером своей находки — иначе при
                # объединении нескольких находок одного кода описание оставалось только у первой (11.11.2026, DOC-007)
                no = register(str(r["description"]).strip(), r.get("law"), r.get("verification_needed"),
                              r.get("evidence") or ())
                r["evidence"] = [({**ev, "finding_no": no} if isinstance(ev, dict) else ev)
                                 for ev in (r.get("evidence") or [])]
            if not _model_only(r) and (r.get("level") or 0) > 0:
                rule_levels[code] = max(rule_levels.get(code, 0.0), float(r.get("level") or 0))
            cur = merged.get(code)
            if cur is None:
                cur = dict(r)
                cur["category"] = risk_catalog.category(code)
                cur["evidence"] = list(r.get("evidence") or [])
                cur["verification_needed"] = as_text_list(r.get("verification_needed"))
                cur["sources"] = list(r.get("sources") or [])
                if r.get("source") and r["source"] not in cur["sources"]:
                    cur["sources"].append(r["source"])
                cur["title"] = r.get("title") or risk_catalog.title(code)
                merged[code] = cur
                continue
            if r.get("corroborates_rule"):
                # находка модели подтверждает сработавший показатель внешней системы (contract_package.drop_rule_covered)
                cur["corroborated_by_ai"] = True
            cur["level"] = max(cur.get("level") or 0, r.get("level") or 0)
            cur["confidence"] = max(cur.get("confidence") or 0, r.get("confidence") or 0)
            if not cur.get("description") and r.get("description"):
                cur["description"] = r["description"]
            if not cur.get("law") and r.get("law"):
                cur["law"] = r["law"]
            for ev in r.get("evidence") or []:
                if ev not in cur["evidence"]:
                    cur["evidence"].append(ev)
            for v in as_text_list(r.get("verification_needed")):
                if v not in cur["verification_needed"]:
                    cur["verification_needed"].append(v)
            for src in list(r.get("sources") or []) + ([r["source"]] if r.get("source") else []):
                if src not in cur["sources"]:
                    cur["sources"].append(src)
    out = [r for r in merged.values() if risk_catalog.applicable(r["rule_id"], fz)]
    for r in out:
        if r["rule_id"] in rule_levels:
            r["level"] = rule_levels[r["rule_id"]]
        apply_findings(r, findings.get(r["rule_id"]) or [])
        # при нескольких находках — хотя бы по цитате на находку (до MAX_EVIDENCE_MULTI)
        r["evidence"] = r["evidence"][:max(MAX_EVIDENCE_PER_RISK, min(len(r.get("findings") or []), MAX_EVIDENCE_MULTI))]
        r["source"] = primary_source(r["sources"])   # колонка source в risk_monitoring_document_risks
        apply_catalog(r, fz)
    out.sort(key=lambda r: (r.get("level") or 0) * (r.get("confidence") or 0), reverse=True)
    return out


def total_risk(risks: Sequence[Dict[str, Any]]) -> float:
    """Интегральный риск документа 0–1: «шумовое ИЛИ» по рискам с затуханием.

    ``1 − Π(1 − wᵢ × SCORE_DECAY^i)``, ``w = level × confidence`` по убыванию: один серьёзный риск даёт высокий балл,
    пустые категории его не занижают, а много средних рисков не насыщают балл до 1 (20.10.2026).

    Args:
        risks: Риски во внешнем формате.

    Returns:
        float: Балл 0–1 (4 знака).
    """
    from configs import settings

    ws = sorted(((clamp01(r.get("level")) or 0.0) * (clamp01(r.get("confidence")) or 0.0) for r in risks or []),
                reverse=True)
    p = 1.0
    for i, w in enumerate(ws):
        p *= (1.0 - w * (settings.SCORE_DECAY ** i))   # затухание: см. contract_package.decayed_or
    return round(1.0 - p, 4)


def risk_profile(risks: Sequence[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Риск-профиль по категориям (концепция, гл. 10.3): число рисков, максимальный уровень, балл.

    Args:
        risks: Риски во внешнем формате.

    Returns:
        Dict[str, Dict[str, Any]]: ``{"DOC": {"count": 2, "max_level": 0.9, "score": 0.83}, ...}``.
    """
    prof: Dict[str, Dict[str, Any]] = {}
    for r in risks or []:
        cat = risk_catalog.category(r.get("rule_id", ""))
        prof.setdefault(cat, {"count": 0, "max_level": 0.0, "_risks": []})
        prof[cat]["count"] += 1
        prof[cat]["max_level"] = max(prof[cat]["max_level"], clamp01(r.get("level")) or 0.0)
        prof[cat]["_risks"].append(r)
    for cat, v in prof.items():
        v["score"] = total_risk(v.pop("_risks"))
    return prof


def risks_comparison(previous_codes: Optional[Iterable[str]], current_codes: Iterable[str]) -> Optional[Dict[str, List[str]]]:
    """Сопоставление рисков новой версии документа с предыдущей.

    Для внешней системы: риск, который был в предыдущей версии и не выявлен в новой, считается
    снятым (``not_found_in_new_version``); общий — переходит в новую версию с работой аналитика.

    Args:
        previous_codes: Коды рисков предыдущей версии (``None`` — предыдущей версии нет).
        current_codes: Коды рисков новой версии.

    Returns:
        Optional[Dict[str, List[str]]]: ``persisting``, ``new``, ``not_found_in_new_version`` или ``None``.
    """
    if previous_codes is None:
        return None
    prev, cur = set(c for c in previous_codes if c), set(c for c in current_codes if c)
    return {
        "persisting": sorted(prev & cur),
        "new": sorted(cur - prev),
        "not_found_in_new_version": sorted(prev - cur),
    }


# ------------------------------------------------------------------- прочие блоки паспорта

def similar_doc_ids(similar: Sequence[Dict[str, Any]], self_file_id: Optional[int] = None,
                    limit: int = 10) -> List[Dict[str, Any]]:
    """Похожие документы в формате паспорта: ``[{"id": file_id, "similarity": 0.93, ...}]``.

    ``AIRepo.find_similar_documents`` возвращает документы ``ai_documents`` со списком внешних
    файлов; паспорту нужны id файлов. Один документ может соответствовать нескольким файлам
    (одинаковое содержимое в разных закупках) — каждый файл выводится отдельно.

    Args:
        similar: Результат поиска похожих (``external_file_ids``, ``avg_similarity``, ``coverage`` …).
        self_file_id: id анализируемого файла (исключается).
        limit: Максимум строк.

    Returns:
        List[Dict[str, Any]]: По убыванию схожести, без повторов.
    """
    out: Dict[int, Dict[str, Any]] = {}
    for s in similar or []:
        sim = s.get("avg_similarity", s.get("similarity"))
        for fid in s.get("external_file_ids") or []:
            if fid is None or (self_file_id is not None and int(fid) == int(self_file_id)):
                continue
            row = {
                "id": int(fid),
                "similarity": round(float(sim), 4) if sim is not None else None,
                "coverage": s.get("coverage"),
                "near_duplicate": bool(s.get("near_duplicate")),
                "exact_text_duplicate": bool(s.get("exact_text_duplicate")),
            }
            if int(fid) not in out or (row["similarity"] or 0) > (out[int(fid)]["similarity"] or 0):
                out[int(fid)] = row
    rows = sorted(out.values(), key=lambda r: r["similarity"] or 0, reverse=True)
    return rows[:limit]


def readability_block(extraction: Optional[Dict[str, Any]], pages: Optional[int], text_chars: int,
                      ocr_used: Optional[bool] = None) -> Dict[str, Any]:
    """Блок ``readability`` паспорта: оценка модели + объём текста и число страниц.

    Args:
        extraction: Результат ``DataExtractor`` (поле ``readability``).
        pages: Число страниц по разметке ``FileReader`` (``None`` для форматов без страниц).
        text_chars: Длина извлечённого текста.
        ocr_used: Применялось ли распознавание (``Страница N (OCR)`` в тексте).

    Returns:
        Dict[str, Any]: ``status``, ``readability_score``, ``main_language``, ``pages``, ``text_chars``, ``ocr`` …
    """
    rd = dict((extraction or {}).get("readability") or {})
    if rd.get("issues") == ["Ошибка анализа документа"] and not (extraction or {}).get("raw_data"):
        # извлечение данных не выполнено (сбой модели на всех блоках) — читаемость не оценена, а не «документ
        # нечитаем»: текст есть, риски по нему найдены (прогон 21.10.2026: deny у 8 файлов с рисками)
        rd = {"status": None, "issues": ["Читаемость не оценена: извлечение данных не выполнено (сбой модели)"],
              "extraction_failed": True}
    rd["pages"] = pages
    rd["text_chars"] = int(text_chars or 0)
    if ocr_used is not None:
        rd["ocr"] = bool(ocr_used)
    return rd


def doc_type_block(type_info: Optional[Dict[str, Any]], type_decode: Optional[str]) -> Dict[str, Any]:
    """Блок ``doc_type``: код типа, расшифровка, уверенность, признаки.

    Args:
        type_info: Ответ ``TypeDetector`` (``detected_type``, ``confidence``, ``issues``, ``key_indicators``)
            и, если есть, ``type_source`` и ``print_form`` из ``doc_kind``.
        type_decode: Название типа по справочнику.

    Returns:
        Dict[str, Any]: Блок для паспорта.
    """
    ti = dict(type_info or {})
    return {
        "detected_type": ti.get("detected_type") or "unknown",
        "type_decode": type_decode or ti.get("type_decode") or "Неизвестный документ",
        "confidence": clamp01(ti.get("confidence")),
        "issues": ti.get("issues") or [],
        "key_indicators": ti.get("key_indicators") or [],
        **{k: ti[k] for k in ("type_source", "print_form") if ti.get(k) is not None},
    }


def passport_block(profile: Optional[Dict[str, Any]], extraction: Optional[Dict[str, Any]],
                   file_meta: Dict[str, Any], purchase: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Расширенный AI-паспорт (концепция, гл. 6.4.6.10, 18.4): общая информация, структура,
    семантика, технические объекты, итоговая оценка.

    Args:
        profile: Ответ ``DocumentProfiler`` (может быть ``None`` при сбое LLM).
        extraction: Результат ``DataExtractor``.
        file_meta: Строка ``risk_monitoring_files`` (тип владельца, версия XML, размер …).
        purchase: Паспорт закупки (номер, предмет, способ …).

    Returns:
        Dict[str, Any]: Блок ``passport``.
    """
    pr = profile or {}
    raw = (extraction or {}).get("raw_data") or {}
    return {
        "general": {
            "file_name": file_meta.get("file_name"),
            "file_type": file_meta.get("file_type"),
            "file_size": file_meta.get("file_size"),
            "owner_type": file_meta.get("owner_type"),
            "owner_number": file_meta.get("owner_number"),
            "eis_version": file_meta.get("eis_version"),
            "xml_source_type": file_meta.get("xml_source_type"),
            "document_name": (raw.get("document_name") or {}).get("value") if isinstance(raw.get("document_name"), dict) else raw.get("document_name"),
            "purchase": purchase or None,
        },
        "purpose": pr.get("purpose"),
        "structure": {
            "main_sections": pr.get("main_sections") or [],
            # модель (qwen4, 28.12.2026) возвращала structure списком разделов — тогда это разделы, а не словарь
            **(pr["structure"] if isinstance(pr.get("structure"), dict) else
               ({"sections": pr["structure"]} if isinstance(pr.get("structure"), list) else {})),
        },
        "key_conditions": pr.get("key_conditions") or [],
        "semantics": {
            "topics": pr.get("topics") or [],
            "keywords": pr.get("keywords") or [],
            "classification": pr.get("classification") or {},
        },
        "technical_objects": pr.get("technical_objects") or {"brands": [], "models": [], "manufacturers": [], "standards": []},
        "assessment": pr.get("assessment") or {},
        "recommendations": pr.get("recommendations") or [],
        "confidence": clamp01(pr.get("confidence")),
    }


def build_file_analysis(*, file_meta: Dict[str, Any], type_info: Optional[Dict[str, Any]], type_decode: Optional[str],
                        extraction: Optional[Dict[str, Any]], profile: Optional[Dict[str, Any]],
                        risk_compact: Optional[Dict[str, Any]], extra_risks: Sequence[Dict[str, Any]],
                        similar: Sequence[Dict[str, Any]], version_changes: Optional[Dict[str, Any]],
                        previous_codes: Optional[Iterable[str]], pages: Optional[int], text_chars: int,
                        ocr_used: Optional[bool], purchase: Optional[Dict[str, Any]], pipeline: Dict[str, Any],
                        model: Optional[str], content_sha256: Optional[str]) -> Dict[str, Any]:
    """Собирает ``ai_analysis`` файла (паспорт документа).

    Args:
        file_meta: Строка ``risk_monitoring_files``.
        type_info: Ответ ``TypeDetector``.
        type_decode: Название типа документа.
        extraction: Ответ ``DataExtractor`` (``readability``, ``raw_data``).
        profile: Ответ ``DocumentProfiler``.
        risk_compact: ``DocumentRiskAnalyzer.to_compact``.
        extra_risks: Дополнительные риски во внешнем формате (сравнение редакций).
        similar: Похожие документы (``AIRepo``).
        version_changes: Результат сравнения с предыдущей версией (или ``None``).
        previous_codes: Коды рисков предыдущей версии (``None`` — её нет).
        pages: Число страниц.
        text_chars: Длина текста.
        ocr_used: Применялось ли распознавание.
        purchase: Паспорт закупки.
        pipeline: Блок ``pipeline``.
        model: Модель LLM.
        content_sha256: SHA-256 содержимого файла.

    Returns:
        Dict[str, Any]: ``ai_analysis`` для ``PATCH /api/risk-monitoring/ai-analysis``.
    """
    rc = risk_compact or {}
    fz = file_meta.get("fz_type")
    risks = merge_risks(to_external_risks(rc.get("risks") or [], "ai_file", fz), extra_risks or [], fz=fz)
    pr = profile or {}
    raw = (extraction or {}).get("raw_data") or {}
    from risk_monitoring import text_format

    resume = text_format.normalize(pr.get("resume") or raw.get("summary") or rc.get("summary") or "")
    confidence = clamp01(pr.get("confidence"))
    if confidence is None:
        confidence = clamp01((type_info or {}).get("confidence"))
    result = {
        "schema_version": SCHEMA_VERSION_FILE,
        "status": "completed",
        "doc_type": doc_type_block(type_info, type_decode),
        "readability": readability_block(extraction, pages, text_chars, ocr_used),
        "raw_data": raw,
        "resume": resume,
        "confidence": confidence if confidence is not None else 0.0,
        "risks": risks,
        "total_doc_risk": total_risk(risks),
        "risk_profile": risk_profile(risks),
        "risk_summary": rc.get("summary"),
        "risks_comparison": risks_comparison(previous_codes, [r["rule_id"] for r in risks]),
        "similar_doc_ids": similar_doc_ids(similar, file_meta.get("id")),
        "passport": passport_block(profile, extraction, file_meta, purchase),
        "version_changes": version_changes,
        "content_sha256": content_sha256,
        "model": model,
        "analyzed_at": now_iso(),
        "pipeline": pipeline,
    }
    return result


def no_text_analysis(file_meta: Dict[str, Any], reason: str, pipeline: Dict[str, Any], model: Optional[str],
                     content_sha256: Optional[str] = None) -> Dict[str, Any]:
    """``ai_analysis`` для документа, из которого не удалось извлечь текст.

    Это законченный результат (``pipeline.status = completed``, ``result = no_text``): файл не берётся
    в анализ повторно, в паспорте видно, почему нет анализа.

    Args:
        file_meta: Строка ``risk_monitoring_files``.
        reason: Причина.
        pipeline: Блок ``pipeline``.
        model: Модель LLM.
        content_sha256: SHA-256 содержимого.

    Returns:
        Dict[str, Any]: ``ai_analysis``.
    """
    return {
        "schema_version": SCHEMA_VERSION_FILE,
        "status": "completed",
        "doc_type": {"detected_type": "unknown", "type_decode": "Неизвестный документ", "confidence": None,
                     "issues": [reason]},
        "readability": {"status": "deny", "issues": [reason], "readability_score": 0, "pages": None, "text_chars": 0},
        "raw_data": {},
        "resume": reason,
        "confidence": 0.0,
        "risks": [],
        "total_doc_risk": 0.0,
        "similar_doc_ids": [],
        "content_sha256": content_sha256,
        "model": model,
        "analyzed_at": now_iso(),
        "pipeline": pipeline,
        "file_name": file_meta.get("file_name"),
    }
