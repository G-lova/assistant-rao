import asyncio
import base64
import datetime
import io
import os
import re
import json
import zipfile

from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, Body, Header, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from typing import Any, Dict, Optional
from celery.result import AsyncResult

from configs.config import Config
from configs.data_fetcher import DataFetcher
from configs.eis_parsing import EISParser
from configs.http_client_manager import HTTPClientManager
from configs.llm_client import get_llm
from configs.logger import setup_logging, get_logger
from configs.schemas import EISParseRequest, EvaluateRequest, SummaryOpinionRequest, ExpertsScoringRequest, ExpertsRatingRequest, ExpertPublicationsSyncRequest, FileEntity, PrimaryReviewRequest, RAOConclusionRequest, ViolationsReportRequest
from configs.utils import APIKeyMiddleware, first_text_chunk
from configs.working_with_db import get_async_summary_report_from_db, get_contract_info_from_db
from evaluate_documents.send_subject_service import SendSubjectService
from risk_monitoring.file_processor import FileProcessor
from src.law_detector import LawDetector
from src.rao_conclusion import rao_conclusion
from src.rating import rating
from src.scoring import scoring
from src.subject_detector import SubjectDetector
from src.violations_reporter import ViolationsReporter
from tasks import evaluate_documents_task, expert_publications_task, generate_summary_opinion_task
from risk_monitoring.router import router as risk_monitoring_router
from configs.admin_router import router as admin_router

