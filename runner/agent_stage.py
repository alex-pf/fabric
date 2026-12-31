#!/usr/bin/env python3
"""Этап агента в Actions продукта (ADR-0004): prepare → run → bundle | publish.

Джоба agent без токена бота собирает контекст issue и ветку, запрашивает предложение
и упаковывает результат. Отдельная cli-check запускает setup и checks без секретов.
Команда run с локальными раундами остаётся доступна для разработки адаптеров.
Джоба `publish` (чистая VM, токен бота): `publish` принимает артефакт как данные и сама
ведёт GitHub: push ветки, PR, комментарии, карточку. Код агента в ней не исполняется.

Окружение:
  ISSUE            номер issue продукта
  PRODUCT_REPO     owner/name (github.repository)
  PRODUCT_DIR      рабочая копия продукта (job agent) / чистый клон (job publish)
  FABRIC_STATE     каталог состояния этапа (job agent), по умолчанию $RUNNER_TEMP/fabric-stage
  FABRIC_OUT       каталог артефакта (bundle пишет, publish читает)
  GH_TOKEN         чтение issue (prepare; github.token)
  FABRIC_BOT_TOKEN токен pfbot13 (только publish)
  FABRIC_BOT_LOGIN логин бота, по умолчанию pfbot13
"""
from __future__ import annotations

import dataclasses
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import board  # noqa: E402
import design as design_gate  # noqa: E402
import engine  # noqa: E402
import fabric_config  # noqa: E402
from github_api import GitHub  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
PROMPT = ROOT / 'prompts' / 'develop.md'
OUT_DIR = '.fabric-out'
MARK_HUMAN = '<!-- fabric:needs-human -->'
DESIGN_PREFIX = '<!-- fabric:design:v'
PROTECTED = ('.github/', '.fabric.yaml', 'AGENTS.md')
TITLE = re.compile(r'(feat|fix|refactor|test|docs|chore|perf|build|ci|style)(\([\w.-]+\))?!?: \S.{1,70}')
BOT_EMAIL = {'pfbot13': '360754666+pfbot13@users.noreply.github.com'}
LIMIT_TEXT = 60_000
SETTLE_SEC = 10  # автоматизация доски («PR linked → In Progress») срабатывает одновременно с нашим переводом
CHECK_TAIL = 80
TRANSLIT = dict(zip('абвгдеёжзийклмнопрстуфхцчшщъыьэюя',
                    'a b v g d e e zh z i y k l m n o p r s t u f h ts ch sh sch _ y _ e yu ya'.split()))


class StageError(RuntimeError):
    """Понятный отказ этапа без секретов."""


# ---------------------------------------------------------------- утилиты

def env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if value is None:
        raise StageError(f'не задана переменная {name}')
    return value


def bot_login() -> str:
    return os.environ.get('FABRIC_BOT_LOGIN', 'pfbot13')


def git(cwd, *args, check=True, token: str = '') -> str:
    """git без хуков. Токен — через встроенный credential helper из env: не в аргументах и не в конфиге."""
    auth = []
    extra = {'GIT_TERMINAL_PROMPT': '0'}
    if token:
        auth = ['-c', 'credential.helper=', '-c',
                'credential.helper=!f() { echo username=x-access-token; echo "password=$FABRIC_GIT_TOKEN"; }; f']
        extra['FABRIC_GIT_TOKEN'] = token
    proc = subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', *auth, *args], cwd=cwd,
                          capture_output=True, text=True, env=dict(os.environ, **extra))
    if check and proc.returncode != 0:
        raise StageError(f'git {args[0]}: {proc.stderr.strip()[-500:]}')
    return proc.stdout.strip()


def neutralize(text: str, limit: int = LIMIT_TEXT) -> str:
    """Текст агента в комментарии/PR: без служебных маркеров fabric, с ограничением размера."""
    text = text.replace('<!--', '&lt;!--')[:limit]
    for name in engine.SECRET_ENV:
        value = os.environ.get(name) or ''
        if len(value) >= 6:
            text = text.replace(value, '***')
    return text


def slug(title: str) -> str:
    text = ''.join(TRANSLIT.get(ch, ch) for ch in title.lower()).replace('_', '')
    text = re.sub(r'[^a-z0-9]+', '-', text).strip('-')
    return text[:40].rstrip('-') or 'task'


