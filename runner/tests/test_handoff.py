"""Полные тики отдельными процессами; сеть только на loopback, Hermes — дубль CLI."""
import json
import io
import zipfile
import hashlib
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
        self.results = {}
        self.sha = "b"*40
        self.design_inputs = []
        self.design_question = False
        self.issue_body = '## Критерии приёмки\n- Результат виден'
        self.private = False
        self.receipt_broken = False
        self.edit_during_design = False
        self.withdraw_during_design = False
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
        if path.startswith('/repos/alex-pf/g1/contents/.fabric.yaml?ref='):
            import base64  # продукт без секции design — профиль Design по умолчанию (#56)
            return dict(type='file', encoding='base64', content=base64.b64encode(b'stages: [design, develop]\n').decode())
        if path.startswith('/repos/alex-pf/g1/contents/.github/workflows/fabric-design.yml?ref='):
            import base64
            wf = (RUNNER/'templates/g1/fabric-design.yml').read_bytes().replace(b'FABRIC_COMMIT_SHA', b'a'*40)
            return dict(type='file',encoding='base64',content=base64.b64encode(wf).decode())
        if path == '/repos/alex-pf/g1':
            return {'visibility':'public','default_branch':'main'}
        if path == '/repos/alex-pf/g1/git/ref/heads/main':
            return {'object':{'sha':self.sha}}
        if path.rsplit('/',1)[0].endswith('/actions/runs'):
            return self.results[int(path.rsplit('/',1)[1])]['run']
        if path.endswith('/dispatches'):
            version = body['inputs']['version']
            rid = len(self.results)+1
            self.results[rid] = {'run':dict(repository={'full_name':'alex-pf/g1'}, head_repository={'full_name':'alex-pf/g1'},
                head_branch='main',head_sha=self.sha,path='.github/workflows/fabric-design.yml',event='workflow_dispatch',
                display_title=f'Design #42 {version}',status='completed',conclusion='success',id=rid,run_attempt=1), 'version':version}
            return {'workflow_run_id':rid}
        if '/artifacts?name=' in path:
            rid = int(path.split('/runs/')[1].split('/')[0]); raw = self.results[rid]['raw']
            return {'total_count':1,'artifacts':[dict(name=f'design-{rid}-1',expired=False,id=rid,size_in_bytes=len(raw),
                                                     digest='sha256:'+hashlib.sha256(raw).hexdigest())]}
        if path.startswith('/archive/'):
            return list(self.results[int(path.split('/')[-1])]['raw'])
        if path == '/design':
            self.design_inputs.append(body)
            if self.edit_during_design:
                self.issue_body += '\n- Новый критерий'
            if self.withdraw_during_design:
                self.status = 'Backlog'
            return dict(provider='openai', model='gpt-6.2-sol', generation='chatcmpl-fixture',
                        usage=dict(prompt_tokens=5, completion_tokens=2, total_tokens=7), doc=self.document())
        if path == '/repos/alex-pf/g1/issues/42':
            return {'title': 'Task', 'body': self.issue_body, 'state':'open'}
        if path == '/repos/alex-pf/g1/git/trees/'+self.sha+'?recursive=1':
            return {'truncated': False, 'tree': [{'type': 'blob', 'path': 'docs/ux.md', 'sha': 'abc', 'size': 7, 'mode': '100644'}]}
        if path == '/repos/alex-pf/g1/git/blobs/abc':
            return {'encoding': 'base64', 'content': 'VVggc3BlYw=='}
        if path.startswith('/repos/alex-pf/g1/issues/comments/'):
            result = self.comments[int(path.rsplit('/',1)[1])-1]
            return dict(result, body='другой текст') if self.receipt_broken else result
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
                item['content']['repository']['visibility'] = 'PRIVATE' if self.private else 'PUBLIC'
                more = self.second_page and not body['variables'].get('after')
                return {'data': {'node': {'items': {'nodes': [] if more else [item], 'pageInfo': {
                    'hasNextPage': more, 'endCursor': 'next' if more else None}}}}}
            if 'mutation' in query:
                self.status = body['variables']['optionId']
            return {'data': {'node': {'field': {'id': 'field', 'options': [{'id': s, 'name': s} for s in ('Todo','In Progress')]}}}}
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
        n = len(self.comments)+1
        self.comments.append({'id': n, 'user': {'login': author}, 'body': text, 'html_url': f'https://github.com/alex-pf/g1/issues/42#issuecomment-{n}'})

    def document(self):
        if self.design_question and len(self.design_inputs) == 1:
            return 'Вопрос: Нужно ли показывать результат сразу?'
        return ('## Цель и границы\nТолько отображение результата.\n## Критерии приёмки\nAC1: Результат виден → вывести → проверить текст.\n'
                '## Технические решения\nИзменить виджет результата.\n## План тестов\nНажать кнопку и проверить текст.\n'
                '## Риски, конфликты и вопросы\nКонфликтов нет.\nСтатус: готово')

    def tick(self, *, run_worker=True):
        cmd = f'''import json, urllib.request, watchdog as w
w.design.archive=lambda rid: bytes(w.api('GET','/archive/'+str(rid)))
w.API={self.url!r}; w.GRAPHQL=w.API+'/graphql'
w.DEVELOPER_HOME={str(self.root/'developer')!r}; w.MM_ENV={str(self.root/'developer-mm.env')!r}
raise SystemExit(w.main())'''
        subprocess.run([sys.executable, '-c', cmd], cwd=RUNNER, check=True, capture_output=True, text=True, timeout=10,
                       env={'PATH': str(self.root)+':'+os.defpath, 'GH_TOKEN': 'fake-gh', 'BOARD_PROJECT_ID': 'board',
                            'RESUME_STATE': str(self.root/'state.json'), 'TICK_LOCK': str(self.root/'lock')})

        # A separate worker builds public context, then the next watchdog tick consumes the artifact.
        if not run_worker:
            return
        for rid, entry in list(self.results.items()):
            if 'raw' in entry:
                continue
            from unittest.mock import patch
            sys.path.insert(0,str(RUNNER))
            import hosted_design as hosted
            def api(method, path, payload=None):
                return self.route(path, payload, 'bearer fake-gh')
            with patch.object(hosted, 'generate', lambda skill, ctx, profile=None: self.route('/design', [skill,ctx], None)):
                result = hosted.infer(hosted.prepare(api, '42', entry['version'], self.sha, rid, 1))
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, 'w') as archive:
                archive.writestr('result.json', json.dumps(result))
            entry['raw'] = buf.getvalue()
            state = json.loads((self.root/'state.json').read_text())
            state.pop('design_retry', None)  # Simulate the next scheduled tick.
            (self.root/'state.json').write_text(json.dumps(state))
            self.tick(run_worker=False)

    def test_entrypoint_provisions_isolated_home_without_another_gateway(self):
        data = self.root/'data'
        data.mkdir()
        (data/'config.yaml').write_text('model: example\n')
        (data/'state.db').write_text('scheduler sessions')
        cli = self.root/'hermes'
        cli.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$CALLS"\n' +
                       'if [ "$2" = create ]; then mkdir -p "$HERMES_HOME/cron"; ' +
                       '''printf '%s' '{"jobs":[{"id":"created","name":"fabric-board-watchdog","script":"watchdog.py","no_agent":true,"enabled":true,"deliver":"local","schedule":{"kind":"cron","expr":"*/3 * * * *"}}]}' > "$HERMES_HOME/cron/jobs.json"; fi\n''')
        subprocess.run(['bash','-ec','umask 077; exec bash "$1"', 'test', RUNNER/'provision.sh'], check=True, env={'PATH': str(self.root)+':'+os.defpath,
                                                               'HERMES_HOME': str(data), 'CALLS': str(self.root/'calls')})
        for helper in ('design.py', 'handoff.py'):
            self.assertEqual((data/'scripts'/helper).stat().st_mode & 0o777, 0o640)
        profile = data/'profiles/developer'
        self.assertFalse(profile.is_symlink())
        self.assertFalse((profile/'state.db').exists())
        self.assertEqual((data/'state.db').read_text(), 'scheduler sessions')
        self.assertEqual((profile/'config.yaml').read_text(), 'model: example\n')
        self.assertEqual((self.root/'calls').read_text().count('gateway run'), 1)
        for path in ('design.py', 'skills/detailed-design/SKILL.md', 'design-profile/config.yaml', 'templates/g1/fabric-design.yml'):
            self.assertEqual((data/'scripts'/path).read_bytes(), (RUNNER/path).read_bytes())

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

    def test_published_design_precedes_code_and_survives_restart(self):
        self.tick()
        self.assertEqual(len(self.design_inputs), 1)
        skill, ctx = self.design_inputs[0]
        self.assertIn('Детальное проектирование', skill)
        self.assertIn('UX spec', str(ctx))
        self.assertIn('Результат виден', str(ctx))
        design_comment, = [c for c in self.comments if 'chatcmpl-fixture' in c['body']]
        self.assertIn('5/2/7', design_comment['body'])
        self.assertIn(design_comment['html_url'], self.prompts[0][0][-1])
        self.tick()
        self.posts['answer'] = dict(id='answer', user_id='alex-id', channel_id='direct', root_id='root0', message='Приватный выбор')
        self.tick()
        self.assertEqual(len(self.prompts), 2)
        self.assertEqual(len(self.design_inputs), 1)
        self.assertNotIn('Приватный выбор', str(self.comments))

    def test_worker_rejects_stale_version_before_inference(self):
        sys.path.insert(0,str(RUNNER))
        import hosted_design as hosted
        from unittest.mock import patch
        with patch.object(hosted, 'generate') as model, self.assertRaises(hosted.GateError):
            hosted.infer(hosted.prepare(lambda m,p: self.route(p,None,'bearer fake-gh'), '42','0'*64,self.sha,1,1))
        model.assert_not_called()

    def test_missing_criterion_in_matrix_closes_gate(self):
        self.issue_body += '\n- Счётчик доступен с клавиатуры'
        self.tick()
        self.assertEqual(len(self.design_inputs), 1)
        self.assertEqual(self.prompts, [])
        self.assertFalse(any('**Design**' in c['body'] for c in self.comments))

    def test_new_sha_wakes_card_without_repaying_old_context(self):
        state = self.root/'state.json'
        state.write_text(json.dumps({'design_retry': {'alex-pf/g1#42':
            {'sha':self.sha, 'until':'2099-01-01T00:00:00+00:00'}}}))
        self.tick()
        self.assertEqual(self.design_inputs, [])
        self.sha = 'c'*40
        self.tick()
        self.assertEqual(len(self.design_inputs), 1)

    def test_legacy_backoff_does_not_hide_new_pin(self):
        (self.root/'state.json').write_text(json.dumps({'design_retry': {'alex-pf/g1#42': '2099-01-01T00:00:00+00:00'}}))
        self.tick()
        self.assertEqual(len(self.design_inputs), 1)

    def test_private_repo_does_not_send_design_inputs(self):
        self.private = True
        self.tick()
        self.assertEqual(self.design_inputs, [])
        self.assertEqual(self.prompts, [])

    def test_withdrawn_card_during_design_does_not_start_paid_cycle(self):
        self.withdraw_during_design = True
        self.tick()
        self.assertEqual(self.prompts, [])

    def test_changed_issue_during_generation_does_not_start_paid_cycle(self):
        self.edit_during_design = True
        self.tick()
        self.assertEqual(self.prompts, [])

    def test_failed_publication_readback_prevents_paid_start(self):
        self.receipt_broken = True
        self.tick()
        self.assertEqual(self.prompts, [])

    def test_design_blocker_waits_and_uses_only_public_part_of_dm(self):
        self.design_question = True
        self.tick()
        self.tick()
        self.assertEqual(self.prompts, [])
        self.assertEqual(len(self.posts), 1)
        self.posts['answer'] = dict(id='answer', user_id='alex-id', channel_id='direct', root_id='root0',
                                    message='Для дизайна: Показывать сразу.\nЧастная деталь')
        self.tick()
        self.assertEqual(len(self.prompts), 1)
        self.assertIn('Показывать сразу.', str(self.design_inputs[-1]))
        self.assertNotIn('Частная деталь', str(self.design_inputs))
        self.assertNotIn('Частная деталь', str(self.comments))
        self.assertNotIn('Частная деталь', str(self.prompts))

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

