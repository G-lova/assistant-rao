-- Карточки, привязанные к организации с другим ИНН, чем заказчик закупки (21.12.2026, реестр замечаний —
-- неверная привязка закупки к организации). Заказчик — ИНН в данных карточки (owner.zak_inn; по нему профиль
-- организации отделяет «чужие» закупки, org_analyzer.split_foreign) или в фактах извещения (facts.customer_inn;
-- по нему паспорт закупки получает customer_mismatch). Биндингов нет.
SELECT c.id, c.risk_monitoring_organisation_id AS organisation_id
FROM risk_monitoring_contracts c
JOIN risk_monitoring_organisations o ON o.id = c.risk_monitoring_organisation_id
WHERE o.inn IS NOT NULL AND o.inn <> ''
  AND (
    (JSON_UNQUOTE(JSON_EXTRACT(c.dataset, '$.owner.zak_inn')) IS NOT NULL
     AND JSON_UNQUOTE(JSON_EXTRACT(c.dataset, '$.owner.zak_inn')) NOT IN ('', 'null')
     AND JSON_UNQUOTE(JSON_EXTRACT(c.dataset, '$.owner.zak_inn')) <> o.inn)
    OR EXISTS (
      SELECT 1 FROM risk_monitoring_eis_xml_sources x
      WHERE x.risk_monitoring_contract_id = c.id
        AND (x.entry_name LIKE 'epNotification%' OR x.entry_name LIKE 'fcsNotification%'
             OR x.entry_name LIKE 'purchaseNotice%')
        AND x.entry_name NOT LIKE '%Cancel%'
        AND JSON_UNQUOTE(JSON_EXTRACT(x.ai_analysis, '$.facts.customer_inn')) IS NOT NULL
        AND JSON_UNQUOTE(JSON_EXTRACT(x.ai_analysis, '$.facts.customer_inn')) <> o.inn)
  )
ORDER BY c.id
