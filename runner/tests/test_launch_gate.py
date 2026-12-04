import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


CLI = Path(__file__).resolve().parents[1] / 'launch_gate.py'


def sample():
    """Вымышленный пакет только для проверки валидатора, не свидетельство запуска."""
    repo = 'sample-org/product'
    channel = 'c' * 26
    def post(n):
        return 'https://mm.example.test/team/pl/' + f'{n:026d}'
    flows = {}
    for i, entry in enumerate(('chat', 'board'), 1):
        issue = f'https://github.com/{repo}/issues/{i}'
        pr = f'https://github.com/{repo}/pull/{10+i}'
        flows[entry] = dict(issue=issue, pr=pr, intake=post(i) if entry == 'chat' else issue,
                            backlog=post(30+i), human_todo=post(40+i), returned=post(10+i))
    thread = '0' * 25 + '3'
    followup = [dict(kind=kind, actor=actor, thread=thread, channel=channel,
                     issue=flows['chat']['issue'], ref=post(n), at=f'2026-01-01T10:0{n}:00Z')
                for n, (kind, actor) in enumerate((('question', 'dev'), ('answer', 'client'),
                                                   ('ack', 'dev'), ('resume', 'dev')), 3)]
    version = 'a' * 40
    checks = ('customer_issue', 'developer_issue', 'developer_card', 'developer_branch',
              'developer_pr', 'channel_membership', 'version_update', 'control_unchanged', 'handoff')
    return dict(mode='synthetic', repo=repo, board='https://github.com/users/sample-org/projects/1',
                channel=channel, mm_team='https://mm.example.test/team', customer='client',
                developer='dev', flows=flows, followup=followup,
                evidence={k:post(100+i) for i,k in enumerate(checks)},
                approved=version, running=version, previous='b'*40,
                skills=dict(control_repo='sample-org/other', common=['shared'], local=['product-only'],
                            control_local=['other-only'], before=['product-only'],
                            selected=['product-only','shared'], control=['other-only','shared'],
                            returned=['shared','product-only'], trace=post(99)))


class LaunchGateTest(unittest.TestCase):
    def checked(self, data):
        return self.run_gate(data, hashlib.sha256(json.dumps(data).encode()).hexdigest())

    def live_shape(self):
        data = sample()
        data['mode'] = 'live'  # Только имитация входа валидатора в закрытом временном каталоге.
        return data

    def test_complete_attested_shape(self):
        self.assertEqual(self.checked(self.live_shape()).returncode, 0)

    def test_synthetic_is_never_accepted(self):
        self.assertIn('BLOCKED', self.checked(sample()).stdout)

    def test_no_independent_review(self):
        self.assertIn('BLOCKED', self.run_gate(self.live_shape()).stdout)
        self.assertIn('BLOCKED', self.run_gate(self.live_shape(), '0'*64).stdout)

    def test_every_required_record_is_checked(self):
        edits = [(['mode'], 'pilot'), (['repo'], 'other/p'), (['channel'], ''),
                 (['developer'], 'client'), (['flows','board','issue'], sample()['flows']['chat']['issue']),
                 (['flows','chat','intake'], 'unverified'), (['flows','board','returned'], ''),
                 (['followup',1,'thread'], 'x'*26), (['followup',2,'actor'], 'pm'),
                 (['followup',3,'issue'], sample()['flows']['board']['issue']),
                 (['followup',3,'at'], sample()['followup'][0]['at']),
                 (['followup',1,'ref'], sample()['followup'][0]['ref']),
                 (['running'], 'b'*40), (['skills','control'], ['shared','product-only']),
                 (['skills','before'], []), (['skills','returned'], []),
                 (['evidence','developer_card'], None)]
        for path, replacement in edits:
            with self.subTest(path=path):
                data = self.live_shape()
                parent = data
                for key in path[:-1]:
                    parent = parent[key]
                parent[path[-1]] = replacement
                result = self.checked(data)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('BLOCKED', result.stdout)

    def run_gate(self, data, digest=None):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'bundle.json'
            path.write_text(json.dumps(data))
            args = [sys.executable, str(CLI), str(path)]
            if digest is not None:
                args += ['--reviewed-sha256', digest]
            return subprocess.run(args, capture_output=True, text=True)

    def test_empty_bundle_is_blocked(self):
        result = self.run_gate({})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('BLOCKED', result.stdout)
