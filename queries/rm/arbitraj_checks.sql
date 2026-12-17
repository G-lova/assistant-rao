-- Проверки КАД по ИНН (arbitraj_checks, 17.12.2026): последняя по каждому ИНН — когда проверено, статус и период.
-- Без проверки блок «Арбитраж» не показывается: «дел нет» и «не проверяли» различаются.
-- Биндинги: нет.
SELECT ch.inn,
       ch.status,
       ch.error_code,
       ch.finished_at,
       JSON_UNQUOTE(JSON_EXTRACT(ch.parameters, '$.from')) AS period_from,
       JSON_UNQUOTE(JSON_EXTRACT(ch.parameters, '$.to')) AS period_to
FROM arbitraj_checks ch
JOIN (SELECT inn, MAX(created_at) AS last_at FROM arbitraj_checks GROUP BY inn) m
  ON m.inn = ch.inn AND m.last_at = ch.created_at
