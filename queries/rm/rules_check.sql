-- Значения правил портала и показатели правил, учтённые в результате закупки (rm_rules_recalc_task): источники
-- доказательств рисков «rule:<показатель>», в т. ч. у рисков, снятых аналитиком (rejected_risks).
-- Биндинги: id карточек ({ids}).
SELECT r.risk_monitoring_contract_id AS card_id, r.`values` AS rule_values, MD5(r.`values`) AS digest,
       JSON_EXTRACT(c.ai_analysis, '$.risks[*].evidence[*].src') AS srcs,
       JSON_EXTRACT(c.ai_analysis, '$.rejected_risks[*].evidence[*].src') AS rejected_srcs
FROM risk_monitoring_evaluation_results r
JOIN risk_monitoring_contracts c ON c.id = r.risk_monitoring_contract_id
WHERE r.risk_monitoring_contract_id IN ({ids})
