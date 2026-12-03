"""Контракт двух этапов. Ни один тест не выполняет запросы во внешнюю сеть."""
from pathlib import Path
import json
import sys
import tempfile
import unittest
from unittest.mock import patch

RUNNER = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RUNNER))
import watchdog as w
import design
from urllib.error import HTTPError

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


class FreeChain(unittest.TestCase):
    primary = 'nvidia/nemotron-3-ultra-550b-a55b:free'
    backup = 'google/gemma-4-31b-it:free'

    def setUp(self):
        self.key_info = {'is_free_tier':True, 'is_management_key':False, 'usage':0, 'byok_usage':0}
        self.catalog = {'data': [{'id': m, 'pricing': {'prompt':'0', 'completion':'0'}} for m in (self.primary, self.backup)]}
        self.requests = []
        self.reply = {'model': self.backup, 'id': 'gen-test', 'usage': {'cost': 0, 'is_byok': False},
                      'choices': [{'finish_reason': 'stop', 'message': {'content': 'Document'}}]}

    def transport(self, path, payload=None):
        if path == '/key':
            return {'data':self.key_info}
        if path == '/models':
            return self.catalog
        self.requests.append(payload)
        if payload['model'] == self.primary:
            raise HTTPError('https://openrouter.ai', 429, 'quota', {}, None)
        return self.reply

    def invoke(self):
        with patch.object(design, 'router', self.transport, create=True):
            return design.generate('skill', {'issue':'task'})

    def test_quota_falls_back_to_free_model_only(self):
        self.assertEqual(self.invoke(), (self.backup, 'gen-test', 'Document'))
        self.assertEqual([r['model'] for r in self.requests], [self.primary,self.backup])
        for r in self.requests:
            self.assertEqual(r['provider']['max_price']['prompt'], 0)
            self.assertNotIn('tools', r)

    def test_key_with_unverified_billing_is_rejected_before_generation(self):
        self.key_info.pop('is_free_tier')
        with self.assertRaises(design.GateError):
            self.invoke()
        self.assertEqual(self.requests, [])

    def test_unknown_or_nonzero_tariff_sends_no_completions(self):
        for row in self.catalog['data']:
            row['pricing'].pop('completion')
        self.catalog['data'][1]['pricing'].update(completion='0', request='0.1')
        with self.assertRaises(design.GateError):
            self.invoke()
        self.assertEqual(self.requests, [])

    def test_unknown_or_nonzero_receipt_blocks_implementation(self):
        for usage in ({}, {'cost':None}, {'cost':False}, {'cost':0.1}, {'cost':0,'is_byok':True}):
            with self.subTest(usage=usage), self.assertRaises(design.GateError):
                self.reply['usage'] = usage
                self.invoke()

    def test_paid_fallback_or_endpoint_override_invalidates_entire_chain(self):
        for route in ({'provider':'openrouter','model':'someone/paid'},
                      {'provider':'openrouter','model':self.backup,'base_url':'https://example.invalid'}):
            with self.subTest(route=route), tempfile.TemporaryDirectory() as tmp:
                cfg = json.loads(design.CONFIG.read_text())
                cfg['fallback_providers'] = [route]
                path = Path(tmp)/'config.yaml'
                path.write_text(json.dumps(cfg))
                with patch.object(design, 'CONFIG', path), self.assertRaises(design.GateError):
                    self.invoke()
                self.assertEqual(self.requests, [])

    def test_dedicated_key_missing_never_uses_ambient_openrouter_key(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict('os.environ', {'OPENROUTER_API_KEY':'ambient'}), \
                patch.object(design, 'DESIGN_KEY', Path(tmp)/'missing'), \
                patch.object(design.request, 'build_opener') as network, self.assertRaises(design.GateError):
            design.router('/chat/completions', {'model':self.primary})
        network.assert_not_called()
