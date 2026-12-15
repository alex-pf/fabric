# Контракт продукта: `.fabric.yaml` и `AGENTS.md`

Продукт подключается к Actions-раннеру фабрики ([ADR-0004](decisions/0004-actions-runner-engine-adapters.md)) двумя файлами в корне своего репозитория. Fabric владеет механикой этапов, продукт — содержимым ([ADR-0001](decisions/0001-factory-product-boundary.md)): какой движок использовать, как поднять тулчейн и что считать зелёными проверками.

Файлы проверяет [`runner/fabric_config.py`](../runner/fabric_config.py). Неизвестный ключ, неверный тип или несуществующий адаптер — ошибка, этап не стартует.

## `.fabric.yaml` v1

```yaml
version: 1
board: PVT_kwHOAFFxns4BtBKi     # node-id доски продукта (Projects v2)
engine:
  name: hermes                  # адаптер из engines/<name>/ в fabric
  provider: kimi-coding         # необязательно; смысл задаёт адаптер
  model: kimi-k2-thinking
  reasoning: high               # необязательно
stages: [design, develop]       # включённые этапы, opt-in
setup:                          # bash на ubuntu-runner до старта агента; ставить в $FABRIC_TOOLS (кешируется)
  - test -d "$FABRIC_TOOLS/flutter" || git clone --depth 1 -b stable https://github.com/flutter/flutter.git "$FABRIC_TOOLS/flutter"
  - echo "$FABRIC_TOOLS/flutter/bin" >> "$GITHUB_PATH"
checks:                         # ворота качества, по порядку; все должны пройти
  - flutter analyze
  - flutter test
humans: [alex-pf]               # чьи ответы принимаются на вопросы агента
design:                         # необязательно: API этапа Design; без секции — OpenAI gpt-6.2-sol
  api: anthropic-messages       # openai | anthropic-messages | openai-compatible
  base_url: https://api.kimi.com/coding
  model: kimi-k2-thinking
  max_completion_tokens: 16384
limits:                         # всё необязательно, ниже — значения по умолчанию
  timeout_minutes: 60
  fix_rounds: 2
  resume_cooldown_minutes: 30
  max_resume_attempts: 10
  quota_backoff_minutes: 30
```

| Поле | Обязательное | Смысл |
|---|---|---|
| `version` | да | Версия контракта, сейчас только `1`. |
| `board` | да | Node-id доски продукта (`PVT_…`), которую опрашивает диспетчер. |
| `engine.name` | да | Имя адаптера движка агента. Для локального движка нужен `engines/<name>/run.sh`; `hermes-api` — отдельная удалённая джоба. |
| `engine.files` | для `hermes-api` | Точный allowlist существующих текстовых файлов на SHA запуска (контекст и область изменений). |
| `engine.model` | да | Модель в обозначениях движка. |
| `engine.provider` | нет | Провайдер, если движок мультипровайдерный (например, `kimi-coding`, `openrouter` у `hermes`). |
| `engine.reasoning` | нет | Уровень рассуждений, если движок его поддерживает. |
| `stages` | да | Непустое подмножество `design`, `develop`, без повторов. |
| `setup` | нет | Shell-команды подготовки тулчейна, выполняются одним bash-скриптом с `set -euo pipefail` в корне продукта. Ставить инструменты в `$FABRIC_TOOLS`: каталог кешируется между запусками по хешу команд, поэтому команды должны быть идемпотентны (`test -d … \|\| …`). |
| `checks` | да | Команды ворот качества. Этап агента прогоняет их после работы агента; красные — раунд исправлений, затем вопрос человеку вместо PR. Это фильтр до PR, а не замена CI продукта: обязательные проверки ruleset на PR остаются главными воротами. |
| `humans` | да | GitHub-логины людей. Только их ответ снимает паузу `needs-human`. |
| `design.api` | нет | Адаптер API этапа Design: `openai` (по умолчанию), `anthropic-messages` (Anthropic и совместимые, например Kimi Code), `openai-compatible` (chat/completions, например OpenRouter), `hermes-api` (Codex через выделенный Hermes API Server). Один запрос без инструментов на версию контекста, квитанция с моделью, ID ответа и токенами — для всех адаптеров. |
| `design.model` | с `design` | Модель Design. Квитанция с другой моделью отвергается. |
| `design.base_url` | для `openai-compatible` | HTTPS-адрес API. Для `anthropic-messages` по умолчанию `https://api.anthropic.com`. |
| `design.max_completion_tokens` | нет | Лимит ответа, 1–32768, по умолчанию 8192. У «думающих» моделей сюда входят и токены рассуждения. |
| `limits.timeout_minutes` | нет | Таймаут одного прогона движка. Таймаут джобы — на 15 минут больше. |
| `limits.fix_rounds` | нет | Сколько раз агент получает журнал красных `checks` на исправление (≥ 0). |
| `limits.resume_cooldown_minutes` | нет | Минимальная пауза между возвратами прерванной карточки в Todo. |
| `limits.max_resume_attempts` | нет | Число возвращений до паркинга с вопросом человеку. |
| `limits.quota_backoff_minutes` | нет | Пауза стартов после исчерпания квоты провайдера. |

