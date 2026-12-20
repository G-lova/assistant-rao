-- Судебные акты с решением (arbitraj_documents, 17.12.2026): исход дела по инстанциям — DecisionTypeName КАД
-- («Иск удовлетворить полностью», «В иске отказать полностью» …). ФИО судей не читаются.
-- Биндинги: нет.
SELECT d.case_id,
       d.document_date,
       d.document_type,
       JSON_UNQUOTE(JSON_EXTRACT(d.data, '$.DecisionTypeName')) AS decision,
       JSON_EXTRACT(d.data, '$.InstanceLevel') AS instance_level,
       JSON_EXTRACT(d.data, '$.RecoverySum') AS recovery_sum
FROM arbitraj_documents d
WHERE d.is_act = 1
  AND JSON_TYPE(JSON_EXTRACT(d.data, '$.DecisionTypeName')) = 'STRING'
