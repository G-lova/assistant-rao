-- Карточки, в сохранённом результате которых есть риск с заданным rule_id (21.12.2026, реестр замечаний:
-- пересчёт карточек с CTR-017, посчитанным по дате размещения сведений).
-- Биндинг: rule_id (строка, например 'CTR-017').
SELECT c.id
FROM risk_monitoring_contracts c
WHERE c.ai_analysis IS NOT NULL
  AND JSON_CONTAINS(JSON_EXTRACT(c.ai_analysis, '$.risks[*].rule_id'), JSON_QUOTE(?))
ORDER BY c.id
