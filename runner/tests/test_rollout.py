import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

RUNNER = Path(__file__).resolve().parents[1]
NAME = 'fabric-board-watchdog'


class Rollout(unittest.TestCase):
    def test_root_cli_refuses_before_creating_tick_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            probe = "import runpy, os; os.geteuid=lambda:0; runpy.run_module('watchdog', run_name='__main__')"
            proc = subprocess.run([sys.executable, '-c', probe], cwd=RUNNER,
                                  env={'TICK_LOCK': tmp+'/lock', 'RESUME_STATE': tmp+'/state'},
                                  capture_output=True, text=True)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn('10000', proc.stderr)
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_registration_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp)/'jobs.json'
            for contents in ('{', '{"jobs":[]}', json.dumps({'jobs': [dict(id='collision', name=NAME, script='other.py')]})):
                store.write_text(contents)
                result = subprocess.run([sys.executable, RUNNER/'register_watchdog.py', store],
                                        env={'PATH': tmp}, capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(store.read_text(), contents)

    def test_legacy_migration_refuses_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/'scripts').symlink_to(root.parent, target_is_directory=True)
            result = subprocess.run([sys.executable, '-I', RUNNER/'legacy_ownership.py', root], capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('scripts', result.stderr)

    def test_repeated_registration_preserves_one_enabled_and_unrelated(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            job = dict(name=NAME, script='watchdog.py', no_agent=True, enabled=True,
                       deliver='local', schedule=dict(kind='cron', expr='*/3 * * * *'))
            jobs = [dict(job, id=str(i)) for i in range(7)]
            jobs += [dict(job, name='other', id='other')]
            store = data/'jobs.json'
            store.write_text(json.dumps({'jobs': jobs}))
            cli = data/'hermes'
            cli.write_text(f'''#!{sys.executable}
import json, sys
from pathlib import Path
p = Path({str(store)!r}); d = json.loads(p.read_text())
assert sys.argv[1:3] == ['cron', 'pause']
next(j for j in d['jobs'] if j['id'] == sys.argv[3])['enabled'] = False
p.write_text(json.dumps(d))
''')
            cli.chmod(0o755)
            for _ in range(2):
                result = subprocess.run([sys.executable, RUNNER/'register_watchdog.py', store],
                                        env={'PATH': tmp}, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual([j['id'] for j in json.loads(store.read_text())['jobs'] if j['enabled']], ['0', 'other'])
