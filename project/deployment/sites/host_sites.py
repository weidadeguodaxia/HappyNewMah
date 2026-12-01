"""Root-controlled site manifests and tenant-only application operations.

Install with install(controller_module), after the existing environment mixin.
Only this fixed module writes the host manifest. Tenant helper responses never
supply host paths, IP addresses, namespace IDs, Docker IDs or nginx syntax.
"""
import json
import hashlib
import os
from pathlib import Path
import stat
import tempfile
import time

from sites_contract import validate_request, validate_sites

ROOT = Path('/var/lib/happynewmah-sites')
HELPER_ROOT = Path(__file__).resolve().parent
TENANT_ROOT = '/runtime/sites'
OPS = frozenset(('sites_sync','sites_status','site_process','site_logs','site_project'))

# Executed as UID 10000 inside the owned container. Sources come exclusively
# from this root-owned install directory; no tenant file is imported by root.
BOOTSTRAP = '''import json,os,pathlib,subprocess,sys,tempfile
v=json.load(sys.stdin)
r=pathlib.Path('/runtime/sites')
if r.is_symlink(): raise ValueError('Invalid site directory')
r.mkdir(parents=True,exist_ok=True,mode=0o700)
for name in ('runtime_sites.py','sites_contract.py'):
 p=r/name
 if not p.is_symlink() and p.is_file() and p.read_text()==v[name]: continue
 fd,t=tempfile.mkstemp(prefix='.helper-',dir=r)
 with os.fdopen(fd,'w') as h: h.write(v[name]);h.flush();os.fsync(h.fileno())
 os.replace(t,p)
p=subprocess.run([sys.executable,'-I','-B',str(r/'runtime_sites.py')],input=json.dumps(v['request']).encode(),stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=18)
if len(p.stdout)>262144: raise ValueError('Invalid helper response')
sys.stdout.buffer.write(p.stdout)
'''


def private_directory(path):
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    value = path.lstat()
    if not stat.S_ISDIR(value.st_mode) or value.st_uid != 0 or value.st_mode & 0o077:
        raise ValueError('Invalid site registry directory')
    return path


def read_manifest(owner):
    folder = private_directory(ROOT/'owners')
    path = folder/(owner+'.json')
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError: return None
    with os.fdopen(descriptor, 'rb') as handle:
        info = os.fstat(handle.fileno())
        if info.st_uid != 0 or info.st_mode & 0o077 or not stat.S_ISREG(info.st_mode):
            raise ValueError('Invalid site manifest')
        raw = handle.read(196609)
    if len(raw)>196608: raise ValueError('Invalid manifest size')
    value = json.loads(raw)
    if value['user_id'] != owner: raise ValueError('Invalid manifest owner')
    validate_sites(value['sites'])
    return value


def write_manifest(value):
    folder = private_directory(ROOT/'owners')
    descriptor, name = tempfile.mkstemp(prefix='.owner-', dir=folder)
    try:
        with os.fdopen(descriptor, 'wb') as handle:
            handle.write(json.dumps(value, sort_keys=True).encode()); handle.flush(); os.fsync(handle.fileno())
        os.replace(name, folder/(value['user_id']+'.json'))
        descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try: os.fsync(descriptor)
        finally: os.close(descriptor)
    finally:
        if os.path.exists(name): os.unlink(name)


