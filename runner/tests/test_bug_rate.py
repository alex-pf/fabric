"""Данные GitHub, период и Summary. Внешних запросов нет."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import board
import dispatch
import metrics
from github_api import GitHub, GitHubError
from test_dispatch import FakeGitHub, REPO
from test_delivery import CONFIG


def bug(n, body, labels=('bug', 'confirmed'), **more):
    return dict(number=n, body=body, html_url=f'https://github.com/{REPO}/issues/{n}',
                labels=[dict(name=label) for label in labels], **more)


class Bugs(unittest.TestCase):
    def setUp(self):
        self.gh = FakeGitHub()
        for n in range(1, 6):
            self.gh.card(n, 'Done' if n != 5 else 'In Progress')
            self.gh.items[-1]['content'].update(state='CLOSED', stateReason='COMPLETED',
                                                closedAt=f'2026-03-0{n}T00:00:00Z')
        self.reader = GitHub('fixture')
        self.reader.rest = Mock(return_value=[])

    def report(self, since='2026-03-02', until='2026-03-04', complete=True):
        return metrics.dashboard([], since, until, quality=metrics.collect_bugs(
            self.reader, REPO, self.gh.items, complete=complete))

    def test_completed_cohort_unique_bugs_and_audit(self):
        shared = bug(11, 'Bug-of: #2, #3, #2\r\n', created_at='2026-04-04T00:00:00Z')
        self.reader.rest.return_value = [
            shared, shared, bug(12, 'Bug-of: #2'), bug(13, 'Bug-of: #3', ('Bug', 'CONFIRMED')),
            bug(14, 'Bug-of: #2', ('bug',)), bug(15, 'see #3'), bug(16, 'Bug-of: other/g1#2'),
            bug(17, 'Bug-of: #2', pull_request={}), bug(18, 'Bug-of: #1, #4, #5'),
            bug(19, 'Bug-of: #2', ('confirmed',)), bug(20, 'Bug-of: #20')]
        self.gh.items.append(self.gh.items[1])
        summary = self.report()
        self.assertIn('BUG RATE', summary)
        self.assertIn('3 / 2 = 1.5', summary)
        for n in (2, 3, 11, 12, 13):
            self.assertIn(f'[#{n}](https://github.com/{REPO}/issues/{n})', summary)
        for n in (1, 4, 5, *range(14, 21)):
            self.assertNotIn(f'[#{n}]', summary)
        self.assertNotIn('USD/ч', summary)
        self.assertNotIn('Токенов/ч', summary)

    def test_zero_only_on_complete_nonempty_cohort(self):
        self.assertIn('0 / 2 = 0', self.report())
        for summary in [self.report(complete=False), self.report('2027-01-01', ''),
                        self.report('bad', ''), self.report(until='2026-03-02')]:
            self.assertIn('BUG RATE — н/д', summary)
        self.gh.items[1]['content']['closedAt'] = None
        self.assertIn('BUG RATE — н/д', self.report())

    def test_bug_cards_cancelled_and_reopened_do_not_inflate_denominator(self):
        self.reader.rest.return_value = [bug(2, 'Bug-of: #3')]
        self.gh.items[0]['content']['stateReason'] = 'NOT_PLANNED'
        self.gh.items[3]['content'].update(state='OPEN', closedAt=None, stateReason='REOPENED')
        self.assertIn('1 / 1 = 1', self.report('', ''))

    def test_paged_read_and_fail_closed_on_partial_or_malformed_data(self):
        first = [bug(n, None) for n in range(100, 200)]
        self.reader.rest.side_effect = [first, [bug(200, 'Bug-of: #2')]]
        self.assertIn('1 / 2 = 0.5', self.report())
        for page, call in enumerate(self.reader.rest.call_args_list, 1):
            self.assertEqual(call.args[0], 'GET')
            self.assertIn('/repos/alex-pf/g1/issues?', call.args[1])
            self.assertIn('state=all', call.args[1])
            self.assertIn('labels=bug', call.args[1])
            self.assertIn(f'per_page=100&page={page}', call.args[1])
        for last in [GitHubError(403, 'denied'), TimeoutError(), {}, [dict(number=1)], [None]]:
            with self.subTest(last=last):
                self.reader.rest.side_effect = [first, last]
                self.assertIn('BUG RATE — н/д', self.report())

    def test_real_main_dry_run_to_step_summary_with_read_only_token(self):
        self.gh.items = self.gh.items[:4]
        self.gh.items[1]['content']['author'] = {'login': 'external'}
        self.reader.rest.return_value = [bug(33, 'Bug-of: #2')]
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)/'summary'
            (Path(tmp)/'.fabric.yaml').write_text(yaml.safe_dump(CONFIG))
            env = dict(PRODUCT_REPO=REPO, PRODUCT_DIR=tmp, FABRIC_BOT_TOKEN='writer',
                       DASHBOARD_TOKEN='reader', GITHUB_STEP_SUMMARY=str(output), DRY_RUN='true',
                       DASHBOARD_SINCE='2026-03-02', DASHBOARD_UNTIL='2026-03-04')
            with patch.dict(os.environ, env, clear=True), patch.object(dispatch, 'GitHub',
                    side_effect=lambda token: {'writer': self.gh, 'reader': self.reader}[token]):
                self.assertEqual(dispatch.main(), 0)
                self.assertIn('1 / 2 = 0.5', output.read_text())
                self.assertFalse(self.gh.posted)
                self.gh.items.append({'type':'REDACTED', 'content':None})
                dispatch.main()
                self.assertIn('BUG RATE — н/д', output.read_text())
        self.assertIn('closedAt', board.ITEMS_QUERY)

    def test_paginated_board_cursor_count_and_utc_boundaries(self):
        def page(nodes, cursor, total):
            return {'node': {'items': dict(nodes=nodes, totalCount=total,
                    pageInfo=dict(hasNextPage=bool(cursor), endCursor=cursor))}}

        first = page(self.gh.items[:2], 'cursor', 5)
        last = page(self.gh.items[2:], None, 5)
        self.gh.graphql = Mock(side_effect=[first, last])
        items, complete = board.fetch_snapshot(self.gh, CONFIG['board'])
        self.assertTrue(complete)
        self.assertEqual(len(items), 5)
        self.assertEqual(self.gh.graphql.call_args.args[1]['after'], 'cursor')
        items[1]['content']['closedAt'] = '2026-03-02T00:10:00+02:00'
        self.assertIn('0 / 1 = 0', self.report())
        for end in [page(items[2:4], None, 5), page(items[2:], None, 6), page(items[2:], None, None)]:
            self.gh.graphql.side_effect = [first, end]
            self.assertFalse(board.fetch_snapshot(self.gh, CONFIG['board'])[1])
        self.gh.graphql.side_effect = [first, first]
        with self.assertRaises(board.BoardError):
            board.fetch_snapshot(self.gh, CONFIG['board'])

    def test_missing_board_access_still_reports_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)/'summary'
            (Path(tmp)/'.fabric.yaml').write_text(yaml.safe_dump(CONFIG))
            env = dict(PRODUCT_REPO=REPO, PRODUCT_DIR=tmp, GITHUB_STEP_SUMMARY=str(output))
            with patch.dict(os.environ, env, clear=True), patch.object(dispatch, 'GitHub') as api:
                self.assertEqual(dispatch.main(), 0)
                api.assert_not_called()
            self.assertIn('BUG RATE — н/д', output.read_text())

    def test_missing_issue_metadata_is_not_a_zero(self):
        for data in [dict(bug(11, 'Bug-of: #2'), labels=[]), dict(bug(11, 'Bug-of: #2'), body=12)]:
            self.reader.rest.return_value = [data]
            self.assertIn('BUG RATE — н/д', self.report())

    def test_repeated_full_page_is_incomplete_not_zero(self):
        first = [bug(n, None) for n in range(100, 200)]
        self.reader.rest.side_effect = [first, first, []]
        self.assertIn('BUG RATE — н/д', self.report())

    def test_missing_history_must_not_look_like_a_complete_spend_total(self):
        self.gh.say(1, 'pfbot13', metrics.marker([metrics.event('first', 'tester', usage={'cost_usd':1})]))
        for failure in [GitHubError(503, 'unavailable'), [dict(user=dict(login='pfbot13'), body=metrics.PREFIX+'bad')]]:
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as tmp:
                output = Path(tmp)/'summary'
                (Path(tmp)/'.fabric.yaml').write_text(yaml.safe_dump(dict(CONFIG, trusted_authors=['alex-pf'])))
                env = dict(PRODUCT_REPO=REPO, PRODUCT_DIR=tmp, FABRIC_BOT_TOKEN='writer',
                           DASHBOARD_TOKEN='reader', GITHUB_STEP_SUMMARY=str(output), DRY_RUN='true')
                with patch.dict(os.environ, env, clear=True), patch.object(dispatch, 'GitHub',
                        side_effect=lambda token: {'writer': self.gh, 'reader': self.reader}[token]), \
                        patch.object(self.gh, 'paged', side_effect=[self.gh.comments[1], failure, [], [], []]):
                    dispatch.main()
                summary = output.read_text()
                self.assertIn('0 / 4 = 0', summary)
                self.assertIn('Затраты, время и ресурсы — н/д', summary)
                self.assertNotIn('| Всего |', summary)

    def test_minimal_permissions_on_both_sides(self):
        root = Path(__file__).resolve().parents[2]
        for path in (root/'.github/workflows/dispatch.yml', root/'runner/templates/product/fabric-dispatch.yml'):
            workflow = yaml.safe_load(path.read_text())
            self.assertEqual(workflow['permissions'], {'contents':'read', 'issues':'read'})
            self.assertIn("github.ref == 'refs/heads/main'", workflow['jobs']['dispatch'].get('if', ''))
        self.assertIn('DASHBOARD_TOKEN: ${{ github.token }}', (root/'.github/workflows/dispatch.yml').read_text())
