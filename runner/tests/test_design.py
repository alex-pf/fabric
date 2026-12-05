"""Hosted generation contract. No external network or real credentials."""
from io import BytesIO
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import watchdog as w
import hosted_design as design

ITEM = {'id': 'item', 'content': {'id': 'issue', 'number': 42, 'title': 'Task',
        'url': 'https://github.com/alex-pf/g1/issues/42', 'repository': {'visibility': 'PUBLIC', 'name': 'g1', 'owner': {'login': 'alex-pf'}}}}


class Cycle(unittest.TestCase):
    def test_gate_error_does_not_consume_answer_or_start_implementation(self):
        wait = {'answer': {'source': 'Mattermost', 'text': 'Личное'}, 'problem': 'Вопрос'}
        state = {'human_waits': {'alex-pf/g1#42': wait}}
        with patch.object(w, 'api', side_effect=OSError), patch.object(w, 'save_state'), patch.object(w.subprocess, 'run') as paid:
            w.run_cycle('board', ITEM, state)
        paid.assert_not_called()
        self.assertNotIn('dispatched', wait)


class Paid(unittest.TestCase):
    def setUp(self):
        self.usage = dict(prompt_tokens=5, completion_tokens=2, total_tokens=7)
        self.reply = dict(model='gpt-6.2-sol', id='chatcmpl-demo', usage=self.usage,
                          choices=[dict(finish_reason='stop', message=dict(content='Document'))])

    def generate(self, env=None, failure=None):
        with patch.dict('os.environ', {'OPENAI_KEY_FOR_DEVELOPER':'fixture'} if env is None else env, clear=True), patch.object(design.request, 'build_opener') as build:
            self.open = build.return_value.open
            self.open.side_effect = failure or [self.visible(), BytesIO(json.dumps(self.reply).encode())]
            return design.infer(({'attempt':1}, {'issue':'task'}))

    @staticmethod
    def visible():
        return BytesIO(b'{"id":"gpt-6.2-sol","object":"model"}')

    def test_denial_is_safe_and_final(self):
        from email.message import Message
        from urllib.error import HTTPError
        for stage, status, body, safe in [
                ('models', 404, b'{"error":{"code":"model_not_found","message":"private"}}', 'model_not_found'),
                ('models', 403, b'{"error":{"code":"private"}}', 'unknown'),
                ('models', 502, b'private', 'unknown'),
                ('completion', 429, b'{"error":{"code":"insufficient_quota"}}', 'insufficient_quota')]:
            responses: list = [] if stage == 'models' else [self.visible()]
            responses.append(HTTPError('private', status, 'private', Message(), BytesIO(body)))
            with self.subTest(stage=stage,status=status), self.assertRaises(design.GateError) as err:
                self.generate(failure=responses)
            self.assertEqual(str(err.exception), f'OpenAI {stage}: HTTP {status} code={safe}')
            self.assertEqual(self.open.call_count, len(responses))

    def test_missing_model_identity_blocks_post(self):
        with self.assertRaises(design.GateError):
            self.generate(failure=[BytesIO(b'{"object":"model","id":"other"}')])
        self.open.assert_called_once()

    def test_single_bounded_direct_request_and_actual_usage(self):
        result = self.generate()
        first, second = self.open.call_args_list
        pre = first.args[0]
        self.assertEqual((pre.get_method(), pre.full_url), ('GET','https://api.openai.com/v1/models/gpt-6.2-sol'))
        self.assertEqual(pre.get_header('Authorization'), 'Bearer fixture')
        req = second.args[0]
        self.assertEqual(req.full_url, 'https://api.openai.com/v1/chat/completions')
        self.assertEqual(req.get_header('Authorization'), 'Bearer fixture')
        payload = json.loads(req.data)
        self.assertEqual(payload['model'], result['model'])
        self.assertEqual(payload['model'], 'gpt-6.2-sol')
        self.assertEqual(payload['max_completion_tokens'], 8192)
        self.assertNotIn('tools', payload)
        self.assertEqual(result['usage'], self.usage)
        self.assertEqual(result['generation'], self.reply['id'])
        self.assertEqual(result['doc'], 'Document')

    def test_no_retry_on_transport_failure(self):
        with self.assertRaises(TimeoutError):
            self.generate(failure=TimeoutError())
        self.open.assert_called_once()

    def test_no_ambient_key(self):
        with self.assertRaises(design.GateError):
            self.generate(env={'OPENAI_API_KEY':'ambient'})
        self.open.assert_not_called()

    def test_provider_mismatch_is_not_relabelled(self):
        self.reply['model'] = 'another-model'
        with self.assertRaises(design.GateError):
            self.generate()

    def test_unfinished_response_not_accepted(self):
        self.reply['choices'][0]['finish_reason'] = 'length'
        with self.assertRaises(design.GateError):
            self.generate()
