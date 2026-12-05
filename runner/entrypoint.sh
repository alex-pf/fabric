#!/usr/bin/env bash
# Checkout хоста может быть 0750/0640 и принадлежать factory, а не UID 10000.
# Root читает закрытый checkout; установку в том данных выполняет hermes.
set -euo pipefail
src=/opt/fabric/runner
stage=/run/fabric-entrypoint
install -d -m 755 "$stage"
for asset in provision.sh register_watchdog.py watchdog.py handoff.py design.py \
             design-profile/config.yaml skills/detailed-design/SKILL.md templates/g1/fabric-design.yml; do
  install -D -m 644 "$src/$asset" "$stage/$asset"
done
# Миграция только известных объектов старой установки, без рекурсивного chown.
python3 -IS "$src/legacy_ownership.py" /opt/data
export HOME=/opt/data HERMES_HOME=/opt/data
exec /command/s6-setuidgid hermes bash "$stage/provision.sh"
