import base64
import io
from pathlib import Path
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import install_product as ip  # noqa: E402
from github_api import GitHubError  # noqa: E402

REPO = 'alex-pf/g1'
SHA = 'a' * 40
OLD = 'b' * 40


class FakeGitHub:
    def __init__(self, files=None, sha_status='behind'):
        self.files = dict(files or {})
        self.sha_status = sha_status
        self.commits, self.refs, self.prs = [], {}, []

    def rest(self, method, path, payload=None):
        if path.startswith(f'/repos/{ip.FABRIC_REPO}/compare/'):
            if self.sha_status is None:
                raise GitHubError(404, 'Not Found')
            return {'status': self.sha_status}
        if method == 'GET' and path.startswith(f'/repos/{REPO}/contents/'):
            name = path.split('/contents/', 1)[1].split('?')[0]
            if name not in self.files:
                raise GitHubError(404, 'Not Found')
            return {'content': base64.b64encode(self.files[name].encode()).decode()}
        if method == 'GET' and path.endswith('/git/ref/heads/main'):
            return {'object': {'sha': 'main-sha'}}
        if method == 'GET' and '/git/commits/' in path:
            return {'tree': {'sha': 'tree-main'}}
        if method == 'POST' and path.endswith('/git/trees'):
            self.tree = payload
            return {'sha': 'tree-new'}
        if method == 'POST' and path.endswith('/git/commits'):
            self.commits.append(payload)
            return {'sha': f'commit-{len(self.commits)}'}
        if method == 'POST' and path.endswith('/git/refs'):
            if payload['ref'] in self.refs:
                raise GitHubError(422, 'Reference already exists')
            self.refs[payload['ref']] = payload['sha']
            return {}
        if method == 'PATCH' and '/git/refs/' in path:
            self.refs['refs/' + path.split('/git/refs/', 1)[1]] = payload['sha']
            return {}
        if method == 'GET' and '/pulls?state=open' in path:
            return [p for p in self.prs if path.endswith(':' + p['head'])]
        if method == 'POST' and path.endswith('/pulls'):
            pr = dict(payload, number=len(self.prs) + 1, html_url='https://example.test/pr')
            self.prs.append(pr)
            return pr
        if method == 'PATCH' and '/pulls/' in path:
            pr = self.prs[int(path.rsplit('/', 1)[1]) - 1]
            pr.update(payload)
            return pr
        raise AssertionError(f'{method} {path}')

    def written(self):
        return {e['path']: e['content'] for e in self.tree['tree']}


CONFIG_ARGS = ['--board', 'PVT_kwHOAFFxns4BtBKi', '--engine', 'hermes', '--provider', 'kimi-coding',
               '--model', 'kimi-k2-thinking']


def run(gh, *argv):
    out = io.StringIO()
    with redirect_stdout(out):
        code = ip.main(['--repo', REPO, '--fabric-sha', SHA, *argv], gh=gh)
    return code, out.getvalue()


