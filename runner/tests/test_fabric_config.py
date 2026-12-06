import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import fabric_config as fc  # noqa: E402

CLI = Path(fc.__file__)

VALID = """\
version: 1
board: PVT_kwHOAFFxns4BtBKi
engine:
  name: fake
  provider: kimi-coding
  model: kimi-k2-thinking
stages: [design, develop]
setup:
  - echo setup
checks:
  - flutter analyze
  - flutter test
humans: [alex-pf]
limits:
  timeout_minutes: 45
  fix_rounds: 0
"""


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.engines = self.root / 'engines'
        (self.engines / 'fake').mkdir(parents=True)
        (self.engines / 'fake' / 'run.sh').write_text('#!/bin/sh\n')
        import yaml
        self.data = yaml.safe_load(VALID)

    def tearDown(self):
        self.tmp.cleanup()

    def parse(self, data):
        return fc.parse(data, self.engines)

    def assertRejected(self, data, fragment):
        with self.assertRaises(fc.ConfigError) as ctx:
            self.parse(data)
        self.assertIn(fragment, str(ctx.exception))


class ValidConfig(Base):
    def test_full_example(self):
        cfg = self.parse(self.data)
        self.assertEqual(cfg.engine, fc.Engine(name='fake', model='kimi-k2-thinking', provider='kimi-coding'))
        self.assertEqual(cfg.stages, ('design', 'develop'))
        self.assertEqual(cfg.checks, ('flutter analyze', 'flutter test'))
        self.assertEqual(cfg.humans, ('alex-pf',))
        self.assertEqual(cfg.limits['timeout_minutes'], 45)
        self.assertEqual(cfg.limits['fix_rounds'], 0)
        self.assertEqual(cfg.job_timeout_minutes, 45 + fc.JOB_MARGIN_MINUTES)

    def test_defaults(self):
        del self.data['limits'], self.data['setup'], self.data['engine']['provider']
        cfg = self.parse(self.data)
        self.assertEqual(cfg.limits, fc.LIMIT_DEFAULTS)
        self.assertEqual(cfg.setup, ())
        self.assertEqual(cfg.engine.provider, '')
        self.assertEqual(cfg.engine.reasoning, '')

    def test_load_from_file(self):
        path = self.root / '.fabric.yaml'
        path.write_text(VALID)
        self.assertEqual(fc.load(path, self.engines).board, 'PVT_kwHOAFFxns4BtBKi')


class Rejections(Base):
    def test_unknown_top_key(self):
        self.data['fabric'] = 'a' * 40
        self.assertRejected(self.data, 'неизвестные ключи: fabric')

    def test_missing_key(self):
        del self.data['checks']
        self.assertRejected(self.data, 'нет обязательных ключей: checks')

    def test_version(self):
        for bad in (2, '1', True):
            data = copy.deepcopy(self.data)
            data['version'] = bad
            self.assertRejected(data, 'version')

    def test_unknown_engine(self):
        self.data['engine']['name'] = 'opencode'
        self.assertRejected(self.data, 'нет адаптера engines/opencode/run.sh')

    def test_engine_name_format(self):
        self.data['engine']['name'] = '../fake'
        self.assertRejected(self.data, 'engine.name: недопустимый формат')

    def test_unknown_engine_key(self):
        self.data['engine']['api_key'] = 'x'
        self.assertRejected(self.data, 'engine: неизвестные ключи: api_key')

    def test_wrong_types(self):
        cases = [
            (('stages',), 'develop', 'stages: ожидался список'),
            (('checks',), [], 'checks: список не может быть пустым'),
            (('checks',), ['ok', 3], 'checks[1]'),
            (('setup',), ['a\nb'], 'setup[0]'),
            (('humans',), ['bad login'], 'humans[0]: недопустимый формат'),
            (('board',), 'G1', 'board: недопустимый формат'),
            (('engine', 'model'), '', 'engine.model'),
            (('limits', 'timeout_minutes'), 0, 'limits.timeout_minutes'),
            (('limits', 'fix_rounds'), -1, 'limits.fix_rounds'),
            (('limits', 'fix_rounds'), True, 'limits.fix_rounds'),
            (('limits', 'parallel'), 2, 'limits: неизвестные ключи: parallel'),
        ]
        for keys, value, fragment in cases:
            with self.subTest(keys=keys, value=value):
                data = copy.deepcopy(self.data)
                target = data
                for k in keys[:-1]:
                    target = target[k]
                target[keys[-1]] = value
                self.assertRejected(data, fragment)

    def test_unknown_stage(self):
        self.data['stages'] = ['develop', 'deploy']
        self.assertRejected(self.data, 'неизвестные этапы: deploy')

    def test_duplicates(self):
        self.data['stages'] = ['develop', 'develop']
        self.assertRejected(self.data, 'повторяющиеся')

    def test_not_a_mapping(self):
        self.assertRejected(['version'], 'ожидался словарь')

    def test_bad_yaml_and_missing_file(self):
        path = self.root / '.fabric.yaml'
        path.write_text('version: [1\n')
        with self.assertRaisesRegex(fc.ConfigError, 'некорректный YAML'):
            fc.load(path, self.engines)
        with self.assertRaisesRegex(fc.ConfigError, 'файл не найден'):
            fc.load(self.root / 'missing.yaml', self.engines)


