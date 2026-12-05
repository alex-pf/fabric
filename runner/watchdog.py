#!/usr/bin/env python3
"""Watchdog доски продукта: поллинг без LLM.

Логика по колонкам доски G1:
- Todo        → один прогон продуктового цикла через hermes chat -q
                (после отдельного Design → Implementation → Quality Gates → Self-Review;
                перед кодингом watchdog сохраняет подтверждённый дизайн комментарием в issue,
                карточку двигает в Need Review).
- In Progress → при свободном локе карточка считается прерванной (429, таймаут,
                падение прогона): возврат в Todo с cooldown и лимитом попыток
                (ADR-0003). Дальше она проходит штатный путь, а промпт цикла
                умеет продолжать существующую ветку/PR.
- Need Review → ничего: ждёт решения человека.
- Approved    → человек принял решение; бот исполняет: squash-merge связанного PR
                (pfbot13) и двигает карточку в Done.

Квота LLM: маркеры лимита в выводе прогона (429 / usage limit) → пауза стартов
циклов на QUOTA_BACKOFF_MIN, попытка возобновления при этом не расходуется —
после сброса окна провайдера задачи продолжаются сами.

Пустой тик — выход без LLM, стоимость ноль.

Окружение (секреты — в /home/factory/.env на хосте, проброшены compose):
  GH_TOKEN             токен pfbot13 (scope: project, repo)
  BOARD_PROJECT_ID     node-id доски G1 (PVT_kw...)
  TICK_LOCK            файл-блокировка от параллельных тиков
  RESUME_STATE         JSON состояния возобновлений (default /opt/data/factory/resume-state.json)
  RESUME_COOLDOWN_MIN  мин. пауза между возобновлениями одной карточки (default 30)
  MAX_RESUME_ATTEMPTS  лимит возобновлений карточки до паркинга (default 10)
  QUOTA_BACKOFF_MIN    пауза стартов циклов после маркера квоты (default 30)
  CYCLE_TIMEOUT        таймаут одного цикла, сек (default 3600)
  WATCHDOG_DRY_RUN=1   без побочных эффектов: логирует решения, ничего не меняет
"""

import json
import os
import subprocess
import sys
import urllib.request

# docker exec defaults to root; do not even import modules from the writable volume.
if __name__ == '__main__' and os.geteuid() == 0:
    sys.exit('watchdog: use docker exec --user 10000:10000; refusing to run as root')

import handoff
import design

DEVELOPER_HOME = "/opt/data/profiles/developer"
MM_ENV = "/opt/data/factory/developer-mm.env"
from datetime import datetime, timedelta, timezone

API = "https://api.github.com"
GRAPHQL = API + "/graphql"
TICK_LOCK = os.environ.get("TICK_LOCK", "/tmp/fabric-watchdog.lock")
RESUME_STATE = os.environ.get("RESUME_STATE", "/opt/data/factory/resume-state.json")
RESUME_COOLDOWN_MIN = int(os.environ.get("RESUME_COOLDOWN_MIN", "30"))
MAX_RESUME_ATTEMPTS = int(os.environ.get("MAX_RESUME_ATTEMPTS", "10"))
QUOTA_BACKOFF_MIN = int(os.environ.get("QUOTA_BACKOFF_MIN", "30"))
CYCLE_TIMEOUT = int(os.environ.get("CYCLE_TIMEOUT", "3600"))
DRY_RUN = os.environ.get("WATCHDOG_DRY_RUN") == "1"
# Маркеры исчерпания квоты LLM в выводе hermes (нижний регистр).
QUOTA_MARKERS = ("usage limit", "ratelimiterror", "http 429", "error code: 429", "status code: 429")


def load_env_fallback(path: str = "/opt/data/.env") -> None:
    """Cron-скрипты получают санитизированное окружение — подтягиваем .env сами."""
    try:
        for line in open(path):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, val = line.partition("=")
                os.environ.setdefault(key.strip(), val.strip())
    except OSError:
        pass


load_env_fallback()

