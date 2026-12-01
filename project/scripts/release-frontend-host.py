#!/usr/bin/env python3
"""Host-only frontend release: publish, build, dev, rollback RELEASE_ID, or status."""
import argparse
import ctypes
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import time

PROJECT = Path(__file__).resolve().parents[1]
LIVE = PROJECT / 'frontend/dist'
STAGING = PROJECT / '.frontend-releases'
ARCHIVES = PROJECT.parent / 'deployment-archives/frontend-releases'
MODE = Path('/etc/happynewmah-sites/conf.d/frontend-mode.json')
GATEWAY = Path('/usr/local/lib/happynewmah-runtime/site_gateway.py')
CONTAINER = 'happynewmah-manager'
CONTAINER_ROOT = Path('/workspace/HappyNewMah')


def run(args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def atomic(path, data):
    pending = path.with_name(path.name + '.pending-' + secrets.token_hex(4))
    try:
        with pending.open('xb') as output:
            os.chmod(pending, 0o600)
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)


def current_mode():
    try:
        descriptor = os.open(MODE, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return 'development'
    with os.fdopen(descriptor, 'rb') as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
            raise RuntimeError('Unsafe frontend mode file')
        data = source.read(129)
        if len(data) > 128:
            raise RuntimeError('Frontend mode file is too large')
        value = json.loads(data)
    if value not in ({'mode': 'development'}, {'mode': 'production'}):
        raise RuntimeError('Invalid frontend mode')
    return value['mode']


def set_mode(mode):
    if mode not in ('development', 'production'):
        raise ValueError('Invalid frontend mode')
    atomic(MODE, json.dumps({'mode': mode}).encode() + b'\n')


def exchange(first, second):
    """Linux RENAME_EXCHANGE keeps frontend/dist available throughout a release."""
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.renameat2(-100, os.fsencode(first), -100, os.fsencode(second), 2):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def bundle(path):
    if path.is_symlink() or not path.is_dir():
        raise RuntimeError('Expected a real frontend bundle directory')
    paths = sorted(path.rglob('*'))
    if any(p.is_symlink() for p in paths):
        raise RuntimeError('Frontend bundles must not contain symlinks')
    index = (path / 'index.html').read_bytes()
    references = re.findall(rb'(?:src|href)="(/assets/[^"?]+)"', index)
    if b'/@vite/client' in index or not references:
        raise RuntimeError('Expected a production index with generated assets')
    for reference in references:
        asset = path / reference.decode().lstrip('/')
        if not asset.resolve().is_relative_to(path.resolve()) or not asset.is_file():
            raise RuntimeError('Missing or invalid generated asset')
    digest = hashlib.sha256()
    for item in paths:
        if item.is_file():
            digest.update(str(item.relative_to(path)).encode() + b'\0')
            digest.update(hashlib.sha256(item.read_bytes()).digest())
    return index, references, digest.hexdigest()


def fetch(path):
    result = run(['curl', '--silent', '--show-error', '--noproxy', '*',
                  '--max-time', '3', '--resolve', 'hnm.151051.xyz:8443:127.0.0.1',
                  '--write-out', '\n%{http_code}',
                  'https://hnm.151051.xyz:8443' + path], capture_output=True)
    body, status_code = result.stdout.rsplit(b'\n', 1)
    return int(status_code), body


def verify(mode, expected=None, timeout=30):
    deadline = time.monotonic() + timeout
    while True:
        try:
            code, body = fetch('/')
            correct = b'/@vite/client' in body if mode == 'development' else body == expected
            if code == 200 and correct:
                health_code, health = fetch('/api/health')
                session_code, _ = fetch('/api/session')
                if health_code != 200 or not json.loads(health).get('ok') or session_code != 401:
                    raise RuntimeError('API health or unauthenticated session check failed')
                if mode == 'production':
                    for reference in bundle(LIVE)[1]:
                        asset_code, asset = fetch(reference.decode())
                        if asset_code != 200 or asset != (LIVE / reference.decode().lstrip('/')).read_bytes():
                            raise RuntimeError('Published asset verification failed')
                run(['nginx', '-t', '-c', '/etc/happynewmah-sites/nginx.conf'], capture_output=True)
                return
        except (OSError, ValueError, subprocess.CalledProcessError):
            pass
        if time.monotonic() >= deadline:
            raise RuntimeError('Frontend mode did not become healthy within 30 seconds')
        time.sleep(0.5)


def transition(mode, candidate=None, commit=lambda: None):
    previous = current_mode()
    original = MODE.read_bytes() if MODE.exists() else None
    expected = (candidate or LIVE).joinpath('index.html').read_bytes() if mode == 'production' else None
    swapped = False
    try:
        if candidate is not None:
            exchange(LIVE, candidate)
            swapped = True
        set_mode(mode)
        verify(mode, expected)
        commit()
    except BaseException as error:
        try:
            if swapped:
                exchange(LIVE, candidate)
            if original is None:
                MODE.unlink(missing_ok=True)
            else:
                atomic(MODE, original)
            verify(previous, (LIVE / 'index.html').read_bytes() if previous == 'production' else None)
        except BaseException as recovery:
            raise RuntimeError(f'Operation failed ({error}); recovery failed ({recovery}); inspect saved release material') from recovery
        raise RuntimeError(f'Operation failed ({error}); previous frontend bundle and mode restored') from error


def build():
    identifier = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ-') + secrets.token_hex(3)
    archive = ARCHIVES / identifier
    archive.mkdir(parents=True, mode=0o700)
    os.chmod(ARCHIVES, 0o700)
    STAGING.mkdir(mode=0o755, exist_ok=True)
    stage = STAGING / identifier
    stage.mkdir(mode=0o755)
    os.chown(stage, 3122, 0)
    output = stage / 'dist'
    prefix = ['docker', 'exec', '-u', 'lion', '-w', str(CONTAINER_ROOT), CONTAINER]
    started = time.monotonic()
    print(f'Building {identifier}; log: {archive / "build.log"}', flush=True)
    with (archive / 'build.log').open('wb') as log:
        run([*prefix, 'npm', 'run', 'check:frontend'], stdout=log, stderr=subprocess.STDOUT)
        run([*prefix, 'node', 'node_modules/vite/bin/vite.js', 'build', '--config',
             'frontend/vite.config.ts', 'frontend', '--outDir',
             str(CONTAINER_ROOT / output.relative_to(PROJECT))], stdout=log, stderr=subprocess.STDOUT)
    # Keep previous hashed chunks available to pages opened before this release.
    if LIVE.exists():
        bundle(LIVE)
        for old in (LIVE / 'assets').rglob('*'):
            destination = output / old.relative_to(LIVE)
            if old.is_file() and not destination.exists():
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(old, destination)
    _, _, digest = bundle(output)
    record = {'id': identifier, 'status': 'prepared', 'digest': digest,
              'previous_mode': current_mode(), 'build_seconds': round(time.monotonic() - started, 2)}
    atomic(archive / 'release.json', json.dumps(record, indent=2).encode())
    print(f'Prepared {identifier}; build log: {archive / "build.log"}', flush=True)
    return archive, output, record


def preflight(require_gateway=True):
    if require_gateway:
        if b'frontend-mode.json' not in GATEWAY.read_bytes():
            raise RuntimeError('Install the current site_gateway.py before using this script')
        run(['systemctl', 'is-active', '--quiet', 'happynewmah-site-gateway.service',
             'happynewmah-sites-nginx.service'])
    # The host and container must refer to the same source, not an image copy.
    mounts = json.loads(run(['docker', 'inspect', CONTAINER, '--format', '{{json .Mounts}}'],
                            capture_output=True).stdout)
    if not any(Path(m['Source']).resolve() == PROJECT and m['Destination'] == str(CONTAINER_ROOT)
               and m.get('RW') for m in mounts):
        raise RuntimeError('Expected read/write project bind mount is missing')
    current_mode()
    bundle(LIVE)


def rollback(identifier):
    archive = ARCHIVES / identifier
    record = json.loads((archive / 'release.json').read_bytes())
    if record['status'] != 'published' or bundle(LIVE)[2] != record['digest']:
        raise RuntimeError('Release is not current; refusing to overwrite another frontend version')
    output = STAGING / identifier / 'dist'
    bundle(output)
    record['status'] = 'rolled_back'
    transition(record['previous_mode'], output, lambda: atomic(archive / 'release.json', json.dumps(record, indent=2).encode()))
    print(f'Rolled back {identifier}; mode: {record["previous_mode"]}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('publish', 'build', 'dev', 'rollback', 'status'))
    parser.add_argument('release', nargs='?')
    parser.add_argument('--dry-run', action='store_true', help='show actions without changing files or services')
    options = parser.parse_args()
    if (options.action == 'rollback') != bool(options.release):
        parser.error('Only rollback takes a required RELEASE_ID')
    if options.release and not re.fullmatch(r'\d{8}T\d{6}Z-[a-f0-9]{6}', options.release):
        parser.error('Invalid RELEASE_ID')
    if os.geteuid() != 0:
        parser.error('Run on the host as root (sudo python3 scripts/release-frontend-host.py ...)')
    if options.action == 'status':
        code, body = fetch('/')
        actual = ('development' if b'/@vite/client' in body else 'production') if code == 200 else 'unavailable'
        print(f'Configured: {current_mode()}; serving: {actual}; HTTP: {code}')
        return
    if options.dry_run:
        print(f'Dry run: {options.action}; current mode: {current_mode()}; no changes')
        if options.action in ('build', 'publish'):
            print('TypeScript check -> isolated Vite build -> retain old hashed assets -> save release record')
        if options.action == 'publish':
            print('Atomic dist exchange -> production (4174) -> verify TLS page/assets/API; restore on failure')
        elif options.action == 'dev':
            print('Ensure frontend-dev running -> development (5173) -> verify TLS page/API; restore on failure')
        elif options.action == 'rollback':
            print(f'Restore bundle and mode preceding {options.release}; reject if another release replaced it')
        return
    descriptor = os.open('/run/lock/happynewmah-frontend-release.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, 'w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('Another frontend release is running') from None
        preflight(require_gateway=options.action != 'build')
        if options.action in ('build', 'publish'):
            archive, output, record = build()
            if options.action == 'publish':
                record['status'] = 'published'
                transition('production', output, lambda: atomic(archive / 'release.json', json.dumps(record, indent=2).encode()))
                print(f'Published {record["id"]}; rollback: {__file__} rollback {record["id"]}')
        elif options.action == 'dev':
            prefix = ['docker', 'exec', CONTAINER, 'supervisorctl', '-c', '/etc/supervisor/happynewmah-manager.conf']
            result = subprocess.run([*prefix, 'status', 'frontend-dev'], capture_output=True)
            if b'RUNNING' not in result.stdout:
                run([*prefix, 'start', 'frontend-dev'])
            transition('development')
            print('Development mode active (5173); production bundle retained')
        else:
            rollback(options.release)


if __name__ == '__main__':
    try:
        main()
    except (Exception, KeyboardInterrupt) as error:
        raise SystemExit(f'Frontend release failed: {error}')
