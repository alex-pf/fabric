from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import metrics


class Dashboard(unittest.TestCase):
    def event(self, **kw):
        fields = dict(role='implementer', model='dev', seconds=1800, cpu_s=2, rss_kib=512,
                      usage=dict(prompt_tokens=30, completion_tokens=10, total_tokens=40),
                      prices={'dev': {'input': 10, 'output': 20}})
        return metrics.event('run1', **{**fields, **kw})

    def test_usage_and_partial_totals(self):
        row = self.event()
        self.assertAlmostEqual(row['usd'], 0.0005)
        self.assertEqual(set(metrics.totals([row])), set(metrics.FIELDS))
        unknown = self.event(usage=None, prices={})
        for key in ('input', 'output', 'usd'):
            self.assertIsNone(metrics.totals([row, unknown])[key])
        self.assertIsNone(self.event(prices={})['usd'])
        self.assertIsNone(self.event(usage={'prompt_tokens':True, 'completion_tokens':1})['input'])
        self.assertEqual(self.event(usage={'prompt_tokens':0,'completion_tokens':0,'total_tokens':0})['usd'], 0)
        self.assertEqual(metrics.totals([self.event(seconds=0)])['seconds'], 0)

    def test_bot_ledger_is_deduplicated_and_grouped_by_task_role_and_period(self):
        row = self.event()
        body = metrics.marker([row])
        comments = [dict(user=dict(login='pfbot13'), body=body)] * 2
        comments += [dict(user=dict(login='attacker'), body=metrics.marker([dict(row, id='other')]))]
        rows = metrics.read(comments, 'pfbot13', 42)
        self.assertEqual(len(rows), 1)
        other = dict(row, role='tester', issue=1, id='run2', at='2025-03-01T10:00:00+00:00', usd=None)
        summary = metrics.dashboard(rows + [other])
        for needle in ['#42', 'implementer', 'tester', '2025-03-01', 'USD', 'н/д', 'RSS']:
            self.assertIn(needle, summary)
        self.assertNotIn('tester', metrics.dashboard(rows+[other], since='2025-03-02'))
        self.assertNotIn('30 | 10 | 0.000000', summary)

    def test_real_clock_and_process_measurement(self):
        with metrics.measure() as sample:
            sum(range(10000))
        self.assertGreater(sample['seconds'], 0)
        self.assertGreater(sample['rss_kib'], 0)
        self.assertGreaterEqual(sample['cpu_s'], 0)

    def test_non_billable_checks_do_not_erase_known_model_cost(self):
        rows = [self.event(), metrics.event('checks', 'checks', seconds=1800)]
        self.assertAlmostEqual(metrics.totals(rows)['usd'], .0005)
        self.assertIsNone(metrics.totals(rows[1:])['usd'])

    def test_hosted_design_includes_measured_sample(self):
        import hosted_design
        from unittest.mock import patch
        reply = dict(provider='openai', model='gpt-6.2-sol', generation='chatcmpl-demo', doc='x',
                     usage=dict(prompt_tokens=5, completion_tokens=1, total_tokens=6))
        with patch.object(hosted_design, 'generate', return_value=reply):
            result = hosted_design.infer(({'attempt':1}, {}))
        self.assertGreater(result['sample']['seconds'], 0)
        self.assertGreater(result['sample']['rss_kib'], 0)
        self.assertTrue(result['sample']['at'].endswith('+00:00'))

    def test_malformed_or_conflicting_ledger_does_not_silently_disappear(self):
        row = self.event()
        for other in [dict(row, usd=10), dict(row, at='not-a-date'), dict(row, role='other')]:
            comments = [dict(user=dict(login='pfbot13'), body=metrics.marker([row, other]))]
            with self.subTest(other=other), self.assertRaises(ValueError):
                metrics.read(comments, 'pfbot13', 42)
