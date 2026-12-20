"""Правила нормирования в сфере закупок заказчика (ст. 19 44-ФЗ) из реестра ЕИС (подсистема RPNZ), решение 20.12.2026.

Нормирование — ведомственные перечни отдельных видов товаров с предельными ценами и характеристиками (вид акта 7) и
нормативные затраты (вид 9). Заказчик обязан закупать в их пределах: автомобиль, компьютер, мебель дороже
предельной цены или с характеристиками выше разрешённых — нарушение ст. 19. Акты публикуются в ЕИС (ч. 6 ст. 19),
документы реестра публичные (Альбом ТФФ 17.0, п. 2.9.19: ``fcsRegulationRules``, ``fcsRegulationRulesInvalid`` —
P, RPNZ), поэтому загружаются сервисом тем же запросом по региону и дате, что и типовые положения
(:mod:`regulation_loader`).

Модуль:

* :func:`parse_rules_xml` — разбор XML (схема ``zfcs_regulationRulesType`` / ``zfcs_regulationRulesInvalidType``);
* :func:`split_chunks` — нарезка текста акта на фрагменты для подбора к документу закупки (перечни — таблицы,
  пунктов как в положении нет, режем по строкам до :data:`CHUNK_CHARS`);
* :class:`RegulationRepo` — хранение (миграция 020), файлы, фрагменты, акты заказчика на дату;
* :func:`format_rules` — блок «Нормирование заказчика» для запроса риск-анализа.

К заказчику акт привязывается по ИНН утвердившего органа: сам заказчик (орган власти, администрация) или его
учредитель по выписке ЕГРЮЛ (``rm_egrul``, учредители). В XML акта списка заказчиков нет, только кто утвердил,
для каких видов учреждений и для каких территорий (ОКТМО).
"""
import hashlib
import json
import re
from datetime import date
from typing import Any, Dict, Iterable, List, Optional, Sequence

from configs.logger import get_logger
from risk_monitoring.typal_clauses import pg_date, pg_timestamp

logger = get_logger(__name__)

CHUNKER = "regulation_rules"
CHUNK_CHARS = 1500
READ_RULE_TYPES = (7, 9)          # виды актов, файлы которых читаются (перечни и нормативные затраты)
READ_DOC_TYPES = (7, 6)           # виды документов ПНЗ по приоритету: утверждённые, принятые после обсуждения
RULE_TYPES = {
    1: "общие правила нормирования в сфере закупок",
    2: "общие требования к правовым актам по нормированию",
    3: "общие правила определения требований к отдельным видам товаров, работ, услуг",
    4: "общие правила определения нормативных затрат",
    5: "правила нормирования в сфере закупок",
    6: "требования к правовым актам по нормированию",
    7: "требования к отдельным видам товаров, работ, услуг (ведомственный перечень, предельные цены)",
    8: "правила определения нормативных затрат",
    9: "нормативные затраты",
    10: "правила определения требований к отдельным видам товаров, работ, услуг",
}
APPROVE_FOR = ("central", "territorial", "treasury", "budgetary", "unitary", "scientific", "Rosatom", "Roskosmos")
TAGS = ("fcsRegulationRules", "fcsRegulationRulesInvalid")


def _list(v: Any) -> List[Any]:
    """Значение xmltodict как список (один элемент приходит словарём)."""
    if v is None:
        return []
    return v if isinstance(v, list) else [v]


def _int(v: Any) -> Optional[int]:
    """Целое из строки XML или ``None``."""
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return None


def _true(v: Any) -> bool:
    """``true`` / ``1`` XML → ``True``."""
    return str(v).strip().lower() in ("true", "1")


def _org(node: Any) -> Dict[str, Optional[str]]:
    """Реквизиты организации (``zfcs_organizationInfoType``): ИНН, КПП, ОГРН, наименование, код по СПЗ."""
    n = node if isinstance(node, dict) else {}
    return {"inn": (str(n.get("INN") or n.get("inn") or "").strip() or None),
            "kpp": (str(n.get("KPP") or n.get("kpp") or "").strip() or None),
            "ogrn": (str(n.get("ogrn") or n.get("OGRN") or "").strip() or None),
            "name": (n.get("fullName") or n.get("shortName") or None),
            "reg_num": (str(n.get("regNum") or "").strip() or None)}


