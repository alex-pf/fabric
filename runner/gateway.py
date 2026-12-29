"""Клиент шлюза моделей (gateway_host.py). Ключи моделей не покидают сервер шлюза.

Actions получает отдельный SSH-ключ с единственной принудительной командой: один JSON-запрос
в stdin, один JSON-ответ в stdout. Ни оболочки, ни инструментов у модели нет.
"""
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from design import GateError, MAX_BYTES

MODEL = r'[A-Za-z0-9][A-Za-z0-9._-]{0,99}'
GENERATION = r'gw_[a-f0-9]{32}'
HOST = r'[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?'
TIMEOUT = 1200


def run(model, instructions, source):
    env = os.environ
    host, key, known = (env.get('FABRIC_GATEWAY_' + k, '') for k in ('HOST', 'KEY', 'KNOWN_HOSTS'))
    if not key.strip() or not known.strip() or not re.fullmatch(HOST, host):
        raise GateError('не настроен шлюз моделей в защищённом Environment')
    if not re.fullmatch(MODEL, model) or len(source.encode()) > MAX_BYTES:
        raise GateError('недопустимая модель или размер контекста')
    payload = json.dumps(dict(model=model, instructions=instructions, source=source), ensure_ascii=False).encode()
    with tempfile.TemporaryDirectory(dir=env.get('RUNNER_TEMP')) as folder:
        ident, hosts = Path(folder) / 'key', Path(folder) / 'known_hosts'
        ident.touch(mode=0o600)
        ident.write_text(key.strip() + '\n')
        hosts.write_text(known.strip() + '\n')
        try:
            raw = subprocess.run(
                ['ssh', '-F', '/dev/null', '-T', '-i', str(ident), '-o', 'BatchMode=yes', '-o', 'IdentitiesOnly=yes',
                 '-o', 'ConnectTimeout=20', '-o', 'ConnectionAttempts=3', '-o', 'ServerAliveInterval=30',
                 '-o', 'StrictHostKeyChecking=yes', '-o', f'UserKnownHostsFile={hosts}',
                 '-o', 'GlobalKnownHostsFile=/dev/null', f'fabric-gw@{host}', 'generate'],
                input=payload, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=TIMEOUT, check=True,
                env={'PATH': env.get('PATH', '/usr/bin:/bin')}).stdout
        except subprocess.TimeoutExpired:
            raise GateError('таймаут шлюза моделей; запрос не повторялся') from None
        except (OSError, subprocess.CalledProcessError):
            raise GateError('шлюз моделей недоступен') from None
    try:
        reply = json.loads(raw)
    except ValueError:
        raise GateError('шлюз вернул не JSON') from None
    if isinstance(reply, dict) and re.fullmatch('[a-z_]{1,40}', str(reply.get('error', ''))):
        raise GateError('шлюз моделей: ' + reply['error'])
    if (not isinstance(reply, dict) or reply.get('provider') != 'gateway' or reply.get('model') != model
            or not re.fullmatch(GENERATION, str(reply.get('generation'))) or not isinstance(reply.get('usage'), dict)
            or not isinstance(reply.get('doc'), str) or not reply['doc'].strip()):
        raise GateError('шлюз не подтвердил ответ выбранной модели')
    return reply
