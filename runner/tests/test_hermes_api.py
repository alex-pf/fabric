import io
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hosted_design
from design import receipt, GateError


class Transport:
    def __init__(self):
        self.calls = []
        self.terminal = {}
        self.tools = [{'enabled': False}]
        self.runtime = {'provider': 'openai-codex', 'model': 'test-model'}

    def open(self, req, timeout):
        self.calls.append(req)
        rid = 'run_' + '1' * 32
        response = {
            '/v1/toolsets': {'object': 'list', 'platform': 'api_server', 'data': self.tools},
            '/v1/runs': {'run_id': rid},
            '/v1/runs/' + rid: {'object': 'hermes.run', 'run_id': rid, 'status': 'completed',
                'output': 'design', 'usage': {'input_tokens': 3, 'output_tokens': 2, 'total_tokens': 5},
                'runtime': self.runtime, **self.terminal},
        }[req.selector]
        return io.BytesIO(json.dumps(response).encode())


class HermesDesign(unittest.TestCase):
    profile = dict(api='hermes-api', model='test-model', max_completion_tokens=200, base_url='')

    def generate(self, t):
        with patch.dict(os.environ, {'HERMES_API_TOKEN': 'test-only', 'HERMES_API_URL': 'https://example.test'}, clear=True), patch('urllib.request.build_opener', return_value=t):
            return hosted_design.generate('skill', {'public': 'issue'}, self.profile)

    def test_isolated_design_run_and_receipt(self):
        t = Transport()
        result = self.generate(t)
        self.assertEqual(receipt(result, {}, self.profile)[-1], 'design')
        payload = json.loads(t.calls[1].data)
        self.assertEqual(set(payload), {'input', 'instructions', 'provider', 'model'})
        self.assertEqual(json.loads(payload['input']), {'public': 'issue'})
        self.assertEqual(t.calls[1].get_header('Authorization'), 'Bearer test-only')

    def test_rejects_enabled_tools_before_submission(self):
        t = Transport()
        t.tools[0]['enabled'] = True
        with self.assertRaises(GateError):
            self.generate(t)
        self.assertEqual(len(t.calls), 1)

    def test_incomplete_or_inconsistent_terminal_state_is_rejected(self):
        for fields in [{'status': 'failed'}, {'status': 'cancelled'}, {'partial': True}, {'interrupted': True},
                       {'completed': False}, {'run_id': 'wrong'}, {'runtime': {'provider': 'openai-codex', 'model': 'wrong'}}]:
            with self.subTest(fields=fields), self.assertRaises(GateError):
                t = Transport()
                t.terminal = fields
                self.generate(t)

    def test_fallback_is_not_a_codex_receipt(self):
        t = Transport()
        t.runtime['provider'] = 'other'
        with self.assertRaises(GateError):
            self.generate(t)

class ProductConfig(unittest.TestCase):
    def test_select_stages_independently_and_reject_unsafe_paths(self):
        import fabric_config as fc
        data: dict = dict(version=1, board='PVT_abcd', stages=['develop'], humans=['owner'], checks=['true'],
                    engine=dict(name='hermes-api', model='dev-model', files=['lib/file.dart']),
                    design=dict(api='hermes-api', model='design-model'))
        cfg = fc.parse(data)
        self.assertEqual(cfg.engine.files, ('lib/file.dart',))
        self.assertEqual(cfg.design['model'], 'design-model')
        for path in ['../bad.py', 'lib/.git/config', '.github/x.yml', 'lib/../AGENTS.md']:
            data['engine']['files'] = [path]
            with self.assertRaises(fc.ConfigError):
                fc.parse(data)
        data['engine']['files'] = ['lib/file.dart']
        data['design']['base_url'] = 'https://other.example'
        with self.assertRaises(fc.ConfigError):
            fc.parse(data)

