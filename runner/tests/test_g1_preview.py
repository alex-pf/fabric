"""Диспетчер G1 с локальными дублями GitHub и публичного HTTPS."""
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import delivery
import board
import design
import dispatch
import fabric_config
import preview
from test_dispatch import FakeGitHub, REPO

HEAD, MAIN = 'a'*40, 'b'*40
ORIGIN = 'https://preview.example.org'
URL = f'{ORIGIN}/pr/8/{HEAD}/'
PAGE = b'<html>' + b'x'*18000 + b'</html>'
BASE = '/repos/' + REPO


class G1(unittest.TestCase):
    def setUp(self):
        self.gh = FakeGitHub()
        self.cfg = fabric_config.load(design.ROOT/'templates/g1/fabric.yaml')
        self.gh.card(7, 'In Progress')
        self.gh.runs[555] = 'completed:success'
        self.doc = '<!-- fabric:design:v3 ' + 'c'*64 + ' -->\nСтатус: готово'
        self.issue = dict(state='open', title='Task', body='AC', user=dict(login='alex-pf'), node_id='I7')
        self.gh.say(7, 'pfbot13', self.doc)
        self.gh.say(7, 'pfbot13', '<!-- fabric:dispatch 555 2026-02-01T10:00:00Z -->\n<!-- fabric:grant 1001 -->')
        self.state = dict(phase='preview', run=555, main=MAIN, head=HEAD, pr=8, reason='готово',
                          design_id=1001, fingerprint=design.digest(['Task', 'AC', self.doc]),
                          checks=dict(ok=True, head=HEAD), tests=[dict(id='T1', ac='AC1', name='x', red=True, file='test/issue_7/x_test.dart')])
        self.gh.say(7, 'pfbot13', delivery.record(self.state))
        self.pr = dict(number=8, state='open', user=dict(login='pfbot13'), base=dict(ref='main', sha=MAIN),
                       head=dict(sha=HEAD, ref='feature/7-delivery', repo=dict(full_name=REPO)))
        self.links = [dict(number=7, state='OPEN', repository=dict(nameWithOwner=REPO))]
        self.graphql = self.gh.graphql
        self.gh.graphql = self.query
        self.run = dict(id=909, path='.github/workflows/preview.yml', event='workflow_dispatch',
                        head_branch='main', head_sha=MAIN, status='completed', conclusion='success',
                        run_attempt=2, repository=dict(full_name=REPO), head_repository=dict(full_name=REPO))
        self.receipt = dict(version=1, issue=7, pr=8, sha=HEAD, url=URL,
                            index_sha256=hashlib.sha256(PAGE).hexdigest())
        self.pack(self.receipt)
        self.sent = []
        self.result = {'workflow_run_id':909}
        self.rest = self.gh.rest
        self.gh.rest = self.api
        self.public = {URL: PAGE, URL+'receipt.json': json.dumps(self.receipt).encode()}
        for context in [patch.dict(os.environ, PREVIEW_ORIGIN=ORIGIN),
                        patch.object(design, 'archive', side_effect=lambda n: {44:self.raw}[n]),
                        patch.object(preview, 'fetch', side_effect=self.public.__getitem__)]:
            context.start()
            self.addCleanup(context.stop)

    def pack(self, data, name='receipt.json'):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as archive:
            archive.writestr(name, json.dumps(data))
        self.raw = buf.getvalue()
        self.art = dict(name='receipt-909-2', id=44, expired=False, size_in_bytes=len(self.raw),
                        workflow_run=dict(id=909), digest='sha256:'+hashlib.sha256(self.raw).hexdigest())

    def api(self, method, path, payload=None):
        if method == 'GET' and path == BASE+'/issues/7':
            return self.issue
        if method == 'GET' and path == BASE+'/pulls/8':
            return self.pr
        if method == 'GET' and path == BASE+'/git/ref/heads/main':
            return dict(object=dict(sha=MAIN))
        if method == 'POST' and path == BASE+'/actions/workflows/preview.yml/dispatches':
            self.sent.append(payload)
            return self.result
        if method == 'GET' and path == BASE+'/actions/runs/909':
            return self.run
        if method == 'GET' and path == BASE+'/actions/runs/909/artifacts?name=receipt-909-2':
            return dict(total_count=1, artifacts=[self.art])
        return self.rest(method, path, payload)

    def query(self, query, variables):
        if 'closingIssuesReferences' in query and query != board.LINKED_PR_QUERY:
            self.assertEqual(variables['pr'], 8)
            return {'repository': {'pullRequest': {'closingIssuesReferences': {'nodes': self.links}}}}
        return self.graphql(query, variables)

    def tick(self, dry=False):
        return dispatch.Dispatcher(self.gh, REPO, self.cfg, dry_run=dry, log=lambda _:None).tick()

    def test_once_pending_success_review_and_merge_rechecks_live_index(self):
        self.tick(dry=True)
        self.assertFalse(self.sent or self.gh.posted)
        self.assertEqual(self.tick(), 0)
        self.assertEqual(self.sent, [dict(ref='main', return_run_details=True,
            inputs=dict(action='publish', issue='7', pr='8', sha=HEAD))])
        self.run['status'] = 'queued'
        self.gh.say(7, 'pfbot13', json.dumps(self.receipt))
        self.assertEqual(self.tick(), 0)
        self.assertFalse(self.gh.moves)
        self.run['status'] = 'completed'
        self.assertEqual(self.tick(), 0)
        self.assertEqual(self.gh.status(7), 'need review')
        self.assertIn(URL, self.gh.posted[-1][1])
        self.assertEqual(len(self.sent), 1)
        self.gh.items[0]['fieldValueByName']['name'] = 'Approved'
        self.public[URL] = b'changed'
        self.tick()
        self.assertFalse(self.gh.merged)
        self.public[URL] = PAGE
        self.tick()
        self.assertEqual(self.gh.merged, [8])
        self.assertEqual(len(self.sent), 1)

    def test_no_dispatch_on_moved_pr_invalid_origin_or_unchecked_candidate(self):
        for bad in ['', 'http://example.org', ORIGIN+'/', 'https://alex-pf.github.io', 'https://x@y.org']:
            with patch.dict(os.environ, PREVIEW_ORIGIN=bad):
                self.tick()
        self.pr['head']['sha'] = 'e'*40
        self.tick()
        self.pr['head']['sha'] = HEAD
        self.state['checks']['ok'] = False
        self.gh.say(7, 'pfbot13', delivery.record(self.state))
        self.tick()
        self.assertFalse(self.sent or self.gh.moves)

    def test_approval_without_review_notice_cannot_merge(self):
        self.tick()
        self.gh.items[0]['fieldValueByName']['name'] = 'Approved'
        self.tick()
        self.assertFalse(self.gh.merged)

    def test_approval_bound_to_issue_design_main_and_closing_links(self):
        self.tick()
        self.tick()
        self.assertEqual(self.gh.status(7), 'need review')
        self.gh.items[0]['fieldValueByName']['name'] = 'Approved'
        for obj, change in [(self.issue, dict(body='changed')), (self.pr['base'], dict(sha='e'*40)),
                            (self.links[0], dict(number=99)), (self.gh.comments[7][0], dict(body=self.doc+'!'))]:
            with self.subTest(change=change), patch.dict(obj, change):
                self.tick()
                self.assertFalse(self.gh.merged)

    def test_approval_withdrawn_during_probe(self):
        self.tick()
        self.tick()
        self.gh.items[0]['fieldValueByName']['name'] = 'Approved'
        def withdraw(url):
            self.gh.items[0]['fieldValueByName']['name'] = 'Need Review'
            return self.public[url]
        with patch.object(preview, 'fetch', side_effect=withdraw):
            self.tick()
        self.assertFalse(self.gh.merged)

    def test_lost_dispatch_response_never_repeats_and_comments_are_not_proof(self):
        self.result = {}
        self.tick()
        self.gh.say(7, 'alice', delivery.record(dict(self.state, preview_run=909)))
        self.gh.say(7, 'pfbot13', 'Стенд готов ' + URL)
        self.tick()
        self.assertEqual(len(self.sent), 1)
        self.assertFalse(self.gh.moves)

    def ready(self):
        return preview.ready(self.gh, REPO, self.cfg, 7, dict(self.state, preview_run=909), 'pfbot13')

    def test_only_exact_run_artifact_and_receipt(self):
        self.assertEqual(self.ready(), URL)
        for obj, bad in [
            (self.run, dict(id=910, event='push', head_branch='other', head_sha=HEAD, path='other',
                            status='waiting', conclusion='failure', run_attempt=True,
                            repository=dict(full_name='x/y'), head_repository=dict(full_name='x/y'))),
            (self.art, dict(expired=True, name='receipt-909-1', workflow_run=dict(id=123),
                            digest='sha256:'+'1'*64, size_in_bytes=9999999))]:
            for key, value in bad.items():
                with self.subTest(key=key), patch.dict(obj, {key:value}):
                    self.assertIsNone(self.ready())
        for key, value in dict(version=True, issue='7', pr=7, sha=MAIN, url=URL+'x', removed=True,
                               index_sha256='0'*64).items():
            with self.subTest(key=key):
                self.pack(dict(self.receipt, **{key:value}))
                self.assertIsNone(self.ready())
        self.pack(self.receipt, '../receipt.json')
        self.assertIsNone(self.ready())
        self.pack(self.receipt)
        self.public[URL+'receipt.json'] = b'{}'
        self.assertIsNone(self.ready())

    def test_pr_number_and_head_are_rechecked_after_download(self):
        for key, bad in [('number', 9), ('state', 'closed'), ('user', dict(login='stranger')),
                         ('head', dict(self.pr['head'], sha='d'*40))]:
            with self.subTest(key=key), patch.dict(self.pr, {key:bad}):
                self.assertIsNone(self.ready())
        self.public[URL+'receipt.json'] = json.dumps(dict(self.receipt, version=True)).encode()
        self.assertIsNone(self.ready())
        self.public[URL+'receipt.json'] = b'{"version":2,' + json.dumps(self.receipt).encode()[1:]
        self.assertIsNone(self.ready())

    def test_workflow_config(self):
        workflow = (design.ROOT.parent/'.github/workflows/dispatch.yml').read_text()
        self.assertIn('PREVIEW_ORIGIN: ${{ vars.PREVIEW_ORIGIN }}', workflow)
        self.assertNotIn('PREVIEW_SSH_KEY', workflow)
        self.assertNotIn('health_url', self.cfg.delivery)
        self.assertFalse(list((design.ROOT/'templates').rglob('preview.yml')))
