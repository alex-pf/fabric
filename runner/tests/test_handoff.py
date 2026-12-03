"""Полные тики отдельными процессами; сеть только на loopback, Hermes — дубль CLI."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

RUNNER = Path(__file__).resolve().parents[1]
MARK = '<!-- fabric:needs-human -->\nВыбрать вариант A или B?'


class HandoffTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.status = 'Todo'
        self.comments = []
        self.posts = {}
        self.prompts = []
        self.mm_down = False
        self.second_page = False
        case = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def handle_request(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length']))) if self.headers.get('Content-Length') else None
                result = case.route(self.path, body, self.headers.get('Authorization'))
                self.send_response(503 if case.mm_down and self.path.startswith('/api/v4') else 200)
                self.end_headers()
                self.wfile.write(json.dumps(result).encode())

            do_GET = do_POST = handle_request

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = f'http://127.0.0.1:{server.server_port}'
        (self.root / 'developer-mm.env').write_text(f'MM_URL={self.url}\nMM_ALEX_USER_ID=alex-id\nMM_BOT_TOKEN=test-only\n')
        cli = self.root / 'hermes'
        cli.write_text(f'''#!{sys.executable}
import json, os, sys, urllib.request
req=urllib.request.Request({self.url!r}+'/cycle',data=json.dumps([sys.argv[1:],os.getenv('HERMES_HOME'),os.getenv('MM_BOT_TOKEN')]).encode())
urllib.request.urlopen(req).read()
''')
        cli.chmod(0o700)

    def route(self, path, body, auth):
        if path == '/cycle':
            self.prompts.append(body)
            if len(self.prompts) == 1:
                self.status = 'In Progress'
                self.comment('pfbot13', MARK)
            else:
                self.status = 'need review'
            return {}
        if path == '/graphql':
            query = body['query']
            if 'items(first:' in query:
                item = {'id': 'item', 'fieldValueByName': {'name': self.status}, 'content': {'id': 'issue', 'number': 42, 'title': 'Task', 'url': 'https://github.com/alex-pf/g1/issues/42', 'repository': {'name': 'g1', 'owner': {'login': 'alex-pf'}}}}
                more = self.second_page and not body['variables'].get('after')
                return {'data': {'node': {'items': {'nodes': [] if more else [item], 'pageInfo': {
                    'hasNextPage': more, 'endCursor': 'next' if more else None}}}}}
            if 'mutation' in query:
                self.status = body['variables']['optionId']
            return {'data': {'node': {'field': {'id': 'field', 'options': [{'id': 'Todo', 'name': 'Todo'}]}}}}
        if path.split('?')[0] == '/repos/alex-pf/g1/issues/42/comments':
            self.assertEqual(auth, 'bearer fake-gh')
            if body is not None:
                self.comment('pfbot13', body['body'])
                return self.comments[-1]
            return self.comments
        self.assertEqual(auth, 'Bearer test-only')
        if path == '/api/v4/users/me':
            return {'id': 'developer-id', 'username': 'fixture-developer'}
        if path == '/api/v4/channels/direct':
            self.assertEqual(set(body), {'developer-id', 'alex-id'})
            return {'id': 'direct'}
        if path == '/api/v4/posts':
            self.assertEqual(body['channel_id'], 'direct')
            key = f'root{len(self.posts)}'
            self.posts[key] = dict(body, id=key, user_id='developer-id', root_id='')
            return self.posts[key]
        if path.startswith('/api/v4/channels/direct/posts') or (path.startswith('/api/v4/posts/root') and path.endswith('/thread')):
            return {'posts': self.posts, 'order': list(self.posts)}
        raise AssertionError(path)

    def comment(self, author, text):
        self.comments.append({'id': len(self.comments)+1, 'user': {'login': author}, 'body': text})

    def tick(self):
        cmd = f'''import watchdog as w
w.API={self.url!r}; w.GRAPHQL=w.API+'/graphql'
w.DEVELOPER_HOME={str(self.root/'developer')!r}; w.MM_ENV={str(self.root/'developer-mm.env')!r}
raise SystemExit(w.main())'''
        subprocess.run([sys.executable, '-c', cmd], cwd=RUNNER, check=True, capture_output=True, text=True, timeout=10,
                       env={'PATH': str(self.root)+':'+os.defpath, 'GH_TOKEN': 'fake-gh', 'BOARD_PROJECT_ID': 'board',
                            'RESUME_STATE': str(self.root/'state.json'), 'TICK_LOCK': str(self.root/'lock')})

    def test_entrypoint_provisions_isolated_home_without_another_gateway(self):
        data = self.root/'data'
        data.mkdir()
        (data/'config.yaml').write_text('model: example\n')
        (data/'state.db').write_text('scheduler sessions')
        cli = self.root/'hermes'
        cli.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$CALLS"\n')
        script = (RUNNER/'entrypoint.sh').read_text().replace('DATA=/opt/data', f'DATA={data}').replace('/opt/fabric/runner', str(RUNNER))
        subprocess.run(['bash','-ec',script], check=True, env={'PATH': str(self.root)+':'+os.defpath,
                                                               'CALLS': str(self.root/'calls')})
        profile = data/'profiles/developer'
        self.assertFalse(profile.is_symlink())
        self.assertFalse((profile/'state.db').exists())
        self.assertEqual((data/'state.db').read_text(), 'scheduler sessions')
        self.assertEqual((profile/'config.yaml').read_text(), 'model: example\n')
        self.assertEqual((self.root/'calls').read_text().count('gateway run'), 1)

    def test_wait_survives_restart_without_retry_or_duplicate_dm(self):
        self.tick()
        self.tick()
        self.tick()
        self.assertEqual(self.status, 'In Progress')
        self.assertEqual(len(self.prompts), 1)
        self.assertEqual(len(self.posts), 1)
        self.assertIn('#42', self.posts['root0']['message'])
        self.assertIn('Выбрать вариант A или B?', self.posts['root0']['message'])
        self.assertEqual(self.prompts[0][1:], [str(self.root/'developer'), None])
        self.assertIn('Ты — Developer', self.prompts[0][0][-1])
        self.assertIn('<!-- fabric:needs-human -->', self.prompts[0][0][-1])

    def test_recovers_dm_after_lost_post_receipt(self):
        self.tick()
        self.tick()
        state_file = self.root/'state.json'
        self.assertIn('thread', json.loads(state_file.read_text())['human_waits']['alex-pf/g1#42'])
        state_file.unlink()  # GitHub-вопрос и отправленный DM уже существуют
        self.tick()
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(len(self.prompts), 1)

    def test_parking_opens_a_real_human_wait(self):
        self.status = 'In Progress'
        (self.root/'state.json').write_text(json.dumps({'cards': {'42': {'attempts': 10}}}))
        self.tick()
        self.tick()
        self.assertEqual(len(self.posts), 1)
        self.assertIn('10', self.posts['root0']['message'])
        self.assertEqual(len(self.prompts), 0)

    def test_blocked_card_on_second_board_page(self):
        self.second_page = True
        self.status = 'In Progress'
        self.comment('pfbot13', MARK)
        self.tick()
        self.assertEqual(len(self.posts), 1)

    def test_reopened_issue_does_not_consume_old_reply(self):
        self.tick()
        self.comment('alex-pf', 'Первый ответ')
        self.tick()
        self.tick()  # need review, приватный текст больше не нужен
        self.status = 'Todo'
        self.tick()
        self.assertNotIn('Первый ответ', self.prompts[-1][0][-1])

    def test_new_question_requires_fresh_answer(self):
        self.tick()
        self.comment('alex-pf', 'Первый ответ')
        self.tick()
        self.status = 'In Progress'
        self.comment('pfbot13', MARK+' Второй вопрос.')
        self.tick()
        self.assertEqual(len(self.prompts), 2)
        self.assertEqual(len(self.posts), 2)

    def test_only_new_comment_from_alex_wakes_even_when_mm_is_down(self):
        self.comment('alex-pf', 'Устаревший ответ')
        self.tick()
        self.comment('another-user', 'Поддельный ответ')
        self.mm_down = True
        self.tick()
        self.assertEqual(len(self.prompts), 1)
        self.comment('alex-pf', 'Выбираю B')
        self.tick()
        self.tick()
        self.assertEqual(len(self.prompts), 2)
        self.assertIn('Выбираю B', self.prompts[-1][0][-1])

    def test_only_alex_in_matching_dm_thread_wakes_once(self):
        self.tick()
        self.tick()
        for name, author, channel, root in [('other', 'stranger', 'direct', 'root0'),
                                            ('channel', 'alex-id', 'another', 'root0'),
                                            ('unthreaded', 'alex-id', 'direct', ''),
                                            ('thread', 'alex-id', 'direct', 'other-root')]:
            self.posts[name] = dict(id=name, user_id=author, channel_id=channel, root_id=root, message='No')
        self.tick()
        self.assertEqual(len(self.prompts), 1)
        self.posts['answer'] = dict(id='answer', user_id='alex-id', channel_id='direct', root_id='root0', message='Выбираю A')
        self.tick()
        self.tick()
        self.assertEqual(len(self.prompts), 2)
        self.assertIn('Выбираю A', self.prompts[-1][0][-1])
        self.assertEqual(len([p for p in self.posts.values() if p['user_id'] == 'developer-id']), 1)

