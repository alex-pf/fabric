#!/usr/bin/env bash
# Приёмник вебхука доски. Запускать от root на своём сервере.
#   host-setup.sh webhook LISTEN_ADDR:PORT BOARDS_JSON GITHUB_TOKEN_FILE
# Повторный запуск обновляет код и настройки. Секрет вебхука создаётся один раз и не печатается.
# Публичный HTTPS-адрес приёмника (только POST /github) добавляет владелец в свой прокси.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
[[ $EUID == 0 ]] || { echo 'нужен root' >&2; exit 2; }
secrets=/etc/fabric/credentials
install -d -m 755 /etc/fabric /opt/fabric-host
install -d -m 700 "$secrets"
hardening='NoNewPrivileges=yes
ProtectSystem=strict
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes
Restart=on-failure
RestartSec=5'

case "${1:-}" in
webhook)
  python3 -c 'import json,sys; b=json.loads(sys.argv[1]); assert b and all(isinstance(v,str) for v in b.values())' "$3"
  [[ $2 =~ ^[0-9.]+:[0-9]+$ && $3 != *\'* ]] || exit 2
  install -m 755 "$here/webhook.py" /opt/fabric-host/
  install -m 600 "$4" "$secrets/github_token"
  [[ -s $secrets/webhook_secret ]] || (umask 077; python3 -c 'import secrets; print(secrets.token_hex(32))' > "$secrets/webhook_secret")
  cat > /etc/systemd/system/fabric-webhook.service <<UNIT
[Unit]
Description=Fabric board webhook receiver
After=network-online.target docker.service
Wants=network-online.target

[Service]
ExecStart=/usr/bin/python3 -Es /opt/fabric-host/webhook.py
DynamicUser=yes
Environment=LISTEN=$2
Environment='BOARDS=$3'
LoadCredential=webhook_secret:$secrets/webhook_secret
LoadCredential=github_token:$secrets/github_token
ProtectHome=yes
CapabilityBoundingSet=
MemoryMax=128M
$hardening

[Install]
WantedBy=multi-user.target
UNIT
  unit=fabric-webhook
  ;;
*) sed -n 2,6p "$0"; exit 2 ;;
esac
systemctl daemon-reload
systemctl enable --quiet "$unit"
systemctl restart "$unit"
systemctl is-active "$unit"
