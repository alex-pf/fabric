from datetime import timedelta
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import board  # noqa: E402
import dispatch as dp  # noqa: E402
import fabric_config  # noqa: E402
from github_api import GitHubError  # noqa: E402

REPO = 'alex-pf/g1'
BOARD = 'PVT_board123'


def cfg(stages=('develop',), **limits):
    return fabric_config.parse({'version': 1, 'board': BOARD, 'engine': {'name': 'fake', 'model': 'm'},
                                'stages': list(stages), 'checks': ['true'], 'humans': ['alex-pf'],
                                'limits': limits}, dp.fabric_config.ENGINES)


def ago(minutes):
    return dp.iso(dp.now() - timedelta(minutes=minutes))


class FakeGitHub:
    def __init__(self):
        self.items, self.comments, self.runs = [], {}, {}
        self.moves, self.posted, self.merged, self.dispatched = [], [], [], []
        self.next_comment = 1000
        self.pr_open = True
        self.linked = dict(number=77, url='', author={'login':'pfbot13'}, repository={'nameWithOwner':REPO},
                           headRepository={'nameWithOwner':REPO}, headRefName='feature/1-task',
                           headRefOid='a'*40, baseRefName='main', closingIssuesReferences={
                               'nodes':[dict(number=1, repository={'nameWithOwner':REPO})]})

    def card(self, number, status, repo=REPO):
        owner, name = repo.split('/')
        self.items.append({'id': f'ITEM{number}', 'fieldValueByName': {'name': status},
                           'content': {'author': {'login': owner}, 'id': f'I{number}', 'number': number, 'title': f't{number}', 'url': '',
                                       'repository': {'name': name, 'visibility': 'PUBLIC', 'owner': {'login': owner}}}})
        self.comments.setdefault(number, [])

    def say(self, number, login, body):
        self.next_comment += 1
        self.comments[number].append({'id': self.next_comment, 'user': {'login': login}, 'body': body})

    def status(self, number):
        return next(i for i in self.items if i['content']['number'] == number)['fieldValueByName']['name']

    # --- API
    def graphql(self, query, variables):
        if query is board.ITEMS_QUERY:
            return {'node': {'items': {'totalCount': len(self.items), 'pageInfo': {'hasNextPage': False, 'endCursor': None}, 'nodes': self.items}}}
        if query is board.LINKED_PR_QUERY:
            state = 'OPEN' if self.pr_open else 'CLOSED'
            return {'node': {'timelineItems': {'nodes': [{'source': dict(self.linked, state=state)}]}}}
        if query is board.FIELD_QUERY:
            names = ['Todo', 'Design', 'Design Review', 'Test Dev', 'Test Review', 'Design Approved', 'In Progress', 'need review',
                     'Approved', 'Done']
            return {'node': {'field': {'id': 'F', 'options': [{'id': n, 'name': n} for n in names]}}}
        if query is board.MOVE:
            item = next(i for i in self.items if i['id'] == variables['itemId'])
            item['fieldValueByName']['name'] = variables['optionId']
            self.moves.append((item['content']['number'], variables['optionId']))
            return {}
        raise AssertionError('GraphQL')

    def paged(self, path):
        return list(self.comments[int(path.split('/issues/')[1].split('/')[0])])

    def rest(self, method, path, payload=None):
        if method == 'POST' and path.endswith('/comments'):
            number = int(path.split('/issues/')[1].split('/')[0])
            self.say(number, 'pfbot13', payload['body'])
            self.posted.append((number, payload['body']))
            return {}
        if method == 'GET' and '/actions/runs/' in path:
            rid = int(path.rsplit('/', 1)[1])
            if rid not in self.runs:
                raise GitHubError(404, 'Not Found')
            status, _, conclusion = self.runs[rid].partition(':')
            return {'id': rid, 'status': status, 'conclusion': conclusion or None}
        if method == 'POST' and path.endswith('/dispatches'):
            self.dispatched.append(payload['inputs']['issue'])
            return {'workflow_run_id': 555}
        if method == 'PUT' and path.endswith('/merge'):
            self.merged.append(int(path.split('/pulls/')[1].split('/')[0]))
            return {'sha': 'abcdef12', 'merged': True}
        raise AssertionError(f'{method} {path}')


