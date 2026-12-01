import importlib.util
from contextlib import contextmanager
from pathlib import Path
import subprocess
from types import SimpleNamespace
from uuid import UUID

import pytest


SOURCE = Path(__file__).resolve().parents[1] / 'deployment/environment/stack_start.py'
spec = importlib.util.spec_from_file_location('stack_start', SOURCE)
boot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(boot)


class Clock:
    now = 0

    def monotonic(self):
        return self.now

    def sleep(self, delay):
        self.now += delay


def test_platform_retries_transient_supervisor_failure_without_restarting_running_backend(monkeypatch):
    commands = []
    health = iter([False, False, False, True])
    states = iter(['STOPPED', 'EXITED', 'RUNNING'])

    def run(args, timeout, **kwargs):
        commands.append(args)
        if args[-1] == 'status':
            return SimpleNamespace(stdout=f'platform  {next(states)}')
        if args[-1] == 'start':
            return SimpleNamespace(returncode=7)

    monkeypatch.setattr(boot, 'time', Clock())
    monkeypatch.setattr(boot, 'platform_ready', lambda _: next(health))
    monkeypatch.setattr(boot, 'run', run)
    boot.ensure_platform()
    assert commands[0][-2:] == ('manager', 'postgresql')
    assert '--no-recreate' in commands[0]
    assert sum(cmd[-1] == 'start' for cmd in commands) == 2
    assert not any('restart' in cmd for cmd in commands)


def test_platform_deadline_requires_api_readiness(monkeypatch):
    monkeypatch.setattr(boot, 'time', Clock())
    monkeypatch.setattr(boot, 'platform_ready', lambda _: False)
    monkeypatch.setattr(boot, 'run', lambda *a, **k: SimpleNamespace(stdout='platform STARTING'))
    with pytest.raises(RuntimeError, match='API did not become ready'):
        boot.ensure_platform(timeout=4)


@pytest.mark.parametrize('stdout,code,expected', [('{"ok":true}', 0, True),
                                                ('{"ok":false}', 0, False),
                                                ('bad', 0, False),
                                                ('{"ok":true}', 1, False)])
def test_platform_requires_successful_health_response(monkeypatch, stdout, code, expected):
    monkeypatch.setattr(boot, 'run', lambda *_a, **_kw: subprocess.CompletedProcess([], code, stdout))
    assert boot.platform_ready(1) is expected


class ControlError(Exception):
    pass


class Controller:
    held = False

    def __init__(self, root, cases):
        self.root = root
        self.cases = cases
        self.requests = []

    @contextmanager
    def locked(self):
        assert not self.held
        self.held = True
        try:
            yield
        finally:
            self.held = False

    def load(self, owner, optional=False):
        assert self.held
        return {'user_id': owner, 'state': self.cases[owner].get('state', 'ready')}

    def owned(self, rec, name, allow_missing=False):
        assert self.held and name == 'container'
        case = self.cases[rec['user_id']]
        if case.get('refuse'):
            raise ControlError()
        if case.get('restarting'):
            case['restarting'] = False
            return {'State': {'Restarting': True}, 'Config': {'Labels': {'happynewmah.codex': '1'}}}
        return {'Config': {'Labels': {'happynewmah.codex': '1'}},
                'State': {'Running': case.get('container', True)}}

    def dispatch(self, req):
        assert self.held
        self.requests.append(req)
        assert req['op'] == 'codex'
        case = self.cases[req['user_id']]
        if req['action'] == 'restart':
            UUID(req['operation_id'])
            case['codex']['running'] = True
        return {'codex': case['codex']}


def test_recovery_targets_only_failed_legacy_codex_and_is_idempotent(tmp_path, monkeypatch, capsys):
    cases = {
        str(UUID(int=1)): {'refuse': True},
        str(UUID(int=2)): {'container': False},
        str(UUID(int=3)): {'codex': {'running': True, 'installed': True}},
        str(UUID(int=4)): {'codex': {'running': False, 'installed': False}},
        str(UUID(int=5)): {'codex': {'running': False, 'installed': True, 'autoRecovery': True}},
        str(UUID(int=6)): {'restarting': True, 'codex': {'running': False, 'installed': True}},
        str(UUID(int=7)): {'state': 'retained'},
    }
    for owner in cases:
        (tmp_path / f'{owner}.json').touch()
    controller = Controller(tmp_path, cases)
    controller_module = SimpleNamespace(
        ControlError=ControlError, DEFAULT_CONFIG='test', canonical_uuid=UUID,
        load_config=lambda _: {'timeout': 45}, Controller=lambda _: controller)
    monkeypatch.setattr(boot, 'time', Clock())
    for _ in range(2):
        boot.recover_legacy(controller_module)
    assert [req['user_id'] for req in controller.requests if req['action'] == 'restart'] == [str(UUID(int=6))]
    assert {req['user_id'] for req in controller.requests} == {str(UUID(int=i)) for i in (3, 4, 5, 6)}
    assert 'unavailable' in capsys.readouterr().out
