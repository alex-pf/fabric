# Адаптер `hermes`

[Hermes Agent](https://github.com/NousResearch/hermes-agent) — мультипровайдерный агент. Он работает на VPS-раннере, теперь же запускается в Actions.

- **Версия:** v0.23.6, коммит `a6d60eda`. `install.sh` скачивает официальный `scripts/install.sh` именно этого коммита, сверяет SHA-256 и ставит Hermes нативно на runner, без Chromium и computer-use. Docker-образ не используется: агенту нужен тулчейн продукта из `setup` (Flutter и т. п.), установленный на том же runner.
- **Запуск:** `hermes chat --query-file … --oneshot --yolo --ignore-user-config --provider … -m … --in <workdir>`. Прогон по `FABRIC_TIMEOUT_SEC` обрывает `timeout`: флаги `--run-budget` и `--verbose` в v0.23.6 в неинтерактивном режиме отклоняются с кодом 2. Запись файлов инструментами Hermes ограничена рабочей копией (`HERMES_WRITE_SAFE_ROOT`).
- **Провайдеры и ключи:** `engine.provider` — один из `kimi-coding`, `kimi-coding-cn`, `openrouter`, `anthropic`, `openai`; другой даёт ошибку с кодом 2 без запуска CLI.
  - Hermes исполняет ход в фоновом gateway, и ключ из env процесса тот не видит. Поэтому адаптер кладёт `LLM_API_KEY` в пул учётных данных: `hermes auth add <provider> --type api-key`, ключ через stdin.
  - `LLM_BASE_URL` передаётся флагом `--base-url` — адрес не секрет. **Kimi Code:** без пользовательского конфига Hermes ходит на `api.moonshot.ai`, а для ключей `sk-kimi-…` нужен `LLM_BASE_URL=https://api.kimi.com/coding` (иначе 401).
  - Проверено вживую 2026-12-06: Hermes v0.23.6, `kimi-coding/kimi-k2-thinking`, задача «создать файл и `result.json`» — 147 с, из них около минуты — запуск gateway.
- **Квота:** Hermes не выделяет отдельный код выхода. Исход `quota` определяет `runner/engine.py` по маркерам в журнале (`429`, `rate limit`, `usage limit`); набор тот же, что у watchdog (ADR-0003).
- **Ограничения:** `HERMES_HOME` — каталог по умолчанию (`~/.hermes`) одноразового runner. Память и сессии между прогонами не сохраняются, и это намеренно: состояние задачи живёт в ветке и issue. Пользовательский `config.yaml` игнорируется (`--ignore-user-config`).