class Tick(unittest.TestCase):
    def setUp(self):
        self.gh = FakeGitHub()
        self.logs = []

    def tick(self, config=None, **kw):
        d = dp.Dispatcher(self.gh, REPO, config or cfg(), log=self.logs.append, **kw)
        return d.tick()

    def markers(self, number):
        return [b.splitlines()[0] for n, b in self.gh.posted if n == number]

    def test_approved_is_merged_and_done(self):
        self.gh.card(1, 'Approved')
        with mock.patch.object(self.gh, 'rest', wraps=self.gh.rest) as rest:
            self.assertEqual(self.tick(), 0)
            self.assertEqual(rest.call_args.args[2].get('sha'), 'a'*40)
        self.assertEqual(self.gh.merged, [77])
        self.assertEqual(self.gh.status(1), 'Done')

    def test_cross_reference_is_not_merge_authorization(self):
        self.gh.card(1, 'Approved')
        for bad in [dict(author={'login':'other'}), dict(repository={'nameWithOwner':'other/repo'}),
                    dict(headRepository=None), dict(headRefName='feature/2-task'),
                    dict(closingIssuesReferences={'nodes':[]}), dict(baseRefName='other')]:
            with self.subTest(bad=bad), mock.patch.dict(self.gh.linked, bad):
                self.tick()
                self.assertFalse(self.gh.merged)

    def test_todo_starts_agent(self):
        self.gh.card(2, 'Todo')
        self.gh.card(3, 'Todo')
        self.tick()
        self.assertEqual(self.gh.dispatched, ['2'])  # один запуск за тик, по порядку доски
        self.assertEqual(self.gh.status(2), 'In Progress')
        self.assertTrue(self.markers(2)[0].startswith('<!-- fabric:dispatch 555 '))

    def test_foreign_repo_cards_ignored(self):
        self.gh.card(2, 'Todo', repo='alex-pf/other')
        self.tick()
        self.assertEqual(self.gh.dispatched, [])

    def test_busy_agent_blocks_new_start_and_requeue(self):
        self.gh.card(1, 'In Progress')
        self.gh.say(1, 'pfbot13', f'<!-- fabric:dispatch 9 {ago(30)} -->')
        self.gh.runs[9] = 'in_progress'
        self.gh.card(2, 'Todo')
        self.tick()
        self.assertEqual((self.gh.dispatched, self.gh.moves), ([], []))

    def test_dispatch_not_yet_visible_counts_as_active(self):
        self.gh.card(1, 'In Progress')
        self.gh.say(1, 'pfbot13', f'<!-- fabric:dispatch 10 {ago(1)} -->')
        self.tick()
        self.assertEqual(self.gh.moves, [])

    def test_interrupted_is_requeued_with_attempts(self):
        self.gh.card(1, 'In Progress')
        self.gh.say(1, 'pfbot13', f'<!-- fabric:dispatch 9 {ago(90)} -->')
        self.gh.runs[9] = 'completed'
        self.tick()
        self.assertEqual(self.gh.status(1), 'Todo')
        self.assertRegex(self.markers(1)[0], r'<!-- fabric:requeue \S+ fail -->')
        self.assertIn('попытка 1/10', self.gh.posted[0][1])

    def test_successful_run_with_pr_goes_back_to_review(self):
        self.gh.card(1, 'In Progress')
        self.gh.say(1, 'pfbot13', f'<!-- fabric:dispatch 9 {ago(30)} -->')
        self.gh.runs[9] = 'completed:success'
        self.tick()
        self.assertEqual(self.gh.status(1), 'need review')
        self.assertEqual(self.gh.posted, [])

    def test_successful_run_without_pr_is_requeued(self):
        self.gh.pr_open = False
        self.gh.card(1, 'In Progress')
        self.gh.say(1, 'pfbot13', f'<!-- fabric:dispatch 9 {ago(30)} -->')
        self.gh.runs[9] = 'completed:success'
        self.tick()
        self.assertEqual(self.gh.status(1), 'Todo')

    def test_cooldown(self):
        self.gh.card(1, 'In Progress')
        self.gh.say(1, 'pfbot13', f'<!-- fabric:requeue {ago(5)} fail -->')
        self.gh.say(1, 'pfbot13', f'<!-- fabric:dispatch 9 {ago(4)} -->')
        self.gh.runs[9] = 'completed'
        self.tick()
        self.assertEqual(self.gh.moves, [])

    def test_cap_parks_with_question(self):
        self.gh.card(1, 'In Progress')
        for _ in range(3):
            self.gh.say(1, 'pfbot13', f'<!-- fabric:requeue {ago(200)} fail -->')
        self.gh.say(1, 'pfbot13', f'<!-- fabric:dispatch 9 {ago(100)} -->')
        self.gh.runs[9] = 'completed'
        self.tick(cfg(max_resume_attempts=3))
        self.assertEqual(self.gh.status(1), 'In Progress')
        self.assertEqual(self.markers(1), [dp.MARK_HUMAN])
        # следующий тик: ждём человека, ничего не делаем
        self.gh.posted.clear()
        self.tick(cfg(max_resume_attempts=3))
        self.assertEqual((self.gh.posted, self.gh.moves), ([], []))

    def test_human_answer_resets_attempts(self):
        self.gh.card(1, 'In Progress')
        for _ in range(3):
            self.gh.say(1, 'pfbot13', f'<!-- fabric:requeue {ago(200)} fail -->')
        self.gh.say(1, 'pfbot13', dp.MARK_HUMAN + '\nвопрос')
        self.gh.say(1, 'stranger', 'не считается')
        self.tick(cfg(max_resume_attempts=3))
        self.assertEqual(self.gh.moves, [])  # посторонний ответ не снимает паузу
        self.gh.say(1, 'alex-pf', 'ответ')
        self.tick(cfg(max_resume_attempts=3))
        self.assertEqual(self.gh.status(1), 'Todo')
        self.assertIn('попытка 1/3', self.gh.posted[-1][1])

    def test_waiting_human_notifies_and_holds(self):
        self.gh.card(1, 'Todo')
        self.gh.say(1, 'pfbot13', dp.MARK_HUMAN + '\nDesign: вопрос')
        seen = []
        self.tick(notify=seen.append)
        self.assertEqual([c.number for c in seen], [1])
        self.assertEqual(self.gh.dispatched, [])

    def test_quota_requeue_does_not_spend_attempts_and_pauses_starts(self):
        until = dp.iso(dp.now() + timedelta(minutes=20))
        self.gh.card(1, 'In Progress')
        self.gh.say(1, 'pfbot13', f'<!-- fabric:dispatch 9 {ago(30)} -->')
        self.gh.say(1, 'pfbot13', f'<!-- fabric:quota-until {until} -->\nквота')
        self.gh.runs[9] = 'completed'
        self.gh.card(2, 'Todo')
        self.tick()
        self.assertRegex(self.markers(1)[0], r'<!-- fabric:requeue \S+ quota -->')
        self.assertEqual(self.gh.status(1), 'Todo')
        self.assertEqual(self.gh.dispatched, [])  # пауза
        card = dp.read_card(self.gh.items[0], self.gh.comments[1], 'pfbot13', {'alex-pf'})
        self.assertEqual(card.fail_attempts, 0)

    def test_expired_quota_allows_start(self):
        self.gh.card(1, 'Todo')
        self.gh.say(1, 'pfbot13', f'<!-- fabric:quota-until {ago(1)} -->')
        self.tick()
        self.assertEqual(self.gh.dispatched, ['1'])

    def test_dry_run_changes_nothing(self):
        self.gh.card(1, 'Approved')
        self.gh.card(2, 'In Progress')
        self.gh.card(3, 'Todo')
        design = mock.Mock()
        self.tick(dry_run=True, design=design, config=cfg(stages=('design', 'develop')))
        self.assertEqual((self.gh.moves, self.gh.posted, self.gh.merged, self.gh.dispatched), ([], [], [], []))
        design.assert_not_called()
        self.assertTrue(any('dry-run' in line for line in self.logs))

    # ------------------------------------------------------------ этап design (#23)

    def gated(self, design, review=None, **kw):
        return self.tick(config=cfg(stages=('design', 'develop')), design=design, review=review, **kw)

    def test_design_todo_goes_to_design_one_at_a_time(self):
        self.gh.card(1, 'Todo')
        self.gh.card(2, 'Todo')
        calls = []
        self.gated(lambda item: calls.append(item['content']['number']) or ('pending', ''))
        self.assertEqual((self.gh.status(1), self.gh.status(2), calls), ('Design', 'Todo', [1]))
        self.assertEqual(self.gh.dispatched, [])  # агент без одобрения дизайна не стартует
        self.gated(lambda item: calls.append(item['content']['number']) or ('pending', ''))
        self.assertEqual((self.gh.status(2), calls), ('Todo', [1, 1]))  # второй ждёт, пока идёт первый

    def test_design_ready_goes_to_review_and_notifies(self):
        self.gh.card(1, 'Design')
        url = f'https://github.com/{REPO}/issues/1#issuecomment-4242'
        seen = []
        self.gated(lambda item: ('ready', url), review=lambda card, u: seen.append((card.number, card.design_id, u)))
        self.assertEqual(self.gh.status(1), 'Design Review')
        self.assertEqual(seen, [(1, 4242, url)])
        self.assertEqual(self.gh.dispatched, [])

    def test_design_review_waits_for_human_and_retries_notice(self):
        self.gh.card(1, 'Design Review')
        self.gh.say(1, 'pfbot13', '<!-- fabric:design:v3 abc -->\n**Design**')
        seen, design = [], mock.Mock()
        self.gated(design, review=lambda card, u: seen.append(u))
        design.assert_not_called()
        self.assertEqual((self.gh.moves, self.gh.dispatched), ([], []))
        self.assertEqual(seen, [f'https://github.com/{REPO}/issues/1#issuecomment-{self.gh.next_comment}'])

    def test_design_notice_failure_does_not_fail_tick(self):
        self.gh.card(1, 'Design')

        def broken(card, url):
            raise OSError('mattermost down')
        self.assertEqual(self.gated(lambda item: ('ready', f'https://github.com/{REPO}/issues/1#issuecomment-7'),
                                    review=broken), 0)
        self.assertEqual(self.gh.status(1), 'Design Review')

    def test_design_approved_starts_agent(self):
        self.gh.card(1, 'Design Approved')
        self.gh.card(2, 'Todo')
        self.gated(lambda item: ('pending', ''))
        self.assertEqual(self.gh.dispatched, ['1'])
        self.assertEqual((self.gh.status(1), self.gh.status(2)), ('In Progress', 'Design'))

    def test_design_only_contract_never_dispatches_develop(self):
        self.gh.card(1, 'Design Approved')
        self.tick(cfg(stages=('design',)))
        self.assertFalse(self.gh.dispatched or self.gh.moves)

    def test_design_gate_parks_with_question_in_design(self):
        self.gh.card(1, 'Design')
        self.gated(lambda item: ('gate: нет критериев', ''))
        self.assertEqual(self.gh.status(1), 'Design')
        self.assertEqual(self.markers(1), [dp.MARK_HUMAN])
        self.gh.posted.clear()
        design = mock.Mock(return_value=('pending', ''))
        self.gated(design)  # ждём человека: Design не повторяется
        design.assert_not_called()
        self.assertEqual(self.gh.posted, [])
        self.gh.say(1, 'alex-pf', 'уточнение')
        self.gated(design)
        design.assert_called_once()

    def test_design_waiting_keeps_card_in_design(self):
        self.gh.card(1, 'Design')
        self.gated(lambda item: ('waiting', ''))
        self.assertEqual((self.gh.status(1), self.gh.moves), ('Design', []))

    def test_interrupted_with_design_returns_to_design_approved(self):
        self.gh.card(1, 'In Progress')
        self.gh.say(1, 'pfbot13', f'<!-- fabric:dispatch 9 {ago(90)} -->')
        self.gh.runs[9] = 'completed'
        self.gated(mock.Mock())
        self.assertEqual(self.gh.status(1), 'Design Approved')

    def test_quota_pause_holds_design_start(self):
        self.gh.card(1, 'Todo')
        self.gh.card(2, 'Done')
        self.gh.say(1, 'pfbot13', f'<!-- fabric:quota-until {dp.iso(dp.now() + timedelta(minutes=20))} -->')
        design = mock.Mock()
        self.gated(design)
        design.assert_not_called()
        self.assertEqual(self.gh.status(1), 'Todo')

    def test_error_in_one_card_does_not_stop_tick(self):
        self.gh.card(1, 'In Progress')
        self.gh.card(2, 'Todo')
        original = self.gh.paged

        def flaky(path):
            if '/issues/1/' in path:
                raise GitHubError(502, 'bad gateway')
            return original(path)
        self.gh.paged = flaky
        self.assertEqual(self.tick(), 1)
        self.assertEqual(self.gh.dispatched, ['2'])

    def test_board_unavailable_is_loud(self):
        self.gh.graphql = lambda q, v: {'node': None}
        with self.assertRaises(board.BoardError):
            self.tick()

    def test_main_skips_without_token(self):
        with mock.patch.dict(dp.os.environ, {'PRODUCT_REPO': REPO, 'PRODUCT_DIR': '/nonexistent',
                                             'FABRIC_BOT_TOKEN': ''}), \
                mock.patch.object(dp.fabric_config, 'load', return_value=cfg()):
            self.assertEqual(dp.main(), 0)


class BoardOfAnotherOwner(unittest.TestCase):
    def test_status_is_read_from_the_board_not_from_the_issue(self):
        # issue.projectItems не показывает доску организации для репозитория пользователя (g1#6, 2026-12-30).
        gh = FakeGitHub()
        gh.card(6, 'Design Approved')
        self.assertEqual(board.issue_item(gh, 'PVT_org', 'I6'), ('ITEM6', 'Design Approved'))
        with self.assertRaises(board.BoardError):
            board.issue_item(gh, 'PVT_org', 'I_other')


if __name__ == '__main__':
    unittest.main()
