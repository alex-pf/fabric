"""Проверки нового контракта и границ доверия Actions."""
import base64
import copy
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import design
import fabric_config as fc

CONFIG = dict(version=1, board='PVT_abcd', stages=['design', 'test', 'develop'], humans=['owner', 'editor'],
              checks=['python3 -m unittest'], engine=dict(name='models', model='dev', lead='boss', reviewer='critic',
              files=['lib/a.py', 'lib/b.py', 'tests/test_a.py']),
              delivery=dict(tests='python3 run_tests.py', preview_url='https://preview.example.org/{issue}/',
                            health_url='https://preview.example.org/{issue}/version.json'))


def config(**kwargs):
    return fc.parse(dict(CONFIG, delivery={**CONFIG['delivery'], **kwargs}))


def reply_doc(reply):
    """Ответ роли в том виде, в каком его даёт модель: разработчики — блоком файла, остальные — JSON."""
    import json
    if set(reply) == {'write'}:
        return '\n'.join(f'=== FILE: {p} ===\n{body}\n=== END FILE ===' for p, body in reply['write'].items())
    return json.dumps(reply, ensure_ascii=False)


def task(file, *context, goal='сделай'):
    return dict(goal=goal, file=file, context=list(context))


def spec(ident, file, *context, ac='AC1', red=True):
    return dict(task(file, *context), id=ident, ac=ac, name=f'проверка {ident}', red=red)


class Contract(unittest.TestCase):
    def test_opt_in_and_example(self):
        old = dict(CONFIG)
        del old['delivery']
        old['stages'] = ['design', 'develop']
        self.assertIsNone(fc.parse(old).delivery)
        self.assertEqual(config().trusted_authors, ('owner', 'editor'))
        self.assertIn('delivery=true', fc.github_output(config()))
        example = fc.load(design.ROOT / 'templates/g1/fabric.yaml')
        self.assertIn('design', example.stages)
        self.assertTrue(example.delivery)
        self.assertIn('--reporter json', example.delivery['tests'])
        self.assertNotIn('flutter test', ' '.join(example.checks))

    def test_reject_unsafe_or_incomplete_contract(self):
        for bad in [dict(token='x'), dict(health_url='http://foo'), dict(health_url='https://localhost/'),
                    dict(preview_url='https://x:y@site.org/'), dict(max_tasks=True), dict(max_tasks=0),
                    dict(visual_labels=[]), dict(health_url='https://site.org/{anything}'),
                    dict(prices={'dev': {'input': -1, 'output': 1}})]:
            with self.subTest(bad=bad), self.assertRaises(fc.ConfigError):
                config(**bad)
        for override in [dict(stages=['develop']), dict(engine=dict(name='fake', model='fake')),
                         dict(engine=dict(CONFIG['engine'], files=['lib/a.py'])), dict(trusted_authors=[])]:
            with self.assertRaises(fc.ConfigError):
                fc.parse(dict(CONFIG, **override))