def _files(body: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Файлы акта из ``attachments`` / ``documents`` / ``printFormDocuments`` (у разных версий схемы по-разному)."""
    out, seen = [], set()
    for block, item in (("attachments", "attachment"), ("documents", "document"),
                        ("printFormDocuments", "printFormDocument")):
        for d in _list((body.get(block) or {}).get(item)):
            if not isinstance(d, dict):
                continue
            url = d.get("url") or d.get("docUrl")
            if not url or url in seen:
                continue
            seen.add(url)
            out.append({"doc_type": _int(d.get("type")), "file_name": d.get("fileName") or d.get("docName"),
                        "description": d.get("docDescription") or d.get("description"), "url": url,
                        "content_uid": d.get("contentUid") or d.get("contentId"),
                        "print_form": block == "printFormDocuments"})
    return out


def parse_rules_xml(raw: bytes) -> Dict[str, Any]:
    """Разбирает XML ``fcsRegulationRules`` или ``fcsRegulationRulesInvalid``.

    Args:
        raw: Байты XML (внешний ``<export>`` снимается).

    Returns:
        Dict[str, Any]: ``kind`` (``rules`` / ``invalid``), ``registry_num``, ``version``, ``eis_id``, ``published_at``,
        ``rules_type``, ``base_doc``, ``approver`` (``inn``, ``kpp``, ``ogrn``, ``name``), ``approved_by_government``,
        ``approve_for``, ``regions``, ``oktmo``, ``files``, ``invalid`` (``date``, ``reason``), ``data``,
        ``xml_sha256``.

    Raises:
        ValueError: Не документ реестра нормирования или нет реестрового номера.
    """
    from risk_monitoring.xml_events import parse_xml

    tag, _, b = parse_xml(raw)
    if tag not in TAGS:
        raise ValueError(f"ожидался fcsRegulationRules, получен {tag}")
    reg = str(b.get("registryNum") or "").strip()
    if not reg:
        raise ValueError("нет реестрового номера правил нормирования")
    mod = b.get("modification") if isinstance(b.get("modification"), dict) else {}
    version = _int(mod.get("version"))
    if version is None:
        version = _int(b.get("revisionNumber")) or 0
    approved = b.get("approvedFrom") if isinstance(b.get("approvedFrom"), dict) else {}
    approver = _org(approved.get("publishOrg"))
    publisher = _org(b.get("publishOrg"))
    if not approver.get("inn") and not approver.get("ogrn"):
        approver = publisher           # акт утвердил сам разместивший (типично для муниципалитетов)
    afor = b.get("approveFor") if isinstance(b.get("approveFor"), dict) else {}
    regions, oktmo = [], []
    for r in _list((b.get("regions") or {}).get("region")):
        if not isinstance(r, dict):
            continue
        code = r.get("code") or r.get("kladrCode") or r.get("OKATO") or r.get("name")
        if code:
            regions.append(str(code))
        for m in _list((r.get("municipalities") or {}).get("municipality")):
            if isinstance(m, dict) and (m.get("code") or m.get("OKTMOCode")):
                oktmo.append({"code": str(m.get("code") or m.get("OKTMOCode")), "name": m.get("name") or m.get("fullName")})
    base = b.get("baseDocument") if isinstance(b.get("baseDocument"), dict) else {}
    files = _files(b)
    inv = b.get("invalidityInfo") if isinstance(b.get("invalidityInfo"), dict) else {}
    return {
        "kind": "invalid" if tag == "fcsRegulationRulesInvalid" else "rules",
        "registry_num": reg, "version": version, "eis_id": _int(b.get("id")),
        "published_at": b.get("docPublishDate"), "rules_type": _int(b.get("type")),
        "base_doc": {"name": base.get("name"), "number": base.get("number"), "date": base.get("date"),
                     "type": _int(base.get("type"))} if base else None,
        "approver": approver, "publisher": publisher,
        "approved_by_government": _true(approved.get("government")),
        "approve_for": [k for k in APPROVE_FOR if _true(afor.get(k))],
        "regions": regions, "oktmo": oktmo, "files": files,
        "invalid": {"date": inv.get("date"), "reason": inv.get("reason")} if tag == "fcsRegulationRulesInvalid" else None,
        "data": {"add_info": b.get("addInfo"), "state": b.get("state"),
                 "modification": mod.get("info") if mod else None,
                 # для сверки разбора с реальными XML (20.12.2026: у части актов не нашлось файла вида 6/7 и
                 # номера документа-основания): все вложения с видами и блоки верхнего уровня документа
                 "all_files": [{"doc_type": f.get("doc_type"), "file_name": f.get("file_name"),
                                "print_form": f.get("print_form")} for f in files],
                 "keys": sorted(k for k in b.keys() if not k.startswith("@"))},
        "xml_sha256": hashlib.sha256(raw).hexdigest(),
    }


PROJECT_NAME_RE = re.compile(r"проект|пояснит|протокол|заключени", re.I)


def is_approved(rule: Dict[str, Any]) -> bool:
    """Акт утверждён: есть номер документа-основания или файл утверждённых правил (вид 6 / 7).

    20.12.2026, реальные XML стейджа: акт, вынесенный на обсуждение, приходит без номера документа-основания и только
    с проектом (вид 1) и пояснительной запиской (вид 2) — он ещё не действует.
    """
    base = rule.get("base_doc") or {}
    return bool(str(base.get("number") or "").strip()) or any(
        f.get("doc_type") in READ_DOC_TYPES for f in rule.get("files") or [])


def files_to_read(files: Sequence[Dict[str, Any]], approved: bool = False) -> List[Dict[str, Any]]:
    """Файлы, которые нужно прочитать: утверждённый акт (вид 7), без него — принятый после обсуждения (6).

    Если у утверждённого акта (``approved``: есть номер документа-основания) файлов видов 6 / 7 нет, берутся файлы
    вида 1, в имени которых нет «проект», «пояснительная», «протокол»: заказчики выкладывают подписанный приказ под
    видом «проект» (стейдж 20.12.2026: «Приказ от 26.11.2026 № 134-жкх.pdf» — вид 1). Печатная форма ЕИС
    (``print_form``) — карточка реестра, не сам акт: не читается. Если у файлов нет вида (старые версии схемы),
    читаются все, кроме печатных форм.
    """
    docs = [f for f in files if not f.get("print_form")]
    for t in READ_DOC_TYPES:
        hit = [f for f in docs if f.get("doc_type") == t]
        if hit:
            return hit
    if approved:
        hit = [f for f in docs if f.get("doc_type") == 1 and not PROJECT_NAME_RE.search(f.get("file_name") or "")]
        if hit:
            return hit
    return [f for f in docs if f.get("doc_type") is None]


def split_chunks(text: str, limit: int = CHUNK_CHARS) -> List[Dict[str, Any]]:
    """Нарезка акта на фрагменты по строкам (перечень — таблица: строка таблицы не разрывается).

    Args:
        text: Текст акта.
        limit: Размер фрагмента, символов.

    Returns:
        List[Dict[str, Any]]: ``text``, ``point`` (первые слова фрагмента — заголовок для журнала).
    """
    lines = [ln.rstrip() for ln in (text or "").splitlines()]
    out: List[Dict[str, Any]] = []
    buf: List[str] = []
    size = 0
    for ln in lines:
        if not ln.strip():
            continue
        while len(ln) > limit:                 # строка длиннее фрагмента (склеенная таблица OCR)
            if buf:
                out.append(buf)
                buf, size = [], 0
            out.append([ln[:limit]])
            ln = ln[limit:]
        if size + len(ln) + 1 > limit and buf:
            out.append(buf)
            buf, size = [], 0
        buf.append(ln)
        size += len(ln) + 1
    if buf:
        out.append(buf)
    return [{"text": "\n".join(p), "point": re.sub(r"\s+", " ", p[0])[:80]} for p in out]


def format_rules(rules: Sequence[Dict[str, Any]], fragments: Sequence[Dict[str, Any]], chars: int = 900) -> str:
    """Блок «Нормирование заказчика» для запроса риск-анализа.

    Args:
        rules: Акты (:meth:`RegulationRepo.rules_for`).
        fragments: Ближайшие к документу фрагменты актов (``document_id``, ``text``).
        chars: Символов фрагмента в запросе.

    Returns:
        str: Текст блока.
    """
    lines = []
    by_doc: Dict[int, List[str]] = {}
    for f in fragments:
        by_doc.setdefault(int(f["document_id"]), []).append(re.sub(r"[ \t]+", " ", f["text"])[:chars])
    for r in rules:
        base = r.get("base_doc") or {}
        if isinstance(base, str):
            base = json.loads(base)
        what = RULE_TYPES.get(r.get("rules_type"), "правила нормирования")
        doc = " ".join(x for x in (f"№ {base.get('number')}" if base.get("number") else "",
                                   f"от {str(base.get('date'))[:10]}" if base.get("date") else "") if x)
        lines.append(f"- {what}: {base.get('name') or 'акт'} {doc} (реестр ЕИС № {r['registry_num']}, ред. "
                     f"{r['version']}; утвердил {r.get('approver_name') or r.get('approver_inn')})")
        for t in by_doc.get(int(r["document_id"]), []) if r.get("document_id") else []:
            lines.append(f"  фрагмент: {t}")
    return "\n".join(lines)


SQL_UPSERT = """
INSERT INTO rm_regulation_rules (registry_num, version, eis_id, published_at, rules_type, base_doc, approver_inn,
    approver_kpp, approver_ogrn, approver_name, approved_by_government, approve_for, regions, oktmo, data, xml_sha256)
VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7, $8, $9, $10, $11, $12::jsonb, $13::jsonb, $14::jsonb, $15::jsonb, $16)
ON CONFLICT (registry_num, version) DO UPDATE SET eis_id = EXCLUDED.eis_id, published_at = EXCLUDED.published_at,
    rules_type = EXCLUDED.rules_type, base_doc = EXCLUDED.base_doc, approver_inn = EXCLUDED.approver_inn,
    approver_kpp = EXCLUDED.approver_kpp, approver_ogrn = EXCLUDED.approver_ogrn, approver_name = EXCLUDED.approver_name,
    approved_by_government = EXCLUDED.approved_by_government, approve_for = EXCLUDED.approve_for,
    regions = EXCLUDED.regions, oktmo = EXCLUDED.oktmo, data = EXCLUDED.data, xml_sha256 = EXCLUDED.xml_sha256,
    loaded_at = NOW()
