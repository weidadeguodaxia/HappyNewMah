#!/usr/bin/env python3
"""Verify the unified descriptor in disposable real containers; no real-user policy edits."""
import importlib.util
import json
import hashlib
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

PROJECT=Path(__file__).resolve().parents[1]
RELEASE=PROJECT.parent/'deployment-archives/agent-environment-20261106'


def main():
    os.umask(0o077)
    source=RELEASE/'candidate-controller/host_controller.py'
    spec=importlib.util.spec_from_file_location('environment_probe',source)
    m=importlib.util.module_from_spec(spec);sys.modules[spec.name]=m;spec.loader.exec_module(m)
    import host_postgresql as pg
    import host_environment as env
    pg.ROOT=Path('/opt/HappyNewMah-environment-database-probe')
    env.POLICIES=Path('/var/lib/happynewmah-environment-probe')
    config=json.loads(Path('/etc/happynewmah-runtime/config.json').read_bytes())
    config.update(registry='/var/lib/happynewmah-environment-runtime-probe',model_proxy_enabled=False,online_enabled=False)
    c=m.Controller(config);owners=[str(uuid4()),str(uuid4())];checks=[]
    def execute(uid,args,success=True):
        rec=c.load(uid)
        result=subprocess.run(['docker','exec',rec['container_id'],*args],capture_output=True)
        assert (result.returncode==0)==success,(result.returncode,result.stderr.decode())
        return result.stdout.decode()
    def document(uid):return execute(uid,['cat',pg.CLIENT+'/ENVIRONMENT.md'])
    def policy(stamp=100,allow=True):
        return {'sourceVersion':stamp,'accountStatus':'active','role':'user','groupId':str(uuid4()),
                'authorizationVersion':1,'groupPolicyVersion':1,
                'permissions':{'runCodex':allow,'configureModels':allow,'invokeModels':allow}}
    def sync(uid,value):return c.handle({'op':'environment_sync','user_id':uid,'policy':value})
    def marker(uid):return hashlib.sha256((pg.ROOT/uid/'client/pgpass').read_bytes()).hexdigest()
    try:
        for uid in owners:
            assert sync(uid,policy())['ok']
            result=c.handle({'op':'create_user','user_id':uid});assert result['ok'],result
            text=document(uid)
            assert uid in text and '实际 CPU：2 核' in text and '| 通过平台调用模型 | 允许 |' in text
            assert '账号为 `app_user`' in text and 'network=none' in text
            assert execute(uid,['readlink',pg.CLIENT+'/README.md']).strip()=='ENVIRONMENT.md'
            assert execute(uid,['cat',pg.CLIENT+'/README.md'])==text
            execute(uid,['sh','-c','echo invalid >> /run/hm-postgresql/client/ENVIRONMENT.md'],False)
            execute(uid,['sh','-c','rm /run/hm-postgresql/client/ENVIRONMENT.md'],False)
            assert 'app|app_user' in execute(uid,['psql','-X','-tA','-c','SELECT current_database(),current_user;'])
            password=json.loads((pg.ROOT/uid/'metadata.json').read_bytes())['password']
            assert password not in text
        checks.append('real per-user descriptor, readonly content and directory, no password, README alias, PostgreSQL remains available')
        a,b=owners;before=marker(a)
        p=policy(101,False);assert sync(a,p)['ok']
        assert '| 通过平台调用模型 | 不允许 |' in document(a)
        assert '| 通过平台调用模型 | 允许 |' in document(b)
        assert b not in document(a) and a not in document(b)
        assert not sync(a,policy(100))['ok']
        checks.append('revoked policy updates without restarting container, cross-user isolation, stale snapshot rejected')
        current=c.resource_view(c.load(a))
        result=c.handle({'op':'resource_update','user_id':a,'configuration':{
            'expectedRevision':current['revision'],'limits':{'cpuMillis':1500,'memoryMiB':1024}}})
        assert result['ok'],result
        assert '实际 CPU：1.5 核' in document(a) and '实际内存：1024 MiB' in document(a)
        checks.append('actual CPU and memory changes immediately reflected in unified descriptor')
        # Container data and business credentials survive retain-data recreation.
        execute(a,['sh','-c','printf environment-proof > /runtime/environment-proof'])
        c.delete(c.load(a),False);assert c.create(a)['running']
        assert 'environment-proof' in execute(a,['cat','/runtime/environment-proof'])
        assert '| 通过平台调用模型 | 不允许 |' in document(a) and '实际 CPU：1.5 核' in document(a)
        assert marker(a)==before
        assert 'app|app_user' in execute(a,['psql','-X','-tA','-c','SELECT current_database(),current_user;'])
        checks.append('retain-data rebuild retains policy, actual quota, workspace proof and unchanged database credentials')
    finally:
        failures=[]
        for uid in owners:
            try:
                rec=c.load(uid,optional=True)
                if rec:
                    c.delete(rec,True);(c.root/(uid+'.json')).unlink()
                if (env.POLICIES/(uid+'.json')).exists():(env.POLICIES/(uid+'.json')).unlink()
            except Exception as e:failures.append(type(e).__name__)
        report={'checks':checks,'cleanupErrors':failures}
        (RELEASE/'isolated-verification.json').write_text(json.dumps(report,indent=2))
        if failures:raise RuntimeError('Disposable cleanup requires recovery')
    print(json.dumps(report))


if __name__=='__main__':main()
