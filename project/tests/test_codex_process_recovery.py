"""Tenant supervisor only: temporary runtime, no Docker, accounts, or inference."""
import hashlib
import importlib.util
import json
import multiprocessing
import os
from pathlib import Path
import signal
import sys
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest


SOURCE = Path(__file__).resolve().parents[1] / 'deployment/codex'


def load(name):
    spec = importlib.util.spec_from_file_location(name, SOURCE / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, 'path', sys.path.copy())
    m = load('runtime_codex')
    model = load('runtime_codex_model')
    m.ROOT = model.ROOT = tmp_path / 'codex'
    m.HOME = tmp_path / 'home'
    m.WORKSPACE = str(tmp_path / 'work')
    m.CONTROL, m.APP = (str(tmp_path / name) for name in ('control.sock', 'app.sock'))
    m.CLI = str(tmp_path / 'launcher')
    monkeypatch.setitem(sys.modules, 'runtime_codex_model', model)
    return m


def installed(m):
    binary = m.ROOT / 'current/bin/codex'
    binary.parent.mkdir(parents=True)
    binary.touch()


@pytest.fixture
def rig(runtime, monkeypatch):
    m = runtime
    now = [100.0]
    children = []
    probes = []

    def launch(argv, **kwargs):
        assert argv == [m.CLI, 'app-server', '--listen', 'unix://' + m.APP]
        child = SimpleNamespace(pid=1000000 + len(children), dead=False)
        child.poll = lambda: 1 if child.dead else None
        child.wait = lambda timeout: setattr(child, 'dead', True)
        children.append(child)
        return child

    def step(seconds=0):
        now[0] += seconds
        s.maintain()

    monkeypatch.setattr(m, 'time', SimpleNamespace(monotonic=lambda: now[0], time=lambda: now[0],
                                                   sleep=lambda delay: now.__setitem__(0, now[0] + delay)))
    monkeypatch.setattr(m.subprocess, 'Popen', launch)
    monkeypatch.setattr(m.os, 'killpg', lambda pid, sig: None)  # never signal synthetic PIDs
    monkeypatch.setattr(m, 'probe', lambda: probes.append(now[0]) is None)
    s = m.Supervisor()
    s.version = lambda: None
    return s, children, probes, step


def test_uninitialized_waits_for_explicit_install(runtime, rig):
    s, children, probes, step = rig
    step()
    assert s.status()['autoRecovery'] is True
    assert s.status()['lastError'] == 'CODEX_NOT_INSTALLED'
    assert not runtime.ROOT.exists()
    installed(runtime)  # install activates this link, then calls explicit restart
    step(3600)
    assert not children and not probes
    s.start()
    assert s.status()['running'] and len(children) == 1


def test_broken_launcher_does_not_hide_recovery_status(runtime):
    installed(runtime)
    s = runtime.Supervisor()
    s.maintain()  # this fixture has no launcher at all
    status = s.status()
    assert status['autoRecovery'] is True and status['installed'] and not status['running']
    assert status['version'] is None and status['lastError'] == 'CODEX_START_FAILED'


def test_spawn_error_exhausts_budget_and_explicit_restart_rearms(runtime, rig, monkeypatch):
    s, children, _, step = rig
    installed(runtime)
    calls = []
    with monkeypatch.context() as patch:
        def fail(*_args, **_kwargs):
            calls.append(runtime.time.monotonic())
            raise OSError('synthetic spawn failure')
        patch.setattr(runtime.subprocess, 'Popen', fail)
        step()
        for delay in runtime.RECOVERY_DELAYS:
            step(delay - 1)
            assert calls[-1] < runtime.time.monotonic()
            step(1)
        step(3600)
        assert calls == [100, 102, 110, 140]
        assert s.status()['lastError'] == 'CODEX_START_FAILED'
    s.start()
    step(10000)
    assert s.status()['running'] and len(children) == 1


def test_live_but_not_ready_times_out_and_shutdown_cancels_retry(runtime, rig, monkeypatch):
    s, children, _, step = rig
    installed(runtime)
    monkeypatch.setattr(runtime, 'probe', lambda: False)
    step()
    assert not s.status()['running'] and not children[0].dead
    step(15)
    assert children[0].dead and s.status()['lastError'] == 'CODEX_START_FAILED'
    s.stop()
    step(10000)
    assert len(children) == 1