ITEMS_QUERY = """
query($projectId: ID!, $after: String) {
  node(id: $projectId) {
    ... on ProjectV2 {
      items(first: 50, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id
          fieldValueByName(name: "Status") { ... on ProjectV2ItemFieldSingleSelectValue { name } }
          content {
            ... on Issue { id number title url repository { name visibility owner { login } } }
          }
        }
      }
    }
  }
}
"""

# PR, ссылку на который нашёл issue (events CROSS_REFERENCE).
LINKED_PR_QUERY = """
query($issueId: ID!) {
  node(id: $issueId) {
    ... on Issue {
      timelineItems(first: 20, itemTypes: [CROSS_REFERENCED_EVENT]) {
        nodes {
          ... on CrossReferencedEvent {
            source { ... on PullRequest { number state url } }
          }
        }
      }
    }
  }
}
"""

FIELD_QUERY = """
query($projectId: ID!) {
  node(id: $projectId) {
    ... on ProjectV2 {
      field(name: "Status") {
        ... on ProjectV2SingleSelectField { id options { id name } }
      }
    }
  }
}
"""

CYCLE_PROMPT = """Ты — Developer, разработчик продукта в контейнере фабрики Fabric, не диспетчер доски. Задача с доски продукта:
#{number} {title} ({url}) в репозитории {repo}.

Выполни Implementation → Quality Gates → Self-Review по docs/pipeline.md:
1. Переведи карточку проекта (id доски: {board}) в «In Progress» через gh api (GH_TOKEN в env).
2. Прочти проверенный дизайн {design_url}. Реализуй именно этот дизайн; при существенном расхождении остановись и запроси уточнение.
3. Реализуй задачу в ветке feature/{number}-... от свежего main: conventional commits, коммиты от pfbot13.
4. Открой PR (структура: что сделано / как проверено / критерии приёмки / self-review), заполни self-review,
   сошлись в PR на {design_url} и сопоставь изменения и тесты с критериями дизайна.
5. Проверки должны быть зелёными — чини сам. НЕ мёржи PR.
6. Переведи карточку в «Need Review».

Возобновление прерванной работы (карточка уже в In Progress, ветка или PR существуют):
- Рабочая папка: /opt/data/cache/scratch/{repo}-{number}. Если она есть — работай в ней, не клонируй заново.
- Ветка feature/{number}-* уже существует (локально или на origin) — продолжай в ней с текущего состояния
  (git status, git log), не начинай с нуля и не пересоздавай ветку.
- PR по задаче уже открыт — НЕ создавай новый: доведи checks до зелёных и переведи карточку в «Need Review».
- Не дублируй дизайн и не меняй согласованный объём работ.

Ограничения: действуй как pfbot13; никаких действий от имени alex-pf. Если для продолжения нужен человек, оставь карточку в In Progress, опубликуй в этой issue
отдельный комментарий: первая строка ровно <!-- fabric:needs-human -->, затем с новой строки
конкретный вопрос без секретов. Остановись. Не пиши в Mattermost сам."""


