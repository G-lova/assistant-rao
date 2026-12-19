-- Файлы, анализ которых не удался из-за недоступности (pipeline.error = download_failed …), с даты анализа.
-- 19.12.2026: хранилище портала отдавало 403 на /storage/eis-answers/contract-files… (каталоги с правами 700,
-- как минимум с 09.12); такие файлы после MAX_ATTEMPTS попыток больше не брались. Повтор — retry_unavailable.
-- Биндинги: дата начала (YYYY-MM-DD), лимит.
SELECT
    f.id,
    f.risk_monitoring_contract_id,
    JSON_EXTRACT(f.ai_analysis, '$.pipeline.attempt') AS rm_attempt,
    JSON_UNQUOTE(JSON_EXTRACT(f.ai_analysis, '$.pipeline.error')) AS rm_error
FROM risk_monitoring_files f
WHERE JSON_UNQUOTE(JSON_EXTRACT(f.ai_analysis, '$.pipeline.status')) = 'failed'
  AND JSON_UNQUOTE(JSON_EXTRACT(f.ai_analysis, '$.pipeline.error')) LIKE 'download_failed%'
  AND JSON_UNQUOTE(JSON_EXTRACT(f.ai_analysis, '$.pipeline.analyzed_at')) >= ?
ORDER BY f.id
LIMIT ?
