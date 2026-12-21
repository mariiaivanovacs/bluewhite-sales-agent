#!/usr/bin/env bash
# Управление стендом на сервере, из папки проекта:
#   deploy/stand.sh init     создать случайные внутренние секреты, которых ещё нет (на экран не выводятся)
#   deploy/stand.sh up       собрать и запустить
#   deploy/stand.sh kb       загрузить базу знаний со стандартного ввода, если она пустая
#   deploy/stand.sh docs     загрузить документы агентства из kb/bluewhite, которых ещё нет
#   deploy/stand.sh n8n      поставить сценарии n8n
#   deploy/stand.sh check    состояние и ошибки
#   deploy/stand.sh stop     выключить, данные остаются
#   deploy/stand.sh expire   выключить, если прошла дата STAND_UNTIL (запускает cron)
set -euo pipefail
cd "$(dirname "$0")/.."
export COMPOSE_FILE=docker-compose.yml:docker-compose.shared-host.yml
export COMPOSE_PROFILES=manager,localmail
export COMPOSE_ENV_FILES=.env,stand.conf
[ -f stand.conf ] || { echo "Нет stand.conf, образец: deploy/stand.conf.example" >&2; exit 1; }
value() { sed -n "s/^$1=//p" "$2" 2>/dev/null | tail -1; }

case "${1:-}" in
init)
  umask 077; touch .env; chmod 600 .env
  for k in DB_PASSWORD N8N_WEBHOOK_SECRET N8N_ENCRYPTION_KEY; do
    if [ -n "$(value $k .env)" ]; then echo "$k уже есть"; else printf '%s=%s\n' "$k" "$(openssl rand -hex 24)" >> .env; echo "$k создан"; fi
  done
  ;;
up)
  for k in OPENAI_API_KEY TELEGRAM_BOT_TOKEN MANAGER_BOT_TOKEN ADMIN_PASSWORD MANAGER_PASSWORD; do
    [ -n "$(value $k .env)" ] || { echo "Нет значения $k. Ничего не запускаю." >&2; exit 1; }
  done
  docker compose build -q
  docker compose up -d
  docker compose ps --format 'table {{.Service}}\t{{.Status}}'
  ;;
kb)
  q() { docker compose exec -T db psql -U bw -d bw -qAt -v ON_ERROR_STOP=1 "$@"; }
  n=$(q -c 'select count(*) from kb_chunks' </dev/null)
  if [ "$n" -gt 0 ]; then echo "В базе знаний уже $n кусков, ничего не меняю."; exit 0; fi
  q --single-transaction >/dev/null
  echo "Загружено кусков: $(q -c 'select count(*) from kb_chunks' </dev/null)"
  ;;
docs) docker compose exec -T api uv run --no-sync python scripts/kb_load_docs.py </dev/null ;;
n8n) sh scripts/setup_n8n.sh ;;
check)
  docker compose ps --format 'table {{.Service}}\t{{.Status}}\t{{.Ports}}'
  curl -sf -m 10 "http://127.0.0.1:$( (value API_PORT stand.conf | grep .) || echo 8160)/health"; echo
  docker compose logs --since 15m 2>&1 | grep -iE "error|traceback" | tail -20 || echo "ошибок за 15 минут нет"
  ;;
stop) docker compose stop ;;
expire)
  until=$(value STAND_UNTIL stand.conf)
  [[ $until =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || { echo "STAND_UNTIL не задана" >&2; exit 1; }
  if [[ $(date +%F) > $until ]]; then
    [ -z "$(docker compose ps -q)" ] || { docker compose stop; echo "$(date -Iseconds) стенд выключен, срок $until"; }
  fi
  ;;
*) sed -n '2,10p' "$0"; exit 2 ;;
esac
