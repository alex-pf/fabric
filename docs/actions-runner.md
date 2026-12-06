# Actions-раннер: эксплуатация

Как работает фабрика в GitHub Actions продукта ([ADR-0004](decisions/0004-actions-runner-engine-adapters.md)) и как в неё вмешаться. Контракт продукта — [product-contract.md](product-contract.md), адаптеры движков — [engines/README.md](../engines/README.md).

## Что стоит в продукте

| Файл | Что делает |
|---|---|
| `.github/workflows/fabric-dispatch.yml` | Каждые 5 минут и вручную (с `dry_run`) вызывает [`dispatch.yml`](../.github/workflows/dispatch.yml) fabric. |
| `.github/workflows/fabric-agent.yml` | По `workflow_dispatch` с номером issue вызывает [`agent.yml`](../.github/workflows/agent.yml) fabric. Запускает диспетчер, не человек. |
| `.fabric.yaml`, `AGENTS.md` | Содержимое продукта. |

Обе обёртки закреплены на одном полном SHA fabric и ставятся `install_product.py`. Секреты лежат в Environment `fabric-agent`. Без `FABRIC_BOT_TOKEN` диспетчер пропускает тик и ничего не меняет.

## Поток карточки

```text
Todo → [Design] → In Progress + запуск fabric-agent → Need Review → (человек) Approved → merge, Done
```

- **Todo.** Диспетчер берёт первую карточку по порядку доски, если агент продукта сейчас свободен и нет паузы по квоте. Если включён Design, сначала идёт существующий этап Design: результат — комментарий в issue, платный запрос не повторяется.
- **In Progress.** Пока жив запуск агента, диспетчер ждёт. Запуск завершился, а карточка осталась в In Progress (сбой, таймаут, квота) — карточка возвращается в Todo:
  - после сбоя — с паузой `resume_cooldown_minutes`, до `max_resume_attempts` раз; дальше вопрос человеку;
  - после квоты — без расхода попыток; новые старты ждут `quota-until`.
- **Need Review.** Ставит этап агента, когда PR открыт и проверки зелёные.
- **Approved.** Решение человека. Диспетчер выполняет squash-merge связанного PR от `pfbot13` и переводит карточку в Done.

## Состояние — служебные комментарии бота

| Маркер | Кто пишет | Смысл |
|---|---|---|
| `<!-- fabric:dispatch <run_id> <время> -->` | диспетчер | Запуск агента по задаче. |
| `<!-- fabric:requeue <время> fail\|quota -->` | диспетчер | Прерванная задача возвращена в очередь. |
| `<!-- fabric:quota-until <время> -->` | этап агента | Квота провайдера, пауза стартов. |
| `<!-- fabric:needs-human -->` | этап агента, Design, диспетчер | Вопрос человеку. Карточка не двигается, пока не ответит логин из `humans`. |
| `<!-- fabric:design:v3 … -->` | Design | Опубликованный дизайн. |

Попытки считаются только после последнего вопроса человеку: ответ начинает новую серию. Удалять служебные комментарии не нужно и не стоит — это история задачи.

## Типовые действия

- **Ответить агенту** — комментарий в issue от логина из `humans`. На следующем тике задача продолжится в той же ветке. Если заданы секреты `MM_*`, вопрос дублируется в личные сообщения Mattermost со ссылкой на issue; отвечать всё равно в issue.
- **Посмотреть, что решит диспетчер** — Actions → Fabric dispatch → Run workflow → `dry_run: true`. В журнале будут решения по карточкам, без изменений.
- **Остановить фабрику для продукта** — `gh workflow disable fabric-dispatch.yml -R <repo>`. Уже идущий запуск агента доработает.
- **Сменить движок или модель** — PR в продукт с правкой `engine` в `.fabric.yaml` и, если нужно, секрета.
- **Обновить версию fabric** — `install_product.py` с новым SHA открывает PR в продукт.
- **Задача ушла не туда** — человек двигает карточку сам. Диспетчер не трогает Backlog, Need Review и Done.

## Откат продукта на VPS-раннер

Путь отката сохраняется, пока Actions-раннер не отработал на продукте устойчиво. Контейнер `fabric-runner` на VPS не удаляется.

1. Остановить диспетчер в Actions: `gh workflow disable fabric-dispatch.yml -R <repo>`. Уже идущий запуск агента дождаться или отменить.
2. Вернуть `BOARD_PROJECT_ID=<node-id доски>` в `/home/factory/.env` и `/home/factory/hermes-data/.env` (режим `0600`). Копии до переключения G1 лежат рядом: `*.bak-20261206-before-actions`.
3. Пересоздать контейнер: `cd /home/factory/fabric && docker compose -f runner/docker-compose.yml up -d`. Проверить `docker exec fabric-runner printenv BOARD_PROJECT_ID`.
4. Карточки в In Progress watchdog вернёт в Todo по своей логике (ADR-0003). Служебные комментарии Actions-раннера ему не мешают.

Dry-run отката — пункт 1 и проверка решений VPS-раннера: `docker exec --user 10000:10000 -e WATCHDOG_DRY_RUN=1 fabric-runner …` ([руководство раннера](../runner/README.md)).
