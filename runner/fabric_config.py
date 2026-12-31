#!/usr/bin/env python3
"""Контракт продукта: чтение и строгая проверка `.fabric.yaml` (ADR-0004, docs/product-contract.md).

Использование в workflow:
    python3 runner/fabric_config.py path/to/.fabric.yaml --github-output
печатает плоские значения в формате `$GITHUB_OUTPUT` (многострочные — через разделитель).
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import re
import secrets
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
ENGINES = ROOT / 'engines'
STAGES = ('design', 'test', 'develop')
LIMIT_DEFAULTS = {
    'timeout_minutes': 60,
    'fix_rounds': 2,
    'resume_cooldown_minutes': 30,
    'max_resume_attempts': 10,
    'quota_backoff_minutes': 30,
}
LIMIT_MIN = {'fix_rounds': 0}  # остальные лимиты — строго положительные
DESIGN_APIS = ('openai', 'anthropic-messages', 'openai-compatible', 'hermes-api', 'models')
REMOTE = ('hermes-api', 'models')  # отдельная джоба без checkout продукта у модели
DESIGN_DEFAULT = {'api': 'openai', 'model': 'gpt-6.2-sol', 'base_url': '', 'max_completion_tokens': 8192}
HTTPS = re.compile(r'https://[A-Za-z0-9.-]+(?::\d+)?(?:/[A-Za-z0-9._~/-]*)?')
JOB_MARGIN_MINUTES = 15  # запас джобы сверх таймаута движка: setup, проверки, публикация
NAME = re.compile(r'[a-z0-9][a-z0-9-]{0,39}')
LOGIN = re.compile(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})')
SOURCE = re.compile(r'(?:lib|src|test|tests|docs)/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+\.(?:dart|py|js|ts|tsx|md|txt)')
MASK = re.compile(r'(?:lib|src|test|tests|docs)/(?:[A-Za-z0-9_-]+/)*\*\*')
MODEL = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,99}')
BOARD = re.compile(r'PVT_[A-Za-z0-9_-]{4,64}')


class ConfigError(ValueError):
    """Понятное описание ошибки конфигурации продукта."""


@dataclasses.dataclass(frozen=True)
class Engine:
    name: str
    model: str
    provider: str = ''
    reasoning: str = ''
    files: tuple[str, ...] = ()
    lead: str = ''       # models: планирует и принимает; пусто — model
    reviewer: str = ''   # models: независимое ревью; пусто — lead


@dataclasses.dataclass(frozen=True)
class Config:
    version: int
    board: str
    engine: Engine
    stages: tuple[str, ...]
    setup: tuple[str, ...]
    checks: tuple[str, ...]
    humans: tuple[str, ...]
    limits: dict
    design: dict = dataclasses.field(default_factory=lambda: dict(DESIGN_DEFAULT))
    delivery: dict | None = None
    trusted_authors: tuple[str, ...] = ()

    @property
    def job_timeout_minutes(self) -> int:
        return self.limits['timeout_minutes'] + JOB_MARGIN_MINUTES


def is_test(path: str) -> bool:
    return path.startswith(('test/', 'tests/'))


def matches(path: str, patterns) -> bool:
    """Путь разрешён явно или маской `каталог/**`. Служебные файлы не подходят ни под одну маску."""
    if not isinstance(path, str) or len(path) > 240 or not SOURCE.fullmatch(path) or path.endswith('/AGENTS.md'):
        return False
    return any(path == p or p.endswith('/**') and path.startswith(p[:-2]) for p in patterns)


def _mapping(value, where: str, required: set[str], optional: set[str]) -> dict:
    if not isinstance(value, dict):
        raise ConfigError(f'{where}: ожидался словарь')
    keys = set(value)
    if unknown := keys - required - optional:
        raise ConfigError(f'{where}: неизвестные ключи: {", ".join(sorted(map(str, unknown)))}')
    if missing := required - keys:
        raise ConfigError(f'{where}: нет обязательных ключей: {", ".join(sorted(missing))}')
    return value


def _text(value, where: str, pattern: re.Pattern | None = None) -> str:
    if not isinstance(value, str) or not value.strip() or any(ord(c) < 32 for c in value):
        raise ConfigError(f'{where}: ожидалась непустая строка в одну строку')
    if pattern and not pattern.fullmatch(value):
        raise ConfigError(f'{where}: недопустимый формат')
    return value


def _texts(value, where: str, *, allow_empty: bool, pattern: re.Pattern | None = None) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ConfigError(f'{where}: ожидался список строк')
    if not value and not allow_empty:
        raise ConfigError(f'{where}: список не может быть пустым')
    items = tuple(_text(v, f'{where}[{i}]', pattern) for i, v in enumerate(value))
    if len(set(items)) != len(items):
        raise ConfigError(f'{where}: повторяющиеся значения')
    return items


def delivery_config(raw, engine, stages):
    urls = {'preview_url', 'health_url'}
    cfg = _mapping(raw, 'delivery', set(), urls | {'max_tasks', 'visual_labels', 'prices', 'tests'})
    if urls & cfg.keys() and not urls <= cfg.keys():
        raise ConfigError('delivery: для внешнего стенда нужны оба URL')
    if engine.name not in REMOTE or stages != STAGES:
        raise ConfigError('delivery: нужны models или hermes-api и stages: [design, test, develop]')
    if len({is_test(p) for p in engine.files}) != 2:
        raise ConfigError('delivery: нужны и исходники, и тесты в engine.files')
    result = {}
    for key in sorted(urls & cfg.keys()):
        value = _text(cfg[key], 'delivery.' + key)
        expanded = value.replace('{issue}', '1').replace('{sha}', 'a' * 40)
        if not HTTPS.fullmatch(expanded) or not re.match(r'https://[A-Za-z0-9.-]+\.[a-zA-Z]{2,}(?:/|$)', expanded):
            raise ConfigError('delivery.' + key + ': нужен публичный HTTPS URL без параметров')
        result[key] = value
    # Команда печатает поток `flutter test --reporter json`; тесты не повторяются в checks.
    result['tests'] = _text(cfg.get('tests'), 'delivery.tests')
    limit = cfg.get('max_tasks', 4)
    if type(limit) is not int or not 1 <= limit <= 12:
        raise ConfigError('delivery.max_tasks: целое от 1 до 12')
    result['max_tasks'] = limit
    result['visual_labels'] = _texts(cfg.get('visual_labels', ['ui', 'ux', 'visual']), 'delivery.visual_labels',
                                     allow_empty=False)
    prices = cfg.get('prices', {})
    if not isinstance(prices, dict):
        raise ConfigError('delivery.prices: ожидался словарь тарифов за миллион токенов')
    for model, rates in prices.items():
        _text(model, 'delivery.prices.model')
        for rate in _mapping(rates, 'delivery.prices', {'input', 'output'}, set()).values():
            if type(rate) not in (int, float) or not 0 <= rate <= 1e6 or not math.isfinite(rate):
                raise ConfigError('delivery.prices: неверный тариф')
    result['prices'] = prices
    return result


def parse(data, engines_dir: Path = ENGINES) -> Config:
    top = _mapping(data, '.fabric.yaml', {'version', 'board', 'engine', 'stages', 'checks', 'humans'},
                   {'setup', 'limits', 'design', 'delivery', 'trusted_authors'})
    if type(top['version']) is not int or top['version'] != 1:
        raise ConfigError('version: поддерживается только 1')
    eng = _mapping(top['engine'], 'engine', {'name', 'model'}, {'provider', 'reasoning', 'files', 'lead', 'reviewer'})
    name = _text(eng['name'], 'engine.name', NAME)
    files = ()
    if name != 'models' and {'lead', 'reviewer'} & eng.keys():
        raise ConfigError('engine: роли lead и reviewer доступны только для models')
    if name in REMOTE:  # отдельная джоба, а не CLI внутри продукта
        if 'provider' in eng or 'reasoning' in eng:
            raise ConfigError(f'engine: {name} не принимает provider и reasoning')
        files = _texts(eng.get('files'), 'engine.files', allow_empty=False,
                       pattern=re.compile(f'{SOURCE.pattern}|{MASK.pattern}') if name == 'models' else SOURCE)
        if len(files) > 24 or any(len(f) > 240 or f.endswith('/AGENTS.md') for f in files):
            raise ConfigError('engine.files: превышен лимит или служебный файл')
    elif 'files' in eng:
        raise ConfigError('engine.files: только для models и hermes-api')
    elif not (engines_dir / name / 'run.sh').is_file():
        raise ConfigError(f'engine.name: нет адаптера engines/{name}/run.sh')
    roles = {k: _text(eng[k], 'engine.' + k, MODEL) for k in ('lead', 'reviewer') if k in eng}
    engine = Engine(name=name, files=files, model=_text(eng['model'], 'engine.model'), **roles,
                    provider=_text(eng['provider'], 'engine.provider') if 'provider' in eng else '',
                    reasoning=_text(eng['reasoning'], 'engine.reasoning') if 'reasoning' in eng else '')
    stages = _texts(top['stages'], 'stages', allow_empty=False)
    if unknown := [s for s in stages if s not in STAGES]:
        raise ConfigError(f'stages: неизвестные этапы: {", ".join(unknown)}; доступны: {", ".join(STAGES)}')
    if 'test' in stages and 'delivery' not in top:
        raise ConfigError('stages: этап test работает только вместе с delivery')
    limits = dict(LIMIT_DEFAULTS)
    raw_limits = _mapping(top.get('limits', {}), 'limits', set(), set(LIMIT_DEFAULTS))
    for key, value in raw_limits.items():
        low = LIMIT_MIN.get(key, 1)
        if type(value) is not int or value < low:
            raise ConfigError(f'limits.{key}: ожидалось целое ≥ {low}')
        limits[key] = value
    design = dict(DESIGN_DEFAULT)
    if 'design' in top:
        raw = _mapping(top['design'], 'design', {'api', 'model'}, {'base_url', 'max_completion_tokens'})
        if raw['api'] not in DESIGN_APIS:
            raise ConfigError(f'design.api: доступны {", ".join(DESIGN_APIS)}')
        design.update(api=raw['api'], model=_text(raw['model'], 'design.model'), base_url='')
        if raw['api'] in REMOTE and 'base_url' in raw:
            raise ConfigError(f'design.base_url: для {raw["api"]} адрес задаёт только Environment')
        if 'base_url' in raw:
            design['base_url'] = _text(raw['base_url'], 'design.base_url', HTTPS).rstrip('/')
        elif raw['api'] == 'openai-compatible':
            raise ConfigError('design.base_url: обязателен для openai-compatible')
        tokens = raw.get('max_completion_tokens', DESIGN_DEFAULT['max_completion_tokens'])
        if type(tokens) is not int or not 1 <= tokens <= 32768:
            raise ConfigError('design.max_completion_tokens: ожидалось целое от 1 до 32768')
        design['max_completion_tokens'] = tokens
    return Config(
        version=1,
        board=_text(top['board'], 'board', BOARD),
        engine=engine,
        stages=stages,
        setup=_texts(top.get('setup', []), 'setup', allow_empty=True),
        checks=_texts(top['checks'], 'checks', allow_empty=False),
        humans=_texts(top['humans'], 'humans', allow_empty=False, pattern=LOGIN),
        limits=limits,
        design=design,
        trusted_authors=_texts(top.get('trusted_authors', top['humans']), 'trusted_authors',
                               allow_empty=False, pattern=LOGIN),
        delivery=delivery_config(top['delivery'], engine, stages) if 'delivery' in top else None,
    )


def load(path, engines_dir: Path = ENGINES) -> Config:
    path = Path(path)
    try:
        text = path.read_text(encoding='utf-8')
    except FileNotFoundError:
        raise ConfigError(f'{path.name}: файл не найден') from None
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, 'problem_mark', None)
        where = f' (строка {mark.line + 1})' if mark else ''
        raise ConfigError(f'{path.name}: некорректный YAML{where}') from None
    return parse(data, engines_dir)


def github_output(cfg: Config) -> str:
    """Значения для $GITHUB_OUTPUT; многострочные — через случайный разделитель."""
    flat = {
        'board': cfg.board,
        'delivery': str(cfg.delivery is not None).lower(),
        'engine_name': cfg.engine.name,
        'remote': str(cfg.engine.name in REMOTE).lower(),
        'engine_provider': cfg.engine.provider,
        'engine_model': cfg.engine.model,
        'engine_reasoning': cfg.engine.reasoning,
        'stages': ','.join(cfg.stages),
        'humans': ','.join(cfg.humans),
        'job_timeout_minutes': str(cfg.job_timeout_minutes),
        **{k: str(v) for k, v in cfg.limits.items()},
        'setup_hash': hashlib.sha256('\n'.join(cfg.setup).encode()).hexdigest()[:16],
    }
    lines = [f'{k}={v}' for k, v in flat.items()]
    delim = 'FABRIC_' + secrets.token_hex(8)
    script = '\n'.join(('set -euo pipefail', *cfg.setup))
    lines += [f'setup_script<<{delim}', script, delim]
    lines += [f'config_json<<{delim}', json.dumps(dataclasses.asdict(cfg), ensure_ascii=False), delim]
    return '\n'.join(lines) + '\n'


def main(argv: list[str]) -> int:
    if len(argv) not in (1, 2) or (len(argv) == 2 and argv[1] not in ('--github-output', '--setup-script')):
        print('usage: fabric_config.py PATH [--github-output | --setup-script]', file=sys.stderr)
        return 2
    try:
        cfg = load(argv[0])
    except ConfigError as exc:
        print(f'::error::.fabric.yaml: {exc}', file=sys.stderr)
        return 1
    if argv[1:] == ['--github-output']:
        sys.stdout.write(github_output(cfg))
    elif argv[1:] == ['--setup-script']:
        print('\n'.join(('set -euo pipefail', *cfg.setup)))
    else:
        print(json.dumps(dataclasses.asdict(cfg), ensure_ascii=False, indent=1))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
