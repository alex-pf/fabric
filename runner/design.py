"""Ворота Design: только публичный контекст задачи, без инструментов агента."""
import base64
import io
import os
import zipfile
from urllib.parse import urlsplit

import hashlib
import json
from pathlib import Path
import re
from urllib import request, error
from typing import NoReturn

import handoff

ROOT = Path(__file__).resolve().parent
SKILL = ROOT / 'skills/detailed-design/SKILL.md'
HEADINGS = ('Цель и границы', 'Критерии приёмки', 'Технические решения', 'План тестов',
            'Риски, конфликты и вопросы')
READY = 'Статус: готово'
MAX_BYTES = 900_000  # Не обрезаем документы молча: неполный контекст закрывает ворота.


class GateError(Exception):
    """Безопасное для лога объяснение отказа."""


class Waiting(GateError):
    """Публичный вопрос уже сохранён; дальше работает штатный human_waits."""


REPO = 'alex-pf/g1'
BASE = '/repos/' + REPO
WORKFLOW = '.github/workflows/fabric-design.yml'
WAPI = BASE + '/actions/workflows/fabric-design.yml'


class Pending(GateError):
    """Workflow принят; продолжить на следующем тике."""


def reservation(version):
    return f'<!-- fabric:design-dispatch {version} -->'


def check_history(comments, bot):
    # GitHub сохраняет исходного автора, даже если его комментарий изменил модератор.
    for comment in comments:
        if (comment['user']['login'] == bot and comment['body'].lstrip().startswith('<!-- fabric:')
                and comment.get('created_at') != comment.get('updated_at')):
            raise GateError('служебный комментарий изменён, нужна сверка истории')


def dispatch_record(comments, version):
    check_history(comments, 'pfbot13')
    bodies = [c['body'] for c in comments if c['user']['login'] == 'pfbot13']
    reserved = bodies.count(reservation(version))
    grants = [int(m[1]) for body in bodies if (m := re.fullmatch(rf'<!-- fabric:design-run {version} ([1-9][0-9]*) -->', body))]
    if reserved > 1 or len(grants) > reserved:
        raise GateError('неоднозначная запись dispatch')
    return bool(reserved), grants[0] if grants else None


def remote_result(api, num, version, sha, comments, profile=None):
    reserved, rid = dispatch_record(comments, version)
    if rid is not None:
        run = api('GET', f'{BASE}/actions/runs/{rid}')
        if run['id'] != rid:
            raise GateError('не совпадает ID запуска')
        return run_result(api, run, num, version, sha, profile)
    if reserved:
        raise GateError('dispatch уже зарезервирован, повтор запрещён')
    publish(api, BASE, num, reservation(version))
    result = api('POST', WAPI + '/dispatches', {'ref': 'main', 'return_run_details': True,
                                                'inputs': {'issue': num, 'version': version}})
    rid = result.get('workflow_run_id')
    if type(rid) is not int or rid <= 0:
        raise GateError('GitHub не подтвердил ID запуска')
    publish(api, BASE, num, f'<!-- fabric:design-run {version} {rid} -->')
    raise Pending('workflow запрошен')


def receipt(data, expected, profile=None):
    profile = profile or default_profile()
    if (any(type(data.get(k)) is not type(v) or data[k] != v for k, v in expected.items())
            or data.get('provider') != profile['api'] or data.get('model') != profile['model']
            or not isinstance(data.get('generation'), str)
            or not re.fullmatch(GENERATION_ID[profile['api']], data['generation'])
            or not isinstance(data.get('doc'), str) or not 0 < len(data['doc'].strip()) <= 60_000):
        raise GateError('не подтверждены источник, модель или результат')
    counts = data.get('usage')
    keys = ('prompt_tokens', 'completion_tokens', 'total_tokens')
    if (not isinstance(counts, dict) or not all(type(counts.get(k)) is int and counts[k] > 0 for k in keys)
            or counts['completion_tokens'] > profile['max_completion_tokens'] or counts['total_tokens'] != counts['prompt_tokens'] + counts['completion_tokens']):
        raise GateError('некорректная квитанция токенов провайдера')
    return data['model'], data['generation'], {k: counts[k] for k in keys}, data['doc']


