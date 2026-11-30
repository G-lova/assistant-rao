-- Время последнего расчёта правил внешней системы по проанализированным закупкам: кандидаты на пересборку после
-- пересчёта правил на портале (rm_rules_recalc_task, 30.11.2026). Какие из них пересчитаны после прошлой сверки,
-- решает сервис по своей отметке (ai_rm_results, kind = rules_sync), а не по сравнению времени: время анализа
-- сервиса и время БД портала могут быть в разных часовых поясах.
-- Биндингов нет.
SELECT r.risk_monitoring_contract_id AS card_id, MAX(r.calculated_at) AS calculated_at
FROM risk_monitoring_evaluation_results r
JOIN risk_monitoring_contracts c ON c.id = r.risk_monitoring_contract_id
WHERE JSON_UNQUOTE(JSON_EXTRACT(c.ai_analysis, '$.pipeline.status')) = 'completed'
GROUP BY r.risk_monitoring_contract_id