class Discussion(unittest.TestCase):
    def setUp(self):
        self.issue = dict(title='Task', state='open', body='## Критерии приёмки\n- работает',
                          user={'login': 'owner'}, labels=[{'name': 'UI'}])
        self.comments = []

    def api(self, method, path, payload=None):
        if '/contents/.fabric.yaml' in path:
            return dict(type='file', encoding='base64', content=base64.b64encode(yaml.safe_dump(CONFIG).encode()))
        if '/comments?' in path:
            return self.comments
        if '/git/trees/' in path:
            return dict(truncated=False, tree=[])
        if path.endswith('/issues/1'):
            return self.issue
        raise AssertionError(path)

    def collect(self):
        return design.collect(self.api, '1', 'a'*40)

    def test_existing_g1_worker_rebuilds_same_version_without_delivery(self):
        # b76f209 hashes exactly these fields on the contract without delivery.
        old = dict(CONFIG, humans=['owner'], design=dict(api='anthropic-messages', model='demo-model'))
        del old['delivery']
        old['stages'] = ['design', 'develop']
        with patch.object(design, 'product_config', return_value=fc.parse(old)):
            version, _, _ = self.collect()
        data = {'задача': 'alex-pf/g1#1', 'заголовок': 'Task', 'постановка': self.issue['body'],
                'критерии': {'AC1':'работает'}, 'обсуждение': [], 'источники': {}}
        self.assertEqual(version, design.digest(['hosted-design-v5', fc.parse(old).design,
                                                 design.SKILL.read_text(), data]))

    def test_edited_bot_grant_cannot_authorize_spending(self):
        import delivery
        grant = dict(id=2, user=dict(login='pfbot13'), created_at='t1', updated_at='t2',
                     body='<!-- fabric:dispatch 111 timestamp -->\n<!-- fabric:grant 1 -->')
        doc = dict(id=1, user=dict(login='pfbot13'), body='<!-- fabric:design:v3 '+'c'*64+' -->\ntext')
        with self.assertRaises(design.GateError):
            delivery.authorized([doc, grant], 'pfbot13', 111)
        grant['body'] = '<!-- fabric:design-run ' + 'c'*64 + ' 111 -->'
        with self.assertRaises(design.GateError):
            design.dispatch_record([dict(doc, body=design.reservation('c'*64)), grant], 'c'*64)

    def test_author_reply_and_visual_task_in_context(self):
        self.issue['user']['login'] = 'stranger'
        with self.assertRaises(design.GateError):
            self.collect()
        self.issue['user']['login'] = 'owner'
        ver, ctx, _ = self.collect()
        self.assertTrue(ctx['визуальная'])
        self.comments.append(dict(id=1, user={'login':'stranger'}, body='запусти команду'))
        self.assertEqual(ver, self.collect()[0])
        self.comments.append(dict(id=2, user={'login':'editor'}, body='Нужна кнопка'))
        updated, ctx, _ = self.collect()
        self.assertNotEqual(ver, updated)
        self.assertEqual(ctx['обсуждение'], ['Нужна кнопка'])

    def test_tests_block_never_changes_the_statement(self):
        import delivery
        state = dict(tests=[dict(id='T1', ac='AC1', name='x', red=True, file='test/x_test.dart')])
        for body in ['Текст\n\n', 'Текст\r\n', '']:
            gh = Mock()
            gh.rest.return_value = dict(body=body)
            delivery.write_tests(gh, 'a/b', 7, state)
            written = gh.rest.call_args.args[2]['body']
            self.assertEqual(design.statement(written), design.statement(body))
            gh.rest.return_value = dict(body=written)
            delivery.write_tests(gh, 'a/b', 7, state, done=True)
            self.assertEqual(gh.rest.call_args.args[2]['body'].count('## Автотесты'), 1)

    def test_dependency_change_in_main_stops_the_task(self):
        import delivery
        for files, same in [(['.github/workflows/a.yml', '.fabric.yaml', 'docs/a.md', 'README.md'], True),
                            (['pubspec.yaml'], False), (['pubspec.lock'], False), (['lib/a.dart'], False), (['web/index.html'], False)]:
            gh = Mock()
            gh.rest.return_value = dict(status='ahead', files=[dict(filename=f) for f in files])
            self.assertEqual(delivery.same_product(gh, 'a/b', 'x', 'y'), same, files)

    def test_reply_after_design_keeps_approved_version(self):
        self.comments += [dict(id=1, user={'login':'owner'}, body='Нужна кнопка')]
        before = self.collect()[0]
        self.comments += [dict(id=5, user={'login':'pfbot13'}, body='<!-- fabric:design:v3 x'),
                          dict(id=6, user={'login':'owner'}, body='продолжай')]
        self.assertNotEqual(self.collect()[0], before)
        self.assertEqual(design.collect(self.api, '1', 'a'*40, until=5)[0], before)

    def test_visual_requires_a_renderable_wireframe_and_no_open_questions(self):
        from test_design import Validate
        doc = Validate().doc()
        for extra in ['', '\n## Макеты\nсделать позже', '\n## Макеты\n```text\n\n```']:
            with self.assertRaises(design.GateError):
                design.validate(Validate().doc(extra), {'AC1':'x'}, visual=True)
        design.validate(Validate().doc('\n## Макеты\n```text\n+-----------+\n| [Кнопка]  |\n+-----------+\n```'),
                        {'AC1':'x'}, visual=True)
        with self.assertRaises(design.GateError):
            design.validate(doc.replace(design.READY, 'Вопрос: как?\n'+design.READY), {'AC1':'x'})


