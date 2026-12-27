#!/usr/bin/env python3
"""Подключение и обновление продукта на Actions-раннере фабрики (ADR-0004) — PR от бота.

    install_product.py --repo OWNER/NAME --fabric-sha <40hex>
        [--board PVT_... --engine hermes --provider kimi-coding --model kimi-k2-thinking --human alex-pf]
        [--fabric-yaml FILE] [--agents-md FILE] [--check] [--dry-run]

- Обёртки `.github/workflows/fabric-dispatch.yml` и `fabric-agent.yml` рендерятся из
  runner/templates/product/ с пином на --fabric-sha; расхождение с main продукта → PR.
- `.fabric.yaml` и `AGENTS.md` создаются, только если их нет: из --fabric-yaml/--agents-md
  или из шаблона (тогда нужны --board/--engine/--model). Существующие не перезаписываются.
- Продукт с этапом design в .fabric.yaml получает и `.github/workflows/fabric-design.yml` из шаблона
  на том же пине: его байты сверяет design.verify_workflow.
- Нет расхождений → ничего не делает (идемпотентно). --check → код 1 при расхождении, без изменений.
- Токен бота: FABRIC_BOT_TOKEN или GH_TOKEN.
"""
from __future__ import annotations

import argparse
import base64
import os
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fabric_config  # noqa: E402
from github_api import GitHub, GitHubError  # noqa: E402

TEMPLATES = Path(__file__).resolve().parent / 'templates' / 'product'
FABRIC_REPO = 'alex-pf/fabric'
WRAPPERS = {'.github/workflows/fabric-dispatch.yml': 'fabric-dispatch.yml',
            '.github/workflows/fabric-agent.yml': 'fabric-agent.yml'}
SHA = re.compile(r'[0-9a-f]{40}')


class InstallError(RuntimeError):
    pass


def render_wrapper(name: str, sha: str) -> str:
    return (TEMPLATES / name).read_text(encoding='utf-8').replace('FABRIC_COMMIT_SHA', sha)


def render_config(args) -> str:
    if args.fabric_yaml:
        text = Path(args.fabric_yaml).read_text(encoding='utf-8')
    else:
        missing = [k for k in ('board', 'engine', 'model') if not getattr(args, k)]
        if missing:
            raise InstallError('в продукте нет .fabric.yaml: укажите --fabric-yaml или --' + ', --'.join(missing))
        text = (TEMPLATES / 'fabric.yaml').read_text(encoding='utf-8')
        for key, value in (('FABRIC_BOARD', args.board), ('FABRIC_ENGINE', args.engine),
                           ('FABRIC_PROVIDER', args.provider or ''), ('FABRIC_MODEL', args.model),
                           ('FABRIC_HUMAN', args.human)):
            text = text.replace(key, value)
        if not args.provider:
            text = text.replace('  provider: \n', '')
    import yaml
    fabric_config.parse(yaml.safe_load(text))  # невалидный контракт не уезжает в продукт
    return text


def remote_file(gh, repo: str, path: str, ref: str) -> str | None:
    try:
        entry = gh.rest('GET', f'/repos/{repo}/contents/{path}?ref={ref}')
    except GitHubError as exc:
        if exc.status == 404:
            return None
        raise
    return base64.b64decode(entry['content']).decode('utf-8')


def verify_sha(gh, sha: str) -> None:
    if not SHA.fullmatch(sha):
        raise InstallError('--fabric-sha: нужен полный 40-символьный SHA')
    try:
        cmp = gh.rest('GET', f'/repos/{FABRIC_REPO}/compare/main...{sha}')
    except GitHubError as exc:
        raise InstallError(f'коммит {sha[:8]} не найден в {FABRIC_REPO}') from exc
    if cmp.get('status') not in ('identical', 'behind'):
        raise InstallError(f'коммит {sha[:8]} не входит в main {FABRIC_REPO}: ставим только проверенный код')


DESIGN_WORKFLOW = ('.github/workflows/fabric-design.yml', Path('..') / 'g1' / 'fabric-design.yml')


def uses_design(text) -> bool:
    if text is None:
        return False
    import yaml
    data = yaml.safe_load(text)
    return isinstance(data, dict) and 'design' in (data.get('stages') or [])


def plan(gh, args) -> dict:
    """Файлы, которые нужно записать в продукт: path → содержимое."""
    changes = {}
    wrappers = dict(WRAPPERS)
    config = remote_file(gh, args.repo, '.fabric.yaml', 'main')
    if config is None:
        config = changes['.fabric.yaml'] = render_config(args)
    if uses_design(config):  # workflow Design сверяется design.verify_workflow — тот же пин
        wrappers[DESIGN_WORKFLOW[0]] = DESIGN_WORKFLOW[1]
    for path, template in wrappers.items():
        want = render_wrapper(template, args.fabric_sha)
        if remote_file(gh, args.repo, path, 'main') != want:
            changes[path] = want
    if remote_file(gh, args.repo, 'AGENTS.md', 'main') is None:
        changes['AGENTS.md'] = (Path(args.agents_md).read_text(encoding='utf-8') if args.agents_md
                                else (TEMPLATES / 'AGENTS.md').read_text(encoding='utf-8'))
    return changes