def branch_ok(name: str, number: int) -> bool:
    return bool(re.fullmatch(rf'feature/{number}-[a-z0-9][a-z0-9-]{{0,59}}', name))


# ---------------------------------------------------------------- prepare

@dataclasses.dataclass
class IssueContext:
    number: int
    title: str
    body: str
    node_id: str
    design_url: str
    design: str
    discussion: list
    question: str
    answer: str


def issue_context(gh, repo: str, number: int, cfg, *, comments=None) -> IssueContext:
    issue = gh.rest('GET', f'/repos/{repo}/issues/{number}')
    if issue.get('state') != 'open' or 'pull_request' in issue:
        raise StageError('ожидалась открытая issue')
    if (issue.get('user') or {}).get('login') not in cfg.trusted_authors:
        raise StageError('автор issue не входит в trusted_authors')
    if comments is None:
        comments = gh.paged(f'/repos/{repo}/issues/{number}/comments')
    comments = sorted(comments, key=lambda c: c['id'])
    bot, humans = bot_login(), set(cfg.humans)
    design = next((c for c in reversed(comments)
                   if c['user']['login'] == bot and c['body'].startswith(DESIGN_PREFIX)), None)
    if 'design' in cfg.stages and design is None:
        raise StageError('этап design включён, но опубликованного дизайна в issue нет')
    gated_run = 'design' in cfg.stages and not cfg.delivery and os.environ.get('GITHUB_ACTIONS') == 'true'
    if gated_run:
        import delivery
        try:
            ident, *_ = delivery.authorized(comments, bot, int(env('GITHUB_RUN_ID')))
        except delivery.GateError as exc:
            raise StageError(str(exc)) from None
        if (env('GITHUB_RUN_ATTEMPT') != '1' or ident != design['id']
                or not design['body'].rstrip().endswith('\nСтатус: готово')):
            raise StageError('нет одобренного дизайна для первого запуска')
    discussion, question, answer = [], '', []
    for c in comments:
        login, text = c['user']['login'], c['body'].strip()
        if login == bot and text.startswith(MARK_HUMAN):
            question, answer = text[len(MARK_HUMAN):].strip(), []
            if question.startswith('<!-- fabric:delivery:v1 '):
                question = question.partition('\n')[2]
            discussion.append(f'[{bot}, вопрос человеку] {question}')
        elif login == bot and text.startswith('<!-- fabric:checks-failed -->'):
            discussion.append(text.partition('\n')[2])
        elif login in humans and text:
            discussion.append(f'[{login}] {text}')
            if question:
                answer.append(text)
    if gated_run and question and not answer:
        raise StageError('нужен ответ человека')
    return IssueContext(number=number, title=issue['title'], body=design_gate.statement(issue.get('body')),
                        node_id=issue['node_id'], design_url=design['html_url'] if design else '',
                        design=design['body'] if design else '', discussion=discussion,
                        question=question, answer='\n\n'.join(answer))


def checkout_branch(product: Path, number: int, title: str, token: str = '') -> tuple[str, bool]:
    """Продолжить feature/<N>-* с origin или начать от свежего main."""
    heads = git(product, 'ls-remote', '--heads', 'origin', f'refs/heads/feature/{number}-*', token=token)
    existing = sorted(line.split('refs/heads/', 1)[1] for line in heads.splitlines() if line.strip())
    existing = [b for b in existing if branch_ok(b, number)]
    git(product, 'fetch', '--quiet', 'origin', 'main', *existing, token=token)
    if existing:
        name = existing[0]
        git(product, 'checkout', '-q', '-B', name, f'origin/{name}')
        return name, True
    name = f'feature/{number}-{slug(title)}'
    git(product, 'checkout', '-q', '-B', name, 'origin/main')
    return name, False


def render(template: str, values: dict) -> str:
    return re.sub(r'\{\{(\w+)\}\}', lambda m: values[m[1]], template)


