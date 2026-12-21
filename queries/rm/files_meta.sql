-- Метаданные файлов риск-мониторинга, паспорт закупки и тег XML-источника (для печатных форм) для AIFileAnalyzer.
-- Биндинги: storage_path, затем id файлов (плейсхолдеры {ids}).
SELECT
    f.id,
    f.risk_monitoring_contract_id,
    f.xml_source_id,
    f.owner_number,
    f.owner_type,
    f.xml_source_type,
    f.eis_version,
    f.eis_source,
    f.file_type,
    f.file_size,
    f.download_status,
    f.source_url,
    x.xml_source_type AS source_xml_type,
    SUBSTRING_INDEX(x.entry_name, '_', 1) AS source_xml_tag,
    CASE WHEN f.path IS NOT NULL THEN CONCAT(?, f.path) ELSE f.source_url END AS url,
    CASE WHEN f.file_name LIKE CONCAT('%.', f.file_type) THEN f.file_name
         WHEN f.file_type IS NULL THEN f.file_name
         ELSE CONCAT(f.file_name, '.', f.file_type) END AS file_name,
    JSON_UNQUOTE(JSON_EXTRACT(f.ai_analysis, '$.pipeline.status')) AS rm_status,
    JSON_EXTRACT(f.ai_analysis, '$.pipeline.attempt') AS rm_attempt,
    JSON_UNQUOTE(JSON_EXTRACT(f.ai_analysis, '$.pipeline.error')) AS rm_error,
    c.number AS purchase_number,
    c.fz_type,
    c.date_public AS purchase_date,
    -- первая публикация извещения по XML (21.12.2026): дата карточки — дата последней версии; редакции норм и
    -- положения берутся на дату первого извещения
    (SELECT MIN(JSON_UNQUOTE(JSON_EXTRACT(nx.ai_analysis, '$.facts.published_at')))
     FROM risk_monitoring_eis_xml_sources nx
     WHERE nx.risk_monitoring_contract_id = c.id
       AND (nx.entry_name LIKE 'epNotification%' OR nx.entry_name LIKE 'fcsNotification%'
            OR nx.entry_name LIKE 'purchaseNotice%')
       AND nx.entry_name NOT LIKE '%Cancel%') AS first_published,
    JSON_UNQUOTE(JSON_EXTRACT(c.dataset, '$.owner.zak_inn')) AS customer_inn,
    JSON_UNQUOTE(JSON_EXTRACT(c.dataset, '$.owner.zak_kpp')) AS customer_kpp,
    c.risk_monitoring_organisation_id AS organisation_id,
    JSON_UNQUOTE(JSON_EXTRACT(c.dataset, '$.contract_details.predmet')) AS purchase_subject,
    JSON_UNQUOTE(JSON_EXTRACT(c.dataset, '$.izvejenie.vidz')) AS purchase_method,
    JSON_UNQUOTE(JSON_EXTRACT(c.dataset, '$.izvejenie.nmck')) AS purchase_nmck,
    JSON_UNQUOTE(JSON_EXTRACT(c.dataset, '$.ispolnenie.contr_zena')) AS contract_price,
    JSON_UNQUOTE(JSON_EXTRACT(c.dataset, '$.contract.okpd2_code')) AS okpd2_code,
    JSON_UNQUOTE(JSON_EXTRACT(c.dataset, '$.owner.zak_name_krat')) AS customer_name,
    JSON_UNQUOTE(JSON_EXTRACT(c.dataset, '$.supplier.post_name_krat')) AS supplier_name
FROM risk_monitoring_files f
LEFT JOIN risk_monitoring_contracts c ON c.id = f.risk_monitoring_contract_id
LEFT JOIN risk_monitoring_eis_xml_sources x ON x.id = f.xml_source_id
WHERE f.id IN ({ids})
