from contextlib import asynccontextmanager
import json
from typing import Any, Dict, List, Optional, Sequence, Tuple

import asyncpg

from configs.config import Config
from configs.logger import get_logger
from knowledge_store.documents import strip_nul

# Схема нарезки чанков риск-мониторинга (split_large_text, 800 токенов). Чанки экспертизы того же документа
# лежат в той же таблице с chunker = 'pages_v2'. Условие пишется литералом: только так планировщик выбирает
# частичный HNSW-индекс idx_ai_chunks_emb_rm (миграция 005).
RM_CHUNKER = "rm_tokens_800"
CHUNKS_LOCK_NS = 7213018   # пространство pg_advisory_xact_lock(int, int) для записи чанков РМ документа
RM_CHUNKER_SQL = f"chunker = '{RM_CHUNKER}'"

logger = get_logger(__name__)

SQL_SAVE_RM_RESULT = """
INSERT INTO ai_rm_results (env, kind, external_id, ai_analysis, status, debug, pushed, push_error,
                           analyzed_at, pushed_at)
VALUES ($1, $2, $3, $4::jsonb, $5, $6, $7, $8, NOW(), CASE WHEN $7 THEN NOW() END)
ON CONFLICT (env, kind, external_id) DO UPDATE SET
    ai_analysis = EXCLUDED.ai_analysis, status = EXCLUDED.status, debug = EXCLUDED.debug,
    pushed = EXCLUDED.pushed, push_error = EXCLUDED.push_error, analyzed_at = NOW(),
    pushed_at = EXCLUDED.pushed_at
"""
"""Сохранение результата риск-мониторинга (последний по объекту): :meth:`AIRepo.save_rm_result` / ``save_rm_results``."""


def _load(v: Any) -> Any:
    """asyncpg без кодека возвращает jsonb строкой."""
    return json.loads(v) if isinstance(v, str) else v


def _undefined_table(e: BaseException) -> bool:
    """Ошибка «нет такой таблицы» (asyncpg ``UndefinedTableError``, SQLSTATE 42P01). По имени и коду, а не по классу:
    в тестах asyncpg бывает заглушкой."""
    return type(e).__name__ == "UndefinedTableError" or getattr(e, "sqlstate", None) == "42P01"


def _vec(v: Sequence[float]) -> str:
    """Формат pgvector: '[0.1,0.2,...]' (приводится к vector через $n::vector)."""
    return "[" + ",".join(f"{float(x):.6f}" for x in v) + "]"


