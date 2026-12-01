#!/usr/bin/env python3
"""Publish Agent descriptions in existing read-only mounts; no tenant rebuild or migration."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess

PROJECT=Path(__file__).resolve().parents[1]
ROOT=PROJECT.parent
INSTALLED=Path('/usr/local/lib/happynewmah-runtime')
FILES={'host_controller.py':ROOT/'docker/controller/host_controller.py',
       'host_postgresql.py':PROJECT/'deployment/postgresql/host_postgresql.py',
       'host_environment.py':PROJECT/'deployment/environment/host_environment.py',
       'environment_contract.py':PROJECT/'deployment/environment/contract.py'}
BACKEND=['app.py','codex.py','runtime_client.py']


def run(args,**kwargs):return subprocess.run(args,check=True,**kwargs)


def control(action):run(['docker','exec','-u','lion','happynewmah-manager','managerctl',action],capture_output=True)


def activate(root):
    backup=root/'backup'
    if backup.exists():raise RuntimeError('Release already prepared; inspect rollback materials')
    proof=json.loads((root/'isolated-verification.json').read_bytes())
    if proof['cleanupErrors'] or len(proof['checks'])!=4:raise RuntimeError('Real isolated verification required')
    backup.mkdir(mode=0o700)
    shutil.copytree(INSTALLED,backup/'host-runtime')
    # Capture current users and exact container IDs to demonstrate no rebuild.
    registry=Path('/var/lib/happynewmah-runtime')
    shutil.copytree(registry,backup/'registry')
    users=[]
    for path in sorted(registry.glob('*.json')):
        rec=json.loads(path.read_bytes())
        if rec['state']=='purged':continue
        users.append({'owner':rec['user_id'],'container':rec['container_id']})
        client=Path('/opt/HappyNewMah-user-postgresql')/rec['user_id']/'client'
        if client.is_dir():shutil.copytree(client,backup/'clients'/rec['user_id'],symlinks=True)
    # Build pre-change backend from reviewed source: remove only this release's edits.
    before=backup/'backend';before.mkdir()
    app=(PROJECT/'backend/app.py').read_text()
    app=app.replace('    from .environment import EnvironmentSync\n    environment = EnvironmentSync(db, worker.runtime)\n    if enabled and run_worker:\n        worker.environment_sync = environment\n','')
    app=app.replace('                environment.start()\n','').replace('            await environment.close()\n','')
    app=app.replace('    app.state.environment = environment\n','')
    app=app.replace("            if enabled and path.startswith('/api/admin/'):\n                environment.wake.set()\n",'')
    (before/'app.py').write_text(app)
    codex=(PROJECT/'backend/codex.py').read_text().replace("        if getattr(worker, 'environment_sync', None):\n            await worker.authorize(job)\n            await worker.environment_sync.before_create(job)\n",'')
    (before/'codex.py').write_text(codex)
    old=ROOT/'deployment-archives/user-postgresql-20261106/backup/host-runtime'
    # runtime client was unchanged in the PostgreSQL release; use the private
    # pre-release backend captured now via surgical removal of the reviewed op.
    client=(PROJECT/'backend/runtime_client.py').read_text()
    client=client.replace("                   {'op', 'user_id', 'policy'} if op == 'environment_sync' else\n",'')
    client=client.replace("op not in ('environment_sync', ","op not in (")
    start=client.index("        if op == 'environment_sync':\n")
    end=client.index("        if op == 'resource_update':\n",start)
    client=client[:start]+client[end:]
    (before/'runtime_client.py').write_text(client)
    # Last released shared instructions were captured in the previous release.
    guidance=(PROJECT/'codex/AGENTS.md').read_text()
    guidance=guidance[:guidance.index('- 开始任务前阅读统一环境描述')]
    guidance+='- 本用户环境配备独立 PostgreSQL。任务需要持久化业务数据时，先阅读 `/run/hm-postgresql/client/README.md`；连接已通过 `PGSERVICE=workspace` 配置。密码只从受限凭据文件读取，不写入源码、聊天、普通日志或 Git。默认聊天和各项目共享本用户数据库，不跨用户访问。\n'
    (backup/'AGENTS.md').write_text(guidance)
    info={'users':users,'activated':False,'tenantRebuild':False,'databaseMigration':False}
    (root/'release.json').write_text(json.dumps(info,indent=2))
    control('stop')
    with (backup/'platform.dump').open('wb') as out:
        run(['docker','exec','-u','postgres','happynewmah-postgresql','pg_dump','-Fc','--no-owner','--no-acl','-d','happynewmah'],stdout=out)
    run(['docker','exec','-i','-u','postgres','happynewmah-postgresql','pg_restore','--list'],input=(backup/'platform.dump').read_bytes(),stdout=subprocess.DEVNULL)
    run(['systemctl','stop','happynewmah-runtime.service'])
    for name,source in FILES.items():
        pending=INSTALLED/(name+'.new');shutil.copyfile(source,pending);pending.chmod(0o644);pending.replace(INSTALLED/name)
    run(['systemctl','start','happynewmah-runtime.service']);control('start')
    info['activated']=True;(root/'release.json').write_text(json.dumps(info,indent=2))
    print(json.dumps({'activated':True,'tenantRebuild':False,'users':len(users)}))


def rollback(root):
    control('stop');run(['systemctl','stop','happynewmah-runtime.service'])
    backup=root/'backup'
    for source in (backup/'host-runtime').iterdir():
        if source.is_file():shutil.copyfile(source,INSTALLED/source.name)
    for name in BACKEND:shutil.copyfile(backup/'backend'/name,PROJECT/'backend'/name)
    shutil.copyfile(backup/'AGENTS.md',PROJECT/'codex/AGENTS.md')
    for client in (backup/'clients').iterdir():
        target=Path('/opt/HappyNewMah-user-postgresql')/client.name/'client'
        # Keep current credentials; restore only documentation, never old data.
        for name in ('README.md','ENVIRONMENT.md'):
            path=target/name
            if os.path.lexists(path):path.unlink()
        source=client/'README.md'
        if source.is_symlink():os.symlink(os.readlink(source),target/'README.md')
        else:shutil.copyfile(source,target/'README.md');(target/'README.md').chmod(0o444)
    run(['systemctl','start','happynewmah-runtime.service']);control('start')
    print(json.dumps({'rolledBack':True,'dataAndCredentialsPreserved':True}))


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase',choices=['activate','rollback']);parser.add_argument('release',type=Path)
    args=parser.parse_args();os.umask(0o077)
    if os.geteuid()!=0 or args.release.parent!=ROOT/'deployment-archives' or args.release.is_symlink():raise SystemExit('Invalid release directory')
    if args.phase=='activate':activate(args.release)
    else:rollback(args.release)
