-- 018: заявки итоговых протоколов и уклонившиеся участники (признаки сговора на торгах, 10.12.2026).
-- Строка — заявка открытого итогового протокола (kind = bid: номер, цена, место, допуск — без ИНН участника, его в
-- открытом протоколе нет) или участник, признанный уклонившимся (kind = evasion: ИНН из протокола уклонения).
-- Пишется сервисом при анализе XML (risk_monitoring/collusion.py) и задачей догрузки прошлых протоколов. Только
-- внутренняя БД: внешняя система не меняется. Без таблицы сервис работает как раньше, признаки не считаются.
-- Все операторы идемпотентны.

CREATE TABLE IF NOT EXISTS rm_bids (
    id               BIGSERIAL PRIMARY KEY,
    env              TEXT NOT NULL,
    xml_id           BIGINT NOT NULL,           -- risk_monitoring_eis_xml_sources.id
    card_id          BIGINT,                    -- risk_monitoring_contracts.id (закупка)
    xml_tag          TEXT NOT NULL,
    protocol_at      DATE,
    kind             TEXT NOT NULL,             -- bid | evasion
    auction          BOOLEAN,
    app_number       TEXT,
    price            NUMERIC(20, 2),
    last_offer       NUMERIC(20, 2),
    admitted         BOOLEAN,
    rating           INTEGER,
    reject           TEXT,
    participant_inn  TEXT,                      -- evasion; bid — только из протокола с участниками (…FinalPart)
    recorded_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_rm_bids_card ON rm_bids (env, card_id);
CREATE INDEX IF NOT EXISTS ix_rm_bids_xml ON rm_bids (env, xml_id);
CREATE INDEX IF NOT EXISTS ix_rm_bids_inn ON rm_bids (env, participant_inn) WHERE participant_inn IS NOT NULL;