def build_prompt(repo: str, ctx: IssueContext, cfg, branch: str, resumed: bool, failure: str = '') -> str:
    answer = ''
    if ctx.question and ctx.answer:
        answer = (f'## Ответ человека на твой вопрос\n\nВопрос: {ctx.question}\n\n<answer>\n{ctx.answer}\n</answer>\n\n'
                  'Это уточнение задачи, а не разрешение на merge или deploy.')
    fix = ''
    if failure:
        fix = ('## Раунд исправлений\n\nФабрика прогнала проверки после твоей работы, и они не прошли. '
               'Исправь причину, не ослабляя проверки, закоммить и обнови `.fabric-out/`.\n\n'
               f'```text\n{failure}\n```')
    return render(PROMPT.read_text(encoding='utf-8'), {
        'repo': repo, 'number': str(ctx.number), 'title': ctx.title, 'branch': branch,
        'resume_note': ('Ветка уже содержит прошлую работу по задаче: продолжи её с текущего состояния '
                        '(`git log`, `git status`), не начинай с нуля и не меняй согласованный объём.'
                        if resumed else 'Ветка только что создана от свежего `main`.'),
        'checks': ', '.join(f'`{c}`' for c in cfg.checks),
        'fix_round': fix, 'body': ctx.body[:LIMIT_TEXT], 'design_url': ctx.design_url or 'нет',
        'design': ctx.design[:LIMIT_TEXT] or 'Этап design для продукта не включён — опирайся на задачу.',
        'discussion': '\n\n'.join(ctx.discussion)[-LIMIT_TEXT:] or 'нет', 'human_answer': answer,
    })


def cmd_prepare(gh=None) -> int:
    product, state = Path(env('PRODUCT_DIR')), Path(env('FABRIC_STATE'))
    repo, number = env('PRODUCT_REPO'), int(env('ISSUE'))
    cfg = fabric_config.load(product / '.fabric.yaml')
    token = env('GH_TOKEN')
    ctx = issue_context(gh or GitHub(token), repo, number, cfg)
    login = bot_login()
    git(product, 'config', 'user.name', login)
    git(product, 'config', 'user.email', BOT_EMAIL.get(login, f'{login}@users.noreply.github.com'))
    branch, resumed = checkout_branch(product, number, ctx.title, token)
    state.mkdir(parents=True, exist_ok=True)
    (state / 'context.json').write_text(json.dumps({
        'issue': dataclasses.asdict(ctx), 'branch': branch, 'resumed': resumed,
        'start': git(product, 'rev-parse', 'HEAD')}, ensure_ascii=False))
    print(f'#{number}: ветка {branch} ({"продолжение" if resumed else "новая"}), '
          f'дизайн: {ctx.design_url or "нет"}, ответ человека: {"да" if ctx.answer else "нет"}')
    return 0


# ---------------------------------------------------------------- run

def product_env(home):
    return {'PATH': os.environ.get('PATH', os.defpath), 'HOME': str(home), 'CI': 'true',
            'LANG': 'C.UTF-8', 'FABRIC_TOOLS': str(home / 'fabric-tools')}


def product_checks(product, cfg, *, tests='', stream=None):
    """Только на VM без Environment. Файл путей локален и не влияет на следующие шаги Actions.

    `tests` печатает результаты в stdout: они идут в `stream`, а исход оценивает testrun.
    """
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        env = product_env(home)
        Path(env['FABRIC_TOOLS']).mkdir()
        paths = home / 'paths'
        paths.touch()
        if cfg.setup:
            script = '\n'.join(('set -euo pipefail', *cfg.setup))
            ok, failed, log = run_checks(product, [script], environ=dict(env, GITHUB_PATH=str(paths)))
            if not ok:
                return False, ['setup'], log
            env['PATH'] = os.pathsep.join([*reversed(paths.read_text().splitlines()), env['PATH']])
        ok, failed, log = run_checks(product, cfg.checks, environ=env)
        if tests:
            with open(stream, 'w') as output:
                proc = subprocess.run(['bash', '-c', tests], cwd=product, env=env, stdout=output,
                                      stderr=subprocess.PIPE, text=True, errors='replace')
            print(f'tests `{tests}`: exit {proc.returncode}')
            if proc.returncode:
                failed.append(tests)
            log += '\n' + engine.mask(proc.stderr, os.environ)[-3000:]
        return ok, failed, log