# Глобальный экземпляр (настраивается под вашу нагрузку)
http_manager = HTTPClientManager(timeout=120.0, limit=50)

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Общие ресурсы процесса API: HTTP-клиент и пул Postgres сервиса (вместо пула на каждый запрос)."""
    from configs.working_with_db import close_app_pool, open_app_pool

    await http_manager.startup()
    app.state.http_manager = http_manager  # Делаем доступным через app.state
    try:
        await open_app_pool()
    except Exception as e:  # noqa: BLE001 — БД недоступна при старте: запросы получат временное соединение
        logger.warning(f"Пул Postgres не создан при старте: {type(e).__name__}: {e}")
    # проверка всех моделей сервиса — в фоне, запуск не ждёт (28.12.2026); итог — в журнале и GET /health/models
    import asyncio

    from configs.model_check import check_models

    app.state.models_check = asyncio.create_task(check_models())
    try:
        yield
    finally:
        await close_app_pool()
        await http_manager.shutdown()

app = FastAPI(lifespan=lifespan)

# Функция зависимости для FastAPI-эндпоинтов
def get_http_manager() -> HTTPClientManager:
    return app.state.http_manager


app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(APIKeyMiddleware)

# Риск-мониторинг: новые эндпоинты /risk-monitoring/* (существующие эндпоинты не меняются)
app.include_router(risk_monitoring_router)
# Служебные: миграции базы сервиса через API (на проде скрипты в контейнере запускает только девопс), 30.11.2026
app.include_router(admin_router)

setup_logging()
logger = get_logger(__name__)

# Переключатели заданы в configs/settings.py: значения, оставшиеся в .env, игнорируются — предупреждаем при старте
# (main импортируется и API, и воркерами Celery)
from configs import settings as _settings
_settings.warn_env_leftovers(logger)



@app.post("/evaluate-documents")
async def evaluate_documents_batch(
    request: EvaluateRequest,
    x_api_database: str = Header(default="dev", alias="X-API-Database")
):
    try:
        expertise_id = request.expertise_id        
        if not expertise_id:
            raise HTTPException(status_code=400, detail="Поле 'expertise_id' обязательно")
        
        logger.info(f"Принят запрос на анализ документов для экспертизы: {expertise_id}, DB: {x_api_database}")
        # force передаётся только когда задан: сообщение без него понимают и воркеры прежней версии
        task = evaluate_documents_task.delay(expertise_id, x_api_database, **({"force": True} if request.force else {}))

        return {
            "task_id": task.id,
            "status": "processing",
            "message": "Задача запущена"
        }
        
    except Exception as e:
        logger.error(f"Ошибка при анализе документов: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Ошибка при анализе документов: {str(e)}")


@app.post("/generate-summary-opinion")
async def generate_summary_opinion(
    request: SummaryOpinionRequest,
    x_api_database: str = Header(default="dev", alias="X-API-Database")
):
    """Запускает генерацию сводного экспертного заключения («РАО Эксперт») из хранилища знаний.

    С ``with_rao_comments=true`` собирается сводное ЭЗ вместе с черновиком ``rao_comment`` (комментарии РАО к заключениям
    первичных экспертов); без него ``rao_comment`` в ответе нет — заключение служит подсказкой первичному эксперту.
    Статус и результат — через существующий ``GET /task/{task_id}``. Если по экспертизе нет данных
    (``/evaluate-documents`` не выполнялся), тексты очищены политикой хранения или форма не
    поддерживается — сразу возвращается 409/422 с пояснением, задача не создаётся.
    """
    from configs.working_with_db import get_async_db_connection
    from knowledge_store import summary
    from knowledge_store.safe import is_enabled
    from knowledge_store.scope import Scope

    if not is_enabled():
        raise HTTPException(status_code=503, detail="Хранилище знаний выключено (KNOWLEDGE_STORE_ENABLED=false)")
    try:
        scope = Scope.of(x_api_database, request.expertise_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    try:
        async with get_async_db_connection() as conn:
            await summary.precheck(conn, scope)
    except summary.SummaryError as e:
        raise HTTPException(status_code=e.http_status, detail=e.message)
    except Exception as e:
        logger.error(f"Ошибка проверки данных для сводного ЭЗ: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Не удалось проверить данные экспертизы")

    task = generate_summary_opinion_task.delay(
        request.expertise_id, x_api_database, request.send_draft, request.rebuild_facts, request.with_rao_comments)
    return {"task_id": task.id, "status": "processing", "message": "Задача запущена"}


@app.get("/expertise/{expertise_id}/rm-findings")
async def get_rm_findings(
    expertise_id: int,
    x_api_database: str = Header(default="dev", alias="X-API-Database")
):
    """Находки риск-мониторинга по документам закупки экспертизы — подсказки эксперту.

    Документы экспертизы и остальные документы той же закупки в риск-мониторинге (если экспертиза
    сопоставлена с карточкой РМ): уровень риска, сводка и риски с цитатой и страницей. Значения
    заключения находки не меняют. Требуется ``KNOWLEDGE_STORE_ENABLED``.
    """
    from knowledge_store import db, rm_link
    from knowledge_store.safe import is_enabled
    from knowledge_store.scope import Scope

    if not is_enabled():
        raise HTTPException(status_code=503, detail="Хранилище знаний выключено (KNOWLEDGE_STORE_ENABLED=false)")
    try:
        scope = Scope.of(x_api_database, expertise_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    try:
        async with db.connection() as conn:
            return await rm_link.findings(conn, scope)
    except Exception as e:
        logger.error(f"Ошибка получения находок РМ для экспертизы {scope}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Не удалось получить находки риск-мониторинга")


@app.get("/task/{task_id}")
async def get_task_status(task_id: str):
    task = AsyncResult(task_id)
    if task.state == 'PENDING':
        logger.info(f"Обработка документов в процессе: task={task_id}, status: pending")
        return {"status": "pending"}
    elif task.state == 'FAILURE':
        logger.info(f"Ошибка обработки документов: status: failed, error: {str(task.info)}")
        return {"status": "failed", "error": str(task.info)}
    elif task.state == 'SUCCESS':
        # Результат целиком не логируем: внешняя система опрашивает задачу повторно, а результат экспертизы —
        # сотни КБ (строка лога 13.10.2026 — 340 КБ на каждый опрос). Ответ эндпоинта не меняется.
        res = task.result
        brief = (f"overall_status={res.get('overall_status')}, documents={len(res.get('documents') or [])}"
                 if isinstance(res, dict) else f"{type(res).__name__}")
        logger.info(f"Обработка документов завершена: task={task_id}, status: completed, {brief}")
        return {"status": "completed", "result": task.result}
    else:
        logger.info(f"Обработка документов: status: {task.state}")
        return {"status": task.state}


def _check_env_header(x_api_database: Optional[str]) -> None:
    """Проверяет необязательный заголовок ``X-API-Database``: если он передан, имя окружения должно быть допустимым.

    Args:
        x_api_database: Значение заголовка или ``None``.

    Raises:
        HTTPException: 400 — недопустимое имя окружения.
    """
    if x_api_database is None:
        return
    from knowledge_store.scope import normalize_env
    try:
        normalize_env(x_api_database)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/get-contract-info")
async def api_get_contract_info(
    # Dict[str, Any], а не Dict[str, str]: портал присылает procurement_id числом — pydantic v1 приводил его к строке,
    # v2 отвечает 422 (прод, 15.11.2026, после перехода на FastAPI 0.115)
    request_body: Dict[str, Any] = Body(...),
    x_api_database: Optional[str] = Header(default=None, alias="X-API-Database")
):
    """
    Обработчик API-запроса для получения ключевых реквизитов контракта по идентификатору закупки.

    Номер, сумма и дата берутся из контракта или проекта контракта экспертизы, сохранённых в хранилище знаний
    при `/evaluate-documents`: текст разбирается без запросов к модели, недостающее — из сохранённого результата
    извлечения (`knowledge_store/contract_info.py`). Заключённый контракт приоритетнее проекта.
    Используется внешними сервисами для быстрого доступа к основным параметрам контракта.

    Args:
        request_body (Dict[str, Any]): Тело запроса в формате JSON с обязательным полем `procurement_id`
            (строка или число). Пример: {"procurement_id": "12345"} или {"procurement_id": 12345}.

    Raises:
        HTTPException: Если поле `procurement_id` отсутствует в запросе — возвращает ошибку 400.

    Returns:
        dict: Словарь с реквизитами контракта:
            - contract_number (str): Номер контракта или "0", если не найден.
            - amount (str): Сумма контракта в виде строки или "0", если не найдена.
            - date (str): Дата контракта ГГГГ-ММ-ДД или "0", если не найдена.
            При возникновении внутренней ошибки возвращается тот же словарь со значениями "0".
    """
    _check_env_header(x_api_database)
    procurement_id = request_body.get("procurement_id")
    if procurement_id is not None and not isinstance(procurement_id, str):
        procurement_id = str(procurement_id)    # число → строка, как в pydantic v1
    logger.info(f"Получение данных контракта для экспертизы {procurement_id}")

    if not procurement_id:
        raise HTTPException(status_code=400, detail="Поле 'procurement_id' обязательно в теле запроса")

    try:
        info = await get_contract_info_from_db(procurement_id, x_api_database)
        logger.info(f"Реквизиты контракта экспертизы {procurement_id}: {info}")
        # формат ответа прежний: только три поля (источники — в журнале)
        return {k: info.get(k, "0") for k in ("contract_number", "amount", "date")}
    except Exception as e:
        logger.error(f"Неожиданная ошибка при обработке /get-contract-info: {e}", exc_info=True)
        return {"contract_number": "0", "amount": "0", "date": "0"}


@app.post("/get-experts-for-expertise")
async def get_experts_for_expertise(
    request: ExpertsScoringRequest,
    x_api_database: str = Header(default="dev", alias="X-API-Database")
):
    """
    Подбирает список идентификаторов экспертов для заданной экспертизы.

    Принимает идентификатор экспертизы, запускает ML-пайплайн скоринга
    и возвращает отсортированный список ID экспертов, наиболее подходящих
    для проведения экспертизы. При временных сбоях автоматически повторяет
    запрос согласно настройкам EXPERTS_RETRY_CONFIG.

    Args:
        request_body: Тело запроса с обязательным полем:
            - expertise_id (int): Идентификатор экспертизы
        x_api_database: Заголовок с указанием среды базы данных ('dev', 'prod', 'stage')

    Returns:
        List[int]: Список идентификаторов экспертов, отобранных моделью скоринга

    Raises:
        HTTPException: 400 - если отсутствует expertise_id
        HTTPException: 500 - при ошибке выполнения скоринга
    """
    try:
        expertise_id = request.expertise_id
        details = request.details

        if not expertise_id:
            raise HTTPException(status_code=400, detail="Поле 'expertise_id' обязательно")

        # Запускаем скоринг пайплайн
        results = await scoring(expertise_id, details, x_api_database, http_manager)

        return results
        
    except Exception as e:
        logger.error(f"Ошибка при подборе экспертов: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Ошибка при подборе экспертов: {str(e)}")


@app.post("/expert-publications/sync")
async def expert_publications_sync(
    request: ExpertPublicationsSyncRequest,
    x_api_database: str = Header(default="dev", alias="X-API-Database")
):
    """
    Ставит в очередь синхронизацию публикаций и монографий экспертов с внешней БД.

    Портал вызывает эндпоинт после сохранения анкеты эксперта (``expert_ids`` — чьи анкеты изменились): новые файлы
    и ссылки разбираются, удалённые перестают учитываться в подборе, при смене ФИО заново проверяется авторство.
    Без ``expert_ids`` — полная синхронизация окружения (то же делает расписание раз в
    сутки, ``settings.EXPERT_PUB_SYNC_HOUR``:``EXPERT_PUB_SYNC_MINUTE``).

    Args:
        request: ``expert_ids`` (необязательно), ``process`` — сразу разобрать очередь.
        x_api_database: Окружение внешней БД.

    Returns:
        dict: ``task_id`` (результат — ``GET /task/{task_id}``) и ``status``.

    Raises:
        HTTPException: 400 — недопустимое окружение; 500 — задачу не удалось поставить.
    """
    _check_env_header(x_api_database)
    try:
        task = expert_publications_task.delay(x_api_database, request.expert_ids or None, True, request.process)
        return {"task_id": task.id, "status": "processing", "message": "Синхронизация публикаций запущена"}
    except Exception as e:
        logger.error(f"Ошибка запуска синхронизации публикаций: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Ошибка запуска синхронизации публикаций: {e}")


@app.post("/get-experts-rating")
async def get_experts_rating(
    request: Optional[ExpertsRatingRequest] = None,
    x_api_database: str = Header(default="dev", alias="X-API-Database")
):
    """
    Получает рейтинг экспертов за период.

    По умолчанию (``by_period = false``) период — с ``settings.EXPERT_RATING_DEFAULT_START`` (01.01.2025) по
    завтрашнюю дату (текущий день целиком), даты в запросе не учитываются. С ``by_period = true`` — за период из
    запроса (``start_date``, ``end_date`` обязательны; начало позже конца — даты меняются местами). Вызывает бизнес-логику для получения рейтинга экспертов и возвращает результат.

    Args:
        request (ExpertsRatingRequest | None): Тело запроса в формате JSON (можно не передавать) с полями:
            - by_period (bool, по умолчанию false): Рассчитать за период из запроса
            - start_date (str): Дата начала периода в формате "YYYY-MM-DD" (при by_period)
            - end_date (str): Дата конца периода в формате "YYYY-MM-DD" (при by_period)
        x_api_database (str): Заголовок с указанием среды базы данных ('dev', 'prod', 'stage')

    Raises:
        HTTPException: 400 - by_period без дат или неверный формат даты
        HTTPException: 500 - при ошибке получения рейтинга экспертов

    Returns:
        dict: Словарь, где ключ — идентификатор эксперта, значение — рейтинг.
    """
    from src.rating import resolve_rating_period

    request = request or ExpertsRatingRequest()   # без тела — рейтинг с 01.01.2025 по завтрашнюю дату
    try:
        start_date, end_date = resolve_rating_period(request.by_period, request.start_date, request.end_date)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    try:
        ratings = await rating(start_date, end_date, x_api_database, http_manager)

        logger.info(
            f"Успешно Получено {len(ratings)} рейтингов экспертов (DB: {x_api_database}, период: {start_date}–{end_date}, "
            f"by_period={request.by_period})"
        )

        return ratings

    except Exception as e:
        logger.error(f"Ошибка при получении рейтингов экспертов: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Ошибка при получении рейтингов экспертов: {str(e)}")


@app.get("/health/models")
async def health_models():
    """Доступность всех моделей, которые использует сервис (минимальный запрос к каждой, 28.12.2026).

    Returns:
        dict: ``ok`` (все доступны) и ``models`` — по каждой ``role``, ``model``, ``host``, ``ok``, ``status``, ``ms``,
        ``error``. Ключи не возвращаются.
    """
    from configs.model_check import check_models

    results = await check_models()
    return {"ok": all(r["ok"] for r in results) and bool(results), "models": results}


@app.get("/health")
async def health_check():
    """
    Эндпоинт проверки работоспособности сервиса (health check).

    Возвращает простой JSON-ответ, подтверждающий, что сервис запущен и принимает запросы.
    Используется системами мониторинга и оркестрации (например, Kubernetes) для определения состояния приложения.

    Returns:
        dict: Словарь с информацией о статусе и названии сервиса:
            - status (str): Текущее состояние ("healthy").
            - service (str): Название микросервиса ("procurement-document-analyzer").
    """
    return {"status": "healthy", "service": "procurement-document-analyzer"}

@app.post("/rao_conclusion")
async def get_rao_conclusion(
    request: RAOConclusionRequest,
    x_api_database: str = Header(default="dev", alias="X-API-Database")
    ):
    '''
    Эндпоинт для получения сводного отчета эксперта РАО по результатам экспертизы.
    Принимает идентификатор экспертизы и флаг отправки отчета во внешний сервис.
    Инициализирует пайплайн генерации заключения и возвращает результат.
    Args:
        request (RAOConclusionRequest): Тело запроса, содержащее:
            - expertise_id (int): Идентификатор экспертизы для анализа.
            - send_to_external (bool): Флаг, указывающий, нужно ли отправлять отчет во внешний сервис.
        x_api_database (str): Заголовок с указанием среды базы данных ('dev', 'prod', 'stage').
    Returns:
        Dict[str, Any]: Словарь с результатами анализа, содержащий:
            - status (str): Статус выполнения ('success' или 'error').
            - results (List[DocumentContentResponse]): Список детальных результатов анализа каждого документа.
            - errors (List[str]): Список сообщений об ошибках, произошедших при обработке отдельных файлов (если есть).
    Raises:
        HTTPException:
            - 400: Если поле 'expertise_id' в запросе отсутствует.
            - 500: Если произошла внутренняя ошибка при генерации отчета.
    '''
    try:
        expertise_id = request.expertise_id
        send_to_external = request.send_to_external
        
        if not expertise_id:
            raise HTTPException(status_code=400, detail="Поле 'expertise_id' обязательно")
        
        # Запускаем пайплайн
        results = await rao_conclusion(expertise_id, x_api_database, http_manager, send_to_external)

        return results
        
    except Exception as e:
        logger.error(f"Ошибка при создании сводного отчета эксперта РАО: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Ошибка при создании сводного отчета эксперта РАО: {str(e)}")

@app.post("/evaluate-primary-opinions")
async def evaluate_primary_opinions(
    request: PrimaryReviewRequest,
    x_api_database: str = Header(default="dev", alias="X-API-Database")
):
    """Оценивает заключения первичных экспертов по готовому сводному заключению.

    Заключения читаются из внешней БД (как в ``/rao_conclusion``). Для каждого первичного эксперта возвращаются
    расхождения с итоговым заключением, дефекты, предлагаемая оценка ``suggested_range`` и черновик комментария.
    Ничего не записывается в основную БД: ``range`` и ``comment`` ставит сводный эксперт.

    Raises:
        HTTPException: 404 — нет заключений первичных экспертов; 409 — сводное заключение ещё не заполнено;
            404 также — версия ``summary_opinion_id`` не найдена; 500 — внутренняя ошибка.
    """
    from conclusion import primary_review_delivery as delivery
    from conclusion.primary_review_pipeline import PrimaryReviewError, PrimaryReviewPipeline

    try:
        pipeline = PrimaryReviewPipeline(http_manager, request.expertise_id, x_api_database, request.summary_opinion_id)
        if request.send_to_external:
            # расчёт и доставка в фоне: портал получает 202 сразу и результат отдельным POST
            return JSONResponse(status_code=202, content=delivery.start(
                lambda: pipeline.run(with_llm=request.with_llm), http_manager.get_session(), request.expertise_id,
                request.request_id, x_api_database))
        return await pipeline.run(with_llm=request.with_llm)
    except delivery.DeliveryError as e:
        raise HTTPException(status_code=e.http_status, detail=e.message)
    except PrimaryReviewError as e:
        raise HTTPException(status_code=e.http_status, detail=e.message)
    except Exception as e:
        logger.error(f"Ошибка оценки первичных экспертов: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Ошибка оценки первичных экспертов: {str(e)}")


@app.get("/evaluate-primary-opinions/{request_id}")
async def primary_opinions_delivery_status(request_id: str):
    """Статус доставки результата оценки в портал по ``request_id``: ``calculating``/``delivering``/``delivered``/``failed``.

    Показывает число попыток, последний HTTP-код приёмника и причину ошибки; тело результата и ключи не отдаёт.
    Статус хранится в памяти процесса (последние 200 запусков).
    """
    from conclusion import primary_review_delivery as delivery

    state = delivery.get_delivery(request_id.lower())
    if state is None:
        raise HTTPException(status_code=404, detail="Запуск с таким request_id не найден")
    return state


@app.post("/get-violations-report")
async def get_violations_report(request: ViolationsReportRequest):
    '''
    Эндпоинт для формирования аналитического отчета о нарушениях на основе переданных данных.
    
    Принимает на вход метрику, фильтры, сырые данные и список доступных типов графиков.
    Инициализирует LLM-клиент и передает управление в пайплайн генерации отчета.
    
    Args:
        request (ViolationsReportRequest): Тело запроса, содержащее:
            - metric (str): Название анализируемой метрики.
            - filters (Dict[str, Any]): Словарь с примененными фильтрами.
            - data (Any): Сырые данные для анализа (словарь, список или JSON-строка).
            - charts (List[str]): Список доступных типов графиков для выбора LLM.
            
    Returns:
        Dict[str, Any]: Словарь с результатами анализа, содержащий:
            - status (str): Статус выполнения ('success' или 'error').
            - raw_text (str): Сгенерированный аналитический текст.
            - chart_type (str): Рекомендуемый тип графика.
            - chart_title (str): Заголовок для рекомендуемого графика.
            
    Raises:
        HTTPException: 
            - 400: Если поле 'data' в запросе пустое или отсутствует.
            - 500: Если произошла внутренняя ошибка при генерации отчета.
    '''
    try:
        metric = request.metric
        filters = request.filters
        data = request.data
        charts = request.charts
        
        if not data:
            raise HTTPException(status_code=400, detail="Поле 'data' обязательно")
        
        llm_client, llm_model = get_llm()
        
        # Запускаем пайплайн
        reporter = ViolationsReporter(llm_client, llm_model)
        report = await reporter.analize_data_from_content(metric, filters, data, charts)

        return report
        
    except Exception as e:
        logger.error(f"Ошибка при создании аналитического отчета: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Ошибка при создании аналитического отчета: {str(e)}")


@app.post("/parse-eis")
async def parse_eis(request: EISParseRequest):
    request_method = request.request_method
    subsystem_type = request.subsystem_type
    reg_number = request.reg_number
    org_region = request.org_region
    fz = request.fz
    document_type = request.document_type
    nsi_code = request.nsi_code
    nsi_kind = request.nsi_kind
    exact_date = request.exact_date
    procurement_id = request.procurement_id

    if not request_method:
        raise HTTPException(status_code=400, detail="Поле 'request_method' обязательно")    
    if request_method == "getDocsByReestrNumberRequest":
        if not reg_number:
            raise HTTPException(status_code=400, detail="Поле 'reg_number' обязательно")    
    elif request_method == "getDocsByOrgRegionRequest":
        if not org_region:
            raise HTTPException(status_code=400, detail="Поле 'org_region' обязательно")
        if not exact_date:
            raise HTTPException(status_code=400, detail="Поле 'exact_date' обязательно")
    elif request_method == "getNsiRequest":
        pass
    else:
        raise HTTPException(status_code=400, detail="Неверный метод запроса 'request_method'")
    
    cloud_parser = EISParser(http_manager)
    result = await cloud_parser._parse_eis_soap_ip(request_method, subsystem_type, reg_number, org_region, fz, document_type, nsi_code, nsi_kind, exact_date, procurement_id)

    
    # === Обработка ошибок от парсера ===
    if result.get("status") == "error":
        # Создаём ZIP с файлом ошибки для единообразия формата
        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, 'w', zipfile.ZIP_DEFLATED) as zip_file:
            error_metadata = {
                "error": result.get("error"),
                "request_method": request_method,
                "timestamp": datetime.datetime.utcnow().isoformat(),
                "eis_response": result.get("eis_response")  # Если есть
            }
            zip_file.writestr("ERROR.json", json.dumps(error_metadata, ensure_ascii=False, indent=2))
        
        zip_buffer.seek(0)
        return StreamingResponse(
            zip_buffer,
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="eis_error_{request_method}.zip"',
                "X-Response-Status": "error"  # Заголовок для быстрой проверки
            },
            status_code=status.HTTP_200_OK  # 200, т.к. это валидный ответ с ошибкой внутри
        )
    
    # === Успешный ответ: создаём ZIP с файлами + metadata ===
    existing_names = set()

    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, 'w', zipfile.ZIP_DEFLATED) as zip_file:
        
        # 1. Добавляем файлы из результата
        for file_info in result.get("files", []):
            content = None
            
            # Получаем контент: из base64 или с диска
            if "content_base64" in file_info and file_info["content_base64"]:
                content = base64.b64decode(file_info["content_base64"])
            elif "file_path" in file_info and file_info["file_path"]:
                if os.path.exists(file_info["file_path"]):
                    with open(file_info["file_path"], 'rb') as f:
                        content = f.read()
                    # 🧹 Опционально: удаляем временный файл
            
            if content is not None:
                if file_info["status"] == "success":
                    unique_name = cloud_parser._make_unique_filename(file_info["filename"], existing_names)
                    zip_file.writestr(unique_name, content)
                    logger.info(f"Добавлен файл в архив: {unique_name}")
                    # Не забудьте удалить временный файл:
                    os.unlink(file_info["file_path"])
        
        # 2. Добавляем metadata.json с response_content и информацией о запросе
        metadata = {
            "status": "success",
            "request": {
                "method": request_method,
                "reg_number": reg_number,
                "org_region": org_region,
                "document_type": document_type,
                "procurement_id": procurement_id
            },
            "result": {
                "file_count": result.get("file_count", 0),
                "archive_count": result.get("archive_count", 1),
                "source": result.get("source")
            },
            "eis_response": result.get("eis_response"),  # Полное parsed SOAP response
            "timestamp": datetime.datetime.utcnow().isoformat()
        }
        zip_file.writestr("metadata.json", json.dumps(metadata, ensure_ascii=False, indent=2))
    
    zip_buffer.seek(0)
    
    # === Возвращаем StreamingResponse ===
    filename_safe = re.sub(r'[<>:"/\\|?*]', '_', reg_number or request_method)
    
    return StreamingResponse(
        zip_buffer,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="eis_files_{filename_safe}.zip"',
            "X-Response-Status": "success",
            "X-File-Count": str(result.get("file_count", 0))
        }
    )


@app.post("/get-law")
async def get_law(
    request_body: Dict[str, int] = Body(...),
    x_api_database: Optional[str] = Header(default=None, alias="X-API-Database")
):
    """Определяет основной закон (44-ФЗ / 223-ФЗ) по отчёту ``/evaluate-documents``.

    Отчёт берётся из ``raw_document_data`` окружения ``X-API-Database``. Без заголовка — самый свежий отчёт
    экспертизы в любом окружении (поведение до миграции 008, с предупреждением в журнале).
    """
    _check_env_header(x_api_database)
    try:
        expertise_id = request_body.get("expertise_id")
        
        if not expertise_id:
            raise HTTPException(status_code=400, detail="Поле 'expertise_id' обязательно")
        
        # Запускаем скоринг пайплайн

        law_detector = LawDetector()
        result = await law_detector.get_law(expertise_id, x_api_database)
        
        return result
        
    except Exception as e:
        logger.error(f"Ошибка при определении закона: {str(e)}", exc_info=True)
        return {"expertise_id": expertise_id, "law": 0}


@app.post("/get-subject")
async def get_subject(
    request: RAOConclusionRequest,
    x_api_database: str = Header(default="dev", alias="X-API-Database")
    ):
    """
    """
    try:
        expertise_id = request.expertise_id
        send_to_external = request.send_to_external
        
        if not expertise_id:
            raise HTTPException(status_code=400, detail="Поле 'expertise_id' обязательно")
            
        subject_detector = SubjectDetector(http_manager, x_api_database)
        send_subject_service = SendSubjectService(http_manager, x_api_database)

        # Получение данных о загруженных документах
        summary_report = await get_async_summary_report_from_db(expertise_id, x_api_database)

        if not summary_report:
            logger.warning("Отсутствуют извлеченные данные. Пробуем достать предмет контракта из поля `typeDopDetal.ai_doc_answer")
            subject = await subject_detector.get_subject_from_typeDopDetal(expertise_id)
            logger.info(f"result: {subject}")

            await send_subject_service.send_subject(expertise_id, subject.get("subject", None), send_to_external)
            
            return subject

        # Модели нужен только первый фрагмент (≤ 12 000 токенов): остальной отчёт не нарезается и не кодируется
        content = await asyncio.to_thread(first_text_chunk, summary_report, 12000)
        logger.info(f"Content: {len(content)} символов")
        
        result = await subject_detector.get_subject(expertise_id, content)
        logger.info(f"result: {result}")

        if result.get("status") not in ["success", "allow"]:
            logger.warning("Отсутствуют извлеченные данные. Пробуем достать предмет контракта из поля `typeDopDetal.ai_doc_answer")
            subject = await subject_detector.get_subject_from_typeDopDetal(expertise_id)
            logger.info(f"result: {subject}")

            await send_subject_service.send_subject(expertise_id, subject.get("subject", None), send_to_external)
            
            return subject

        await send_subject_service.send_subject(expertise_id, result.get("subject", None), send_to_external)

        return result

    except HTTPException:
        raise

    except Exception as e:
        logger.error(f"Ошибка при определении предмета контракта: {str(e)}", exc_info=True)
        return {"status": "error", "expertise_id": expertise_id, "subject": None, "error": "Ошибка при определении предмета контракта"}
    

@app.post("/get-ai-analysis/file")
async def get_file_analysis(
    request: FileEntity,
    x_api_database: str = Header(default="dev", alias="X-API-Database")
):
    '''
    '''
    try:
        id = request.id
        context = request.context
        send_to_external = request.send_to_external

        logger.info(f"Получен запрос на анализ документа: {id}")
        
        if not id:
            raise HTTPException(status_code=400, detail=f"Поле 'id' обязательно")

        config = Config().get_database_config(x_api_database)
        data_fetcher = DataFetcher(config.url, config.headers, http_manager)

        query = """
            SELECT 
                id, 
                CASE WHEN path IS NOT NULL THEN CONCAT(?, path) ELSE source_url END AS url, 
                CASE WHEN file_name LIKE CONCAT('%.', file_type) THEN file_name ELSE CONCAT(file_name, '.', file_type) END AS file_name, 
                xml_source_type,
                owner_number
            FROM risk_monitoring_files
            WHERE id = ?
        """
        try:
            file_info = await data_fetcher.fetch_async_expertise_data(sql_query=query, bindings=[config.storage_path, id])
            if file_info.empty:
                return {}

        except Exception as e:
            logger.error(f"Ошибка загрузки даннных из БД: {str(e)}", exc_info=True)
        
        # /storage/<путь> → /api/risk-monitoring/eis/files/{id}, если API файлов ЕИС включено для окружения
        from risk_monitoring.eis_files_api import api_url as eis_api_url

        # Запускаем пайплайн
        file_processor = FileProcessor(http_manager, x_api_database)
        results = await file_processor.process_document(
            id=id, 
            url=eis_api_url(file_info["url"].iloc[0], "files", id), 
            contract_id=file_info["owner_number"].iloc[0], 
            source=file_info["xml_source_type"].iloc[0], 
            filename=file_info["file_name"].iloc[0], 
            context=context,
            send_to_external=send_to_external
        )

        return results
        
    except Exception as e:
        logger.error(f"Ошибка при анализе документа: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Ошибка при анализе документа: {str(e)}")
