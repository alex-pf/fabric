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

CONFIG = dict(version=1, board='PVT_abcd', stages=['design', 'develop'], humans=['owner', 'editor'],
              checks=['python3 -m unittest'], engine=dict(name='hermes-api', model='dev',
              files=['lib/a.py', 'lib/b.py', 'tests/test_a.py']),
              delivery=dict(preview_url='https://preview.example.org/{issue}/',
                            health_url='https://preview.example.org/{issue}/version.json'))


def config(**kwargs):
    return fc.parse(dict(CONFIG, delivery={**CONFIG['delivery'], **kwargs}))


class Contract(unittest.TestCase):
    def test_opt_in_and_example(self):
        old = dict(CONFIG)
        del old['delivery']
        self.assertIsNone(fc.parse(old).delivery)
        self.assertEqual(config().trusted_authors, ('owner', 'editor'))
        self.assertIn('delivery=true', fc.github_output(config()))
        example = fc.load(design.ROOT / 'templates/g1/fabric.yaml')
        self.assertIn('design', example.stages)
        self.assertTrue(example.delivery)
        self.assertIn('flutter test', ' '.join(example.checks))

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
        # b76f209 hashes exactly these fields on the current Kimi contract.
        old = dict(CONFIG, humans=['owner'], design=dict(api='anthropic-messages', model='kimi-k2-thinking'))
        del old['delivery']
        with patch.object(design, 'product_config', return_value=fc.parse(old)):
            version, _, _ = self.collect()
        data = {'задача': 'alex-pf/g1#1', 'заголовок': 'Task', 'постановка': self.issue['body'],
                'критерии': {'AC1':'работает'}, 'обсуждение': [], 'источники': {}}
        self.assertEqual(version, design.digest(['hosted-design-v4', fc.parse(old).design, 'a'*40,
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
    def setUp(self):
        import team
        self.team = team
        self.context = dict(issue=dict(number=7, body='условия', design='AC1: кнопка', discussion=[]),
                            base_sha='f'*40, files={'lib/a.py':'a', 'lib/b.py':'b', 'tests/test_a.py':'test'},
                            criteria={'AC1':'кнопка'}, state={})
        self.plan = dict(tasks=[dict(goal='A', files=['lib/a.py']), dict(goal='B', files=['lib/b.py'])])
        self.responses = [self.plan, {'replace':{'lib/a.py':'A'}}, {'replace':{'lib/b.py':'B'}},
                          {'replace':{'tests/test_a.py':'assert A'}}]
        self.calls = []

    def step(self, responses, **limits):
        import json
        replies = iter(responses)
        def run(model, instructions, source):
            self.calls.append((instructions, json.loads(source)))
            return dict(generation=f'run_{len(self.calls):032x}', model=model, doc=json.dumps(next(replies)))
        cfg = fc.parse(dict(CONFIG, limits=limits))
        result = self.team.execute(cfg, copy.deepcopy(self.context), run)
        self.context['files'].update(result['replace'])
        self.context['state'] = result['state']
        return result

    def test_isolated_roles_then_checked_coverage_and_lead(self):
        first = self.step(self.responses)
        self.assertEqual([e['role'] for e in first['events']], ['lead-plan','implementer','implementer','tester'])
        self.assertEqual(self.calls[2][1]['files']['lib/a.py'], 'a')
        self.assertEqual(self.calls[3][1]['files']['lib/a.py'], 'A')
        self.assertEqual(first['state']['phase'], 'check')
        self.team.checked(first['state'], True, 'passed')
        accepted = self.step([dict(covered=True, evidence={'AC1':'test_button'}), dict(accept=True, reason='ok')])
        self.assertEqual([e['role'] for e in accepted['events']], ['coverage','lead-review'])
        self.assertEqual(accepted['state']['phase'], 'accepted')
        self.assertIn('test_button', str(self.calls[-1]))

    def test_resume_same_subtask_and_rework_with_fresh_calls(self):
        partial = self.step(self.responses[:2]+[dict(question='Что с B?')])
        self.assertEqual(partial['question'], 'Что с B?')
        self.assertEqual(partial['replace'], {'lib/a.py':'A'})
        self.context['issue']['discussion'].append('Ответ')
        done = self.step(self.responses[2:])
        self.assertEqual(done['events'][0]['role'], 'implementer')
        self.assertEqual(self.calls[-2][1]['task']['goal'], 'B')
        self.assertIn('Ответ', str(self.calls[-2]))
        self.team.checked(done['state'], False, 'syntax error')
        fixed = self.step([dict(replace={'lib/a.py':'A2'}), dict(replace={'lib/b.py':'B2'})])
        self.assertIn('syntax error', str(self.calls[-1]))
        self.assertEqual(fixed['state']['round'], 1)
        self.team.checked(fixed['state'], True, 'passed')
        gaps = self.step([dict(covered=False, evidence={'AC1':'нет регрессии'}),
                          dict(replace={'tests/test_a.py':'assert A2'})])
        self.assertEqual([e['role'] for e in gaps['events']], ['coverage','tester'])
        self.assertEqual(gaps['state']['phase'], 'check')
        self.team.checked(gaps['state'], True, 'passed')
        stopped = self.step([dict(covered=True, evidence={'AC1':'test'}), dict(accept=False, reason='нет B')])
        self.assertTrue(stopped['question'])
        self.assertNotEqual(stopped['state']['phase'], 'accepted')

    def test_role_boundaries_and_incomplete_verdict(self):
        for replies in [[dict(tasks=[])], [dict(tasks=self.plan['tasks']*2)],
                        [self.plan, dict(replace={'lib/b.py':'bad'})],
                        self.responses[:3]+[dict(replace={'lib/a.py':'bad'})]]:
            with self.assertRaises(design.GateError):
                self.step(replies)
        state = self.step(self.responses)['state']
        self.team.checked(state, True, 'passed')
        for verdict in [dict(covered=True, evidence={}), dict(covered='true', evidence={'AC1':'x'}),
                        dict(covered=True, evidence={'AC1':' '})]:
            with self.assertRaises(design.GateError):
                self.step([verdict])

    def test_repair_after_limit_allows_unchanged_files_and_new_checks(self):
        state = self.step(self.responses)['state']
        self.team.checked(state, False, 'broken test')
        self.assertTrue(self.step([], fix_rounds=0)['question'])
        result = self.step([dict(replace={}), dict(replace={}),
                            dict(replace={'tests/test_a.py':'fixed test'})], fix_rounds=0)
        self.assertEqual(result['state']['phase'], 'check')

    def test_generation_cannot_be_reused_after_pause(self):
        first = self.step([self.plan, dict(question='нужна помощь')])
        self.context['used'] = [e['id'] for e in first['events']]
        self.calls.clear()
        with self.assertRaises(design.GateError):
            self.step(self.responses[1:])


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
        state = dict(phase='preview', head='a'*40, pr=5, reason='принято', coverage={'covered':True},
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

    def test_first_failed_run_observes_cooldown(self):
        from test_dispatch import ago
        self.move('In Progress')
        self.gh.say(7, 'pfbot13', '<!-- fabric:design:v3 ' + 'c'*64 + ' -->\nСтатус: готово')
        self.gh.say(7, 'pfbot13', f'<!-- fabric:dispatch 555 {ago(1)} -->\n<!-- fabric:grant 1001 -->')
        self.gh.runs[555] = 'completed:failure'
        self.tick()
        self.assertFalse(self.gh.dispatched or self.gh.posted)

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

    def test_ready_then_manual_move_and_granted_dispatch(self):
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
        self.assertEqual(delivery.authorized(self.gh.comments[7], 'pfbot13', 555), (ident, {}))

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
