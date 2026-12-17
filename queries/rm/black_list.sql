-- Реестр лиц, привлечённых по ст. 19.28 КоАП РФ (обновляется каждую ночь), по ИНН.
-- 17.12.2026: last_seen_at / removed_at (сверка портала с файлом реестра ЕИС). Запись, снятая из реестра раньше
-- двух лет от date_begin (отменена, исправлена или не совпала с реестром ЕИС), не учитывается; снятая по истечении
-- двух лет — учитывается для контрактов, заключённых, пока она действовала.
-- Биндинги: ИНН ({inns}).
SELECT b.id, b.inn, b.kpp, b.ogrn, b.name, b.type, b.sud, b.deal_number, b.date_commit, b.date_begin,
       b.last_seen_at, b.removed_at
FROM zakupki_black_lists b
WHERE b.inn IN ({inns})
  AND (b.removed_at IS NULL OR b.removed_at >= DATE_ADD(b.date_begin, INTERVAL 2 YEAR))
