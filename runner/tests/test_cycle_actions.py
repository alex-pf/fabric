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
from test_delivery import CONFIG, reply_doc, spec, task
import test_design


# Печатает поток в формате `flutter test --reporter json`: по файлу на запуск unittest.
RUNNER = '''import json, pathlib, subprocess, sys
say = lambda **event: print(json.dumps(event))
failed = False
for i, path in enumerate(sorted(pathlib.Path('tests').rglob('*_test.py'))):
    say(type='suite', suite=dict(id=i, path=str(path.resolve())))
    done = subprocess.run([sys.executable, str(path)], capture_output=True, text=True, env={'PYTHONPATH': '.', 'PATH': '/usr/bin:/bin'})
    broken = 'SyntaxError' in done.stderr or 'ImportError' in done.stderr or 'ModuleNotFoundError' in done.stderr
    say(type='testStart', test=dict(id=i, suiteID=i, name=f'loading {path.resolve()}' if broken else path.stem))
    if done.returncode:
        failed = True
        say(type='error', testID=i, error=done.stderr[-500:])
    say(type='testDone', testID=i, result='error' if done.returncode else 'success', hidden=False, skipped=False)
say(type='done', success=not failed)
sys.exit(failed)
'''
TEST = """import unittest
from lib.a import x
class T(unittest.TestCase):
    def test_x(self): self.assertEqual(x(), 1)
unittest.main()"""
STUB = 'def x(): raise NotImplementedError'
FILE = 'tests/issue_7/x_test.py'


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
        (seed/'run_tests.py').write_text(RUNNER)
        (seed/'tests/test_a.py').rename(seed/'tests/old_test.py')
        engine = dict(CONFIG['engine'], files=['lib/**', 'tests/**'])
        (seed/'.fabric.yaml').write_text(yaml.safe_dump(dict(CONFIG, engine=engine, checks=['test -f lib/a.py'])))
        self.git(seed, 'add', '.')
        self.git(seed, '-c','user.name=test','-c','user.email=test@example.org','commit','-m','seed')
        self.git(seed, 'push', 'origin', 'main')
        self.sha = self.git(seed, 'rev-parse', 'HEAD')
        self.issue = dict(state='open', user=dict(login='owner'), node_id='I7', title='Task',
                          body='## Критерии приёмки\n- работает')
        self.comments, self.prs, self.calls = [], [], []
        self.say('pfbot13', '<!-- fabric:design:v3 ' + 'c'*64 + ' -->\n**Design**\n\n'+test_design.Validate().doc())
        self.run_id = 100
        self.plan = dict(stubs=[task('lib/a.py')], updates=[], tests=[spec('T1', FILE, 'lib/a.py')])
        self.column = 'Test Dev'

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
            {'id': 'item', 'content': {'id': 'I7', 'repository': {'name': 'g1'}}, 'fieldValueByName': {'name': self.column}}]}}}

    def rest(self, method, path, payload=None):
        if path.endswith('/alex-pf/g1'):
            return dict(visibility='public', default_branch='main')
        if path.endswith('/git/ref/heads/main'):
            return {'object': {'sha': self.sha}}
        if path.endswith('/issues/7'):
            if method == 'PATCH':
                self.issue.update(payload)
            return self.issue
        if path.endswith('/comments'):
            self.say('pfbot13', payload['body'])
            return self.comments[-1]
        if '/pulls?' in path:
            return self.prs
        if path.endswith('/pulls'):
            self.prs.append(dict(number=15, **payload))
            return self.prs[-1]
        if '/compare/' in path:
            return dict(status='ahead', files=[dict(filename=f) for f in self.changed])
        raise AssertionError(path)

    def cycle(self, responses, *, grant='test'):
        self.run_id += 1
        rid = str(self.run_id)
        if grant:
            self.say('pfbot13', f'<!-- fabric:dispatch {rid} 2026-03-01T12:00:00Z -->\n<!-- fabric:grant 1 {grant} -->')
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

    def red(self):
        return self.cycle([self.plan, dict(write={'lib/a.py':STUB}), dict(write={FILE:TEST})])

    def tests_ready(self):
        self.red()
        state = self.cycle([dict(covered=True, evidence={'AC1':'T1'})])
        self.column = 'In Progress'
        return state

    def test_red_tests_then_code_until_green(self):
        first = self.cycle([dict(question='Какой x?')])
        self.assertEqual(first['phase'], 'test-plan')
        self.assertTrue(self.comments[-1]['body'].startswith('<!-- fabric:needs-human -->'))
        self.say('stranger', 'spoof')
        with self.assertRaises(design.GateError):
            self.cycle([])
        self.say('editor', 'x=1')
        useless = self.cycle([self.plan, dict(write={'lib/a.py':'def x(): return 1'}), dict(write={FILE:TEST})])
        self.assertEqual(useless['phase'], 'test-repair')
        self.assertIn('ничего не проверяет', useless['problems'][0])
        self.assertIn('x=1', self.calls[1])
        self.assertNotIn('spoof', self.calls[1])
        red = self.cycle([dict(self.plan, tests=[], stubs=[task('lib/a.py')]), dict(write={'lib/a.py':STUB})])
        self.assertEqual(red['phase'], 'test-review')
        self.assertIn('NotImplementedError', red['failures']['T1'])
        ready = self.cycle([dict(covered=True, evidence={'AC1':'T1'})])
        self.assertEqual(ready['phase'], 'tests-ready')
        self.assertIn('- [ ] **T1** · AC1 · проверка T1 — `tests/issue_7/x_test.py`', self.issue['body'])
        self.assertEqual(self.prs, [])
        with self.assertRaises(design.GateError):
            self.cycle([dict(tasks=[task('lib/a.py')]), dict(write={'lib/a.py':'def x(): return 2'})], grant='code')
        self.column = 'In Progress'
        wrong = self.cycle([dict(tasks=[task('lib/a.py')]), dict(write={'lib/a.py':'def x(): return 2'})], grant='code')
        self.assertEqual(wrong['phase'], 'repair')
        self.assertIn('T1', wrong['problems'][0])
        green = self.cycle([dict(tasks=[task('lib/a.py')]), dict(write={'lib/a.py':'def x(): return 1'})], grant='code')
        self.assertEqual(green['phase'], 'review')
        done = self.cycle([dict(summary='готово', notes=['замечание'])], grant='code')
        self.assertEqual((done['phase'], done['head']), ('preview', green['head']))
        self.assertEqual(self.git(self.origin, 'rev-parse', 'feature/7-delivery'), green['head'])
        self.assertIn('- [x] **T1**', self.issue['body'])
        self.assertTrue(self.issue['body'].startswith('## Критерии приёмки\n- работает'))
        self.assertEqual(self.issue['body'].count('## Автотесты'), 1)
        body = self.prs[0]['body']
        self.assertIn('Closes #7', body.splitlines())
        self.assertIn('замечание', body)

    def test_crashed_test_command_is_not_green(self):
        self.tests_ready()
        crash = 'def x(): return 1'
        import agent_stage
        real = agent_stage.product_checks
        def crashed(product, cfg, **kwargs):
            ok, failed, log = real(product, cfg, **kwargs)
            return ok, [*failed, cfg.delivery['tests']], log
        with patch.object(agent_stage, 'product_checks', side_effect=crashed):
            state = self.cycle([dict(tasks=[task('lib/a.py')]), dict(write={'lib/a.py':crash})], grant='code')
        self.assertEqual(state['phase'], 'repair')
        self.assertIn('команда тестов завершилась с ошибкой', state['problems'][0])

    def test_new_fabric_version_in_main_does_not_break_the_task(self):
        self.tests_ready()
        old = self.sha
        seed = self.clone('bump')
        (seed/'NOTES.md').write_text('x')
        self.git(seed, 'add', '.')
        self.git(seed, '-c','user.name=t','-c','user.email=t@example.org','commit','-m','bump')
        self.git(seed, 'push', 'origin', 'main')
        self.sha = self.git(seed, 'rev-parse', 'HEAD')
        self.changed = ['lib/a.py']
        with self.assertRaisesRegex(design.GateError, 'код продукта'):
            self.cycle([], grant='code')
        self.changed = ['NOTES.md']
        state = self.cycle([dict(tasks=[task('lib/a.py')]), dict(write={'lib/a.py':'def x(): return 1'})], grant='code')
        self.assertEqual((state['phase'], state['main']), ('review', self.sha))
        self.assertNotEqual(old, self.sha)

    def test_manual_run_and_untrusted_author_cannot_spend(self):
        with self.assertRaises(design.GateError):
            self.cycle([], grant=None)
        self.issue['user']['login'] = 'stranger'
        with self.assertRaises(design.GateError):
            self.cycle([])
        self.assertFalse(self.calls)

    def test_pr_transport_failure_does_not_repeat_paid_review(self):
        self.tests_ready()
        self.cycle([dict(tasks=[task('lib/a.py')]), dict(write={'lib/a.py':'def x(): return 1'})], grant='code')
        with patch.object(delivery, 'publish_pr', side_effect=TimeoutError), self.assertRaises(TimeoutError):
            self.cycle([dict(summary='ok', notes=[])], grant='code')
        calls = len(self.calls)
        self.assertEqual(self.cycle([], grant='code')['phase'], 'preview')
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
