-- 019: выписки ЕГРЮЛ, запрошенные через API внешней системы (risk_monitoring/egrul.py, 10.12.2026).
-- Строка — последняя выписка по ИНН юрлица в окружении: номер записи во внешней системе (egrul_extracts.id),
-- разобранный профиль (руководитель, учредители, адрес, статус) и ошибка последнего запроса. По таблице сервис
-- решает, нужен ли новый запрос (раз в EGRUL_REFRESH_DAYS), и строит связи участников в профиле организации.
-- Только внутренняя БД. Создаётся сервисом при первой записи. Операторы идемпотентны.

CREATE TABLE IF NOT EXISTS rm_egrul (
    env            TEXT NOT NULL,
    inn            TEXT NOT NULL,
    extract_id     BIGINT,                 -- egrul_extracts.id внешней системы; NULL — выписку получить не удалось
    sha256         TEXT,
    name           TEXT,
    profile        JSONB,                  -- egrul.parse_extract
    error          TEXT,                   -- ошибка последнего запроса (404 — не найдено и т. п.)
    requested_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (env, inn)
);
