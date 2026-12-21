#!/usr/bin/env bash
# Шаг 3 разбора реестра замечаний (21.12.2026): пересчёт карточек и профилей организаций после исправлений.
#
# Охваты: ctr017 — карточки с риском CTR-017 (просрочка по дате размещения сведений); customer_mismatch — карточки,
# привязанные к организации с другим ИНН заказчика, и профили этих организаций. Запускать после
# rm_1221_reparse_executions.sh. Сначала dry_run (сколько карточек и организаций), затем пересчёт цепочкой порций.
# Пересчёт — по готовым результатам файлов и XML, без их повторного анализа; резюме пишет модель.
#
# Запуск:
#   RAO_API_URL=https://<хост> RAO_API_KEY=<ключ> RAO_ENV=prod ./scripts/ops/rm_1221_recalc.sh
# Переменные:
#   FORCE=1 (по умолчанию) — force: пересчитать и карточки с прежними входными данными (нужен режим отладки,
#           RISK_MONITORING_DEBUG = True в configs/settings.py); FORCE=0 — только изменившиеся.
#   SCOPES='"ctr017","customer_mismatch"' — охваты (JSON-строки через запятую); "all" — все карточки с баллом.
#   NO_LLM=1 — резюме по шаблону, быстрее.  YES=1 — без подтверждения.  WAIT=0 — не ждать конца цепочки.

set -euo pipefail
. "$(dirname "$0")/rm_common.sh"

FORCE_JSON=$([ "${FORCE:-1}" = "1" ] && echo true || echo false)
LLM_JSON=$([ "${NO_LLM:-0}" = "1" ] && echo false || echo true)
SCOPES="${SCOPES:-\"ctr017\",\"customer_mismatch\"}"
body() { echo "{\"scopes\": [${SCOPES}], \"force\": ${FORCE_JSON}, \"use_llm\": ${LLM_JSON}, \"dry_run\": $1}"; }

echo "[$RAO_ENV] 1/2 отбор (dry_run): охваты [${SCOPES}]"
tid=$(api_post "contracts/recalc" "$(body true)" | jq -r '.task_id')
dry=$(wait_task "$tid")
echo "$dry" | jq '{by_scope, contracts, organisations, portions, force}'

if [ "$(echo "$dry" | jq '.contracts')" = "0" ] && [ "$(echo "$dry" | jq '.organisations')" = "0" ]; then
  echo "Пересчитывать нечего."; exit 0
fi
if [ "${YES:-0}" != "1" ]; then
  read -r -p "Пересчитать (force=${FORCE_JSON})? [y/N] " a
  [ "$a" = "y" ] || { echo "Отменено."; exit 0; }
fi

echo "[$RAO_ENV] 2/2 пересчёт"
tid=$(api_post "contracts/recalc" "$(body false)" | jq -r '.task_id')
res=$(wait_task "$tid")
echo "$res" | jq '{status, contracts, organisations, portions, last_task}'
# порции цепочки ждём по очереди: если одна упала, следующие не запустятся и останутся pending
if [ "${WAIT:-1}" = "1" ]; then
  n=0; total=$(echo "$res" | jq '.tasks | length')
  for t in $(echo "$res" | jq -r '.tasks[]?'); do
    n=$((n + 1)); echo "Задача цепочки $n/$total: $t"
    wait_task "$t" | jq -c 'if type == "object" then (.summary // {status}) else . end'
  done
fi
