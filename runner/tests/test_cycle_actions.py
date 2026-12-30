"""Два и более запуска Actions. Временный Git origin, локальный процесс проверок, подменены только внешние API."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import delivery
import design
import remote_develop as dev
from test_delivery import CONFIG, reply_doc, task
import test_design


class Actions(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.origin = self.root/'origin'
        self.git(self.root, 'init', '--bare', '-b', 'main', str(self.origin))
        seed = self.clone('seed')
        for path in CONFIG['engine']['files']:
            (seed/path).parent.mkdir(exist_ok=True)
            (seed/path).write_text('pass\n')
        check = "python3 -m unittest discover -s tests"
        (seed/'.fabric.yaml').write_text(yaml.safe_dump(dict(CONFIG, checks=[check])))
        self.git(seed, 'add', '.')
        self.git(seed, '-c','user.name=test','-c','user.email=test@example.org','commit','-m','seed')
        self.git(seed, 'push', 'origin', 'main')
        self.sha = self.git(seed, 'rev-parse', 'HEAD')
        self.issue = dict(state='open', user=dict(login='owner'), node_id='I7', title='Task',
                          body='## Критерии приёмки\n- работает')
        self.comments, self.prs, self.calls = [], [], []
        self.say('pfbot13', '<!-- fabric:design:v3 ' + 'c'*64 + ' -->\n**Design**\n\n'+test_design.Validate().doc())
        self.run_id = 100
        self.plan = dict(tasks=[task('code', 'A', 'lib/a.py'), task('code', 'B', 'lib/b.py'),
                                task('test', 'T', 'tests/test_a.py', context=['lib/a.py'])])

    @staticmethod
    def git(cwd, *args):
        return subprocess.run(['git', *args], cwd=cwd, check=True, text=True, capture_output=True).stdout.strip()

    def clone(self, name):
        self.git(self.root, 'clone', str(self.origin), name)
        return self.root / name

    def say(self, author, body):
        self.comments.append(dict(id=len(self.comments)+1, user=dict(login=author), body=body, html_url='https://example.test/7'))

    def paged(self, path):
        return list(self.comments)

    def graphql(self, query, variables):
        return {'node': {'items': {'totalCount': 1, 'pageInfo': {'hasNextPage': False, 'endCursor': None}, 'nodes': [
            {'id': 'item', 'content': {'id': 'I7', 'repository': {'name': 'g1'}}, 'fieldValueByName': {'name': 'In Progress'}}]}}}

    def rest(self, method, path, payload=None):
        if path.endswith('/alex-pf/g1'):
            return dict(visibility='public', default_branch='main')
        if path.endswith('/git/ref/heads/main'):
            return {'object': {'sha': self.sha}}
        if path.endswith('/issues/7'):
            return self.issue
        if path.endswith('/comments'):
            self.say('pfbot13', payload['body'])
            return self.comments[-1]
        if '/pulls?' in path:
            return self.prs
        if path.endswith('/pulls'):
            self.prs.append(dict(number=15, **payload))
            return self.prs[-1]
        raise AssertionError(path)

    def cycle(self, responses, *, grant=True):
        self.run_id += 1
        rid = str(self.run_id)
        if grant:
            self.say('pfbot13', f'<!-- fabric:dispatch {rid} 2026-03-01T12:00:00Z -->\n<!-- fabric:grant 1 -->')
        replies = iter(responses)
        def run(model, instructions, source):
            self.calls.append(source)
            return dict(generation=f'call_{len(self.calls):032x}', model=model, doc=reply_doc(next(replies)))
        tmp = self.root/rid
        tmp.mkdir()
        env = dict(GITHUB_REPOSITORY='alex-pf/g1', GITHUB_SHA=self.sha, GITHUB_REF='refs/heads/main',
                   GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_RUN_ATTEMPT='1', RUNNER_TEMP=str(tmp),
                   GITHUB_RUN_ID=rid, GH_TOKEN='fixture', ISSUE='7', GITHUB_OUTPUT=str(tmp/'outputs'))
        with patch.dict(os.environ, env, clear=True), patch.object(dev, 'GitHub', return_value=self), \
                patch.object(dev.models, 'run', side_effect=run), \
                patch.object(design, 'collect', return_value=('c'*64, {'критерии':{'AC1':'работает'}}, [])):
            proposal = self.clone('proposal'+rid)
            for mode in ('prepare', 'infer', 'bundle'):
                self.assertEqual(dev.command(mode, proposal), 0)
            outputs = dict(row.split('=',1) for row in (tmp/'outputs').read_text().splitlines())
            os.environ['HEAD_SHA'] = outputs['head']
            os.environ['CHECK_RESULT'] = 'skipped'
            if outputs['check'] == 'true':
                check = self.clone('check'+rid)
                dev.command('checkout', check)
                code = dev.command('check', check)
                os.environ['CHECK_RESULT'] = 'success' if code == 0 else 'failure'
                outputs = dict(row.split('=',1) for row in (tmp/'outputs').read_text().splitlines())
                os.environ['CHECK_REPORT'] = outputs['report']
            os.environ['FABRIC_BOT_TOKEN'] = 'fixture'
            self.assertEqual(dev.command('publish', self.clone('publish'+rid)), 0)
            return delivery.checkpoint(self.comments[-1]['body'])

    def test_real_red_green_then_lead_and_preview(self):
        first = self.cycle([dict(question='Какой B?')])
        self.assertEqual(first['phase'], 'plan')
        self.assertTrue(self.comments[-1]['body'].startswith('<!-- fabric:needs-human -->'))
        self.say('stranger', 'spoof')
        with self.assertRaises(design.GateError):
            self.cycle([])
        self.say('editor', 'B=2')
        test = 'import unittest\nfrom lib.a import x\nclass Test(unittest.TestCase):\n def test_x(self): self.assertEqual(x,1)'
        red = self.cycle([self.plan, dict(write={'lib/a.py':'x=0'}), dict(write={'lib/b.py':'b=2'}),
                          dict(write={'tests/test_a.py':test})])
        self.assertEqual(red['phase'], 'repair')
        self.assertIn('B=2', self.calls[1])
        self.assertNotIn('spoof', self.calls[1])
        green = self.cycle([dict(tasks=[task('code', 'x', 'lib/a.py')]), dict(write={'lib/a.py':'x=1'})])
        self.assertEqual(green['phase'], 'coverage')
        self.assertEqual(self.prs, [])
        self.assertIn('AssertionError', self.calls[-2])
        ready = self.cycle([dict(covered=True, evidence={'AC1':'test_x'}), dict(accept=True, reason='верно')])
        self.assertEqual(ready['phase'], 'preview')
        self.assertEqual(ready['head'], green['head'])
        self.assertEqual(self.git(self.origin,'rev-parse','feature/7-delivery'), green['head'])
        self.assertEqual(self.git(self.origin,'rev-parse',green['head']+'^'), red['head'])
        self.assertEqual(len(self.prs), 1)
        self.assertIn('test_x', self.prs[0]['body'])
        self.assertIn('Closes #7', self.prs[0]['body'].splitlines())

    def test_manual_run_and_untrusted_author_cannot_spend(self):
        with self.assertRaises(design.GateError):
            self.cycle([], grant=False)
        self.issue['user']['login'] = 'stranger'
        with self.assertRaises(design.GateError):
            self.cycle([])
        self.assertFalse(self.calls)

    def test_pr_transport_failure_does_not_repeat_paid_review(self):
        test = 'import unittest\nfrom lib.a import x\nclass Test(unittest.TestCase):\n def test_x(self): self.assertEqual(x,1)\n'
        state = self.cycle([self.plan, dict(write={'lib/a.py':'x=1'}), dict(write={'lib/b.py':'b=2'}),
                            dict(write={'tests/test_a.py':test})])
        self.assertEqual(state['phase'], 'coverage')
        with patch.object(delivery, 'publish_pr', side_effect=TimeoutError), self.assertRaises(TimeoutError):
            self.cycle([dict(covered=True, evidence={'AC1':'test_x'}), dict(accept=True, reason='ok')])
        calls = len(self.calls)
        self.assertEqual(self.cycle([])['phase'], 'preview')
        self.assertEqual(len(self.calls), calls)
        self.assertEqual(len(self.prs), 1)

    def test_history_blocks_replayed_role_response_from_previous_run(self):
        self.cycle([dict(question='Что сделать?')])
        self.say('owner', 'реализуй')
        self.calls.clear()
        with self.assertRaisesRegex(design.GateError, 'повторно'):
            self.cycle([self.plan])


class Isolation(unittest.TestCase):
    def test_foreign_coverage_files_and_invalid_counts_cannot_cross_job_boundary(self):
        import base64
        data = dict(head='f'*40, log='ok', lcov={'other.py':dict(lines=1, hit=1)})
        for lcov in [data['lcov'], {'lib/a.py':dict(lines=1, hit=2)}, {'lib/a.py':dict(lines=True, hit=1)}]:
            with self.subTest(lcov=lcov), self.assertRaises(design.GateError):
                raw = base64.b64encode(json.dumps(dict(data, lcov=lcov)).encode())
                dev.read_report(raw, data['head'], CONFIG['engine']['files'])

    def test_setup_and_tests_cannot_read_ambient_variables_or_write_actions_outputs(self):
        import agent_stage
        import fabric_config
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = dict(CONFIG, setup=['env > setup.env', 'echo "$FABRIC_TOOLS/bin" >> "$GITHUB_PATH"'],
                        checks=['env > checks.env', 'test -f setup.env'])
            with patch.dict(os.environ, {'HERMES_API_TOKEN':'fake', 'GITHUB_TOKEN':'fake',
                                         'SOMETHING_PRIVATE':'fake', 'GITHUB_OUTPUT':str(root/'outputs'),
                                         'CODEX_AUTH_JSON':'fake', 'LLM_BASE_URL':'fake', 'MM_URL':'fake'}):
                ok, _, _ = agent_stage.product_checks(root, fabric_config.parse(data))
            self.assertTrue(ok)
            for path in ('setup.env','checks.env'):
                names = {line.partition('=')[0] for line in (root/path).read_text().splitlines()}
                self.assertFalse(names & {'SOMETHING_PRIVATE','GITHUB_TOKEN','HERMES_API_TOKEN','CODEX_AUTH_JSON',
                                          'GITHUB_OUTPUT','LLM_BASE_URL','MM_URL'})
            self.assertIn('fabric-tools/bin', (root/'checks.env').read_text())

    def test_workflow_routes_original_artifacts_and_results(self):
        jobs = yaml.safe_load((Path(__file__).resolve().parents[2]/'.github/workflows/agent.yml').read_text())['jobs']
        for job in ['remote-check', 'cli-check']:
            self.assertNotIn('environment', jobs[job])
            self.assertNotIn('secrets.', str(jobs[job]))
            self.assertIn('artifact-ids', str(jobs[job]))
        self.assertIn('remote-check.outputs.report', str(jobs['remote-publish']))
        self.assertIn('remote-check.result', str(jobs['remote-publish']))
        self.assertNotIn('setup-script', str(jobs['agent']))
        self.assertNotIn('LLM_API_KEY', str(jobs['publish']))
        self.assertIn('cli-check', jobs['publish']['needs'])

    def test_coverage_from_product_lcov_is_scoped_and_missing_is_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertIsNone(dev.lcov(root, CONFIG['engine']['files']))
            report = root/'coverage/lcov.info'
            report.parent.mkdir()
            report.write_text('SF:lib/a.py\nDA:10,1\nDA:11,0\nend_of_record\nSF:other.py\nDA:9,1\nend_of_record\n')
            self.assertEqual(dev.lcov(root, CONFIG['engine']['files']), {'lib/a.py':{'hit':1, 'lines':2}})
            report.write_text('SF:lib/a.py\nDA:10,-1\n')
            self.assertIsNone(dev.lcov(root, CONFIG['engine']['files']))
