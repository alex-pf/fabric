"""Модели ролей напрямую из джобы Actions: Claude по подписке и GigaChat по API.

Модель получает текст и возвращает текст. Claude Code запускается без инструментов, настроек и MCP
в пустом каталоге, поэтому содержимое issue не может ничего выполнить на раннере.
"""
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import time
from http.client import HTTPException
from urllib import error, request

from design import GateError, MAX_BYTES, NoRedirect


class Unavailable(GateError):
    """Временный сбой модели: сделанное в запуске нужно сохранить и продолжить позже."""


class Filtered(GateError):
    """Фильтр содержания провайдера отклонил запрос. Повтор того же текста бесполезен."""


class Incomplete(GateError):
    """Модель ответила, но не закончила: имеет смысл спросить ещё раз."""


GENERATION = r'call_[a-f0-9]{32}'
MAX_REPLY = 400_000
GIGACHAT = 'https://api.aistudio.giga.chat/v1/chat/completions'


def claude(model, instructions, source):
    token = os.environ.get('CLAUDE_CODE_OAUTH_TOKEN', '').strip()
    if not token:
        raise GateError('не задан секрет CLAUDE_CODE_OAUTH_TOKEN')
    with tempfile.TemporaryDirectory(dir=os.environ.get('RUNNER_TEMP')) as folder:
        home, cwd, system = Path(folder) / 'home', Path(folder) / 'empty', Path(folder) / 'system.txt'
        home.mkdir()
        cwd.mkdir()
        system.write_text(instructions, encoding='utf-8')
        try:
            done = subprocess.run(
                ['claude', '-p', '--model', model, '--tools', '', '--setting-sources', '', '--strict-mcp-config',
                 '--disable-slash-commands', '--no-session-persistence', '--system-prompt-file', str(system),
                 '--output-format', 'json'],
                input=source, capture_output=True, text=True, timeout=1200, cwd=cwd,
                env=dict(PATH=os.environ.get('PATH', '/usr/bin:/bin'), HOME=str(home), LANG='C.UTF-8',
                         CLAUDE_CODE_OAUTH_TOKEN=token, DISABLE_AUTOUPDATER='1'))
        except subprocess.TimeoutExpired:
            raise Unavailable('Claude: таймаут; запрос не повторялся') from None
        except OSError:
            raise GateError('Claude Code не установлен на раннере') from None
    try:
        reply = json.loads(done.stdout)
        status = reply.get('api_error_status')
        if reply.get('is_error') or reply.get('subtype') != 'success' or reply.get('stop_reason') != 'end_turn':
            reason = {401: 'токен отклонён', 403: 'токен отклонён', 429: 'исчерпан лимит подписки'}.get(status, 'нет полного ответа')
            kind = GateError if status in (401, 403) else Unavailable
            raise kind(f'Claude: {reason}' + (f' (HTTP {status})' if type(status) is int else ''))
        usage = reply['usage']
        prompt = sum(usage.get(k) or 0 for k in
                     ('input_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens'))
        return reply['result'], prompt, usage['output_tokens']
    except (ValueError, KeyError, TypeError, AttributeError):
        raise GateError('Claude: ответ не разобран') from None


def stream_reply(lines, limit):
    """Собирает ответ из SSE. Без finish_reason=stop и расхода токенов ответ считается обрезанным."""
    parts, size, finish, usage = [], 0, None, None
    for raw in lines:
        line = raw.decode('utf-8').strip()
        if time.monotonic() > limit:
            raise Unavailable('GigaChat: таймаут')
        if not line.startswith('data:') or line == 'data: [DONE]':
            continue
        chunk = json.loads(line[5:])
        if 'error' in chunk:
            raise Unavailable('GigaChat: ошибка в потоке')
        usage = chunk.get('usage') or usage
        for choice in chunk.get('choices') or []:
            text = (choice.get('delta') or {}).get('content') or ''
            parts.append(text)
            size += len(text)
            finish = choice.get('finish_reason') or finish
        if size > MAX_REPLY:
            raise Incomplete('ответ слишком длинный')
    if finish is None or not usage:
        raise Unavailable('GigaChat: поток оборван')
    if finish == 'content_filter':
        raise Filtered('фильтр содержания GigaChat отклонил текст задачи')
    if finish != 'stop':
        raise Incomplete('ответ слишком длинный и оборван')
    return ''.join(parts), usage['prompt_tokens'], usage['completion_tokens']


def gigachat(model, instructions, source):
    key = os.environ.get('GIGACHAT_API_KEY', '').strip()
    if not key:
        raise GateError('не задан секрет GIGACHAT_API_KEY')
    # Поток обязателен: ответ целиком прокси GigaChat обрывает через минуту с HTTP 504.
    # Ответ длиннее ~6 тысяч токенов не приходит и потоком, поэтому лид даёт в задаче один файл.
    body = dict(model=model, max_tokens=32000, temperature=0.1, stream=True, stream_options=dict(include_usage=True),
                messages=[dict(role='system', content=instructions), dict(role='user', content=source)])
    req = request.Request(GIGACHAT, data=json.dumps(body).encode(),
                          headers={'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'})
    for attempt in range(3):
        try:
            with request.build_opener(request.ProxyHandler({}), NoRedirect()).open(req, timeout=150) as resp:
                return stream_reply(resp, time.monotonic() + 600)
        except error.HTTPError as exc:
            exc.close()
            if exc.code != 429 and exc.code < 500:
                raise GateError(f'GigaChat: HTTP {exc.code}') from None
            problem = f'GigaChat: HTTP {exc.code}'
        except Unavailable as exc:
            problem = str(exc)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, HTTPException):
            problem = 'GigaChat: ошибка транспорта или ответа'
        print(f'{problem}, попытка {attempt + 1}/3', flush=True)
        if attempt < 2:
            time.sleep(20 * (attempt + 1))
    raise Unavailable(problem)


def provider(model):
    for prefix, call in (('claude-', claude), ('GigaChat-', gigachat)):
        if model.startswith(prefix):
            return call
    raise GateError('неизвестная модель: ' + model[:100])


def run(model, instructions, source):
    call = provider(model)
    if len(source.encode()) > MAX_BYTES:
        raise GateError('превышен размер контекста')
    doc, prompt, completion = call(model, instructions, source)
    if not isinstance(doc, str) or not doc.strip() or len(doc) > MAX_REPLY:
        raise GateError('модель вернула пустой или слишком большой ответ')
    return dict(provider='models', model=model, generation='call_' + secrets.token_hex(16), doc=doc,
                usage=dict(prompt_tokens=prompt, completion_tokens=completion, total_tokens=prompt + completion))