def pr_body(sha: str, changes: dict) -> str:
    files = '\n'.join(f'- `{p}`' for p in sorted(changes))
    return f"""## Что сделано

Фабрика подключает продукт к Actions-раннеру ([ADR-0004](https://github.com/{FABRIC_REPO}/blob/main/docs/decisions/0004-actions-runner-engine-adapters.md)) и закрепляет версию fabric `{sha}`.

Изменённые файлы:

{files}

PR открыт `runner/install_product.py`. Существующие `.fabric.yaml` и `AGENTS.md` не перезаписываются.

## Как проверено

- Обёртки отрендерены из `runner/templates/product/` закреплённого коммита fabric.
- `.fabric.yaml` (если добавлен) прошёл проверку `fabric_config`.
- CI продукта — см. проверки этого PR.

## Что сделать человеку перед включением

- [ ] Environment `fabric-agent`, deployments только из `main`.
- [ ] Секреты в нём: `FABRIC_BOT_TOKEN`, `LLM_API_KEY` (при необходимости `LLM_BASE_URL`; для подписки Codex — `CODEX_AUTH_JSON`; уведомления — `MM_URL`, `MM_BOT_TOKEN`, `MM_ALEX_USER_ID`).
- [ ] Для Hermes API настроить защищённые Environment `fabric-hermes` и `fabric-design` по руководству.
- [ ] При `delivery` проверить список авторов, права на одобрение и готовность стенда. Для G1 сверить `PREVIEW_ORIGIN` и наличие `preview.yml` в main.
- [ ] Пока токена бота нет, диспетчер пропускает тики без изменений.
- [ ] Если в `stages` есть `design`: колонки доски `Design`, `Design Review`, `Design Approved` (добавить в поле Status, не пересоздавая его).

Порядок эксплуатации: [docs/actions-runner.md](https://github.com/{FABRIC_REPO}/blob/main/docs/actions-runner.md).
"""


def open_pr(gh, args, changes: dict) -> str:
    repo, sha = args.repo, args.fabric_sha
    branch = f'fabric/install-{sha[:8]}'
    main = gh.rest('GET', f'/repos/{repo}/git/ref/heads/main')['object']['sha']
    base_tree = gh.rest('GET', f'/repos/{repo}/git/commits/{main}')['tree']['sha']
    tree = gh.rest('POST', f'/repos/{repo}/git/trees', {'base_tree': base_tree, 'tree': [
        {'path': p, 'mode': '100644', 'type': 'blob', 'content': c} for p, c in sorted(changes.items())]})
    commit = gh.rest('POST', f'/repos/{repo}/git/commits', {
        'message': f'ci(fabric): подключение к Actions-раннеру fabric {sha[:8]}', 'tree': tree['sha'], 'parents': [main]})
    try:
        gh.rest('POST', f'/repos/{repo}/git/refs', {'ref': f'refs/heads/{branch}', 'sha': commit['sha']})
    except GitHubError as exc:
        if exc.status != 422:  # ветка уже есть — пересобираем её от свежего main
            raise
        gh.rest('PATCH', f'/repos/{repo}/git/refs/heads/{branch}', {'sha': commit['sha'], 'force': True})
    owner = repo.split('/')[0]
    existing = gh.rest('GET', f'/repos/{repo}/pulls?state=open&head={owner}:{branch}')
    title = f'ci(fabric): Actions-раннер fabric {sha[:8]}'
    if existing:
        pr = gh.rest('PATCH', f'/repos/{repo}/pulls/{existing[0]["number"]}', {'title': title, 'body': pr_body(sha, changes)})
    else:
        pr = gh.rest('POST', f'/repos/{repo}/pulls', {'title': title, 'head': branch, 'base': 'main',
                                                      'body': pr_body(sha, changes)})
    return pr['html_url']


def parse_args(argv):
    p = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    p.add_argument('--repo', required=True)
    p.add_argument('--fabric-sha', required=True)
    p.add_argument('--board')
    p.add_argument('--engine')
    p.add_argument('--provider')
    p.add_argument('--model')
    p.add_argument('--human', default='alex-pf')
    p.add_argument('--fabric-yaml')
    p.add_argument('--agents-md')
    p.add_argument('--check', action='store_true')
    p.add_argument('--dry-run', action='store_true')
    return p.parse_args(argv)


def main(argv, gh=None) -> int:
    args = parse_args(argv)
    token = os.environ.get('FABRIC_BOT_TOKEN') or os.environ.get('GH_TOKEN', '')
    gh = gh or GitHub(token)
    try:
        verify_sha(gh, args.fabric_sha)
        changes = plan(gh, args)
        if not changes:
            print(f'{args.repo}: уже на fabric {args.fabric_sha[:8]}, изменений нет')
            return 0
        print(f'{args.repo}: расхождения — ' + ', '.join(sorted(changes)))
        if args.check:
            return 1
        if args.dry_run:
            return 0
        print(open_pr(gh, args, changes))
        return 0
    except (InstallError, fabric_config.ConfigError) as exc:
        print(f'install_product: {exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