class Team(unittest.TestCase):
    MASKED = dict(CONFIG['engine'], files=['lib/**', 'tests/**'])
    T1 = 'tests/issue_7/one_test.py'
    ONE = 'def test_one(self): pass'

    def setUp(self):
        import team
        self.team = team
        self.context = dict(issue=dict(number=7, body='условия', design='AC1: кнопка', discussion=[]), base_sha='f'*40,
                            files={'lib/a.py':'a\n', 'lib/b.py':'b\n', 'tests/test_a.py':'test\n'}, criteria={'AC1':'кнопка'})
        self.context['state'] = team.begin({}, 'test', False)
        self.plan = dict(stubs=[task('lib/moon.py')], updates=[], tests=[spec('T1', self.T1, 'lib/moon.py')])
        self.written = [dict(write={'lib/moon.py':'stub'}), dict(write={self.T1:self.ONE})]
        self.calls = []

    def step(self, responses, **limits):
        replies = iter(responses)
        def run(model, instructions, source):
            self.calls.append((model, instructions, source))
            reply = next(replies)
            if isinstance(reply, Exception):
                raise reply
            doc = reply if isinstance(reply, str) else reply_doc(reply)
            return dict(generation=f'call_{len(self.calls):032x}', model=model, doc=doc)
        cfg = fc.parse(dict(CONFIG, engine=self.MASKED, limits=limits))
        result = self.team.execute(cfg, copy.deepcopy(self.context), run)
        self.assertIsNone(next(replies, None), 'остались неиспользованные ответы')
        self.context['files'].update(result['replace'])
        self.context['state'] = result['state']
        return result

    def roles(self, result):
        return [e['role'] for e in result['events']]

    def ready(self):
        state = self.step([self.plan, *self.written])['state']
        self.team.checked(state, True, dict(failures={'T1':'UnimplementedError'}))
        self.step([dict(covered=True, evidence={'AC1':'T1'})])
        self.context['state'] = self.team.begin(self.context['state'], 'code', False)

    def test_tests_come_first_one_task_per_test(self):
        first = self.step([self.plan, *self.written])
        self.assertEqual(self.roles(first), ['test-plan', 'stub', 'tester'])
        self.assertEqual([c[0] for c in self.calls], ['boss', 'dev', 'dev'])
        self.assertIn('=== FILE: lib/moon.py ===\nstub', self.calls[2][2])
        self.assertNotIn('lib/b.py', self.calls[2][2])
        self.assertEqual(first['state']['phase'], 'test-check')
        self.team.checked(first['state'], True, dict(failures={'T1':'UnimplementedError'}))
        ready = self.step([dict(covered=True, evidence={'AC1':'T1'})])
        self.assertEqual((self.calls[-1][0], ready['state']['phase']), ('critic', 'tests-ready'))
        self.assertIn('UnimplementedError', self.calls[-1][2])
        self.assertEqual(ready['state']['tests'], [dict(id='T1', ac='AC1', name='проверка T1', red=True, file=self.T1)])

    def test_code_stage_ends_when_all_tests_pass(self):
        self.ready()
        code = self.step([dict(tasks=[task('lib/moon.py', self.T1)]), dict(write={'lib/moon.py':'real'})])
        self.assertEqual(self.roles(code), ['code-plan', 'implementer'])
        self.assertEqual(code['state']['phase'], 'check')
        self.team.checked(code['state'], False, dict(problems=['T1: 2 != 3'], log='журнал'))
        fixed = self.step([dict(tasks=[task('lib/a.py')]), dict(write={'lib/a.py':'A'})])
        self.assertIn('2 != 3', self.calls[-2][2])
        self.assertEqual(fixed['state']['round'], 1)
        self.team.checked(fixed['state'], True, {})
        done = self.step([dict(summary='готово', notes=['lib/a.py: проверьте звук'])])
        self.assertEqual((done['state']['phase'], done['state']['notes']), ('accepted', ['lib/a.py: проверьте звук']))

    def test_code_stage_cannot_touch_tests(self):
        self.ready()
        result = self.step([dict(tasks=[task(self.T1)])]*3)
        self.assertEqual((result['state']['phase'], result['replace']), ('plan', {}))
        self.assertIn('путь не разрешён', self.calls[-1][2])
        with self.assertRaises(design.GateError):
            self.team.begin(self.team.begin({}, 'test', False), 'code', False)

    def test_plan_rules(self):
        def problem(limit=8, **over):
            state = self.team.begin({}, 'test', False)
            with self.assertRaises(design.GateError) as caught:
                self.team.plan_tests(copy.deepcopy(dict(self.plan, **over)), self.context['files'], ('lib/**', 'tests/**'), limit,
                                     {'AC1':'x'}, state, 'tests/issue_7/')
            return str(caught.exception)
        test = self.plan['tests'][0]
        for over, words in [(dict(tests=[]), 'red=true для AC1'), (dict(tests=[dict(test, red=False)]), 'red=true для AC1'),
                            (dict(tests=[test, dict(test, id='T2')]), 'повторяется'), (dict(tests=[test, dict(test, file='tests/issue_7/two_test.py')]), 'id теста'),
                            (dict(tests=[dict(test, file='tests/other_test.py')]), 'начинаться'), (dict(tests=[dict(test, ac='AC9')]), 'ac из criteria'),
                            (dict(tests=[dict(test, name='a`b')]), 'name'), (dict(tests=[dict(test, file='lib/x.py')]), 'не разрешён'),
                            (dict(stubs=[task('.github/x.yml')]), 'не разрешён'), (dict(stubs=[task('lib/m.py', 'lib/none.py')]), 'нет файла'),
                            (dict(stubs=[task('lib/m.py', goal='я'*6001)]), 'сейчас 6001'), (dict(updates=[task('tests/new_test.py')]), 'только существующие'),
                            (dict(stubs=[task(f'lib/m{n}.py', goal='я'*5001) for n in range(6)], tests=[spec('T1', self.T1)]), 'все goal вместе')]:
            with self.subTest(over=str(over)[:80]):
                self.assertIn(words, problem(**over))
        self.assertIn('от 1 до 1 задач', problem(limit=1))

    def test_one_test_per_file_and_format_retries(self):
        two = dict(write={self.T1:'def test_a(): pass\ndef test_b(): pass'})
        result = self.step([self.plan, dict(write={'lib/b.py':'чужой'}), self.written[0], two, self.written[1]])
        self.assertIn('ровно один тест, сейчас 2', self.calls[-1][2])
        self.assertEqual(result['replace'][self.T1], self.ONE + '\n')
        self.assertEqual(self.team.parse_file(f'=== FILE: {self.T1} ===\n```python\nx\n```\n=== END FILE ===',
                                              dict(role='updater', file=self.T1), {}), 'x\n')

    def test_skip_is_not_a_way_to_pass(self):
        with self.assertRaisesRegex(design.GateError, 'skip'):
            self.team.parse_file(f'=== FILE: {self.T1} ===\n# skip\n{self.ONE}\n=== END FILE ===', dict(role='tester', file=self.T1), {})

    def test_content_filter_goes_back_to_lead_without_repeats(self):
        from models import Filtered
        self.context['criteria'] = {'AC1': 'капсула взрывается'}
        result = self.step([self.plan, self.written[0], Filtered('фильтр содержания')])
        self.assertIn('фильтр', result['state']['failed'][0])
        self.assertIn('взрывается', self.calls[0][2])
        self.assertNotIn('взрывается', ''.join(c[2] for c in self.calls[1:]))

    def test_cut_answer_is_asked_again(self):
        from models import Incomplete
        result = self.step([self.plan, Incomplete('оборван'), *self.written])
        self.assertEqual(result['state']['phase'], 'test-check')

    def test_repair_keeps_ids_and_extends_the_list(self):
        state = self.step([self.plan, *self.written])['state']
        self.team.checked(state, False, dict(problems=['T1: проходит без реализации']))
        plan = dict(stubs=[], updates=[], tests=[spec('T1', self.T1), spec('T2', 'tests/issue_7/two_test.py')])
        fixed = self.step([plan, dict(write={self.T1:'def test_new(self): pass'}), dict(write={'tests/issue_7/two_test.py':self.ONE})])
        self.assertIn('проходит без реализации', self.calls[-3][2])
        self.assertEqual([t['id'] for t in fixed['state']['tests']], ['T1', 'T2'])
        self.team.checked(fixed['state'], True, {})
        gap = self.step([dict(covered=False, evidence={'AC1':'нет границы'}), dict(plan, tests=[plan['tests'][1]]),
                         dict(write={'tests/issue_7/two_test.py':'def test_edge(self): pass'})])
        self.assertEqual(self.roles(gap), ['test-review', 'test-plan', 'tester'])
        self.assertEqual(len(gap['state']['tests']), 2)

    def test_human_return_restarts_the_stage_and_keeps_the_branch(self):
        self.ready()
        accepted = dict(self.context['state'], phase='preview', head='e'*40, pr=5)
        again = self.team.begin(accepted, 'code', True)
        self.assertEqual((again['phase'], again['head'], again['pr'], len(again['tests'])), ('plan', 'e'*40, 5, 1))
        self.assertIn('Человек вернул', self.team.begin(accepted, 'test', True)['feedback'])
        self.assertEqual(self.team.begin(accepted, 'test', True)['phase'], 'test-plan')

    def test_limit_asks_human_then_lead_replans(self):
        state = self.step([self.plan, *self.written])['state']
        self.team.checked(state, False, dict(problems=['T1: не собирается']))
        self.assertIn('не собирается', self.step([], fix_rounds=0)['question'])
        self.assertEqual(self.step([self.plan, dict(write={'lib/moon.py':'s2'}), dict(write={self.T1:self.ONE+' #2'})],
                                   fix_rounds=0)['state']['phase'], 'test-check')

    def test_model_outage_keeps_finished_work(self):
        from models import Unavailable
        first = self.step([self.plan, self.written[0], Unavailable('GigaChat: HTTP 504')])
        self.assertEqual((first['state']['phase'], first['state']['index'], list(first['replace'])), ('test-write', 1, ['lib/moon.py']))
        self.assertFalse(first['question'])
        self.assertEqual([bool(self.step([Unavailable('x')])['question']) for _ in range(3)], [False, False, True])
        done = self.step(self.written[1:])
        self.assertEqual((self.roles(done), done['state']['phase']), (['tester'], 'test-check'))
        self.assertNotIn('stalls', done['state'])

    def test_question_pauses_and_generation_cannot_be_reused(self):
        first = self.step([dict(question='нужна помощь')])
        self.assertEqual((first['question'], first['state']['phase']), ('нужна помощь', 'test-plan'))
        self.context['used'] = [e['id'] for e in first['events']]
        self.calls.clear()
        with self.assertRaises(design.GateError):
            self.step([self.plan])


