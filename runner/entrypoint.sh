#!/usr/bin/env bash
# Точка входа контейнера fabric-runner.
# 1. Копирует watchdog из репозитория (ro-маунт) в ~/.hermes/scripts/ (rw-том) —
#    hermes cron --script принимает скрипты только из ~/.hermes/scripts/.
# 2. Регистрирует script-only cron поллинга доски (идемпотентно: проверка по имени).
# 3. Запускает gateway (cron-исполнитель живёт внутри него).

set -euo pipefail

DATA=/opt/data
mkdir -p "$DATA/scripts"
cp /opt/fabric/runner/{watchdog,handoff,design}.py "$DATA/scripts/"
for asset in design-profile/config.yaml skills/detailed-design/SKILL.md templates/g1/fabric-design.yml; do
  install -D -m 644 "/opt/fabric/runner/$asset" "$DATA/scripts/$asset"
done
profile="$DATA/profiles/developer"
install -d -m 700 "$profile"
# Стартовая конфигурация только из этого раннера; дальнейшие настройки независимы.
if [[ ! -e "$profile/config.yaml" && -f "$DATA/config.yaml" ]]; then
  install -m 600 "$DATA/config.yaml" "$profile/config.yaml"
fi

# Регистрация cron, только если job с таким именем ещё не существует.
if ! hermes cron list 2>/dev/null | grep -q "fabric-board-watchdog"; then
  hermes cron create "*/3 * * * *" \
    --name "fabric-board-watchdog" \
    --script watchdog.py \
    --no-agent \
    --deliver local || true
fi

exec hermes gateway run
