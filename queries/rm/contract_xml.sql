-- XML ЕИС закупок с событием, резюме и рисками (результат анализа событий).
-- Биндинги: id карточек ({ids}).
SELECT
    x.id,
    x.risk_monitoring_contract_id AS card_id,
    SUBSTRING_INDEX(x.entry_name, '_', 1) AS xml_tag,
    x.eis_version,
    x.purchase_number,
    x.contract_number,
    a.exact_date,
    JSON_UNQUOTE(JSON_EXTRACT(x.ai_analysis, '$.pipeline.status')) AS rm_status,
    JSON_EXTRACT(x.ai_analysis, '$.event') AS event,
    JSON_UNQUOTE(JSON_EXTRACT(x.ai_analysis, '$.resume')) AS resume,
    JSON_EXTRACT(x.ai_analysis, '$.risks') AS risks,
    -- фактическая дата исполнения по документам о приёмке (xml_events.acceptance_facts, 21.12.2026) и дата
    -- размещения документа (первое извещение — по минимальной среди версий извещения)
    JSON_UNQUOTE(JSON_EXTRACT(x.ai_analysis, '$.facts.accept_date')) AS accept_date,
    JSON_UNQUOTE(JSON_EXTRACT(x.ai_analysis, '$.facts.accept_date_source')) AS accept_date_source,
    JSON_UNQUOTE(JSON_EXTRACT(x.ai_analysis, '$.facts.published_at')) AS published_at,
    -- заказчик — по ИКЗ (28.12.2026: в извещениях facts.customer_inn бывал чужим ИНН из блоков требований)
    COALESCE(JSON_UNQUOTE(JSON_EXTRACT(x.ai_analysis, '$.facts.ikz_parts.customer_inn')),
             JSON_UNQUOTE(JSON_EXTRACT(x.ai_analysis, '$.facts.customer_inn'))) AS fact_customer_inn
FROM risk_monitoring_eis_xml_sources x
JOIN risk_monitoring_eis_archives a ON a.id = x.eis_archive_id
WHERE x.risk_monitoring_contract_id IN ({ids})