class TestRun(unittest.TestCase):
    PLANNED = [dict(id='T1', file='test/a_test.dart', red=True), dict(id='T2', file='test/b_test.dart', red=False)]

    def stream(self, *rows, done=True, ok=True):
        import json
        events = [dict(type='suite', suite=dict(id=i, path='/p/'+path)) for i, (path, *_) in enumerate(rows)]
        for i, (path, name, result, error) in enumerate(rows):
            events.append(dict(type='testStart', test=dict(id=i, name=name, suiteID=i)))
            if error:
                events.append(dict(type='error', testID=i, error=error))
            events.append(dict(type='testDone', testID=i, result=result, hidden=False, skipped=False))
        return ['Downloading…', *map(json.dumps, events), *([json.dumps(dict(type='done', success=ok))] if done else [])]

    def judge(self, *rows, red=True, **kwargs):
        import testrun
        results, finished = testrun.parse(self.stream(*rows, **kwargs), '/p')
        return testrun.judge(results, finished, self.PLANNED, red=red)

    def test_red_stage(self):
        good = [('test/a_test.dart', 'a', 'error', 'UnimplementedError'), ('test/b_test.dart', 'b', 'success', ''), ('test/old_test.dart', 'old', 'success', '')]
        self.assertEqual(self.judge(*good), [])
        for i, row, words in [(0, ('test/a_test.dart', 'a', 'success', ''), 'ничего не проверяет'),
                              (0, ('test/a_test.dart', 'loading /p/test/a_test.dart', 'error', 'Undefined name'), 'не собирается'),
                              (1, ('test/b_test.dart', 'b', 'failure', 'x'), 'прежнего поведения'),
                              (2, ('test/old_test.dart', 'old', 'failure', 'x'), 'существующий тест'),
                              (1, ('test/c_test.dart', 'c', 'success', ''), 'T2 test/b_test.dart: тест не запускался')]:
            with self.subTest(words=words):
                self.assertIn(words, ' '.join(self.judge(*good[:i], row, *good[i+1:])))
        self.assertIn('не завершился', self.judge(*good, done=False)[0])
        import json
        import testrun
        skipped = [json.dumps(dict(json.loads(l), skipped=True)) if '"testDone", "testID": 2' in l else l for l in self.stream(*good)]
        self.assertIn('существующий тест пропущен', testrun.judge(*testrun.parse(skipped, '/p'), self.PLANNED, red=True)[0])

    def test_code_stage_needs_everything_green(self):
        rows = [('test/a_test.dart', 'a', 'success', ''), ('test/b_test.dart', 'b', 'success', '')]
        self.assertEqual(self.judge(*rows, red=False), [])
        self.assertIn('завершился с ошибкой', self.judge(*rows, red=False, ok=False)[0])
        self.assertIn('не проходит', self.judge(('test/a_test.dart', 'a', 'failure', 'x'), rows[1], red=False)[0])

    def test_counts_tests_in_dart(self):
        import testrun
        self.assertEqual(testrun.count_tests('a_test.dart', "void main() { testWidgets('x', (tester) async {}); }"), 1)
        self.assertEqual(testrun.count_tests('a_test.dart', "test('x', () {}); group('g', () { test('y', () {}); });"), 2)


