import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import design


class Remote(unittest.TestCase):
    def test_only_issue_and_version_dispatched_at_main(self):
        api = Mock(side_effect=[{'workflow_runs': [], 'total_count': 0}, {}])
        with self.assertRaises(design.Pending):
            design.remote_result(api, '42', 'a'*64, 'b'*40)
        self.assertEqual(api.call_args.args, ('POST', '/repos/alex-pf/g1/actions/workflows/fabric-design.yml/dispatches',
                                              {'ref': 'main', 'inputs': {'issue': '42', 'version': 'a'*64}}))

    def test_requires_exact_run_provenance(self):
        version, sha = 'a'*64, 'b'*40
        run = dict(repository={'full_name':design.REPO}, head_repository={'full_name':design.REPO},
                   head_sha=sha, head_branch='main', event='workflow_dispatch', path=design.WORKFLOW,
                   status='completed', conclusion='success', id=11, run_attempt=1, display_title=f'Design #42 {version}')
        for field, wrong in [('repository', {'full_name':'other/g1'}), ('head_repository',{'full_name':'other/g1'}),
                             ('event','push'), ('head_branch','feature'), ('path','other.yml'), ('head_sha','c'*40),
                             ('conclusion','failure'), ('display_title','Design #43')]:
            with self.subTest(field=field), self.assertRaises(design.GateError):
                design.run_result(Mock(), dict(run, **{field:wrong}), '42', version, sha)

    def test_rejects_receipt_mismatch_and_unconfirmed_cost(self):
        expected = dict(repo=design.REPO, issue='42', version='a'*64, sha='b'*40, run_id=11, attempt=1)
        data = dict(expected, model='google/gemma-4-31b-it:free', generation='gen-test', doc='result', cost='0', byok=False)
        self.assertEqual(design.receipt(data, expected), (data['model'], 'gen-test', 'result'))
        for field, wrong in [('run_id',12),('attempt',2),('issue','43'),('version','c'*64),('cost',None),('cost',False),('byok',True)]:
            with self.subTest(field=field), self.assertRaises(design.GateError):
                design.receipt(dict(data, **{field:wrong}), expected)

    def test_template_separates_checkout_context_and_secret(self):
        path = Path(__file__).resolve().parents[1]/'templates/g1/fabric-design.yml'
        self.assertTrue(path.is_file())
        text = path.read_text()
        self.assertEqual(text.count('secrets.OPENROUTER_KEY_FOR_DEVELOPER'), 1)
        self.assertIn('repository: alex-pf/fabric', text)
        self.assertIn('ref: FABRIC_COMMIT_SHA', text)
        self.assertNotIn('pull_request', text)
        self.assertIn('persist-credentials: false', text)
        self.assertIn('environment: fabric-design', text)
        self.assertIn("github.ref == 'refs/heads/main'", text)

    def test_only_exact_workflow_template_with_full_pin_is_trusted(self):
        import base64
        template = (Path(__file__).resolve().parents[1]/'templates/g1/fabric-design.yml').read_bytes()
        for data, valid in [(template.replace(b'FABRIC_COMMIT_SHA', b'a'*40), True),
                            (template.replace(b'FABRIC_COMMIT_SHA', b'main'), False),
                            (template.replace(b'FABRIC_COMMIT_SHA', b'a'*40)+b'  # drift', False)]:
            api = Mock(return_value=dict(type='file', encoding='base64', content=base64.b64encode(data).decode()))
            if valid:
                design.verify_workflow(api, 'b'*40)
            else:
                with self.assertRaises(design.GateError):
                    design.verify_workflow(api, 'b'*40)

    def test_in_progress_run_is_polled_without_second_dispatch(self):
        version, sha = 'a'*64, 'b'*40
        run = dict(repository={'full_name':design.REPO}, head_repository={'full_name':design.REPO},
                   head_sha=sha, head_branch='main', event='workflow_dispatch', path=design.WORKFLOW,
                   status='queued', display_title=f'Design #42 {version}')
        api = Mock(return_value={'workflow_runs':[run], 'total_count':1})
        with self.assertRaises(design.Pending):
            design.remote_result(api, '42', version, sha)
        self.assertEqual(api.call_count, 1)
        self.assertEqual(api.call_args.args[0], 'GET')

    def test_artifact_digest_blocks_tampered_bytes(self):
        version, sha = 'a'*64, 'b'*40
        run = dict(repository={'full_name':design.REPO}, head_repository={'full_name':design.REPO},
                   head_sha=sha, head_branch='main', event='workflow_dispatch', path=design.WORKFLOW,
                   status='completed', conclusion='success', id=11, run_attempt=2, display_title=f'Design #42 {version}')
        art = dict(name='design-11-2', expired=False, size_in_bytes=10, id=1, digest='sha256:'+'0'*64)
        api = Mock(return_value={'total_count':1, 'artifacts':[art]})
        with patch.object(design,'archive',return_value=b'wrong data'), self.assertRaisesRegex(design.GateError,'digest'):
            design.run_result(api, run, '42', version, sha)
        self.assertIn('/runs/11/artifacts?name=design-11-2', api.call_args.args[1])

    def test_github_token_not_forwarded_to_signed_download(self):
        from io import BytesIO
        from urllib.error import HTTPError
        opener = Mock()
        link = 'https://storage.example/receipt'
        opener.open.side_effect = [HTTPError('https://api.github.com',302,'found',{'Location':link},None), BytesIO(b'zip')]
        with patch.dict('os.environ', GH_TOKEN='test-token'), patch.object(design.request, 'build_opener', return_value=opener):
            self.assertEqual(design.archive(7), b'zip')
        first, second = opener.open.call_args_list
        self.assertEqual(first.args[0].get_header('Authorization'),'Bearer test-token')
        self.assertEqual(second.args,(link,))