class AIRepo:
    """
    Репозиторий таблиц ai_documents / ai_document_chunks / ai_document_analysis / ai_file_links.

    Пул создаётся внутри async-контекста (как HTTPClientManager), потому что Celery-задача
    запускает собственный event loop через asyncio.run(), и глобальный пул к нему привязать нельзя.

        async with AIRepo() as repo:
            ...
    """

    def __init__(self, min_size: int = 1, max_size: int = 4):
        self.min_size = min_size
        self.max_size = max_size
        self.pool: Optional[asyncpg.Pool] = None

    async def __aenter__(self):
        """Создаёт пул соединений с Postgres сервиса (параметры ``DB_*``)."""
        self.pool = await asyncpg.create_pool(
            host=Config.DB_HOST,
            port=int(Config.DB_PORT),
            database=Config.DB_NAME,
            user=Config.DB_USER,
            password=Config.DB_PASSWORD,
            min_size=self.min_size,
            max_size=self.max_size,
            max_inactive_connection_lifetime=300,
        )
        return self

    async def __aexit__(self, exc_type, exc, tb):
        """Закрывает пул соединений."""
        if self.pool:
            await self.pool.close()

    @asynccontextmanager
    async def advisory_lock(self, name: str):
        """Межпроцессная блокировка по имени (``pg_try_advisory_lock``) на отдельном соединении — не из пула.

        Блокировка держится, пока открыт блок, и снимается сама, если процесс упал или соединение оборвалось
        (перезапуск воркера не оставляет «вечной» блокировки).

        Args:
            name: Имя блокировки (например, ``rm_daily:stage:2026-08-03``).

        Yields:
            bool: ``True`` — блокировка взята; ``False`` — её держит другой процесс.
        """
        conn = await asyncpg.connect(host=Config.DB_HOST, port=int(Config.DB_PORT), database=Config.DB_NAME,
                                     user=Config.DB_USER, password=Config.DB_PASSWORD)
        try:
            got = bool(await conn.fetchval("SELECT pg_try_advisory_lock(hashtext($1))", name))
            try:
                yield got
            finally:
                if got:
                    try:
                        await conn.execute("SELECT pg_advisory_unlock(hashtext($1))", name)
                    except Exception:  # noqa: BLE001 — закрытие соединения снимет блокировку
                        pass
        finally:
            await conn.close()

    # ---------- ссылки внешний файл -> документ ----------

    async def get_link(self, env: str, external_file_id: int) -> Optional[asyncpg.Record]:
        """Документ, связанный с внешним файлом ``risk_monitoring_files.id``, и хэш его содержимого.

        Args:
            env: Окружение внешней системы (dev / stage / prod) — id файлов в окружениях разные.
            external_file_id: ``risk_monitoring_files.id``.

        Returns:
            Optional[asyncpg.Record]: ``document_id``, ``content_sha256`` или ``None``.
        """
        return await self.pool.fetchrow(
            """
            SELECT l.document_id, d.content_sha256
            FROM ai_file_links l JOIN ai_documents d ON d.id = l.document_id
            WHERE l.env=$1 AND l.external_file_id=$2
            """,
            env, external_file_id,
        )

    async def link_file(self, env: str, external_file_id: int, document_id: int,
                        card_id: Optional[int] = None) -> None:
        """Связывает внешний файл с документом (повторная связь перезаписывается).

        Новая ссылка живёт не дольше ``RM_TEXT_MAX_RETENTION_DAYS`` от загрузки; при закрытии закупки срок
        сокращается (:meth:`close_card`). Повторная связь срок и закрытие не меняет.

        Args:
            env: Окружение внешней системы.
            external_file_id: ``risk_monitoring_files.id``.
            document_id: ``ai_documents.id``.
            card_id: ``risk_monitoring_contracts.id`` — карточка закупки файла (для срока хранения).
        """
        await self.pool.execute(
            """
            INSERT INTO ai_file_links (env, external_file_id, document_id, rm_card_id, expires_at)
            VALUES ($1, $2, $3, $4, NOW() + make_interval(days => $5))
            ON CONFLICT (env, external_file_id)
            DO UPDATE SET document_id = EXCLUDED.document_id, linked_at = NOW(),
                          rm_card_id = COALESCE(EXCLUDED.rm_card_id, ai_file_links.rm_card_id),
                          expires_at = COALESCE(ai_file_links.expires_at, EXCLUDED.expires_at)
            """,
            env, external_file_id, document_id, card_id, Config.RM_TEXT_MAX_RETENTION_DAYS,
        )

    async def close_card(self, env: str, card_id: int, closed_at: Any) -> int:
        """Закупка/контракт закрыты: ссылки файлов карточки живут ещё ``RM_TEXT_AFTER_CLOSE_DAYS`` после закрытия.

        Срок только сокращается (не дольше прежнего потолка); повторное закрытие не сдвигает дату.

        Args:
            env: Окружение внешней системы.
            card_id: ``risk_monitoring_contracts.id``.
            closed_at: Дата закрытия (``datetime``).

        Returns:
            int: Число ссылок, для которых зафиксировано закрытие.
        """
        rows = await self.pool.fetch(
            """
            UPDATE ai_file_links
            SET closed_at = COALESCE(closed_at, $3),
                expires_at = LEAST(COALESCE(expires_at, 'infinity'::timestamptz),
                                   COALESCE(closed_at, $3) + make_interval(days => $4))
            WHERE env = $1 AND rm_card_id = $2
            RETURNING external_file_id
            """,
            env, int(card_id), closed_at, Config.RM_TEXT_AFTER_CLOSE_DAYS,
        )
        return len(rows)

    async def reopen_card(self, env: str, card_id: int) -> int:
        """Закупка возобновлена: закрытие снимается, срок — снова потолок от загрузки.

        Args:
            env: Окружение внешней системы.
            card_id: ``risk_monitoring_contracts.id``.

        Returns:
            int: Число ссылок.
        """
        rows = await self.pool.fetch(
            """
            UPDATE ai_file_links
            SET closed_at = NULL, expires_at = linked_at + make_interval(days => $3)
            WHERE env = $1 AND rm_card_id = $2 AND closed_at IS NOT NULL
            RETURNING external_file_id
            """,
            env, int(card_id), Config.RM_TEXT_MAX_RETENTION_DAYS,
        )
        return len(rows)

    # ---------- документы ----------

    async def get_document_by_sha(self, content_sha256: str) -> Optional[asyncpg.Record]:
        """Документ по SHA-256 содержимого файла (дедупликация одинаковых файлов).

        Args:
            content_sha256: Хэш байтов файла.

        Returns:
            Optional[asyncpg.Record]: ``id``, ``text``, ``ocr_status`` или ``None``.
        """
        return await self.pool.fetchrow(
            "SELECT id, text, ocr_status FROM ai_documents WHERE content_sha256=$1",
            content_sha256,
        )

    async def get_document(self, document_id: int) -> Optional[asyncpg.Record]:
        """Документ по id.

        Args:
            document_id: ``ai_documents.id``.

        Returns:
            Optional[asyncpg.Record]: ``id``, ``text``, ``ocr_status``, ``text_purged_at`` или ``None``.
        """
        return await self.pool.fetchrow(
            "SELECT id, text, ocr_status, text_purged_at FROM ai_documents WHERE id=$1", document_id
        )

    async def upsert_document(
        self,
        content_sha256: str,
        text_sha256: Optional[str],
        file_ext: str,
        size_bytes: int,
        text: Optional[str],
        ocr_status: str = "done",
        ocr_error: Optional[str] = None,
        reader: Optional[str] = None,
    ) -> int:
        """Создаёт или обновляет документ по хэшу содержимого.

        Документ общий с экспертизами (``pe_documents.ai_document_id``): текст, записанный здесь, используется
        и ``/evaluate-documents`` (при ``DOC_DEDUP_ENABLED``).

        Args:
            content_sha256: SHA-256 байтов файла.
            text_sha256: SHA-256 извлечённого текста (поиск точных дублей между форматами).
            file_ext: Расширение файла.
            size_bytes: Размер файла.
            text: Извлечённый текст (``None``, если извлечь не удалось).
            ocr_status: ``done`` / ``failed``.
            ocr_error: Причина неудачи.
            reader: Способ чтения (``rm_pdf_text`` / ``file_reader``).

        Returns:
            int: ``ai_documents.id``.
        """
        # ON CONFLICT защищает от гонки: два воркера обрабатывают один и тот же файл
        return await self.pool.fetchval(
            """
            INSERT INTO ai_documents
                (content_sha256, text_sha256, file_ext, size_bytes, text, ocr_status, ocr_error, reader)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            ON CONFLICT (content_sha256) DO UPDATE SET
                text_sha256 = EXCLUDED.text_sha256,
                text        = EXCLUDED.text,
                ocr_status  = EXCLUDED.ocr_status,
                ocr_error   = EXCLUDED.ocr_error,
                reader      = EXCLUDED.reader,
                text_purged_at = CASE WHEN EXCLUDED.text IS NOT NULL THEN NULL ELSE ai_documents.text_purged_at END,
                updated_at  = NOW()
            RETURNING id
            """,
            content_sha256, text_sha256, file_ext, size_bytes, strip_nul(text), ocr_status, ocr_error, reader,
        )

    # ---------- чанки и эмбеддинги ----------

    async def has_chunks(self, document_id: int, embedding_model: str) -> bool:
        """Есть ли у документа чанки РМ (нарезка ``rm_tokens_800``) с эмбеддингами указанной модели."""
        return bool(await self.pool.fetchval(
            f"SELECT 1 FROM ai_document_chunks WHERE document_id=$1 AND embedding_model=$2 AND {RM_CHUNKER_SQL} LIMIT 1",
            document_id, embedding_model,
        ))

    async def save_chunks(
        self,
        document_id: int,
        chunks: List[str],
        embeddings: Sequence[Sequence[float]],
        embedding_model: str,
    ) -> None:
        """Заменяет чанки РМ (нарезка ``rm_tokens_800``) документа для модели эмбеддингов (в одной транзакции).

        Чанки экспертизы (``pages_v2``) того же документа не затрагиваются.

        Args:
            document_id: ``ai_documents.id``.
            chunks: Тексты чанков.
            embeddings: Векторы в порядке чанков.
            embedding_model: Название модели эмбеддингов.
        """
        rows = [
            (document_id, i, strip_nul(chunk), _vec(emb), embedding_model)
            for i, (chunk, emb) in enumerate(zip(chunks, embeddings))
        ]
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                # один документ (одинаковый файл в разных закупках) могут считать два воркера сразу: без блокировки
                # оба удаляли «ничего» и вставляли свои чанки — второй падал на уникальном ключе (20.12.2026, файл
                # 355644, document_id 226950). Блокировка транзакции по документу: второй ждёт и заменяет чанки
                # первого целиком
                await conn.execute("SELECT pg_advisory_xact_lock($1, $2)", CHUNKS_LOCK_NS, int(document_id) % 2147483647)
                await conn.execute(
                    f"DELETE FROM ai_document_chunks WHERE document_id=$1 AND embedding_model=$2 AND {RM_CHUNKER_SQL}",
                    document_id, embedding_model,
                )
                await conn.executemany(
                    f"""
                    INSERT INTO ai_document_chunks
                        (document_id, chunk_no, text, embedding, embedding_model, chunker)
                    VALUES ($1, $2, $3, $4::vector, $5, '{RM_CHUNKER}')
                    """,
                    rows,
                )

    async def find_similar_chunks(
        self, embedding: Sequence[float], embedding_model: str, limit: int = 10
    ) -> List[asyncpg.Record]:
        """Семантический поиск (KPI-371…374): похожие фрагменты документов."""
        return await self.pool.fetch(
            """
            SELECT document_id, chunk_no, text,
                   1 - (embedding <=> $1::vector) AS similarity
            FROM ai_document_chunks
            WHERE embedding_model = $2 AND chunker = 'rm_tokens_800'
            ORDER BY embedding <=> $1::vector
            LIMIT $3
            """,
            _vec(embedding), embedding_model, limit,
        )

    @staticmethod
    def _rm_result_args(env: str, kind: str, external_id: int, ai_analysis: Dict[str, Any], pushed: bool,
                        push_error: Optional[str] = None) -> tuple:
        """Параметры запроса :data:`SQL_SAVE_RM_RESULT` для одного результата."""
        pipeline = (ai_analysis or {}).get("pipeline") or {}
        return (env, kind, int(external_id), json.dumps(ai_analysis, ensure_ascii=False, default=str),
                pipeline.get("status"), bool(pipeline.get("debug")), bool(pushed), push_error)

    async def save_rm_result(self, env: str, kind: str, external_id: int, ai_analysis: Dict[str, Any],
                             pushed: bool, push_error: Optional[str] = None) -> None:
        """Сохраняет результат анализа риск-мониторинга (последний по файлу / XML).

        Args:
            env: Окружение.
            kind: ``file`` / ``xml``.
            external_id: id во внешней БД.
            ai_analysis: Результат (то, что пишется в ``ai_analysis`` внешней БД).
            pushed: Записан ли во внешнюю БД.
            push_error: Ошибка записи.
        """
        await self.pool.execute(SQL_SAVE_RM_RESULT,
                                *self._rm_result_args(env, kind, external_id, ai_analysis, pushed, push_error))
        await self.save_rm_snapshots(env, kind, [(external_id, ai_analysis)])

    async def save_rm_results(self, env: str, kind: str,
                              items: List[Tuple[int, Dict[str, Any], bool, Optional[str]]]) -> int:
        """Сохраняет пачку результатов одним ``executemany`` в одной транзакции (как :meth:`save_rm_result`).

        Нужна массовым пересчётам (затухание рисков, решения аналитиков): раньше каждая закупка сохранялась
        отдельным запросом.

        Args:
            env: Окружение.
            kind: ``file`` / ``xml`` / ``contract`` …
            items: ``(external_id, ai_analysis, pushed, push_error)``.

        Returns:
            int: Сохранено строк.
        """
        if not items:
            return 0
        args = [self._rm_result_args(env, kind, eid, ai, pushed, err) for eid, ai, pushed, err in items]
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.executemany(SQL_SAVE_RM_RESULT, args)
        await self.save_rm_snapshots(env, kind, [(eid, ai) for eid, ai, _, _ in items])
        return len(args)

    # ------------------------------------------------------------------ срезы оценки на дату (rm_snapshots)
    # Таблицы нет (миграция 017 не применена) — срезы выключаются до перезапуска процесса, анализ не страдает
    _snapshots_off = False
    _snapshots_create_tried = False

    async def _create_snapshots_table(self) -> bool:
        """Создаёт ``rm_snapshots`` текстом миграции 017 (``CREATE … IF NOT EXISTS``); одна попытка на процесс.

        Returns:
            bool: Таблица создана (или уже есть).
        """
        from pathlib import Path

        AIRepo._snapshots_create_tried = True
        sql_path = Path(__file__).resolve().parent.parent / "migrations" / "017_rm_snapshots.sql"
        try:
            await self.pool.execute(sql_path.read_text(encoding="utf-8"))
            logger.info("Таблица rm_snapshots создана (миграция 017)")
            return True
        except Exception as e:  # noqa: BLE001 — нет прав, гонка процессов и т. п.
            try:   # другой процесс мог создать её одновременно с нами
                if await self.pool.fetchval("SELECT to_regclass('rm_snapshots') IS NOT NULL"):
                    return True
            except Exception:  # noqa: BLE001
                pass
            logger.warning(f"Таблица rm_snapshots не создана: {type(e).__name__}: {e}")
            return False

    async def last_rm_snapshots(self, env: str, kind: str, external_ids: Sequence[int]) -> Dict[int, Dict[str, Any]]:
        """Последний записанный срез каждого объекта (по времени записи).

        Args:
            env: Окружение.
            kind: ``contract`` / ``organisation``.
            external_ids: id во внешней БД.

        Returns:
            Dict[int, Dict[str, Any]]: ``id → срез`` (поле ``data``).
        """
        ids = sorted({int(i) for i in external_ids if i is not None})
        if not ids:
            return {}
        rows = await self.pool.fetch(
            "SELECT DISTINCT ON (external_id) external_id, data FROM rm_snapshots "
            "WHERE env = $1 AND kind = $2 AND external_id = ANY($3::bigint[]) "
            "ORDER BY external_id, recorded_at DESC, id DESC",
            env, kind, ids,
        )
        return {int(r["external_id"]): _load(r["data"]) for r in rows}

    async def save_rm_snapshots(self, env: str, kind: str, items: Sequence[Tuple[int, Dict[str, Any]]],
                                source: Optional[str] = None) -> int:
        """Пишет срезы оценки для результатов закупок и организаций (:mod:`risk_monitoring.snapshots`).

        Вызывается после сохранения результата (:meth:`save_rm_result`, :meth:`save_rm_results`). Срез пишется, только
        если отличается от последнего по объекту. Любой сбой (нет таблицы, нет соединения) не мешает сохранению
        результата: срезы — дополнительные данные.

        Args:
            env: Окружение.
            kind: Вид результата; срезы только для ``contract`` и ``organisation``.
            items: ``(external_id, ai_analysis)``.
            source: Принудительный источник среза (``seed`` — начальное заполнение), иначе — по результату.

        Returns:
            int: Записано срезов.
        """
        from datetime import date as _date

        from configs import settings
        from risk_monitoring import snapshots

        if kind not in snapshots.KINDS or not items or AIRepo._snapshots_off \
                or not getattr(settings, "RM_SNAPSHOTS_ENABLED", False):
            return 0
        try:
            last = await self.last_rm_snapshots(env, kind, [eid for eid, _ in items])
            rows = snapshots.to_write(kind, items, last, float(getattr(settings, "RM_SNAPSHOT_MIN_SCORE_DELTA", 1.0)))
            if not rows:
                return 0
            args = []
            for eid, snap in rows:
                if source:
                    snap = {**snap, "source": source}
                # asyncpg принимает для date только datetime.date, не строку
                args.append((env, kind, int(eid), _date.fromisoformat(snap["as_of"]), snap["source"], snap.get("score"), snap.get("zone"),
                             json.dumps(snap, ensure_ascii=False, default=str)))
            await self.pool.executemany(
                "INSERT INTO rm_snapshots (env, kind, external_id, as_of, source, score, zone, data) "
                "VALUES ($1, $2, $3, $4::date, $5, $6::float8, $7, $8::jsonb)", args)
            return len(args)
        except Exception as e:  # noqa: BLE001 — срез не должен ломать сохранение результата
            if not _undefined_table(e):
                logger.warning(f"Срезы оценки ({kind}) не записаны: {type(e).__name__}: {e}")
                return 0
            # миграцию на проде применяет девопс; чтобы срезы копились и до неё, таблица создаётся тем же
            # идемпотентным SQL (повторный apply_migrations ничего не сломает). Не вышло — срезы выключаются
            if not AIRepo._snapshots_create_tried and await self._create_snapshots_table():
                return await self.save_rm_snapshots(env, kind, items, source)
            AIRepo._snapshots_off = True
            logger.warning("Срезы оценки не пишутся: нет таблицы rm_snapshots (миграция 017 не применена)")
        return 0

    async def replace_history_snapshots(self, env: str, kind: str, external_id: int,
                                        series: Sequence[Dict[str, Any]], min_delta: float = 1.0) -> int:
        """Заменяет ряд срезов «история на даты» объекта (``source = history``): удаляет прежний и пишет новый.

        Ряд прореживается так же, как живые срезы: срез, не отличающийся от предыдущего в ряду
        (:func:`risk_monitoring.snapshots.changed`), не пишется. Срезы анализа, пересчётов и начального заполнения
        не трогаются. Сбой не выбрасывается: ряд — дополнительные данные.

        Args:
            env: Окружение.
            kind: ``contract`` / ``organisation``.
            external_id: id во внешней БД.
            series: Срезы по возрастанию ``as_of``.
            min_delta: Порог изменения балла.

        Returns:
            int: Записано срезов.
        """
        from datetime import date as _date

        from risk_monitoring import snapshots

        if AIRepo._snapshots_off:
            return 0
        kept = snapshots.thin(series, min_delta)
        args = [(env, kind, int(external_id), _date.fromisoformat(s["as_of"]), "history", s.get("score"), s.get("zone"),
                 json.dumps(s, ensure_ascii=False, default=str)) for s in kept]
        try:
            async with self.pool.acquire() as conn:
                async with conn.transaction():
                    await conn.execute("DELETE FROM rm_snapshots WHERE env = $1 AND kind = $2 AND external_id = $3 "
                                       "AND source = 'history'", env, kind, int(external_id))
                    if args:
                        await conn.executemany(
                            "INSERT INTO rm_snapshots (env, kind, external_id, as_of, source, score, zone, data) "
                            "VALUES ($1, $2, $3, $4::date, $5, $6::float8, $7, $8::jsonb)", args)
            return len(args)
        except Exception as e:  # noqa: BLE001
            if _undefined_table(e) and not AIRepo._snapshots_create_tried and await self._create_snapshots_table():
                return await self.replace_history_snapshots(env, kind, external_id, series, min_delta)
            logger.warning(f"Ряд срезов {kind} {external_id} не записан: {type(e).__name__}: {e}")
            return 0

    async def stale_history_ids(self, env: str, hours: int) -> List[int]:
        """Закупки, результат которых сохранён за последние ``hours`` часов, а ряд «история на даты» с тех пор не
        пересобирался. Сохранение пересчётом затухания не в счёт: ряд считает затухание сам.

        Returns:
            List[int]: id закупок; таблицы срезов нет — пусто.
        """
        from risk_monitoring import snapshots

        try:
            rows = await self.pool.fetch(
                "SELECT r.external_id, r.ai_analysis->'pipeline'->>'decay_recalc_at' AS decay_at, "
                "r.ai_analysis->'pipeline'->>'decisions_recalc_at' AS decisions_at, "
                "r.ai_analysis->>'analyzed_at' AS analyzed_at FROM ai_rm_results r "
                "WHERE r.env = $1 AND r.kind = 'contract' AND r.analyzed_at > NOW() - make_interval(hours => $2::int) "
                "AND NOT EXISTS (SELECT 1 FROM rm_snapshots s WHERE s.env = r.env AND s.kind = 'contract' "
                "AND s.external_id = r.external_id AND s.source = 'history' AND s.recorded_at >= r.analyzed_at) "
                "ORDER BY r.external_id", env, int(hours))
        except Exception as e:  # noqa: BLE001
            if not _undefined_table(e):
                logger.warning(f"Закупки с устаревшей историей не получены: {type(e).__name__}: {e}")
            return []
        out = []
        for r in rows:
            ai = {"analyzed_at": r["analyzed_at"],
                  "pipeline": {"decay_recalc_at": r["decay_at"], "decisions_recalc_at": r["decisions_at"]}}
            if snapshots.source_of(ai) != "decay":
                out.append(int(r["external_id"]))
        return out

    async def snapshots_at(self, env: str, kind: str, on: str, external_ids: Optional[Sequence[int]] = None,
                           source: Optional[str] = None) -> Dict[int, Dict[str, Any]]:
        """Состояние объектов на конец дня ``on``: последний срез с датой состояния не позже ``on`` (при равной
        дате — записанный последним).

        Args:
            env: Окружение.
            kind: ``contract`` / ``organisation``.
            on: Дата ``ГГГГ-ММ-ДД``.
            external_ids: Только эти объекты (по умолчанию — все).
            source: Только срезы этого источника (``history`` — ряд «на даты»).

        Returns:
            Dict[int, Dict[str, Any]]: ``id → срез``; таблицы нет — пусто.
        """
        from datetime import date as _date

        ids = sorted({int(i) for i in external_ids if i is not None}) if external_ids is not None else None
        if ids is not None and not ids:
            return {}
        try:
            rows = await self.pool.fetch(
                "SELECT DISTINCT ON (external_id) external_id, data FROM rm_snapshots "
                "WHERE env = $1 AND kind = $2 AND as_of <= $3::date "
                "AND ($4::bigint[] IS NULL OR external_id = ANY($4::bigint[])) AND ($5::text IS NULL OR source = $5) "
                "ORDER BY external_id, as_of DESC, recorded_at DESC, id DESC",
                env, kind, _date.fromisoformat(str(on)[:10]), ids, source)
        except Exception as e:  # noqa: BLE001
            if not _undefined_table(e):
                raise
            return {}
        return {int(r["external_id"]): _load(r["data"]) for r in rows}

    # --- выписки ЕГРЮЛ (rm_egrul, миграция 019; связанность участников, 10.12.2026) ---
    _egrul_create_tried = False

    async def _create_egrul_table(self) -> bool:
        """Создаёт ``rm_egrul`` текстом миграции 019 (``IF NOT EXISTS``); одна попытка на процесс."""
        from pathlib import Path

        AIRepo._egrul_create_tried = True
        sql_path = Path(__file__).resolve().parent.parent / "migrations" / "019_rm_egrul.sql"
        try:
            await self.pool.execute(sql_path.read_text(encoding="utf-8"))
            logger.info("Таблица rm_egrul создана (миграция 019)")
            return True
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Таблица rm_egrul не создана: {type(e).__name__}: {e}")
            return False

    async def save_egrul(self, env: str, inn: str, extract_id: Optional[int], sha256: Optional[str],
                         name: Optional[str], profile: Optional[Dict[str, Any]], error: Optional[str]) -> None:
        """Записывает (заменяет) выписку ЕГРЮЛ по ИНН; при ошибке запроса прежний профиль сохраняется."""
        sql = ("INSERT INTO rm_egrul (env, inn, extract_id, sha256, name, profile, error, requested_at) "
               "VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7, NOW()) ON CONFLICT (env, inn) DO UPDATE SET "
               "extract_id = COALESCE(EXCLUDED.extract_id, rm_egrul.extract_id), "
               "sha256 = COALESCE(EXCLUDED.sha256, rm_egrul.sha256), name = COALESCE(EXCLUDED.name, rm_egrul.name), "
               "profile = COALESCE(EXCLUDED.profile, rm_egrul.profile), error = EXCLUDED.error, "
               "requested_at = EXCLUDED.requested_at")
        args = (env, inn, extract_id, sha256, name, json.dumps(profile, ensure_ascii=False) if profile else None,
                error)
        try:
            await self.pool.execute(sql, *args)
        except Exception as e:  # noqa: BLE001
            if _undefined_table(e) and not AIRepo._egrul_create_tried and await self._create_egrul_table():
                await self.pool.execute(sql, *args)
                return
            raise

    async def egrul_rows(self, env: str, inns: Optional[Sequence[str]] = None) -> Dict[str, Dict[str, Any]]:
        """Выписки ЕГРЮЛ: ``inn → {extract_id, name, profile, error, requested_at}``; все или по ``inns``.

        Таблицы нет — пусто (и она создаётся, чтобы чтение не засоряло журнал PostgreSQL)."""
        try:
            if inns is None:
                rows = await self.pool.fetch("SELECT * FROM rm_egrul WHERE env = $1", env)
            else:
                rows = await self.pool.fetch("SELECT * FROM rm_egrul WHERE env = $1 AND inn = ANY($2::text[])", env,
                                             sorted({str(i) for i in inns}))
        except Exception as e:  # noqa: BLE001
            if _undefined_table(e):
                if not AIRepo._egrul_create_tried:
                    await self._create_egrul_table()
            else:
                logger.warning(f"Выписки ЕГРЮЛ не прочитаны: {type(e).__name__}: {e}")
            return {}
        out = {}
        for r in rows:
            d = dict(r)
            if isinstance(d.get("profile"), str):
                d["profile"] = json.loads(d["profile"])
            out[d["inn"]] = d
        return out

    async def egrul_profiles(self, env: str) -> Dict[str, Dict[str, Any]]:
        """Профили всех разобранных выписок окружения: ``inn → профиль`` (для связей в профиле организации)."""
        return {inn: r["profile"] for inn, r in (await self.egrul_rows(env)).items() if r.get("profile")}

    # --- заявки итоговых протоколов и уклонившиеся (rm_bids, миграция 018; признаки сговора, 10.12.2026) ---
    _bids_create_tried = False
    _bids_off = False

    async def _create_bids_table(self) -> bool:
        """Создаёт ``rm_bids`` текстом миграции 018 (``IF NOT EXISTS``); одна попытка на процесс."""
        from pathlib import Path

        AIRepo._bids_create_tried = True
        sql_path = Path(__file__).resolve().parent.parent / "migrations" / "018_rm_bids.sql"
        try:
            await self.pool.execute(sql_path.read_text(encoding="utf-8"))
            logger.info("Таблица rm_bids создана (миграция 018)")
            return True
        except Exception as e:  # noqa: BLE001
            try:
                if await self.pool.fetchval("SELECT to_regclass('rm_bids') IS NOT NULL"):
                    return True
            except Exception:  # noqa: BLE001
                pass
            logger.warning(f"Таблица rm_bids не создана: {type(e).__name__}: {e}")
            return False

    async def replace_bids(self, env: str, xml_id: int, rows: Sequence[Dict[str, Any]]) -> int:
        """Заменяет строки ``rm_bids`` одного XML (повторный разбор того же XML не дублирует строки).

        Сбой не выбрасывается: заявки — дополнительные данные. Нет таблицы — создаётся (как ``rm_snapshots``).

        Returns:
            int: Записано строк.
        """
        if AIRepo._bids_off:
            return 0
        from datetime import date as _date

        def day(v: Any) -> Any:
            try:
                return _date.fromisoformat(str(v)[:10]) if v else None
            except ValueError:
                return None

        args = [(env, int(xml_id), r.get("card_id"), r.get("xml_tag") or "", day(r.get("protocol_at")),
                 r.get("kind") or "bid", r.get("auction"), r.get("app_number"), r.get("price"), r.get("last_offer"),
                 r.get("admitted"), r.get("rating"), r.get("reject"), r.get("participant_inn")) for r in rows]
        try:
            async with self.pool.acquire() as conn:
                async with conn.transaction():
                    await conn.execute("DELETE FROM rm_bids WHERE env = $1 AND xml_id = $2", env, int(xml_id))
                    if args:
                        await conn.executemany(
                            "INSERT INTO rm_bids (env, xml_id, card_id, xml_tag, protocol_at, kind, auction, "
                            "app_number, price, last_offer, admitted, rating, reject, participant_inn) VALUES "
                            "($1, $2, $3, $4, $5, $6, $7, $8, $9::numeric, $10::numeric, $11, $12, $13, $14)", args)
            return len(args)
        except Exception as e:  # noqa: BLE001
            if _undefined_table(e) and not AIRepo._bids_create_tried and await self._create_bids_table():
                return await self.replace_bids(env, xml_id, rows)
            if _undefined_table(e):
                AIRepo._bids_off = True
            logger.warning(f"Заявки XML {xml_id} не записаны: {type(e).__name__}: {e}")
            return 0

    async def bids_for_cards(self, env: str, card_ids: Sequence[int]) -> Dict[int, List[Dict[str, Any]]]:
        """Строки ``rm_bids`` по закупкам: ``card_id → [строка]``; таблицы нет — пусто."""
        ids = sorted({int(i) for i in card_ids if i is not None})
        if not ids or AIRepo._bids_off:
            return {}
        try:
            rows = await self.pool.fetch(
                "SELECT xml_id, card_id, xml_tag, protocol_at, kind, auction, app_number, price, last_offer, "
                "admitted, rating, reject, participant_inn FROM rm_bids WHERE env = $1 AND card_id = ANY($2::bigint[]) "
                "ORDER BY card_id, protocol_at, xml_id, rating NULLS LAST, id", env, ids)
        except Exception as e:  # noqa: BLE001
            if _undefined_table(e):
                # таблицы ещё нет (догрузку не запускали): создаём один раз, чтобы чтение не падало при каждой
                # пересборке закупок и не засоряло журнал PostgreSQL ошибкой «relation rm_bids does not exist»
                if not AIRepo._bids_create_tried:
                    await self._create_bids_table()
            else:
                logger.warning(f"Заявки не прочитаны: {type(e).__name__}: {e}")
            return {}
        out: Dict[int, List[Dict[str, Any]]] = {}
        for r in rows:
            d = dict(r)
            d["protocol_at"] = d["protocol_at"].isoformat() if d.get("protocol_at") else None
            for k in ("price", "last_offer"):
                d[k] = float(d[k]) if d.get(k) is not None else None
            out.setdefault(int(d["card_id"]), []).append(d)
        return out

    async def snapshots_between(self, env: str, kind: str, since: str, until: str,
                                external_ids: Optional[Sequence[int]] = None) -> Dict[int, List[Dict[str, Any]]]:
        """Срезы объектов с датой состояния в ``[since, until]`` — только балл, зона и источник (08.12.2026).

        Для сводки за произвольный период: переходы в красную зону по дням, как у плитки дашборда и сводок месяца.

        Args:
            env: Окружение.
            kind: ``contract`` / ``organisation``.
            since: Дата ``ГГГГ-ММ-ДД`` — не раньше (включительно).
            until: Дата ``ГГГГ-ММ-ДД`` — не позже (включительно).
            external_ids: Только эти объекты (по умолчанию — все).

        Returns:
            Dict[int, List[Dict[str, Any]]]: ``id → [{as_of, source, zone, score}]`` по дате состояния, при равной
            дате — по порядку записи; таблицы нет — пусто.
        """
        from datetime import date as _date

        ids = sorted({int(i) for i in external_ids if i is not None}) if external_ids is not None else None
        if ids is not None and not ids:
            return {}
        try:
            rows = await self.pool.fetch(
                "SELECT external_id, as_of, source, zone, score FROM rm_snapshots "
                "WHERE env = $1 AND kind = $2 AND as_of BETWEEN $3::date AND $4::date "
                "AND ($5::bigint[] IS NULL OR external_id = ANY($5::bigint[])) "
                "ORDER BY external_id, as_of, recorded_at, id",
                env, kind, _date.fromisoformat(since), _date.fromisoformat(until), ids)
        except Exception as e:  # noqa: BLE001
            if not _undefined_table(e):
                raise
            return {}
        out: Dict[int, List[Dict[str, Any]]] = {}
        for r in rows:
            out.setdefault(int(r["external_id"]), []).append({
                "as_of": r["as_of"].isoformat(), "source": r["source"], "zone": r["zone"],
                "score": float(r["score"]) if r["score"] is not None else None})
        return out

    async def rm_snapshots(self, env: str, kind: str, external_id: int, since: Optional[str] = None,
                           until: Optional[str] = None) -> List[Dict[str, Any]]:
        """Срезы объекта по дате состояния (старые первыми); при нескольких срезах на одну дату — все по порядку записи.

        Args:
            env: Окружение.
            kind: ``contract`` / ``organisation``.
            external_id: id во внешней БД.
            since: Дата ``ГГГГ-ММ-ДД`` — не раньше (включительно).
            until: Дата ``ГГГГ-ММ-ДД`` — не позже (включительно).

        Returns:
            List[Dict[str, Any]]: Срезы с ``recorded_at``.
        """
        from datetime import date as _date

        rows = await self.pool.fetch(
            "SELECT data, recorded_at FROM rm_snapshots WHERE env = $1 AND kind = $2 AND external_id = $3 "
            "AND ($4::date IS NULL OR as_of >= $4::date) AND ($5::date IS NULL OR as_of <= $5::date) "
            "ORDER BY as_of, recorded_at, id",
            env, kind, int(external_id),
            _date.fromisoformat(since) if since else None, _date.fromisoformat(until) if until else None,
        )
        return [{**_load(r["data"]), "recorded_at": r["recorded_at"].isoformat(timespec="seconds")} for r in rows]

    async def mark_rm_pushed(self, env: str, kind: str, external_id: int) -> None:
        """Отмечает, что сохранённый результат дозаписан во внешнюю БД."""
        await self.pool.execute(
            "UPDATE ai_rm_results SET pushed = TRUE, push_error = NULL, pushed_at = NOW() "
            "WHERE env = $1 AND kind = $2 AND external_id = $3",
            env, kind, int(external_id),
        )

    async def list_rm_unfinished(self, env: str, kind: str, hours: int) -> List[Dict[str, Any]]:
        """Незавершённые результаты (``partial`` / ``failed`` / ``running``), обновлённые за последние ``hours`` часов —
        для дозапуска ежедневных прогонов.

        Args:
            env: Окружение.
            kind: Вид результата (``daily``).
            hours: Окно по времени последнего обновления.

        Returns:
            List[Dict[str, Any]]: ``external_id``, ``status``, ``ai_analysis``, ``analyzed_at``.
        """
        rows = await self.pool.fetch(
            "SELECT external_id, status, ai_analysis, analyzed_at FROM ai_rm_results "
            "WHERE env = $1 AND kind = $2 AND status IN ('partial', 'failed', 'running') "
            "AND analyzed_at >= NOW() - make_interval(hours => $3) ORDER BY external_id",
            env, kind, int(hours),
        )
        return [{"external_id": int(r["external_id"]), "status": r["status"], "ai_analysis": _load(r["ai_analysis"]),
                 "analyzed_at": r["analyzed_at"]} for r in rows]

    async def list_rm_page(self, env: str, kind: str, after_id: int, limit: int) -> List[Dict[str, Any]]:
        """Страница сохранённых результатов по возрастанию id — для пересчётов по всем закупкам
        (затухание рисков).

        Args:
            env: Окружение.
            kind: Вид результата (``contract``).
            after_id: Вернуть id больше этого.
            limit: Размер страницы.

        Returns:
            List[Dict[str, Any]]: ``external_id``, ``ai_analysis``, ``pushed``.
        """
        rows = await self.pool.fetch(
            "SELECT external_id, ai_analysis, pushed FROM ai_rm_results "
            "WHERE env = $1 AND kind = $2 AND external_id > $3 ORDER BY external_id LIMIT $4",
            env, kind, int(after_id), int(limit),
        )
        return [{"external_id": int(r["external_id"]), "ai_analysis": _load(r["ai_analysis"]), "pushed": r["pushed"]}
                for r in rows]

    async def get_rm_results(self, env: str, kind: str, external_ids: Sequence[int]) -> Dict[int, Dict[str, Any]]:
        """Сохранённые результаты анализа по id.

        Args:
            env: Окружение.
            kind: ``file`` / ``xml``.
            external_ids: id во внешней БД.

        Returns:
            Dict[int, Dict[str, Any]]: ``id → {ai_analysis, status, debug, pushed, analyzed_at}``.
        """
        ids = sorted({int(i) for i in external_ids if i is not None})
        if not ids:
            return {}
        rows = await self.pool.fetch(
            "SELECT external_id, ai_analysis, status, debug, pushed, analyzed_at FROM ai_rm_results "
            "WHERE env = $1 AND kind = $2 AND external_id = ANY($3::bigint[])",
            env, kind, ids,
        )
        return {int(r["external_id"]): {"ai_analysis": _load(r["ai_analysis"]), "status": r["status"], "debug": r["debug"],
                                        "pushed": r["pushed"], "analyzed_at": r["analyzed_at"]} for r in rows}

    async def find_chunks_all(
        self, embedding: Sequence[float], embedding_model: str, limit: int = 30
    ) -> List[asyncpg.Record]:
        """Ближайшие чанки и риск-мониторинга (``rm_tokens_800``), и экспертиз (``pages_v2``) — для поиска
        типовых формулировок по документам многих закупок. Два запроса — чтобы работали частичные индексы.

        Args:
            embedding: Вектор фрагмента.
            embedding_model: Модель эмбеддингов.
            limit: Сколько чанков каждой нарезки вернуть.

        Returns:
            List[asyncpg.Record]: ``document_id``, ``text``, ``similarity``.
        """
        out: List[asyncpg.Record] = []
        for chunker in ("rm_tokens_800", "pages_v2"):
            out += await self.pool.fetch(
                f"""
                SELECT document_id, text, 1 - (embedding <=> $1::vector) AS similarity
                FROM ai_document_chunks
                WHERE embedding_model = $2 AND chunker = '{chunker}'
                ORDER BY embedding <=> $1::vector
                LIMIT $3
                """,
                _vec(embedding), embedding_model, limit,
            )
        return out

    async def find_chunks_many(
        self, embeddings: Sequence[Sequence[float]], embedding_model: str, limit: int = 30
    ) -> List[List[asyncpg.Record]]:
        """:meth:`find_chunks_all` для нескольких векторов сразу: два запроса (по нарезке) на все векторы вместо
        двух на каждый. ``LATERAL`` с ``ORDER BY embedding <=> вектор LIMIT`` использует те же частичные
        HNSW-индексы для каждого вектора.

        Args:
            embeddings: Векторы фрагментов.
            embedding_model: Модель эмбеддингов.
            limit: Сколько чанков каждой нарезки вернуть на вектор.

        Returns:
            List[List[asyncpg.Record]]: Для каждого вектора (в том же порядке) — ``document_id``, ``text``,
            ``similarity``.
        """
        out: List[List[asyncpg.Record]] = [[] for _ in embeddings]
        if not embeddings:
            return out
        vecs = [_vec(e) for e in embeddings]
        for chunker in ("rm_tokens_800", "pages_v2"):
            rows = await self.pool.fetch(
                f"""
                SELECT q.i::int AS i, c.document_id, c.text, c.similarity
                FROM unnest($1::text[]) WITH ORDINALITY AS q(t, i)
                CROSS JOIN LATERAL (
                    SELECT document_id, text, 1 - (embedding <=> q.t::vector) AS similarity
                    FROM ai_document_chunks
                    WHERE embedding_model = $2 AND chunker = '{chunker}'
                    ORDER BY embedding <=> q.t::vector
                    LIMIT $3
                ) c
                """,
                vecs, embedding_model, limit,
            )
            for r in rows:
                out[int(r["i"]) - 1].append(r)
        return out

    async def document_sources(self, env: str, document_ids: Sequence[int]) -> List[asyncpg.Record]:
        """Закупки, в которых встречается документ: карточки риск-мониторинга и экспертизы.

        Для экспертизы заказчик берётся из сопоставления с карточкой РМ (``procurement_identity.rm_card_id`` —
        дальше заказчик карточки во внешней БД), а если сопоставления нет — из паспорта экспертизы
        (``pe_procurements.passport.organization`` — организация, подавшая документы на экспертизу).

        Args:
            env: Окружение.
            document_ids: ``ai_documents.id``.

        Returns:
            List[asyncpg.Record]: ``document_id``, ``kind`` (``rm`` / ``pe``), ``source_id`` (``rm_card_id`` или
            ``expertise_id``), ``rm_card_id`` (для экспертизы — сопоставленная карточка), ``org_name``.
        """
        if not document_ids:
            return []
        return await self.pool.fetch(
            """
            SELECT document_id, 'rm' AS kind, rm_card_id AS source_id, rm_card_id, NULL::text AS org_name
            FROM ai_file_links WHERE env = $1 AND document_id = ANY($2::bigint[]) AND rm_card_id IS NOT NULL
            UNION
            SELECT d.ai_document_id, 'pe', d.expertise_id, pi.rm_card_id, p.passport->>'organization'
            FROM pe_documents d
            LEFT JOIN procurement_identity pi ON pi.env = d.env AND pi.expertise_id = d.expertise_id
            LEFT JOIN pe_procurements p ON p.env = d.env AND p.expertise_id = d.expertise_id
            WHERE d.env = $1 AND d.ai_document_id = ANY($2::bigint[])
            """,
            env, [int(d) for d in document_ids],
        )

    async def find_similar_documents(
        self,
        document_id: int,
        embedding_model: str,
        env: str,
        min_similarity: float = 0.85,
        limit: int = 10,
        per_chunk: int = 5,
    ) -> List[Dict[str, Any]]:
        """
        Похожие документы: для каждого чанка исходного документа берём ближайшие чанки
        чужих документов, затем агрегируем по документам.
        coverage = доля чанков исходного документа, у которых нашёлся близкий аналог.
        """
        rows = await self.pool.fetch(
            """
            WITH src AS (
                SELECT chunk_no, embedding FROM ai_document_chunks
                WHERE document_id = $1 AND embedding_model = $2 AND chunker = 'rm_tokens_800'
            ),
            nn AS (
                SELECT s.chunk_no AS src_chunk, n.document_id,
                       1 - (n.embedding <=> s.embedding) AS sim
                FROM src s
                CROSS JOIN LATERAL (
                    SELECT c.document_id, c.embedding
                    FROM ai_document_chunks c
                    WHERE c.embedding_model = $2 AND c.document_id <> $1 AND c.chunker = 'rm_tokens_800'
                    ORDER BY c.embedding <=> s.embedding
                    LIMIT $6
                ) n
            ),
            best AS (
                SELECT document_id, src_chunk, MAX(sim) AS sim
                FROM nn WHERE sim >= $3
                GROUP BY document_id, src_chunk
            )
            SELECT b.document_id,
                   COUNT(*)::int AS matched_chunks,
                   (SELECT COUNT(*) FROM src)::int AS total_chunks,
                   AVG(b.sim)::float AS avg_similarity,
                   MAX(b.sim)::float AS max_similarity,
                   (SELECT COALESCE(array_agg(l.external_file_id), '{}')
                      FROM ai_file_links l
                     WHERE l.document_id = b.document_id AND l.env = $5) AS external_file_ids
            FROM best b
            GROUP BY b.document_id
            ORDER BY COUNT(*) DESC, AVG(b.sim) DESC
            LIMIT $4
            """,
            document_id, embedding_model, min_similarity, limit, env, per_chunk,
        )
        result = []
        for r in rows:
            total = r["total_chunks"] or 1
            result.append({
                "document_id": r["document_id"],
                "external_file_ids": list(r["external_file_ids"] or []),
                "coverage": round(r["matched_chunks"] / total, 3),
                "avg_similarity": round(r["avg_similarity"], 3),
                "max_similarity": round(r["max_similarity"], 3),
            })
        return result

    async def find_text_duplicates(self, document_id: int) -> List[int]:
        """Документы с идентичным извлечённым текстом (тот же текст в pdf и docx)."""
        rows = await self.pool.fetch(
            """
            SELECT d2.id FROM ai_documents d1
            JOIN ai_documents d2 ON d2.text_sha256 = d1.text_sha256 AND d2.id <> d1.id
            WHERE d1.id = $1 AND d1.text_sha256 IS NOT NULL
            """,
            document_id,
        )
        return [r["id"] for r in rows]

    # ---------- результаты анализа ----------

    async def get_analysis(
        self, document_id: int, analysis_type: str, prompt_version: str, model: str
    ) -> Optional[Dict[str, Any]]:
        """Сохранённый результат анализа документа (кэш по типу анализа, версии промпта и модели).

        Args:
            document_id: ``ai_documents.id``.
            analysis_type: Тип анализа (``doc_type``, ``data_extraction``, ``risk_analysis`` …).
            prompt_version: Хэш промпта и схемы.
            model: Модель LLM.

        Returns:
            Optional[Dict[str, Any]]: ``{"result", "compact", "confidence"}`` или ``None``.
        """
        row = await self.pool.fetchrow(
            """
            SELECT result, compact, confidence FROM ai_document_analysis
            WHERE document_id=$1 AND analysis_type=$2 AND prompt_version=$3 AND model=$4
            """,
            document_id, analysis_type, prompt_version, model,
        )
        if not row:
            return None
        return {
            "result": _load(row["result"]),
            "compact": _load(row["compact"]),
            "confidence": row["confidence"],
        }

    async def save_analysis(
        self,
        document_id: int,
        analysis_type: str,
        prompt_version: str,
        model: str,
        result: Dict[str, Any],
        compact: Dict[str, Any],
        confidence: Optional[float],
    ) -> None:
        """Сохраняет результат анализа (повторное сохранение перезаписывает).

        Args:
            document_id: ``ai_documents.id``.
            analysis_type: Тип анализа.
            prompt_version: Хэш промпта и схемы.
            model: Модель LLM.
            result: Полный результат (с evidence).
            compact: Компактный результат для внешней БД.
            confidence: Уверенность (если есть).
        """
        await self.pool.execute(
            """
            INSERT INTO ai_document_analysis
                (document_id, analysis_type, prompt_version, model, result, compact, confidence)
            VALUES ($1, $2, $3, $4, $5::jsonb, $6::jsonb, $7)
            ON CONFLICT (document_id, analysis_type, prompt_version, model) DO UPDATE SET
                result = EXCLUDED.result,
                compact = EXCLUDED.compact,
                confidence = EXCLUDED.confidence,
                created_at = NOW()
            """,
            document_id, analysis_type, prompt_version, model,
            json.dumps(strip_nul(result), ensure_ascii=False, default=str),
            json.dumps(strip_nul(compact), ensure_ascii=False, default=str),
            confidence,
        )