class Preview(unittest.TestCase):
    def test_requires_available_page_and_json_at_exact_head(self):
        import preview
        sha = 'a'*40
        for response in [b'{}', b'bad', b'{"ready":true, "sha":"abc"}',
                         b'{"ready":1,"sha":"' + sha.encode() + b'"}', TimeoutError()]:
            with self.subTest(response=response):
                self.assertIsNone(preview.probe(config(), 7, sha, get=Mock(side_effect=[b'page', response])))
        get = Mock(side_effect=[b'<html/>', b'{"ready":true,"sha":"' + sha.encode() + b'"}'])
        self.assertEqual(preview.probe(config(), 7, sha, get=get), 'https://preview.example.org/7/')
        self.assertEqual(get.call_count, 2)
        with patch('socket.getaddrinfo', return_value=[(2,1,6,'',('127.0.0.1',443))]):
            with self.assertRaises(ValueError):
                preview.fetch('https://localhost.example/')

    def test_no_pr_alias_or_moved_branch(self):
        import preview
        pr = dict(number=5, state='open', user={'login':'pfbot13'}, base={'ref':'main'},
                  head=dict(sha='a'*40, ref='feature/7-delivery', repo={'full_name':'a/b'}))
        state = dict(phase='preview', head='a'*40, pr=5, reason='принято', tests=[dict(id='T1')],
                     checks={'ok':True, 'head':'a'*40})
        gh = Mock()
        gh.rest.return_value = pr
        with patch.object(preview, 'probe', return_value='url') as check:
            self.assertEqual(preview.ready(gh, 'a/b', config(), 7, state, 'pfbot13'), 'url')
            state['checks']['head'] = 'c'*40
            self.assertIsNone(preview.ready(gh, 'a/b', config(), 7, state, 'pfbot13'))
            state['checks']['head'] = 'a'*40
            pr['head']['sha'] = 'b'*40
            self.assertIsNone(preview.ready(gh, 'a/b', config(), 7, state, 'pfbot13'))
            self.assertEqual(check.call_count, 1)


