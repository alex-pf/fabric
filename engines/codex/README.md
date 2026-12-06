# Адаптер `codex`

[Codex CLI](https://github.com/openai/codex) от OpenAI.

- **Версия:** `@openai/codex@0.174.0` из npm, ставится в tool cache runner.
- **Запуск:** `codex exec --model … --cd <workdir> --ephemeral --skip-git-repo-check --ignore-user-config --dangerously-bypass-approvals-and-sandbox -` с промптом в stdin. Встроенная песочница Codex отключена: изоляцией служит одноразовый runner, токенов GitHub в окружении нет. Песочница `workspace-write` закрывает сеть, а агенту нужна сеть для зависимостей продукта.
- **Аутентификация** (`CODEX_HOME` во временном каталоге):
  - подписка — секрет `CODEX_AUTH_JSON` с содержимым `~/.codex/auth.json` после `codex login` на доверенной машине; записывается с режимом `0600`;
  - API — `LLM_API_KEY`, передаётся в `codex login --with-api-key` через stdin;
  - `LLM_BASE_URL` → `OPENAI_BASE_URL`.
- **Уровень рассуждений:** `engine.reasoning` → `-c model_reasoning_effort="…"`.
- **Квота:** по маркерам журнала в `runner/engine.py`.
- **Статус:** установка проверяется в CI (`engines-smoke`). Живой прогон и переключение g1 на Codex — #57.