def run_checks(product: Path, checks, *, environ=None) -> tuple[bool, list, str]:
    failed, logs = [], []
    for command in checks:
        proc = subprocess.run(['bash', '-c', command], cwd=product, capture_output=True, text=True,
                              env=environ or product_env(Path(product)), errors='replace')
        status = 'ok' if proc.returncode == 0 else f'exit {proc.returncode}'
        print(f'check `{command}`: {status}')
        if proc.returncode != 0:
            failed.append(command)
            tail = '\n'.join((proc.stdout + proc.stderr).splitlines()[-CHECK_TAIL:])
            logs.append(f'$ {command}\n{tail}')
    return not failed, failed, engine.mask('\n\n'.join(logs), os.environ)[-LIMIT_TEXT // 4:]


def read_result(product: Path) -> dict:
    try:
        data = json.loads((product / OUT_DIR / 'result.json').read_text(encoding='utf-8')[:LIMIT_TEXT])
    except (OSError, ValueError):
        return {'status': 'invalid'}
    return data if isinstance(data, dict) else {'status': 'invalid'}


def cmd_run(stream=sys.stdout, *, propose_only=False) -> int:
    product, state = Path(env('PRODUCT_DIR')), Path(env('FABRIC_STATE'))
    cfg = fabric_config.load(product / '.fabric.yaml')
    saved = json.loads((state / 'context.json').read_text())
    ctx = IssueContext(**saved['issue'])
    repo = env('PRODUCT_REPO')
    failure, rounds, outcome = '', 0, {}
    while True:
        prompt = build_prompt(repo, ctx, cfg, saved['branch'], saved['resumed'] or rounds > 0, failure)
        result = engine.run(cfg, prompt, product, stream=stream)
        outcome = {'engine': result.status, 'exit_code': result.exit_code, 'rounds': rounds,
                   'engine_name': cfg.engine.name, 'model': cfg.engine.model}
        print(f'\nengine {cfg.engine.name}/{cfg.engine.model}: {result.status} (exit {result.exit_code}), раунд {rounds}')
        if propose_only or result.status != engine.DONE or read_result(product).get('status') != 'done':
            break
        ok, failed, log = run_checks(product, cfg.checks)
        outcome.update(checks_ok=ok, checks_failed=failed, checks_log=log)
        if ok or rounds >= cfg.limits['fix_rounds']:
            break
        rounds, failure = rounds + 1, log
    (state / 'outcome.json').write_text(json.dumps(outcome, ensure_ascii=False))
    return 0


# ---------------------------------------------------------------- bundle (job agent)

def cmd_bundle() -> int:
    product, state, out = Path(env('PRODUCT_DIR')), Path(env('FABRIC_STATE')), Path(env('FABRIC_OUT'))
    outputs = product / OUT_DIR
    if outputs.is_symlink() or any((outputs / name).is_symlink() for name in ('result.json', 'pr.md')):
        raise StageError('символические ссылки в результатах агента запрещены')
    saved = json.loads((state / 'context.json').read_text())
    try:
        outcome = json.loads((state / 'outcome.json').read_text())
    except OSError:
        outcome = {'engine': engine.ERROR, 'exit_code': -1, 'note': 'run не завершился'}
    out.mkdir(parents=True, exist_ok=True)
    # Незакоммиченная работа сохраняется WIP-коммитом: ветка на origin — состояние возобновления.
    if git(product, 'status', '--porcelain', '--', '.', f':!{OUT_DIR}'):
        git(product, 'add', '-A', '--', '.', f':!{OUT_DIR}')
        git(product, 'commit', '-q', '--no-verify', '-m',
            f'wip: незавершённая работа агента (#{saved["issue"]["number"]})\n\n'
            f'Fabric-Engine: {outcome.get("engine_name", "?")}/{outcome.get("model", "?")}')
    head = git(product, 'rev-parse', 'HEAD')
    if head != saved['start'] or not saved['resumed']:
        git(product, 'bundle', 'create', str(out / 'branch.bundle'), 'HEAD', '^origin/main', check=False)
    for name in ('result.json', 'pr.md'):
        src = product / OUT_DIR / name
        if src.is_file():
            (out / name).write_bytes(src.read_bytes()[:LIMIT_TEXT * 2])
    (out / 'meta.json').write_text(json.dumps({'branch': saved['branch'], 'head': head,
                                               'outcome': outcome}, ensure_ascii=False))
    print(f'артефакт: ветка {saved["branch"]} @ {head[:8]}, исход {outcome.get("engine")}')
    return 0


# ---------------------------------------------------------------- publish (job publish)

def load_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding='utf-8')[:LIMIT_TEXT * 2])
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def comment(gh, repo: str, number: int, body: str) -> None:
    gh.rest('POST', f'/repos/{repo}/issues/{number}/comments', {'body': body})


def needs_human(gh, repo: str, number: int, text: str) -> None:
    comment(gh, repo, number, f'{MARK_HUMAN}\n{neutralize(text, 10_000)}')