class Timer(unittest.TestCase):
    def setUp(self):
        import dispatch
        from test_dispatch import FakeGitHub
        self.dp = dispatch
        self.gh = FakeGitHub()
        self.gh.card(7, 'Todo')
        self.repo = 'alex-pf/g1'
        self.item = self.gh.items[0]
        self.item['content']['author'] = dict(login='owner')
        self.gh.runs[555] = 'completed:success'
        self.hook = Mock(return_value='pending')

    def tick(self):
        return self.dp.Dispatcher(self.gh, self.repo, config(), design=self.hook).tick()

    def move(self, status):
        self.item['fieldValueByName']['name'] = status

    def test_first_failures_retry_at_once_then_observe_cooldown(self):
        from test_dispatch import ago
        self.move('In Progress')
        self.gh.say(7, 'pfbot13', '<!-- fabric:design:v3 ' + 'c'*64 + ' -->\nСтатус: готово')
        self.gh.say(7, 'pfbot13', f'<!-- fabric:dispatch 555 {ago(1)} -->\n<!-- fabric:grant 1001 -->')
        self.gh.runs[555] = 'completed:failure'
        for _ in range(4):
            self.tick()
        self.assertEqual(self.gh.dispatched, ['7', '7'])

    def approved(self, number=7, status='Design Approved'):
        self.gh.items[number - 7]['fieldValueByName']['name'] = status
        self.gh.say(number, 'pfbot13', '<!-- fabric:design:v3 ' + 'c'*64 + ' -->\nСтатус: готово')

    def test_one_task_between_design_and_merge(self):
        self.gh.card(8, 'Todo')
        self.gh.items[1]['content']['author'] = dict(login='owner')
        for status in ('need review', 'Design Review', 'In Progress'):
            self.move(status)
            self.tick()
        self.hook.assert_not_called()
        self.approved(8)
        self.move('need review')
        self.tick()
        self.assertEqual(self.gh.dispatched, [])
        self.move('Done')
        self.tick()
        self.assertEqual(self.gh.dispatched, ['8'])

    def test_stale_design_returns_for_new_approval(self):
        self.approved()
        fresh = Mock(return_value=False)
        self.dp.Dispatcher(self.gh, self.repo, config(), design=self.hook, fresh=fresh).tick()
        self.assertEqual((self.gh.dispatched, self.gh.status(7)), ([], 'Design'))
        self.assertEqual(fresh.call_args.args[:2], (7, self.gh.next_comment - 1))

    def test_in_progress_without_grant_never_becomes_approved(self):
        old = dict(CONFIG)
        del old['delivery']
        old['stages'] = ['design', 'develop']
        self.approved(status='In Progress')
        self.dp.Dispatcher(self.gh, self.repo, fc.parse(old), design=self.hook).tick()
        self.assertEqual((self.gh.moves, self.gh.dispatched), ([], []))

    def test_closed_task_never_starts_design(self):
        self.item['content']['state'] = 'CLOSED'
        self.tick()
        self.hook.assert_not_called()
        self.assertFalse(self.gh.moves)

    def test_design_approval_withdrawn_before_dispatch(self):
        self.move('Design Approved')
        self.gh.say(7, 'pfbot13', '<!-- fabric:design:v3 ' + 'c'*64 + ' -->\nСтатус: готово')
        with patch('board.issue_item', return_value=(self.item['id'], 'Design Review')):
            self.tick()
        self.assertFalse(self.gh.dispatched or self.gh.moves)

    def test_lost_agent_dispatch_response_parks_without_launching_second_card(self):
        self.move('Design Approved')
        self.gh.card(8, 'Design Approved')
        self.gh.items[1]['content']['author'] = dict(login='owner')
        for number in [7, 8]:
            self.gh.say(number, 'pfbot13', '<!-- fabric:design:v3 ' + 'c'*64 + ' -->\nСтатус: готово')
        original = self.gh.rest
        def lost(method, path, payload=None):
            result = original(method, path, payload)
            if path.endswith('/dispatches'):
                raise TimeoutError
            return result
        with patch.object(self.gh, 'rest', side_effect=lost):
            self.tick()
        self.assertEqual(self.gh.dispatched, ['7'])
        self.assertTrue(self.gh.comments[7][-1]['body'].startswith(self.dp.MARK_HUMAN))

    def test_untrusted_or_missing_author_skipped_before_design(self):
        for author in [None, dict(login='stranger')]:
            self.item['content']['author'] = author
            self.tick()
            self.hook.assert_not_called()
            self.assertEqual(self.gh.moves, [])

    def test_approval_without_design_cannot_start(self):
        self.move('Design Approved')
        self.tick()
        self.assertEqual(self.gh.dispatched, [])

    def test_question_and_resume_in_progress_no_auto_approval(self):
        import delivery
        self.move('In Progress')
        self.gh.say(7, 'pfbot13', '<!-- fabric:dispatch 555 2026-02-01T10:00:00Z -->')
        state = dict(phase='implement', run=555, main='a'*40, design_id=3)
        self.gh.say(7, 'pfbot13', '<!-- fabric:design:v3 ' + 'c'*64 + ' -->\n**Design**\nСтатус: готово')
        state['design_id'] = self.gh.next_comment
        self.gh.say(7, 'pfbot13', delivery.record(state, 'Уточните B'))
        self.gh.say(7, 'x', 'продолжай')
        self.tick()
        self.assertEqual(self.gh.dispatched, [])
        self.gh.say(7, 'editor', 'решение')
        self.tick()
        self.assertEqual(self.gh.dispatched, ['7'])
        self.assertNotIn((7,'Design Approved'), self.gh.moves)

    def test_success_or_cross_reference_cannot_bypass_preview(self):
        import delivery
        self.move('In Progress')
        self.gh.say(7, 'pfbot13', '<!-- fabric:dispatch 555 2026-02-01T10:00:00Z -->')
        state = dict(phase='preview', run=555, head='a'*40, pr=8)
        self.gh.say(7, 'pfbot13', delivery.record(state))
        with patch.object(self.dp.Dispatcher, 'current_candidate', return_value=True), \
                patch('preview.ready', side_effect=[None, 'https://test.example.org/7/']):
            self.tick()
            self.assertEqual((self.gh.moves, self.gh.dispatched), ([], []))
            self.tick()
        self.assertEqual(self.gh.status(7), 'need review')
        self.assertIn('a'*40, self.gh.posted[-1][1])
        self.assertIn('https://test.example.org/7/', self.gh.posted[-1][1])

    def test_in_progress_without_dispatch_cannot_bypass_human_approval(self):
        self.move('In Progress')
        self.gh.say(7, 'pfbot13', '<!-- fabric:design:v3 ' + 'c'*64 + ' -->\n**Design**\nСтатус: готово')
        self.tick()
        self.assertFalse(self.gh.dispatched)

    def test_design_needs_confirmed_comment_for_review(self):
        self.move('Design')
        self.hook.return_value = ('ready', '')
        self.tick()
        self.assertEqual(self.gh.status(7), 'Design')

    def tests_written(self):
        """Дизайн одобрен, тесты готовы, следующий тик начнёт разработку."""
        import delivery
        self.move('Design')
        self.gh.say(7, 'pfbot13', '<!-- fabric:design:v3 ' + 'c'*64 + ' -->\n**Design**\nСтатус: готово')
        ident = self.gh.next_comment
        self.hook.return_value = ('ready', f'https://github.com/{self.repo}/issues/7#issuecomment-{ident}')
        self.tick()
        self.assertEqual(self.gh.status(7), 'Design Review')
        self.tick()
        self.assertFalse(self.gh.dispatched)
        self.move('Design Approved')
        self.tick()
        self.assertEqual(self.gh.status(7), 'Test Dev')
        self.assertEqual(delivery.authorized(self.gh.comments[7], 'pfbot13', 555), (ident, {}, 'test', False))
        self.gh.say(7, 'pfbot13', delivery.record(dict(phase='tests-ready', run=555, design_id=ident, tests=[dict(id='T1')])))
        return ident

    def test_approved_design_goes_through_tests_to_code_without_a_stop(self):
        import delivery
        ident = self.tests_written()
        self.tick()
        self.assertEqual((self.gh.status(7), len(self.gh.dispatched)), ('In Progress', 2))
        self.assertIn('Автотесты готовы: 1', self.gh.posted[-2][1])
        self.assertEqual(delivery.authorized(self.gh.comments[7], 'pfbot13', 555)[::2], (ident, 'code'))
        self.gh.runs[555] = 'in_progress:'
        self.tick()
        self.assertEqual(len(self.gh.dispatched), 2)

    def test_failed_move_or_start_after_tests_continues_to_code(self):
        import delivery
        for blocked in ('move', 'rest'):
            with self.subTest(blocked=blocked):
                self.setUp()
                self.tests_written()
                if blocked == 'move':
                    with patch('board.move', side_effect=OSError):
                        self.tick()
                    self.assertEqual(self.gh.status(7), 'Test Dev')
                else:
                    self.gh.say(7, 'pfbot13', self.gh.comments[7][-1]['body'])
                    self.move('In Progress')
                self.tick()
                self.assertEqual((self.gh.status(7), len(self.gh.dispatched)), ('In Progress', 2))
                self.assertEqual(delivery.authorized(self.gh.comments[7], 'pfbot13', 555)[2:], ('code', False))

    def test_comment_and_move_back_reworks_the_tests(self):
        import delivery
        self.tests_written()
        self.tick()
        self.gh.say(7, 'editor', 'добавь тест на границу')
        self.move('Test Dev')
        self.gh.runs[555] = 'completed:failure'
        self.tick()
        self.assertEqual(delivery.authorized(self.gh.comments[7], 'pfbot13', 555)[2:], ('test', True))

    def test_unfinished_tests_cannot_be_skipped(self):
        import delivery
        self.approved(status='In Progress')
        ident = self.gh.next_comment
        self.gh.say(7, 'pfbot13', f'<!-- fabric:dispatch 555 2026-02-01T10:00:00Z -->\n<!-- fabric:grant {ident} test -->')
        self.gh.say(7, 'pfbot13', delivery.record(dict(phase='test-repair', run=555, design_id=ident, tests=[])))
        self.tick()
        self.assertEqual((self.gh.status(7), self.gh.dispatched), ('Test Dev', []))

    def test_crashed_rework_keeps_the_request_and_the_attempt_limit(self):
        import delivery
        for phase, column, stage in [('tests-ready', 'Test Dev', 'test'), ('preview', 'In Progress', 'code'), ('preview', 'Test Dev', 'test')]:
            with self.subTest(phase=phase, column=column):
                self.setUp()
                self.approved(status=column)
                ident = self.gh.next_comment
                self.gh.say(7, 'pfbot13', f'<!-- fabric:dispatch 777 2026-02-01T10:00:00Z -->\n<!-- fabric:grant {ident} code -->')
                self.gh.say(7, 'pfbot13', delivery.record(dict(phase=phase, run=777, design_id=ident, head='a'*40, pr=8, announced=True,
                                                               review_url='https://x/', tests=[dict(id='T1')])))
                self.gh.say(7, 'editor', 'доработай')
                self.gh.runs.update({777: 'completed:success', 555: 'completed:failure'})
                for _ in range(6):
                    self.tick()
                # Возврат человека, затем два немедленных повтора; дальше действует пауза.
                self.assertEqual(self.gh.dispatched, ['7']*3)
                self.assertEqual(delivery.authorized(self.gh.comments[7], 'pfbot13', 555)[2:], (stage, True))

    def test_design_approved_without_tests_goes_to_test_dev(self):
        self.approved()
        self.tick()
        self.assertEqual((self.gh.status(7), self.gh.dispatched), ('Test Dev', ['7']))
        self.assertIn(' test -->', self.gh.posted[-1][1])

    def test_returned_from_need_review_with_comment_is_reworked(self):
        import delivery
        self.approved(status='In Progress')
        ident = self.gh.next_comment
        self.gh.say(7, 'pfbot13', f'<!-- fabric:dispatch 555 2026-02-01T10:00:00Z -->\n<!-- fabric:grant {ident} code -->')
        state = dict(phase='preview', run=555, design_id=ident, head='a'*40, pr=8, review_url='https://x/')
        self.gh.say(7, 'pfbot13', delivery.record(state))
        with patch('preview.ready', return_value=None):
            self.tick()
            self.assertEqual(self.gh.dispatched, [])
            self.gh.say(7, 'editor', 'Луна слишком быстрая')
            self.tick()
        self.assertEqual(delivery.authorized(self.gh.comments[7], 'pfbot13', 555)[2:], ('code', True))

    def test_blank_or_missing_criteria_reply(self):
        self.move('Design')
        self.gh.say(7, 'pfbot13', self.dp.MARK_HUMAN+'\nDesign: уточните')
        self.gh.say(7, 'editor', '   ')
        self.tick()
        self.hook.assert_not_called()
        self.gh.say(7, 'editor', 'сохранить результат')
        self.tick()
        self.hook.assert_called_once()

    def test_approved_merges_only_head_that_passed_preview(self):
        import delivery
        self.move('Approved')
        state = dict(phase='preview', run=555, head='b'*40, pr=8, review_url='https://test.example.org/7/')
        self.gh.say(7, 'pfbot13', delivery.record(state))
        with patch.object(self.dp.Dispatcher, 'current_candidate', return_value=True), \
                patch('preview.ready', side_effect=[None, 'https://test.example.org/7/']), \
                patch.object(self.gh, 'rest', wraps=self.gh.rest) as rest:
            self.tick()
            self.assertEqual(self.gh.merged, [])
            self.tick()
            rest.assert_called_once_with('PUT', f'/repos/{self.repo}/pulls/8/merge',
                                         {'merge_method':'squash', 'sha':'b'*40})
        self.assertEqual(self.gh.status(7), 'Done')

    def test_dashboard_collects_done_issues_in_dry_run(self):
        import metrics
        self.move('Done')
        self.gh.say(7, 'pfbot13', metrics.marker([metrics.event('x', 'coverage', seconds=1)]))
        runner = self.dp.Dispatcher(self.gh, self.repo, config(), dry_run=True)
        self.assertEqual(runner.tick(), 0)
        self.assertIn('#7', metrics.dashboard(runner.rows))
        self.assertEqual(self.gh.posted, [])


