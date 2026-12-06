#!/usr/bin/env bash
# Детерминированный движок для тестов и dry-run пайплайна. Сценарий — через env:
#   FABRIC_FAKE_EXIT     код завершения (default 0)
#   FABRIC_FAKE_OUTPUT   текст в stdout
#   FABRIC_FAKE_FILE     путь (относительно рабочей копии) файла, который «правит» агент
#   FABRIC_FAKE_COMMIT=1 закоммитить изменения
#   FABRIC_FAKE_RESULT   содержимое .fabric-out/result.json (default {"status":"done"})
#   FABRIC_FAKE_ENV_DUMP файл, куда записать имена переменных окружения
#   FABRIC_FAKE_SLEEP    секунд сна (проверка таймаута)
set -euo pipefail
: "${FABRIC_PROMPT_FILE:?}" "${FABRIC_WORKDIR:?}" "${FABRIC_MODEL:?}" "${FABRIC_TIMEOUT_SEC:?}"
cd "$FABRIC_WORKDIR"
[ -z "${FABRIC_FAKE_ENV_DUMP:-}" ] || env | cut -d= -f1 | sort > "$FABRIC_FAKE_ENV_DUMP"
[ -z "${FABRIC_FAKE_SLEEP:-}" ] || sleep "$FABRIC_FAKE_SLEEP"
[ -z "${FABRIC_FAKE_OUTPUT:-}" ] || printf '%s\n' "$FABRIC_FAKE_OUTPUT"
if [ -n "${FABRIC_FAKE_FILE:-}" ]; then
  mkdir -p "$(dirname "$FABRIC_FAKE_FILE")"
  printf 'fake change: %s\n' "$(head -c 200 "$FABRIC_PROMPT_FILE" | tr '\n' ' ')" > "$FABRIC_FAKE_FILE"
fi
if [ "${FABRIC_FAKE_COMMIT:-}" = 1 ]; then
  git add -A -- . ':!.fabric-out'
  git diff --cached --quiet || git commit -qm "feat: fake change"
fi
mkdir -p .fabric-out
default_result='{"status":"done"}'
printf '%s\n' "${FABRIC_FAKE_RESULT:-$default_result}" > .fabric-out/result.json
printf '## Что сделано\n\nfake\n' > .fabric-out/pr.md
exit "${FABRIC_FAKE_EXIT:-0}"
