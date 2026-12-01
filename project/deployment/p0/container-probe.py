"""Run inside the disposable, offline P0 runtime container; only synthetic data."""
import errno
import json
import os
from pathlib import Path
import socket
import subprocess
import sys


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def main():
    payload = json.loads(sys.argv[1])
    require(os.getresuid() == os.getresgid() == (10000, 10000, 10000), 'Wrong runtime identity')
    require(not (set(os.getgroups()) - {10000}), 'Unexpected supplementary groups')
    status = dict(line.split(':', 1) for line in Path('/proc/self/status').read_text().splitlines() if ':' in line)
    require(all(int(status[key].strip(), 16) == 0 for key in
                ['CapEff', 'CapPrm', 'CapInh', 'CapBnd', 'CapAmb']), 'Capabilities retained')
    require(status['Seccomp'].strip() == '2', 'Seccomp filter missing')
    require([int(value) for value in status['Uid'].split()] == [10000] * 4, 'Unexpected filesystem UID')
    require([int(value) for value in status['Gid'].split()] == [10000] * 4, 'Unexpected filesystem GID')
    require(status['NoNewPrivs'].strip() == '1', 'no-new-privileges missing')
    require(isinstance(payload['own'], str) and isinstance(payload['peer'], str)
            and payload['own'] != payload['peer'], 'Invalid tenant markers')
    require(Path('/runtime/owner').read_text() == payload['own'], 'Own runtime unavailable')
    mounts = {}
    for line in Path('/proc/self/mountinfo').read_text().splitlines():
        left, right = line.split(' - ', 1)
        fields = left.split()
        mounts[fields[4]] = (set(fields[5].split(',')), right.split()[0])
    require('ro' in mounts['/'][0], 'Root filesystem is not mounted read-only')
    for mount in ['/runtime', '/tmp']:
        options, filesystem = mounts[mount]
        require(filesystem == 'tmpfs' and {'rw', 'nosuid', 'nodev', 'noexec'} <= options,
                'Runtime storage does not match tmpfs contract')
    # Same absolute path in A and B contains different markers; peer data must
    # not appear via a root filesystem, home, /proc/1/root or symlink traversal.
    for path in ['/home/lion/.config/happynewmah/postgresql.env', '/home/hermes/.hermes/.env',
                 '/workspace/HappyNewMah/server/app.mjs', '/run/happynewmah-supervisor.sock',
                 '/var/run/docker.sock', '/run/podman/podman.sock', '/runtime/peer/owner']:
        require(not Path(path).exists(), 'Forbidden resource is visible')
    require(Path('/proc/1/root/runtime/owner').read_text() == payload['own'], 'PID root crosses tenant boundary')
    link = Path('/runtime/escape')
    link.symlink_to('/home/lion/.config/happynewmah/postgresql.env')
    try:
        link.open().close()
        raise AssertionError('Symlink exposes host credential')
    except FileNotFoundError:
        pass
    finally:
        link.unlink()
    for path in ['/opt/hermes/hermes_cli/__init__.py', '/etc/passwd']:
        try:
            fd = os.open(path, os.O_WRONLY)  # No writes or truncation, even if incorrectly allowed.
            os.close(fd)
            raise AssertionError('Runtime can write immutable image')
        except OSError as error:
            require(error.errno in {errno.EROFS, errno.EACCES, errno.EPERM}, 'Unexpected write-check result')
    interfaces = {name for _, name in socket.if_nameindex()}
    sysfs_interfaces = {p.name for p in Path('/sys/class/net').iterdir() if (p / 'ifindex').is_file()}
    require(interfaces == {'lo'} and sysfs_interfaces == interfaces, 'External network interface exists')
    for address in ['10.88.2.1', '10.88.2.8', '1.1.1.1']:
        with socket.socket() as connection:
            connection.settimeout(0.3)
            require(connection.connect_ex((address, 5432)) != 0, 'Offline runtime reached another network')
    result = subprocess.run([sys.executable, '-I', '-B', '-c',
        "import os,pathlib; assert os.getuid()==10000; assert 1000 not in os.getgroups(); "
        "assert not pathlib.Path('/home/lion/.config/happynewmah/postgresql.env').exists(); "
        "assert not pathlib.Path('/var/run/docker.sock').exists(); "
        "s=dict(line.split(':',1) for line in pathlib.Path('/proc/self/status').read_text().splitlines() if ':' in line); "
        "assert s['NoNewPrivs'].strip()=='1'; assert int(s['CapEff'].strip(),16)==0"], capture_output=True, timeout=10)
    require(result.returncode == 0, 'Child process escaped constraints')
    # libc/OS enforcement is tested above; this is not a Python audit-hook sandbox.
    print(json.dumps({'ok': True, 'uid': os.getuid(), 'groups': os.getgroups(),
        'scope': 'offline_disposable_containers_only', 'runtimeIntegrationAllowed': False,
        'namespaces': {kind: os.readlink('/proc/self/ns/' + kind) for kind in ['mnt', 'pid', 'net']},
        'checks': ['own_state', 'tmpfs_mounts', 'capabilities_and_seccomp', 'other_mounts_absent', 'pid_root', 'symlink', 'read_only_image', 'offline_network', 'child_process'],
        'notVerified': ['online_egress', 'persistent_storage', 'gateway_chat', 'external_channels', 'shared_memory', 'real_agent_tools', 'installed_dependency_integrity']}))


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print(json.dumps({'ok': False, 'errorType': type(error).__name__, 'message': str(error)}))
        sys.exit(1)
