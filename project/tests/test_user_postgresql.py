"""Database privilege boundary, lifecycle failure handling and sanitized status."""
import copy
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('tenant_pg', ROOT/'deployment/postgresql/host_postgresql.py')
pg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pg)


class HostError(Exception):
    def __init__(self, code, *_): self.code = code


def fail(code, *_): raise HostError(code)


def object_and_record():
    owner = str(uuid4())
    record = {'owner': owner, 'instance': str(uuid4()), 'container': 'a'*64, 'image': 'sha256:'+'b'*64}
    folder = pg.ROOT/owner
    obj = {'Id': record['container'], 'Image': record['image'], 'Name': '/happynewmah-postgresql-user-'+owner,
           'Config': {'User': '999:10000', 'Labels': {'app': 'happynewmah-user-postgresql', 'owner': owner, 'instance': record['instance']}},
           'HostConfig': {'NetworkMode': 'none', 'ReadonlyRootfs': True, 'Memory':512*1048576,
                          'MemorySwap':512*1048576, 'NanoCpus':500000000,'PidsLimit':128,
                          'RestartPolicy':{'Name':'no'}, 'CapDrop':['ALL']},
           'Mounts':[{'Destination': dest,'Source':str(folder/src),'Type':'bind','RW':True,'Propagation':'rprivate'}
                     for dest,src in [('/pgdata','data'),('/run/postgresql','socket')]]}
    return record, obj


@pytest.mark.parametrize('change', ['owner','instance','image','id','memory','cpu','network','mount','extra_mount','root','privileged','restart','caps'])
def test_rejects_wrong_owner_or_weakened_isolation(change):
    record, obj = object_and_record()
    if change in ('owner','instance'): obj['Config']['Labels'][change] = str(uuid4())
    elif change == 'image': obj['Image'] = 'sha256:'+'c'*64
    elif change == 'id': obj['Id'] = 'c'*64
    elif change == 'memory': obj['HostConfig']['Memory'] = 0
    elif change == 'cpu': obj['HostConfig']['NanoCpus'] = 0
    elif change == 'network': obj['HostConfig']['NetworkMode'] = 'bridge'
    elif change == 'mount': obj['Mounts'][0]['Source'] = '/platform-database'
    elif change == 'extra_mount': obj['Mounts'].append(dict(obj['Mounts'][0], Destination='/docker.sock'))
    elif change == 'root': obj['Config']['User'] = '0:0'
    elif change == 'privileged': obj['HostConfig']['Privileged'] = True
    elif change == 'restart': obj['HostConfig']['RestartPolicy']['Name'] = 'always'
    elif change == 'caps': obj['HostConfig']['CapDrop'] = []
    db = pg.Databases(SimpleNamespace(inspect=lambda *_: obj), SimpleNamespace(fail=fail, canonical_uuid=lambda x:x))
    with pytest.raises(HostError) as caught: db.owned(record)
    assert caught.value.code == 'ownership_mismatch'


def test_owned_and_lost_create_acknowledgement():
    record, obj = object_and_record()
    db = pg.Databases(SimpleNamespace(inspect=lambda *_: obj), SimpleNamespace(fail=fail, canonical_uuid=lambda x:x))
    assert db.owned(record) == obj
    with pytest.raises(HostError): db.owned(dict(record, container=None))


def lifecycle(tmp_path):
    owner = str(uuid4()); events = []
    class Base:
        def load(self, *_): return {'user_id':owner, 'database_enabled':True, 'state':'ready'}
        def owned(self, *_, **__): events.append('owner_check')
        def admit(self, *_): events.append('admission')
        def dispatch(self, req): events.append(req['op']); return {'ok':True}
        def status(self, rec): return {'ok':True, 'database': {'running':False}}
        def delete(self, rec, purge): events.append(('delete_runtime',purge)); return {'ok':True}
    module = SimpleNamespace(Controller=Base, fail=fail, ControlError=HostError)
    pg.install(module)
    host = module.Controller()
    db = SimpleNamespace(ensure=lambda _: events.append('db_start'), stop=lambda _: events.append('db_stop'),
                         purge=lambda _: events.append('db_purge'), folder=lambda _: tmp_path,
                         view=lambda _: {'running':False},
                         owned=lambda *_,**__: events.append('db_owner_check'), load=lambda _: {})
    host.databases = lambda: db
    return host, db, owner, events


