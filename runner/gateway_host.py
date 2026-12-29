#!/usr/bin/env python3
"""Шлюз моделей на сервере владельца. Только stdlib; ставится gateway-install.sh.

    gateway_host.py serve     служба: Unix-сокет, лимиты, вызовы Claude и GigaChat
    gateway_host.py connect   принудительная команда SSH: stdin → сокет → stdout

Claude запускается без инструментов, настроек и MCP: модель только отвечает текстом.
Лимиты закрыты по умолчанию: счётчик списывается до вызова, сбой чтения счётчика — отказ.
"""
import datetime
import fcntl
import json
import os
from pathlib import Path
import secrets
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request

SOCKET = '/run/fabric-gateway/gateway.sock'
STATE = Path('/var/lib/fabric-gateway')
MAX_REQUEST = 1_200_000
MAX_REPLY = 400_000
SLOTS = threading.BoundedSemaphore(2)
MODELS = {'claude-opus-5-6': ('claude', 80), 'GigaChat-4-708B-A41B': ('gigachat', 400)}  # вызовов в сутки


class Refused(Exception):
    """Код ошибки, безопасный для публичного журнала."""


def reserve(model, limit, state=STATE):
    day = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    try:
        with (state / 'usage.json').open('a+') as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            stream.seek(0)
            raw = stream.read()
            data = json.loads(raw) if raw else {}
            used = data.get(day, {})
            count = used.get(model, 0)
            if type(count) is not int or count < 0:
                raise ValueError
            if count >= limit:
                raise Refused('daily_limit')
            used[model] = count + 1
            stream.seek(0)
            stream.truncate()
            json.dump({day: used}, stream)
    except (OSError, ValueError, AttributeError):
        raise Refused('limits_unavailable') from None


def claude(model, instructions, source):
    check = subprocess.run(['/usr/local/bin/claude-task', 'limits'], capture_output=True, text=True, timeout=60)
    if check.returncode != 0 or 'можно запускать' not in check.stdout:  # порог владельца: 85% пятичасового окна
        raise Refused('quota')
    with tempfile.TemporaryDirectory() as cwd:
        system = Path(cwd) / 'system.txt'
        system.write_text(instructions, encoding='utf-8')
        try:
            done = subprocess.run(
                ['/usr/local/bin/claude', '-p', '--model', model, '--tools', '', '--setting-sources', '',
                 '--strict-mcp-config', '--disable-slash-commands', '--no-session-persistence',
                 '--system-prompt-file', str(system), '--output-format', 'json'],
                input=source, capture_output=True, text=True, timeout=1080, cwd=cwd,
                env={'HOME': '/root', 'PATH': '/usr/local/bin:/usr/bin:/bin', 'LANG': 'C.UTF-8'})
        except subprocess.TimeoutExpired:
            raise Refused('timeout') from None
    try:
        reply = json.loads(done.stdout)
    except ValueError:
        raise Refused('provider') from None
    if reply.get('is_error') or reply.get('subtype') != 'success' or reply.get('stop_reason') != 'end_turn':
        raise Refused('quota' if reply.get('api_error_status') == 429 else 'provider')
    usage = reply['usage']
    prompt = sum(usage.get(k) or 0 for k in ('input_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens'))
    return reply['result'], prompt, usage['output_tokens']


def gigachat(model, instructions, source):
    key = (Path(os.environ['CREDENTIALS_DIRECTORY']) / 'gigachat').read_text().strip()
    body = dict(model=model, max_tokens=32000, temperature=0.1,
                messages=[dict(role='system', content=instructions), dict(role='user', content=source)])
    req = urllib.request.Request('https://api.aistudio.giga.chat/v1/chat/completions', data=json.dumps(body).encode(),
                                 headers={'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=600) as resp:
            reply = json.loads(resp.read(8_000_000))
        choice, = reply['choices']
        if choice['finish_reason'] != 'stop':
            raise Refused('incomplete')
        return choice['message']['content'], reply['usage']['prompt_tokens'], reply['usage']['completion_tokens']
    except urllib.error.HTTPError as exc:
        exc.close()
        raise Refused('quota' if exc.code == 429 else 'provider') from None
    except (OSError, ValueError, KeyError, TypeError):
        raise Refused('provider') from None


def handle(raw, *, providers=None, reserve=reserve):
    try:
        data = json.loads(raw)
        if set(data) != {'model', 'instructions', 'source'} or not all(isinstance(v, str) and v for v in data.values()):
            raise ValueError
    except (ValueError, TypeError):
        raise Refused('request') from None
    if data['model'] not in MODELS:
        raise Refused('model')
    provider, limit = MODELS[data['model']]
    reserve(data['model'], limit)
    call = (providers or {'claude': claude, 'gigachat': gigachat})[provider]
    doc, prompt, completion = call(data['model'], data['instructions'], data['source'])
    if not doc or not doc.strip() or len(doc) > MAX_REPLY:
        raise Refused('incomplete')
    return dict(provider='gateway', model=data['model'], generation='gw_' + secrets.token_hex(16), doc=doc,
                usage=dict(prompt_tokens=prompt, completion_tokens=completion, total_tokens=prompt + completion))


class Handler(socketserver.StreamRequestHandler):
    timeout = 60

    def handle(self):
        started = datetime.datetime.now()
        model = '?'
        try:
            raw = self.rfile.read(MAX_REQUEST + 1)
            if len(raw) > MAX_REQUEST:
                raise Refused('request')
            if not SLOTS.acquire(timeout=900):
                raise Refused('busy')
            try:
                reply = handle(raw)
            finally:
                SLOTS.release()
            model = reply['model']
            status = f"ok {reply['usage']['prompt_tokens']}/{reply['usage']['completion_tokens']}"
        except Refused as exc:
            reply, status = {'error': str(exc)}, str(exc)
        except Exception as exc:  # noqa: BLE001 — наружу уходит только код
            reply, status = {'error': 'internal'}, type(exc).__name__
        print(f'{model}: {status}, {(datetime.datetime.now() - started).seconds} с', flush=True)
        self.wfile.write(json.dumps(reply, ensure_ascii=False).encode())


class Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True


def serve():
    Path(SOCKET).unlink(missing_ok=True)
    with Server(SOCKET, Handler) as server:
        os.chmod(SOCKET, 0o660)
        server.serve_forever()


def connect():
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(2100)
        sock.connect(SOCKET)
        sent = 0
        while chunk := sys.stdin.buffer.read1(65536):
            sent += len(chunk)
            if sent > MAX_REQUEST:
                sys.exit(1)
            sock.sendall(chunk)
        sock.shutdown(socket.SHUT_WR)
        while chunk := sock.recv(65536):
            sys.stdout.buffer.write(chunk)


if __name__ == '__main__':
    {'serve': serve, 'connect': connect}[sys.argv[1]]()
