-- Какие из карточек закупок ещё есть во внешней БД (сводка за период не считает удалённые, 15.12.2026).
-- Биндинги: id карточек ({ids}).
SELECT c.id
FROM risk_monitoring_contracts c
WHERE c.id IN ({ids})
