-- Отпечаток значений правил портала по проанализированным закупкам (rm_rules_recalc_task, 30.11.2026).
-- Время расчёта не годится: на проде портал пересчитывает правила всех закупок каждую ночь (30.11 — 29 265 строк
-- за 01:42–02:04), и calculated_at меняется, даже когда значения те же. Сервис сравнивает отпечаток со своей
-- отметкой (ai_rm_results, kind = rules_sync); значения изменились — сверяет сработавшие показатели с рисками
-- правил в результате закупки (rules_check.sql). rm_score заполнен — закупка проанализирована.
-- Биндингов нет.
SELECT r.risk_monitoring_contract_id AS card_id, MD5(r.`values`) AS digest
FROM risk_monitoring_evaluation_results r
JOIN risk_monitoring_contracts c ON c.id = r.risk_monitoring_contract_id
WHERE c.rm_score IS NOT NULL