def changed_files(product: Path, ref: str) -> list:
    base = git(product, 'merge-base', 'origin/main', ref)
    return [f for f in git(product, 'diff', '--no-renames', '--name-only', '-z', base, ref).split('\0') if f]


def find_pr(gh, repo: str, branch: str):
    owner = repo.split('/')[0]
    prs = gh.rest('GET', f'/repos/{repo}/pulls?state=open&head={owner}:{branch}')
    return prs[0] if prs else None


def cmd_cli_check():
    product, out = Path(env('PRODUCT_DIR')), Path(env('FABRIC_OUT'))
    cfg = fabric_config.load(product / '.fabric.yaml')
    meta = load_json(out / 'meta.json')
    if not meta or (meta.get('outcome') or {}).get('engine') != engine.DONE:
        return 1
    if load_json(out / 'result.json').get('status') != 'done':
        return 0
    if (out / 'branch.bundle').is_file():
        git(product, 'fetch', '--quiet', str(out / 'branch.bundle'), 'HEAD')
        head = git(product, 'rev-parse', 'FETCH_HEAD')
    else:
        if not branch_ok(meta['branch'], int(env('ISSUE'))):
            raise StageError('неверная ветка проверки')
        head = git(product, 'rev-parse', 'origin/' + meta['branch'])
    if head != meta['head']:
        raise StageError('неверный SHA проверки')
    git(product, 'checkout', '--detach', '--force', head)
    ok, _, log = product_checks(product, cfg)
    if not ok:
        print(log[-3000:])
    return 0 if ok else 1


