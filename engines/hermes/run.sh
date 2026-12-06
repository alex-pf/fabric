#!/usr/bin/env bash
# Адаптер Hermes: один неинтерактивный прогон агента по контракту engines/README.md.
set -uo pipefail
: "${FABRIC_PROMPT_FILE:?}" "${FABRIC_WORKDIR:?}" "${FABRIC_MODEL:?}" "${FABRIC_TIMEOUT_SEC:?}"
provider="${FABRIC_PROVIDER:-}"

case "$provider" in
  kimi-coding|kimi-coding-cn|openrouter|anthropic|openai) ;;
  *) echo "hermes: провайдер '${provider:-<не задан>}' не поддержан адаптером (см. engines/hermes/README.md)" >&2; exit 2 ;;
esac
# Ход исполняет фоновый gateway Hermes: ключ из env процесса он не видит, нужен пул учётных данных.
# Ключ передаётся через stdin — не в аргументах и не в журнале.
if [ -n "${LLM_API_KEY:-}" ]; then
  printf '%s\n' "$LLM_API_KEY" | hermes auth add "$provider" --type api-key --label fabric >/dev/null 2>&1 \
    || { echo "hermes: не удалось добавить ключ провайдера $provider" >&2; exit 2; }
fi
unset LLM_API_KEY

# Инструменты записи Hermes ограничены рабочей копией продукта.
export HERMES_WRITE_SAFE_ROOT="$FABRIC_WORKDIR"
args=(chat --query-file "$FABRIC_PROMPT_FILE" --oneshot --yolo --ignore-user-config
      --provider "$provider" -m "$FABRIC_MODEL" --in "$FABRIC_WORKDIR")
# Адрес провайдера не секрет. Kimi Code: LLM_BASE_URL=https://api.kimi.com/coding.
if [ -n "${LLM_BASE_URL:-}" ]; then args+=(--base-url "$LLM_BASE_URL"); fi
# --run-budget/--verbose в v0.23.6 отклоняются в неинтерактивном режиме — жёсткий таймаут даёт timeout.
if [ -n "${FABRIC_REASONING:-}" ]; then args+=(--reasoning "$FABRIC_REASONING"); fi

timeout --kill-after=30 "$FABRIC_TIMEOUT_SEC" hermes "${args[@]}"
code=$?
case $code in
  0) exit 0 ;;
  124|137) exit 124 ;;
  *) exit "$code" ;;   # квоту по журналу распознаёт runner/engine.py
esac
