#!/usr/bin/env python3
"""Real disposable tenant verification. No existing user containers are touched."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from uuid import uuid4

PROJECT = Path(__file__).resolve().parents[1]
RELEASE = PROJECT.parent/'deployment-archives/user-postgresql-20261106'
STAGE = RELEASE/'candidate-controller'


def run(args, **kwargs):
    return subprocess.run(args, check=True, capture_output=True, **kwargs)


def main():
    os.umask(0o077)
    path = STAGE/'host_controller.py'
    spec = importlib.util.spec_from_file_location('database_probe_controller', path)
    module = importlib.util.module_from_spec(spec); sys.modules[spec.name] = module; spec.loader.exec_module(module)
    import host_postgresql as pg
    pg.CONFIG = Path('/etc/happynewmah-runtime/postgresql-probe.json')
    pg.ROOT = Path('/opt/HappyNewMah-user-postgresql-probe')
    db_image = run(['docker','image','inspect','--format','{{.Id}}','local/happynewmah-user-postgresql:20261106']).stdout.decode().strip()
    image = run(['docker','image','inspect','--format','{{.Id}}','local/happynewmah-user-database:20261106']).stdout.decode().strip()
    expected_config = {'enabled':True,'image':db_image}
    if pg.CONFIG.exists():
        assert json.loads(pg.CONFIG.read_bytes()) == expected_config
    else:
        pg.CONFIG.write_text(json.dumps(expected_config))
    config = json.loads(Path('/etc/happynewmah-runtime/config.json').read_bytes())
    config.update(registry='/var/lib/happynewmah-runtime-postgresql-probe', image=image, model_proxy_enabled=False, online_enabled=False)
    service = module.Controller(config)
    owners = [str(uuid4()),str(uuid4())]
    evidence = {'owners':owners, 'checks':[]}
    def sql(owner, query, succeeds=True):
        rec = service.load(owner)
        result = subprocess.run(['docker','exec','-i',rec['container_id'],'psql','-X','-tA','-v','ON_ERROR_STOP=1'],input=query.encode(),capture_output=True)
        assert (result.returncode == 0) == succeeds, result.stderr.decode()
        return result.stdout.decode().strip()
    try:
        for owner in owners:
            result = service.handle({'op':'create_user','user_id':owner})
            assert result['ok'], result
            assert result['database']['running'] and result['database']['diskHardQuotaEnforced']
            assert sql(owner,'SELECT current_database(),current_user;') == 'app|app_user'
        evidence['checks'].append('two isolated PostgreSQL instances, scram business login and resource limits')
        a,b = owners
        sql(a,"CREATE TABLE proof(id int PRIMARY KEY, value text); INSERT INTO proof VALUES(1,'retained');")
        assert sql(b,"SELECT to_regclass('app.proof') IS NULL;") == 't'
        for query in ['CREATE ROLE forbidden;', 'CREATE DATABASE forbidden;', "COPY (SELECT 1) TO '/tmp/forbidden';",'SET ROLE postgres;', 'CREATE TABLE public.forbidden(id int);']:
            sql(a,query,False)
        rec = service.load(a)
        bad = subprocess.run(['docker','exec',rec['container_id'],'psql','-X','-d','postgres','-c','SELECT 1'],capture_output=True)
        assert bad.returncode != 0
        bad = subprocess.run(['docker','exec','-e','PGPASSWORD=wrong','-e','PGPASSFILE=/tmp/missing',rec['container_id'],'psql','-X','-c','SELECT 1'],capture_output=True)
        assert bad.returncode != 0
        python = run(['docker','exec',rec['container_id'],'python','-c',"import psycopg; c=psycopg.connect(service='workspace'); assert c.execute('SELECT count(*) FROM proof').fetchone()[0]==1"]).returncode
        assert python == 0
        evidence['checks'].append('cross-user table isolation, denied superuser/roles/database/files/public schema, wrong-password rejection and Python client')
        secret_hash = hashlib.sha256((pg.ROOT/a/'client/pgpass').read_bytes()).hexdigest()
        stopped = service.dispatch({'op':'stop_user','user_id':a})
        assert stopped['database']['running'] is False
        assert not service.databases().view(a)['running']
        service.dispatch({'op':'start_user','user_id':a})
        assert sql(a,'SELECT value FROM proof;') == 'retained'
        service.delete(service.load(a),False)
        assert not service.databases().view(a)['running']
        result = service.create(a)
        assert result['running'] and result['database']['running']
        assert sql(a,'SELECT value FROM proof;') == 'retained'
        assert hashlib.sha256((pg.ROOT/a/'client/pgpass').read_bytes()).hexdigest() == secret_hash
        evidence['checks'].append('stop/start and retain-data runtime rebuild preserve database and credential')
        service.databases().stop(a)
        service.restore_databases()
        assert sql(a,'SELECT value FROM proof;') == 'retained'
        evidence['checks'].append('broker restart restores databases for running user containers')
        # Fill only A's dedicated disposable filesystem. Verify B and platform health.
        dbid = service.databases().load(a)['container']
        fill = subprocess.run(['docker','exec',dbid,'dd','if=/dev/zero','of=/pgdata/capacity-probe',
                               'bs=1M','count=2048','oflag=direct','conv=fsync'],capture_output=True,timeout=45)
        assert fill.returncode != 0, 'Dedicated filesystem unexpectedly allowed a 2 GiB file'
        stats = os.statvfs(pg.ROOT/a/'data')
        assert b'No space left on device' in fill.stderr and stats.f_bavail * stats.f_frsize < 1048576, (
            fill.returncode, fill.stdout.decode(), fill.stderr.decode(), stats.f_bavail)
        assert sql(b,'SELECT 42;') == '42'
        assert run(['curl','-fsS','http://10.88.2.8:4174/api/health']).returncode == 0
        run(['docker','exec',dbid,'rm','/pgdata/capacity-probe'])
        evidence['checks'].append('2 GiB hard disk exhaustion does not prevent second tenant query or platform health')
        # Dump with the installed client must support the actual server version.
        rec = service.load(a)
        dump = run(['docker','exec',rec['container_id'],'pg_dump','-Fc'])
        assert dump.stdout[:5] == b'PGDMP'
        evidence['checks'].append('pg_dump compatible with PostgreSQL 18')
    finally:
        failures=[]
        for owner in owners:
            try:
                rec=service.load(owner,optional=True)
                if rec:
                    service.delete(rec,True)
                    (service.root/(owner+'.json')).unlink()
                elif service.databases().folder(owner).exists():
                    service.databases().stop(owner);service.databases().purge(owner)
            except Exception as exc:
                failures.append(type(exc).__name__)
        evidence['cleanupErrors']=failures
        (RELEASE/'isolated-verification.json').write_text(json.dumps(evidence,indent=2))
        if failures: raise RuntimeError('Disposable cleanup requires recovery')
    print(json.dumps(evidence))


if __name__=='__main__': main()
