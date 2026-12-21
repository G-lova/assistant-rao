#!/usr/bin/env bash
# Общие функции скриптов scripts/ops: вызов API сервиса анализа и ожидание задачи Celery.
#
# Переменные окружения (задаются при запуске, в файлы не записываются):
#   RAO_API_URL  — адрес API, например https://<хост>  (без завершающего /)
#   RAO_API_KEY  — ключ X-API-Key
#   RAO_ENV      — окружение внешней системы для заголовка X-API-Database: prod / stage / dev
# Нужны curl и jq.

set -euo pipefail

: "${RAO_API_URL:?задайте RAO_API_URL}"
: "${RAO_API_KEY:?задайте RAO_API_KEY}"
: "${RAO_ENV:?задайте RAO_ENV (prod / stage / dev)}"
command -v jq >/dev/null || { echo "нужен jq" >&2; exit 1; }

POLL_SEC="${POLL_SEC:-30}"

# api_post <путь> <json> — POST к /risk-monitoring/<путь>, печатает ответ; при HTTP ≥ 400 — выход с ошибкой.
api_post() {
  local path="$1" body="$2" out code
  out=$(curl -sS -w '\n%{http_code}' -X POST "${RAO_API_URL}/risk-monitoring/${path}" \
        -H "X-API-Key: ${RAO_API_KEY}" -H "X-API-Database: ${RAO_ENV}" \
        -H 'Content-Type: application/json' --data-raw "$body")
  code="${out##*$'\n'}"; out="${out%$'\n'*}"
  if [ "$code" -ge 400 ]; then
    echo "HTTP $code: $out" >&2; return 1
  fi
  echo "$out"
}

# wait_task <task_id> — опрашивает GET /task/{id} раз в POLL_SEC, печатает result; при failed — выход с ошибкой.
wait_task() {
  local id="$1" resp st
  while :; do
    resp=$(curl -sS "${RAO_API_URL}/task/${id}" -H "X-API-Key: ${RAO_API_KEY}")
    st=$(echo "$resp" | jq -r '.status')
    case "$st" in
      completed) echo "$resp" | jq '.result'; return 0 ;;
      failed)    echo "Задача $id завершилась ошибкой: $(echo "$resp" | jq -r '.error')" >&2; return 1 ;;
      *)         echo "  $(date +%H:%M:%S) задача $id: $st" >&2; sleep "$POLL_SEC" ;;
    esac
  done
}
