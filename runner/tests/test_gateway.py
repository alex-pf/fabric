"""Шлюз моделей и приёмник вебхука: границы, лимиты, подпись."""
import hashlib
import hmac
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import design
import fabric_config as fc
import gateway
import gateway_host as host
import webhook

ENV = dict(FABRIC_GATEWAY_HOST='models.example.org', FABRIC_GATEWAY_KEY='key', FABRIC_GATEWAY_KNOWN_HOSTS='known', PATH='/bin')
ANSWER = dict(provider='gateway', model='m', generation='gw_' + 'a'*32, doc='текст',
              usage=dict(prompt_tokens=1, completion_tokens=2, total_tokens=3))


class Client(unittest.TestCase):
    def ask(self, reply, **env):
        done = Mock(stdout=reply if isinstance(reply, bytes) else json.dumps(reply).encode())
        with patch.dict(os.environ, dict(ENV, **env), clear=True), \
                patch.object(gateway.subprocess, 'run', return_value=done) as run:
            return gateway.run('m', 'system', 'user'), run

    def test_strict_host_key_and_no_secret_in_arguments(self):
        reply, run = self.ask(ANSWER)
        self.assertEqual(reply, ANSWER)
        args = run.call_args.args[0]
        self.assertIn('StrictHostKeyChecking=yes', args)
        self.assertNotIn('key', args)
        self.assertEqual(run.call_args.kwargs['env'], {'PATH': '/bin'})

    def test_rejects_foreign_answers_and_bad_settings(self):
        for reply in [b'', b'[]', dict(error='quota'), dict(ANSWER, model='x'), dict(ANSWER, generation='run_1'),
                      dict(ANSWER, doc=' '), dict(ANSWER, provider='x')]:
            with self.subTest(reply=reply), self.assertRaises(design.GateError):
                self.ask(reply)
        for env in [dict(FABRIC_GATEWAY_HOST='-oProxyCommand=x'), dict(FABRIC_GATEWAY_KEY=' '), dict(FABRIC_GATEWAY_KNOWN_HOSTS='')]:
            with self.subTest(env=env), self.assertRaises(design.GateError):
                self.ask(ANSWER, **env)

    def test_transport_failures_are_not_retried(self):
        for exc in [subprocess.TimeoutExpired('ssh', 1), subprocess.CalledProcessError(255, 'ssh'), OSError()]:
            with patch.dict(os.environ, ENV, clear=True), \
                    patch.object(gateway.subprocess, 'run', side_effect=exc) as run, self.assertRaises(design.GateError):
                gateway.run('m', 's', 'u')
            run.assert_called_once()


class Host(unittest.TestCase):
    MODEL = 'claude-opus-5-6'

    def request(self, **over):
        return json.dumps(dict(dict(model=self.MODEL, instructions='i', source='s'), **over)).encode()

    def test_daily_limit_is_spent_before_the_call_and_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            for _ in range(2):
                host.reserve('m', 2, state)
            with self.assertRaisesRegex(host.Refused, 'daily_limit'):
                host.reserve('m', 2, state)
            host.reserve('other', 2, state)
            (state / 'usage.json').write_text('{broken')
            with self.assertRaisesRegex(host.Refused, 'limits_unavailable'):
                host.reserve('m', 2, state)
        calls = Mock()
        with self.assertRaises(host.Refused):
            host.handle(self.request(), providers={'claude': calls}, reserve=Mock(side_effect=host.Refused('daily_limit')))
        calls.assert_not_called()

    def test_only_known_models_and_exact_request(self):
        reply = host.handle(self.request(), providers={'claude': lambda *a: ('ok', 5, 2)}, reserve=Mock())
        self.assertEqual(reply['usage'], dict(prompt_tokens=5, completion_tokens=2, total_tokens=7))
        self.assertRegex(reply['generation'], design.GENERATION_ID['gateway'])
        for raw in [b'x', b'[]', self.request(model='other'), self.request(extra='x'), self.request(source='')]:
            with self.subTest(raw=raw), self.assertRaises(host.Refused):
                host.handle(raw, providers={}, reserve=Mock())

    def test_claude_runs_without_tools_and_respects_quota_gate(self):
        limits = Mock(returncode=3, stdout='нельзя')
        with patch.object(host.subprocess, 'run', return_value=limits) as run, self.assertRaisesRegex(host.Refused, 'quota'):
            host.claude(self.MODEL, 'i', 's')
        run.assert_called_once()
        answer = dict(subtype='success', stop_reason='end_turn', result='ok', usage=dict(input_tokens=1, output_tokens=2))
        with patch.object(host.subprocess, 'run', side_effect=[Mock(returncode=0, stdout='можно запускать'),
                                                               Mock(stdout=json.dumps(answer))]) as run:
            self.assertEqual(host.claude(self.MODEL, 'i', 's'), ('ok', 1, 2))
        args = run.call_args.args[0]
        self.assertEqual(args[args.index('--tools') + 1], '')
        self.assertIn('--strict-mcp-config', args)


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

    def test_gateway_key_is_only_in_the_model_job(self):
        jobs = yaml.safe_load((Path(__file__).resolve().parents[2]/'.github/workflows/agent.yml').read_text())['jobs']
        self.assertEqual([name for name, job in jobs.items() if 'FABRIC_GATEWAY_KEY' in str(job)], ['remote-propose'])


if __name__ == '__main__':
    unittest.main()