RETURNING id
"""

# акты заказчика на дату: последняя опубликованная к дате редакция каждого акта; акт, признанный недействительным
# до этой даты (любая его строка, в т. ч. отметка без самого акта), исключается; вид акта — перечни и нормативные затраты; файл с текстом — первый прочитанный
SQL_RULES_FOR = """
SELECT r.id, r.registry_num, r.version, r.rules_type, r.base_doc, r.approver_inn, r.approver_name, r.published_at,
       (SELECT f.document_id FROM rm_regulation_rule_files f
        WHERE f.rule_id = r.id AND f.document_id IS NOT NULL ORDER BY f.doc_type DESC NULLS LAST, f.id LIMIT 1)
           AS document_id
FROM (
    SELECT DISTINCT ON (registry_num) *
    FROM rm_regulation_rules
    WHERE approver_inn = ANY($1::text[]) AND rules_type = ANY($3::int[])
      AND (published_at IS NULL OR published_at::date <= $2)
      -- только утверждённые редакции: проект на обсуждении (без номера и без файла вида 6 / 7) ещё не действует
      AND (COALESCE(base_doc->>'number', '') <> '' OR EXISTS (
          SELECT 1 FROM rm_regulation_rule_files f0 WHERE f0.rule_id = rm_regulation_rules.id AND f0.doc_type IN (6, 7)))
    ORDER BY registry_num, version DESC
) r
WHERE NOT EXISTS (SELECT 1 FROM rm_regulation_rules x WHERE x.registry_num = r.registry_num
                  AND x.status = 'invalid' AND (x.invalid_at IS NULL OR x.invalid_at::date <= $2))
