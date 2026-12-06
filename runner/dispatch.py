#!/usr/bin/env python3
"""Диспетчер доски продукта в GitHub Actions (ADR-0004) — замена watchdog.py без локального состояния.

Один тик по расписанию, без LLM:
- Approved     → squash-merge связанного PR от бота, карточка в Done (решение человека, исполнение бота).
- In Progress  → есть живой запуск агента или вопрос человеку без ответа — ждём;
                 иначе задача прервана: возврат в Todo с cooldown и лимитом попыток (ADR-0003),
                 лимит исчерпан — вопрос человеку (паркинг).
- Todo         → Design (если включён) → карточка в In Progress → workflow_dispatch fabric-agent.yml.
                 Не больше одного живого запуска агента на продукт; на паузе квоты старты не идут.

Состояние — служебные комментарии бота в issue:
  <!-- fabric:dispatch <run_id> <ISO> -->         запуск агента по задаче
  <!-- fabric:requeue <ISO> fail|quota -->        возврат прерванной задачи в Todo
  <!-- fabric:quota-until <ISO> -->               пауза по квоте провайдера (пишет этап агента)
  <!-- fabric:needs-human -->                     вопрос человеку (пишут агент, Design и диспетчер)

Окружение: PRODUCT_REPO, PRODUCT_DIR (клон main с .fabric.yaml), FABRIC_BOT_TOKEN,
DRY_RUN=true|1, необязательно FABRIC_BOT_LOGIN, MM_URL, MM_BOT_TOKEN, MM_ALEX_USER_ID.
"""
from __future__ import annotations

import dataclasses
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import board  # noqa: E402
import fabric_config  # noqa: E402
from github_api import GitHub, GitHubError  # noqa: E402

AGENT_WORKFLOW = 'fabric-agent.yml'
MARK_HUMAN = '<!-- fabric:needs-human -->'
DISPATCH = re.compile(r'<!-- fabric:dispatch (\d+) (\S+) -->')
REQUEUE = re.compile(r'<!-- fabric:requeue (\S+) (fail|quota) -->')
QUOTA = re.compile(r'<!-- fabric:quota-until (\S+) -->')
ACTIVE = {'queued', 'in_progress', 'waiting', 'requested', 'pending'}
DISPATCH_GRACE = timedelta(minutes=10)  # запуск, ещё не видимый в API, считаем живым


def now() -> datetime:
    return datetime.now(timezone.utc)


def parse_ts(value: str) -> datetime | None:
    try:
        ts = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def iso(ts: datetime) -> str:
    return ts.strftime('%Y-%m-%dT%H:%M:%SZ')


@dataclasses.dataclass
class Card:
    """Состояние задачи, восстановленное из комментариев issue."""
    item: dict
    status: str
    number: int
    question_id: int = 0          # последний вопрос человеку
    answered: bool = False        # после вопроса есть ответ человека из humans
    run_id: int = 0               # последний запуск агента
    run_at: datetime | None = None
    fail_attempts: int = 0        # возвраты по сбою после последнего вопроса
    last_requeue: datetime | None = None
    quota_until: datetime | None = None
    quota_after_run: bool = False  # последний запуск упёрся в квоту

    @property
    def waiting_human(self) -> bool:
        return bool(self.question_id) and not self.answered


def read_card(item: dict, comments: list, bot: str, humans: set) -> Card:
    card = Card(item=item, status=board.status_of(item), number=item['content']['number'])
    for c in sorted(comments, key=lambda c: c['id']):
        login, body = c['user']['login'], c['body'].strip()
        if login == bot:
            if body.startswith(MARK_HUMAN):
                card.question_id, card.answered = c['id'], False
                card.fail_attempts, card.last_requeue = 0, None
            elif m := DISPATCH.match(body):
                card.run_id, card.run_at, card.quota_after_run = int(m[1]), parse_ts(m[2]), False
            elif m := REQUEUE.match(body):
                card.last_requeue = parse_ts(m[1])
                card.fail_attempts += m[2] == 'fail'
            elif m := QUOTA.match(body):
                card.quota_until, card.quota_after_run = parse_ts(m[1]), True
        elif login in humans and body and card.question_id:
            card.answered = True
    return card


