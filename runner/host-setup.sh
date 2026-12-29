#!/usr/bin/env bash
# Серверная часть Fabric: шлюз моделей (SSH) и приёмник вебхука доски. Запускать от root на своём сервере.
#   host-setup.sh gateway DEPLOY_PUB GIGACHAT_KEY_FILE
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
gateway)
  read -r type key _ < "$2"
  [[ $type == ssh-ed25519 && $key =~ ^[A-Za-z0-9+/]+={0,2}$ ]] || { echo 'нужен публичный ключ ed25519' >&2; exit 2; }
  id fabric-gw >/dev/null 2>&1 || useradd --system --user-group --home-dir /var/lib/fabric-gw --no-create-home --shell /bin/sh fabric-gw
  install -d -o root -g root -m 755 /var/lib/fabric-gw /var/lib/fabric-gw/.ssh
  install -m 755 "$here/gateway_host.py" /opt/fabric-host/
  install -m 600 "$3" "$secrets/gigachat"
  printf 'restrict,command="/usr/bin/python3 -Es /opt/fabric-host/gateway_host.py connect" ssh-ed25519 %s fabric\n' "$key" \
    > /var/lib/fabric-gw/.ssh/authorized_keys
  chmod 644 /var/lib/fabric-gw/.ssh/authorized_keys
  cat > /etc/systemd/system/fabric-gateway.service <<UNIT
[Unit]
Description=Fabric model gateway (Claude and GigaChat, text only)
After=network-online.target
Wants=network-online.target

[Service]
# root нужен только ради входа Claude в /root/.claude; у модели нет ни инструментов, ни доступа к файлам.
ExecStart=/usr/bin/python3 -Es /opt/fabric-host/gateway_host.py serve
Group=fabric-gw
RuntimeDirectory=fabric-gateway
RuntimeDirectoryMode=0750
StateDirectory=fabric-gateway
LoadCredential=gigachat:$secrets/gigachat
ReadWritePaths=/root/.claude -/root/.claude.json -/var/lib/claude-task
$hardening

[Install]
WantedBy=multi-user.target
UNIT
  unit=fabric-gateway
  ;;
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
*) sed -n 2,7p "$0"; exit 2 ;;
esac
systemctl daemon-reload
systemctl enable --quiet "$unit"
systemctl restart "$unit"
systemctl is-active "$unit"