def test_flapping_spends_budget_stable_child_replenishes_without_probing(runtime, rig):
    s, children, probes, step = rig
    installed(runtime)
    step()
    for delay in runtime.RECOVERY_DELAYS:
        children[-1].dead = True
        step()
        assert s.status()['lastError'] == 'CODEX_PROCESS_EXITED'
        step(delay)
        assert s.status()['running']
    initial_pid, initial_probes = children[-1].pid, len(probes)
    for _ in range(runtime.STABLE_SECONDS + 1):
        step(1)
    assert s.status()['pid'] == initial_pid and len(probes) == initial_probes
    # A later independent outage gets all three retries, then stays stopped.
    for delay in runtime.RECOVERY_DELAYS:
        children[-1].dead = True
        step()
        step(delay)
    children[-1].dead = True
    step()
    step(10000)
    assert not s.status()['running'] and len(children) == 7


def test_real_control_loop_recovers_without_chat_and_honors_operation_markers(runtime, tmp_path, monkeypatch):
    """Real child processes, Unix control socket and WebSocket initialization."""
    m = runtime
    installed(m)
    m.RECOVERY_DELAYS = (.15, .3, .6)
    class NoChat:
        def reset(self):
            self.closing = False
        def handle(self, _):
            raise AssertionError('recovery dispatched chat')
    noop = lambda *a, **kw: None
    dummy = SimpleNamespace(shutdown=noop, server_close=noop, join=noop)
    monkeypatch.setitem(sys.modules, 'runtime_codex_bridge', SimpleNamespace(serve=lambda: (dummy, dummy)))
    monkeypatch.setitem(sys.modules, 'runtime_codex_chat', SimpleNamespace(Manager=NoChat))
    script = Path(m.CLI)
    journal = tmp_path / 'methods'
    script.write_text(f'''#!{sys.executable}
import json, sys
from pathlib import Path
if sys.argv[1:] == ['--version']:
    print('codex-cli 0.1.0')
    raise SystemExit(0)
assert sys.argv[1:3] == ['app-server', '--listen']
from websockets.sync.server import unix_serve
journal = Path({str(journal)!r})
if not journal.exists():
    journal.write_text('failed-boot\\n')
    raise SystemExit(1)
model_file = Path({str(m.ROOT / 'model.json')!r})
if model_file.exists() and json.loads(model_file.read_text())['model'] == 'bad-config':
    raise SystemExit(1)
def handle(ws):
    for frame in ws:
        msg = json.loads(frame)
        with journal.open('a') as out:
            print(msg['method'], file=out)
        if msg['method'] == 'initialize':
            ws.send(json.dumps({{'id': msg['id'], 'result': {{}}}}))
with unix_serve(handle, path=sys.argv[3].removeprefix('unix://')) as server:
    server.serve_forever()
''')
    script.chmod(0o700)
    process = multiprocessing.get_context('fork').Process(target=m.serve)
    process.start()
    def await_running(old_pid=None):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                status = m.rpc('status')['codex']
            except (ConnectionRefusedError, FileNotFoundError):
                pass
            else:
                if status['running'] and status['pid'] != old_pid:
                    assert status['autoRecovery'] is True
                    return status['pid']
            time.sleep(.1)
        pytest.fail('fixture App Server not ready')
    try:
        first = await_running()
        os.kill(first, signal.SIGKILL)  # only the synthetic child in this fixture
        second = await_running(first)
        for action, payload in [
            ('restart', {}),
            ('configure', {'alias': 'hm-codex-' + 'a'*32, 'model': 'fixture', 'token': 't'*32,
                           'expected_revision': hashlib.sha256(b'').hexdigest()}),
        ]:
            operation = str(uuid4())
            result = m.rpc(action, operation, payload)
            assert result['ok'] and result['codex']['running']
            new_pid = result['codex']['pid']
            assert new_pid != second
            assert m.rpc(action, operation, payload) == result
            assert m.rpc('status')['codex']['pid'] == new_pid
            second = new_pid
        failed = str(uuid4())
        bad = dict(payload, model='bad-config', expected_revision=result['codex']['modelRevision'])
        assert not m.rpc('configure', failed, bad)['ok']
        restored = m.rpc('status')['codex']
        assert restored['running'] and restored['modelId'] == 'fixture'
        assert not m.rpc('configure', failed, bad)['ok']
        assert m.rpc('status')['codex']['pid'] == restored['pid']
    finally:
        process.terminate()
        process.join(12)
        if process.is_alive():
            process.kill()
            process.join()
    assert process.exitcode == 0
    assert journal.read_text().splitlines() == ['failed-boot'] + ['initialize', 'initialized'] * 5