class Dispatcher:
    def __init__(self, gh, repo: str, cfg, *, bot: str = 'pfbot13', dry_run: bool = False, design=None,
                 notify=None, log=print):
        self.gh, self.repo, self.cfg, self.bot = gh, repo, cfg, bot
        self.dry_run, self.design, self.notify, self.log = dry_run, design, notify, log

    # ------------------------------------------------------------ GitHub

    def comments(self, number: int) -> list:
        return self.gh.paged(f'/repos/{self.repo}/issues/{number}/comments')

    def comment(self, number: int, body: str) -> None:
        if self.dry_run:
            self.log(f'dry-run: #{number} комментарий: {body.splitlines()[0]}')
            return
        self.gh.rest('POST', f'/repos/{self.repo}/issues/{number}/comments', {'body': body})

    def move(self, card: Card, column) -> None:
        if self.dry_run:
            self.log(f'dry-run: #{card.number} → {column}')
            return
        board.move(self.gh, self.cfg.board, card.item['id'], column)

    def last_run(self, card: Card) -> dict:
        """Последний запуск агента по задаче; {'status': 'queued'} — ещё не виден в API сразу после dispatch."""
        if not card.run_id:
            return {}
        try:
            return self.gh.rest('GET', f'/repos/{self.repo}/actions/runs/{card.run_id}')
        except GitHubError as exc:
            if exc.status == 404:
                return {'status': 'queued'} if card.run_at and now() - card.run_at < DISPATCH_GRACE else {}
            raise

    def run_active(self, card: Card) -> bool:
        return self.last_run(card).get('status') in ACTIVE

    def finished_with_pr(self, card: Card, run: dict) -> bool:
        """Агент закончил, PR открыт, а карточку в In Progress вернула автоматизация доски."""
        return (run.get('conclusion') == 'success' and not card.quota_after_run
                and board.linked_open_pr(self.gh, card.item['content']['id']) is not None)

    # ------------------------------------------------------------ колонки

    def merge_approved(self, card: Card) -> None:
        issue = card.item['content']
        pr = board.linked_open_pr(self.gh, issue['id'])
        if not pr:
            self.log(f'#{card.number}: в Approved нет открытого PR — пропуск')
            return
        if self.dry_run:
            self.log(f'dry-run: #{card.number} merge PR #{pr["number"]} + Done')
            return
        merged = self.gh.rest('PUT', f'/repos/{self.repo}/pulls/{pr["number"]}/merge', {'merge_method': 'squash'})
        self.log(f'#{card.number}: PR #{pr["number"]} merged ({str(merged.get("sha", ""))[:8]})')
        self.move(card, 'Done')

    def requeue(self, card: Card) -> None:
        limits = self.cfg.limits
        if card.quota_after_run:
            reason, label = 'quota', 'квота провайдера, попытка не расходуется'
        else:
            if card.last_requeue and now() - card.last_requeue < timedelta(minutes=limits['resume_cooldown_minutes']):
                return
            if card.fail_attempts >= limits['max_resume_attempts']:
                self.log(f'#{card.number}: {card.fail_attempts} возобновлений не помогли — паркинг, нужен человек')
                self.comment(card.number, f'{MARK_HUMAN}\nАвтовозобновление исчерпало {card.fail_attempts} попыток '
                             '(см. журнал запусков fabric-agent). Задача остаётся в In Progress. Любой ответ в issue '
                             'снимает паузу и даёт новую серию попыток; при необходимости уточните в нём задачу.')
                return
            reason, label = 'fail', f'попытка {card.fail_attempts + 1}/{limits["max_resume_attempts"]}'
        self.log(f'#{card.number}: прерванная задача — возврат в Todo ({label})')
        self.comment(card.number, f'<!-- fabric:requeue {iso(now())} {reason} -->\n'
                     f'Fabric: запуск агента прерван, задача возвращена в очередь ({label}).')
        self.move(card, 'Todo')

    def start(self, card: Card) -> bool:
        """Design (если включён) и запуск агента. True — запуск состоялся или ждёт Design."""
        if self.dry_run:  # Design платный и с побочными эффектами — в dry-run не трогаем
            self.log(f'dry-run: #{card.number} → Design (если включён), In Progress, запуск {AGENT_WORKFLOW}')
            return True
        if 'design' in self.cfg.stages and self.design is not None:
            outcome = self.design(card.item)
            if outcome == 'pending':
                self.log(f'#{card.number}: Design ещё выполняется')
                return True
            if outcome == 'waiting':
                self.log(f'#{card.number}: Design ждёт ответа человека')
                self.move(card, 'In Progress')
                return False
            if outcome != 'ready':
                self.log(f'#{card.number}: Design закрыт ({outcome}); следующая задача')
                return False
        self.move(card, 'In Progress')
        result = self.gh.rest('POST', f'/repos/{self.repo}/actions/workflows/{AGENT_WORKFLOW}/dispatches',
                              {'ref': 'main', 'inputs': {'issue': str(card.number)}, 'return_run_details': True})
        run_id = result.get('workflow_run_id') or 0
        self.comment(card.number, f'<!-- fabric:dispatch {run_id} {iso(now())} -->\n'
                     f'Fabric: задача передана агенту `{self.cfg.engine.name}/{self.cfg.engine.model}`'
                     + (f', [запуск](https://github.com/{self.repo}/actions/runs/{run_id}).' if run_id else '.'))
        self.log(f'#{card.number}: запуск агента {run_id or "(id не вернулся)"}')
        return True

    # ------------------------------------------------------------ тик

    def tick(self) -> int:
        items = [it for it in board.fetch_items(self.gh, self.cfg.board)
                 if f"{it['content']['repository']['owner']['login']}/{it['content']['repository']['name']}" == self.repo]
        humans = set(self.cfg.humans)
        errors = 0
        for item in [it for it in items if board.status_of(it).lower() == 'approved']:
            try:
                self.merge_approved(read_card(item, [], self.bot, humans))
            except Exception as exc:  # noqa: BLE001 — одна карточка не роняет тик
                errors += 1
                self.log(f'#{item["content"]["number"]}: Approved — ошибка {type(exc).__name__}: {exc}')

        cards = []
        for item in items:
            if board.status_of(item) in ('Todo', 'In Progress'):
                try:
                    cards.append(read_card(item, self.comments(item['content']['number']), self.bot, humans))
                except Exception as exc:  # noqa: BLE001
                    errors += 1
                    self.log(f'#{item["content"]["number"]}: не прочитана история issue ({type(exc).__name__})')

        busy = False
        for card in cards:
            if card.waiting_human:
                self.log(f'#{card.number}: ждёт ответа человека')
                if self.notify is not None and not self.dry_run:
                    try:
                        self.notify(card)
                    except Exception as exc:  # noqa: BLE001 — уведомление не обязательно
                        self.log(f'#{card.number}: уведомление не отправлено ({type(exc).__name__})')
                continue
            if card.status != 'In Progress':
                continue
            try:
                run = self.last_run(card)
                if run.get('status') in ACTIVE:
                    busy = True
                    self.log(f'#{card.number}: агент работает (запуск {card.run_id})')
                elif self.finished_with_pr(card, run):
                    self.log(f'#{card.number}: PR готов, карточка возвращается в ревью')
                    self.move(card, board.REVIEW)
                else:
                    self.requeue(card)
            except Exception as exc:  # noqa: BLE001
                errors += 1
                self.log(f'#{card.number}: In Progress — ошибка {type(exc).__name__}: {exc}')

        pause = max((c.quota_until for c in cards if c.quota_until), default=None)
        todo = [c for c in cards if c.status == 'Todo' and not c.waiting_human]
        if not todo:
            self.log('Todo пуст — тик без запусков')
        elif busy:
            self.log('агент уже работает — новые задачи ждут')
        elif pause and pause > now():
            self.log(f'пауза по квоте провайдера до {iso(pause)} — старты не идут')
        else:
            for card in todo:
                try:
                    if self.start(card):
                        break
                except Exception as exc:  # noqa: BLE001
                    errors += 1
                    self.log(f'#{card.number}: запуск не удался ({type(exc).__name__}: {exc})')
        return 1 if errors else 0


