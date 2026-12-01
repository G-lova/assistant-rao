-- 017: срезы оценки закупок и организаций на дату (этап 1 «анализа на дату», 30.11.2026).
-- Срез — балл, зона, стадия, коды рисков на дату данных (as_of); пишется сервисом при сохранении результата в
-- ai_rm_results, если отличается от последнего среза объекта (risk_monitoring/snapshots.py). Только внутренняя БД:
-- внешняя система не меняется. Без этой таблицы сервис работает как раньше, просто не копит срезы.
-- Все операторы идемпотентны.

CREATE TABLE IF NOT EXISTS rm_snapshots (
    id           BIGSERIAL PRIMARY KEY,
    env          TEXT NOT NULL,
    kind         TEXT NOT NULL,                 -- contract | organisation
    external_id  BIGINT NOT NULL,               -- risk_monitoring_contracts.id | risk_monitoring_organisations.id
    as_of        DATE NOT NULL,                 -- дата состояния (последнее учтённое событие ЕИС / дата пересчёта)
    source       TEXT NOT NULL,                 -- analysis | decisions | decay | seed
    score        NUMERIC(5, 1),
    zone         TEXT,
    data         JSONB NOT NULL,                -- срез целиком (стадия, коды рисков, Псвод, версия метода …)
    recorded_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
-- последний срез объекта и ряд по датам
CREATE INDEX IF NOT EXISTS ix_rm_snapshots_obj ON rm_snapshots (env, kind, external_id, as_of, recorded_at);
-- срезы за период (сводки, динамика по множеству объектов)
CREATE INDEX IF NOT EXISTS ix_rm_snapshots_asof ON rm_snapshots (env, kind, as_of);
