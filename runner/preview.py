"""Публикация и проверка G1. Публичный стенд читается без токенов, proxy и redirects."""
import hashlib
from http.client import HTTPSConnection, HTTPException
import ipaddress
import json
import os
import re
import socket
from urllib.parse import urlsplit
import zipfile

import board
import design

MAX_PAGE = 1024**2
WORKFLOW = '.github/workflows/preview.yml'
CLOSING_QUERY = """
query($pr: Int!) {
  repository(owner: "alex-pf", name: "g1") {
    pullRequest(number: $pr) {
      closingIssuesReferences(first: 2) { nodes { number state repository { nameWithOwner } } }
    }
  }
}
"""


def fetch(url):
    endpoint = urlsplit(url)
    host = endpoint.hostname
    if endpoint.scheme != 'https' or not host or endpoint.netloc.lower() != host:
        raise ValueError('небезопасный URL стенда')
    addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(a[4][0]).is_global for a in addresses):
        raise ValueError('требуется публичный адрес')
    # Используем проверенный адрес без повторного DNS. SNI и проверка сертификата идут по имени.
    conn = HTTPSConnection(host, timeout=5)
    ip = addresses[0][4][0]
    conn._create_connection = lambda addr, timeout, source_address: socket.create_connection((ip, 443), timeout)
    try:
        conn.request('GET', endpoint.path or '/', headers={'Cache-Control': 'no-cache'})
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError('стенд недоступен')
        data = response.read(MAX_PAGE + 1)
        if len(data) > MAX_PAGE:
            raise ValueError('слишком большой ответ стенда')
        return data
    finally:
        conn.close()


def probe(cfg, number, sha, *, get=fetch):
    if not re.fullmatch('[a-f0-9]{40}', sha):
        return None
    page, health = (cfg.delivery[k].format(issue=number, sha=sha) for k in ('preview_url', 'health_url'))
    try:
        if not get(page).strip():
            return None
        raw = get(health)
        data = json.loads(raw) if len(raw) <= 16384 else None
        if isinstance(data, dict) and data.get('ready') is True and data.get('sha') == sha:
            return page
    except (OSError, ValueError, HTTPException, RecursionError):
        return None


def target(number, pr, sha):
    origin = os.environ.get('PREVIEW_ORIGIN', '')
    label = r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'
    match = re.fullmatch(rf'https://((?:{label}\.)+[a-z]{{2,63}})', origin)
    if (not match or len(match[1]) > 253 or match[1] == 'alex-pf.github.io'
            or any(type(n) is not int or not 1 <= n <= 999999999 for n in (number, pr))
            or not re.fullmatch('[a-f0-9]{40}', sha)):
        return None
    return dict(version=1, issue=number, pr=pr, sha=sha, url=f'{origin}/pr/{pr}/{sha}/')


def same_base(gh, repo, old, new):
    import delivery
    return old == new or delivery.same_product(gh, repo, old, new)


def publish(gh, state, expected, save):
    main = gh.rest('GET', design.BASE + '/git/ref/heads/main')['object']['sha']
    if not same_base(gh, design.REPO, state['main'], main):
        return
    state = dict(state, preview_main=main)
    # Потеря ответа после POST не должна привести к повторной публикации на каждом тике.
    save(dict(state, preview_run=0))
    inputs = {k: str(expected[k]) for k in ('issue', 'pr', 'sha')}
    result = gh.rest('POST', design.BASE + '/actions/workflows/preview.yml/dispatches',
                     dict(ref='main', return_run_details=True, inputs=dict(action='publish', **inputs)))
    rid = result.get('workflow_run_id')
    if type(rid) is not int or rid <= 0:
        raise design.GateError('GitHub не подтвердил ID запуска preview')
    save(dict(state, preview_run=rid))


def receipt_json(raw):
    def unique_fields(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError('повторяющиеся поля квитанции')
        return result

    return json.loads(raw, object_pairs_hook=unique_fields)


def verified(gh, state, expected):
    rid = state.get('preview_run')
    if type(rid) is not int or rid <= 0:
        return False
    run = gh.rest('GET', f'{design.BASE}/actions/runs/{rid}')
    attempt = run['run_attempt']
    if not (type(run['id']) is int and run['id'] == rid and type(attempt) is int and attempt > 0
            and run['repository']['full_name'] == run['head_repository']['full_name'] == design.REPO
            and run['event'] == 'workflow_dispatch' and run['path'] == WORKFLOW
            and run['head_branch'] == 'main' and run['head_sha'] == state.get('preview_main', state['main'])
            and run['status'] == 'completed' and run['conclusion'] == 'success'):
        return False
    raw = design.artifact_file(gh.rest, rid, f'receipt-{rid}-{attempt}', 'receipt.json')
    receipt = receipt_json(raw)
    if (not isinstance(receipt, dict) or set(receipt) != set(expected) | {'index_sha256'}
            or any(type(receipt[k]) is not type(v) or receipt[k] != v for k, v in expected.items())
            or not re.fullmatch('[a-f0-9]{64}', receipt['index_sha256'])):
        return False
    url = expected['url']
    live = receipt_json(fetch(url + 'receipt.json'))
    if live != receipt or any(type(live[k]) is not type(v) for k, v in receipt.items()):
        return False
    page = fetch(url)
    return bool(page.strip()) and hashlib.sha256(page).hexdigest() == receipt['index_sha256']


def current_pr(gh, repo, number, state, bot):
    if repo == design.REPO:
        pull = gh.graphql(CLOSING_QUERY, {'pr':state['pr']})['repository']['pullRequest']
        if (not pull or not board.closes_only(pull, repo, number)
                or pull['closingIssuesReferences']['nodes'][0]['state'] != 'OPEN'):
            return False
    pr = gh.rest('GET', f'/repos/{repo}/pulls/{state["pr"]}')
    head = pr['head']
    return (pr.get('number') == state['pr']
            and pr['state'] == 'open' and pr['user']['login'] == bot and pr['base']['ref'] == 'main'
            and (repo != design.REPO or same_base(gh, repo, state['main'], pr['base']['sha']))
            and head['ref'] == f'feature/{number}-delivery' and head['sha'] == state['head']
            and (head['repo'] or {}).get('full_name') == repo)


def ready(gh, repo, cfg, number, state, bot, *, save=None):
    """Только In Progress может передать save и инициировать публикацию. При merge только чтение."""
    checks = state.get('checks') or {}
    if (state.get('phase') != 'preview' or not state.get('reason') or not state.get('tests')
            or checks.get('ok') is not True or checks.get('head') != state.get('head')
            or type(state.get('pr')) is not int or state['pr'] <= 0):
        return None
    if repo != design.REPO:
        if 'preview_url' in cfg.delivery and current_pr(gh, repo, number, state, bot):
            return probe(cfg, number, state['head'])
        return None
    expected = target(number, state['pr'], state.get('head', ''))
    if not expected or not re.fullmatch('[a-f0-9]{40}', state.get('main', '')):
        return None
    if 'preview_run' not in state:
        if save and current_pr(gh, repo, number, state, bot):
            publish(gh, state, expected, save)
        return None
    try:
        if verified(gh, state, expected) and current_pr(gh, repo, number, state, bot):
            return expected['url']
    except (OSError, ValueError, KeyError, TypeError, HTTPException, RecursionError,
            zipfile.BadZipFile, design.GateError):
        return None
