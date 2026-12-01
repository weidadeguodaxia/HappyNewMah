#!/usr/bin/env python3
"""Stage and activate site publishing through existing managerctl and host controller."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess

PROJECT = Path(__file__).resolve().parents[1]
RELEASE = PROJECT.parent/'deployment-archives/site-publishing-20261107'
INSTALLED = Path('/usr/local/lib/happynewmah-runtime')
SITE_FILES = ('host_sites.py','runtime_sites.py','site_gateway.py','site_bridge.py')


def run(args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def manager(action):
    run(['docker','exec','-u','lion','happynewmah-manager','managerctl',action], capture_output=True)


def stage():
    candidate = RELEASE/'candidate-controller'
    if candidate.exists():
        raise RuntimeError('Candidate already staged; inspect before restaging')
    shutil.copytree(INSTALLED, candidate, symlinks=True)
    shutil.copy2(PROJECT.parent/'docker/controller/host_controller.py', candidate/'host_controller.py')
    shutil.copy2(PROJECT/'deployment/environment/host_environment.py', candidate/'host_environment.py')
    for name in SITE_FILES:
        shutil.copy2(PROJECT/'deployment/sites'/name, candidate/name)
    shutil.copy2(PROJECT/'deployment/sites/contract.py', candidate/'sites_contract.py')
    run(['/usr/bin/python3','-m','compileall','-q',str(candidate)])
    print('Candidate host modules staged')


def gateway():
    unit = Path('/etc/systemd/system/happynewmah-site-gateway.service')
    unit.write_text('''[Unit]
Description=HappyNewMah controlled tenant site gateway
After=docker.service network-online.target happynewmah-sites-nginx.service
Requires=docker.service
Wants=happynewmah-sites-nginx.service
[Service]
ExecStart=/usr/bin/python3 -I -B /usr/local/lib/happynewmah-runtime/site_gateway.py --reload-nginx
Restart=on-failure
RestartSec=3
UMask=0077
RuntimeDirectory=happynewmah-sites
RuntimeDirectoryMode=0750
StateDirectory=happynewmah-sites
StateDirectoryMode=0700
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full
ProtectHome=true
ReadWritePaths=/etc/happynewmah-sites
LimitNOFILE=4096
TasksMax=512
MemoryMax=768M
CPUQuota=200%
TimeoutStopSec=15
[Install]
WantedBy=multi-user.target
''')
    unit.chmod(0o644)
    # Bootstrap the complete empty host configuration before starting nginx.
    source = RELEASE/'candidate-controller'
    Path('/etc/happynewmah-sites/conf.d').mkdir(parents=True,exist_ok=True)
    run(['/usr/bin/python3','-I','-c',
         'import sys;sys.path.insert(0,sys.argv[1]);from site_gateway import render_nginx;'
         'from pathlib import Path;Path("/etc/happynewmah-sites/conf.d/sites.conf").write_text(render_nginx([]))',str(source)])
    run(['systemctl','daemon-reload'])
    print('Gateway unit and empty ingress configuration prepared')


def activate():
    candidate = RELEASE/'candidate-controller'
    proof = json.loads((RELEASE/'isolated-verification.json').read_text())
    if not proof.get('passed') or proof.get('cleanupErrors'):
        raise RuntimeError('Successful real-container verification required')
    if not (RELEASE/'candidate-dist/index.html').is_file():
        raise RuntimeError('Candidate frontend build required')
    run(['/usr/sbin/nginx','-t','-c','/etc/happynewmah-sites/nginx.conf'])
    run(['/usr/bin/python3','-m','compileall','-q',str(candidate)])
    expected = {'host_controller.py':PROJECT.parent/'docker/controller/host_controller.py',
                'host_environment.py':PROJECT/'deployment/environment/host_environment.py',
                'sites_contract.py':PROJECT/'deployment/sites/contract.py',
                **{name:PROJECT/'deployment/sites'/name for name in SITE_FILES}}
    for name,source in expected.items():
        if (candidate/name).read_bytes()!=source.read_bytes():
            raise RuntimeError('Candidate differs from tested source: '+name)
    backup = RELEASE/'backup'
    state = RELEASE/'release.json'
    if state.exists():
        raise RuntimeError('Release state already exists; inspect before repeating activation')
    record = {'activated':False,'databaseMigration':'012_site_publishing.sql','tenantRebuild':False}
    state.write_text(json.dumps(record,indent=2))
    target = PROJECT/'frontend/dist'
    staged = PROJECT/'frontend/dist-site-release'
    shutil.copytree(RELEASE/'candidate-dist',staged)
    try:
        manager('stop')
        run(['systemctl','stop','happynewmah-runtime.service'])
        registry = Path('/var/lib/happynewmah-runtime')
        shutil.copytree(registry, backup/'registry', symlinks=True)
        users = []
        for path in registry.glob('*.json'):
            value = json.loads(path.read_text())
            users.append({'owner':value.get('user_id'),'container':value.get('container_id'),'state':value.get('state')})
        record['users']=users
        dump = backup/'platform-before-activate.dump'
        with dump.open('wb') as output:
            run(['docker','exec','-u','postgres','happynewmah-postgresql','pg_dump','-Fc','--no-owner','--no-acl','-d','happynewmah'],stdout=output)
        run(['docker','exec','-i','-u','postgres','happynewmah-postgresql','pg_restore','--list'],input=dump.read_bytes(),stdout=subprocess.DEVNULL)
        for name in ('host_controller.py','host_environment.py','sites_contract.py',*SITE_FILES):
            pending = INSTALLED/(name+'.new')
            shutil.copyfile(candidate/name, pending)
            pending.chmod(0o644)
            pending.replace(INSTALLED/name)
        run(['docker','exec','-u','lion','happynewmah-manager','sh','-c',
             'set -a; . /home/lion/.config/happynewmah/postgresql.env; set +a; '
             'cd /workspace/HappyNewMah; .venv/bin/python -m backend.cli migrate'],capture_output=True)
        run(['systemctl','start','happynewmah-runtime.service'])
        target.rename(RELEASE/'dist-before-activate')
        staged.rename(target)
        run(['docker','exec','happynewmah-manager','supervisorctl','-c','/etc/supervisor/happynewmah-manager.conf','restart','lan-preview'],capture_output=True)
        manager('start')
        run(['systemctl','enable','--now','happynewmah-sites-nginx.service','happynewmah-site-gateway.service',
             'happynewmah-frp-ssh.service','happynewmah-frpc.service','certbot.timer','happynewmah-certificate-deploy.timer'])
        record['activated'] = True
        state.write_text(json.dumps(record,indent=2))
        print(json.dumps({'activated':True,'tenantRebuild':False,'registeredUsers':len(users)}))
    except BaseException:
        # Recover the prior application without restoring an old database over
        # newer writes. An applied additive migration remains applied.
        subprocess.run(['systemctl','stop','happynewmah-site-gateway.service'])
        for path in (backup/'host-runtime').glob('*.py'):
            shutil.copy2(path,INSTALLED/path.name)
        for name in ('app.py','runtime_client.py'):
            shutil.copy2(backup/'backend'/name,PROJECT/'backend'/name)
        migration = subprocess.run(['docker','exec','-u','postgres','happynewmah-postgresql','psql','-d','happynewmah','-tAc',
            "SELECT count(*) FROM happynewmah.schema_migrations WHERE name='012_site_publishing.sql'"],capture_output=True,text=True)
        if migration.returncode==0 and migration.stdout.strip()=='0':
            path=PROJECT/'migrations/012_site_publishing.sql'
            path.rename(RELEASE/'012_site_publishing-unapplied.sql')
        if (RELEASE/'dist-before-activate').exists():
            if target.exists():target.rename(RELEASE/'dist-failed-activation')
            (RELEASE/'dist-before-activate').rename(target)
        subprocess.run(['systemctl','start','happynewmah-runtime.service'])
        recovery = subprocess.run(['docker','exec','-u','lion','happynewmah-manager','managerctl','start'],capture_output=True)
        record['recoveredPreviousApplication']=recovery.returncode==0
        state.write_text(json.dumps(record,indent=2))
        raise


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase',choices=('stage','gateway','activate'))
    args = parser.parse_args()
    if os.geteuid()!=0:
        raise SystemExit('Host release requires root')
    os.umask(0o077)
    globals()[args.phase]()
