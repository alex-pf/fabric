#!/usr/bin/env python3
"""Тик Actions по доске продукта. Состояние восстанавливается из комментариев бота в issue.

В delivery первый запуск требует Design Approved. Контрольные точки, повторы и ожидание
стенда остаются в In Progress. Старый маршрут без delivery описан в docs/actions-runner.md.
Окружение: PRODUCT_REPO, PRODUCT_DIR, FABRIC_BOT_TOKEN, необязательно DRY_RUN и MM_*.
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
import delivery
import design
import metrics
import preview
import team
from github_api import GitHub, GitHubError  # noqa: E402

QUICK_RETRIES = 2
AGENT_WORKFLOW = 'fabric-agent.yml'
MARK_HUMAN = '<!-- fabric:needs-human -->'
DISPATCH = re.compile(r'<!-- fabric:dispatch (\d+) (\S+) -->')
REQUEUE = re.compile(r'<!-- fabric:requeue (\S+) (fail|quota) -->')
QUOTA = re.compile(r'<!-- fabric:quota-until (\S+) -->')
DESIGN, DESIGN_REVIEW, DESIGN_APPROVED = 'Design', 'Design Review', 'Design Approved'
TEST_DEV, TEST_REVIEW = 'Test Dev', 'Test Review'
DESIGN_PREFIX = '<!-- fabric:design:v'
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
    design_id: int = 0             # последний опубликованный дизайн
    design_url: str = ''
    state: dict = dataclasses.field(default_factory=dict)
    design_ready: bool = False
    design_body: str = ''
    grant_id: int = 0
    grant_stage: str = ''          # этап последнего запуска: test или code
    grant_restart: bool = False    # последний запуск выполнял возврат человека
    commented: bool = False        # человек ответил после последней контрольной точки

    @property
    def waiting_human(self) -> bool:
        return bool(self.question_id) and not self.answered


def read_card(item: dict, comments: list, bot: str, humans: set) -> Card:
    design.check_history(comments, bot)
    card = Card(item=item, status=board.status_of(item), number=item['content']['number'])
    for c in sorted(comments, key=lambda c: c['id']):
        login, body = c['user']['login'], c['body'].strip()
        if login == bot:
            if saved := delivery.checkpoint(body):
                card.state, card.commented = saved, False
            if body.startswith(MARK_HUMAN):
                card.question_id, card.answered = c['id'], False
                card.fail_attempts, card.last_requeue = 0, None
            elif m := DISPATCH.match(body):
                grant = delivery.GRANT.match(body)
                card.grant_id = int(grant[2]) if grant else 0
                card.grant_stage, card.grant_restart = (grant[3] or 'code', bool(grant[4])) if grant else ('', False)
                card.run_id, card.run_at, card.quota_after_run = int(m[1]), parse_ts(m[2]), False
            elif m := REQUEUE.match(body):
                card.last_requeue = parse_ts(m[1])
                card.fail_attempts += m[2] == 'fail'
            elif m := QUOTA.match(body):
                card.quota_until, card.quota_after_run = parse_ts(m[1]), True
            elif body.startswith(DESIGN_PREFIX):
                card.design_body = c['body']
                card.design_ready = bool(delivery.DESIGN.match(body) and body.endswith('\nСтатус: готово'))
                card.design_id, card.design_url = c['id'], c.get('html_url') or ''
        elif login in humans and body:
            card.commented = True
            card.answered = card.answered or bool(card.question_id)
    return card


class Dispatcher:
    def __init__(self, gh, repo: str, cfg, *, bot: str = 'pfbot13', dry_run: bool = False, design=None,
                 notify=None, review=None, fresh=None, log=print):
        self.rows = []
        self.history_complete = False
        self.items, self.complete = [], False
        self.gh, self.repo, self.cfg, self.bot = gh, repo, cfg, bot
        self.fresh = fresh  # (номер, ID дизайна, тело) → дизайн соответствует текущим main и постановке
        self.dry_run, self.design, self.notify, self.review, self.log = dry_run, design, notify, review, log

    @property
    def gated(self) -> bool:
        """Этап design включён: агент стартует из Design Approved, а не из Todo."""
        return 'design' in self.cfg.stages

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

    def finished_with_pr(self, card: Card, run: dict) -> bool:
        """Агент закончил, PR открыт, а карточку в In Progress вернула автоматизация доски."""
        return (run.get('conclusion') == 'success' and not card.quota_after_run
                and board.linked_open_pr(self.gh, card.item['content']['id'], self.repo, card.number, self.bot) is not None)

    def current_candidate(self, card):
        state = card.state
        if (card.waiting_human or not card.design_ready or state.get('design_id') != card.design_id
                or card.grant_id != card.design_id or state.get('run') != card.run_id):
            return False
        issue = self.gh.rest('GET', f'/repos/{self.repo}/issues/{card.number}')
        return (issue['state'] == 'open' and 'pull_request' not in issue
                and issue['node_id'] == card.item['content']['id']
                and (issue.get('user') or {}).get('login') in self.cfg.trusted_authors
                and design.digest([issue['title'], design.statement(issue.get('body')), card.design_body]) == state.get('fingerprint'))

    def still_in(self, card):
        return board.issue_item(self.gh, self.cfg.board, card.item['content']['id']) == (card.item['id'], card.status)

    # ------------------------------------------------------------ колонки

    def merge_approved(self, card: Card) -> None:
        issue = card.item['content']
        if self.cfg.delivery:
            history = self.comments(card.number)
            card = read_card(card.item, history, self.bot, set(self.cfg.humans))
            url = card.state.get('review_url')
            if (not url or preview.ready(self.gh, self.repo, self.cfg, card.number, card.state, self.bot) != url
                    or not self.current_candidate(card)):
                self.log(f'#{card.number}: не подтверждены стенд и HEAD для merge')
                return
            pr = {'number': card.state['pr'], 'headRefOid': card.state['head']}
        else:
            pr = board.linked_open_pr(self.gh, issue['id'], self.repo, card.number, self.bot)
        if not pr:
            self.log(f'#{card.number}: в Approved нет открытого PR — пропуск')
            return
        if self.dry_run:
            self.log(f'dry-run: #{card.number} merge PR #{pr["number"]} + Done')
            return
        if not self.still_in(card):
            return
        params = {'merge_method': 'squash', 'sha': pr['headRefOid']}
        merged = self.gh.rest('PUT', f'/repos/{self.repo}/pulls/{pr["number"]}/merge', params)
        if merged.get('merged') is not True:
            return
        self.log(f'#{card.number}: PR #{pr["number"]} merged ({str(merged.get("sha", ""))[:8]})')
        self.move(card, 'Done')

    def requeue(self, card: Card) -> bool | None:
        limits = self.cfg.limits
        if self.gated and (not card.run_id or card.grant_id != card.design_id):
            self.log(f'#{card.number}: в In Progress без одобренного запуска — верните карточку в {DESIGN_REVIEW}')
            return
        if card.quota_after_run:
            reason, label = 'quota', 'квота провайдера, попытка не расходуется'
        else:
            last = (card.run_at or card.last_requeue) if self.cfg.delivery else card.last_requeue
            # Первые повторы сразу: тик уже разбужен завершением запуска, а расписание GitHub опаздывает на часы.
            quick = self.cfg.delivery and card.fail_attempts < QUICK_RETRIES
            if not quick and last and now() - last < timedelta(minutes=limits['resume_cooldown_minutes']):
                return
            if card.fail_attempts >= limits['max_resume_attempts']:
                self.log(f'#{card.number}: {card.fail_attempts} возобновлений не помогли — паркинг, нужен человек')
                self.comment(card.number, f'{MARK_HUMAN}\nАвтовозобновление исчерпало {card.fail_attempts} попыток '
                             '(см. журнал запусков fabric-agent). Задача остаётся в In Progress. Любой ответ в issue '
                             'снимает паузу и даёт новую серию попыток; при необходимости уточните в нём задачу.')
                return
            reason, label = 'fail', f'попытка {card.fail_attempts + 1}/{limits["max_resume_attempts"]}'
        if self.cfg.delivery:
            # Прерванный запуск остаётся в In Progress. Одобрение всегда даёт человек.
            self.comment(card.number, f'<!-- fabric:requeue {iso(now())} {reason} -->\nFabric: повтор ({label}).')
            return True
        queue = DESIGN_APPROVED if self.gated else 'Todo'
        self.log(f'#{card.number}: прерванная задача — возврат в {queue} ({label})')
        self.comment(card.number, f'<!-- fabric:requeue {iso(now())} {reason} -->\n'
                     f'Fabric: запуск агента прерван, задача возвращена в очередь ({label}).')
        self.move(card, queue)

    def design_step(self, card: Card) -> None:
        """Карточка в Design: запустить или дождаться модели Design; готовый дизайн — на ревью человеку."""
        if self.dry_run:  # Design платный и с побочными эффектами — в dry-run не трогаем
            self.log(f'dry-run: #{card.number} Design → {DESIGN_REVIEW} по готовности')
            return
        if self.design is None:
            self.log(f'#{card.number}: этап Design не подключён для {self.repo}')
            return
        outcome = self.design(card.item)
        outcome, url = (outcome, '') if isinstance(outcome, str) else outcome
        if outcome == 'pending':
            self.log(f'#{card.number}: Design выполняется')
        elif outcome == 'waiting':
            self.log(f'#{card.number}: Design задал вопрос человеку')
        elif outcome == 'ready':
            if self.cfg.delivery:
                saved = read_card(card.item, self.comments(card.number), self.bot, set(self.cfg.humans))
                expected = f'https://github.com/{self.repo}/issues/{card.number}#issuecomment-{saved.design_id}'
                if saved.waiting_human or not saved.design_ready or url != expected:
                    self.log(f'#{card.number}: не подтверждён готовый комментарий Design')
                    return
            self.move(card, DESIGN_REVIEW)
            card.status = DESIGN_REVIEW
            card.design_url = url or card.design_url
            card.design_id = int(url.rsplit('-', 1)[1]) if '#issuecomment-' in url else card.design_id
            self.log(f'#{card.number}: дизайн готов — {DESIGN_REVIEW}')
            self.review_notice(card)
        else:
            self.log(f'#{card.number}: Design закрыт ({outcome}) — вопрос человеку')
            self.comment(card.number, f'{MARK_HUMAN}\nFabric: дизайн не прошёл ворота ({outcome}). '
                         f'Карточка остаётся в {DESIGN}. Уточните задачу комментарием в issue — '
                         'следующий тик запустит Design заново.')

    def tests_ready(self, card: Card) -> None:
        """Тесты написаны и проверены: карточка ждёт решения человека в Test Review."""
        if not self.still_in(card):
            return
        if card.state.get('announced'):
            # Список уже объявлен, но перенос не удался, или карточку вернули без замечаний.
            self.move(card, TEST_REVIEW)
            self.log(f'#{card.number}: замечаний к тестам нет — {TEST_REVIEW}')
            return
        count = len(card.state['tests'])
        self.comment(card.number, delivery.record(dict(card.state, announced=True))
                     + f'\n\nАвтотесты готовы: {count}. Список — в описании задачи, код — в '
                     f'[ветке](https://github.com/{self.repo}/tree/feature/{card.number}-delivery/test/issue_{card.number}). '
                     f'Одобрить — перенести в {DESIGN_APPROVED}, начнётся разработка. Доработать — комментарий и перенос в {TEST_DEV}.')
        self.move(card, TEST_REVIEW)
        self.log(f'#{card.number}: автотесты готовы — {TEST_REVIEW}')

    def review_notice(self, card: Card) -> None:
        """Уведомление «дизайн ждёт ревью»; повторы отсекает сам транспорт по ID дизайна."""
        if self.review is None or self.dry_run:
            return
        if not card.design_id:
            self.log(f'#{card.number}: в {DESIGN_REVIEW}, но опубликованного дизайна нет')
            return
        url = card.design_url or f'https://github.com/{self.repo}/issues/{card.number}#issuecomment-{card.design_id}'
        try:
            self.review(card, url)
        except Exception as exc:  # noqa: BLE001 — уведомление не обязательно, повторим на следующем тике
            self.log(f'#{card.number}: уведомление о ревью дизайна не отправлено ({type(exc).__name__})')

    def start(self, card: Card, *, restart: bool = False) -> bool:
        """Запуск агента по задаче. True — запуск состоялся. `restart` — человек вернул готовый этап."""
        testing = card.status == TEST_DEV
        column = TEST_DEV if testing else 'In Progress'
        if 'develop' not in self.cfg.stages:
            return False
        if self.cfg.delivery and (not card.design_ready or card.state.get('design_id', card.design_id) != card.design_id):
            self.log(f'#{card.number}: нет подтверждённого дизайна для разработки')
            return False
        if self.cfg.delivery and card.status == DESIGN_APPROVED and card.state.get('phase') != 'tests-ready':
            self.log(f'#{card.number}: разработка ждёт готовых автотестов')
            return False
        if self.gated and not self.still_in(card):
            return False
        if (self.cfg.delivery and not card.state and self.fresh and not self.dry_run
                and not self.fresh(card.number, card.design_id, card.design_body)):
            self.log(f'#{card.number}: main или постановка изменились после дизайна — нужен новый дизайн')
            self.comment(card.number, f'Fabric: после публикации дизайна изменились main или постановка. '
                         f'Карточка возвращена в {DESIGN}: новая версия снова придёт на одобрение.')
            self.move(card, DESIGN)
            return False
        fresh_tests = testing and not card.run_id  # человек только что одобрил дизайн
        if self.cfg.delivery and card.run_id and card.state and card.state.get('run') != card.run_id:
            # Прошлый запуск не оставил контрольной точки: повторяем его же, с лимитом попыток.
            restart = False
            repeat = card.grant_restart and card.grant_stage == ('test' if testing else 'code')
        else:
            repeat = restart
        if self.cfg.delivery and card.status in (TEST_DEV, 'In Progress') and not restart and not fresh_tests and (
                card.state.get('run') != card.run_id or card.state.get('phase') == 'accepted'):
            if not card.run_id or card.grant_id != card.design_id or not self.requeue(card):
                return False
        if self.dry_run:
            self.log(f'dry-run: #{card.number} → {column}, запуск {AGENT_WORKFLOW}')
            return True
        if card.status != column:
            self.move(card, column)
        try:
            result = self.gh.rest('POST', f'/repos/{self.repo}/actions/workflows/{AGENT_WORKFLOW}/dispatches',
                                  {'ref': 'main', 'inputs': {'issue': str(card.number)}, 'return_run_details': True})
        except Exception:
            if self.cfg.delivery:
                self.comment(card.number, f'{MARK_HUMAN}\nНе удалось подтвердить запуск. Проверьте Actions '
                             'и верните карточку в Design Approved после завершения запуска.')
            raise
        run_id = result.get('workflow_run_id') or 0
        if self.cfg.delivery and (type(run_id) is not int or run_id < 1):
            self.comment(card.number, f'{MARK_HUMAN}\nGitHub не подтвердил ID запуска. Проверьте Actions '
                         'и верните карточку в Design Approved после завершения запуска.')
            return True
        stage = f' {"test" if testing else "code"}{" restart" if repeat else ""}' if self.cfg.delivery else ''
        grant = f'<!-- fabric:grant {card.design_id}{stage} -->\n' if self.gated else ''
        self.comment(card.number, f'<!-- fabric:dispatch {run_id} {iso(now())} -->\n{grant}'
                     f'Fabric: {"автотесты переданы" if testing else "задача передана"} агенту `{self.cfg.engine.name}/{self.cfg.engine.model}`'
                     + (f', [запуск](https://github.com/{self.repo}/actions/runs/{run_id}).' if run_id else '.'))
        self.log(f'#{card.number}: запуск агента {run_id or "(id не вернулся)"}')
        return True

    # ------------------------------------------------------------ тик

    def tick(self) -> int:
        snapshot, complete = board.fetch_snapshot(self.gh, self.cfg.board)
        items = [it for it in snapshot
                 if f"{it['content']['repository']['owner']['login']}/{it['content']['repository']['name']}" == self.repo]
        self.items, self.complete = items, complete
        self.history_complete = complete
        items = list({it['content']['id']: it for it in items}.values())
        items = [it for it in items if (it['content'].get('author') or {}).get('login') in self.cfg.trusted_authors]
        humans = set(self.cfg.humans)
        errors = 0
        for item in [it for it in items if board.status_of(it).lower() == 'approved'
                     and it['content'].get('state') != 'CLOSED']:
            try:
                self.merge_approved(read_card(item, [], self.bot, humans))
            except Exception as exc:  # noqa: BLE001 — одна карточка не роняет тик
                errors += 1
                self.log(f'#{item["content"]["number"]}: Approved — ошибка {type(exc).__name__}: {exc}')

        watched = {'todo', 'in progress'}
        if self.gated:
            watched |= {DESIGN.lower(), DESIGN_REVIEW.lower(), DESIGN_APPROVED.lower()}
        if self.cfg.delivery:
            watched |= {TEST_DEV.lower()}
        cards = []
        for item in items:
            watched_item = board.status_of(item).lower() in watched and item['content'].get('state') != 'CLOSED'
            if watched_item or self.cfg.delivery:
                try:
                    number = item['content']['number']
                    comments = self.comments(number)
                    self.rows.extend(metrics.read(comments, self.bot, number))
                    if watched_item:
                        cards.append(read_card(item, comments, self.bot, humans))
                except Exception as exc:  # noqa: BLE001
                    self.history_complete = False
                    errors += 1
                    self.log(f'#{item["content"]["number"]}: не прочитана история issue ({type(exc).__name__})')

        busy, resume, returned = False, [], set()
        # Начатые и не слитые задачи. Карточка в Test Dev без запуска ещё только ждёт очереди.
        waiting = {c.number for c in cards if c.status == TEST_DEV and not c.run_id}
        started = self.ahead(items) - waiting if self.cfg.delivery else set()
        for card in cards:
            if card.waiting_human:
                self.log(f'#{card.number}: ждёт ответа человека')
                if self.notify is not None and not self.dry_run:
                    try:
                        self.notify(card)
                    except Exception as exc:  # noqa: BLE001 — уведомление не обязательно
                        self.log(f'#{card.number}: уведомление не отправлено ({type(exc).__name__})')
                continue
            status = card.status.lower()
            if self.gated and status in (DESIGN.lower(), DESIGN_REVIEW.lower()):
                try:
                    self.design_step(card) if status == DESIGN.lower() else self.review_notice(card)
                except Exception as exc:  # noqa: BLE001
                    errors += 1
                    self.log(f'#{card.number}: {card.status} — ошибка {type(exc).__name__}: {exc}')
                continue
            if self.cfg.delivery and card.status == DESIGN_APPROVED and card.design_ready and card.state.get('phase') != 'tests-ready':
                if started - {card.number} or not self.still_in(card):
                    continue
                # Дизайн одобрен привычной колонкой, но тестов ещё нет: сначала они.
                self.log(f'#{card.number}: дизайн одобрен, тестов ещё нет — {TEST_DEV}')
                try:
                    self.move(card, TEST_DEV)
                    if not self.dry_run:
                        card.status = card.item['fieldValueByName']['name'] = TEST_DEV
                except Exception as exc:  # noqa: BLE001
                    errors += 1
                    self.log(f'#{card.number}: перенос не удался ({type(exc).__name__})')
                    continue
            if card.status not in ('In Progress', TEST_DEV):
                continue
            try:
                run = self.last_run(card)
                if run.get('status') in ACTIVE:
                    busy = True
                    self.log(f'#{card.number}: агент работает (запуск {card.run_id})')
                elif card.status == TEST_DEV:
                    if card.state.get('phase') == 'tests-ready' and card.state.get('run') == card.run_id and not card.commented:
                        self.tests_ready(card)
                    else:
                        if card.state.get('phase') in ('tests-ready', 'preview'):
                            returned.add(card.number)
                        resume.append(card)
                elif self.cfg.delivery and card.state.get('phase') in team.TEST_PHASES and card.grant_stage != 'code':
                    # Начать разработку может только перенос в Design Approved: это одобрение тестов.
                    back = TEST_REVIEW if card.state.get('announced') else TEST_DEV
                    self.log(f'#{card.number}: автотесты не одобрены — возврат в {back}')
                    self.move(card, back)
                elif self.cfg.delivery:
                    if card.state.get('phase') == 'preview' and card.state.get('review_url') and card.commented:
                        self.log(f'#{card.number}: человек вернул задачу с замечаниями — доработка')
                        returned.add(card.number)
                        resume.append(card)
                    elif card.state.get('phase') == 'preview':
                        if not self.current_candidate(card):
                            self.log(f'#{card.number}: изменились условия приёмки')
                            continue
                        def save_preview(state):
                            self.comment(card.number, delivery.record(state))

                        url = preview.ready(self.gh, self.repo, self.cfg, card.number, card.state, self.bot,
                                            save=None if self.dry_run else save_preview)
                        if url and self.still_in(card):
                            if card.state.get('review_url') != url:
                                notice = delivery.record(dict(card.state, review_url=url))
                                self.comment(card.number, notice + f'\nСтенд проверен [открыть]({url}) · SHA `{card.state["head"]}`')
                            self.move(card, board.REVIEW)
                        else:
                            self.log(f'#{card.number}: ждём доступный стенд для принятого SHA')
                    elif card.run_id:
                        resume.append(card)
                elif self.finished_with_pr(card, run):
                    self.log(f'#{card.number}: PR готов, карточка возвращается в ревью')
                    self.move(card, board.REVIEW)
                else:
                    self.requeue(card)
            except Exception as exc:  # noqa: BLE001
                errors += 1
                self.log(f'#{card.number}: {card.status} — ошибка {type(exc).__name__}: {exc}')

        pause = max((c.quota_until for c in cards if c.quota_until), default=None)
        paused = bool(pause and pause > now())
        if self.gated:
            errors += self.start_design(cards, paused)
        queue = DESIGN_APPROVED if self.gated else 'Todo'
        todo = resume + [c for c in cards if c.status.lower() == queue.lower() and not c.waiting_human]
        if self.cfg.delivery and (ahead := self.ahead(items)):
            # База всех задач — один SHA main: параллельная разработка устарела бы после первого слияния.
            todo = [c for c in todo if c.state or not started - {c.number}]
            self.log('в работе или на приёмке: ' + ', '.join(f'#{n}' for n in sorted(ahead)) + ' — остальные ждут')
        if not todo:
            self.log(f'{queue} пуст — тик без запусков агента')
        elif busy:
            self.log('агент уже работает — новые задачи ждут')
        elif paused:
            self.log(f'пауза по квоте провайдера до {iso(pause)} — старты не идут')
        else:
            for card in todo:
                try:
                    if self.start(card, restart=card.number in returned):
                        break
                except Exception as exc:  # noqa: BLE001
                    errors += 1
                    self.log(f'#{card.number}: запуск не удался ({type(exc).__name__}: {exc})')
                    break
        return 1 if errors else 0

    @staticmethod
    def ahead(items: list) -> set:
        """Открытые задачи от начала тестов до слияния."""
        return {it['content']['number'] for it in items if it['content'].get('state') != 'CLOSED'
                and board.status_of(it).lower() in ('test dev', 'test review', 'in progress', 'need review', 'in review', 'approved')}

    def start_design(self, cards: list, paused: bool) -> int:
        """Todo → Design: одна задача за раз, пока предыдущий Design не готов или не ждёт человека."""
        todo = [c for c in cards if c.status == 'Todo' and not c.waiting_human]
        if not todo:
            return 0
        if any(c.status.lower() == DESIGN.lower() and not c.waiting_human for c in cards):
            self.log('Design уже выполняется — Todo ждёт')
            return 0
        if self.cfg.delivery and (self.ahead(self.items) or any(c.status in (DESIGN_REVIEW, DESIGN_APPROVED) for c in cards)):
            self.log('предыдущая задача ещё не слита — Design следующей ждёт, чтобы не устареть')
            return 0
        if paused:
            self.log('пауза по квоте провайдера — Design не стартует')
            return 0
        card = todo[0]
        try:
            self.move(card, DESIGN)
            card.status = DESIGN
            self.design_step(card)
        except Exception as exc:  # noqa: BLE001
            self.log(f'#{card.number}: Design не запущен ({type(exc).__name__}: {exc})')
            return 1
        return 0


def design_hook(gh, repo: str):
    """Существующий этап Design (design.py, OpenAI, G1) через API бота."""
    import design

    def api(method, path, payload=None):
        return gh.rest(method, path, payload)

    def run(item):
        """(исход, URL дизайна): ready | pending | waiting | unsupported: … | gate: …."""
        if repo != design.REPO:
            return 'unsupported: Design пока подключён только для ' + design.REPO, ''
        try:
            url = design.ensure(api, item, issue_only=True)
        except design.Pending:
            return 'pending', ''
        except design.Waiting:
            return 'waiting', ''
        except design.GateError as exc:
            return f'gate: {exc}', ''
        return 'ready', url
    return run


def fresh_hook(gh, repo: str):
    def fresh(number, design_id, body):
        match = delivery.DESIGN.match(body)
        if repo != design.REPO or not match:
            return True  # решает проверка перед расходом в delivery.context
        return design.collect(gh.rest, str(number), design.main_sha(gh.rest), until=design_id)[0] == match[1]
    return fresh


def mattermost_hooks(repo: str):
    """(вопрос человеку, дизайн на ревью) — личные сообщения владельцу через REST Mattermost, без модели."""
    keys = ('MM_URL', 'MM_BOT_TOKEN', 'MM_ALEX_USER_ID')
    if not all(os.environ.get(k) for k in keys):
        return None, None
    import handoff
    path = Path(os.environ.get('RUNNER_TEMP', '/tmp')) / 'fabric-mm.env'
    path.touch(mode=0o600)
    path.write_text(''.join(f'{k}={os.environ[k]}\n' for k in keys))
    mm = handoff.Mattermost(str(path))

    def notify(card):
        url = f'https://github.com/{repo}/issues/{card.number}#issuecomment-{card.question_id}'
        mm.post(f'{repo}#{card.number}:{card.question_id}', f'Вопрос агента: {url}\nОтветьте в issue.')

    def review(card, url):
        title = card.item['content'].get('title') or ''
        mm.post(f'{repo}#{card.number}:design-review:{card.design_id}',
                f'{repo}#{card.number} «{title}»: дизайн готов и ждёт ревью.\n{url}\n\n'
                f'Одобрить — перенести карточку в {DESIGN_APPROVED}. Переделать — комментарий в issue '
                f'и перенос карточки в {DESIGN}.')
    return notify, review


def write_summary(rows, quality):
    with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as summary:
        summary.write(metrics.dashboard(rows, os.environ.get('DASHBOARD_SINCE', ''),
                                        os.environ.get('DASHBOARD_UNTIL', ''), quality=quality))


def main() -> int:
    repo = os.environ['PRODUCT_REPO']
    cfg = fabric_config.load(Path(os.environ['PRODUCT_DIR']) / '.fabric.yaml')
    report = cfg.delivery and os.environ.get('GITHUB_STEP_SUMMARY')
    token = os.environ.get('FABRIC_BOT_TOKEN', '')
    if not token:
        if report:
            write_summary(None, None)
        print('FABRIC_BOT_TOKEN не задан (нет Environment fabric-agent или секрета) — тик пропущен')
        return 0
    os.environ['GH_TOKEN'] = token  # design.archive скачивает артефакты Design и preview
    gh = GitHub(token)
    dry = os.environ.get('DRY_RUN', '').lower() in ('1', 'true')
    notify, review = mattermost_hooks(repo)
    dispatcher = Dispatcher(gh, repo, cfg, bot=os.environ.get('FABRIC_BOT_LOGIN', 'pfbot13'), dry_run=dry,
                            design=design_hook(gh, repo), notify=notify, review=review,
                            fresh=fresh_hook(gh, repo))
    try:
        return dispatcher.tick()
    finally:
        if report:
            reader = os.environ.get('DASHBOARD_TOKEN')
            quality = metrics.collect_bugs(GitHub(reader) if reader else None, repo,
                                           dispatcher.items, complete=dispatcher.complete)
            write_summary(dispatcher.rows if dispatcher.history_complete else None, quality)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (fabric_config.ConfigError, board.BoardError) as exc:
        print(f'::error::{exc}', file=sys.stderr)
        sys.exit(1)