def manifest_hash(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def await_applied(manifest,timeout=12):
    path=ROOT/'applied'/(manifest['user_id']+'.json')
    deadline=time.monotonic()+timeout
    expected=manifest_hash(manifest)
    while time.monotonic()<deadline:
        try:
            descriptor=os.open(path,os.O_RDONLY|os.O_NOFOLLOW)
            with os.fdopen(descriptor,'rb') as handle:
                info=os.fstat(handle.fileno())
                if info.st_uid!=0 or info.st_mode&0o077: raise ValueError()
                value=json.loads(handle.read(4096))
            if value.get('policy_version')==manifest['policy_version'] and value.get('manifest_hash')==expected:
                return
        except (OSError,ValueError): pass
        time.sleep(.1)
    raise TimeoutError('Site gateway did not confirm the desired routes')


def stopped_view(manifest):
    return {'user_id':manifest['user_id'], 'policy_version':manifest['policy_version'],
        'sites':[{'id':s['id'],'version':s['version'], 'status':'disabled' if not s['enabled'] else 'stopped',
                  'reachable':False,'process':{'state':'unmanaged' if not s['command'] else 'stopped'},
                  'lastError':None} for s in manifest['sites']]}


def install(module):
    class SitesController(module.Controller):
        def validate_request(self, request):
            if isinstance(request, dict) and request.get('op') in OPS:
                try: validate_request(request)
                except (ValueError, TypeError, AttributeError):
                    module.fail('invalid_request','Invalid site request')
                return request
            return super().validate_request(request)

        def site_await(self, manifest):
            try: await_applied(manifest)
            except TimeoutError:
                module.fail('site_gateway_unavailable','Site gateway did not confirm the desired routes')

        def site_helper(self, rec, request):
            self.owned(rec, 'volume')
            obj = self.owned(rec, 'container')
            if not obj.get('State',{}).get('Running'):
                module.fail('site_runtime_stopped','User runtime must be running')
            sources = {'runtime_sites.py':(HELPER_ROOT/'runtime_sites.py').read_text(),
                       'sites_contract.py':(HELPER_ROOT/'sites_contract.py').read_text(), 'request':request}
            code, raw, _ = self.docker.run(['exec','-i','--user','10000:10000',rec['container_id'],
                module.PYTHON,'-I','-B','-c',BOOTSTRAP], json.dumps(sources).encode())
            try:
                value=json.loads(raw)
                if code or not isinstance(value,dict) or value.get('ok') is not True:
                    error = value.get('error') if isinstance(value,dict) else None
                    allowed={'SITE_PROJECT_UNAVAILABLE','SITE_PROCESS_FAILED','SITE_PROCESS_LIMIT',
                        'SITE_PROCESS_UNMANAGED','SITE_POLICY_CONFLICT','SITE_NOT_FOUND',
                        'SITE_LOGS_UNAVAILABLE','SITE_SUPERVISOR_UNAVAILABLE'}
                    module.fail(error.lower() if error in allowed else 'site_operation_unavailable',
                                'Site operation unavailable')
                return {k:v for k,v in value.items() if k!='ok'}
            except (ValueError, TypeError, UnicodeError):
                module.fail('site_operation_unavailable','Invalid site helper response')

        def site_observations(self, rec, manifest):
            obj = self.owned(rec,'container',allow_missing=True)
            if not obj or not obj.get('State',{}).get('Running'):
                return stopped_view(manifest)
            value = self.site_helper(rec, {'action':'status'})
            return {'user_id':manifest['user_id'],**value}

        def dispatch(self, request):
            op=request['op']
            if op not in OPS: return super().dispatch(request)
            owner=request['user_id']
            old=read_manifest(owner)
            rec=self.load(owner, optional=True)
            if op=='sites_sync':
                sites=validate_sites(request['sites']); version=request['policy_version']
                if old and (old['policy_version']>version or old['policy_version']==version and old['sites']!=sites):
                    module.fail('site_policy_conflict','Stale site policy rejected')
                manifest={'user_id':owner,'policy_version':version,'sites':sites,'updated':time.time(),
                    'boot_id':Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
                    'updated_boottime':time.clock_gettime(time.CLOCK_BOOTTIME),
                    'container_id':rec.get('container_id') if rec else None,
                    'instance':rec.get('instance') if rec else None, 'ready':True, 'runtime_running':False}
                # Revocation is persisted even when the runtime is missing or a
                # tenant's application supervisor is unavailable.
                if not sites: write_manifest(manifest)
                if not rec:
                    if sites: module.fail('site_runtime_stopped','User runtime is not initialized')
                    self.site_await(manifest)
                    return stopped_view(manifest)
                self.owned(rec,'volume',allow_missing=True)
                obj=self.owned(rec,'container',allow_missing=True)
                if not obj or not obj.get('State',{}).get('Running'):
                    write_manifest(manifest)
                    self.site_await(manifest)
                    return stopped_view(manifest)
                manifest['runtime_running']=True
                try:
                    value=self.site_helper(rec,{'action':'sync','policy_version':version,'sites':sites})
                except module.ControlError:
                    # A failed changed desired state must not leave the previous
                    # public route exposed indefinitely. The next sync can retry.
                    rejected=dict(manifest,ready=False)
                    write_manifest(rejected)
                    raise
                write_manifest(manifest)
                self.site_await(manifest)
                return {'user_id':owner,**value}
            if op=='sites_status':
                if not old: return {'user_id':owner,'policy_version':0,'sites':[]}
                if not rec: return stopped_view(old)
                return self.site_observations(rec,old)
            if not rec: module.fail('site_runtime_stopped','User runtime is not initialized')
            if op=='site_project':
                return {'user_id':owner,**self.site_helper(rec,{'action':'project','project_id':request['project_id']})}
            if not old or request['site_id'] not in {s['id'] for s in old['sites']}:
                module.fail('site_not_found','Site is not registered')
            action=request['action'] if op=='site_process' else 'logs'
            return {'user_id':owner,**self.site_helper(rec,{'action':action,'site_id':request['site_id']})}
    module.Controller = SitesController
