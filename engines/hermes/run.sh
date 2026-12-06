#!/usr/bin/env bash
# Адаптер Hermes: один неинтерактивный прогон агента по контракту engines/README.md.
set -uo pipefail
: "${FABRIC_PROMPT_FILE:?}" "${FABRIC_WORKDIR:?}" "${FABRIC_MODEL:?}" "${FABRIC_TIMEOUT_SEC:?}"
provider="${FABRIC_PROVIDER:-}"

# Нейтральные LLM_API_KEY / LLM_BASE_URL → переменные провайдера Hermes. Ключ не попадает в аргументы.
case "$provider" in
  kimi-coding|kimi-coding-cn) key_var=KIMI_API_KEY;       url_var=KIMI_BASE_URL ;;
  openrouter)                 key_var=OPENROUTER_API_KEY; url_var=OPENROUTER_BASE_URL ;;
  anthropic)                  key_var=ANTHROPIC_API_KEY;  url_var=ANTHROPIC_BASE_URL ;;
  openai)                     key_var=OPENAI_API_KEY;     url_var=OPENAI_BASE_URL ;;
  *) echo "hermes: провайдер '${provider:-<не задан>}' не поддержан адаптером (см. engines/hermes/README.md)" >&2; exit 2 ;;
esac
if [ -n "${LLM_API_KEY:-}" ]; then export "$key_var=$LLM_API_KEY"; fi
if [ -n "${LLM_BASE_URL:-}" ]; then export "$url_var=$LLM_BASE_URL"; fi
unset LLM_API_KEY LLM_BASE_URL

export HERMES_HOME="${HERMES_HOME:-${RUNNER_TEMP:-/tmp}/fabric-hermes-home}"
mkdir -p "$HERMES_HOME"
# Агент получает предупреждение о завершении до жёсткого таймаута.
budget=$(( FABRIC_TIMEOUT_SEC > 120 ? FABRIC_TIMEOUT_SEC - 60 : FABRIC_TIMEOUT_SEC ))
args=(chat --query-file "$FABRIC_PROMPT_FILE" --oneshot --yolo --ignore-user-config
      --provider "$provider" -m "$FABRIC_MODEL" --in "$FABRIC_WORKDIR" --run-budget "$budget")
if [ -n "${FABRIC_REASONING:-}" ]; then args+=(--reasoning "$FABRIC_REASONING"); fi

timeout --kill-after=30 "$FABRIC_TIMEOUT_SEC" hermes "${args[@]}"
code=$?
case $code in
  0) exit 0 ;;
  124|137) exit 124 ;;
  *) exit "$code" ;;   # квоту по журналу распознаёт runner/engine.py
esac
