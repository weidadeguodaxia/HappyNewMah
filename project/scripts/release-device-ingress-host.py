#!/usr/bin/env python3
"""Release the mobile transport entry without restarting the existing platform."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import time

PROJECT = Path(__file__).resolve().parents[1]
SOURCE = PROJECT / 'deployment/device_ingress'
RELEASE = PROJECT.parent / 'deployment-archives/device-mobile-20261107'
CONFIG = Path('/etc/happynewmah-devices')
INSTALLED = Path('/usr/local/lib/happynewmah-devices')
STATE = Path('/var/lib/happynewmah-devices')
UNITS = Path('/etc/systemd/system')
PYTHON = INSTALLED / 'venv/bin/python'
NAMES = ('happynewmah-device-transport.service', 'happynewmah-devices-nginx.service',
         'happynewmah-device-dns.service', 'happynewmah-device-dns.timer',
         'happynewmah-device-certificate.service', 'happynewmah-device-certificate.timer')


def run(args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def write(path, value, mode=0o600):
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.device-new')
    if temporary.exists():
        raise RuntimeError('Unexpected pending release file')
    temporary.write_bytes(value if isinstance(value, bytes) else value.encode())
    temporary.chmod(mode)
    temporary.replace(path)


def prepare():
    if RELEASE.exists():
        raise RuntimeError('Release already prepared; inspect it before retrying')
    if CONFIG.exists() or INSTALLED.exists() or STATE.exists() or any((UNITS / name).exists() for name in NAMES):
        raise RuntimeError('Existing device deployment found; a separate update release is required')
    RELEASE.mkdir(parents=True, mode=0o700)
    RELEASE.chmod(0o700)
    backup = RELEASE / 'backup'
    backup.mkdir(mode=0o700)
    for name in ('cloudflare.ini', 'ingress.json', 'nginx.conf'):
        # Existing site settings are private recovery evidence; never edited.
        shutil.copy2(Path('/etc/happynewmah-sites') / name, backup / ('sites-' + name))
    shutil.copytree('/etc/letsencrypt/renewal', backup / 'renewal')
    write(RELEASE / 'source-hashes.json', json.dumps({str(p.relative_to(PROJECT)): hashlib.sha256(p.read_bytes()).hexdigest()
          for p in SOURCE.iterdir() if p.is_file()}, indent=2))
    CONFIG.mkdir(mode=0o700)
    STATE.mkdir(mode=0o700)
    INSTALLED.mkdir(mode=0o755)
    INSTALLED.chmod(0o755)
    write(CONFIG / 'ingress.json', json.dumps({
        'name': 'c.device.hnm.151051.xyz', 'source': 'mobile.ddns.151051.com',
        'credentials': '/etc/happynewmah-sites/cloudflare.ini',
        'port': 23989, 'enabledEntries': ['c.device.hnm.151051.xyz'],
    }, indent=2))
    for name in ('dns_sync.py', 'transport.py', 'deploy_certificate.py'):
        write(INSTALLED / name, (SOURCE / name).read_bytes(), 0o644)
    write(CONFIG / 'nginx.conf', (SOURCE / 'nginx.conf').read_bytes(), 0o644)
    # Public runtime code must be readable by the service's DynamicUser;
    # private configuration and release backups retain the outer 0077 mask.
    previous_mask = os.umask(0o022)
    try:
        run(['/usr/bin/python3', '-m', 'venv', str(INSTALLED / 'venv')])
        run([str(PYTHON), '-m', 'pip', 'install', '--disable-pip-version-check', '--no-deps',
             '-r', str(SOURCE / 'requirements.txt')])
    finally:
        os.umask(previous_mask)
    # Run real transport/DNS regression tests in the exact host runtime.
    with (RELEASE / 'automated-tests.log').open('w') as output:
        run([str(PYTHON), '-m', 'unittest', 'discover', '-s', 'tests', '-p', 'test_device_ingress.py', '-v'],
            cwd=PROJECT, stdout=output, stderr=subprocess.STDOUT)
    with (backup / 'dns-before.json').open('w') as output:
        run(['/usr/bin/python3', '-I', str(INSTALLED / 'dns_sync.py'), '--snapshot'], stdout=output)
    write(RELEASE / 'release.json', json.dumps({'prepared': True, 'activated': False,
          'databaseMigration': False, 'tenantRebuild': False}, indent=2))
    print('Device runtime tested and prepared; DNS, certificates and services not yet changed')


def dns():
    if not (RELEASE / 'release.json').exists():
        raise RuntimeError('Prepare the release first')
    run(['/usr/bin/python3', '-I', str(INSTALLED / 'dns_sync.py')])


def certificate():
    if not (RELEASE / 'release.json').exists():
        raise RuntimeError('Prepare the release first')
    run(['certbot', 'certonly', '--non-interactive', '--agree-tos', '--dns-cloudflare',
         '--dns-cloudflare-credentials', '/etc/happynewmah-sites/cloudflare.ini',
         '--dns-cloudflare-propagation-seconds', '45', '--key-type', 'ecdsa',
         '--cert-name', 'happynewmah-device', '--keep-until-expiring',
         '-d', 'c.device.hnm.151051.xyz'])
    run(['/usr/bin/python3', '-I', str(INSTALLED / 'deploy_certificate.py')])


def verify_local():
    # systemd "active" is not proof that the listener and upstream are ready.
    for attempt in range(20):
        result = subprocess.run(['/usr/bin/curl', '--fail', '--silent', '--show-error', '--max-time', '2',
                                 '--resolve', 'c.device.hnm.151051.xyz:23989:127.0.0.1',
                                 'https://c.device.hnm.151051.xyz:23989/health'], capture_output=True)
        if result.returncode == 0:
            health = json.loads(result.stdout)
            if health.get('scope') == 'transport-probe':
                return
        time.sleep(0.2)
    raise RuntimeError('Device TLS ingress or its upstream is not ready')


def activate():
    record = json.loads((RELEASE / 'release.json').read_text())
    if record.get('activated'):
        raise RuntimeError('Device ingress already activated')
    run(['/usr/sbin/nginx', '-t', '-c', str(CONFIG / 'nginx.conf')])
    write(UNITS / NAMES[0], '''[Unit]
Description=HappyNewMah read-only device transport readiness
After=network.target
[Service]
ExecStart=/usr/local/lib/happynewmah-devices/venv/bin/python -I -B /usr/local/lib/happynewmah-devices/transport.py
DynamicUser=true
Restart=on-failure
RestartSec=3
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
RestrictAddressFamilies=AF_INET AF_UNIX
MemoryMax=96M
TasksMax=32
[Install]
WantedBy=multi-user.target
''', 0o644)
    write(UNITS / NAMES[1], '''[Unit]
Description=HappyNewMah direct device TLS ingress on 23989
After=network-online.target happynewmah-device-transport.service
Wants=network-online.target happynewmah-device-transport.service
[Service]
Type=forking
PIDFile=/run/happynewmah-devices-nginx.pid
ExecStartPre=/usr/sbin/nginx -t -c /etc/happynewmah-devices/nginx.conf
ExecStart=/usr/sbin/nginx -c /etc/happynewmah-devices/nginx.conf
ExecReload=/usr/sbin/nginx -s reload -c /etc/happynewmah-devices/nginx.conf
ExecStop=/usr/sbin/nginx -s quit -c /etc/happynewmah-devices/nginx.conf
Restart=on-failure
TimeoutStopSec=15
PrivateTmp=true
ProtectHome=true
[Install]
WantedBy=multi-user.target
''', 0o644)
    write(UNITS / NAMES[2], '''[Unit]
Description=Synchronize the mobile HappyNewMah device A record
After=network-online.target
Wants=network-online.target
[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -I /usr/local/lib/happynewmah-devices/dns_sync.py
TimeoutStartSec=90
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
ProtectHome=true
ProtectSystem=strict
ReadWritePaths=/var/lib/happynewmah-devices /run
''', 0o644)
    write(UNITS / NAMES[3], '''[Unit]
Description=Check the mobile device DDNS every ten minutes
[Timer]
OnBootSec=60s
OnCalendar=*-*-* *:00/10:00
Persistent=true
AccuracySec=1s
Unit=happynewmah-device-dns.service
[Install]
WantedBy=timers.target
''', 0o644)
    write(UNITS / NAMES[4], '''[Unit]
Description=Retry pending HappyNewMah device certificate deployment
After=network-online.target
ConditionPathExists=/etc/happynewmah-devices/certificate-deploy-pending
[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -I /usr/local/lib/happynewmah-devices/deploy_certificate.py
TimeoutStartSec=90
UMask=0077
PrivateTmp=true
''', 0o644)
    write(UNITS / NAMES[5], '''[Unit]
Description=Retry pending device TLS deployment every six hours
[Timer]
OnBootSec=5min
OnCalendar=*-*-* 00,06,12,18:00:00
Persistent=true
Unit=happynewmah-device-certificate.service
[Install]
WantedBy=timers.target
''', 0o644)
    write(Path('/etc/letsencrypt/renewal-hooks/deploy/60-happynewmah-device'),
          '#!/bin/sh\nexec /usr/bin/python3 -I /usr/local/lib/happynewmah-devices/deploy_certificate.py\n', 0o700)
    run(['systemctl', 'daemon-reload'])
    for name in (NAMES[0], NAMES[1], NAMES[3], NAMES[5]):
        run(['systemctl', 'enable', '--now', name])
        run(['systemctl', 'is-active', '--quiet', name])
    run(['systemctl', 'start', NAMES[2]])
    verify_local()
    record['activated'] = True
    write(RELEASE / 'release.json', json.dumps(record, indent=2))
    print('Mobile ingress active; existing Web service and tenant containers unchanged')


def refresh():
    """Apply a verified ingress-only correction, preserving its previous config."""
    if not json.loads((RELEASE / 'release.json').read_text()).get('activated'):
        raise RuntimeError('Device ingress is not active')
    with (RELEASE / 'automated-tests.log').open('w') as output:
        run([str(PYTHON), '-m', 'unittest', 'discover', '-s', 'tests', '-p', 'test_device_ingress.py', '-v'],
            cwd=PROJECT, stdout=output, stderr=subprocess.STDOUT)
    previous = (CONFIG / 'nginx.conf').read_bytes()
    write(RELEASE / 'backup/nginx-before-refresh.conf', previous)
    try:
        write(CONFIG / 'nginx.conf', (SOURCE / 'nginx.conf').read_bytes(), 0o644)
        run(['/usr/sbin/nginx', '-t', '-c', str(CONFIG / 'nginx.conf')])
        run(['systemctl', 'reload', 'happynewmah-devices-nginx.service'])
        verify_local()
    except BaseException:
        write(CONFIG / 'nginx.conf', previous, 0o644)
        run(['/usr/sbin/nginx', '-t', '-c', str(CONFIG / 'nginx.conf')])
        run(['systemctl', 'reload', 'happynewmah-devices-nginx.service'])
        raise
    write(RELEASE / 'source-hashes.json', json.dumps({str(p.relative_to(PROJECT)): hashlib.sha256(p.read_bytes()).hexdigest()
          for p in SOURCE.iterdir() if p.is_file()}, indent=2))
    print('Verified mobile ingress correction applied')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=('prepare', 'dns', 'certificate', 'activate', 'refresh'))
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise SystemExit('Host release requires root')
    os.umask(0o077)
    globals()[args.phase]()
