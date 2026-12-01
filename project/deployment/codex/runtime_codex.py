"""Tenant-UID supervisor. No network listener, credentials or transcript logging."""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tarfile
import signal
import socket
import subprocess
import sys
import tempfile
import time
import uuid

# The fixed entrypoint runs under Python -I, which excludes the script directory.
sys.path.insert(0, '/usr/local/lib/happynewmah')

HOME = Path('/runtime/home/.codex')
ROOT = Path('/runtime/codex')
CONTROL = '/tmp/hm-codex-control.sock'
APP = '/tmp/hm-codex-app.sock'
CLI = '/usr/local/lib/happynewmah/codex-launch'
WORKSPACE = '/runtime/workspaces/codex'
VERSION = re.compile(r'0\.[0-9]+\.[0-9]+\Z')
MAX_RESPONSE = 1024 * 1024
# One initial start, then at most three retries per outage. A handshake
# followed by an immediate crash must not replenish the budget.
RECOVERY_DELAYS = (2, 8, 30)
STABLE_SECONDS = 60


def bootstrap():
    os.umask(0o077)
    HOME.mkdir(parents=True, exist_ok=True)
    ROOT.mkdir(parents=True, exist_ok=True)
    Path(WORKSPACE).mkdir(parents=True, exist_ok=True)
    # Never overwrite a user's instructions or auth/config files.
    if not os.path.lexists(HOME / 'AGENTS.md'):
        (HOME / 'AGENTS.md').symlink_to('/etc/codex/AGENTS.md')
    remove_user_cli()


def remove_user_cli():
    # Web is the supported user entrypoint. Remove only our old published link;
    # retain native packages, the internal App Server launcher and user files.
    launcher = ROOT / 'bin/codex'
    if launcher.is_symlink() and os.readlink(launcher) == CLI:
        launcher.unlink()


def rpc(action, operation=None, payload=None):
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(30)
        connection.connect(CONTROL)
        connection.sendall(json.dumps({'action': action, **({'operation': operation} if operation else {}), **(payload or {})}, ensure_ascii=False).encode() + b'\n')
        with connection.makefile('rb') as stream:
            data = stream.readline(MAX_RESPONSE + 1)
            if len(data) > MAX_RESPONSE or not data.endswith(b'\n'):
                raise ValueError('Invalid control response')
            return json.loads(data)


def probe():
    from websockets.sync.client import unix_connect
    with unix_connect(APP, open_timeout=2, close_timeout=1) as connection:
        connection.send(json.dumps({'id': 1, 'method': 'initialize', 'params': {
            'clientInfo': {'name': 'happynewmah', 'version': '0.1.0'}}}))
        value = json.loads(connection.recv(timeout=2))
        if value.get('id') != 1 or not isinstance(value.get('result'), dict):
            return False
        connection.send('{"method":"initialized"}')
        return True


