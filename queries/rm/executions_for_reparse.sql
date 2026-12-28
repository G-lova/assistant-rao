-- XML сведений об исполнении контрактов за период — для повторного разбора фактов (facts) без модели
-- (risk_monitoring.reparse_checks, вид executions, 21.12.2026): даты подписания документов о приёмке
-- (xml_events.acceptance_facts) нужны для фактической просрочки исполнения (CTR-017) вместо даты размещения.
-- contractProcedure (и 615, ЦРК ce*ContractExecution*), только привязанные к карточкам.
-- Биндинги: storage_path (префикс пути архива), затем начало периода (дата).
-- 23.12.2026: XML, где дата приёмки уже записана (facts.accept_date_source), пропускаются — повторный запуск
-- продолжает с недоделанных (на проде пересборка не укладывалась в лимит задачи). Порядок — по архиву, чтобы
-- каждый ZIP скачивался один раз.
SELECT
    x.id,
    x.entry_name,
    x.eis_archive_id,
    x.file_name,
    CONCAT(?, a.storage_path) AS archive_url,
    x.ai_analysis
FROM risk_monitoring_eis_xml_sources x
JOIN risk_monitoring_eis_archives a ON a.id = x.eis_archive_id
WHERE (x.entry_name LIKE 'contractProcedure%'
       OR x.entry_name LIKE 'pprf615ContractProcedure%'
       OR x.entry_name LIKE 'ceContractExecution%'
       OR x.entry_name LIKE 'ceClosedContractExecution%'
       -- схемы 17.0 итерация 4 (28.12.2026): то же с префиксом cem (РПЕС)
       OR x.entry_name LIKE 'cemContractExecution%'
       OR x.entry_name LIKE 'cemClosedContractExecution%')
  AND x.entry_name NOT LIKE 'contractProcedureUnilateralRefusal%'
  AND x.entry_name NOT LIKE 'contractProcedureCancel%'
  AND x.entry_name NOT LIKE '%Cancel%'
  AND x.risk_monitoring_contract_id IS NOT NULL
  AND COALESCE(x.created_at, x.updated_at) >= ?
  AND JSON_EXTRACT(x.ai_analysis, '$.facts.accept_date_source') IS NULL
ORDER BY x.eis_archive_id, x.id