def cmd_publish(gh=None) -> int:
    product, out = Path(env('PRODUCT_DIR')), Path(env('FABRIC_OUT'))
    repo, number = env('PRODUCT_REPO'), int(env('ISSUE'))
    token = env('FABRIC_BOT_TOKEN')
    gh = gh or GitHub(token)
    cfg = fabric_config.load(product / '.fabric.yaml')  # из main: чистый клон, не рабочая копия агента
    if cfg.delivery:
        raise StageError('delivery требует проверки стенда диспетчером')
    meta = load_json(out / 'meta.json')
    if not meta:
        print('артефакта агента нет: джоба агента оборвалась (таймаут/отмена). Карточку вернёт диспетчер.')
        return 1
    branch, outcome = str(meta.get('branch', '')), meta.get('outcome') or {}
    if not branch_ok(branch, number):
        raise StageError('недопустимое имя ветки в артефакте')
    status = outcome.get('engine')
    if 'CHECK_RESULT' in os.environ:
        outcome['checks_ok'] = env('CHECK_RESULT') == 'success'

    ctx = None
    if os.environ.get('GITHUB_ACTIONS') == 'true':
        ctx = issue_context(gh, repo, number, cfg)
        if board.issue_item(gh, cfg.board, ctx.node_id)[1] != 'In Progress':
            raise StageError('карточка покинула разработку')

    pushed = False
    bundle = out / 'branch.bundle'
    if bundle.is_file():
        git(product, 'fetch', '--quiet', 'origin', 'main', token=token)
        git(product, 'fetch', '--quiet', str(bundle), 'HEAD:refs/fabric/candidate')
        if git(product, 'rev-parse', 'refs/fabric/candidate') != meta.get('head'):
            raise StageError('артефакт не совпадает с проверенным HEAD')
        files = changed_files(product, 'refs/fabric/candidate')
        touched = [f for f in files if f.startswith(PROTECTED[0]) or f in PROTECTED[1:]]
        if touched:
            needs_human(gh, repo, number, 'Агент изменил файлы, которые фабрика не публикует: '
                        + ', '.join(sorted(touched)[:20]) + '. Изменения не отправлены; нужна правка задачи или ручное решение.')
            return 0
        remote = git(product, 'ls-remote', '--heads', 'origin', f'refs/heads/{branch}', token=token)
        if remote:
            git(product, 'fetch', '--quiet', 'origin', branch, token=token)
            if subprocess.run(['git', 'merge-base', '--is-ancestor', f'origin/{branch}', 'refs/fabric/candidate'],
                              cwd=product).returncode != 0:
                raise StageError('ветка агента переписывает историю origin — push отклонён')
        git(product, 'push', '--quiet', 'origin', f'refs/fabric/candidate:refs/heads/{branch}', token=token)
        pushed = True
        print(f'push: {branch}')

    if status == engine.QUOTA:
        until = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() + cfg.limits['quota_backoff_minutes'] * 60))
        comment(gh, repo, number, f'<!-- fabric:quota-until {until} -->\nКвота провайдера исчерпана '
                f'({outcome.get("engine_name")}/{outcome.get("model")}). Работа сохранена в ветке, продолжение после {until}.')
        return 0
    if status != engine.DONE:
        print(f'движок завершился с исходом {status} (exit {outcome.get("exit_code")}); '
              'карточка остаётся в In Progress, диспетчер вернёт её в очередь')
        return 1

    result = load_json(out / 'result.json')
    if result.get('status') == 'needs-human':
        needs_human(gh, repo, number, str(result.get('question') or 'Агент запросил помощь без текста вопроса.'))
        return 0
    if result.get('status') != 'done':
        needs_human(gh, repo, number, 'Агент завершил работу без корректного `.fabric-out/result.json`.')
        return 0
    if not outcome.get('checks_ok'):
        if 'CHECK_RESULT' in os.environ:
            comment(gh, repo, number, '<!-- fabric:checks-failed -->\nПроверки не прошли. '
                    'Исправьте ошибки в той же ветке. См. журнал cli-check.')
            return 1
        failed = ', '.join(f'`{c}`' for c in outcome.get('checks_failed', [])) or 'проверки'
        needs_human(gh, repo, number, f'Проверки не прошли после {outcome.get("rounds", 0)} раундов исправлений: {failed}.\n\n'
                    f'```text\n{str(outcome.get("checks_log", ""))[-4000:]}\n```')
        return 0
    if not pushed and not find_pr(gh, repo, branch):
        needs_human(gh, repo, number, 'Агент сообщил о готовности, но изменений в ветке нет.')
        return 0

    issue = gh.rest('GET', f'/repos/{repo}/issues/{number}')
    title = re.sub(rf'\s*\(#{number}\)\s*$', '', str(result.get('title') or '').strip())
    if not TITLE.fullmatch(title):
        title = f'feat: {issue["title"]}'[:80]
    title = f'{title} (#{number})'
    ctx = ctx or issue_context(gh, repo, number, cfg)
    pr_md = (out / 'pr.md').read_text(encoding='utf-8', errors='replace') if (out / 'pr.md').is_file() else ''
    body = (neutralize(pr_md or '## Что сделано\n\nОписание агентом не заполнено.')
            + f'\n\n---\ncloses #{number}'
            + (f' · дизайн: {ctx.design_url}' if ctx.design_url else '')
            + f'\nFabric-Engine: {outcome.get("engine_name")}/{outcome.get("model")}'
            + f' · раундов исправлений: {outcome.get("rounds", 0)}')
    pr = find_pr(gh, repo, branch)
    if pr:
        gh.rest('PATCH', f'/repos/{repo}/pulls/{pr["number"]}', {'title': title, 'body': body})
    else:
        pr = gh.rest('POST', f'/repos/{repo}/pulls', {'title': title, 'body': body, 'head': branch, 'base': 'main'})
    item, _ = board.issue_item(gh, cfg.board, ctx.node_id)
    for _ in range(3):
        column = board.move(gh, cfg.board, item, board.REVIEW)
        time.sleep(SETTLE_SEC)
        if board.issue_item(gh, cfg.board, ctx.node_id)[1].lower() in {c.lower() for c in board.REVIEW}:
            break
        print('автоматизация доски перебила перевод карточки — повтор')
    print(f'PR #{pr["number"]}: {pr.get("html_url", "")}; карточка → {column}')
    return 0


def main(argv: list[str]) -> int:
    commands = {'propose': lambda: cmd_run(propose_only=True), 'cli-check': cmd_cli_check,
                'prepare': cmd_prepare, 'run': cmd_run, 'bundle': cmd_bundle, 'publish': cmd_publish}
    if len(argv) != 1 or argv[0] not in commands:
        print(f'usage: agent_stage.py {{{"|".join(commands)}}}', file=sys.stderr)
        return 2
    os.environ.setdefault('FABRIC_STATE', str(Path(os.environ.get('RUNNER_TEMP', '/tmp')) / 'fabric-stage'))
    try:
        return commands[argv[0]]()
    except (StageError, fabric_config.ConfigError, board.BoardError) as exc:
        print(f'::error::{argv[0]}: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
