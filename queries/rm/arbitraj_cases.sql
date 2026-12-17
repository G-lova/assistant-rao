-- Арбитражные дела модуля КАД портала (arbitraj_*, 17.12.2026): дело, статус, предмет, сумма иска и стороны с ИНН
-- из поиска (arbitraj_check_cases.search_data.parties). Одно дело может найтись несколькими проверками — повторы
-- схлопывает arbitraj.normalize. Дела без даты регистрации (метаданные ещё не загружены) тоже берутся.
-- Биндинги: дата начала окна (ГГГГ-ММ-ДД).
SELECT c.id AS case_id,
       c.number,
       c.status_text,
       c.is_active,
       c.registered_at,
       c.claim_amount,
       c.next_hearing_at,
       c.dispute_subject,
       c.checked_at,
       JSON_UNQUOTE(JSON_EXTRACT(c.data, '$.category')) AS category,
       cc.search_data
FROM arbitraj_cases c
JOIN arbitraj_check_cases cc ON cc.case_id = c.id
WHERE c.registered_at IS NULL OR c.registered_at >= ?