def archive(ident):
    # Authorization только на api.github.com; blob URL подписан и не требует токена.
    req = request.Request(f'https://api.github.com{BASE}/actions/artifacts/{ident}/zip',
                          headers={'Authorization': 'Bearer ' + os.environ['GH_TOKEN']})
    opener = request.build_opener(NoRedirect())
    try:
        with opener.open(req, timeout=30):
            raise GateError('ожидалась ссылка на архив GitHub')
    except error.HTTPError as exc:
        link = exc.headers.get('Location', '')
        exc.close()
        if exc.code != 302 or urlsplit(link).scheme != 'https':
            raise GateError('GitHub не выдал архив') from None
    with opener.open(link, timeout=30) as resp:
        return resp.read(MAX_BYTES + 1)


def artifact_file(api, rid, name, filename):
    """Единственный файл из неизменённого артефакта конкретного запуска G1."""
    batch = api('GET', f'{BASE}/actions/runs/{rid}/artifacts?name={name}')
    if batch['total_count'] != 1 or len(batch['artifacts']) != 1:
        raise GateError('нет единственного артефакта запуска')
    art, = batch['artifacts']
    if (art['name'] != name or art['expired'] is not False or not 0 < art['size_in_bytes'] <= MAX_BYTES
            or type(art['id']) is not int or art['id'] <= 0
            or ('workflow_run' in art and art['workflow_run']['id'] != rid)):
        raise GateError('неподходящий артефакт')
    raw = archive(art['id'])
    if len(raw) > MAX_BYTES or art['digest'] != 'sha256:' + hashlib.sha256(raw).hexdigest():
        raise GateError('архив не совпадает с digest GitHub')
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        if z.namelist() != [filename] or z.infolist()[0].file_size > MAX_BYTES:
            raise GateError('неожиданное содержимое архива')
        return z.read(filename)


def run_result(api, run, num, version, sha, profile=None):
    if not (run['repository']['full_name'] == run['head_repository']['full_name'] == REPO
            and run['head_branch'] == 'main' and run['head_sha'] == sha and run['path'] == WORKFLOW
            and run['event'] == 'workflow_dispatch' and run['display_title'] == f'Design #{num} {version}'):
        raise GateError('неподходящий источник результата')
    if run['status'] != 'completed':
        raise Pending('workflow ещё не завершён')
    rid, attempt = run['id'], run['run_attempt']
    if run['conclusion'] != 'success' or attempt != 1 or not all(type(n) is int and n > 0 for n in (rid, attempt)):
        raise GateError('нет успешной первой попытки; повторное списание запрещено')
    name = f'design-{rid}-{attempt}'
    result = json.loads(artifact_file(api, rid, name, 'result.json'))
    expected = dict(repo=REPO, issue=num, sha=sha, version=version, run_id=rid, attempt=attempt)
    if profile and profile != default_profile():
        expected['profile'] = profile
    model, generation, usage, doc = receipt(result, expected, profile)
    if isinstance(result.get('sample'), dict):
        usage['sample'] = {k: result['sample'].get(k) for k in ('seconds', 'cpu_s', 'rss_kib', 'at')}
    if 'cost_usd' in result['usage']:
        usage['cost_usd'] = result['usage']['cost_usd']
    return model, generation, usage, doc


def publish(api, base, num, body):
    ident = api('POST', f'{base}/issues/{num}/comments', {'body': body})['id']
    actual = api('GET', f'{base}/issues/comments/{ident}')
    url = f'https://github.com/{base.removeprefix("/repos/")}/issues/{num}#issuecomment-{ident}'
    if not (actual['body'] == body and actual['user']['login'] == 'pfbot13' and actual['html_url'] == url):
        raise GateError('GitHub не подтвердил опубликованный комментарий')
    return actual


def question(api, base, num, text, *, issue_only=False) -> NoReturn:
    body = (f'{handoff.MARK}\nDesign: {text}\n\nОтветьте в issue или в этом DM-треде. '
            'Для ответа в DM укажите отдельной строкой «Для дизайна: <публичное решение>». '
            'Только эта строка попадёт в issue; остальная переписка останется приватной.')
    if issue_only:
        body = f'{handoff.MARK}\nDesign: {text}\n\nОтветьте комментарием в этой issue.'
    publish(api, base, num, body)
    raise Waiting('требуется ответ владельца')


TESTS = re.compile(r'\n*<!-- fabric:tests -->\n.*?<!-- /fabric:tests -->', re.S)


