#!/opt/hermes/.venv/bin/python
"""Profile-scoped Supervisor control for the HappyNewMah development container."""
import argparse, contextlib, datetime, fcntl, http.client, json, os, pathlib, pwd, re, socket, stat, subprocess, sys, tempfile, time, urllib.request, xmlrpc.client

STATE = pathlib.Path('/home/hermes/.gateway-services')
SOCKET = '/run/happynewmah-supervisor.sock'
SELF = '/usr/local/bin/hgw'
RE = re.compile(r'^(lion|hermes):([a-z][a-z0-9_-]{0,47})$')

class UnixHTTP(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(65)
        self.sock.connect(SOCKET)
class UnixTransport(xmlrpc.client.Transport):
    def make_connection(self, host):
        return UnixHTTP(host)
def rpc():
    return xmlrpc.client.ServerProxy('http://localhost/RPC2', transport=UnixTransport()).supervisor

def target_info(target):
    m=RE.fullmatch(target)
    if not m: raise ValueError('Target must be lion:<profile> or hermes:<profile>; use default for the root profile')
    user, name=m.groups(); home=pathlib.Path(pwd.getpwnam(user).pw_dir)
    root=home/'.hermes'; profile=root if name=='default' else root/'profiles'/name
    if profile.is_symlink() or (profile.exists() and not profile.resolve().is_relative_to(root.resolve())):
        raise ValueError('Profile must be inside its owning user Hermes home, without a redirected profile symlink')
    return dict(target=target,user=user,profile=name,home=str(home),hermes_home=str(profile),program='gw_'+user+'_'+name,enabled=False)

def file_for(target):
    target_info(target)
    return STATE/'registry'/(target.replace(':','--')+'.json')

def protected(path, directory=False):
    s=path.lstat()
    if s.st_uid!=0 or s.st_mode & 0o022 or not (stat.S_ISDIR(s.st_mode) if directory else stat.S_ISREG(s.st_mode)):
        raise ValueError('Refusing unsafe service-manager state: '+str(path))

def check_storage():
    # A root-owned sticky home still lets hermes create files, but prevents it from
    # renaming/replacing the root-owned manager directory through a writable ancestor.
    parent=STATE.parent.lstat()
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid!=0 or (parent.st_mode & 0o022 and not parent.st_mode & stat.S_ISVTX):
        raise ValueError('Manager parent must be root-owned; writable home requires sticky bit')
    for d in [STATE,*[STATE/sub for sub in ('registry','programs','logs')]]:protected(d,True)

def canonical(rec, target=None):
    if not isinstance(rec,dict):raise ValueError('Invalid registry record')
    target=target or rec.get('target')
    if not isinstance(target,str):raise ValueError('Invalid registry target')
    expected=target_info(target)
    if set(rec)!=set(expected) or any(rec.get(k)!=v for k,v in expected.items() if k!='enabled') or type(rec.get('enabled')) is not bool:
        raise ValueError('Registry identity mismatch for '+target)
    expected['enabled']=rec['enabled']
    return expected

def records():
    return [load(p.stem.replace('--',':',1)) for p in sorted((STATE/'registry').glob('*.json'))]
def load(target):
    p=file_for(target)
    if not p.exists(): raise ValueError('Not registered: '+target+'; run hgw register '+target)
    protected(p)
    return canonical(json.loads(p.read_text()),target)

def sync_dir(path):
    fd=os.open(path,os.O_RDONLY|os.O_DIRECTORY)
    try:os.fsync(fd)
    finally:os.close(fd)

def atomic(path,text):
    fd,name=tempfile.mkstemp(prefix='.'+path.name+'.',dir=path.parent)
    tmp=pathlib.Path(name)
    try:
        with os.fdopen(fd,'w') as f:f.write(text);f.flush();os.fsync(f.fileno())
        tmp.replace(path);sync_dir(path.parent)
    finally:tmp.unlink(missing_ok=True)

def api_endpoint(rec):
    import yaml
    from dotenv import dotenv_values
    home=pathlib.Path(rec['hermes_home'])
    cfg=yaml.safe_load((home/'config.yaml').read_text()) or {} if (home/'config.yaml').exists() else {}
    env=dotenv_values(home/'.env') if (home/'.env').exists() else {}
    api=(cfg.get('platforms') or {}).get('api_server') or {}
    if not isinstance(api,dict): api={}
    extra=api.get('extra') or {}
    enabled=api.get('enabled',bool(env.get('API_SERVER_KEY')) or str(env.get('API_SERVER_ENABLED','')).lower() in ('1','true','yes'))
    if not enabled:return None
    env_port=env.get('API_SERVER_PORT'); cfg_port=extra.get('port')
    if env_port and cfg_port is not None and int(env_port)!=int(cfg_port):
        raise ValueError('API_SERVER_PORT and platforms.api_server.extra.port disagree for '+rec['target'])
    port=int(cfg_port if cfg_port is not None else (env_port or 8642))
    host=str(extra.get('host') or env.get('API_SERVER_HOST') or '127.0.0.1')
    if not 1<=port<=65535:raise ValueError('Invalid API port for '+rec['target'])
    return host,port

def validate(rec, launching=False):
    home=pathlib.Path(rec['hermes_home'])
    if not (home/'config.yaml').is_file():raise ValueError('Configure this profile first: missing '+str(home/'config.yaml'))
    endpoint=api_endpoint(rec)
    if endpoint:
        for other in records():
            if other['target']!=rec['target']:
                ep=api_endpoint(other)
                if ep and ep[1]==endpoint[1]:raise ValueError('API port conflicts with registered '+other['target']+'; configure a distinct API_SERVER_PORT in the profile .env')
        if launching:
            host,port=endpoint
            for af,kind,proto,_,address in socket.getaddrinfo(host,port,socket.AF_UNSPEC,socket.SOCK_STREAM,0,socket.AI_PASSIVE):
                with socket.socket(af,kind,proto) as s:
                    s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
                    if af==socket.AF_INET6:s.setsockopt(socket.IPPROTO_IPV6,socket.IPV6_V6ONLY,1)
                    try:s.bind(address)
                    except OSError as exc:raise ValueError('API address cannot bind: '+host+':'+str(port)+' ('+str(exc)+')') from exc

def render(rec):
    user=rec['user'];home=rec['home'];program=rec['program'];profile=rec['hermes_home']
    # Allow-listed names and fixed paths deliberately avoid shell/INI injection.
    env={'HOME':home,'USER':user,'LOGNAME':user,'HERMES_HOME':profile,'PATH':home+'/.local/npm/bin:'+home+'/.local/bin:/opt/hermes/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin','TZ':'Asia/Shanghai'}
    return f'''[program:{program}]
command=/opt/hermes/.venv/bin/hermes -p {rec['profile']} gateway run
user={user}
directory=/workspace/HappyNewMah
environment={','.join(k+'="'+v+'"' for k,v in env.items())}
autostart={'true' if rec['enabled'] else 'false'}
autorestart=true
exitcodes=0
startsecs=3
startretries=3
priority=20
stopasgroup=true
killasgroup=true
stopsignal=TERM
stopwaitsecs=50
redirect_stderr=true
stdout_logfile={STATE}/logs/{program}.log
stdout_logfile_maxbytes=10MB
stdout_logfile_backups=3
'''

def save(rec):
    rec=canonical(rec)
    atomic(file_for(rec['target']),json.dumps(rec,indent=2)+'\n')
    atomic(STATE/'programs'/(rec['program']+'.conf'),render(rec))
def apply(program):
    s=rpc();added,changed,removed=s.reloadConfig()[0]
    if program in changed:
        info=s.getProcessInfo(program)
        if info['statename'] in ('RUNNING','STARTING','BACKOFF'):s.stopProcess(program,True)
        s.removeProcessGroup(program);s.addProcessGroup(program)
    elif program in added:s.addProcessGroup(program)
    elif program in removed:
        with contextlib.suppress(xmlrpc.client.Fault):s.stopProcess(program,True)
        s.removeProcessGroup(program)

def initialize():
    if not file_for('hermes:default').exists():
        rec=target_info('hermes:default');rec['enabled']=True;save(rec)
    for rec in records():save(rec)

def process_info(rec, recover=False):
    s=rpc()
    try:return s.getProcessInfo(rec['program'])
    except xmlrpc.client.Fault as exc:
        if not recover or exc.faultCode!=10:raise
        # reloadConfig may already have consumed the added delta after an earlier failed load.
        # addProcessGroup reads the current options, so it also repairs registered-but-unloaded services.
        s.reloadConfig();s.addProcessGroup(rec['program'])
        return s.getProcessInfo(rec['program'])

def wait_running(rec, timeout=45):
    until=time.monotonic()+timeout
    while True:
        info=process_info(rec)
        if info['statename']=='RUNNING':return info
        if info['statename'] not in ('STARTING','BACKOFF') or time.monotonic()>=until:
            raise ValueError(rec['target']+' did not reach RUNNING: '+info['statename']+'; use hgw logs '+rec['target'])
        time.sleep(.2)

def health_url(host,port):
    if host=='0.0.0.0':host='127.0.0.1'
    elif host=='::':host='::1'
    if ':' in host:host='['+host+']'
    return f'http://{host}:{port}/health'

def show(rec):
    info=process_info(rec)
    ep=api_endpoint(rec)
    print(f"{rec['target']:<28} {info['statename']:<10} pid={info['pid']:<7} boot={'yes' if rec['enabled'] else 'no':<3} api={ep[1] if ep else '-'} home={rec['hermes_home']}")
    return info

def main():
    parser=argparse.ArgumentParser(description=__doc__,epilog='Targets are user:profile. stop is temporary; disable stops now and persists across container startup. Native hermes gateway start/stop do not control this Supervisor.')
    parser.add_argument('action',choices=['list','status','register','unregister','start','stop','restart','enable','disable','logs','check','init'])
    parser.add_argument('target',nargs='?')
    args=parser.parse_args()
    if os.geteuid()!=0:os.execv('/usr/bin/sudo',['sudo','-n',SELF,*sys.argv[1:]])
    os.umask(0o077)
    if args.action=='init':
        for d in [STATE,*[STATE/sub for sub in ('registry','programs','logs')]]:
            d.mkdir(mode=0o700,exist_ok=True)
    if not STATE.is_dir():raise ValueError('Registry uninitialized; run hgw init')
    check_storage()
    if (STATE/'lock').exists():protected(STATE/'lock')
    with (STATE/'lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        if args.action=='init':initialize();print('Gateway service registry ready');return
        if args.action=='list' or (args.action=='status' and not args.target):
            for rec in records():show(rec)
            return
        if not args.target:parser.error('target is required')
        action=args.action
        if action=='register':
            if file_for(args.target).exists():raise ValueError('Already registered; use status/enable/start')
            rec=target_info(args.target);validate(rec)
            try:
                save(rec);apply(rec['program']);show(rec)
            except Exception:
                with contextlib.suppress(Exception):rpc().stopProcess(rec['program'],True)
                with contextlib.suppress(Exception):rpc().removeProcessGroup(rec['program'])
                file_for(rec['target']).unlink(missing_ok=True)
                (STATE/'programs'/(rec['program']+'.conf')).unlink(missing_ok=True)
                with contextlib.suppress(Exception):rpc().reloadConfig()
                raise
        else:
            rec=load(args.target);s=rpc();program=rec['program']
            if action=='status':show(rec);return
            if action=='logs':
                p=STATE/'logs'/(program+'.log')
                if p.exists():
                    with p.open('rb') as f:
                        f.seek(max(0,p.stat().st_size-32768));print(f.read().decode(errors='replace'))
                return
            if action=='check':
                info=show(rec)
                if info['statename']!='RUNNING':raise ValueError('Gateway is not RUNNING')
                ep=api_endpoint(rec)
                if ep:
                    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
                    with opener.open(health_url(*ep),timeout=8) as r:
                        data=json.load(r)
                    if data.get('status')!='ok':raise ValueError('Gateway health failed')
                    print('API health: ok')
                else:print('Process running; no API health endpoint configured (messaging delivery not verified)')
                return
            if action=='unregister' and rec['target']=='hermes:default':
                raise ValueError('Default deployment cannot be unregistered; use disable')
            info=process_info(rec,recover=True)
            active=info['statename'] in ('RUNNING','STARTING','BACKOFF')
            if action in ('stop','disable','restart','unregister') and active:s.stopProcess(program,True)
            if action=='unregister':
                config=STATE/'programs'/(program+'.conf')
                config.unlink();sync_dir(config.parent)
                try:apply(program)
                except Exception:
                    atomic(config,render(rec));raise
                file_for(rec['target']).unlink();sync_dir(STATE/'registry')
                print('Unregistered; profile data retained:',rec['target'])
            elif action in ('enable','disable'):
                rec['enabled']=action=='enable'
                if rec['enabled'] and not active:validate(rec,launching=True)
                # Persist autostart for next Supervisor boot without replacing a live group.
                # This intentionally avoids reload/update's stop/remove/add on autostart-only changes.
                save(rec)
                if rec['enabled']:
                    if not active:s.startProcess(program,True)
                    wait_running(rec)
                show(rec)
            elif action in ('start','restart'):
                if action=='start' and active:wait_running(rec);show(rec);return
                validate(rec,launching=True);s.startProcess(program,True);wait_running(rec);show(rec)
            elif action=='stop':show(rec)
        with (STATE/'audit.jsonl').open('a') as f:
            f.write(json.dumps({'time':datetime.datetime.now(datetime.timezone.utc).isoformat(),'actor':os.environ.get('SUDO_USER','root'),'action':action,'target':rec['target']})+'\n')

if __name__=='__main__':
    try:main()
    except (ValueError,OSError,xmlrpc.client.Fault,urllib.error.URLError) as exc:
        print('hgw: '+str(exc),file=sys.stderr);sys.exit(1)