class Proposal(unittest.TestCase):
    def setUp(self):
        import subprocess
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        self.git = lambda *args: subprocess.check_output(['git', *args], cwd=self.repo, text=True).strip()
        self.git('init', '-q'); self.git('config', 'user.name', 'test'); self.git('config', 'user.email', 'test@example.org')
        (self.repo / 'lib').mkdir()
        (self.repo / 'lib/a.dart').write_text('before\n')
        (self.repo / 'lib/link.dart').symlink_to('/etc/hostname')
        self.git('add', '.'); self.git('commit', '-qm', 'base')
        self.sha = self.git('rev-parse', 'HEAD')

    def test_exact_parent_and_only_requested_regular_blobs(self):
        import remote_develop as dev
        files = ['lib/a.dart']
        ctx = dev.sources(self.repo, self.sha, files)
        self.assertEqual(ctx, {'lib/a.dart': 'before\n'})
        proposal = {'base_sha': self.sha, 'replace': {'lib/a.dart': 'after\n'}}
        head = dev.commit_proposal(self.repo, self.sha, files, proposal)
        self.assertEqual(self.git('rev-parse', head+'^'), self.sha)
        self.assertEqual(self.git('show', head+':lib/a.dart'), 'after')
        self.assertEqual(self.git('diff', '--name-only', self.sha, head), files[0])

    def test_rejects_stale_sha_unlisted_path_and_symlink(self):
        import remote_develop as dev
        for base, path in [('0'*40, 'lib/a.dart'), (self.sha, '.git/config'), (self.sha, 'lib/link.dart')]:
            with self.subTest(path=path), self.assertRaises(GateError):
                dev.commit_proposal(self.repo, self.sha, ['lib/a.dart'], {'base_sha': base, 'replace': {path: 'x'}})
        with self.assertRaises(GateError):
            dev.sources(self.repo, self.sha, ['lib/link.dart'])


    def test_artifact_roundtrip_checks_exact_trusted_commit(self):
        import remote_develop as dev
        import fabric_config as fc
        out = self.repo.parent / (self.repo.name + '-out')
        import shutil
        self.addCleanup(shutil.rmtree, out, True)
        cfg = fc.Engine('hermes-api', 'dev-model', files=('lib/a.dart',))
        proposal = json.dumps({'base_sha': self.sha, 'replace': {'lib/a.dart': 'candidate\n'}})
        head = dev.bundle(self.repo, out, self.sha, cfg, 7, proposal, 'run_'+'a'*32)
        self.git('checkout', '-qf', '--detach', self.sha)
        dev.checkout_checked(self.repo, out, self.sha, head)
        self.assertEqual(self.git('rev-parse', 'HEAD'), head)
        self.assertEqual((self.repo / 'lib/a.dart').read_text(), 'candidate\n')
        with self.assertRaises(GateError):
            dev.checkout_checked(self.repo, out, self.sha, 'f'*40)

    def test_command_pipeline(self):
        import remote_develop as dev
        from unittest.mock import Mock
        config = ('version: 1\nboard: PVT_abcd\nengine: {name: hermes-api, model: test-model, files: [lib/a.dart]}\n'
                  'stages: [develop]\nhumans: [owner]\nchecks: ["test -f lib/a.dart"]\n')
        (self.repo / '.fabric.yaml').write_text(config)
        self.git('add', '.fabric.yaml'); self.git('commit', '-qm', 'config')
        sha = self.git('rev-parse', 'HEAD')
        gh = Mock()
        gh.rest.side_effect = [{'visibility': 'public', 'default_branch': 'main'}, {'object': {'sha': sha}},
                               {'number': 7, 'user': {'login':'owner'}, 'title': 'Task', 'body': 'public issue', 'node_id': 'X', 'state': 'open'}]
        gh.paged.return_value = []
        env = dict(GITHUB_REPOSITORY='a/b', GITHUB_SHA=sha, GITHUB_REF='refs/heads/main',
                   GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_RUN_ATTEMPT='1', RUNNER_TEMP=str(self.repo),
                   GH_TOKEN='fixture', ISSUE='7', GITHUB_OUTPUT=str(self.repo/'outputs'))
        with patch.dict(os.environ, env, clear=True), patch.object(dev, 'GitHub', return_value=gh):
            dev.command('prepare', self.repo)
            with patch.object(dev.hermes_api, 'run', return_value=dict(generation='run_'+'a'*32,
                    doc=json.dumps({'base_sha': sha, 'replace': {'lib/a.dart': 'candidate'}}))) as call:
                dev.command('infer', self.repo)
                context = json.loads(call.call_args.args[-1])
                self.assertEqual(context['files'], {'lib/a.dart': 'before\n'})
                self.assertEqual(context['base_sha'], sha)
                self.assertEqual(context['issue']['body'], 'public issue')
            dev.command('bundle', self.repo)
            head = (self.repo/'outputs').read_text().strip().split('=')[1]
            self.git('checkout', '-qf', '--detach', sha)
            with patch.dict(os.environ, {'HEAD_SHA': head}):
                dev.command('checkout', self.repo)
                self.assertEqual(dev.command('check', self.repo), 0)
        self.assertEqual(self.git('rev-parse', 'HEAD'), head)