class Supervisor:
    def __init__(self):
        self.process = None
        self.started = None
        self.error = None
        self.chat = None
        self.retry_at = 0.0  # first serve-loop iteration
        self.retries = 0
        self.start_deadline = None
        self.ready_since = None
        self.next_probe = 0.0

    def status(self):
        import runtime_codex_model as model
        running = self.ready_since is not None and self.process.poll() is None
        return {'installed': (ROOT / 'current/bin/codex').is_file(), 'running': running, 'autoRecovery': True, 'pid': self.process.pid if running else None,
                'startedAt': self.started, 'version': self.version(),
                'lastError': None if running or self.start_deadline is not None else self.error or 'CODEX_PROCESS_EXITED',
                'home': str(HOME), 'workspace': '/runtime/workspaces',
                'sharedConfig': '/etc/codex', 'transport': 'unix', 'network': 'none', **model.projection()}

    @staticmethod
    def version():
        try:
            value = subprocess.run([CLI, '--version'], capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired, UnicodeError):
            # A broken launcher must not hide the supervisor's status/ability
            # to recover from the host controller.
            return None
        version = value.stdout.strip().removeprefix('codex-cli ')
        return version if value.returncode == 0 and VERSION.fullmatch(version) else None

    def _stop_process(self):
        if self.chat:
            self.chat.closing = True
        if self.process is not None and self.process.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(self.process.pid, signal.SIGTERM)
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(self.process.pid, signal.SIGKILL)
                self.process.wait(timeout=5)
        self.process = None
        Path(APP).unlink(missing_ok=True)

    def stop(self):
        self.ready_since = self.start_deadline = self.retry_at = None
        self._stop_process()
        if self.chat:
            self.chat.reset()

    def _begin_start(self):
        self.error = 'CODEX_START_FAILED'
        self.stop()
        if not (ROOT / 'current/bin/codex').is_file():
            self.error = 'CODEX_NOT_INSTALLED'
            raise RuntimeError(self.error)
        self.process = subprocess.Popen([CLI, 'app-server', '--listen', 'unix://' + APP],
            cwd=WORKSPACE, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        self.start_deadline = time.monotonic() + 15
        self.next_probe = 0.0

    def _check_start(self):
        if self.process.poll() is None and time.monotonic() < self.start_deadline:
            try:
                if probe():
                    self.started = time.time()
                    self.ready_since = time.monotonic()
                    self.start_deadline = self.retry_at = self.error = None
                    return True
            except Exception:
                pass
            return False
        raise RuntimeError('CODEX_START_FAILED')

    def _failed(self, reason):
        self.error = reason
        self.start_deadline = self.ready_since = self.retry_at = None
        if reason != 'CODEX_NOT_INSTALLED' and self.retries < len(RECOVERY_DELAYS):
            self.retry_at = time.monotonic() + RECOVERY_DELAYS[self.retries]
            self.retries += 1
        # A stale/invalid socket path or a failing child cleanup must not take
        # down the control listener; _begin_start retries cleanup before spawn.
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            self._stop_process()

    def start(self):
        # Explicit restart, install and configure (including rollback) retain
        # their synchronous success/failure and start a fresh recovery budget.
        self.retries = 0
        try:
            self._begin_start()
            while not self._check_start():
                time.sleep(.1)
        except Exception:
            self._failed(self.error or 'CODEX_START_FAILED')
            raise

    def maintain(self):
        # Same owner as control requests: no race with a configure transaction
        # or shutdown. Health/status only observe; no request is replayed.
        now = time.monotonic()
        if self.ready_since is not None:
            if self.process.poll() is None:
                if now - self.ready_since >= STABLE_SECONDS:
                    self.retries = 0
                return
            self._failed('CODEX_PROCESS_EXITED')
            return
        if self.start_deadline is None and (self.retry_at is None or now < self.retry_at):
            return
        try:
            if self.start_deadline is None:
                if not (ROOT / 'current/bin/codex').is_file():
                    # First installation will explicitly activate via restart.
                    self.retry_at, self.error = None, 'CODEX_NOT_INSTALLED'
                    return
                self._begin_start()
            if now >= self.next_probe and not self._check_start():
                self.next_probe = time.monotonic() + .1
        except Exception:
            self._failed(self.error or 'CODEX_START_FAILED')


def install(version, operation):
    if not re.fullmatch(r'[a-f0-9-]{36}', operation):
        raise ValueError('Invalid operation')
    marker = ROOT / 'operations' / (operation + '.json')
    if marker.exists():
        value = json.loads(marker.read_bytes())
        print(json.dumps(value))
        return
    if not VERSION.fullmatch(version):
        raise ValueError('Invalid version')
    bootstrap()
    releases = ROOT / 'releases'
    releases.mkdir(parents=True, exist_ok=True)
    folder = releases / version
    name = tempfile.mkdtemp(prefix='.incoming-', dir=releases)
    try:
        prefix = 'package/vendor/x86_64-unknown-linux-musl/'
        size = 0
        with tarfile.open(fileobj=sys.stdin.buffer, mode='r|gz') as archive:
            for member in archive:
                size += member.size
                if size > 768 * 1024 * 1024 or not member.isfile() or '..' in Path(member.name).parts or member.name.startswith('/'):
                    raise ValueError('Unsafe package')
                if not member.name.startswith(prefix):
                    continue
                relative = member.name[len(prefix):]
                target = Path(name) / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open('xb') as output:
                    shutil.copyfileobj(archive.extractfile(member), output)
                target.chmod(0o700 if member.mode & 0o111 else 0o600)
        result = subprocess.run([str(Path(name) / 'bin/codex'), '--version'], capture_output=True, timeout=10)
        if result.returncode or result.stdout.strip() != ('codex-cli ' + version).encode():
            raise ValueError('Version check failed')
        if folder.exists():
            shutil.rmtree(name)
        else:
            os.rename(name, folder)
        previous = os.readlink(ROOT / 'current') if (ROOT / 'current').is_symlink() else None
        def activate(target):
            temporary = ROOT / ('.current-' + str(os.getpid()))
            temporary.symlink_to(target)
            os.replace(temporary, ROOT / 'current')
        activate('releases/' + version)
        remove_user_cli()
        try:
            value = rpc('restart', operation)
            if not value.get('ok') or not value['codex']['running']:
                raise RuntimeError('Restart failed')
        except Exception:
            if previous is None:
                (ROOT / 'current').unlink(missing_ok=True)
                launcher = ROOT / 'bin/codex'
                if launcher.is_symlink() and os.readlink(launcher) == CLI:
                    launcher.unlink()
            else:
                activate(previous)
            with contextlib.suppress(Exception):
                rpc('restart', str(uuid.uuid4()))
            raise
        print(json.dumps(value))
    finally:
        if Path(name).exists():
            shutil.rmtree(name)


def serve():
    bootstrap()
    import runtime_codex_bridge
    bridge, bridge_thread = runtime_codex_bridge.serve()
    service = Supervisor()
    from runtime_codex_chat import Manager
    service.chat = Manager()
    closing = False
    def shutdown(*_):
        nonlocal closing
        closing = True
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    Path(CONTROL).unlink(missing_ok=True)
    try:
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(CONTROL)
            listener.listen(8)
            listener.settimeout(.5)
            while not closing:
                service.maintain()
                try:
                    connection, _ = listener.accept()
                except socket.timeout:
                    continue
                with connection:
                    connection.settimeout(3)
                    try:
                        with connection.makefile('rb') as stream:
                            request = json.loads(stream.readline(65537))
                        if request.get('action') == 'chat' and set(request) == {'action', 'chat'}:
                            value = (service.chat.handle(request['chat']) if service.start_deadline is None
                                     else {'ok': False, 'code': 'CODEX_CHAT_UNAVAILABLE'})
                            connection.sendall(json.dumps(value, ensure_ascii=False).encode() + b'\n')
                            continue
                        operation = request.get('operation')
                        marker = None
                        request_hash = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()
                        if request.get('action') in ('restart', 'configure') and isinstance(operation, str) and re.fullmatch(r'[a-f0-9-]{36}', operation):
                            action = request['action']
                            expected = {'action', 'operation'}
                            if action == 'configure':
                                expected |= {'alias', 'model', 'token', 'expected_revision'}
                            if set(request) != expected:
                                raise ValueError('Invalid action')
                            folder = ROOT / 'operations'
                            folder.mkdir(exist_ok=True)
                            marker = folder / (operation + '.json')
                            if marker.exists():
                                value = json.loads(marker.read_bytes())
                                if value.get('requestHash', request_hash) != request_hash:
                                    raise ValueError('Operation conflict')
                                connection.sendall(json.dumps(value).encode() + b'\n')
                                continue
                            marker.write_text(json.dumps({'ok': False, 'error': 'CODEX_RECONCILIATION_REQUIRED', 'requestHash': request_hash}))
                            if action == 'configure':
                                import runtime_codex_model as model
                                model.configure(request, service)
                            else:
                                service.start()
                        elif request != {'action': 'status'}:
                            raise ValueError()
                        value = {'ok': True, 'codex': service.status()}
                        if marker:
                            value['requestHash'] = request_hash
                            fd, temporary = tempfile.mkstemp(dir=marker.parent)
                            with os.fdopen(fd, 'w') as output:
                                json.dump(value, output)
                                output.flush()
                                os.fsync(output.fileno())
                            os.replace(temporary, marker)
                    except Exception as error:
                        value = {'ok': False, 'error': 'CODEX_MODEL_CONFLICT' if str(error) == 'CODEX_MODEL_CONFLICT' else 'CODEX_SERVICE_FAILED'}
                    with contextlib.suppress(OSError):
                        connection.sendall(json.dumps(value).encode() + b'\n')
    finally:
        service.stop()
        bridge.shutdown(); bridge.server_close(); bridge_thread.join(timeout=2)
        Path(CONTROL).unlink(missing_ok=True)


if __name__ == '__main__':
    if sys.argv[1:] == ['serve']:
        serve()
    elif sys.argv[1:2] == ['install'] and len(sys.argv) == 4:
        install(sys.argv[2], sys.argv[3])
    elif sys.argv[1:] == ['configure']:
        request = json.loads(sys.stdin.buffer.read(16385))
        operation = request.pop('operation_id')
        print(json.dumps(rpc('configure', operation, request)))
    elif sys.argv[1:] == ['chat']:
        request = json.loads(sys.stdin.buffer.read(65537))
        from codex_chat_contract import validate
        validate(request)
        print(json.dumps(rpc('chat', payload={'chat': request}), ensure_ascii=False))
    elif sys.argv[1:] == ['health']:
        value = rpc('status')
        raise SystemExit(0 if value.get('ok') and (not value.get('codex', {}).get('installed') or value.get('codex', {}).get('running')) else 1)
    elif sys.argv[1:] == ['status']:
        print(json.dumps(rpc('status')))
    elif sys.argv[1:2] == ['restart'] and len(sys.argv) == 3:
        print(json.dumps(rpc('restart', sys.argv[2])))
    else:
        raise SystemExit(2)
