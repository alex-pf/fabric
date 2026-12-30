"""Модели ролей и приёмник вебхука: границы, ошибки, подпись."""
import hashlib
import hmac
from email.message import Message
from io import BytesIO
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import design
import fabric_config as fc
import models
import webhook

ANSWER = dict(subtype='success', stop_reason='end_turn', result='ok', usage=dict(input_tokens=1, output_tokens=2))


class Models(unittest.TestCase):
    def claude(self, stdout, **env):
        done = Mock(stdout=stdout if isinstance(stdout, str) else json.dumps(stdout))
        with patch.dict(os.environ, dict(dict(PATH='/bin', CLAUDE_CODE_OAUTH_TOKEN='tok', FABRIC_BOT_TOKEN='bot'), **env), clear=True), \
                patch.object(models.subprocess, 'run', return_value=done) as run:
            return models.run('claude-opus-5-6', 'system', 'user'), run

    def test_claude_has_no_tools_and_sees_only_its_own_secret(self):
        reply, run = self.claude(ANSWER)
        self.assertEqual((reply['provider'], reply['doc']), ('models', 'ok'))
        self.assertEqual(reply['usage'], dict(prompt_tokens=1, completion_tokens=2, total_tokens=3))
        self.assertRegex(reply['generation'], design.GENERATION_ID['models'])
        args, env = run.call_args.args[0], run.call_args.kwargs['env']
        self.assertEqual(args[args.index('--tools') + 1], '')
        self.assertIn('--strict-mcp-config', args)
        self.assertNotIn('tok', args)
        self.assertNotIn('FABRIC_BOT_TOKEN', env)

    def test_claude_errors_are_named_without_details(self):
        for status, word in [(401, 'отклонён'), (429, 'лимит'), (None, 'полного')]:
            with self.subTest(status=status), self.assertRaisesRegex(design.GateError, word):
                self.claude(dict(ANSWER, is_error=True, api_error_status=status, result='private'))
        for bad in ['', '[]', '{}', dict(ANSWER, stop_reason='max_tokens'), dict(ANSWER, result=' ')]:
            with self.subTest(bad=bad), self.assertRaises(design.GateError):
                self.claude(bad)
        with self.assertRaisesRegex(design.GateError, 'CLAUDE_CODE_OAUTH_TOKEN'):
            self.claude(ANSWER, CLAUDE_CODE_OAUTH_TOKEN=' ')

    def test_gigachat_requires_complete_answer(self):
        def ask(reply, **env):
            opener = Mock()
            if isinstance(reply, Exception):
                opener.open.side_effect = reply
            else:
                opener.open.return_value = BytesIO(json.dumps(reply).encode())
            with patch.dict(os.environ, dict(dict(GIGACHAT_API_KEY='key'), **env), clear=True), \
                    patch.object(models.request, 'build_opener', return_value=opener):
                return models.run('GigaChat-4-708B-A41B', 's', 'u'), opener
        good = dict(choices=[dict(finish_reason='stop', message=dict(content='код'))], usage=dict(prompt_tokens=3, completion_tokens=4))
        reply, opener = ask(good)
        self.assertEqual((reply['doc'], reply['usage']['total_tokens']), ('код', 7))
        self.assertEqual(opener.open.call_args.args[0].get_header('Authorization'), 'Bearer key')
        cut = dict(good, choices=[dict(good['choices'][0], finish_reason='length')])
        for bad in [cut, {}, OSError(), HTTPError('u', 401, 'private', Message(), BytesIO(b''))]:
            with self.subTest(bad=bad), self.assertRaises(design.GateError):
                ask(bad)
        with self.assertRaisesRegex(design.GateError, 'GIGACHAT_API_KEY'):
            ask(good, GIGACHAT_API_KEY='')

    def test_unknown_model_is_rejected_before_any_call(self):
        with self.assertRaises(design.GateError):
            models.run('gpt-x', 's', 'u')


