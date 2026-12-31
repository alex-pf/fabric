"""Долговечное состояние одной задачи. Только Fabric пишет контрольные точки в issue."""
import json
import re

import design
from design import GateError
from handoff import MARK

PREFIX = '<!-- fabric:delivery:v1 '
GRANT = re.compile(r'<!-- fabric:dispatch (\d+) \S+ -->\n<!-- fabric:grant (\d+)(?: (test|code)( restart)?)? -->')
COLUMN = {'test': 'Test Dev', 'code': 'In Progress'}
DESIGN = re.compile(r'<!-- fabric:design:v3 ([a-f0-9]{64}) -->\n')


def record(state, question=''):
    # Маркер разбирается только в начале собственного сообщения бота. Логи проверок — данные.
    payload = json.dumps(state, ensure_ascii=False, separators=(',', ':')).replace('<', r'\u003c').replace('>', r'\u003e')
    if len(payload) > 55000:
        raise GateError('превышен размер контрольной точки')
    line = PREFIX + payload + ' -->'
    if question:
        return f'{MARK}\n{line}\n{question.replace("<!--", "&lt;!--")}\n\nОтветьте в этой issue.'
    return f'{line}\nFabric · этап `{state["phase"]}` · запуск {state["run"]}'


def checkpoint(body):
    line = body.removeprefix(MARK + '\n').split('\n', 1)[0]
    if line.startswith(PREFIX) and line.endswith(' -->'):
        return json.loads(line[len(PREFIX):-4])


def tests_block(state, *, done=False):
    """Список автотестов для описания задачи."""
    rows = [f'- [{"x" if done else " "}] **{t["id"]}** · {t["ac"]} · {t["name"]}' + ('' if t['red'] else ' _(прежнее поведение)_')
            + f' — `{t["file"]}`' for t in state['tests']]
    note = 'все проходят' if done else 'написаны до кода и пока не проходят'
    return f'<!-- fabric:tests -->\n## Автотесты\n\nВсего {len(rows)}, {note}.\n\n' + '\n'.join(rows) + '\n<!-- /fabric:tests -->'


def write_tests(gh, repo, number, state, *, done=False):
    path = f'/repos/{repo}/issues/{number}'
    body = gh.rest('GET', path).get('body') or ''
    wanted = design.statement(body).rstrip() + '\n\n' + tests_block(state, done=done)
    if wanted != body:
        gh.rest('PATCH', path, {'body': wanted})


HARMLESS = re.compile(r'\.github/.*|docs/.*|\.fabric\.yaml|[A-Za-z_-]+\.md')


def same_product(gh, repo, old, new):
    """main ушёл вперёд, но на код, тесты и зависимости это не влияет: например, обновилась версия Fabric."""
    diff = gh.rest('GET', f'/repos/{repo}/compare/{old}...{new}')
    files = diff.get('files') or []
    return (diff.get('status') == 'ahead' and len(files) < 300
            and all(HARMLESS.fullmatch(name) for f in files for name in (f['filename'], f.get('previous_filename')) if name))


def authorized(comments, bot, run):
    design.check_history(comments, bot)
    grant, state, design_id = None, {}, 0
    for comment in sorted(comments, key=lambda c: c['id']):
        if comment['user']['login'] != bot:
            continue
        body = comment['body']
        if DESIGN.match(body):
            design_id = comment['id']
        if body.startswith('<!-- fabric:dispatch '):
            grant = GRANT.match(body)
        if saved := checkpoint(body):
            state = saved
            grant = None
    if not design_id or not grant or (int(grant[1]), int(grant[2])) != (run, design_id):
        raise GateError('нет разрешения диспетчера на этот запуск и версию дизайна')
    return design_id, state, grant[3] or 'code', bool(grant[4])


def context(gh, repo, number, run, cfg, sha):
    """Проверяется и перед расходом, и перед записью. После старта ответы не сбрасывают одобренный дизайн."""
    import agent_stage
    import dataclasses
    comments = gh.paged(f'/repos/{repo}/issues/{number}/comments')
    ident, state, stage, restart = authorized(comments, agent_stage.bot_login(), run)
    if repo != design.REPO:
        raise GateError('Design подключён только для G1')
    try:
        issue = agent_stage.issue_context(gh, repo, number, cfg, comments=comments)
    except agent_stage.StageError as exc:
        raise GateError(str(exc)) from None
    if issue.question and not issue.answer:
        raise GateError('нет ответа человека на последний вопрос')
    fingerprint = design.digest([issue.title, issue.body, issue.design])
    if state:
        if (state['design_id'], state['fingerprint']) != (ident, fingerprint):
            raise GateError('изменились дизайн или постановка')
        if state['main'] != sha and not same_product(gh, repo, state['main'], sha):
            raise GateError('в main изменился код продукта')
        criteria = state['criteria']
    else:
        version, ctx, _ = design.collect(gh.rest, str(number), sha, until=ident)
        if DESIGN.match(issue.design)[1] != version:
            raise GateError('устаревший дизайн')
        criteria = ctx['критерии']
        design.validate(issue.design.split('\n\n', 1)[-1], criteria, visual=ctx.get('визуальная', False))
    import metrics
    import team
    # Пока у задачи нет своих коммитов, база — текущий main.
    base = sha if state.get('head', sha) == state.get('main', sha) else state['head']
    state = team.begin(state, stage, restart)
    used = [row['id'] for row in metrics.read(comments, agent_stage.bot_login(), number)]
    return dict(issue=dataclasses.asdict(issue), design_id=ident, criteria=criteria, state=state, used=used,
                fingerprint=fingerprint, main=sha, base_sha=base, stage=stage)


def publish_pr(gh, repo, issue, state):
    import agent_stage
    number = issue['number']
    branch = f'feature/{number}-delivery'
    tests = '\n'.join(f'- {t["id"]} · {t["ac"]} · {t["name"]}' for t in state['tests'])
    notes = '\n'.join('- ' + ' '.join(n.split()) for n in state['notes']) or 'Замечаний нет.'
    body = (f'Closes #{number}\n\n## Что сделано\n\n{state["reason"]}\n\n## Замечания ревью кода\n\n{notes}\n\n'
            f'## Автотесты, все проходят\n\n{tests}\n\nЗелёные проверки на `{state["head"]}`. Ожидается стенд.\n\n'
            f'[Дизайн]({issue["design_url"]})')
    payload = dict(title=f'feat: {issue["title"][:90]} (#{number})', body=agent_stage.neutralize(body))
    pr = agent_stage.find_pr(gh, repo, branch)
    if pr:
        if pr['user']['login'] != agent_stage.bot_login() or pr['head']['sha'] != state['head']:
            raise GateError('неожиданный автор или HEAD существующего PR')
        gh.rest('PATCH', f'/repos/{repo}/pulls/{pr["number"]}', payload)
    else:
        pr = gh.rest('POST', f'/repos/{repo}/pulls', dict(payload, head=branch, base='main'))
    # Новый HEAD — новая публикация стенда и новое ревью.
    for key in ('preview_run', 'preview_main', 'review_url'):
        state.pop(key, None)
    state.update(phase='preview', pr=pr['number'])
