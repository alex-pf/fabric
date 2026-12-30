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
from urllib import error, request

from design import GateError, MAX_BYTES, NoRedirect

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
            raise GateError('Claude: таймаут; запрос не повторялся') from None
        except OSError:
            raise GateError('Claude Code не установлен на раннере') from None
    try:
        reply = json.loads(done.stdout)
        status = reply.get('api_error_status')
        if reply.get('is_error') or reply.get('subtype') != 'success' or reply.get('stop_reason') != 'end_turn':
            reason = {401: 'токен отклонён', 403: 'токен отклонён', 429: 'исчерпан лимит подписки'}.get(status, 'нет полного ответа')
            raise GateError(f'Claude: {reason}' + (f' (HTTP {status})' if type(status) is int else ''))
        usage = reply['usage']
        prompt = sum(usage.get(k) or 0 for k in
                     ('input_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens'))
        return reply['result'], prompt, usage['output_tokens']
    except (ValueError, KeyError, TypeError, AttributeError):
        raise GateError('Claude: ответ не разобран') from None


def gigachat(model, instructions, source):
    key = os.environ.get('GIGACHAT_API_KEY', '').strip()
    if not key:
        raise GateError('не задан секрет GIGACHAT_API_KEY')
    body = dict(model=model, max_tokens=32000, temperature=0.1, stream=False,
                messages=[dict(role='system', content=instructions), dict(role='user', content=source)])
    req = request.Request(GIGACHAT, data=json.dumps(body).encode(),
                          headers={'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'})
    try:
        with request.build_opener(request.ProxyHandler({}), NoRedirect()).open(req, timeout=600) as resp:
            reply = json.loads(resp.read(8_000_000))
        choice, = reply['choices']
        if choice['finish_reason'] != 'stop':
            raise GateError('GigaChat: ответ обрезан')
        return choice['message']['content'], reply['usage']['prompt_tokens'], reply['usage']['completion_tokens']
    except error.HTTPError as exc:
        exc.close()
        raise GateError(f'GigaChat: HTTP {exc.code}') from None
    except (OSError, ValueError, KeyError, TypeError):
        raise GateError('GigaChat: ошибка транспорта или ответа') from None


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
