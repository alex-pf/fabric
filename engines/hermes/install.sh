#!/usr/bin/env bash
# Ставит Hermes Agent закреплённой версии на ubuntu-runner. Повторный запуск безопасен.
set -euo pipefail
HERMES_COMMIT=a6d60eda2aa6d0bf59189a79647ca8e35600a141   # v0.23.6
INSTALLER_SHA256=8d965a522cc93defb2690c3928591fb0a2a8b85e8ed727efe385cf868a89068a
TOOLS="${RUNNER_TOOL_CACHE:-$HOME/.cache}/fabric-hermes"
# HERMES_HOME по умолчанию (~/.hermes): установка и запуск должны видеть один и тот же каталог.
BIN_DIR="$HOME/.local/bin"

if [ -x "$BIN_DIR/hermes" ] && "$BIN_DIR/hermes" --version 2>/dev/null | grep -q "upstream ${HERMES_COMMIT:0:8}"; then
  echo "hermes уже установлен: $("$BIN_DIR/hermes" --version | head -1)"
else
  mkdir -p "$TOOLS"
  installer="$TOOLS/install-${HERMES_COMMIT:0:8}.sh"
  curl -fsSL --retry 3 -o "$installer" \
    "https://raw.githubusercontent.com/NousResearch/hermes-agent/$HERMES_COMMIT/scripts/install.sh"
  echo "$INSTALLER_SHA256  $installer" | sha256sum -c --quiet -
  bash "$installer" --commit "$HERMES_COMMIT" --non-interactive --skip-browser --skip-computer-use
fi
command -v hermes >/dev/null 2>&1 || [ -z "${GITHUB_PATH:-}" ] || echo "$BIN_DIR" >> "$GITHUB_PATH"
"$BIN_DIR/hermes" --version | head -1
