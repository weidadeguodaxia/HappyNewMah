#!/usr/bin/python3 -IB
"""Boot the platform and reconcile Codex in running legacy user containers."""

from collections import deque
import json
from pathlib import Path
import subprocess
import sys
import time
import uuid


ROOT = Path('/opt/HappyNewMah')
DOCKER = ('/usr/bin/docker', '--host', 'unix:///var/run/docker.sock')
MANAGER = (*DOCKER, 'exec', 'happynewmah-manager')
HEALTH = (*MANAGER, '/usr/bin/curl', '-fsS', '--max-time', '3',
          'http://127.0.0.1:4174/api/health')
CONTROLLER = '/usr/local/lib/happynewmah-runtime'


def run(args, timeout, **kwargs):
    return subprocess.run(args, cwd=ROOT, timeout=timeout, **kwargs)


def platform_ready(timeout):
    try:
        value = run(HEALTH, timeout, capture_output=True)
        return value.returncode == 0 and json.loads(value.stdout).get('ok') is True
    except (OSError, ValueError, AttributeError, subprocess.TimeoutExpired):
        return False


def ensure_platform(timeout=65):
    run((*DOCKER, 'compose', 'up', '-d', '--no-build', '--no-recreate',
         '--wait', '--wait-timeout', '120', 'manager', 'postgresql'), 135, check=True)
    deadline = time.monotonic() + timeout
    while (remaining := deadline - time.monotonic()) > 0:
        if platform_ready(min(5, remaining)):
            print('HAPPYNEWMAH_PLATFORM_READY', flush=True)
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            status = run((*MANAGER, 'managerctl', 'status'), min(5, remaining),
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            fields = status.stdout.split()
            remaining = deadline - time.monotonic()
            if remaining > 0 and len(fields) >= 2 and fields[0] == 'platform' and fields[1] in {
                'STOPPED', 'EXITED', 'FATAL',
            }:
                # A failed attempt (e.g. platform startup prerequisites not
                # ready) is not fatal until the actual API readiness deadline.
                run((*MANAGER, 'managerctl', 'start'), min(12, remaining),
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired):
            pass
        time.sleep(max(0, min(2, deadline - time.monotonic())))
    raise RuntimeError('Platform API did not become ready')


def recover_codex(controller, owner, operation):
    # Serialize with explicit stop/delete/upgrade/configure; never call Docker
    # start or restart on a user container. Also revalidate each attempt.
    with controller.locked():
        rec = controller.load(owner, optional=True)
        if not rec or rec['state'] != 'ready':
            return 'skipped'
        obj = controller.owned(rec, 'container', allow_missing=True)
        if not obj or obj['Config'].get('Labels', {}).get('happynewmah.codex') != '1':
            return 'skipped'
        state = obj['State']
        if state.get('Restarting'):
            return 'retry'
        if not state.get('Running'):
            return 'skipped'
        request = {'op': 'codex', 'user_id': owner}
        status = controller.dispatch({**request, 'action': 'status'})['codex']
        if status.get('running') is True:
            return 'running'
        if status.get('autoRecovery') is True or status.get('installed') is not True:
            return 'skipped'
        status = controller.dispatch({**request, 'action': 'restart',
                                      'operation_id': operation})['codex']
        return 'recovered' if status.get('running') is True else 'retry'


def recover_legacy(controller_module, timeout=200):
    # Same validated registry, locks and fixed Codex helper as the live
    # controller. This is local boot orchestration, not a new RPC operation.
    config = controller_module.load_config(controller_module.DEFAULT_CONFIG)
    controller = controller_module.Controller({**config, 'timeout': min(config['timeout'], 25)})
    pending = deque((path.stem, 0) for path in sorted(controller.root.glob('*.json')))
    deadline = time.monotonic() + timeout
    exceptions = (controller_module.ControlError, OSError, ValueError, TypeError, KeyError, AttributeError)
    while pending and time.monotonic() < deadline:
        owner, attempts = pending.popleft()
        try:
            controller_module.canonical_uuid(owner)
        except controller_module.ControlError:
            print('HAPPYNEWMAH_CODEX_RECOVERY invalid_registration', file=sys.stderr, flush=True)
            continue
        try:
            result = recover_codex(controller, owner, str(uuid.uuid4()))
        except exceptions:
            result = 'retry'
        if result == 'retry' and attempts < 1:
            pending.append((owner, attempts + 1))
            time.sleep(max(0, min(2, deadline - time.monotonic())))
        elif result in {'recovered', 'retry'}:
            print(f'HAPPYNEWMAH_CODEX_RECOVERY {owner} '
                  f'{"recovered" if result == "recovered" else "unavailable"}', flush=True)
    if pending:
        print(f'HAPPYNEWMAH_CODEX_RECOVERY deadline pending={len(pending)}', file=sys.stderr, flush=True)


def main():
    if sys.argv[1:] != ['--recover-codex']:
        if sys.argv[1:]:
            raise SystemExit('Usage: happynewmah-stack-start [--recover-codex]')
        ensure_platform()
        return
    sys.path.insert(0, CONTROLLER)
    import host_controller
    recover_legacy(host_controller)


if __name__ == '__main__':
    main()
