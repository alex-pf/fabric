"""Offline review gate. No credentials, network or deployment operations."""

import argparse
import hashlib
import json
from datetime import datetime
from pathlib import Path
import re


class Blocked(ValueError):
    pass


def require(condition, reason):
    if not condition:
        raise Blocked(reason)


REPO = r'[A-Za-z0-9-]+/[A-Za-z0-9_.-]+'
POST_ID = r'[a-z0-9]{26}'
CHECKS = ('customer_issue', 'developer_issue', 'developer_card', 'developer_branch',
          'developer_pr', 'channel_membership', 'version_update', 'control_unchanged', 'handoff')


def match(value, pattern, field):
    require(isinstance(value, str) and re.fullmatch(pattern, value), field)
    return value


def validate_skills(data):
    skills = data['skills']
    control = match(skills['control_repo'], REPO, 'skills.control_repo')
    require(control.lower() != data['repo'].lower(), 'нужен другой проект')

    def inventory(field):
        names = skills[field]
        require(isinstance(names, list) and all(isinstance(n, str) and n.strip() for n in names)
                and len(set(names)) == len(names), 'skills.' + field)
        return set(names)

    common, local, other = (inventory(k) for k in ('common', 'local', 'control_local'))
    require(common and (local ^ other) and not common & (local | other), 'нет различимого локального навыка')
    require(inventory('before') == local, 'изменён локальный набор')
    require(inventory('selected') == inventory('returned') == common | local, 'набор проекта A')
    require(inventory('control') == common | other, 'набор проекта B')


def validate(data):
    require(isinstance(data, dict) and data.get('mode') == 'live', 'mode: требуется live')
    repo = match(data['repo'], REPO, 'repo')
    gh = re.escape('https://github.com/' + repo)
    match(data['board'], r'https://github\.com/(users|orgs)/[\w-]+/projects/[1-9]\d*', 'board')
    team = match(data['mm_team'], r'https://[\w.-]+(?::\d+)?(?:/[\w-]+)+', 'mm_team')
    post = re.escape(team + '/pl/') + POST_ID
    channel = match(data['channel'], POST_ID, 'channel')
    dev, customer = (match(data[k], r'[\w.-]+', k) for k in ('developer', 'customer'))
    require(dev.casefold() != customer.casefold(), 'роли совпали')
    used = set()

    def distinct(values):
        for value in values:
            require(value not in used, 'повтор ссылки: ' + value)
            used.add(value)

    flows = data['flows']
    for key in ('chat', 'board'):
        f = flows[key]
        match(f['issue'], gh + r'/issues/[1-9]\d*', key + '.issue')
        match(f['pr'], gh + r'/pull/[1-9]\d*', key + '.pr')
        for field in ('backlog', 'human_todo', 'returned'):
            match(f[field], post, key + '.' + field)
        distinct(f[k] for k in ('issue', 'pr', 'backlog', 'human_todo', 'returned'))
        if key == 'chat':
            distinct([match(f['intake'], post, 'chat.intake')])
        else:
            require(f['intake'] == f['issue'], 'board.intake')

    events = data['followup']
    require(isinstance(events, list) and len(events) == 4, 'нужны question, answer, ack, resume')
    issue = events[0]['issue']
    require(issue in {flows[k]['issue'] for k in ('chat', 'board')}, 'followup.issue')
    thread = match(events[0]['thread'], POST_ID, 'followup.thread')
    require(events[0]['ref'] == team + '/pl/' + thread, 'вопрос должен открывать тред')
    last = None
    for e, (kind, actor) in zip(events, [('question', dev), ('answer', customer), ('ack', dev), ('resume', dev)]):
        require((e['kind'], e['actor'], e['issue'], e['channel'], e['thread']) ==
                (kind, actor, issue, channel, thread), 'followup.' + kind)
        distinct([match(e['ref'], post, kind + '.ref')])
        stamp = datetime.fromisoformat(match(e['at'], r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z', kind + '.at')[:-1])
        require(last is None or stamp > last, 'порядок сообщений')
        last = stamp

    for key in CHECKS:
        match(data['evidence'][key], post, 'evidence.' + key)
    for key in ('previous', 'approved', 'running'):
        match(data[key], r'[0-9a-f]{40}', key)
    require(data['previous'] != data['approved'] == data['running'], 'версия не подтверждена')
    validate_skills(data)
    match(data['skills']['trace'], post, 'skills.trace')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('bundle', type=Path)
    parser.add_argument('--reviewed-sha256', help='Хеш пакета из независимого протокола проверки')
    args = parser.parse_args()
    try:
        raw = args.bundle.read_bytes()
        validate(json.loads(raw))
        require(hashlib.sha256(raw).hexdigest() == args.reviewed_sha256,
                'нет подтверждения проверяющего для этих байтов')
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as error:
        print(f'BLOCKED: {error}')
        return 1
    print('PASS: пакет соответствует протоколу ручной проверки')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
