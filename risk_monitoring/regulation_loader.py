"""Загрузка реестра правил нормирования ЕИС (ст. 19 44-ФЗ, подсистема RPNZ) во внутреннюю БД, решение 20.12.2026.

Цепочка — как у типовых положений (:mod:`typal_loader`, запросы, пауза и регионы берутся оттуда):

1. ``getDocsByOrgRegionRequest`` по региону и дате, ``subsystemType = RPNZ``, ``documentType44`` —
   ``fcsRegulationRules`` и ``fcsRegulationRulesInvalid`` (документы публичные — токена физлица достаточно);
2. :func:`regulation_rules.parse_rules_xml` → :meth:`RegulationRepo.save_rule` (каждая редакция отдельно) или
   :meth:`RegulationRepo.mark_invalid`;
3. файлы утверждённого акта читаются (``FileReader``: .doc, .docx, PDF, сканы через OCR) только у перечней (вид 7)
   и нормативных затрат (9), утверждённых заказчиками на мониторинге или их учредителями (ИНН из ``rm_egrul``);
   остальные акты региона сохраняются без файлов (реквизиты дешёвые, пригодятся при появлении новых заказчиков —
   :meth:`RegulationLoader.read_pending`);
4. текст — общий документ ``ai_documents``, фрагменты с эмбеддингами — ``chunker = regulation_rules``.
"""
import hashlib
import os
from typing import Any, Dict, List, Optional, Sequence

from configs import settings
from configs.logger import get_logger
from risk_monitoring import progress, regulation_rules
from risk_monitoring.regulation_rules import RegulationRepo
from risk_monitoring.typal_loader import EIS_LIMIT_RE, NO_DATA_RE, TypalLoader

logger = get_logger(__name__)


