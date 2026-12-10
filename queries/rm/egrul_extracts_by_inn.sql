-- Выписки ЕГРЮЛ, уже сохранённые во внешней системе, по ИНН (10.12.2026): чтобы не запрашивать в ФНС повторно
-- (каждый POST /egrul/extracts создаёт новую запись) и подхватить выписки, запрошенные через сайт.
-- Биндинги: нижняя граница created_at; затем ИНН ({inns}).
SELECT e.id, e.inn, e.ogrn, e.kpp, e.name, e.source_data, e.created_at, e.ai_analysis IS NOT NULL AS analyzed,
       d.sha256, d.size_bytes
FROM egrul_extracts e
JOIN egrul_documents d ON d.id = e.document_id
WHERE e.created_at >= ?
  AND e.inn IN ({inns})
ORDER BY e.inn, e.created_at DESC, e.id DESC
