"""Журнал измерений Actions. В issue пишем только числа и идентификаторы."""
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from http.client import HTTPException
import json
import math
import re
import resource
import time

import board
from github_api import GitHubError

PREFIX = '<!-- fabric:metrics:v1 '
ROLES = ('design', 'test-plan', 'test-review', 'code-plan', 'review', 'stub', 'updater', 'lead-plan', 'implementer', 'tester', 'coverage', 'lead-review', 'checks', 'agent')
FIELDS = ('seconds', 'cpu_s', 'rss_kib', 'input', 'output', 'usd')


@contextmanager
def measure(children=False):
    """CPU и максимум RSS процесса клиента или его завершившихся дочерних процессов (Linux)."""
    who = resource.RUSAGE_CHILDREN if children else resource.RUSAGE_SELF
    before, start, sample = resource.getrusage(who), time.monotonic(), {}
    try:
        yield sample
    finally:
        end = resource.getrusage(who)
        sample.update(at=datetime.now(timezone.utc).isoformat(timespec='seconds'),
                      seconds=time.monotonic() - start, rss_kib=end.ru_maxrss or None,
                      cpu_s=end.ru_utime + end.ru_stime - before.ru_utime - before.ru_stime)


def number(n):
    if type(n) in (float, int) and 0 <= n < 1e18 and math.isfinite(n):
        return n


def event(ident, role, *, model='', usage=None, prices=None, seconds=None, cpu_s=None, rss_kib=None, at=None):
    usage = usage if isinstance(usage, dict) else {}
    inp, out = usage.get('prompt_tokens'), usage.get('completion_tokens')
    if not all(type(v) is int and number(v) is not None for v in (inp, out)):
        inp = out = None
    elif usage.get('total_tokens', inp + out) != inp + out:
        inp = out = None
    rate = (prices or {}).get(model)
    usd = number(usage.get('cost_usd'))
    if usd is None and rate and inp is not None:
        usd = (inp * rate['input'] + out * rate['output']) / 1_000_000
    return dict(id=str(ident), role=role, at=at or datetime.now(timezone.utc).isoformat(timespec='seconds'),
                seconds=number(seconds), cpu_s=number(cpu_s), rss_kib=number(rss_kib),
                input=inp, output=out, usd=usd)


def marker(events):
    return PREFIX + json.dumps(events, separators=(',', ':'), allow_nan=False) + ' -->'


def read(comments, bot, issue):
    seen = {}
    for c in comments:
        body = c['body']
        if c['user']['login'] != bot or not body.startswith(PREFIX):
            continue
        try:
            if not body.endswith(' -->') or c.get('created_at') != c.get('updated_at'):
                raise ValueError
            events = json.loads(body[len(PREFIX):-4])
            if not isinstance(events, list) or not events:
                raise ValueError
            for row in events:
                if row['role'] not in ROLES or not isinstance(row['id'], str) or not row['id']:
                    raise ValueError
                stamp = datetime.fromisoformat(row['at'])
                if stamp.tzinfo is None:
                    raise ValueError
                event_row = dict(issue=issue, role=row['role'], id=row['id'],
                                 at=stamp.astimezone(timezone.utc).isoformat(),
                                 **{k: number(row.get(k)) for k in FIELDS})
                if seen.setdefault(row['id'], event_row) != event_row:
                    raise ValueError
        except (ValueError, KeyError, TypeError, OverflowError):
            raise ValueError('повреждена запись измерений Fabric') from None
    return list(seen.values())


def totals(rows):
    result = {}
    for key in FIELDS:
        # На VM тестов нет модели. К ней неприменимы ни токены, ни тариф провайдера.
        values = [r[key] for r in rows if key not in ('usd', 'input', 'output') or r['role'] != 'checks']
        result[key] = (max if key == 'rss_kib' else sum)(values) if values and None not in values else None
    return result


@dataclass
class Quality:
    repo: str
    completed: dict[int, str]  # номер → дата завершения UTC
    links: dict[int, set[int]]  # номер бага → номера задач