def statement(body):
    """Постановка без списка автотестов, который ведёт сама фабрика."""
    return TESTS.sub('', body or '').rstrip()


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def acceptance(body):
    # Старые US G1 задают приёмку нумерованными тест-кейсами без отдельного раздела AC.
    lines = body.splitlines()
    for label in (r'критерии при[её]мки|acceptance criteria', r'тест-кейсы для при[её]мки(?: раунда)?'):
        heading = re.compile(rf'^[#*\s]*(?:{label})[\s*:]*$', re.I)
        for i, line in enumerate(lines):
            if not heading.fullmatch(line):
                continue
            criteria = []
            for row in lines[i+1:]:
                if match := re.match(r'^\s*(?:\d+[.)]|[-*])\s+(.+)$', row):
                    criteria.append(match[1])
                elif row.strip() and not row.startswith((' ', '\t')):
                    break
            if criteria:
                return {f'AC{n}': c for n, c in enumerate(criteria, start=1)}
    return {}


def validate(text, criteria, *, visual=False):
    if not isinstance(text, str) or not text.endswith('\n' + READY) or len(text) > 60_000 or '<!--' in text:
        raise GateError('неполный или блокирующий дизайн')
    if re.search(r'^\s*Вопрос:', text, re.M | re.I) or text.count(READY) != 1:
        raise GateError('в дизайне остался вопрос')
    if visual:
        wireframes = re.findall(r'^## Макеты[ \t]*\n(?:[^#\n]*\n)*?^`{3}text\n([\s\S]+?)^`{3}[ \t]*$', text, re.M)
        if not any(len([line for line in frame.splitlines() if line.strip()]) >= 3
                   and re.search(r'[\w]', frame) and re.search(r'[│┌|+\[]', frame) for frame in wireframes):
            raise GateError('визуальная задача требует макета в блоке text')
    # Делим только по обязательным заголовкам: `##` внутри раздела (например, черновик раздела README) — содержимое.
    known = '|'.join(re.escape(h) for h in HEADINGS)
    parts = re.split(rf'^## ({known})[ \t]*$', text.removesuffix(READY), flags=re.M)
    if tuple(parts[1::2]) != HEADINGS or not all(s.strip() for s in parts[2::2]):
        raise GateError('не выполнен формат чек-листа')
    # Строка матрицы: «ACn: критерий → решение → проверка»; стрелки внутри текста допустимы, сегменты непустые.
    rows = [m[1] for m in re.finditer(r'^(AC\d+):(.+)$', parts[4], re.M)
            if len(seg := m[2].split('→')) >= 3 and all(x.strip() for x in seg)]
    if sorted(rows) != sorted(criteria) or not rows:
        raise GateError('не все критерии покрыты решениями и тестами')


CONFIG = ROOT / 'design-profile/config.yaml'
class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


MAX_COMPLETION = 8192


def model_name():
    cfg = json.loads(CONFIG.read_text())
    if cfg != {'provider': 'openai', 'model': 'gpt-6.2-sol'}:
        raise GateError('недопустимый профиль Design')
    return cfg['model']


def default_profile():
    """Профиль Design по умолчанию — прежний OpenAI (#45); проверяется закреплённым config.yaml."""
    return dict(api='openai', model=model_name(), base_url='', max_completion_tokens=MAX_COMPLETION)


def product_config(api, sha):
    """Контракт на проверенном SHA. У старых подключений без контракта остаётся профиль по умолчанию."""
    try:
        entry = api('GET', f'{BASE}/contents/.fabric.yaml?ref={sha}')
    except Exception as exc:  # HTTPError (watchdog, hosted) или GitHubError (диспетчер Actions)
        if 404 not in (getattr(exc, 'code', None), getattr(exc, 'status', None)):
            raise
        return None
    if entry.get('type') != 'file' or entry.get('encoding') != 'base64':
        raise GateError('неожиданный формат .fabric.yaml')
    import yaml
    import fabric_config
    raw = yaml.safe_load(base64.b64decode(entry['content']).decode())
    if isinstance(raw, dict) and set(raw) == {'stages'}:
        return None
    try:
        return fabric_config.parse(raw)
    except fabric_config.ConfigError as exc:
        raise GateError(f'.fabric.yaml: {exc}') from None


def design_profile(api, sha):
    cfg = product_config(api, sha)
    if cfg is None:
        return default_profile()
    profile = dict(cfg.design)
    return default_profile() if profile == default_profile() else profile


GENERATION_ID = {'models': r'call_[a-f0-9]{32}', 'hermes-api': r'run_[a-f0-9]{32}', 'openai': r'chatcmpl-[A-Za-z0-9_-]{1,200}', 'anthropic-messages': r'msg_[A-Za-z0-9_-]{1,200}',
                 'openai-compatible': r'[A-Za-z0-9_.:-]{1,200}'}


