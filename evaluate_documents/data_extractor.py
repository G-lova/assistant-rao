import asyncio
import json
import logging
import time

from configs import settings
import re
from evaluate_documents.evidence_check import drop_nulls, verify_extraction
from json_repair import repair_json
from string import Template
from typing import Any, Dict, List, Optional

from configs.logger import brief, get_logger
from configs.rate_limiter import llm_rate_limiter
from configs.retry_utils import LLM_RETRY_CONFIG, async_retry
from configs.llm_repetition import LOOP_MIN, dedupe_repeats, penalized
from configs.llm_resilience import (ContextOverflow, ModelUnavailable, mark_exhausted, retries_exhausted,
                                    split_halves, transient)
from configs.utils import extract_json_objects
from configs.resources import read_text


from evaluate_documents.merge_utils import as_evidence, as_json_object, as_obj, as_text, chunk_counts
from evaluate_documents.doc_profiles import describe_raw_data, format_raw_data_for_log, schema_for_profile

logger = get_logger(__name__)


class ExtractionFailed(RuntimeError):
    """Ни один блок документа не дал годного ответа модели (пустой ответ, мусор, нет JSON-объекта)."""


class DataExtractor:
    """
    Извлекает структурированные данные и оценивает читаемость документов с помощью LLM.

    Класс предназначен для анализа одного или нескольких текстовых фрагментов (чанков) документа.
    Для каждого чанка вызывается крупная языковая модель (LLM) с заданной JSON-схемой,
    чтобы извлечь ключевые метаданные (номер контракта, даты, суммы, организации и др.)
    и оценить качество текста (читаемость, язык, наличие артефактов OCR).

    Поддерживает параллельную обработку чанков, объединение результатов и устойчивость
    к ошибкам парсинга или таймаутам.
    """
    def __init__(self, llm_client, model):
        """
        Инициализирует экстрактор данных с клиентом LLM и моделью.

        Загружает:
            - промпт для извлечения данных из файла `prompts/data_extractor_prompt.txt`,
            - JSON-схему из `schemas/data_extractor_schema.json`, в которую подставляется
              список допустимых типов документов (`ALLOWED_DOC_TYPES`).

        Args:
            llm_client: Экземпляр клиента LLM (совместимого с OpenAI API),
                        поддерживающего метод `chat.completions.create`.
            model (str): Название модели LLM (например, "gpt-4o", "llama3-70b" и т.д.).
        """
        self.client = llm_client
        self.model = model


        self.semaphore = asyncio.Semaphore(5)
        self.rate_limiter = llm_rate_limiter()  # общий на процесс лимит частоты запросов к модели

        self.data_extractor_prompt = read_text("prompts/data_extractor_prompt.txt")
        self.DATA_EXTRACTOR_SCHEMA = read_text("schemas/data_extractor_schema.json")
            

    async def extract_data_from_document(self, chunks: List[str], filename: str, profile: Optional[str] = None,
                                         hint: str = "", raise_unavailable: bool = False,
                                         raise_empty: bool = False) -> Dict[str, Any]:
        """Извлекает данные из документа, разбитого на блоки, и объединяет результаты блоков.

        Блоки отправляются модели параллельно (не больше ``self.semaphore`` одновременно); блоки с ошибкой
        пропускаются. После объединения значения, которых нет в тексте, отбрасываются (:func:`verify_extraction`).

        Args:
            chunks: Блоки текста документа.
            filename: Имя файла (для журнала).
            profile: Профиль полей (:mod:`evaluate_documents.doc_profiles`); ``None`` — полная схема (риск-мониторинг).
            hint: Подсказка модели о типе документа (:func:`doc_profiles.profile_hint`).
            raise_unavailable: Блок не разобран из-за сервера модели (5xx, таймаут после всех повторов) —
                :class:`~configs.llm_resilience.ModelUnavailable` вместо неполного результата (анализ файлов РМ:
                файл помечается failed и берётся повторно). По умолчанию — как раньше (экспертиза).
            raise_empty: Ни один блок не дал годного ответа (пустой ответ, мусор, нет JSON) — :class:`ExtractionFailed`
                вместо результата ``readability.status = deny`` с пустым ``raw_data``.

        Returns:
            dict: ``{"readability": {...}, "raw_data": {...}}``; при полной неудаче — ``readability.status = deny``
            и пустой ``raw_data``.

        Raises:
            ModelUnavailable: Только при ``raise_unavailable``.
            ExtractionFailed: Только при ``raise_empty``.
        """
        started = time.monotonic()
        logger.info(f"Извлечение данных из '{filename}': блоков {len(chunks)}, профиль {profile or 'full'}")

        async def limited(i, chunk):
            """Запрос по одному блоку, заняв место в семафоре."""
            async with self.semaphore:
                name = f"'{filename}' (блок {i + 1}/{len(chunks)})" if len(chunks) > 1 else f"'{filename}'"
                return await self.extract_data_from_chunk(content=chunk, filename=name, profile=profile, hint=hint,
                                                          raise_unavailable=raise_unavailable)

        results = await asyncio.gather(*(limited(i, c) for i, c in enumerate(chunks)), return_exceptions=True)
        down = next((r for r in results if isinstance(r, ModelUnavailable)), None)
        if down is not None:
            # хотя бы один блок не разобран из-за сервера модели: неполный результат не отдаём — вызывающий
            # (анализ файла РМ) пометит файл failed и повторит позже, а не сохранит без данных навсегда
            n = sum(isinstance(r, ModelUnavailable) for r in results)
            logger.error(f"'{filename}': модель недоступна — не разобрано блоков {n} из {len(chunks)}: {down}")
            raise down

        successful_results = []
        failed = 0
        for i, result in enumerate(results):
            if isinstance(result, Exception):
                failed += 1
                logger.error(f"'{filename}': ошибка при анализе блока {i + 1}: {type(result).__name__}: {result}")
                continue
            if isinstance(result, list):   # блок не поместился в контекст и разобран по частям
                successful_results.extend(drop_nulls(r) for r in result if r)   # null из схемы → «поля нет»
            elif result is not None:
                successful_results.append(drop_nulls(result))
            else:
                failed += 1

        if not successful_results:
            logger.error(f"'{filename}': ни один блок не разобран ({len(chunks)} блоков)")
            if raise_empty:
                # ни одного годного ответа (пустые, мусор «Register Register …», нет JSON): обычно сбой модели,
                # а не документа — вызывающий повторит позже (попытка засчитывается, последняя примет пустой результат)
                raise ExtractionFailed(f"ни один блок не разобран ({len(chunks)} блоков)")
            return {
                "readability": {"status": "deny", "issues": ["Ошибка анализа документа"]},
                "raw_data": {}
            }

        try:
            final_result = await self.merge_chunk_results(successful_results, filename)
            # Значения, которых нет в тексте документа, отбрасываются (суммы, даты, номер, ИНН/КПП/ОГРН, метод НМЦК)
            final_result = verify_extraction(final_result, "\n".join(chunks), filename)
            logger.info(f"'{filename}': извлечено за {time.monotonic() - started:.1f} с "
                        f"(блоков {len(chunks)}, с ошибкой {failed}): {describe_raw_data(final_result.get('raw_data'))}")
            logger.info(f"'{filename}': извлечённые значения:{format_raw_data_for_log(final_result.get('raw_data'))}")
            logger.info(f"'{filename}': результат извлечения: {brief(final_result)}")
            if logger.isEnabledFor(logging.DEBUG):
                logger.debug(f"'{filename}': результат извлечения целиком: "
                             f"{json.dumps(final_result, ensure_ascii=False, default=str)}")
            return final_result
        except Exception as e:
            logger.error(f"'{filename}': ошибка объединения данных блоков: {type(e).__name__}: {e}", exc_info=True)
            return {
                "readability": {"status": "deny", "issues": ["Ошибка анализа документа"]},
                "raw_data": {}
            }

    @async_retry(LLM_RETRY_CONFIG)
    async def extract_data_from_chunk(self, content: str, filename: str, penalize: bool = False,
                                      profile: Optional[str] = None, hint: str = "",
                                      raise_unavailable: bool = False, guided: Optional[bool] = None) -> Dict[str, Any]:
        """
        Анализирует отдельный текстовый чанк с помощью LLM и возвращает структурированные данные.

        Метод:
            - Обрезает контент до 15 000 символов, если он слишком длинный.
            - Вызывает LLM с guided JSON для получения предсказуемого формата.
            - Поддерживает таймаут (300 секунд) на выполнение запроса.
            - При неудаче пытается извлечь JSON-структуру из неформатированного ответа.

        Args:
            content (str): Текст чанка для анализа.
            document_name (str): Имя или идентификатор чанка (для логирования).
            penalize (bool): Повтор после зацикливания модели — со штрафом за повторы.
            profile (str): Профиль полей (``None`` — полная схема).
            hint (str): Подсказка о типе документа в начале сообщения.
            raise_unavailable (bool): Сбой сервера модели — :class:`ModelUnavailable` вместо ``None``.
            guided (bool): Схема ответа через ``guided_json`` (``None`` — ``EXTRACTION_GUIDED_JSON``). Ответ со
                схемой без JSON-объекта повторяется один раз без неё (``EXTRACTION_GUIDED_FALLBACK``).

        Returns:
            Optional[Dict[str, Any]]: Словарь с полями `readability` и `raw_data`,
                                      соответствующий схеме `DATA_EXTRACTOR_SCHEMA`,
                                      или `None` в случае неустранимой ошибки.
        """
        if guided is None:
            guided = bool(getattr(settings, "EXTRACTION_GUIDED_JSON", True))

        async def unguided(reason: str):
            """Ответ со схемой негоден — один повтор блока без guided_json (схема — в промпте)."""
            if not guided or not getattr(settings, "EXTRACTION_GUIDED_FALLBACK", True):
                return None
            logger.warning(f"Блок {filename}: {reason} при guided_json — повтор без схемы в запросе")
            return await self.extract_data_from_chunk(content=content, filename=filename, profile=profile,
                                                      hint=hint, raise_unavailable=raise_unavailable, guided=False)

        # Ждём «разрешения» от глобального лимитера ПЕРЕД запросом
        await self.rate_limiter.acquire()
        
        try:
            started = time.monotonic()
            logger.info(f"Анализ блока {filename}: {len(content)} символов, профиль {profile or 'full'}")

            img_result = ''
            content_splitted = content.split('"')
            for i, item in enumerate(content_splitted):
                if item in ['image_description'] and i + 2 <= len(content_splitted) - 1:
                    img_result = content_splitted[i + 2]


            schema = schema_for_profile(json.loads(self.DATA_EXTRACTOR_SCHEMA.replace(
                '"img_description"', json.dumps(img_result, ensure_ascii=False))), profile)


            # Вызов модели с guided_json и таймаутом
            try:
                request = dict(
                    model=self.model,
                    messages=[
                        {"role": "system",
                            "content": self.data_extractor_prompt},
                        {"role": "user", "content": f"{hint}Проанализируй текст, оцени его читаемость, извлеки данные:\n\n{content}"}
                    ],
                    # без guided_json схема только в промпте (сервер портил ответ на большой схеме, 15.11.2026)
                    extra_body={"guided_json": schema} if guided else {},
                    max_tokens=settings.EXTRACTION_MAX_TOKENS,
                    temperature=0
                )
                if penalize:  # повтор после зацикливания: штраф за повторяющиеся токены
                    request = penalized(request)
                response = await self.client.chat.completions.create(**request)
            except asyncio.TimeoutError:
                logger.error(f"Таймаут при анализе '{filename}'")
                return None

            raw_response = (response.choices[0].message.content or "").strip()
            # qwen4 (28.12.2026) оборачивает JSON в ```json … ``` и/или <think>…</think>: без этого каждый блок шёл
            # через «JSON не разобран … восстанавливаю» и ошибочно считался обрезанным
            raw_response = re.sub(r"(?s)^<think>.*?</think>\s*", "", raw_response)
            raw_response = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_response).strip()
            if not raw_response:
                # модель вернула пустой ответ (content = null, 02.11.2026: prod_multimodal_llm) — не исключение
                logger.warning(f"Пустой ответ модели (извлечение данных) для '{filename}': "
                               f"finish_reason={getattr(response.choices[0], 'finish_reason', None)}")
                return None
            finish = getattr(response.choices[0], "finish_reason", None)
            logger.info(f"Блок {filename}: ответ {len(raw_response)} символов за {time.monotonic() - started:.1f} с"
                        + (f", finish_reason={finish}" if finish and finish != "stop" else ""))
            logger.debug(raw_response)  # полный ответ — только в отладке: журнал рос до 4,7 МБ за прогон (30.10.2026)

            # Парсим JSON
            try:
                result = as_json_object(json.loads(raw_response))
                if result is None:
                    logger.warning(f"Блок {filename}: в ответе нет JSON-объекта — блок пропущен; начало ответа: "
                                   f"{brief(raw_response, 300)!r}")
                    return await unguided("нет JSON-объекта")
                logger.info(f"Блок {filename}: JSON разобран")
                result, removed = dedupe_repeats(result)
                if removed:
                    logger.info(f"'{filename}': убрано повторов записей: {removed}")
                return result
            
            except json.JSONDecodeError as e:
                logger.warning(f"Блок {filename}: JSON не разобран ({e}), восстанавливаю")

            # Поиск JSON структур вручную
            try:
                # обрезанный ответ после repair_json бывает списком строк / чисел — берутся только объекты
                result = as_json_object(json.loads(repair_json(raw_response)))

                if not result:
                    logger.warning(f"Блок {filename}: в ответе нет JSON-объекта — блок пропущен; начало ответа: "
                                   f"{brief(raw_response, 300)!r}")
                    return await unguided("нет JSON-объекта")

                logger.info(f"Блок {filename}: JSON восстановлен (ответ, вероятно, обрезан)")
                result, removed = dedupe_repeats(result)
                if removed:
                    logger.info(f"'{filename}': убрано повторов записей: {removed}")
                if removed >= LOOP_MIN and not penalize:
                    # ответ обрезан и полон повторов — модель зациклилась; данные после цикла потеряны
                    logger.warning(f"'{filename}': модель зациклилась (повторов {removed}, ответ обрезан) — "
                                   f"повторяю запрос со штрафом за повторы")
                    again = await self.extract_data_from_chunk(content=content, filename=filename, penalize=True,
                                                               profile=profile, hint=hint,
                                                               raise_unavailable=raise_unavailable, guided=guided)
                    if again:
                        return again
                return result
            
            except json.JSONDecodeError:
                logger.error(f"Блок {filename}: JSON не удалось восстановить; начало ответа: {brief(raw_response, 200)!r}")
                return await unguided("JSON не восстановлен")

        except ContextOverflow as e:
            # блок не помещается в контекст модели (токенизатор модели считает кириллицу и XML плотнее, чем
            # tiktoken при нарезке): делим пополам и извлекаем по частям; результаты объединяет вызывающий
            parts = split_halves(content)
            if len(parts) < 2:
                logger.error(f"Блок {filename} не делится и не помещается в контекст: {e}")
                return None
            logger.warning(f"{filename}: {e} — делю на {len(parts)} части")
            results = []
            for i, part in enumerate(parts):
                r = await self.extract_data_from_chunk(content=part, filename=f"{filename}, часть {i + 1}",
                                                       profile=profile, hint=hint,
                                                       raise_unavailable=raise_unavailable, guided=guided)
                results.extend(r if isinstance(r, list) else [r] if r else [])
            return results or None
        except Exception as e:
            logger.error(f"Ошибка при анализе '{filename}': {str(e)}")
            if raise_unavailable and (transient(e) or retries_exhausted(e)):
                # сбой сервера модели (5xx, таймаут) после всех повторов — не «в блоке нет данных»
                # помечено «повторы исчерпаны»: async_retry над этим методом не повторяет его ещё 4 раза
                # (прод 15.11.2026: 6 попыток клиента × 4 повтора декоратора — файл ждал мёртвую модель > 30 мин)
                raise mark_exhausted(ModelUnavailable(f"{type(e).__name__}: {e}")) from e
            return None

    def merge_json_objects(self, json_strings) -> dict:
        """Объединяет список JSON-строк / словарей в один словарь (не-словари пропускаются)."""
        from evaluate_documents.merge_utils import merge_json_objects

        return merge_json_objects(json_strings)


    def _merge_evidence(self, current_evidence: dict, new_evidence: dict) -> dict:
        """
        Вспомогательный метод для объединения evidence.
        Выбирает evidence с наибольшим confidence.
        """
        current_evidence, new_evidence = as_evidence(current_evidence), as_evidence(new_evidence)
        if not new_evidence:
            return current_evidence
        if not current_evidence:
            return new_evidence
        
        conf_current = float(current_evidence.get("confidence", 0) or 0)
        conf_new = float(new_evidence.get("confidence", 0) or 0)
        
        return new_evidence if conf_new > conf_current else current_evidence


    async def merge_chunk_results(self, chunk_results: List[Dict[str, Any]], filename: str) -> Dict[str, Any]:
        """
        Объединяет результаты анализа нескольких чанков в единый структурированный ответ.

        Логика объединения:
            - **Читаемость**: усредняется оценка, определяется доминирующий язык,
              собираются все замечания (например, «размытый текст», «артефакты OCR»).
            - **Сырые данные**:
                - `contract_number` — берётся первый непустой.
                - Списки (`dates`, `finances`, `law_references`, `organizations`, `items`) — объединяются.
                - Словари (`planned_timeline`, `reporting_documentation`, `execution_location`) — обновляются,
                  перезаписывая пустые значения непустыми.
                - `procurement_subject.description` — конкатенируется с разделителем `\n`.

        Args:
            chunk_results (List[Dict[str, Any]]): Список словарей, возвращённых LLM
                                                для каждого чанка.

        Returns:
            Dict[str, Any]: Единый словарь в том же формате, но с агрегированными данными
                            по всем чанкам.
        """
        # Базовый шаблон итоговой структуры
        merged = {
            "readability": {
                "status": "deny",
                "image_description": "",
                "issues": [],
                "readability_score": 0.0,
                "main_language": None
            },
            "raw_data": {
                "document_name": {"value": None, "confidence": 0.0},
                "summary": "",
                "contract_number": {"value": None, "evidence": None},
                "dates": [],
                "finances": [],
                "nmck_method": {"method": "", "assessment": "", "evidence": None},
                "organizations": [],
                "law_references": [],
                "procurement_subject": {"description": "", "evidence": None},
                "items": [],
                "planned_timeline": {"start_date": "", "end_date": "", "total_duration": "", "milestones": [], "evidence": None},
                "reporting_documentation": [],
                "execution_location": {"address": "", "special_conditions": "", "evidence": None},
                "other_data": []
            }
        }

        readability_scores = []
        languages = {}
        language_conf_values = []
        summary = []

        # ---- МЕРДЖ ЧАНКОВ ----
        for chunk_no, chunk in enumerate(chunk_results, 1):
            if not isinstance(chunk, dict):
                continue
            chunk_label = f"'{filename}', блок {chunk_no}/{len(chunk_results)}"
            chunk_raw = chunk.get("raw_data") if isinstance(chunk.get("raw_data"), dict) else {}

            # --- RADABILITY ---
            readability = as_obj(chunk.get("readability"), "status")

            if not merged["readability"]["image_description"]:
                img = readability.get("image_description")
                if img:
                    merged["readability"]["image_description"] = img

            # Проблемы OCR
            readability_issues = readability.get("issues", [])
            if readability_issues and isinstance(readability_issues, str):
                merged["readability"]["issues"].append(readability_issues)
            elif readability_issues and isinstance(readability_issues, list):
                merged["readability"]["issues"].extend(readability_issues)

            # Оценка читаемости
            if "readability_score" in readability:
                readability_scores.append(readability["readability_score"])

            # Язык
            lang = readability.get("main_language")
            conf = readability.get("language_confidence")
            if lang:
                languages.setdefault(lang, 0)
                languages[lang] += 1
            if conf:
                language_conf_values.append(conf)

            # --- RAW DATA ---
            raw_data = chunk.get("raw_data", {})
            if not isinstance(raw_data, dict):
                raw_data = {}


            # summary
            logger.info(f"Объединение summary ({chunk_label}): {chunk_counts(chunk_raw, ('summary',))}")
            if raw_data.get("summary", ""):
                summary.append(as_text(raw_data.get("summary", "")))


            # document_name, contract number, nmck_method": если найден в chunk — сохраняем первый
            logger.info(f"Объединение document_name ({chunk_label}): {chunk_counts(chunk_raw, ('document_name',))}")
            dn = as_obj(raw_data.get("document_name"), "value")
            if dn.get("value", "") and not merged["raw_data"]["document_name"]["value"]:
                merged["raw_data"]["document_name"]["value"] = dn["value"]
                merged["raw_data"]["document_name"]["confidence"] = dn.get("confidence", None)
                    
            logger.info(f"Объединение contract_number ({chunk_label}): {chunk_counts(chunk_raw, ('contract_number',))}")
            cn = as_obj(raw_data.get("contract_number"), "value")
            if cn.get("value", "") and not merged["raw_data"]["contract_number"]["value"]:
                merged["raw_data"]["contract_number"]["value"] = cn["value"]
                merged["raw_data"]["contract_number"]["evidence"] = cn.get("evidence", None)

            logger.info(f"Объединение nmck ({chunk_label}): {chunk_counts(chunk_raw, ('nmck_method',))}")
            nmck = as_obj(raw_data.get("nmck_method"), "method")
            if nmck and nmck.get("method", ""):
                if not merged["raw_data"]["nmck_method"]["method"]:
                    merged["raw_data"]["nmck_method"]["method"] = nmck.get("method", "")
                if not merged["raw_data"]["nmck_method"]["assessment"]:
                    merged["raw_data"]["nmck_method"]["assessment"] = nmck.get("assessment", "")
                merged["raw_data"]["nmck_method"]["evidence"] = self._merge_evidence(
                    merged["raw_data"]["nmck_method"]["evidence"], nmck.get("evidence")
                )

            # даты, суммы, нормативные акты, отчетные документы, прочие данные
            logger.info(f"Объединение dates, reporting_documentation, other_data ({chunk_label}): {chunk_counts(chunk_raw, ('dates', 'reporting_documentation', 'other_data'))}")
            for key in ["dates", "reporting_documentation", "other_data"]:
                raw_list = raw_data.get(key, [])
                if isinstance(raw_list, list):
                    merged["raw_data"][key].extend(raw_list)
            
            logger.info(f"Объединение finances ({chunk_label}): {chunk_counts(chunk_raw, ('finances',))}")
            am = raw_data.get("finances", [])
            if isinstance(am, list):
                for item in am:
                    if not isinstance(item, dict):
                        continue
                    val = item.get("value", None)
                    # Разрешаем только реальные числа > 0
                    if isinstance(val, (int, float)) and val > 0:
                        merged["raw_data"]["finances"].append(item)

            # law_references
            logger.info(f"Объединение law_references ({chunk_label}): {chunk_counts(chunk_raw, ('law_references',))}")
            raw_laws = raw_data.get("law_references", [])
            if isinstance(raw_laws, list):
                for law_item in raw_laws:
                    if not isinstance(law_item, dict):
                        continue
                    
                    law_val = str(law_item.get("value", "")).strip()
                    if not law_val:
                        continue
                    
                    # 1. Нормализация: гарантируем, что evidence — это ВСЕГДА список
                    ev = law_item.get("evidence")
                    if not isinstance(ev, list):
                        law_item["evidence"] = [ev]
                    
                    # 2. Нормализуем название для поиска дубликатов
                    normalized_val = re.sub(r'\s+', ' ', law_val.lower().replace('№', '').replace('n', '').replace('статья', 'ст.'))
                    
                    # 3. Ищем, есть ли уже такой закон в итоговом списке
                    existing_law = next(
                        (x for x in merged["raw_data"]["law_references"] 
                         if re.sub(r'\s+', ' ', str(x.get("value", "")).strip().lower().replace('№', '').replace('n', '').replace('статья', 'ст.')) == normalized_val),
                        None
                    )
                    
                    if existing_law:
                        # Убеждаемся, что у существующего закона evidence тоже список
                        if not isinstance(existing_law.get("evidence"), list):
                            existing_law["evidence"] = [existing_law["evidence"]] if existing_law.get("evidence") else []
                        
                        # Собираем существующие фрагменты, чтобы не добавлять дубликаты
                        existing_fragments = {
                            str(e.get("fragment", "")).strip() 
                            for e in existing_law["evidence"] if isinstance(e, dict)
                        }
                        
                        # Добавляем новые уникальные цитаты
                        for new_ev in law_item["evidence"]:
                            if isinstance(new_ev, dict):
                                frag = str(new_ev.get("fragment", "")).strip()
                                if frag and frag not in existing_fragments:
                                    existing_law["evidence"].append(new_ev)
                                    existing_fragments.add(frag)
                    else:
                        # Если закона еще нет, добавляем его целиком
                        merged["raw_data"]["law_references"].append(law_item)

            # организации
            logger.info(f"Объединение organizations ({chunk_label}): {chunk_counts(chunk_raw, ('organizations',))}")
            organizations = raw_data.get("organizations", [])
            if isinstance(organizations, list):
                for item in organizations:
                    if not isinstance(item, dict):
                        continue
                    
                    # Нормализуем роль и имя для надежного сравнения
                    item_role = str(item.get("role", "")).strip().lower()
                    item_name = str(item.get("name", "")).strip().lower()
                    
                    # Строгая фильтрация: пропускаем, если имя отсутствует или является мусором
                    if not item_name or item_name in {"", "не указано", "null", "none", "н/д", "-"}:
                        continue

                    # Ищем дубликат строго по КОМБИНАЦИИ роли и имени
                    existing_org = next(
                        (org for org in merged["raw_data"]["organizations"] 
                         if str(org.get("role", "")).strip().lower() == item_role 
                         and str(org.get("name", "")).strip().lower() == item_name),
                        None
                    )

                    if existing_org:
                        # Если организация с такой же ролью и именем уже есть, дополняем только пустые поля
                        for key in ["inn", "kpp", "ogrn", "address"]:
                            item_val = str(item.get(key, "")).strip()
                            existing_val = str(existing_org.get(key, "")).strip()
                            
                            # Заполняем, если в новом item значение есть (и не мусор), а в существующем - нет
                            if item_val and item_val.lower() not in {"не указано", "null", "none", "", "-"} and not existing_val:
                                existing_org[key] = item_val
                        
                        # Объединяем evidence — выбираем фрагмент с наибольшим confidence
                        existing_org["evidence"] = self._merge_evidence(
                            existing_org.get("evidence"), 
                            item.get("evidence")
                        )
                    else:
                        # Если такой комбинации роли и имени еще нет, добавляем организацию целиком
                        merged["raw_data"]["organizations"].append(item)


            # предмет закупки
            logger.info(f"Объединение procurement_subject ({chunk_label}): {chunk_counts(chunk_raw, ('procurement_subject',))}")
            ps = raw_data.get("procurement_subject", {})
            if isinstance(ps, dict) and ps.get("description", "") and ps.get("evidence", "") and not merged["raw_data"]["procurement_subject"]["description"]:
                    merged["raw_data"]["procurement_subject"]["description"] = ps["description"]
                    merged["raw_data"]["procurement_subject"]["evidence"] = ps.get("evidence")

            logger.info(f"Объединение items ({chunk_label}): {chunk_counts(chunk_raw, ('items',))}")
            chunk_items = raw_data.get("items", [])
            if isinstance(chunk_items, list):
                for new_item in chunk_items:
                    if not isinstance(new_item, dict):
                        continue
                    
                    item_name = str(new_item.get("name", "")).strip().lower()
                    if not item_name:
                        continue

                    existing_item = next(
                        (item for item in merged["raw_data"]["items"] 
                         if str(item.get("name", "")).strip().lower() == item_name),
                        None
                    )

                    if existing_item:
                        # Дополняем пустые поля
                        for key in ["quantity", "unit", "specifications"]:
                            new_val = new_item.get(key)
                            if new_val and (isinstance(new_val, str) and new_val.strip() or isinstance(new_val, (int, float))):
                                if not existing_item.get(key):
                                    existing_item[key] = new_val
                        
                        # Объединяем evidence
                        existing_item["evidence"] = self._merge_evidence(
                            existing_item.get("evidence"), new_item.get("evidence")
                        )
                    else:
                        merged["raw_data"]["items"].append(new_item)


            # execution_location
            logger.info(f"Объединение execution_location ({chunk_label}): {chunk_counts(chunk_raw, ('execution_location',))}")
            el = as_obj(raw_data.get("execution_location"), "address")
            if el:
                for k in ["address", "special_conditions"]:
                    if el.get(k) and not merged["raw_data"]["execution_location"].get(k):
                        merged["raw_data"]["execution_location"][k] = el[k]
                merged["raw_data"]["execution_location"]["evidence"] = self._merge_evidence(
                    merged["raw_data"]["execution_location"]["evidence"], el.get("evidence")
                )

        # ---- ПОСЛЕ ОБХОДА ВСЕХ ЧАНКОВ ----

        # агрегированный readability_score
        if readability_scores:
            # Если оценки есть, считаем среднее как обычно
            merged["readability"]["readability_score"] = round(sum(readability_scores) / len(readability_scores), 2)
            if merged["readability"]["readability_score"] >= 0.7:
                merged["readability"]["status"] = "allow"
            else:
                merged["readability"]["status"] = "deny"
        else:
            # Если оценок НЕТ, проверяем, удалось ли модели вообще что-то извлечь.
            # Если да, значит документ условно читаем (иначе модель не смогла бы извлечь данные).
            has_extracted_data = (
                merged["raw_data"]["document_name"]["value"] is not None or
                len(merged["raw_data"]["dates"]) > 0 or
                len(merged["raw_data"]["finances"]) > 0 or
                len(merged["raw_data"]["organizations"]) > 0
            )
            
            if has_extracted_data:
                merged["readability"]["readability_score"] = 0.85  # Дефолтный высокий балл
                merged["readability"]["status"] = "allow"
                merged["readability"]["issues"].append("Модель не предоставила явную оценку читаемости, но данные успешно извлечены.")
            else:
                # Если данных нет вообще, тогда честно ставим deny
                merged["readability"]["status"] = "deny"
                merged["readability"]["issues"].append("Не удалось оценить читаемость, данные не извлечены.")

        # most frequent language
        if languages:
            merged["readability"]["main_language"] = max(languages.items(), key=lambda x: x[1])[0]
        else:
            merged["readability"]["main_language"] = "ru"  # fallback

        # средняя уверенность языка
        if language_conf_values:
            merged["readability"]["language_confidence"] = round(sum(language_conf_values) / len(language_conf_values), 2)



        # Объединение summary с помощью LLM
        summary_string = "\n".join(summary)
        if summary_string:
            try:
                response = await self.client.chat.completions.create(
                    model=self.model,
                    messages=[
                        {"role": "system",
                            "content": "Сделай единое summary документа. 3-10 предложений."},
                        {"role": "user", "content": f"Вот summary каждого чанка:\n\n{summary_string}"}
                    ],
                    max_tokens=settings.EXTRACTION_MAX_TOKENS,
                    temperature=0
                )

                # пустой ответ модели — остаются summary частей
                raw_response = (response.choices[0].message.content or "").strip() or summary_string
                logger.info(f"Объединение summary для '{filename}'")
                logger.debug(raw_response)  # полный ответ — только в отладке: журнал рос до 4,7 МБ за прогон (30.10.2026)

                merged["raw_data"]["summary"] = raw_response

            except asyncio.TimeoutError:
                logger.error(f"Таймаут при обединении summary '{filename}'")

                merged["raw_data"]["summary"] = summary_string
        
        # Удаление организаций без имени
        merged["raw_data"]["organizations"] = [
            org for org in merged["raw_data"].get("organizations", [])
            if isinstance(org, dict) and (str(org.get("name", "")).strip().lower() not in {"не указано", "none", "null", ""})
        ]
        
        # Удаление законов без доказательств
        merged["raw_data"]["law_references"] = [
            law for law in merged["raw_data"].get("law_references", [])
            if isinstance(law, dict) and law.get("evidence", [])
        ]
        
        # Удаление товаров без количества
        merged["raw_data"]["procurement_subject"]["items"] = [
            item for item in merged["raw_data"].get("procurement_subject", {}).get("items", [])
            if isinstance(item, dict) and item.get("quantity", None)
        ]

        return merged


    def _strip_evidence(self, obj):
        if isinstance(obj, dict):
            return {k: self._strip_evidence(v) for k, v in obj.items() if k != "evidence"}
        if isinstance(obj, list):
            return [self._strip_evidence(x) for x in obj]
        return obj