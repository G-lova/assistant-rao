-- Дата текущего решения по строке риска (status_changed_at) — для решений без записи в журнале смен
-- risk_monitoring_document_risk_events (журнал ведётся с 04.12.2026). История оценки на даты, 06.12.2026.
-- Биндинги: id карточек ({ids}).
SELECT r.risk_monitoring_contract_id AS contract_id, r.scope_type, r.scope_id, r.rule_id, r.status,
       r.status_changed_at
FROM risk_monitoring_document_risks r
WHERE r.risk_monitoring_contract_id IN ({ids})
  AND r.status <> 0
  AND r.status_changed_at IS NOT NULL
