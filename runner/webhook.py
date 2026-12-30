#!/usr/bin/env python3
"""Приёмник вебхука организации: перенос карточки человеком → тик диспетчера продукта.

GitHub не передаёт события Projects v2 в Actions, поэтому нужен этот мост. Он умеет одно:
запустить fabric-dispatch.yml на main. Решения принимает диспетчер по состоянию доски,
поэтому потеря, повтор или перестановка событий не меняют результат.

Окружение: LISTEN (адрес:порт), BOARDS (JSON {"PVT_…": "owner/repo"}), BOT; секреты — файлы
webhook_secret и github_token в CREDENTIALS_DIRECTORY.
"""
import collections
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import threading
import urllib.request

MAX_BODY = 1_000_000


def decide(event, payload, boards, bot):
    """Репозиторий продукта, которому нужен тик, или None."""
    if event != 'projects_v2_item' or not isinstance(payload, dict):
        return None
    item = payload.get('projects_v2_item') or {}
    if (payload.get('sender') or {}).get('login') == bot or item.get('content_type') != 'Issue':
        return None
    if payload.get('action') == 'edited':
        field = ((payload.get('changes') or {}).get('field_value') or {}).get('field_name')
        if field != 'Status':
            return None
    elif payload.get('action') not in ('created', 'restored'):
        return None
    return boards.get(item.get('project_node_id'))


def signed(secret, body, header):
    want = 'sha256=' + hmac.new(secret, body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(want.encode(), (header or '').encode())


def dispatch(repo, token):
    req = urllib.request.Request(
        f'https://api.github.com/repos/{repo}/actions/workflows/fabric-dispatch.yml/dispatches', method='POST',
        data=b'{"ref":"main"}', headers={'Authorization': 'Bearer ' + token, 'Accept': 'application/vnd.github+json',
                                         'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.status


class Receiver:
    def __init__(self, secret, boards, bot, send):
        self.secret, self.boards, self.bot, self.send = secret, boards, bot, send
        self.seen, self.lock = collections.OrderedDict(), threading.Lock()

    def accept(self, headers, body):
        if not signed(self.secret, body, headers.get('X-Hub-Signature-256')):
            return 401
        delivery = headers.get('X-GitHub-Delivery') or ''
        if not re.fullmatch('[A-Za-z0-9-]{8,64}', delivery):
            return 400
        try:
            payload = json.loads(body)
        except ValueError:
            return 400
        repo = decide(headers.get('X-GitHub-Event'), payload, self.boards, self.bot)
        if repo is None:
            return 204
        with self.lock:
            if delivery in self.seen:
                return 204
            self.seen[delivery] = True
            while len(self.seen) > 1000:
                self.seen.popitem(last=False)
        try:
            self.send(repo)
        except Exception as exc:  # noqa: BLE001 — GitHub покажет 502, событие можно доставить повторно
            with self.lock:
                self.seen.pop(delivery, None)
            print(f'{repo}: тик не запущен ({type(exc).__name__})', flush=True)
            return 502
        print(f'{repo}: тик запущен, событие {delivery}', flush=True)
        return 202


def handler(receiver):
    class Handler(BaseHTTPRequestHandler):
        timeout = 15
        server_version, sys_version = 'fabric', ''

        def do_POST(self):
            size = self.headers.get('Content-Length', '')
            if self.path != '/github' or not size.isdigit() or int(size) > MAX_BODY:
                return self.answer(404)
            self.answer(receiver.accept(self.headers, self.rfile.read(int(size))))

        def answer(self, code):
            self.send_response(code)
            self.send_header('Content-Length', '0')
            self.end_headers()

        def log_message(self, *args):
            pass
    return Handler


def main():
    creds = Path(os.environ['CREDENTIALS_DIRECTORY'])
    secret = (creds / 'webhook_secret').read_text().strip().encode()
    token = (creds / 'github_token').read_text().strip()
    if len(secret) < 32 or not token:
        raise SystemExit('нет секрета вебхука или токена')
    receiver = Receiver(secret, json.loads(os.environ['BOARDS']), os.environ.get('BOT', 'pfbot13'),
                        lambda repo: dispatch(repo, token))
    host, port = os.environ['LISTEN'].rsplit(':', 1)
    ThreadingHTTPServer((host, int(port)), handler(receiver)).serve_forever()


if __name__ == '__main__':
    main()