class Install(unittest.TestCase):
    def test_fresh_product_gets_wrappers_config_and_agents(self):
        gh = FakeGitHub()
        code, out = run(gh, *CONFIG_ARGS)
        self.assertEqual(code, 0, out)
        files = gh.written()
        self.assertEqual(set(files), {'.github/workflows/fabric-dispatch.yml', '.github/workflows/fabric-agent.yml',
                                      '.fabric.yaml', 'AGENTS.md'})
        for wrapper in ('fabric-dispatch.yml', 'fabric-agent.yml'):
            text = files[f'.github/workflows/{wrapper}']
            self.assertEqual(text.count(SHA), 2)  # uses@SHA и fabric_ref: SHA
            self.assertNotIn('FABRIC_COMMIT_SHA', text)
        self.assertIn('model: kimi-k2-thinking', files['.fabric.yaml'])
        self.assertEqual(gh.refs, {f'refs/heads/fabric/install-{SHA[:8]}': 'commit-1'})
        pr, = gh.prs
        self.assertIn('FABRIC_BOT_TOKEN', pr['body'])

    def test_idempotent(self):
        files = {f'.github/workflows/{w}': ip.render_wrapper(w, SHA) for w in ('fabric-dispatch.yml', 'fabric-agent.yml')}
        files.update({'.fabric.yaml': 'custom', 'AGENTS.md': 'custom'})
        gh = FakeGitHub(files)
        code, out = run(gh)
        self.assertEqual(code, 0)
        self.assertIn('изменений нет', out)
        self.assertEqual((gh.commits, gh.prs), ([], []))

    def test_upgrade_changes_only_pin_and_keeps_product_files(self):
        files = {f'.github/workflows/{w}': ip.render_wrapper(w, OLD) for w in ('fabric-dispatch.yml', 'fabric-agent.yml')}
        files.update({'.fabric.yaml': 'product owned', 'AGENTS.md': 'product owned'})
        gh = FakeGitHub(files)
        self.assertEqual(run(gh)[0], 0)
        self.assertEqual(set(gh.written()), {'.github/workflows/fabric-dispatch.yml', '.github/workflows/fabric-agent.yml'})

    def test_design_stage_gets_design_workflow_on_same_pin(self):
        gh = FakeGitHub({'.fabric.yaml': 'stages: [design, develop]\n', 'AGENTS.md': 'x'})
        self.assertEqual(run(gh)[0], 0)
        text = gh.written()['.github/workflows/fabric-design.yml']
        self.assertIn(f'ref: {SHA}', text)
        self.assertIn('LLM_API_KEY', text)

    def test_fresh_delivery_installs_design_at_same_pin(self):
        gh = FakeGitHub()
        path = ip.TEMPLATES.parent / 'g1/fabric.yaml'
        self.assertEqual(run(gh, '--fabric-yaml', str(path))[0], 0)
        self.assertIn(f'ref: {SHA}', gh.written()['.github/workflows/fabric-design.yml'])

    def test_check_mode(self):
        gh = FakeGitHub({'.fabric.yaml': 'x', 'AGENTS.md': 'x'})
        code, _ = run(gh, '--check')
        self.assertEqual(code, 1)
        self.assertEqual(gh.commits, [])

    def test_existing_branch_and_pr_are_updated(self):
        gh = FakeGitHub({'.fabric.yaml': 'x', 'AGENTS.md': 'x'})
        run(gh)
        gh.files['AGENTS.md'] = 'x'
        self.assertEqual(run(gh)[0], 0)
        self.assertEqual(len(gh.prs), 1)
        self.assertEqual(gh.refs[f'refs/heads/fabric/install-{SHA[:8]}'], 'commit-2')

    def test_product_files_from_arguments(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / 'f.yaml'
            cfg.write_text('version: 1\nboard: PVT_abcd1234\nengine: {name: fake, model: m}\n'
                           'stages: [develop]\nchecks: ["true"]\nhumans: [alex-pf]\n')
            agents = Path(tmp) / 'a.md'
            agents.write_text('# G1\n')
            gh = FakeGitHub()
            self.assertEqual(run(gh, '--fabric-yaml', str(cfg), '--agents-md', str(agents))[0], 0)
            self.assertEqual(gh.written()['AGENTS.md'], '# G1\n')

    def test_rejects_invalid_config_and_unknown_sha(self):
        self.assertEqual(run(FakeGitHub())[0], 2)  # нет .fabric.yaml и нет аргументов
        self.assertEqual(run(FakeGitHub(), *CONFIG_ARGS[:-2])[0], 2)
        self.assertEqual(run(FakeGitHub(sha_status=None), *CONFIG_ARGS)[0], 2)
        self.assertEqual(run(FakeGitHub(sha_status='ahead'), *CONFIG_ARGS)[0], 2)  # не в main fabric
        code = ip.main(['--repo', REPO, '--fabric-sha', 'abc'], gh=FakeGitHub())
        self.assertEqual(code, 2)


if __name__ == '__main__':
    unittest.main()
