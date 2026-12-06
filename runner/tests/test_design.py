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


KIMI = {'api': 'anthropic-messages', 'model': 'kimi-k2-thinking', 'base_url': 'https://api.kimi.com/coding',
        'max_completion_tokens': 16384}


class Adapters(unittest.TestCase):
    """#56: Design через адаптеры API — тот же один запрос без инструментов и та же квитанция."""

    def run_infer(self, profile, replies, env=None):
        identity = {'attempt': 1, 'profile': profile}
        with patch.dict('os.environ', env if env is not None else {'LLM_API_KEY': 'fixture'}, clear=True), \
                patch.object(design.request, 'build_opener') as build:
            self.open = build.return_value.open
            self.open.side_effect = replies
            return design.infer((identity, {'issue': 'task'}))

    @staticmethod
    def message(**over):
        reply = dict(type='message', id='msg_abc123', model='kimi-k2-thinking', stop_reason='end_turn',
                     content=[dict(type='thinking', thinking='...'), dict(type='text', text='Document')],
                     usage=dict(input_tokens=10, cache_read_input_tokens=5, output_tokens=7))
        reply.update(over)
        return BytesIO(json.dumps(reply).encode())

    def test_anthropic_messages_single_request_and_receipt(self):
        result = self.run_infer(KIMI, [self.message()])
        req, = [c.args[0] for c in self.open.call_args_list]
        self.assertEqual(req.full_url, 'https://api.kimi.com/coding/v1/messages')
        self.assertEqual(req.get_header('X-api-key'), 'fixture')
        payload = json.loads(req.data)
        self.assertEqual((payload['model'], payload['max_tokens']), ('kimi-k2-thinking', 16384))
        self.assertNotIn('tools', payload)
        self.assertEqual(result['usage'], dict(prompt_tokens=15, completion_tokens=7, total_tokens=22))
        self.assertEqual((result['provider'], result['generation'], result['doc']),
                         ('anthropic-messages', 'msg_abc123', 'Document'))

    def test_anthropic_denial_is_safe_and_final(self):
        from email.message import Message
        from urllib.error import HTTPError
        body = b'{"type":"error","error":{"type":"rate_limit_error","message":"private details"}}'
        with self.assertRaises(design.GateError) as err:
            self.run_infer(KIMI, [HTTPError('private', 429, 'private', Message(), BytesIO(body))])
        self.assertEqual(str(err.exception), 'Messages API completion: HTTP 429 code=rate_limit_error')
        self.open.assert_called_once()

    def test_anthropic_unfinished_or_relabelled_rejected(self):
        for over in (dict(stop_reason='max_tokens'), dict(model='other'), dict(id='chatcmpl-x')):
            with self.subTest(over=over), self.assertRaises(design.GateError):
                self.run_infer(KIMI, [self.message(**over)])

    def test_key_isolation(self):
        with self.assertRaises(design.GateError):
            self.run_infer(KIMI, [], env={'OPENAI_KEY_FOR_DEVELOPER': 'openai-only'})
        self.open.assert_not_called()

    def test_openai_compatible(self):
        profile = dict(api='openai-compatible', model='m-1', base_url='https://router.example/api/v1',
                       max_completion_tokens=4096)
        reply = dict(id='gen-1', model='m-1', usage=dict(prompt_tokens=3, completion_tokens=2, total_tokens=5),
                     choices=[dict(finish_reason='stop', message=dict(content='Doc'))])
        result = self.run_infer(profile, [BytesIO(json.dumps(reply).encode())])
        req, = [c.args[0] for c in self.open.call_args_list]
        self.assertEqual(req.full_url, 'https://router.example/api/v1/chat/completions')
        self.assertEqual(result['doc'], 'Doc')


class Profile(unittest.TestCase):
    def api(self, text=None):
        import base64
        from urllib.error import HTTPError
        from email.message import Message

        def get(method, path, payload=None):
            self.assertIn('/contents/.fabric.yaml?ref=', path)
            if text is None:
                raise HTTPError(path, 404, 'nf', Message(), BytesIO(b''))
            return {'type': 'file', 'encoding': 'base64', 'content': base64.b64encode(text.encode()).decode()}
        return get

    BASE = ('version: 1\nboard: PVT_kwHOAFFxns4BtBKi\nengine: {name: fake, model: m}\nstages: [design, develop]\n'
            'checks: ["true"]\nhumans: [alex-pf]\n')

    def test_default_without_file_or_section(self):
        import design as d
        self.assertEqual(d.design_profile(self.api(None), 'a' * 40), d.default_profile())
        self.assertEqual(d.design_profile(self.api(self.BASE), 'a' * 40), d.default_profile())
        self.assertEqual(d.default_profile()['api'], 'openai')

    def test_section_selects_adapter(self):
        import design as d
        text = self.BASE + 'design: {api: anthropic-messages, base_url: "https://api.kimi.com/coding", ' \
                           'model: kimi-k2-thinking, max_completion_tokens: 16384}\n'
        self.assertEqual(d.design_profile(self.api(text), 'a' * 40), KIMI)

    def test_invalid_section_closes_gate(self):
        import design as d
        with self.assertRaises(d.GateError):
            d.design_profile(self.api(self.BASE + 'design: {api: bogus, model: x}\n'), 'a' * 40)

    def test_receipt_checks_profile(self):
        import design as d
        data = dict(provider='anthropic-messages', model='kimi-k2-thinking', generation='msg_1', doc='x',
                    usage=dict(prompt_tokens=1, completion_tokens=1, total_tokens=2))
        self.assertEqual(d.receipt(data, {}, KIMI)[0], 'kimi-k2-thinking')
        with self.assertRaises(d.GateError):
            d.receipt(data, {})  # профиль по умолчанию — OpenAI: чужая квитанция не принимается


class Validate(unittest.TestCase):
    """Формат чек-листа: делим по обязательным заголовкам, вложенные `##` — содержимое раздела."""

    def doc(self, extra=''):
        import design as d
        body = {h: 'текст' for h in d.HEADINGS}
        body['Критерии приёмки'] = 'AC1: критерий → решение → проверка'
        body['Технические решения'] = 'решение' + extra
        return '\n'.join(f'## {h}\n\n{t}\n' for h, t in body.items()) + '\n' + d.READY

    def test_nested_level_two_heading_is_content(self):
        import design as d
        d.validate(self.doc('\n\n## Разработка через фабрику\n\nчерновик раздела README'), {'AC1': 'x'})

    def test_arrows_inside_row_text(self):
        import design as d
        doc = self.doc().replace('AC1: критерий → решение → проверка',
                                 'AC1: критерий → шаг 1 → шаг 2 → проверка')
        d.validate(doc, {'AC1': 'x'})
        for bad in ('AC1: критерий → решение', 'AC1: критерий →  → проверка'):
            with self.subTest(bad=bad), self.assertRaisesRegex(d.GateError, 'критерии'):
                d.validate(self.doc().replace('AC1: критерий → решение → проверка', bad), {'AC1': 'x'})

    def test_missing_or_reordered_rejected(self):
        import design as d
        good = self.doc()
        for bad in (good.replace('## План тестов', '## План'),
                    good.replace('## Цель и границы', '## Технические решения', 1)):
            with self.subTest(bad=bad[:30]), self.assertRaisesRegex(d.GateError, 'формат'):
                d.validate(bad, {'AC1': 'x'})