class Routing(unittest.TestCase):
    def test_only_proposer_has_hermes_key_and_publish_depends_on_green_checks(self):
        import yaml
        root = Path(__file__).resolve().parents[2]
        jobs = yaml.safe_load((root / '.github/workflows/agent.yml').read_text())['jobs']
        self.assertIn("remote != 'true'", jobs['agent']['if'])
        self.assertIn("remote != 'true'", jobs['publish']['if'])
        self.assertEqual(jobs['remote-publish']['needs'], ['remote-propose', 'remote-check'])
        self.assertNotIn('environment', jobs['remote-check'])
        for name in ['remote-propose', 'remote-check', 'remote-publish']:
            steps = jobs[name]['steps']
            paid = [step for step in steps if 'secrets.HERMES_API_TOKEN' in str(step)]
            self.assertEqual(len(paid), int(name == 'remote-propose'))
            if paid:
                self.assertEqual(paid[0]['run'], 'python3 -Es fabric/runner/remote_develop.py infer')
            if name != 'remote-publish':
                self.assertNotIn('secrets.FABRIC_BOT_TOKEN', str(steps))
        self.assertNotIn('secrets.', str(jobs['remote-check']))
        for name in ['remote-check', 'remote-publish']:
            steps = jobs[name]['steps']
            download = next(i for i, step in enumerate(steps) if 'artifact-ids' in step.get('with', {}))
            self.assertIn('^[1-9][0-9]*$', steps[download-1].get('run', ''))

class Compatibility(unittest.TestCase):
    def test_exact_legacy_template_remains_valid_only_for_legacy_api(self):
        import base64
        import design
        template = (design.ROOT / 'templates/g1/fabric-design.yml').read_bytes()
        legacy = b''.join(line for line in template.splitlines(keepends=True)
                          if b'HERMES_API_' not in line and b'CLAUDE_CODE_OAUTH_TOKEN' not in line
                          and b'GIGACHAT_API_KEY' not in line
                          and b'Claude Code' not in line and b'claude-code' not in line)
        legacy = legacy.replace(b'timeout-minutes: 30', b'timeout-minutes: 15')
        content = base64.b64encode(legacy.replace(b'FABRIC_COMMIT_SHA', b'a'*40)).decode()
        api = lambda *args: dict(type='file', encoding='base64', content=content)
        design.verify_workflow(api, 'b'*40)
        with self.assertRaises(GateError):
            design.verify_workflow(api, 'b'*40, current=True)
        self.assertIn('Hermes', design.provider_label({'api': 'hermes-api', 'base_url': ''}))
