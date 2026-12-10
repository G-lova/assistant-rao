-- XML итоговых протоколов и протоколов уклонения, привязанные к закупкам, — для догрузки заявок в rm_bids
-- (признаки сговора, 10.12.2026). Страница по возрастанию id.
-- Биндинги: id, после которого продолжать; затем теги уклонения ({tags}).
SELECT x.id
FROM risk_monitoring_eis_xml_sources x
WHERE x.id > ?
  AND x.risk_monitoring_contract_id IS NOT NULL
  AND (SUBSTRING_INDEX(x.entry_name, '_', 1) REGEXP '^(ep|epClosed)Protocol[A-Za-z]*[0-9][0-9][0-9][0-9]Final(Part)?$'
       OR SUBSTRING_INDEX(x.entry_name, '_', 1) IN ({tags}))
ORDER BY x.id
LIMIT 500