def test_start_checks_ownership_and_capacity_before_database(tmp_path):
    host, db, owner, events = lifecycle(tmp_path)
    host.dispatch({'op':'start_user', 'user_id':owner})
    assert events == ['owner_check','owner_check','admission','db_start','start_user']
    def reject(*_): raise HostError('running_user_quota')
    host.admit = reject; events.clear()
    with pytest.raises(HostError): host.dispatch({'op':'start_user','user_id':owner})
    assert 'db_start' not in events


def test_stop_and_retained_delete_preserve_database(tmp_path):
    host, db, owner, events = lifecycle(tmp_path)
    result = host.dispatch({'op':'stop_user','user_id':owner})
    assert result['database']['running'] is False
    assert events == ['stop_user','db_stop']
    events.clear(); host.delete({'user_id':owner}, False)
    assert events[-2:] == ['db_stop', ('delete_runtime', False)]
    assert 'db_purge' not in events


def test_incomplete_runtime_cannot_start_database(tmp_path):
    host, db, owner, events = lifecycle(tmp_path)
    host.load = lambda _: {'user_id': owner, 'database_enabled':True, 'state':'cleanup_required'}
    with pytest.raises(HostError) as caught: host.dispatch({'op':'start_user','user_id':owner})
    assert caught.value.code == 'not_ready' and 'db_start' not in events


def test_purge_failure_preserves_retained_runtime_data(tmp_path):
    host, db, owner, events = lifecycle(tmp_path)
    def reject(_): events.append('db_purge'); raise HostError('database_storage_failed')
    db.purge = reject
    with pytest.raises(HostError): host.delete({'user_id':owner}, True)
    assert ('delete_runtime',False) in events and ('delete_runtime',True) not in events


def test_explicit_purge_orders_database_before_runtime_data(tmp_path):
    host, db, owner, events = lifecycle(tmp_path)
    host.delete({'user_id':owner}, True)
    assert events[-3:] == [('delete_runtime',False),'db_purge',('delete_runtime',True)]


def test_status_never_exposes_password_image_or_admin(tmp_path, monkeypatch):
    record, obj = object_and_record(); record.update(initialized=True, password='private-secret')
    monkeypatch.setattr(pg, 'ROOT', tmp_path)
    (tmp_path/record['owner']).mkdir()
    db = pg.Databases(SimpleNamespace(), SimpleNamespace(canonical_uuid=lambda x:x))
    db.load = lambda _: copy.deepcopy(record)
    db.owned = lambda *_, **__: {'State':{'Running':True}}
    value = db.view(record['owner'])
    assert value['diskHardQuotaEnforced'] and value['storageMiB'] == 2048 and value['running']
    assert not {'password','image','container','instance'} & set(value)


def test_client_secrets_are_not_embedded_in_assistant_document():
    text = (ROOT/'deployment/postgresql/README.assistant.md').read_text()
    assert 'PGSERVICE' in text and 'pgpass' in text and 'psycopg' in text
    assert 'PASSWORD=' not in text


@pytest.mark.parametrize('value', [None, {'provisioned':True,'running':True}, {'provisioned':False,'running':True},
    {'provisioned':True,'running':True,'transport':'tcp','diskHardQuotaEnforced':True,'cpuMillis':500,'memoryMiB':512,'storageMiB':2048}])
def test_api_rejects_unverified_database_status(value):
    from backend.codex import database_view
    from backend.runtime_client import RuntimeError
    with pytest.raises(RuntimeError): database_view(value)


def test_api_projects_only_safe_database_fields():
    from backend.codex import database_view
    value = {'provisioned':True,'running':True,'transport':'unix','diskHardQuotaEnforced':True,
             'cpuMillis':500,'memoryMiB':512,'storageMiB':2048,'password':'secret','instructions':'/host/private'}
    projected = database_view(value)
    assert 'password' not in projected and 'instructions' not in projected
    assert projected['running'] and projected['storageMiB'] == 2048