def graphql(query: str, variables: dict) -> dict:
    req = urllib.request.Request(
        GRAPHQL,
        data=json.dumps({"query": query, "variables": variables}).encode(),
        headers={
            "Authorization": f"bearer {os.environ['GH_TOKEN']}",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def api(method: str, path: str, payload: dict | None = None) -> dict:
    req = urllib.request.Request(
        API + path,
        method=method,
        data=json.dumps(payload).encode() if payload else None,
        headers={
            "Authorization": f"bearer {os.environ['GH_TOKEN']}",
            "Accept": "application/vnd.github+json",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = resp.read()
        return json.loads(body) if body else {}


def fetch_items(project_id: str) -> list:
    after, items = None, []
    while True:
        data = graphql(ITEMS_QUERY, {"projectId": project_id, "after": after})
        node = data.get("data", {}).get("node")
        if node is None or data.get('errors'):
            raise RuntimeError(f"доска {project_id} недоступна: проверь доступ бота")
        page = node['items']
        items.extend(it for it in page['nodes'] if (it.get('content') or {}).get('repository'))
        if not page['pageInfo']['hasNextPage']:
            return items
        after = page['pageInfo']['endCursor']


def status_of(item: dict) -> str:
    return (item.get("fieldValueByName") or {}).get("name") or ""


def status_field(project_id: str) -> dict:
    data = graphql(FIELD_QUERY, {"projectId": project_id})
    return (data.get("data", {}).get("node", {}) or {}).get("field") or {}


def move_card(project_id: str, item: dict, column: str) -> None:
    field = status_field(project_id)
    opt = next((o for o in field.get("options", []) if o["name"].lower() == column.lower()), None)
    if not opt:
        print(f"колонка '{column}' не найдена на доске", file=sys.stderr)
        return
    graphql(
        """
        mutation($projectId: ID!, $itemId: ID!, $fieldId: ID!, $optionId: String!) {
          updateProjectV2ItemFieldValue(input: {
            projectId: $projectId, itemId: $itemId,
            fieldId: $fieldId, value: { singleSelectOptionId: $optionId }
          }) { clientMutationId }
        }
        """,
        {
            "projectId": project_id,
            "itemId": item["id"],
            "fieldId": field["id"],
            "optionId": opt["id"],
        },
    )


def linked_open_pr(issue_node_id: str) -> dict | None:
    data = graphql(LINKED_PR_QUERY, {"issueId": issue_node_id})
    nodes = ((data.get("data", {}).get("node", {}) or {}).get("timelineItems", {}) or {}).get("nodes", [])
    for ev in nodes:
        pr = (ev or {}).get("source") or {}
        if pr and pr.get("state") == "OPEN":
            return pr
    return None


def merge_approved(item: dict) -> None:
    issue = item["content"]
    pr = linked_open_pr(issue["id"])
    if not pr:
        print(f"#{issue['number']}: в Approved нет открытого PR — пропуск", file=sys.stderr)
        return
    if DRY_RUN:
        print(f"dry-run: #{issue['number']} — merge PR #{pr['number']} + карточка в Done")
        return
    repo = issue["repository"]
    merge = api("PUT", f"/repos/{repo['owner']['login']}/{repo['name']}/pulls/{pr['number']}/merge",
                {"merge_method": "squash"})
    print(f"#{issue['number']}: PR #{pr['number']} merged ({str(merge.get('sha', ''))[:8]})")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def parse_ts(value) -> datetime | None:
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def load_state() -> dict:
    try:
        with open(RESUME_STATE) as fh:
            state = json.load(fh)
    except FileNotFoundError:
        state = {}
    state.setdefault("cards", {})
    state.setdefault("quota_until", None)
    return state


def save_state(state: dict) -> None:
    if DRY_RUN:
        return
    os.makedirs(os.path.dirname(RESUME_STATE), exist_ok=True)
    tmp = RESUME_STATE + ".tmp"
    with open(tmp, "w", opener=lambda p, flags: os.open(p, flags, 0o600)) as fh:
        json.dump(state, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, RESUME_STATE)


def quota_active(state: dict) -> bool:
    until = parse_ts(state.get("quota_until"))
    if until is None:
        return False
    if utcnow() < until:
        return True
    state["quota_until"] = None  # пауза истекла
    return False


def requeue_interrupted(project_id: str, items: list, state: dict) -> None:
    """In Progress при свободном локе = прогон умер (429, таймаут, падение).

    Возвращаем карточку в Todo — дальше штатный путь; промпт цикла умеет
    продолжать существующую ветку/PR (ADR-0003).
    """
    now = utcnow()
    cards = state["cards"]
    in_progress = {str(it["content"]["number"]): it for it in items if status_of(it) == "In Progress"}
    # Чистим состояние по карточкам, вышедшим из In Progress (завершились или ушли человеку).
    for num in list(cards):
        if num not in in_progress:
            del cards[num]
    for num, item in in_progress.items():
        entry = cards.setdefault(num, {"attempts": 0, "last_requeue": None, "parked": False})
        if entry.get("parked"):
            continue
        last = parse_ts(entry.get("last_requeue"))
        if last and (now - last) < timedelta(minutes=RESUME_COOLDOWN_MIN):
            continue
        issue = item["content"]
        if entry["attempts"] >= MAX_RESUME_ATTEMPTS:
            entry["parked"] = True
            print(f"#{num}: {MAX_RESUME_ATTEMPTS} возобновлений не помогли — паркинг, нужен человек",
                  file=sys.stderr)
            if not DRY_RUN:
                repo = issue["repository"]
                api("POST",
                    f"/repos/{repo['owner']['login']}/{repo['name']}/issues/{num}/comments",
                    {"body": f"{handoff.MARK}\nАвтовозобновление исчерпало {MAX_RESUME_ATTEMPTS} попыток — задача "
                             "остаётся в In Progress, нужен человек (см. alex-pf/fabric#21)."})
            continue
        entry["attempts"] += 1
        entry["last_requeue"] = now.isoformat()
        print(f"#{num}: прерванная задача — возврат в Todo (попытка {entry['attempts']})")
        if not DRY_RUN:
            move_card(project_id, item, "Todo")


def run_cycle(project_id: str, item: dict, state: dict) -> None:
    issue = item["content"]
    print(f"задача: #{issue['number']} {issue['title']} — запуск цикла")
    if DRY_RUN:
        print("dry-run: цикл не запускается")
        return
    key = handoff.issue_key(item)
    wait = state.get('human_waits', {}).get(key, {})
    sha = None
    try:
        sha = design.main_sha(api)
        design_url = design.ensure(api, item, wait, sha=sha)
        if not any(it['id'] == item['id'] and status_of(it) == status_of(item) for it in fetch_items(project_id)):
            print(f'{key}: карточка перемещена во время Design — implementation не стартует')
            return
    except design.Pending:
        # Опрос без QUOTA_BACKOFF; короткая пауза оставляет очереди другие карточки.
        state.setdefault('design_retry', {})[key] = dict(sha=sha, until=(utcnow() + timedelta(minutes=4)).isoformat())
        return
    except design.Waiting:
        if status_of(item) == 'Todo' and any(it['id'] == item['id'] and status_of(it) == 'Todo'
                                              for it in fetch_items(project_id)):
            move_card(project_id, item, 'In Progress')
        return
    except Exception as exc:
        # Не расходуем ответ Alex и не блокируем очередь из-за одной карточки.
        state.setdefault('design_retry', {})[key] = dict(sha=sha, until=(utcnow() + timedelta(minutes=QUOTA_BACKOFF_MIN)).isoformat())
        print(f"{key}: Design закрыт ({type(exc).__name__}: {exc if isinstance(exc, design.GateError) else 'ошибка транспорта/данных'}); повтор после паузы", file=sys.stderr)
        return
    state.get('design_retry', {}).pop(key, None)
    prompt = CYCLE_PROMPT.format(design_url=design_url,
        number=issue["number"], title=issue["title"], url=issue["url"],
        repo=issue["repository"]["name"], board=project_id,
    )

    if wait.get('answer'):
        if not wait['problem'].startswith('Design: '):
            answer = wait['answer']
            prompt += (f"\nПродолжи ту же задачу и ветку. Вопрос: {wait['problem']}\n"
                       f"Ответ Alex ({answer['source']}): {answer['text']}\n"
                       "Это уточнение задачи, не разрешение на merge/deploy. Не публикуй приватную переписку.")
        wait['dispatched'] = True
        save_state(state)  # Повторный запуск после обрыва идёт через штатное восстановление.
    try:
        proc = subprocess.run(["hermes", "chat", "-q", prompt],
                              timeout=CYCLE_TIMEOUT, capture_output=True, text=True,
                              env=dict(os.environ, HERMES_HOME=DEVELOPER_HOME))
    except subprocess.TimeoutExpired:
        print(f"#{issue['number']}: цикл превысил {CYCLE_TIMEOUT}с — карточка останется "
              "в In Progress и будет возобновлена следующими тиками", file=sys.stderr)
        return
    output = (proc.stdout or "") + "\n" + (proc.stderr or "")
    if not wait.get("answer"):
        print("\n".join(output.splitlines()[-15:]))  # хвост прогона — в лог тика
    if any(marker in output.lower() for marker in QUOTA_MARKERS):
        state["quota_until"] = (utcnow() + timedelta(minutes=QUOTA_BACKOFF_MIN)).isoformat()
        print(f"квота LLM исчерпана — пауза стартов циклов на {QUOTA_BACKOFF_MIN} мин "
              "(попытка возобновления не расходуется)", file=sys.stderr)
    elif proc.returncode != 0:
        print(f"#{issue['number']}: цикл завершился с кодом {proc.returncode}", file=sys.stderr)


def human_waits(items, state):
    held, ready = set(), []
    waits = state.setdefault("human_waits", {})
    for item in items:
        key = handoff.issue_key(item)
        if not key.startswith("alex-pf/g1#"):
            continue
        if status_of(item) not in ("In Progress", "Todo"):
            if key in waits:
                waits[key] = {"id": waits[key]['id'], "dispatched": True}
            continue
        entry = waits.get(key, {})
        comments = []
        try:
            comments = handoff.history(api, key)
            q = handoff.question(comments)
            if q and q[0] > entry.get("id", 0):
                entry = waits[key] = {"id": q[0], "problem": q[1]}
            if not entry or entry.get("dispatched"):
                continue
        except Exception as exc:
            print(f"{key}: ошибка чтения issue ({type(exc).__name__})", file=sys.stderr)
        held.add(item['id'])  # При недоступной истории не принимаем паузу за обрыв.
        if not entry or DRY_RUN:
            continue
        answer = entry.get("answer") or next((
            {"source": "GitHub", "id": c['id'], "text": c['body']} for c in comments
            if c['id'] > entry['id'] and c['user']['login'] == 'alex-pf' and c['body'].strip()), None)
        try:
            mm = handoff.Mattermost(MM_ENV)
            if "thread" not in entry:
                entry["thread"] = mm.notify(key, entry['id'], entry['problem'])
                save_state(state)
            if not answer:
                answer = mm.reply(*entry['thread'])
        except Exception as exc:
            print(f"{key}: Mattermost недоступен ({type(exc).__name__})", file=sys.stderr)
        if answer and not entry.get("dispatched"):
            entry['answer'] = answer
            ready.append(item)
    return held, ready


def main() -> int:
    project_id = os.environ.get("BOARD_PROJECT_ID")
    if not project_id:
        print("BOARD_PROJECT_ID не задан — пропуск тика", file=sys.stderr)
        return 0

    lock = open(TICK_LOCK, "w")
    try:
        import fcntl
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("предыдущий цикл ещё выполняется — пропуск тика", file=sys.stderr)
        return 0

    items = fetch_items(project_id)
    state = load_state()
    held, ready = human_waits(items, state)
    items = [it for it in items if it['id'] not in held]
    todo = [it for it in items if status_of(it) == "Todo"]
    approved = [it for it in items if status_of(it).lower() == "approved"]
    for item in approved:  # решения человека исполняем в первую очередь
        try:
            merge_approved(item)
            if not DRY_RUN:
                move_card(project_id, item, "Done")
        except Exception as exc:  # noqa: BLE001 — watchdog не должен умирать от одной карточки
            print(f"Approved: ошибка {exc}", file=sys.stderr)

    requeue_interrupted(project_id, items, state)

    retry = state.setdefault('design_retry', {})
    current_sha = None
    if any(isinstance(r, dict) and r.get('sha') for r in retry.values()):
        try:
            current_sha = design.main_sha(api)
        except Exception:
            pass  # Не снимаем паузу без подтверждения нового SHA.
    for key in list(retry):
        row = retry[key]
        if (not isinstance(row, dict) or utcnow() >= datetime.fromisoformat(row['until'])
                or current_sha and row['sha'] and current_sha != row['sha']):
            del retry[key]
    todo = [it for it in ready + todo if handoff.issue_key(it) not in retry]
    if todo and quota_active(state):
        print("пауза по квоте LLM — циклы не стартуют", file=sys.stderr)
    elif todo:
        run_cycle(project_id, todo[0], state)

    save_state(state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
