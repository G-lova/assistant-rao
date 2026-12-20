-- Свежесть реестра 19.28 КоАП (загрузки портала rgp_*, 17.12.2026): последняя удачная загрузка, дата публикации
-- последнего файла реестра ЕИС, дата первой загрузки (раньше неё «дата появления записи» неизвестна) и последняя ошибка.
-- Биндинги: нет.
SELECT
    (SELECT MAX(r.completed_at) FROM rgp_import_runs r WHERE r.status IN ('succeeded', 'unchanged')) AS last_ok_at,
    (SELECT MAX(s.publication_date) FROM rgp_snapshots s WHERE s.kind = 'registry') AS publication_date,
    (SELECT MIN(s.publication_date) FROM rgp_snapshots s WHERE s.kind = 'registry') AS first_publication_date,
    (SELECT r.error FROM rgp_import_runs r WHERE r.status = 'failed' ORDER BY r.started_at DESC LIMIT 1) AS last_error,
    (SELECT r.started_at FROM rgp_import_runs r WHERE r.status = 'failed' ORDER BY r.started_at DESC LIMIT 1)
        AS last_error_at
