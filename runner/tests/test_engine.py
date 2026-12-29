import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import engine  # noqa: E402
import fabric_config  # noqa: E402

REPO_ENGINES = engine.ENGINES


def config(name='fake', **limits):
    return fabric_config.parse({
        'version': 1, 'board': 'PVT_test1234', 'engine': {'name': name, 'model': 'm-1', 'provider': 'p'},
        'stages': ['develop'], 'checks': ['true'], 'humans': ['alex-pf'], 'limits': limits,
    }, REPO_ENGINES)


class EngineRun(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.work = Path(self.tmp.name) / 'work'
        self.work.mkdir()
        subprocess.run(['git', 'init', '-q', str(self.work)], check=True)
        self.env = {'PATH': os.environ['PATH'], 'HOME': self.tmp.name,
                    'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@e', 'GIT_COMMITTER_NAME': 't',
                    'GIT_COMMITTER_EMAIL': 't@e'}

    def tearDown(self):
        self.tmp.cleanup()

    def run_fake(self, cfg=None, **scenario):
        env = dict(self.env, **{k: str(v) for k, v in scenario.items()})
        out = io.StringIO()
        result = engine.run(cfg or config(), 'implement #1', self.work, env=env, stream=out)
        return result, out.getvalue()

    def test_done_and_outputs(self):
        result, log = self.run_fake(FABRIC_FAKE_FILE='lib/a.txt', FABRIC_FAKE_OUTPUT='working')
        self.assertEqual((result.status, result.exit_code), (engine.DONE, 0))
        self.assertIn('working', log)
        self.assertIn('implement #1', (self.work / 'lib/a.txt').read_text())
        self.assertEqual(json.loads((self.work / '.fabric-out/result.json').read_text()), {'status': 'done'})

    def test_exit_codes(self):
        for code, status in ((75, engine.QUOTA), (124, engine.TIMEOUT), (1, engine.ERROR), (2, engine.ERROR)):
            with self.subTest(code=code):
                result, _ = self.run_fake(FABRIC_FAKE_EXIT=code)
                self.assertEqual((result.status, result.exit_code), (status, code))

    def test_quota_marker_in_log(self):
        result, _ = self.run_fake(FABRIC_FAKE_EXIT=1, FABRIC_FAKE_OUTPUT='Error code: 429 - usage limit reached')
        self.assertEqual(result.status, engine.QUOTA)

    def test_marker_does_not_override_success(self):
        result, _ = self.run_fake(FABRIC_FAKE_OUTPUT='handled rate limit, retried')
        self.assertEqual(result.status, engine.DONE)

    def test_timeout_kills_engine(self):
        env = dict(self.env, FABRIC_FAKE_SLEEP='30')
        with mock.patch.object(engine, 'GRACE_SEC', 0):
            start = time.monotonic()
            result = engine.run(config(), 'p', self.work, env=env, timeout_sec=1)
        self.assertEqual(result.status, engine.TIMEOUT)
        self.assertLess(time.monotonic() - start, 15)

    def test_secrets_masked_and_github_tokens_not_passed(self):
        dump = Path(self.tmp.name) / 'env.txt'
        secret, bot = 'sk-live-secret-123456', 'gho_bot_token_abcdef'
        result, log = self.run_fake(LLM_API_KEY=secret, FABRIC_BOT_TOKEN=bot, GH_TOKEN=bot, GITHUB_TOKEN=bot,
                                    DASHBOARD_TOKEN=bot,
                                    FABRIC_FAKE_ENV_DUMP=dump, FABRIC_FAKE_EXIT=1,
                                    FABRIC_FAKE_OUTPUT=f'key={secret} token={bot}')
        names = set(dump.read_text().split())
        self.assertNotIn('DASHBOARD_TOKEN', names)
        self.assertIn('LLM_API_KEY', names)  # ключ провайдера — адаптеру
        self.assertTrue(names.isdisjoint(engine.FORBIDDEN_ENV), names & set(engine.FORBIDDEN_ENV))
        for text in (log, result.log_tail):
            self.assertNotIn(secret, text)
            self.assertNotIn(bot, text)
            self.assertIn('key=*** token=***', text)

    def test_contract_env(self):
        dump = Path(self.tmp.name) / 'env.txt'
        self.run_fake(FABRIC_FAKE_ENV_DUMP=dump)
        names = set(dump.read_text().split())
        for name in ('FABRIC_PROMPT_FILE', 'FABRIC_WORKDIR', 'FABRIC_MODEL', 'FABRIC_PROVIDER',
                     'FABRIC_REASONING', 'FABRIC_TIMEOUT_SEC'):
            self.assertIn(name, names)

    def test_adapter_only_receives_own_login_and_no_actions_command_files(self):
        names = ('GITHUB_ENV', 'GITHUB_OUTPUT', 'GITHUB_PATH', 'GITHUB_STATE', 'GITHUB_STEP_SUMMARY')
        env = dict.fromkeys(names, 'fixture')
        env.update(CODEX_AUTH_JSON='fixture-json', LLM_API_KEY='fixture-key')
        for adapter, allowed in [('hermes', 'LLM_API_KEY'), ('codex', 'CODEX_AUTH_JSON')]:
            with self.subTest(adapter=adapter):
                actual = engine.engine_env(config(adapter), self.work/'prompt', self.work, 1, env)
                self.assertEqual(set(actual) & set(env), {allowed})

    def test_missing_adapter(self):
        result = engine.run(config(), 'p', self.work, env=self.env, engines_dir=Path(self.tmp.name))
        self.assertEqual((result.status, result.exit_code), (engine.ERROR, 127))

    def test_prompt_file_private_and_removed(self):
        seen = Path(self.tmp.name) / 'seen'
        engines = Path(self.tmp.name) / 'engines'
        (engines / 'probe').mkdir(parents=True)
        (engines / 'probe' / 'run.sh').write_text(
            f'stat -c %a "$FABRIC_PROMPT_FILE" > {seen}; echo "$FABRIC_PROMPT_FILE" >> {seen}\n')
        cfg = fabric_config.parse({'version': 1, 'board': 'PVT_test1234', 'engine': {'name': 'probe', 'model': 'x'},
                                   'stages': ['develop'], 'checks': ['true'], 'humans': ['a']}, engines)
        self.assertEqual(engine.run(cfg, 'p', self.work, env=self.env, engines_dir=engines).status, engine.DONE)
        mode, path = seen.read_text().split()
        self.assertEqual(mode, '600')
        self.assertFalse(Path(path).exists())


class Adapters(unittest.TestCase):
    """Адаптеры реальных движков: контракт без живого CLI и ключей."""

    def test_every_engine_has_contract_files(self):
        for d in REPO_ENGINES.iterdir():
            if d.is_dir():
                for name in ('install.sh', 'run.sh', 'README.md'):
                    self.assertTrue((d / name).is_file(), f'{d.name}/{name}')

    def test_hermes_rejects_unknown_provider_without_cli(self):
        env = {'PATH': '/usr/bin:/bin', 'FABRIC_PROMPT_FILE': '/dev/null', 'FABRIC_WORKDIR': '/tmp',
               'FABRIC_MODEL': 'm', 'FABRIC_TIMEOUT_SEC': '10', 'FABRIC_PROVIDER': 'nope'}
        proc = subprocess.run(['bash', str(REPO_ENGINES / 'hermes/run.sh')], env=env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("провайдер 'nope' не поддержан", proc.stderr)

    def test_adapters_pass_key_via_env_not_argv(self):
        """Подменяем CLI заглушкой и проверяем, что ключ не в аргументах, а в env провайдера."""
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp) / 'bin'
            bin_dir.mkdir()
            record = Path(tmp) / 'record'
            for cli in ('hermes', 'codex'):
                (bin_dir / cli).write_text(
                    f'#!/bin/bash\nif [ "$1" = login ] || [ "$1" = auth ]; then echo "args: $*" >> {record}; '
                    f'echo "stdin=$(cat)" >> {record}; exit 0; fi\n'
                    f'echo "args: $*" >> {record}; echo "env-key=${{LLM_API_KEY:-}}" >> {record}\n')
                (bin_dir / cli).chmod(0o755)
            prompt = Path(tmp) / 'p.md'
            prompt.write_text('hello')
            base = {'PATH': f'{bin_dir}:/usr/bin:/bin', 'FABRIC_PROMPT_FILE': str(prompt), 'FABRIC_WORKDIR': tmp,
                    'FABRIC_MODEL': 'demo-k2', 'FABRIC_TIMEOUT_SEC': '30', 'LLM_API_KEY': 'sk-secret-xyz',
                    'LLM_BASE_URL': 'https://api.example.com/coding',
                    'RUNNER_TEMP': tmp}
            for cli, extra in (('hermes', {'FABRIC_PROVIDER': 'openrouter'}), ('codex', {})):
                with self.subTest(cli=cli):
                    record.write_text('')
                    proc = subprocess.run(['bash', str(REPO_ENGINES / cli / 'run.sh')], env=dict(base, **extra),
                                          capture_output=True, text=True)
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    lines = record.read_text().splitlines()
                    for line in lines:
                        if line.startswith('args:'):
                            self.assertNotIn('sk-secret-xyz', line)
                    self.assertIn('stdin=sk-secret-xyz', lines)   # ключ уходит в CLI только через stdin
                    self.assertIn('env-key=', lines)              # и не остаётся в env агента
                    run_args = [line for line in lines if line.startswith('args:') and 'demo-k2' in line]
                    self.assertEqual(len(run_args), 1)
                    if cli == 'hermes':
                        self.assertIn('auth add openrouter --type api-key', lines[0])
                        self.assertIn('--provider openrouter', run_args[0])
                        self.assertIn('--base-url https://api.example.com/coding', run_args[0])


if __name__ == '__main__':
    unittest.main()