def provider_label(profile):
    if profile['api'] == 'hermes-api':
        return 'Hermes API / Codex'
    if profile['api'] == 'models':
        return 'Claude Code'
    if profile['api'] == 'openai':
        return 'OpenAI API'
    host = urlsplit(profile['base_url'] or 'https://api.anthropic.com').hostname
    return ('Anthropic Messages API' if profile['api'] == 'anthropic-messages' else 'OpenAI-совместимый API') + f' {host}'


CLARIFICATION = '<!-- fabric:design-clarification '


def verify_workflow(api, sha, *, current=False):
    template = (ROOT / 'templates/g1/fabric-design.yml').read_bytes()
    entry = api('GET', f'{BASE}/contents/{WORKFLOW}?ref={sha}')
    if entry['type'] == 'file' and entry['encoding'] == 'base64':
        actual = base64.b64decode(entry['content'])
        pin = os.environ.get('FABRIC_REF')
        if pin and (not re.fullmatch('[a-f0-9]{40}', pin)
                    or actual != template.replace(b'FABRIC_COMMIT_SHA', pin.encode())):
            raise GateError('workflow Design не совпадает с версией диспетчера Fabric')
        pattern = re.escape(template).replace(b'FABRIC_COMMIT_SHA', b'[a-f0-9]{40}')
        # Побайтовый шаблон до #57; нормализуем только единственный закреплённый ref.
        normalized, count = re.subn(rb'(?m)^          ref: [a-f0-9]{40}$', b'          ref: FABRIC_COMMIT_SHA', actual)
        if (not current and count == 1 and hashlib.sha256(normalized).hexdigest() ==
                '79ae1d26641a71c39d23cfd18f6d8cdf2842d356e971d53b90ad0b59cb0b77ee'):
            return
        if re.fullmatch(pattern, actual):
            return
    raise GateError('workflow G1 не совпадает с шаблоном или SHA Fabric не закреплён')


def main_sha(api):
    info = api('GET', BASE)
    if info['visibility'] != 'public' or info['default_branch'] != 'main':
        raise GateError('ожидался публичный G1 с основной веткой main')
    sha = api('GET', BASE + '/git/ref/heads/main')['object']['sha']
    if not re.fullmatch('[0-9a-f]{40}', sha):
        raise GateError('неизвестный SHA main')
    return sha


def collect(api, num, sha, *, load=False, until=None):
    """`until` — ID опубликованного дизайна: ответы после него не меняют версию, по которой он одобрен."""
    repo, base, key = REPO, BASE, f'{REPO}#{num}'
    issue = api('GET', f'{base}/issues/{num}')
    if issue['state'] != 'open' or 'pull_request' in issue:
        raise GateError('ожидалась открытая issue')
    cfg = product_config(api, sha)
    if cfg and (issue.get('user') or {}).get('login') not in cfg.trusted_authors:
        raise GateError('автор issue не входит в trusted_authors')
    humans = cfg.humans if cfg else (repo.split('/')[0],)
    comments = handoff.history(api, key)
    if until is not None:
        comments = [c for c in comments if c['id'] < until]
    discussion = [c['body'] for c in comments if c['body'].strip() and
                  (c['user']['login'] in humans or c['user']['login'] == 'pfbot13'
                   and c['body'].startswith((CLARIFICATION, handoff.MARK + '\nDesign: ')))]
    criteria = acceptance(statement(issue['body']))
    if not criteria:
        for c in reversed(comments):
            if c['user']['login'] in humans and (criteria := acceptance(c['body'])):
                break
    tree = api('GET', f'{base}/git/trees/{sha}?recursive=1')
    if tree['truncated'] is not False:
        raise GateError('неполное дерево продукта')
    files = {f['path']: f for f in tree['tree'] if f.get('mode') in ('100644', '100755') and
             (f['path'].startswith('docs/') and f['path'].endswith(('.md', '.txt', '.rst')) or
              f['path'].startswith(('lib/', 'src/')) and f['path'].endswith(('.dart', '.py', '.js', '.ts', '.tsx')))}
    if sum(f['size'] for f in files.values()) > MAX_BYTES:
        raise GateError('источники превышают лимит; уточните выбор документов')
    skill = SKILL.read_text()
    context = {'задача': key, 'заголовок': issue['title'], 'постановка': statement(issue['body']) if issue['body'] else issue['body'], 'критерии': criteria,
               'обсуждение': discussion,
               'источники': {p: f['sha'] for p, f in files.items()}}
    if cfg and cfg.delivery:
        labels = {v.casefold() for v in cfg.delivery['visual_labels']}
        context['визуальная'] = (any(label['name'].casefold() in labels
                                      for label in issue.get('labels', []))
                                or bool(re.search(r'(?i)\b(ui|ux|экран\w*|интерфейс\w*|макет\w*|виджет\w*|кнопк\w*|заставк\w*|анимаци\w*)\b',
                                                  '\n'.join([issue['title'], statement(issue['body']), *discussion]))))
    profile = cfg.design if cfg else default_profile()
    if profile == default_profile():  # прежняя версия контекста OpenAI побайтово
        version = digest(['hosted-openai-design-v3', model_name(), sha, skill, context])
    else:
        version = digest(['hosted-design-v5', profile, skill, context])  # SHA кода уже в «источниках»
    if load:
        sources = {}
        for p, f in files.items():
            blob = api('GET', f"{base}/git/blobs/{f['sha']}")
            if blob['encoding'] != 'base64':
                raise GateError('неизвестная кодировка источника')
            sources[p] = base64.b64decode(blob['content']).decode()
        context['источники'] = sources
        if len(json.dumps(context, ensure_ascii=False).encode()) > MAX_BYTES:
            raise GateError('постановка и источники превышают лимит')
    return version, context, comments


