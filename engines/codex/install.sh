#!/usr/bin/env bash
# Ставит Codex CLI закреплённой версии из npm. Повторный запуск безопасен.
set -euo pipefail
CODEX_VERSION=0.174.0
PREFIX="${RUNNER_TOOL_CACHE:-$HOME/.cache}/fabric-codex/$CODEX_VERSION"
if ! "$PREFIX/bin/codex" --version 2>/dev/null | grep -qx "codex-cli $CODEX_VERSION"; then
  npm install --global --prefix "$PREFIX" --no-audit --no-fund "@openai/codex@$CODEX_VERSION"
fi
[ -z "${GITHUB_PATH:-}" ] || echo "$PREFIX/bin" >> "$GITHUB_PATH"
"$PREFIX/bin/codex" --version