def design_hook(gh, repo: str):
    """Существующий этап Design (design.py, OpenAI, G1) через API бота."""
    import design

    def api(method, path, payload=None):
        return gh.rest(method, path, payload)

    def run(item):
        if repo != design.REPO:
            return 'unsupported: Design пока подключён только для ' + design.REPO
        try:
            design.ensure(api, item, {})
        except design.Pending:
            return 'pending'
        except design.Waiting:
            return 'waiting'
        except design.GateError as exc:
            return f'gate: {exc}'
        return 'ready'
    return run


def mattermost_hook(repo: str):
    keys = ('MM_URL', 'MM_BOT_TOKEN', 'MM_ALEX_USER_ID')
    if not all(os.environ.get(k) for k in keys):
        return None
    import handoff
    path = Path(os.environ.get('RUNNER_TEMP', '/tmp')) / 'fabric-mm.env'
    path.touch(mode=0o600)
    path.write_text(''.join(f'{k}={os.environ[k]}\n' for k in keys))
    mm = handoff.Mattermost(str(path))

    def notify(card):
        url = f'https://github.com/{repo}/issues/{card.number}#issuecomment-{card.question_id}'
        mm.notify(f'{repo}#{card.number}', card.question_id, f'Вопрос агента: {url}\nОтветьте в issue.')
    return notify


def main() -> int:
    repo = os.environ['PRODUCT_REPO']
    cfg = fabric_config.load(Path(os.environ['PRODUCT_DIR']) / '.fabric.yaml')
    token = os.environ.get('FABRIC_BOT_TOKEN', '')
    if not token:
        print('FABRIC_BOT_TOKEN не задан (нет Environment fabric-agent или секрета) — тик пропущен')
        return 0
    os.environ['GH_TOKEN'] = token  # design.py скачивает артефакт Design с этим токеном
    gh = GitHub(token)
    dry = os.environ.get('DRY_RUN', '').lower() in ('1', 'true')
    dispatcher = Dispatcher(gh, repo, cfg, bot=os.environ.get('FABRIC_BOT_LOGIN', 'pfbot13'), dry_run=dry,
                            design=design_hook(gh, repo), notify=mattermost_hook(repo))
    return dispatcher.tick()


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (fabric_config.ConfigError, board.BoardError) as exc:
        print(f'::error::{exc}', file=sys.stderr)
        sys.exit(1)
