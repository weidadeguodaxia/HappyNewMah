#!/usr/bin/env python3
"""Deploy the owner-bound site Agent bridge without rebuilding tenant containers.

The release directory contains pre-edit backend/AGENTS backups plus the actual
test evidence. No database rollback or tenant data replacement is performed.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import stat
import subprocess

PROJECT = Path(__file__).resolve().parents[1]
ROOT = PROJECT.parent
RELEASE = ROOT / 'deployment-archives/site-agent-publishing-20261107'
HOST_MODULE = Path('/usr/local/lib/happynewmah-runtime/host_environment.py')
GATEWAY_MODULE = Path('/usr/local/lib/happynewmah-runtime/site_gateway.py')
BROKER = Path('/usr/local/lib/happynewmah-site-agent/broker.py')
UNIT = Path('/etc/systemd/system/happynewmah-site-agent.service')
CONFIG = Path('/etc/happynewmah-sites/site-agent.json')
HOST_KEY = Path('/etc/happynewmah-sites/site-agent-bridge.key')
MANAGER_KEY = ROOT / '.lion-home/.config/happynewmah/site-agent-bridge.key'
SOURCE_PATHS = ('backend/app.py', 'backend/sites.py', 'backend/site_agent.py',
                'codex/AGENTS.md', 'codex/bin/hnm-sites',
                'codex/skills/site-publishing/SKILL.md')


def run(arguments, **kwargs):
    return subprocess.run(arguments, check=True, **kwargs)


def manager(action):
    run(['docker', 'exec', '-u', 'lion', 'happynewmah-manager', 'managerctl', action],
        capture_output=True)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def atomic(source, target, mode=0o644, uid=0, gid=0):
    pending = target.with_name(target.name + '.site-agent-new')
    if os.path.lexists(pending):
        raise RuntimeError('Stale deployment temporary file; inspect before retry')
    descriptor = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(descriptor, 'wb') as output:
            output.write(source if isinstance(source, bytes) else source.read_bytes())
            output.flush()
            os.fsync(output.fileno())
        os.chown(pending, uid, gid)
        pending.chmod(mode)
        pending.replace(target)
    finally:
        pending.unlink(missing_ok=True)


def key_bytes(path, owner):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(descriptor, 'rb') as handle:
        info = os.fstat(handle.fileno())
        value = handle.read(129).strip()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != owner
            or stat.S_IMODE(info.st_mode) != 0o600 or len(value) != 64
            or any(c not in b'0123456789abcdef' for c in value)):
        raise RuntimeError('Invalid private site Agent key')
    return value


def prepare_keys():
    if os.path.lexists(HOST_KEY):
        value = key_bytes(HOST_KEY, 0)
    elif os.path.lexists(MANAGER_KEY):
        value = key_bytes(MANAGER_KEY, 3122)
    else:
        value = secrets.token_hex(32).encode()
    for path, uid, gid in ((HOST_KEY, 0, 0), (MANAGER_KEY, 3122, 3122)):
        if os.path.lexists(path):
            if key_bytes(path, uid) != value:
                raise RuntimeError('Private site Agent keys differ; refusing overwrite')
        else:
            atomic(value + b'\n', path, 0o600, uid, gid)


def activate():
    backup = RELEASE / 'backup'
    state = RELEASE / 'release.json'
    if state.exists():
        raise RuntimeError('Release already attempted; inspect saved state before continuing')
    for path in (backup / 'backend/app.py', backup / 'backend/sites.py',
                 backup / 'AGENTS.md', backup / 'host_environment.py'):
        if not path.is_file() or path.is_symlink():
            raise RuntimeError('Pre-edit rollback material missing')
    proof = json.loads((RELEASE / 'verification.json').read_bytes())
    isolated = json.loads((RELEASE / 'isolated-verification.json').read_bytes())
    if not proof.get('passed') or not isolated.get('passed') or isolated.get('cleanupErrors'):
        raise RuntimeError('Successful automated and real container verification required')
    paths = list(SOURCE_PATHS)
    paths += [str(p.relative_to(PROJECT)) for p in
              (PROJECT / 'codex/skills/site-publishing').rglob('*') if p.is_file()
              and str(p.relative_to(PROJECT)) not in paths]
    for relative in paths:
        if not (PROJECT / relative).is_file() or (PROJECT / relative).is_symlink():
            raise RuntimeError('Unexpected release source')
    (PROJECT / 'codex/bin/hnm-sites').chmod(0o755)
    source_hashes = {name: digest(PROJECT / name) for name in paths}
    source_hashes['deployment/environment/host_environment.py'] = digest(PROJECT / 'deployment/environment/host_environment.py')
    source_hashes['deployment/sites/site_gateway.py'] = digest(PROJECT / 'deployment/sites/site_gateway.py')
    source_hashes['deployment/site_agent/broker.py'] = digest(PROJECT / 'deployment/site_agent/broker.py')
    source_hashes['deployment/site_agent/happynewmah-site-agent.service'] = digest(PROJECT / 'deployment/site_agent/happynewmah-site-agent.service')
    if proof.get('sourceHashes') != source_hashes:
        raise RuntimeError('Release sources differ from the verified build')
    record = {'activated': False, 'tenantRebuild': False, 'databaseMigration': False,
              'sourceHashes': source_hashes}
    state.write_text(json.dumps(record, indent=2))
    state.chmod(0o600)
    try:
        manager('stop')
        with (backup / 'platform-before-activate.dump').open('wb') as output:
            run(['docker', 'exec', '-u', 'postgres', 'happynewmah-postgresql',
                 'pg_dump', '-Fc', '--no-owner', '--no-acl', '-d', 'happynewmah'], stdout=output)
        run(['docker', 'exec', '-i', '-u', 'postgres', 'happynewmah-postgresql',
             'pg_restore', '--list'], input=(backup / 'platform-before-activate.dump').read_bytes(),
            stdout=subprocess.DEVNULL)
        shutil.copytree('/var/lib/happynewmah-runtime', backup / 'registry', symlinks=True)
        shutil.copy2(GATEWAY_MODULE, backup / 'site_gateway.py')
        for name, path in (('previous-service', UNIT), ('previous-config', CONFIG)):
            if path.exists():
                shutil.copy2(path, backup / name)
        prepare_keys()
        BROKER.parent.mkdir(mode=0o755, exist_ok=True)
        atomic(PROJECT / 'deployment/site_agent/broker.py', BROKER)
        atomic(PROJECT / 'deployment/site_agent/happynewmah-site-agent.service', UNIT)
        atomic(json.dumps({'socket': str(ROOT / '.lion-home/.config/happynewmah/model-routing.sock'),
                           'key_file': str(HOST_KEY)}).encode(), CONFIG, 0o600)
        run(['systemctl', 'stop', 'happynewmah-runtime.service'])
        atomic(PROJECT / 'deployment/environment/host_environment.py', HOST_MODULE)
        atomic(PROJECT / 'deployment/sites/site_gateway.py', GATEWAY_MODULE)
        run(['systemctl', 'start', 'happynewmah-runtime.service'])
        run(['systemctl', 'restart', 'happynewmah-site-gateway.service'])
        manager('start')
        run(['systemctl', 'daemon-reload'])
        run(['systemctl', 'enable', '--now', 'happynewmah-site-agent.service'])
        run(['systemctl', 'is-active', '--quiet', 'happynewmah-site-agent.service'])
        record['activated'] = True
        state.write_text(json.dumps(record, indent=2))
        print(json.dumps({'activated': True, 'tenantRebuild': False, 'databaseMigration': False}))
    except BaseException:
        # Preserve new business writes. Never restore the old database dump.
        record['activationFailed'] = True
        state.write_text(json.dumps(record, indent=2))
        rollback(check_changes=False)
        raise


def rollback(check_changes=True):
    backup = RELEASE / 'backup'
    state = RELEASE / 'release.json'
    record = json.loads(state.read_bytes())
    if check_changes:
        for name, expected in record['sourceHashes'].items():
            path = PROJECT / name
            if not path.is_file() or digest(path) != expected:
                raise RuntimeError('Source changed after release; separate edits before rollback: ' + name)
    subprocess.run(['systemctl', 'disable', '--now', 'happynewmah-site-agent.service'],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    manager('stop')
    run(['systemctl', 'stop', 'happynewmah-runtime.service'])
    atomic(backup / 'host_environment.py', HOST_MODULE)
    atomic(backup / 'host_environment.py', PROJECT / 'deployment/environment/host_environment.py')
    if (backup / 'site_gateway.py').exists():
        atomic(backup / 'site_gateway.py', GATEWAY_MODULE)
        atomic(backup / 'site_gateway.py', PROJECT / 'deployment/sites/site_gateway.py')
    for name in ('app.py', 'sites.py'):
        atomic(backup / 'backend' / name, PROJECT / 'backend' / name)
    atomic(backup / 'AGENTS.md', PROJECT / 'codex/AGENTS.md')
    for name in record['sourceHashes']:
        if name == 'backend/site_agent.py' or name.startswith('codex/bin/') or name.startswith('codex/skills/site-publishing/'):
            path = PROJECT / name
            if path.is_file() and digest(path) == record['sourceHashes'][name]:
                path.unlink()
    for name, path in (('previous-service', UNIT), ('previous-config', CONFIG)):
        if (backup / name).exists():
            atomic(backup / name, path, 0o600 if path == CONFIG else 0o644)
    run(['systemctl', 'daemon-reload'])
    run(['systemctl', 'start', 'happynewmah-runtime.service'])
    run(['systemctl', 'restart', 'happynewmah-site-gateway.service'])
    manager('start')
    record['rolledBack'] = True
    record['dataAndCredentialsPreserved'] = True
    state.write_text(json.dumps(record, indent=2))
    print(json.dumps({'rolledBack': True, 'dataAndCredentialsPreserved': True}))


if __name__ == '__main__':
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=('activate', 'rollback'))
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise SystemExit('Host release requires root')
    globals()[args.phase]()