class DesignSection(Base):
    def test_default_and_custom(self):
        self.assertEqual(self.parse(self.data).design, fc.DESIGN_DEFAULT)
        self.data['design'] = {'api': 'anthropic-messages', 'model': 'kimi-k2-thinking',
                               'base_url': 'https://api.kimi.com/coding/', 'max_completion_tokens': 16384}
        self.assertEqual(self.parse(self.data).design['base_url'], 'https://api.kimi.com/coding')

    def test_rejections(self):
        for design, fragment in (({'api': 'x', 'model': 'm'}, 'design.api'),
                                 ({'api': 'openai-compatible', 'model': 'm'}, 'design.base_url'),
                                 ({'api': 'openai', 'model': 'm', 'base_url': 'http://insecure'}, 'design.base_url'),
                                 ({'api': 'openai', 'model': 'm', 'max_completion_tokens': 0}, 'max_completion_tokens'),
                                 ({'api': 'openai', 'model': 'm', 'key': 'secret'}, 'неизвестные ключи')):
            with self.subTest(design=design):
                data = copy.deepcopy(self.data)
                data['design'] = design
                self.assertRejected(data, fragment)


class GithubOutput(Base):
    @staticmethod
    def outputs(text):
        """Разбор формата $GITHUB_OUTPUT, как это делает runner."""
        result, lines = {}, iter(text.splitlines())
        for line in lines:
            if '<<' in line and '=' not in line.split('<<')[0]:
                key, delim = line.split('<<', 1)
                body = []
                for row in lines:
                    if row == delim:
                        break
                    body.append(row)
                result[key] = '\n'.join(body)
            else:
                key, _, value = line.partition('=')
                result[key] = value
        return result

    def test_values(self):
        out = self.outputs(fc.github_output(self.parse(self.data)))
        self.assertEqual(out['engine_name'], 'fake')
        self.assertEqual(out['engine_model'], 'kimi-k2-thinking')
        self.assertEqual(out['engine_reasoning'], '')
        self.assertEqual(out['stages'], 'design,develop')
        self.assertEqual(out['job_timeout_minutes'], str(45 + fc.JOB_MARGIN_MINUTES))
        self.assertEqual(out['fix_rounds'], '0')
        self.assertEqual(out['setup_script'], 'set -euo pipefail\necho setup')
        self.assertEqual(json.loads(out['config_json'])['checks'], ['flutter analyze', 'flutter test'])
        self.assertRegex(out['setup_hash'], '^[0-9a-f]{16}$')

    def test_cli_setup_script(self):
        path = self.root / '.fabric.yaml'
        path.write_text(VALID.replace('name: fake', 'name: hermes'))
        proc = subprocess.run([sys.executable, str(CLI), str(path), '--setup-script'], capture_output=True, text=True)
        self.assertEqual((proc.returncode, proc.stdout), (0, 'set -euo pipefail\necho setup\n'), proc.stderr)

    def test_cli_reports_errors(self):
        path = self.root / '.fabric.yaml'
        path.write_text(VALID.replace('version: 1', 'version: 2'))
        proc = subprocess.run([sys.executable, str(CLI), str(path), '--github-output'],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 1)
        self.assertIn('::error::.fabric.yaml: version', proc.stderr)
        self.assertEqual(proc.stdout, '')


if __name__ == '__main__':
    unittest.main()
