#!/usr/bin/env bash
# Выполняется от UID раннера. Не копировать из профиля диспетчера ничего, кроме config.yaml.
set -euo pipefail
src=$(dirname "$0")
DATA=${HERMES_HOME:-/opt/data}
install -d -m 750 "$DATA/scripts"
install -m 750 "$src/watchdog.py" "$DATA/scripts/watchdog.py"
install -m 640 "$src/handoff.py" "$src/design.py" "$DATA/scripts/"
for asset in design-profile/config.yaml skills/detailed-design/SKILL.md templates/g1/fabric-design.yml; do
  install -D -m 644 "$src/$asset" "$DATA/scripts/$asset"
done
profile="$DATA/profiles/developer"
install -d -m 700 "$profile"
if [[ ! -e "$profile/config.yaml" && -f "$DATA/config.yaml" ]]; then
  install -m 600 "$DATA/config.yaml" "$profile/config.yaml"
fi
python3 "$src/register_watchdog.py" "$DATA/cron/jobs.json"
exec hermes gateway run
