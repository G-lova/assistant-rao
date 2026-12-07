-- Смены статуса строк рисков закупок — даты решений аналитиков для истории оценки на даты (06.12.2026).
-- Журнал risk_monitoring_document_risk_events ведёт дашборд с 04.12.2026: строка type = 'status' на каждую смену
-- статуса строки risk_monitoring_document_risks, в meta — from_status / to_status, created_at — время решения.
-- Таблицы может не быть в окружении: сервис читает её запросом, сбой которого анализ не останавливает.
-- Биндинги: id карточек ({ids}).
SELECT r.risk_monitoring_contract_id AS contract_id, r.scope_type, r.scope_id, r.rule_id,
       JSON_UNQUOTE(JSON_EXTRACT(e.meta, '$.from_status')) AS from_status,
       JSON_UNQUOTE(JSON_EXTRACT(e.meta, '$.to_status')) AS to_status,
       -- записи до 09.11.2026 без кодов статуса: только подписи «from» / «to» (stage)
       JSON_UNQUOTE(JSON_EXTRACT(e.meta, '$.from')) AS from_label,
       JSON_UNQUOTE(JSON_EXTRACT(e.meta, '$.to')) AS to_label,
       e.created_at
FROM risk_monitoring_document_risk_events e
JOIN risk_monitoring_document_risks r ON r.id = e.risk_monitoring_document_risk_id
WHERE r.risk_monitoring_contract_id IN ({ids})
  AND e.type = 'status'
ORDER BY e.created_at, e.id
