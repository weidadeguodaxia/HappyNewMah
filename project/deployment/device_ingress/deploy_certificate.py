#!/usr/bin/env python3
"""Deploy only the device certificate, restoring the prior pair on failure."""
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path('/etc/happynewmah-devices')
LINEAGE = Path('/etc/letsencrypt/live/happynewmah-device')
TLS = ROOT / 'tls'
FILES = ('fullchain.pem', 'privkey.pem')
SERVICE = 'happynewmah-devices-nginx.service'


def run(args, **kwargs):
    return subprocess.run(args, check=True, timeout=30, **kwargs)


def validate(directory):
    cert, key = (str(directory / name) for name in FILES)
    for args in (
        ['openssl', 'x509', '-checkend', '86400', '-noout', '-in', cert],
        ['openssl', 'x509', '-checkhost', 'c.device.hnm.151051.xyz', '-noout', '-in', cert],
        ['openssl', 'x509', '-checkhost', 'u.device.hnm.151051.xyz', '-noout', '-in', cert],
        ['openssl', 'verify', '-CAfile', '/etc/ssl/certs/ca-certificates.crt', '-untrusted', cert, cert],
    ):
        run(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    public = run(['openssl', 'x509', '-pubkey', '-noout', '-in', cert], capture_output=True).stdout
    key_public = run(['openssl', 'pkey', '-pubout', '-in', key], capture_output=True).stdout
    if not public or public != key_public:
        raise RuntimeError('Device certificate and private key do not match')


def atomic_copy(source, target):
    descriptor, name = tempfile.mkstemp(prefix='.certificate-', dir=target.parent)
    try:
        with os.fdopen(descriptor, 'wb') as out, source.open('rb') as source_file:
            shutil.copyfileobj(source_file, out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, target)
    finally:
        Path(name).unlink(missing_ok=True)


@contextmanager
def replace_pair(source, destination):
    destination.mkdir(parents=True, mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.certificate-backup-', dir=destination.parent) as name:
        backup = Path(name)
        previous = {item for item in FILES if (destination / item).exists()}
        for item in previous:
            atomic_copy(destination / item, backup / item)
        try:
            for item in FILES:
                atomic_copy(source / item, destination / item)
            yield
        except BaseException:
            for item in FILES:
                if item in previous:
                    atomic_copy(backup / item, destination / item)
                else:
                    (destination / item).unlink(missing_ok=True)
            raise


def reload_service():
    run(['/usr/sbin/nginx', '-t', '-c', str(ROOT / 'nginx.conf')],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    run(['systemctl', 'reload', SERVICE], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main():
    if os.geteuid() != 0:
        raise SystemExit('Device certificate deployment requires root')
    if os.environ.get('RENEWED_LINEAGE', str(LINEAGE)) != str(LINEAGE):
        return
    os.umask(0o077)
    with (ROOT / '.certificate.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        pending = ROOT / 'certificate-deploy-pending'
        pending.write_text('Device certificate deployment pending\n')
        pending.chmod(0o600)
        validate(LINEAGE)
        active = subprocess.run(['systemctl', 'is-active', '--quiet', SERVICE]).returncode == 0
        try:
            with replace_pair(LINEAGE, TLS):
                if active:
                    reload_service()
        except BaseException:
            if active:
                reload_service()  # The previous pair has already been restored.
            raise
        pending.unlink(missing_ok=True)
    print('Device certificate deployed; existing site certificate unchanged')


if __name__ == '__main__':
    main()
