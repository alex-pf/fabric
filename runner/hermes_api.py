"""Клиент выделенного Hermes API Server. Ни checkout, ни инструменты клиенту не делегируются."""
import json
import os
import re
import time
from urllib import error, request

from design import GateError, MAX_BYTES, NoRedirect

RUN_ID = r'run_[a-f0-9]{32}'
MODEL = r'[A-Za-z0-9][A-Za-z0-9._-]{0,99}'


def run(model, instructions, source):
    origin = os.environ.get('HERMES_API_URL', '')
    key = os.environ.get('HERMES_API_TOKEN', '')
    if not key or not re.fullmatch(r'https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?', origin):
        raise GateError('не задан ключ или HTTPS origin защищённого Environment')
    if not re.fullmatch(MODEL, model) or len(source.encode()) > MAX_BYTES:
        raise GateError('недопустимая модель или размер контекста')
    opener = request.build_opener(request.ProxyHandler({}), NoRedirect())

    def exchange(path, payload=None):
        req = request.Request(origin + '/v1/' + path,
                              data=None if payload is None else json.dumps(payload).encode(),
                              headers={'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'})
        try:
            with opener.open(req, timeout=30) as resp:
                raw = resp.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise GateError('ответ Hermes превышает лимит')
            return json.loads(raw)
        except error.HTTPError as exc:
            exc.close()
            raise GateError(f'Hermes API: HTTP {exc.code}') from None
        except (ValueError, OSError):
            raise GateError('ошибка транспорта или JSON Hermes API') from None

    tools = exchange('toolsets')
    if (tools.get('object') != 'list' or tools.get('platform') != 'api_server'
            or not isinstance(tools.get('data'), list) or not tools['data']
            or any(t.get('enabled') is not False for t in tools['data'])):
        raise GateError('профиль Hermes не подтвердил отключение toolsets')
    rid = exchange('runs', dict(provider='openai-codex', model=model, instructions=instructions,
                                input=source)).get('run_id')
    if not isinstance(rid, str) or not re.fullmatch(RUN_ID, rid):
        raise GateError('Hermes не выдал допустимый run_id')
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        result = exchange('runs/' + rid)
        if result.get('object') != 'hermes.run' or result.get('run_id') != rid:
            raise GateError('не совпала идентичность запуска Hermes')
        if result.get('status') in ('queued', 'running'):
            time.sleep(2)
            continue
        runtime = result.get('runtime') or {}
        doc = result.get('output')
        if (result.get('status') != 'completed' or result.get('partial') or result.get('interrupted')
                or result.get('completed', True) is not True or runtime.get('provider') != 'openai-codex'
                or runtime.get('model') != model or not isinstance(doc, str) or not doc.strip()):
            raise GateError('Hermes не подтвердил завершение выбранной моделью Codex')
        usage = result.get('usage') or {}
        return dict(provider='hermes-api', model=model, generation=rid, doc=doc,
                    usage=dict(prompt_tokens=usage.get('input_tokens'), completion_tokens=usage.get('output_tokens'),
                               total_tokens=usage.get('total_tokens'), cost_usd=usage.get('cost_usd')))
    raise GateError('таймаут Hermes; повторный запрос не отправлен')