class RegulationLoader(TypalLoader):
    """Загрузка правил нормирования (запросы ЕИС, регионы и чтение файлов — как у :class:`TypalLoader`).

    Args:
        http_manager: ``HTTPClientManager``.
        repo: ``AIRepo`` (пул Postgres, документы).
        environment: Окружение (регионы и заказчики на мониторинге).
        read_files: Скачивать и читать файлы актов.
    """

    def __init__(self, http_manager: Any, repo: Any, environment: Optional[str] = None, read_files: bool = True):
        """Создаёт загрузчик типовых положений и хранилище правил нормирования."""
        super().__init__(http_manager, repo, environment, read_files)
        self.rules = RegulationRepo(repo.pool)
        self.stats = {"xml": 0, "versions": 0, "invalid": 0, "files_read": 0, "files_failed": 0, "chunks": 0,
                      "metadata_only": 0}
        self.approvers: set = set()      # ИНН заказчиков на мониторинге и их учредителей

    async def load_approvers(self) -> set:
        """ИНН органов, чьи акты нужны: заказчики на мониторинге и их учредители по выпискам ЕГРЮЛ окружения."""
        inns = await self.monitored_inns()
        out = set(inns)
        self.stats["approvers_customers"] = len(inns)
        self.stats["approvers_with_egrul"] = 0
        if inns and self.environment:
            try:
                rows = await self.repo.pool.fetch("SELECT profile FROM rm_egrul WHERE env = $1 AND inn = ANY($2::text[])",
                                                  self.environment.lower(), sorted(inns))
                import json

                self.stats["approvers_with_egrul"] = len(rows)
                for r in rows:
                    prof = r["profile"]
                    out.update(regulation_rules.founder_inns(json.loads(prof) if isinstance(prof, str) else prof))
            except Exception as e:  # noqa: BLE001 — без выписок: только сами заказчики
                logger.info(f"Учредители заказчиков (rm_egrul) не получены: {type(e).__name__}: {e}")
        self.approvers = out
        self.stats["approvers_founders"] = len(out - set(inns))
        return out

    async def load_region(self, region: str, exact_date: str, kind: str = "rules") -> List[Dict[str, Any]]:
        """Акты и сведения о недействительности региона за дату.

        Args:
            region: Код региона.
            exact_date: Дата ``ГГГГ-ММ-ДД``.
            kind: Не используется (совместимость с :meth:`TypalLoader.load_region`).

        Returns:
            List[Dict[str, Any]]: Результаты по документам (:meth:`load_xml`).
        """
        import asyncio

        out: List[Dict[str, Any]] = []
        for doc_type in settings.REGULATION_DOCUMENT_TYPES:
            progress.subject(f"Правила нормирования ({doc_type}), регион {region}, {exact_date}")
            res: Dict[str, Any] = {}
            for attempt in range(settings.TYPAL_EIS_LIMIT_RETRIES + 1):
                await self._eis_pause()
                async with progress.step(f"запрос в ЕИС (getDocsByOrgRegionRequest, {settings.REGULATION_SUBSYSTEM})") as st:
                    res = await self.eis._parse_eis_soap_ip("getDocsByOrgRegionRequest",
                                                            subsystem_type=settings.REGULATION_SUBSYSTEM,
                                                            org_region=str(region), fz=44, document_type=doc_type,
                                                            exact_date=exact_date)
                    st["detail"] = f"{res.get('status')}, файлов {len(res.get('files') or [])}"
                err = str(res.get("error") or "")
                if res.get("status") == "success" or not EIS_LIMIT_RE.search(err) \
                        or attempt == settings.TYPAL_EIS_LIMIT_RETRIES:
                    break
                await asyncio.sleep(settings.TYPAL_EIS_LIMIT_WAIT_SEC)
            if res.get("status") != "success":
                err = str(res.get("error") or "")
                (logger.info if NO_DATA_RE.search(err) else logger.warning)(
                    f"Правила нормирования {doc_type} {region} за {exact_date}: {err[:300]}")
                continue
            for f in res.get("files") or []:
                path = f.get("file_path")
                if not path or not str(path).lower().endswith(".xml"):
                    continue
                try:
                    with open(path, "rb") as fh:
                        out.append(await self.load_xml(fh.read(), source=f.get("filename")))
                except ValueError as e:
                    logger.info(f"{f.get('filename')}: не правила нормирования ({e})")
                finally:
                    if os.path.exists(path):
                        os.unlink(path)
        return out

    async def load_xml(self, raw: bytes, source: Optional[str] = None) -> Dict[str, Any]:
        """Сохраняет редакцию акта (или отмечает недействительность) и читает файлы нужных актов.

        Raises:
            ValueError: Не документ реестра нормирования.
        """
        rule = regulation_rules.parse_rules_xml(raw)
        self.stats["xml"] += 1
        head = {"registry_num": rule["registry_num"], "version": rule["version"], "kind": rule["kind"],
                "rules_type": rule.get("rules_type"), "approver_inn": (rule.get("approver") or {}).get("inn")}
        if rule["kind"] == "invalid":
            head["updated"] = await self.rules.mark_invalid(rule)
            self.stats["invalid"] += 1
            return head
        progress.subject(f"Правила нормирования {rule['registry_num']} ред. {rule['version']}")
        rid = await self.rules.save_rule(rule)
        self.stats["versions"] += 1
        head["rule_id"] = rid
        if self.read_files and regulation_rules.relevant(rule, self.approvers):
            head["files"] = await self._read_rule_files(rid)
        else:
            self.stats["metadata_only"] += 1
        logger.info(f"Правила нормирования {rule['registry_num']} ред. {rule['version']} ({source}): вид "
                    f"{rule.get('rules_type')}, утвердил {head['approver_inn']}, файлов {len(head.get('files') or [])}")
        return head

    async def read_pending(self, inns: Optional[Sequence[str]] = None) -> Dict[str, int]:
        """Читает файлы последних редакций нужных актов, сохранённых без файлов (новые заказчики, сбои чтения).

        Args:
            inns: ИНН утвердивших органов; ``None`` — :attr:`approvers`.

        Returns:
            Dict[str, int]: ``rules`` — редакций обработано, ``files`` — файлов прочитано.
        """
        rows = await self.repo.pool.fetch(
            """
            SELECT DISTINCT ON (registry_num) id FROM rm_regulation_rules
            WHERE approver_inn = ANY($1::text[]) AND rules_type = ANY($2::int[]) AND status = 'active'
            ORDER BY registry_num, version DESC
            """, sorted(inns or self.approvers), list(regulation_rules.READ_RULE_TYPES))
        n = 0
        for r in rows:
            n += sum(1 for f in await self._read_rule_files(int(r["id"])) if f["status"] == "done")
        return {"rules": len(rows), "files": n}

    async def _read_rule_files(self, rule_id: int) -> List[Dict[str, Any]]:
        """Скачивает и читает файлы редакции без текста; режет текст на фрагменты с эмбеддингами."""
        out = []
        for f in await self.rules.files_to_read(rule_id):
            try:
                async with progress.step(f"скачивание и чтение акта «{f['file_name']}»") as st:
                    doc_id, chunks = await self._read_rule_one(f)
                    st["detail"] = f"документ {doc_id}, фрагментов {chunks}" if doc_id else "текст не извлечён"
                status = "done" if doc_id else "no_text"
                await self.rules.set_file_document(f["id"], doc_id, status)
                self.stats["files_read"] += 1
                out.append({"file_name": f["file_name"], "status": status, "chunks": chunks})
            except Exception as e:  # noqa: BLE001 — сбой одного файла не останавливает остальные
                logger.warning(f"Файл правил нормирования {f['file_name']}: {type(e).__name__}: {e}")
                await self.rules.set_file_document(f["id"], None, "failed", f"{type(e).__name__}: {e}"[:500])
                self.stats["files_failed"] += 1
                out.append({"file_name": f["file_name"], "status": "failed", "error": str(e)[:300]})
        return out

    async def _read_rule_one(self, f: Dict[str, Any]):
        """Один файл: скачать, прочитать (или взять готовый текст по хэшу), нарезать на фрагменты.

        Returns:
            tuple: ``(document_id | None, число фрагментов)``.
        """
        res = await self.eis._download_eis_file(file_url=f["url"], procurement_id=None)
        if not res or res.get("status") != "success":
            raise RuntimeError((res or {}).get("error") or "файл не скачан")
        path = res["file_path"]
        try:
            with open(path, "rb") as fh:
                sha = hashlib.sha256(fh.read()).hexdigest()
            size = os.path.getsize(path)
            ext = os.path.splitext(f["file_name"] or "")[1].lower() or res.get("file_extension") or ".bin"
            doc = await self.repo.get_document_by_sha(sha)
            if doc and doc["text"]:
                doc_id, text = int(doc["id"]), doc["text"]
            else:
                text = await self._file_reader().read_file(path, f["file_name"])
                if not text or not text.strip():
                    await self.repo.upsert_document(sha, None, ext, size, None, ocr_status="failed",
                                                    ocr_error="Не удалось извлечь текст")
                    return None, 0
                doc_id = await self.repo.upsert_document(sha, hashlib.sha256(text.encode("utf-8")).hexdigest(), ext,
                                                         size, text, reader="file_reader")
        finally:
            if os.path.exists(path):
                os.unlink(path)
        if await self.rules.has_chunks(int(doc_id)):
            return int(doc_id), 0
        return int(doc_id), await self._index_chunks(int(doc_id), text)

    async def _index_chunks(self, document_id: int, text: str) -> int:
        """Фрагменты акта и эмбеддинги (без эмбеддингов фрагменты всё равно сохраняются)."""
        chunks = regulation_rules.split_chunks(text)
        vectors: Sequence[Optional[Sequence[float]]] = [None] * len(chunks)
        try:
            from configs.embedding_client import EmbeddingClient

            e = self._emb_cfg
            emb = EmbeddingClient(e.api_url, e.api_key, e.model, batch_size=e.batch_size, http_manager=self.http_manager)
            vectors = list(await emb.get_embeddings([c["text"] for c in chunks], strict=True))
        except Exception as ex:  # noqa: BLE001
            logger.warning(f"Эмбеддинги акта {document_id} не получены: {type(ex).__name__}: {ex}")
        await self.rules.save_chunks(document_id, chunks, vectors, self.embedding_model)
        self.stats["chunks"] += len(chunks)
        return len(chunks)
