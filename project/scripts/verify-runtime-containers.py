#!/usr/bin/env python3
"""HOST ONLY: create two disposable offline containers; never change existing services.

Requires --image sha256:<64 hex> for an already present image with /opt/hermes.
Uses tmpfs only, no host mounts, no credentials and no published ports. Cleanup
only targets containers carrying this invocation's unique label. Interrupts such
as SIGKILL or host failure require the operator to remove that run's containers.
"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import inspect
import os
import stat
import subprocess
import sys
import uuid

ROOT = Path(__file__).resolve().parent.parent
LABEL = 'org.happynewmah.p0-run'


class CheckFailed(Exception):
    pass


def docker(*args, stdin=None, timeout=120):
    result = subprocess.run(['docker', *args], input=stdin, text=True, capture_output=True, timeout=timeout)
    if result.returncode:
        # Docker may print configured environment values; never forward raw errors.
        raise CheckFailed('Docker operation failed: ' + args[0])
    return result.stdout


def run_args(image, name, label):
    return ['run', '--detach', '--pull=never', '--name', name, '--label', f'{LABEL}={label}',
        '--user', '10000:10000', '--read-only', '--network', 'none', '--cap-drop', 'ALL',
        '--security-opt', 'no-new-privileges:true', '--pids-limit', '128', '--memory', '1g', '--cpus', '1',
        '--no-healthcheck', '--restart', 'no', '--workdir', '/runtime',
        '--tmpfs', '/runtime:rw,nosuid,nodev,noexec,size=128m,mode=0700,uid=10000,gid=10000',
        '--tmpfs', '/tmp:rw,nosuid,nodev,noexec,size=256m,mode=1777',
        '--entrypoint', '/usr/bin/env', image, '-i',
        'HOME=/runtime', 'HERMES_HOME=/runtime/.hermes', 'PATH=/opt/hermes/.venv/bin:/usr/bin:/bin',
        'LANG=C.UTF-8', 'PYTHONDONTWRITEBYTECODE=1',
        '/opt/hermes/.venv/bin/python', '-I', '-B', '-c', 'import time; time.sleep(600)']


def exec_python(container, source, *args):
    return docker('exec', '-i', container, '/usr/bin/env', '-i',
        'HOME=/runtime', 'HERMES_HOME=/runtime/.hermes', 'PATH=/opt/hermes/.venv/bin:/usr/bin:/bin',
        'LANG=C.UTF-8', 'PYTHONDONTWRITEBYTECODE=1',
        '/opt/hermes/.venv/bin/python', '-I', '-B', '-', *args, stdin=source)


def validate_image_id(image):
    if not isinstance(image, str) or not re.fullmatch(r'sha256:[a-f0-9]{64}', image):
        raise CheckFailed('Image must be an immutable sha256 ID, not a tag')


def validate_runtime(info, image):
    validate_image_id(image)
    config, host = info['Config'], info['HostConfig']
    mounts = info.get('Mounts', [])
    tmpfs = host.get('Tmpfs') or {}
    conditions = [
        info['Image'] == image, config['User'] == '10000:10000', host['ReadonlyRootfs'],
        info.get('State', {}).get('Running') is True,
        host['NetworkMode'] == 'none', not host.get('Privileged'), not host.get('GroupAdd'),
        host.get('PidMode', '') in ('', 'private'), host.get('IpcMode', '') in ('', 'private'),
        host.get('UTSMode', '') in ('', 'private'), host.get('UsernsMode', '') != 'host',
        not host.get('CapAdd'), set(host.get('CapDrop') or []) == {'ALL'},
        'no-new-privileges:true' in (host.get('SecurityOpt') or []),
        not any(option.endswith('=unconfined') or option.endswith(':unconfined')
                for option in (host.get('SecurityOpt') or [])),
        not host.get('PortBindings'), not host.get('Binds'), not host.get('VolumesFrom'),
        not host.get('Devices'), not host.get('DeviceRequests'), not host.get('DeviceCgroupRules'),
        not host.get('Links'), not host.get('ExtraHosts'),
        not config.get('Volumes'),
        set(tmpfs) == {'/runtime', '/tmp'},
        all({'rw', 'nosuid', 'nodev', 'noexec'} <= set(value.split(',')) for value in tmpfs.values()),
        all(m['Type'] == 'tmpfs' and m['Destination'] in ['/runtime', '/tmp'] for m in mounts),
        set((info.get('NetworkSettings', {}).get('Networks') or {})) <= {'none'},
        host.get('RestartPolicy', {}).get('Name') == 'no',
        0 < host.get('PidsLimit', 0) <= 128,
        0 < host.get('Memory', 0) <= 1024 ** 3,
        0 < host.get('NanoCpus', 0) <= 10 ** 9,
    ]
    if not all(conditions):
        raise CheckFailed('Runtime configuration does not match the isolation contract')


def inspect_runtime(container, image):
    validate_runtime(json.loads(docker('inspect', container))[0], image)


EXCLUSIONS = ['.git', '.venv', 'venv', 'node_modules', '__pycache__',
              '.pytest_cache', '.mypy_cache', '.ruff_cache', 'hermes_agent.egg-info']


def validate_lock(lock):
    payload = {key: lock[key] for key in ['schema', 'scope', 'upstream', 'exclusions', 'entries']}
    digest = hashlib.sha256(json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
    if (lock['schema'] != 1 or lock['scope'] != 'installed-source-and-dependency-lockfiles'
            or lock['exclusions'] != EXCLUSIONS or digest != lock['treeSha256']):
        raise CheckFailed('Source lock format or digest mismatch')
    seen = set()
    for entry in lock['entries']:
        path = entry['path']
        if (not isinstance(path, str) or not path or '\\' in path or '\x00' in path
                or any(part in ('', '.', '..') for part in path.split('/'))
                or any(part in EXCLUSIONS for part in path.split('/')) or path in seen
                or not re.fullmatch('[a-f0-9]{64}', entry['sha256'])
                or type(entry['bytes']) is not int or entry['bytes'] < 0
                or type(entry['executable']) is not bool):
            raise CheckFailed('Unsafe or duplicate source lock entry')
        seen.add(path)
    if not seen:
        raise CheckFailed('Empty source inventory')


def verify_source_tree(root, lock):
    # Called both by local negative tests and as trusted stdin code in the image.
    # Dependency/cache directories follow the lock exclusions, but a symlink at
    # any visited location, including an excluded directory, is never accepted.
    root = Path(root)
    if root.is_symlink() or not root.is_dir():
        raise RuntimeError('Source root must be a real directory')
    actual = set()
    def walk(directory):
        for path in directory.iterdir():
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                raise RuntimeError('Symlink in source inventory')
            if stat.S_ISDIR(info.st_mode):
                if path.name not in lock['exclusions']:
                    walk(path)
            elif stat.S_ISREG(info.st_mode):
                actual.add(path.relative_to(root).as_posix())
            else:
                raise RuntimeError('Special file in source inventory')
    walk(root)
    if actual != {entry['path'] for entry in lock['entries']}:
        raise RuntimeError('Source inventory mismatch')
    for entry in lock['entries']:
        fd = os.open(root / entry['path'], os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, 'rb') as handle:
            before = os.fstat(handle.fileno())
            digest = hashlib.file_digest(handle, 'sha256').hexdigest()
            after = os.fstat(handle.fileno())
        if (not stat.S_ISREG(before.st_mode) or before.st_size != entry['bytes']
                or bool(before.st_mode & 0o111) != entry['executable']
                or digest != entry['sha256']
                or (before.st_ino, before.st_size, before.st_mtime_ns) !=
                   (after.st_ino, after.st_size, after.st_mtime_ns)):
            raise RuntimeError('Source bytes or executable bits mismatch')
    return {'verifiedFiles': len(actual), 'exactInventory': True,
            'installedDependenciesVerified': False}


def verify_sources(container, lock):
    validate_lock(lock)
    source = ('import hashlib,json,os,stat\nfrom pathlib import Path\n'
              + inspect.getsource(verify_source_tree)
              + '\nlock=json.loads(' + repr(json.dumps(lock)) + ')\n'
              + "print(json.dumps(verify_source_tree('/opt/hermes', lock)))\n")
    return json.loads(exec_python(container, source))


def remove_owned_container(container, token):
    info = json.loads(docker('inspect', container))[0]
    if (info['Config'].get('Labels', {}).get(LABEL) != token
            or info.get('Name') != '/' + container
            or not re.fullmatch(r'[a-f0-9]{64}', info.get('Id', ''))):
        raise CheckFailed('Cleanup ownership mismatch')
    # Delete immutable ID, not the reusable name, after verifying the run label.
    docker('rm', '-f', '-v', info['Id'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', required=True, help='Immutable local image ID: sha256:...')
    args = parser.parse_args()
    try:
        validate_image_id(args.image)
    except CheckFailed as error:
        parser.error(str(error))
    if not shutil.which('docker'):
        parser.error('Docker is unavailable here. Run on the deployment host; do not mount its socket into the app.')
    token = uuid.uuid4().hex
    containers = [f'hm-p0-{token}-{suffix}' for suffix in ['a', 'b']]
    report = {'scope': 'offline_container_isolation_only', 'ok': False, 'imageId': args.image,
              'runId': token, 'runtimeIntegrationAllowed': False, 'containers': [], 'cleanup': []}
    created = []
    try:
        image = json.loads(docker('image', 'inspect', args.image))[0]
        if image['Id'] != args.image or image['Config'].get('Volumes'):
            raise CheckFailed('Image identity mismatch or implicit VOLUME declarations; use a reviewed runtime image without inherited volumes')
        # Never instantiate an image that embeds secrets in environment metadata.
        if any(re.search(r'(KEY|TOKEN|PASSWORD|SECRET|CREDENTIAL)', value.partition('=')[0], re.I)
               and value.partition('=')[2] for value in image['Config'].get('Env', [])):
            raise CheckFailed('Image environment may contain secrets; provide a clean runtime image')
        lock = json.loads((ROOT / 'docs/hermes-build-lock.json').read_text())
        validate_lock(lock)
        report['sourceCommit'] = lock['upstream']['commit']
        report['sourceTreeSha256'] = lock['treeSha256']
        markers = [uuid.uuid4().hex, uuid.uuid4().hex]
        for container, marker in zip(containers, markers):
            # Track the unique name before run so timeout/partial creation is cleaned.
            created.append(container)
            docker(*run_args(args.image, container, token))
            inspect_runtime(container, args.image)
            exec_python(container, "from pathlib import Path; import sys; Path('/runtime/owner').write_text(sys.argv[1])", marker)
        for index, container in enumerate(containers):
            source_result = verify_sources(container, lock)
            probe = json.loads(exec_python(container, (ROOT / 'deployment/p0/container-probe.py').read_text(), json.dumps({'own': markers[index], 'peer': markers[1-index]})))
            native = json.loads(exec_python(container, (ROOT / 'scripts/verify-hermes-native.py').read_text()))
            if not probe.get('ok') or not native.get('ok'):
                raise CheckFailed('Container or native acceptance failed')
            report['containers'].append({'slot': index, 'source': source_result, 'isolation': probe, 'native': native})
        for kind in ['mnt', 'pid', 'net']:
            identities = [result['isolation']['namespaces'][kind] for result in report['containers']]
            if len(set(identities)) != 2:
                raise CheckFailed('Disposable containers share an isolation namespace')
        report['ok'] = True
    except (CheckFailed, subprocess.TimeoutExpired, OSError, ValueError, KeyError, TypeError, IndexError) as error:
        report['error'] = str(error) if isinstance(error, CheckFailed) else type(error).__name__
    finally:
        for container in created:
            try:
                remove_owned_container(container, token)
                report['cleanup'].append({'name': container, 'removed': True})
            except (CheckFailed, ValueError, KeyError, OSError, subprocess.TimeoutExpired, TypeError, IndexError):
                report['cleanup'].append({'name': container, 'removed': False})
                report['ok'] = False
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if report['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
