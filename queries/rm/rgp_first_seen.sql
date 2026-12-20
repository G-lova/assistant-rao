-- Когда запись реестра 19.28 впервые появилась в файле реестра ЕИС (загрузки портала rgp_*, 17.12.2026):
-- дата публикации первого файла, где есть строка с тем же ИНН, номером дела и датой начала.
-- Биндинги: ИНН ({inns}).
SELECT e.inn, e.deal_number, e.date_begin, MIN(s.publication_date) AS first_seen
FROM rgp_entries e
JOIN rgp_snapshots s ON s.id = e.snapshot_id AND s.kind = 'registry'
WHERE e.inn IN ({inns})
GROUP BY e.inn, e.deal_number, e.date_begin