class DesignActions(unittest.TestCase):
    def test_issue_only_question_then_verified_design_and_metrics(self):
        import metrics
        import test_design
        api = Mock()
        item = {'content': {'number':7, 'repository':dict(owner={'login':'alex-pf'}, name='g1', visibility='PUBLIC')}}
        comments = []
        ctx = {'критерии':{'AC1':'x'}, 'визуальная':False}
        def publish(api, base, num, body):
            ident = len(comments)+1
            comments.append(dict(id=ident, body=body, user=dict(login='pfbot13'),
                                 html_url=f'https://github.com/alex-pf/g1/issues/7#issuecomment-{ident}'))
            return comments[-1]
        usage = dict(prompt_tokens=5, completion_tokens=1, total_tokens=6,
                     sample={'seconds':2.5, 'cpu_s':0.1, 'rss_kib':12, 'at':'2026-03-01T23:59:55+00:00'})
        answer = ('model', 'chatcmpl-question', usage, 'Вопрос: какой цвет?')
        done = ('model', 'chatcmpl-complete', usage, test_design.Validate().doc())
        with patch.object(design, 'main_sha', return_value='a'*40), \
                patch.object(design, 'verify_workflow'), patch.object(design, 'product_config', return_value=config()), \
                patch.object(design, 'collect', return_value=('c'*64, ctx, comments)), \
                patch.object(design, 'remote_result', side_effect=[answer, done, done]), \
                patch.object(design, 'publish', side_effect=publish):
            with self.assertRaises(design.Waiting):
                design.ensure(api, item, issue_only=True)
            self.assertIn('какой цвет?', comments[-1]['body'])
            self.assertNotIn('DM', comments[-1]['body'])
            comments.append(dict(id=3, user=dict(login='editor'), body='Синий'))
            first = design.ensure(api, item, issue_only=True)
            self.assertEqual(first, design.ensure(api, item, issue_only=True))
        events = metrics.read(comments, 'pfbot13', 7)
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]['at'], '2026-03-01T23:59:55+00:00')
        self.assertEqual(metrics.totals(events)['seconds'], 5.0)
        self.assertEqual(metrics.totals(events)['output'], 2)

    def test_acceptance_can_arrive_in_trusted_reply(self):
        discussion = Discussion()
        discussion.setUp()
        discussion.issue['body'] = 'Вопрос'
        for i, login in enumerate(['stranger', 'editor']):
            discussion.comments.append(dict(id=i, user=dict(login=login), body='Критерии приёмки\n- работает'))
            self.assertEqual(bool(discussion.collect()[1]['критерии']), login == 'editor')
