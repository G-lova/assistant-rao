#!/usr/bin/env bash
# Шаг 2 разбора реестра замечаний (21.12.2026): пересборка фактов сведений об исполнении контрактов без модели.
#
# Дописывает в ai_analysis.facts уже загруженных XML (contractProcedure, ЦРК) даты подписания документов о приёмке —
# без них просрочка CTR-017 не считается. Сначала прогон без записи (счётчики), затем с записью.
# Идемпотентно: повторный запуск даёт updated = 0.
#
# Запуск:
#   RAO_API_URL=https://<хост> RAO_API_KEY=<ключ> RAO_ENV=stage ./scripts/ops/rm_1221_reparse_executions.sh [ГГГГ-ММ-ДД]
#   Дата — начало периода (по умолчанию 2025-01-01). YES=1 — не спрашивать подтверждение перед записью.

set -euo pipefail
. "$(dirname "$0")/rm_common.sh"

SINCE="${1:-2025-01-01}"

echo "[$RAO_ENV] 1/2 подсчёт без записи (push=false), с $SINCE"
tid=$(api_post "xml/reparse-facts" "{\"kind\": \"executions\", \"since\": \"$SINCE\", \"push\": false}" | jq -r '.task_id')
dry=$(wait_task "$tid")
echo "$dry"

if [ "$(echo "$dry" | jq '.updated')" = "0" ]; then
  echo "Менять нечего — факты уже пересобраны."; exit 0
fi
if [ "${YES:-0}" != "1" ]; then
  read -r -p "Записать изменения ($(echo "$dry" | jq '.updated') XML)? [y/N] " a
  [ "$a" = "y" ] || { echo "Отменено."; exit 0; }
fi

echo "[$RAO_ENV] 2/2 запись (push=true)"
tid=$(api_post "xml/reparse-facts" "{\"kind\": \"executions\", \"since\": \"$SINCE\", \"push\": true}" | jq -r '.task_id')
wait_task "$tid"
