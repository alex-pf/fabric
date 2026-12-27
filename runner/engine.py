#!/usr/bin/env python3
"""Запуск движка агента через адаптер engines/<name>/run.sh (ADR-0004, engines/README.md).

Код этапов вызывает только `run()`: какой CLI и какой провайдер стоят за движком, решает
`.fabric.yaml` продукта. Модуль отвечает за три вещи, общие для всех адаптеров:
чистое окружение без токенов GitHub, таймаут и единая классификация исхода.
"""
from __future__ import annotations

import collections
import dataclasses
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading

ROOT = Path(__file__).resolve().parent.parent
ENGINES = ROOT / 'engines'

DONE, QUOTA, TIMEOUT, ERROR = 'done', 'quota', 'timeout', 'error'
EXIT_STATUS = {0: DONE, 75: QUOTA, 124: TIMEOUT}
# Общие маркеры квоты/лимита провайдера в журнале (нижний регистр) — страховка поверх кода адаптера.
QUOTA_MARKERS = ('http 429', 'status code: 429', 'error code: 429', ' 429 ', 'rate limit', 'ratelimit',
                 'rate_limit', 'usage limit', 'quota', 'too many requests')
# Ничего из этого не передаётся агенту: действия в GitHub выполняет только код workflow.
FORBIDDEN_ENV = ('HERMES_API_TOKEN', 'OPENAI_KEY_FOR_DEVELOPER', 'MM_URL', 'MM_ALEX_USER_ID',
                 'FABRIC_BOT_TOKEN', 'GH_TOKEN', 'GITHUB_TOKEN', 'DASHBOARD_TOKEN', 'MM_BOT_TOKEN',
                 'ACTIONS_RUNTIME_TOKEN', 'ACTIONS_ID_TOKEN_REQUEST_TOKEN', 'ACTIONS_ID_TOKEN_REQUEST_URL')
SECRET_ENV = ('LLM_BASE_URL', 'LLM_API_KEY', 'CODEX_AUTH_JSON', *FORBIDDEN_ENV)
TAIL_LINES = 60
GRACE_SEC = 60  # сверх таймаута адаптера: он сам обрывает CLI и выходит с 124


@dataclasses.dataclass(frozen=True)
class Outcome:
    status: str
    exit_code: int
    log_tail: str


def mask(text: str, env) -> str:
    for name in SECRET_ENV:
        value = env.get(name) or ''
        if len(value) >= 6:
            text = text.replace(value, '***')
    return text


def classify(code: int, log: str) -> str:
    status = EXIT_STATUS.get(code, ERROR)
    if status == ERROR and any(m in f' {log.lower()} ' for m in QUOTA_MARKERS):
        return QUOTA
    return status


def engine_env(cfg, prompt_file: Path, workdir: Path, timeout_sec: int, base_env) -> dict:
    commands = {'GITHUB_ENV', 'GITHUB_OUTPUT', 'GITHUB_PATH', 'GITHUB_STATE', 'GITHUB_STEP_SUMMARY'}
    env = {k: v for k, v in base_env.items() if k not in FORBIDDEN_ENV and k not in commands}
    if cfg.engine.name != 'codex':
        env.pop('CODEX_AUTH_JSON', None)
    elif env.get('CODEX_AUTH_JSON'):
        env.pop('LLM_API_KEY', None)
    env.update(FABRIC_PROMPT_FILE=str(prompt_file), FABRIC_WORKDIR=str(workdir),
               FABRIC_MODEL=cfg.engine.model, FABRIC_PROVIDER=cfg.engine.provider,
               FABRIC_REASONING=cfg.engine.reasoning, FABRIC_TIMEOUT_SEC=str(timeout_sec))
    return env


def run(cfg, prompt: str, workdir, *, env=None, engines_dir: Path = ENGINES, stream=None,
        timeout_sec: int | None = None) -> Outcome:
    """Один прогон движка. `env` — исходное окружение (по умолчанию os.environ)."""
    base_env = os.environ if env is None else env
    adapter = engines_dir / cfg.engine.name / 'run.sh'
    if not adapter.is_file():
        return Outcome(ERROR, 127, f'нет адаптера engines/{cfg.engine.name}/run.sh')
    workdir = Path(workdir).resolve()
    timeout_sec = timeout_sec or cfg.limits['timeout_minutes'] * 60
    tail: collections.deque[str] = collections.deque(maxlen=TAIL_LINES)
    with tempfile.TemporaryDirectory(prefix='fabric-engine-', dir=base_env.get('RUNNER_TEMP')) as tmp:
        prompt_file = Path(tmp) / 'prompt.md'
        prompt_file.touch(mode=0o600)
        prompt_file.write_text(prompt, encoding='utf-8')
        proc = subprocess.Popen(['bash', str(adapter)], cwd=workdir, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
                                env=engine_env(cfg, prompt_file, workdir, timeout_sec, base_env),
                                text=True, encoding='utf-8', errors='replace')

        def pump():  # журнал идёт в Actions по мере работы, секреты замаскированы
            for line in proc.stdout:
                line = mask(line, base_env)
                tail.append(line.rstrip('\n'))
                if stream is not None:
                    stream.write(line)
                    stream.flush()

        reader = threading.Thread(target=pump, daemon=True)
        reader.start()
        try:
            code = proc.wait(timeout=timeout_sec + GRACE_SEC)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            code = 124
        reader.join(timeout=10)
        proc.stdout.close()
    text = '\n'.join(tail)
    return Outcome(classify(code, text), code, text)


def main(argv: list[str]) -> int:
    """CLI для отладки: engine.py <.fabric.yaml> <prompt.md> <workdir>."""
    import fabric_config
    if len(argv) != 3:
        print('usage: engine.py CONFIG PROMPT_FILE WORKDIR', file=sys.stderr)
        return 2
    cfg = fabric_config.load(argv[0])
    outcome = run(cfg, Path(argv[1]).read_text(encoding='utf-8'), argv[2], stream=sys.stdout)
    print(f'\nengine: {cfg.engine.name} status={outcome.status} exit={outcome.exit_code}')
    return 0 if outcome.status == DONE else 1


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