def ensure(api, item, wait=None, *, sha=None, issue_only=False):
    key = handoff.issue_key(item)
    repo, num = key.split('#')
    if repo != REPO or item['content']['repository'].get('visibility') != 'PUBLIC' or not re.fullmatch('[1-9][0-9]*', num):
        raise GateError('Design доступен только для публичных задач G1')
    base, sha = BASE, sha or main_sha(api)
    profile = design_profile(api, sha)
    verify_workflow(api, sha, current=profile['api'] in ('hermes-api', 'models'))
    version, ctx, comments = collect(api, num, sha)
    criteria = ctx['критерии']
    if not criteria:
        question(api, base, num, 'Напишите в issue список под заголовком «Критерии приёмки».', issue_only=issue_only)
    wait = wait or {}
    answer = wait.get('answer') or {}
    if not issue_only and wait.get('problem', '').startswith('Design: ') and answer.get('source') == 'Mattermost':
        mark = f"{CLARIFICATION}{wait['id']} -->\n"
        if not any(c['user']['login'] == 'pfbot13' and c['body'].startswith(mark) for c in comments):
            public = re.search(r'^Для дизайна:[ \t]*(\S[^\n]*)$', answer['text'], flags=re.M)
            if not public:
                question(api, base, num, 'Уточните публичную часть ответа: ' + wait['problem'].splitlines()[0][8:])
            comments.append(publish(api, base, num, mark + public[1].strip()))
            version, ctx, comments = collect(api, num, sha)
    model, generation, usage, doc = remote_result(api, num, version, sha, comments, profile)
    if issue_only:
        import metrics
        cfg = product_config(api, sha)
        if cfg and cfg.delivery and not any(e['id'] == generation for e in metrics.read(comments, 'pfbot13', int(num))):
            event = metrics.event(generation, 'design', model=model, usage=usage, prices=cfg.delivery['prices'],
                                  **usage.get('sample', {}))
            publish(api, base, num, metrics.marker([event]))
    if main_sha(api) != sha or collect(api, num, sha)[0] != version:
        raise GateError('контекст изменился; нужен новый Design')
    if match := re.search(r'^Вопрос: ([^\n]{1,2000})$', doc, re.M):
        question(api, base, num, match[1], issue_only=issue_only)
    validate(doc, criteria, visual=ctx.get('визуальная', False))
    body = (f'<!-- fabric:design:v3 {version} -->\n**Design** · {provider_label(profile)} `{model}` · `{generation}` · '
            f"токены (вход/выход/всего): {usage['prompt_tokens']}/{usage['completion_tokens']}/{usage['total_tokens']}\n\n{doc}")
    for c in reversed(comments):
        if (c['body'] == body and c['user']['login'] == 'pfbot13' and
                c['html_url'] == f'https://github.com/{repo}/issues/{num}#issuecomment-{c["id"]}'):
            return c['html_url']
    return publish(api, base, num, body)['html_url']
