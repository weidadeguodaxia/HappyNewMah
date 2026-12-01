#!/usr/bin/env python3
"""Host-only Feishu wizard backup/verification. Does not mutate user runtimes.

Use a root-private release directory prepared with runtime-before.json. The
manager is stopped for backup; migrate/restart through managerctl afterwards.
"""
import argparse
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

DOCKER = ['/usr/bin/docker', '--host', 'unix:///var/run/docker.sock']
KEY = '/home/lion/.config/happynewmah/channel-credentials.key'


def run(args, *, stdin=None, stdout=subprocess.PIPE):
    result = subprocess.run(args, stdin=stdin, stdout=stdout, stderr=subprocess.PIPE, timeout=120)
    if result.returncode:
        raise RuntimeError('Release command failed; inspect sanitized deployment state')
    return result.stdout


def backup(root):
    state = subprocess.run([*DOCKER, 'exec', '--user', '3122:3122', 'happynewmah-manager', 'managerctl', 'status'], capture_output=True, timeout=30)
    if state.returncode not in (0, 3) or b'STOPPED' not in state.stdout:
        raise RuntimeError('Platform must be stopped for the database backup')
    dump = root / 'before-004.dump'
    with dump.open('xb') as file:
        run([*DOCKER, 'exec', '--user', 'postgres', 'happynewmah-postgresql', 'sh', '-ec',
             'exec pg_dump --format=custom --no-owner --no-acl --username="${POSTGRES_USER:-postgres}" --dbname=happynewmah'], stdout=file)
    if not dump.stat().st_size:
        raise RuntimeError('Empty database backup')
    with dump.open('rb') as file:
        run([*DOCKER, 'exec', '-i', '--user', 'postgres', 'happynewmah-postgresql', 'pg_restore', '--list'], stdin=file, stdout=subprocess.DEVNULL)
    sources = root / 'application-source.tar'
    with sources.open('xb') as file:
        run([*DOCKER, 'exec', '--user', '3122:3122', 'happynewmah-manager', 'tar', '--exclude=__pycache__', '--exclude=*.pyc',
             '-cpf', '-', '-C', '/workspace/HappyNewMah', 'AGENTS.md', 'backend', 'frontend/src', 'frontend/dist',
             'migrations', 'requirements.txt', 'requirements.lock', 'pyproject.toml', 'package.json', 'package-lock.json'], stdout=file)
    # The private key backup is kept outside the DB/source release directory.
    keys = Path('/root/happynewmah-channel-key-backups')
    keys.mkdir(mode=0o700, exist_ok=True)
    if keys.is_symlink() or keys.stat().st_uid != 0 or stat.S_IMODE(keys.stat().st_mode) != 0o700:
        raise RuntimeError('Unsafe private key backup directory')
    key_backup = keys / (root.name + '.key')
    probe = "import os,stat; p='" + KEY + "'; s=os.lstat(p); assert stat.S_ISREG(s.st_mode) and s.st_uid==3122 and stat.S_IMODE(s.st_mode)==0o600"
    run([*DOCKER, 'exec', '--user', '3122:3122', 'happynewmah-manager', '/usr/local/bin/python3', '-c', probe])
    with key_backup.open('xb') as file:
        run([*DOCKER, 'exec', '--user', '3122:3122', 'happynewmah-manager', 'cat', KEY], stdout=file)
    if not 40 <= key_backup.stat().st_size <= 128:
        raise RuntimeError('Private key backup size invalid')
    result = {'databaseBackup': str(dump), 'databaseBackupReadable': True,
              'databaseBytes': dump.stat().st_size, 'applicationSnapshot': str(sources),
              'keyBackupPath': str(key_backup), 'keyBackedUpSeparately': True,
              'keyMaterialPrinted': False, 'userRuntimeChanged': False}
    (root / 'backup-verification.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result))


def verify(root):
    sys.path.insert(0, '/usr/local/lib/happynewmah-runtime')
    import host_controller as hc
    before = json.loads((root / 'runtime-before.json').read_bytes())
    controller = hc.Controller(hc.load_config('/etc/happynewmah-runtime/config.json'))
    with controller.locked():
        rec = controller.load(before['owner'])
        obj = controller.owned(rec, 'container')
        controller.owned(rec, 'volume')
        observed = controller.profile(rec, {'operation': 'list'})['runtime_observations']
        if (rec['container_id'] != before['containerId'] or rec['image'] != before['image']
                or observed != before['observations'] or not obj['State']['Running']
                or obj['HostConfig']['NetworkMode'] != before['network']):
            raise RuntimeError('Existing runtime state changed during platform release')
        code = """import json,sys,urllib.request
from pathlib import Path
sys.path.insert(0,'/usr/local/lib/happynewmah')
from runtime_online import local_endpoint
_,port,key=local_endpoint(Path('/runtime/home/.hermes'))
request=urllib.request.Request('http://127.0.0.1:'+str(port)+'/health',headers={'Authorization':'Bearer '+key})
with urllib.request.urlopen(request,timeout=8) as response:print(json.dumps({'status':response.status,'port':port}))
"""
        health = json.loads(controller.command(['exec', '-i', '--user', '10000:10000', rec['container_id'], hc.PYTHON, '-I', '-B', '-'], code.encode()))
        if health['status'] != 200:
            raise RuntimeError('Existing Gateway health check failed')
    result = {'containerIdUnchanged': True, 'runtimeImageUnchanged': True, 'network': before['network'],
              'observations': observed, 'containerRunning': True,
              'containerHealth': obj['State'].get('Health', {}).get('Status'), 'gatewayHealth': health,
              'modelInferenceRequested': False, 'feishuConnectionAttempted': False}
    (root / 'runtime-after.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=['backup', 'verify'])
    parser.add_argument('release', type=Path)
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise RuntimeError('Run on the Docker host as root')
    root = args.release
    if root.parent != Path('/root/happynewmah-releases') or root.is_symlink() or not root.is_dir():
        raise RuntimeError('Invalid private release directory')
    os.umask(0o077)
    {'backup': backup, 'verify': verify}[args.phase](root)


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print(json.dumps({'ok': False, 'errorType': type(error).__name__, 'code': getattr(error, 'code', 'RELEASE_CHECK_FAILED')}))
        sys.exit(1)