def collect_bugs(gh, repo, items, *, complete):
    """Снимок Projects и все bug issues репозитория, включая закрытые и отсутствующие на доске."""
    if not complete or gh is None:
        return None
    try:
        bugs, links, completed = set(), {}, {}
        issues = gh.paged(f'/repos/{repo}/issues?state=all&labels=bug&sort=created&direction=asc')
        for issue in issues:
            if 'pull_request' in issue:
                continue
            n = issue['number']
            if (type(n) is not int or n <= 0 or issue['html_url'] != f'https://github.com/{repo}/issues/{n}'
                    or not isinstance(issue['labels'], list) or not issue['labels']):
                return None
            labels = {label['name'].casefold() for label in issue['labels']}
            if 'bug' not in labels:
                continue
            bugs.add(n)
            if 'confirmed' not in labels:
                continue
            body = issue['body']
            for line in ('' if body is None else body).splitlines():
                if re.fullmatch(r'Bug-of:[ \t]*#[1-9][0-9]*(?:[ \t]*,[ \t]*#[1-9][0-9]*)*[ \t]*', line, re.I):
                    links.setdefault(n, set()).update(map(int, re.findall('[0-9]+', line)))
        for item in items:
            if board.status_of(item).casefold() != 'done':
                continue
            task = item['content']
            n = task['number']
            if type(n) is not int or n <= 0:
                return None
            if n in bugs or task['state'] == 'OPEN' or task['stateReason'] in ('NOT_PLANNED', 'DUPLICATE'):
                continue
            if task['state'] != 'CLOSED' or task['stateReason'] != 'COMPLETED':
                return None
            stamp = datetime.fromisoformat(task['closedAt'])
            if stamp.tzinfo is None:
                return None
            day = stamp.astimezone(timezone.utc).date().isoformat()
            if completed.setdefault(n, day) != day:
                return None
        return Quality(repo, completed, links)
    except (GitHubError, OSError, HTTPException, AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return None


def bug_report(quality, since, until):
    missing = ['## BUG RATE — н/д', '', 'Нет завершённых задач или выборка неполна.']
    if quality is None:
        return missing
    tasks = {n for n, day in quality.completed.items() if since <= day and (not until or day < until)}
    if not tasks:
        return missing
    pairs = defaultdict(list)
    unique = set()
    for bug, linked in quality.links.items():
        for task in tasks & linked:
            unique.add(bug)
            pairs[task].append(bug)

    def link(n):
        return f'[#{n}](https://github.com/{quality.repo}/issues/{n})'

    count, total = len(unique), len(tasks)
    lines = [f'## BUG RATE — {count} / {total} = {count / total:.6g}', '',
             'Уникальные подтверждённые баги на завершённую задачу.', '',
             '| Задача | Завершена, UTC | Подтверждённые баги |', '|---|---|---|']
    for task in sorted(tasks):
        refs = ', '.join(map(link, sorted(pairs[task]))) or '—'
        lines.append(f'| {link(task)} | {quality.completed[task]} | {refs} |')
    return lines


def dashboard(rows, since='', until='', *, quality=None):
    """Период [since, until) в UTC. Для качества — завершение, для затрат — время события."""
    try:
        if any(d and date.fromisoformat(d).isoformat() != d for d in (since, until)) or (until and since >= until):
            raise ValueError
    except ValueError:
        return '# Fabric\n\n## BUG RATE — н/д\n\nНеверные границы периода UTC.\n'
    lines = ['# Fabric', '', f'Период UTC [{since or "начало"}, {until or "сейчас"})', '',
             *bug_report(quality, since, until), '']
    if rows is None:
        return '\n'.join([*lines, '## Затраты, время и ресурсы — н/д', '', 'История измерений неполна.\n'])
    rows = [r for r in rows if since <= r['at'] and (not until or r['at'] < until)]
    lines += ['## Затраты, время и ресурсы', '',
             'Неполные суммы обозначены «н/д».',
             '', '| Период | Задача | Роль | Вызовы | с | CPU с | RSS КиБ | Вход | Выход | USD |',
             '|---|---|---|---:|---:|---:|---:|---:|---:|---:|']
    groups = defaultdict(list)
    for row in rows:
        day, task, role = row['at'][:10], '#' + str(row['issue']), row['role']
        for key in [('Всего', 'Все', 'Все'), (day, 'Все', 'Все'), ('Всего', task, 'Все'),
                    ('Всего', 'Все', role), (day, task, role)]:
            groups[key].append(row)
    for key, group in sorted(groups.items(), reverse=True):
        values = totals(group)
        cells = ['н/д' if n is None else f'{n:.6g}' for n in values.values()]
        lines.append('| ' + ' | '.join((*key, str(len(group)), *cells)) + ' |')
    if not rows:
        lines.extend(['', 'Измерений за этот период пока нет.'])
    return '\n'.join(lines) + '\n'