class Masks(unittest.TestCase):
    def test_masks_never_reach_service_files(self):
        for path in ['lib/a.dart', 'lib/game/x/y.dart', 'test/a_test.dart']:
            self.assertTrue(fc.matches(path, ('lib/**', 'test/**')), path)
        for path in ['.github/workflows/ci.yml', '.fabric.yaml', 'AGENTS.md', 'lib/AGENTS.md', 'lib/../a.dart', 'lib/a.sh',
                     'tool/x.py', 'library/a.dart', '/lib/a.dart', 'lib//a.dart', 'docs/a.md']:
            self.assertFalse(fc.matches(path, ('lib/**', 'test/**')), path)


class Webhook(unittest.TestCase):
    BOARDS = {'PVT_board': 'alex-pf/g1'}

    def setUp(self):
        self.send = Mock()
        self.receiver = webhook.Receiver(b's'*32, self.BOARDS, 'pfbot13', self.send)
        self.payload = dict(action='edited', sender=dict(login='alex-pf'), changes=dict(field_value=dict(field_name='Status')),
                            projects_v2_item=dict(project_node_id='PVT_board', content_type='Issue'))

    def post(self, delivery='delivery-1', secret=b's'*32, event='projects_v2_item', **over):
        body = json.dumps(dict(self.payload, **over)).encode()
        sign = 'sha256=' + hmac.new(secret, body, hashlib.sha256).hexdigest()
        return self.receiver.accept({'X-Hub-Signature-256': sign, 'X-GitHub-Delivery': delivery, 'X-GitHub-Event': event}, body)

    def test_human_move_starts_one_tick(self):
        self.assertEqual((self.post(), self.post()), (202, 204))
        self.send.assert_called_once_with('alex-pf/g1')

    def test_ignores_bot_other_fields_boards_and_events(self):
        item = self.payload['projects_v2_item']
        for over in [dict(sender=dict(login='pfbot13')), dict(changes=dict(field_value=dict(field_name='Title'))), dict(changes=None),
                     dict(action='deleted'), dict(projects_v2_item=dict(item, project_node_id='PVT_other')),
                     dict(projects_v2_item=dict(item, content_type='DraftIssue')), dict(event='ping')]:
            with self.subTest(over=over):
                self.assertEqual(self.post(**over), 204)
        self.send.assert_not_called()

    def test_bad_signature_and_failed_dispatch(self):
        self.assertEqual(self.post(secret=b'x'*32), 401)
        self.assertEqual(self.receiver.accept({}, b'{}'), 401)
        self.send.side_effect = [OSError(), None]
        self.assertEqual((self.post(), self.post()), (502, 202))


class Events(unittest.TestCase):
    def test_wrapper_events_reach_the_reusable_workflow(self):
        root = Path(__file__).resolve().parents[2]
        wrapper = yaml.safe_load((root/'runner/templates/product/fabric-dispatch.yml').read_text())
        called = yaml.safe_load((root/'.github/workflows/dispatch.yml').read_text())['jobs']['dispatch']['if']
        for event in wrapper[True]:
            self.assertIn(f'"{event}"', called)
        self.assertIn("!= 'pfbot13'", wrapper['jobs']['dispatch']['if'])
        self.assertIn('!github.event.issue.pull_request', wrapper['jobs']['dispatch']['if'])

    def test_model_keys_are_only_in_the_model_job(self):
        jobs = yaml.safe_load((Path(__file__).resolve().parents[2]/'.github/workflows/agent.yml').read_text())['jobs']
        for key in ('CLAUDE_CODE_OAUTH_TOKEN', 'GIGACHAT_API_KEY'):
            self.assertEqual([name for name, job in jobs.items() if key in str(job)], ['remote-propose'])
        steps = [s for s in jobs['remote-propose']['steps'] if 'CLAUDE_CODE_OAUTH_TOKEN' in str(s)]
        self.assertEqual([s['run'] for s in steps], ['python3 -Es fabric/runner/remote_develop.py infer'])


if __name__ == '__main__':
    unittest.main()
