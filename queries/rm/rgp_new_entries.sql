-- Записи реестра 19.28, впервые появившиеся в файле реестра ЕИС в окне дат публикации (17.12.2026): основание
-- события «Поставщик включён в реестр 19.28» и пересчёта его закупок в ежедневном прогоне.
-- Биндинги: начало и конец окна (даты публикации файла реестра).
SELECT e.inn, MAX(e.kpp) AS kpp, MAX(e.name) AS name, e.deal_number, e.date_begin, MIN(s.publication_date) AS first_seen
FROM rgp_entries e
JOIN rgp_snapshots s ON s.id = e.snapshot_id AND s.kind = 'registry'
GROUP BY e.inn, e.deal_number, e.date_begin
HAVING MIN(s.publication_date) BETWEEN ? AND ?