**Чего в файле нет намеренно:**

- **Пина версии fabric.** Пин — полный SHA в `uses: alex-pf/fabric/...@<SHA>` обёрток `fabric-dispatch.yml` и `fabric-agent.yml`: одно место правды. Обёртки ставит и обновляет `install_product.py`.
- **Секретов.** Ключи лежат в Environment `fabric-agent` продукта под нейтральными именами `LLM_API_KEY`, `LLM_BASE_URL`, `FABRIC_BOT_TOKEN`; адаптер сам переводит их в переменные своего CLI.

**Смена движка или модели** — правка `engine` через обычный PR продукта, без правки кода fabric.

Для `hermes-api` действуют отдельные [условия подключения, границы патча и порядок проверок](hermes-api.md): без общего кеша и раундов исправления.

## `AGENTS.md`

Инструкции агенту-разработчику продукта. Fabric не знает стек продукта: всё продуктовое знание агент получает отсюда. Файл читает большинство агентов. Если движку нужен другой файл (например, `CLAUDE.md`), продукт делает ссылку на `AGENTS.md`, а не копию: правила не должны расходиться.

Обязательные разделы:

1. **Продукт и стек** — что это, язык, фреймворк, целевые платформы.
2. **Команды** — установка зависимостей, сборка, запуск, тесты, линт. Совпадают с `checks` в `.fabric.yaml`.
3. **Структура репозитория** — где код, тесты, спецификации; какие каталоги генерируются и не правятся руками.
4. **Правила кода** — стиль, тесты на новое поведение, ограничения (например, не понижать порог покрытия).
5. **Спецификации** — где лежат продуктовые документы и что делать при противоречии задачи и спецификации (вопрос человеку, а не догадка).

Чего в `AGENTS.md` не должно быть: инструкций про GitHub, ветки, PR и доску. Этим владеет fabric, агенту токен не передаётся (ADR-0004).

## Как этап агента использует контракт

Обёртка продукта `fabric-agent.yml` вызывает [`agent.yml`](../.github/workflows/agent.yml) fabric на одну issue. Три джобы:

1. **`config`** — проверяет `.fabric.yaml`, вычисляет таймаут и ключ кеша.
2. **`agent`** — без токена бота.
   - `setup` и `install.sh` движка;
   - `prepare`: читает issue встроенным `GITHUB_TOKEN`, продолжает ветку `feature/<N>-…` с origin или создаёт её от `main`;
   - `run`: движок и `checks` с раундами исправлений;
   - `bundle`: незакоммиченная работа фиксируется WIP-коммитом, ветка и `.fabric-out/` упаковываются в артефакт.
3. **`publish`** — чистая VM, токен `pfbot13`, код агента не исполняется. Принимает артефакт как данные:
   - изменения в `.github/`, `.fabric.yaml` или `AGENTS.md` не публикуются — вместо них вопрос человеку;
   - переписывание истории ветки на origin отклоняется;
   - дальше push, создание или обновление PR, комментарий `needs-human` или `quota-until`, карточка в Need Review.
