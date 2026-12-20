-- Карточки закупок системы по ИНН поставщика (новые записи реестра 19.28 → пересчёт их закупок, 17.12.2026).
-- Биндинги: ИНН ({inns}).
SELECT c.id,
       JSON_UNQUOTE(JSON_EXTRACT(c.dataset, '$.supplier.post_inn')) AS supplier_inn
FROM risk_monitoring_contracts c
WHERE c.deleted_at IS NULL
  AND JSON_UNQUOTE(JSON_EXTRACT(c.dataset, '$.supplier.post_inn')) IN ({inns})
