# Адаптер `hermes`

[Hermes Agent](https://github.com/NousResearch/hermes-agent) — мультипровайдерный агент. Он работает на VPS-раннере, теперь же запускается в Actions.

- **Версия:** v0.23.6, коммит `a6d60eda`. `install.sh` скачивает официальный `scripts/install.sh` именно этого коммита, сверяет SHA-256 и ставит Hermes нативно на runner, без Chromium и computer-use. Docker-образ не используется: агенту нужен тулчейн продукта из `setup` (Flutter и т. п.), установленный на том же runner.
- **Запуск:** `hermes chat --query-file … --oneshot --yolo --ignore-user-config --provider … -m … --in <workdir> --run-budget <таймаут − 60 с>`. Hermes предупреждает агента о скором завершении, а `timeout` обрывает прогон по `FABRIC_TIMEOUT_SEC`.
- **Провайдеры и ключи:** `LLM_API_KEY` и `LLM_BASE_URL` переводятся в переменные провайдера Hermes:

  | `engine.provider` | Ключ | Адрес |
  |---|---|---|
  | `kimi-coding`, `kimi-coding-cn` | `KIMI_API_KEY` | `KIMI_BASE_URL` |
  | `openrouter` | `OPENROUTER_API_KEY` | `OPENROUTER_BASE_URL` |
  | `anthropic` | `ANTHROPIC_API_KEY` | `ANTHROPIC_BASE_URL` |
  | `openai` | `OPENAI_API_KEY` | `OPENAI_BASE_URL` |

  Другой провайдер — ошибка с кодом 2, без запуска CLI. Добавить провайдера — строка в `case` в `run.sh`.
- **Квота:** Hermes не выделяет отдельный код выхода. Исход `quota` определяет `runner/engine.py` по маркерам в журнале (`429`, `rate limit`, `usage limit`); набор тот же, что у watchdog (ADR-0003).
- **Ограничения:** `HERMES_HOME` — каталог по умолчанию (`~/.hermes`) одноразового runner. Память и сессии между прогонами не сохраняются, и это намеренно: состояние задачи живёт в ветке и issue. Пользовательский `config.yaml` игнорируется (`--ignore-user-config`).