ORDER BY r.rules_type, r.published_at DESC NULLS LAST
LIMIT 6
"""


class RegulationRepo:
    """Хранение правил нормирования во внутренней БД (миграция 020).

    Args:
        pool: Пул ``asyncpg`` (``AIRepo.pool``).
    """

    def __init__(self, pool: Any):
        """Запоминает пул."""
        self.pool = pool

    async def save_rule(self, rule: Dict[str, Any]) -> int:
        """Сохраняет редакцию акта и список его файлов (файлы редакции перезаписываются, прочитанный текст —
        сохраняется по ``content_uid`` в :meth:`files_to_read`).

        Returns:
            int: ``rm_regulation_rules.id``.
        """
        a = rule.get("approver") or {}
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                rid = await conn.fetchval(
                    SQL_UPSERT, rule["registry_num"], int(rule.get("version") or 0), rule.get("eis_id"),
                    pg_timestamp(rule.get("published_at")), rule.get("rules_type"),
                    json.dumps(rule.get("base_doc"), ensure_ascii=False, default=str), a.get("inn"), a.get("kpp"),
                    a.get("ogrn"), a.get("name"), bool(rule.get("approved_by_government")),
                    json.dumps(rule.get("approve_for") or [], ensure_ascii=False),
                    json.dumps(rule.get("regions") or [], ensure_ascii=False),
                    json.dumps(rule.get("oktmo") or [], ensure_ascii=False),
                    json.dumps(rule.get("data") or {}, ensure_ascii=False, default=str), rule.get("xml_sha256"))
                for f in files_to_read(rule.get("files") or [], is_approved(rule)):
                    await conn.execute(
                        "INSERT INTO rm_regulation_rule_files (rule_id, doc_type, file_name, description, url, content_uid) "
                        "VALUES ($1, $2, $3, $4, $5, $6) ON CONFLICT (rule_id, url) DO UPDATE SET "
                        "doc_type = EXCLUDED.doc_type, file_name = EXCLUDED.file_name, content_uid = EXCLUDED.content_uid",
                        rid, f.get("doc_type"), f.get("file_name"), f.get("description"), f["url"], f.get("content_uid"))
        return int(rid)

    async def mark_invalid(self, rule: Dict[str, Any]) -> int:
        """Отмечает акт недействительным (``fcsRegulationRulesInvalid``): все его редакции; если акт ещё не загружен —
        строка-отметка без файлов.

        Returns:
            int: Число обновлённых строк загруженного акта (0 — сохранена отметка).
        """
        inv = rule.get("invalid") or {}
        at = pg_timestamp(inv.get("date") or rule.get("published_at"))
        res = await self.pool.execute(
            "UPDATE rm_regulation_rules SET status = 'invalid', invalid_at = $2, invalid_reason = $3 "
            "WHERE registry_num = $1", rule["registry_num"], at, inv.get("reason"))
        try:
            n = int(str(res).split()[-1])
        except (ValueError, IndexError):
            n = 0
        if n == 0:
            # сам акт ещё не загружен (утверждён до начала загрузки): строка-отметка, чтобы акт, загруженный позже
            # дозагрузкой за прошлые даты, не считался действующим (статус при upsert не меняется). Версия — из
            # сведений о недействительности (номер редакции, которую признали недействительной)
            await self.pool.execute(
                "INSERT INTO rm_regulation_rules (registry_num, version, eis_id, published_at, rules_type, status, "
                "invalid_at, invalid_reason, data, xml_sha256) VALUES ($1, $2, $3, $4, $5, 'invalid', $6, $7, "
                "'{\"stub\": true}'::jsonb, $8) ON CONFLICT (registry_num, version) DO UPDATE SET status = 'invalid', "
                "invalid_at = EXCLUDED.invalid_at, invalid_reason = EXCLUDED.invalid_reason",
                rule["registry_num"], int(rule.get("version") or 0), rule.get("eis_id"),
                pg_timestamp(rule.get("published_at")), rule.get("rules_type"), at, inv.get("reason"),
                rule.get("xml_sha256"))
        return n

    async def files_to_read(self, rule_id: int) -> List[Dict[str, Any]]:
        """Файлы редакции без текста; файл с тем же ``content_uid`` из другой редакции получает готовый документ."""
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE rm_regulation_rule_files f SET document_id = p.document_id, status = 'done'
                FROM rm_regulation_rule_files p
                WHERE f.rule_id = $1 AND f.document_id IS NULL AND p.document_id IS NOT NULL
                  AND p.content_uid = f.content_uid AND p.id <> f.id
                """, rule_id)
            rows = await conn.fetch("SELECT id, file_name, url, doc_type FROM rm_regulation_rule_files "
                                    "WHERE rule_id = $1 AND document_id IS NULL ORDER BY id", rule_id)
        return [dict(r) for r in rows]

    async def set_file_document(self, file_id: int, document_id: Optional[int], status: str,
                                error: Optional[str] = None) -> None:
        """Результат чтения файла акта."""
        await self.pool.execute(
            "UPDATE rm_regulation_rule_files SET document_id = $2, status = $3, error = $4 WHERE id = $1",
            file_id, document_id, status, error)

    async def save_chunks(self, document_id: int, chunks: Sequence[Dict[str, Any]],
                          embeddings: Sequence[Optional[Sequence[float]]], model: str) -> None:
        """Заменяет фрагменты акта (``chunker = regulation_rules``)."""
        from configs.ai_repo import _vec

        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("DELETE FROM ai_document_chunks WHERE document_id = $1 AND chunker = $2",
                                   document_id, CHUNKER)
                await conn.executemany(
                    "INSERT INTO ai_document_chunks (document_id, chunk_no, text, embedding, embedding_model, chunker, "
                    "heading) VALUES ($1, $2, $3, $4::vector, $5, $6, $7)",
                    [(document_id, i, c["text"], _vec(e) if e is not None else None, model, CHUNKER, c.get("point"))
                     for i, (c, e) in enumerate(zip(chunks, embeddings))])

    async def has_chunks(self, document_id: int) -> bool:
        """Есть ли уже фрагменты документа (общий текст может прийти из другой редакции)."""
        return bool(await self.pool.fetchval(
            "SELECT 1 FROM ai_document_chunks WHERE document_id = $1 AND chunker = $2 LIMIT 1", document_id, CHUNKER))

    async def approver_inns(self, env: Optional[str], inn: str) -> List[str]:
        """ИНН, чьи акты применяются к заказчику: сам заказчик и его учредители по выписке ЕГРЮЛ окружения."""
        out = [str(inn).strip()]
        if env:
            row = await self.pool.fetchrow("SELECT profile FROM rm_egrul WHERE env = $1 AND inn = $2", env, out[0])
            prof = row["profile"] if row else None
            if isinstance(prof, str):
                prof = json.loads(prof)
            out += founder_inns(prof)
        return sorted(set(x for x in out if x))

    async def rules_for(self, inns: Sequence[str], on: Optional[date],
                        types: Sequence[int] = READ_RULE_TYPES) -> List[Dict[str, Any]]:
        """Действующие на дату акты, утверждённые органами с этими ИНН (перечни, нормативные затраты)."""
        rows = await self.pool.fetch(SQL_RULES_FOR, list(inns), on or date.today(), list(types))
        return [dict(r) for r in rows]


def founder_inns(profile: Optional[Dict[str, Any]]) -> List[str]:
    """ИНН юрлиц-учредителей из разобранной выписки ЕГРЮЛ (органы власти и администрации — учредители бюджетных
    учреждений); физлица (12 цифр) не нужны: нормирование утверждают органы."""
    out = []
    for f in (profile or {}).get("founders") or []:
        inn = str((f or {}).get("inn") or "").strip()
        if re.fullmatch(r"\d{10}", inn):
            out.append(inn)
    return out


def relevant(rule: Dict[str, Any], inns: Iterable[str]) -> bool:
    """Читать ли файлы акта: утверждённый перечень или нормативные затраты органа из ``inns`` (проект на обсуждении
    не читается — у новой редакции после утверждения файлы прочитаются)."""
    a = (rule.get("approver") or {}).get("inn")
    return rule.get("rules_type") in READ_RULE_TYPES and bool(a) and a in set(inns) and is_approved(rule)
