#!/usr/bin/env python3
"""Validate and deploy only the HappyNewMah lineage, with failure rollback."""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

CONFIG = Path('/etc/happynewmah-sites/ingress.json')
LINEAGE = Path('/etc/letsencrypt/live/happynewmah')
LOCAL_TLS = Path('/etc/happynewmah-sites/tls')
REMOTE_TLS = Path('/etc/nginx/happynewmah/tls')
CERT_FILES = ('fullchain.pem', 'privkey.pem')


def run(args, **kwargs):
    kwargs.setdefault('timeout', 90)
    return subprocess.run(args, check=True, **kwargs)


def validate_certificate(directory):
    """Reject expired, wrong-host, untrusted or mismatched certificate pairs."""
    certificate, key = (str(directory / name) for name in CERT_FILES)
    for arguments in (
        ['openssl', 'x509', '-checkend', '86400', '-noout', '-in', certificate],
        ['openssl', 'x509', '-checkhost', 'hnm.151051.xyz', '-noout', '-in', certificate],
        ['openssl', 'x509', '-checkhost', 'renewal-probe.site.hnm.151051.xyz', '-noout', '-in', certificate],
        ['openssl', 'verify', '-CAfile', '/etc/ssl/certs/ca-certificates.crt',
         '-untrusted', certificate, certificate],
    ):
        run(arguments, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    certificate_public_key = run(
        ['openssl', 'x509', '-pubkey', '-noout', '-in', certificate], capture_output=True,
    ).stdout
    key_public_key = run(
        ['openssl', 'pkey', '-pubout', '-in', key], capture_output=True,
    ).stdout
    if not certificate_public_key or certificate_public_key != key_public_key:
        raise RuntimeError('HappyNewMah certificate and private key do not match')


def atomic_copy(source, target):
    """Never publish partially written PEM files or inherit permissive modes."""
    descriptor, name = tempfile.mkstemp(prefix='.' + target.name + '-', dir=target.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, 'wb') as output, source.open('rb') as input_file:
            shutil.copyfileobj(input_file, output)
            output.flush()
            os.fsync(output.fileno())
        temporary.chmod(0o600)
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def replace_pair(candidates, destination):
    """Restore the exact previous lineage if either installation or reload fails."""
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    destination.chmod(0o700)
    with tempfile.TemporaryDirectory(prefix='.certificate-backup-', dir=destination.parent) as backup_name:
        backup = Path(backup_name)
        originals = {name for name in CERT_FILES if (destination / name).exists()}
        for name in originals:
            atomic_copy(destination / name, backup / name)
        try:
            for name in CERT_FILES:
                atomic_copy(candidates[name], destination / name)
            yield
        except BaseException:
            for name in CERT_FILES:
                if name in originals:
                    atomic_copy(backup / name, destination / name)
                else:
                    (destination / name).unlink(missing_ok=True)
            raise


def reload_nginx(local=False):
    arguments = ['/usr/sbin/nginx', '-t'] if local else ['nginx', '-t']
    if local:
        arguments += ['-c', '/etc/happynewmah-sites/nginx.conf']
    run(arguments, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    run(['systemctl', 'reload', 'happynewmah-sites-nginx.service' if local else 'nginx'],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def restore_running_nginx(local=False):
    try:
        reload_nginx(local)
    except Exception:
        raise RuntimeError('Previous HappyNewMah certificate restored on disk; Nginx reload needs operator review') from None


def validate_certificate_with_paths(candidates):
    with tempfile.TemporaryDirectory(prefix='.certificate-validate-', dir=next(iter(candidates.values())).parent) as name:
        directory = Path(name)
        for key, source in candidates.items():
            atomic_copy(source, directory / key)
        validate_certificate(directory)


def remote_deploy():
    """This same trusted program is sent over SSH; no remote installation needed."""
    candidates = {name: REMOTE_TLS / (name + '.new') for name in CERT_FILES}
    changed = False
    try:
        validate_certificate_with_paths(candidates)
        try:
            with replace_pair(candidates, REMOTE_TLS):
                changed = True
                reload_nginx()
        except Exception:
            if changed:
                restore_running_nginx()
            raise
    finally:
        for path in candidates.values():
            path.unlink(missing_ok=True)


def deploy_upstream(config):
    """Stage and validate a pair on one ingress, preserving its other services."""
    ssh = ['ssh', '-i', config['sshKey'], '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
           '-o', 'ServerAliveInterval=20', '-o', 'ServerAliveCountMax=3',
           '-o', 'ConnectTimeout=10', '-p', str(config['sshPort']), 'root@' + config['upstream']]
    scp = ['scp', '-q', '-i', config['sshKey'], '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
           '-o', 'ServerAliveInterval=20', '-o', 'ServerAliveCountMax=3',
           '-o', 'ConnectTimeout=10', '-P', str(config['sshPort'])]
    run(ssh + ['install -d -m 700 ' + str(REMOTE_TLS)])
    for name in CERT_FILES:
        run(scp + [str(LOCAL_TLS / name), 'root@' + config['upstream'] + ':' + str(REMOTE_TLS) + '/' + name + '.new'])
    run(ssh + ['python3 - --remote'], input=Path(__file__).read_bytes())


def main():
    if os.geteuid() != 0:
        raise SystemExit('Certificate deployment requires root')
    if os.environ.get('RENEWED_LINEAGE', str(LINEAGE)) != str(LINEAGE):
        return
    config = json.loads(CONFIG.read_text())
    upstreams = config.get('upstreams', [config])
    if not isinstance(upstreams, list) or not upstreams:
        raise RuntimeError('At least one certificate ingress must be configured')
    LOCAL_TLS.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # A renewal and an explicit recovery retry must not overwrite each other's
    # staged certificate pair or upstream .new files.
    with (LOCAL_TLS.parent / '.certificate-deploy.lock').open('a') as lock:
        os.chmod(lock.name, 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        pending = LOCAL_TLS.parent / 'certificate-deploy-pending'
        pending.write_text('Pending HappyNewMah certificate deployment\n')
        pending.chmod(0o600)
        validate_certificate(LINEAGE)
        active = subprocess.run(['systemctl', 'is-active', '--quiet', 'happynewmah-sites-nginx.service']).returncode == 0
        candidates = {name: LINEAGE / name for name in CERT_FILES}
        changed = False
        try:
            with replace_pair(candidates, LOCAL_TLS):
                changed = True
                if active:
                    reload_nginx(local=True)
                failures = []
                for upstream in upstreams:
                    try:
                        deploy_upstream(upstream)
                    except Exception as error:
                        # One unreachable node must not prevent renewal on the
                        # other node. Retain the marker until every node passes.
                        failures.append(error)
                if failures:
                    raise failures[0]
        except Exception:
            if changed and active:
                restore_running_nginx(local=True)
            raise
        pending.unlink(missing_ok=True)
    print('HappyNewMah certificate deployed locally and to all configured ingresses')


if __name__ == '__main__':
    os.umask(0o077)
    if sys.argv[1:] == ['--remote']:
        if os.geteuid() != 0:
            raise SystemExit('Certificate deployment requires root')
        remote_deploy()
    else:
        main()
