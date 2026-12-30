# Роли на моделях и вебхук доски

Роли продукта распределены между моделями в `.fabric.yaml`: `engine.name: models` и `design.api: models`. Для G1 дизайн, лид и ревью — Claude, код и тесты пишет GigaChat. Провайдера определяет имя модели: `claude-…` или `GigaChat-…`. Вызовы идут прямо из джобы Actions ([`models.py`](../runner/models.py)).

| Модель | Доступ | Секрет в Environment `fabric-design` |
|---|---|---|
| Claude | Подписка, Claude Code 2.1.358 | `CLAUDE_CODE_OAUTH_TOKEN` из `claude setup-token` |
| GigaChat | `api.aistudio.giga.chat` | `GIGACHAT_API_KEY` |

- Environment разрешает развёртывание только из `main`. Секреты получает один шаг `infer`. Проверка кода и публикация идут в других джобах, где этих секретов нет.
- Claude Code работает без инструментов, настроек, MCP и сохранения сессии, в пустом каталоге. Текст issue не может ничего запустить.
- Вызов после сбоя не повторяется. Прерванный этап повторяет диспетчер после `resume_cooldown_minutes`. Причина видна в журнале шага: `токен отклонён`, `исчерпан лимит подписки`, `HTTP …`.
- Расход Claude идёт из лимитов подписки владельца.

## Вебхук доски

GitHub отправляет `projects_v2_item` только для досок организаций и не передаёт его в Actions. Поэтому доска продукта живёт в организации, а [`webhook.py`](../runner/webhook.py) запускает `fabric-dispatch.yml`.

```bash
sudo runner/host-setup.sh webhook 172.18.0.1:18650 '{"PVT_…":"owner/repo"}' github.token
```

Приёмник проверяет `X-Hub-Signature-256`, отсекает повторы по `X-GitHub-Delivery` и реагирует только на смену Status человеком. Перемещения бота тик не запускают. Потерянное событие не ломает задачу: диспетчер читает состояние доски, а не событие. Прокси публикует только `POST /github`. Секрет вебхука лежит в `/etc/fabric/credentials/webhook_secret`.

Остановить запуск по переносу: выключить вебхук в настройках организации или `systemctl stop fabric-webhook`. Расписание продолжит работать.
