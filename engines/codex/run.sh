#!/usr/bin/env bash
# Адаптер Codex CLI: один неинтерактивный прогон `codex exec` по контракту engines/README.md.
set -uo pipefail
: "${FABRIC_PROMPT_FILE:?}" "${FABRIC_WORKDIR:?}" "${FABRIC_MODEL:?}" "${FABRIC_TIMEOUT_SEC:?}"

export CODEX_HOME="${CODEX_HOME:-${RUNNER_TEMP:-/tmp}/fabric-codex-home}"
mkdir -p "$CODEX_HOME" && chmod 700 "$CODEX_HOME"
# Подписка: содержимое auth.json из секрета CODEX_AUTH_JSON. Иначе — API-ключ из LLM_API_KEY.
if [ -n "${CODEX_AUTH_JSON:-}" ]; then
  (umask 077 && printf '%s' "$CODEX_AUTH_JSON" > "$CODEX_HOME/auth.json")
elif [ -n "${LLM_API_KEY:-}" ]; then
  printf '%s' "$LLM_API_KEY" | codex login --with-api-key >/dev/null || exit 2
else
  echo "codex: нет учётных данных (CODEX_AUTH_JSON или LLM_API_KEY)" >&2; exit 2
fi
unset CODEX_AUTH_JSON LLM_API_KEY
if [ -n "${LLM_BASE_URL:-}" ]; then export OPENAI_BASE_URL="$LLM_BASE_URL"; fi
unset LLM_BASE_URL

args=(exec --model "$FABRIC_MODEL" --cd "$FABRIC_WORKDIR" --ephemeral --skip-git-repo-check
      --ignore-user-config --color never
      # Изоляция — сам одноразовый GitHub-hosted runner; токенов GitHub в окружении нет (engine.py).
      --dangerously-bypass-approvals-and-sandbox)
if [ -n "${FABRIC_REASONING:-}" ]; then args+=(-c "model_reasoning_effort=\"$FABRIC_REASONING\""); fi

timeout --kill-after=30 "$FABRIC_TIMEOUT_SEC" codex "${args[@]}" - < "$FABRIC_PROMPT_FILE"
code=$?
case $code in
  0) exit 0 ;;
  124|137) exit 124 ;;
  *) exit "$code" ;;
esac
