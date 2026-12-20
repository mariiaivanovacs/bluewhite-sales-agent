#!/bin/sh
# Ставит сценарии в n8n (CRM и календарь): пустая запись «HubSpot App Token (BW)» (только если её ещё нет) + сценарий + включение.
# Настоящий токен HubSpot Мария вставляет сама в n8n (Credentials), сюда он не попадает.
# Запуск из корня проекта: sh scripts/setup_n8n.sh
set -eu
DC="docker compose"
if ! $DC exec -T n8n n8n export:credentials --id=bwHubspotToken01 --output=/tmp/c.json >/dev/null 2>&1; then
  $DC exec -T n8n sh -c 'cat > /tmp/cred.json <<J
[{"id":"bwHubspotToken01","name":"HubSpot App Token (BW)","type":"hubspotAppToken","data":{"appToken":"placeholder-set-in-n8n-ui"}}]
J
n8n import:credentials --input=/tmp/cred.json && rm /tmp/cred.json'
fi
for wf in crm_sync:bwCrmSync0000001 calendar:bwCalendar000001; do
  $DC exec -T n8n n8n import:workflow --input=/workflows/${wf%%:*}.json
  $DC exec -T n8n n8n publish:workflow --id=${wf##*:}
done
$DC restart n8n
echo "n8n: сценарии включены: /webhook/bw-crm (HubSpot), /webhook/bw-calendar (Cal.com)"
