"""Reconcile the Fabric-owned job before the single runner starts its gateway."""
import json
from pathlib import Path
import subprocess
import sys

NAME = 'fabric-board-watchdog'
SCHEDULE = '*/3 * * * *'


def managed(store):
    try:
        jobs = json.loads(store.read_text())['jobs']
    except FileNotFoundError:
        return []
    if not isinstance(jobs, list):
        raise ValueError('unsupported cron store')
    ids = set()
    result = []
    for job in jobs:
        ident = job['id']
        if not isinstance(ident, str) or not ident or ident in ids:
            raise ValueError('invalid or ambiguous cron ID')
        ids.add(ident)
        if job.get('name') != NAME:
            continue
        if not (job.get('script') == 'watchdog.py' and job.get('no_agent') is True
                and job.get('deliver') == 'local' and job['schedule']['kind'] == 'cron'
                and job['schedule']['expr'] == SCHEDULE):
            raise ValueError('reserved watchdog name has conflicting configuration')
        result.append(job)
    return result


def reconcile(store):
    jobs = managed(store)
    active = [j['id'] for j in jobs if j['enabled']]
    if not jobs:
        subprocess.run(['hermes', 'cron', 'create', SCHEDULE, '--name', NAME,
                        '--script', 'watchdog.py', '--no-agent', '--deliver', 'local'], check=True)
    elif not active:
        raise RuntimeError('watchdog paused; resume the intended job explicitly')
    for ident in active[1:]:
        subprocess.run(['hermes', 'cron', 'pause', ident], check=True)
    if sum(j['enabled'] for j in managed(store)) != 1:
        raise RuntimeError('watchdog registration not confirmed')


if __name__ == '__main__':
    reconcile(Path(sys.argv[1]))
