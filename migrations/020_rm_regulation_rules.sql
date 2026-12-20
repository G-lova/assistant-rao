-- 020: реестр правил нормирования в сфере закупок ЕИС (ст. 19 44-ФЗ, подсистема RPNZ, документы fcsRegulationRules /
-- fcsRegulationRulesInvalid), решение 20.12.2026. Загружаются сервисом сами (как типовые положения, 010), а не
-- внешней системой: документы публичные, берутся токеном физлица по региону и дате.
-- Каждая редакция акта хранится отдельно: закупка сверяется с редакцией, действовавшей на дату извещения.
-- Файлы утверждённых актов (вид 7, при его отсутствии — 6) читаются только у ведомственных перечней (вид акта 7)
-- и нормативных затрат (9), утверждённых заказчиками на мониторинге или их учредителями; текст — общий документ
-- ai_documents, фрагменты для подбора к документу закупки — ai_document_chunks.chunker = 'regulation_rules'.
-- Данные ЕИС общие для всех окружений. Только внутренняя БД. Операторы идемпотентны.

CREATE TABLE IF NOT EXISTS rm_regulation_rules (
    id                 BIGSERIAL PRIMARY KEY,
    registry_num       TEXT NOT NULL,          -- реестровый номер правил
    version            INT  NOT NULL,          -- номер редакции (modification/version; 0 — первая)
    eis_id             BIGINT,
    published_at       TIMESTAMPTZ,
    rules_type         INT,                    -- 1–10 (zfcs_regulationRulesTypeEnum): 7 — требования к товарам, 9 — НЗ
    base_doc           JSONB,                  -- name, number, date, type
    approver_inn       TEXT,
    approver_kpp       TEXT,
    approver_ogrn      TEXT,
    approver_name      TEXT,
    approved_by_government BOOLEAN NOT NULL DEFAULT FALSE,
    approve_for        JSONB,                  -- ["central", "treasury", "budgetary", ...]
    regions            JSONB,
    oktmo              JSONB,
    status             TEXT NOT NULL DEFAULT 'active',   -- active | invalid
    invalid_at         TIMESTAMPTZ,
    invalid_reason     TEXT,
    data               JSONB,
    xml_sha256         TEXT,
    loaded_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (registry_num, version)
);
CREATE INDEX IF NOT EXISTS ix_rm_regulation_rules_approver ON rm_regulation_rules (approver_inn);
CREATE INDEX IF NOT EXISTS ix_rm_regulation_rules_type ON rm_regulation_rules (rules_type);

CREATE TABLE IF NOT EXISTS rm_regulation_rule_files (
    id           BIGSERIAL PRIMARY KEY,
    rule_id      BIGINT NOT NULL REFERENCES rm_regulation_rules(id) ON DELETE CASCADE,
    doc_type     INT,                    -- вид документа ПНЗ: 7 — утверждённые правила, 6 — принятые после обсуждения
    file_name    TEXT,
    description  TEXT,
    url          TEXT NOT NULL,
    content_uid  TEXT,                   -- одинаковый файл в разных редакциях читается один раз
    document_id  BIGINT REFERENCES ai_documents(id),
    status       TEXT,                   -- done | failed | no_text
    error        TEXT,
    UNIQUE (rule_id, url)
);
CREATE INDEX IF NOT EXISTS ix_rm_regulation_files_uid ON rm_regulation_rule_files (content_uid);
