#!/usr/bin/env python3
"""Tenant-local site supervisor. Invoked only as the existing tenant UID.

This helper never accepts a filesystem path or an IP from the control plane.
Only this user's registered projects may supply a working directory. Commands
are tenant code and run inside the existing tenant container, without platform
or model proxy environment credentials.
"""
import contextlib
import fcntl
import json
import os
from pathlib import Path
import signal
import socket
import socketserver
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from sites_contract import canonical_uuid, validate_sites

ROOT = Path('/runtime/sites')
PROJECT_DB = Path('/runtime/codex/web-chat.sqlite3')
WORKSPACES = Path('/runtime/workspaces')
CONTROL = '/tmp/hm-sites-control.sock'
MAX_REQUEST = 196608
LOG_LIMIT = 1024 * 1024
LOG_READ = 65536
MAX_MANAGED = 16


class SiteError(Exception):
    pass


def atomic(path, data):
    fd, name = tempfile.mkstemp(prefix='.site-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data); handle.flush(); os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        with contextlib.suppress(FileNotFoundError): os.unlink(name)


def project(identity):
    canonical_uuid(identity)
    if PROJECT_DB.is_symlink() or not PROJECT_DB.is_file():
        raise SiteError('SITE_PROJECT_UNAVAILABLE')
    try:
        with sqlite3.connect('file:' + str(PROJECT_DB) + '?mode=ro', uri=True, timeout=2) as db:
            db.row_factory = sqlite3.Row
            row = db.execute('SELECT id,name,path,managed FROM projects WHERE id=?', (identity,)).fetchone()
        if not row or not isinstance(row['path'], str):
            raise ValueError()
        parts = row['path'].split('/')
        if not parts or any(not p or p in ('.', '..') or '\x00' in p for p in parts):
            raise ValueError()
        root = WORKSPACES if row['managed'] else WORKSPACES/'codex'
        # Every directory component is opened without following symlinks. Keep
        # the final fd until process creation, avoiding cwd symlink swapping.
        descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for part in parts:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
                os.close(descriptor); descriptor = child
            return {'id': row['id'], 'name': row['name']}, descriptor
        except Exception:
            os.close(descriptor); raise
    except (OSError, ValueError, sqlite3.Error):
        raise SiteError('SITE_PROJECT_UNAVAILABLE')


def reachable(port):
    try:
        with socket.create_connection(('127.0.0.1', port), timeout=.15):
            return True
    except OSError:
        return False


def command_env():
    return {'HOME': '/runtime/home', 'USER': 'codex', 'LOGNAME': 'codex', 'LANG': 'C.UTF-8',
            'PATH': '/runtime/home/.local/bin:/runtime/codex/current/bin:/usr/local/bin:/usr/bin:/bin',
            'PGSERVICE': 'workspace', 'PGSERVICEFILE': '/run/hm-postgresql/client/pg_service.conf',
            'PGPASSFILE': '/run/hm-postgresql/client/pgpass'}


class Supervisor:
    def __init__(self, root=ROOT):
        self.root = Path(root); self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.lock = threading.RLock()
        self.sites, self.processes, self.failures, self.retry_at, self.errors = {}, {}, {}, {}, {}
        self.manual_stop = set()
        self.policy_version = 0
        try:
            config = json.loads((self.root/'config.json').read_bytes())
            self.policy_version = config['policy_version']
            self.sites = {s['id']: s for s in validate_sites(config['sites'])}
        except (OSError, ValueError, KeyError, TypeError):
            pass
        # After a real container restart only explicit autostart commands run.
        for key, site in self.sites.items():
            if site['enabled'] and site['command'] and site['autostart']:
                with contextlib.suppress(SiteError): self.start(key)

    def log_path(self, key):
        canonical_uuid(key)
        return self.root/(key + '.log')

    def drain(self, key, process):
        # Application output is owner-visible only and never sent to host logs.
        path = self.log_path(key)
        try:
            while True:
                chunk = process.stdout.read1(8192)
                if not chunk: break
                flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW
                descriptor = os.open(path, flags, 0o600)
                with os.fdopen(descriptor, 'ab') as handle:
                    handle.write(chunk); handle.flush()
                if path.stat().st_size > LOG_LIMIT:
                    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
                    with os.fdopen(descriptor, 'rb') as handle:
                        handle.seek(-LOG_LIMIT//2, os.SEEK_END); tail = handle.read(LOG_LIMIT//2)
                    atomic(path, tail)
        except OSError:
            pass
        finally:
            process.stdout.close()

    def start(self, key):
        site = self.sites[key]
        if not site['enabled'] or not site['command']:
            raise SiteError('SITE_PROCESS_UNMANAGED')
        current = self.processes.get(key)
        if current is not None and current.poll() is None:
            return
        if sum(p.poll() is None for p in self.processes.values()) >= MAX_MANAGED:
            self.errors[key] = 'SITE_PROCESS_LIMIT'
            raise SiteError('SITE_PROCESS_LIMIT')
        descriptor = None
        try:
            _, descriptor = project(site['projectId'])
            process = subprocess.Popen(['/bin/bash', '-lc', site['command']],
                cwd='/proc/self/fd/' + str(descriptor), pass_fds=(descriptor,),
                env=command_env(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, start_new_session=True)
            self.processes[key] = process
            self.manual_stop.discard(key)
            self.errors.pop(key, None)
            self.retry_at.pop(key, None)
            threading.Thread(target=self.drain, args=(key, process), daemon=True).start()
        except (OSError, SiteError):
            self.errors[key] = 'SITE_PROCESS_FAILED'
            raise SiteError('SITE_PROCESS_FAILED')
        finally:
            if descriptor is not None: os.close(descriptor)

    def stop(self, key):
        # Only actual Popen children are signalled, never an arbitrary supplied
        # PID, a user-edited pidfile, or a manually launched service.
        process = self.processes.get(key)
        self.manual_stop.add(key)
        self.retry_at.pop(key, None)
        if process is None or process.poll() is not None:
            return
        with contextlib.suppress(ProcessLookupError): os.killpg(process.pid, signal.SIGTERM)
        try: process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError): os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=2)

    def sync(self, sites, version):
        sites = validate_sites(sites)
        if type(version) is not int or version < self.policy_version:
            raise SiteError('SITE_POLICY_CONFLICT')
        incoming = {s['id']: s for s in sites}
        if version == self.policy_version and incoming != self.sites:
            raise SiteError('SITE_POLICY_CONFLICT')
        # Validate all project bindings before changing a live process.
        for site in sites:
            _, descriptor = project(site['projectId']); os.close(descriptor)
        previous = self.sites
        for key, old in previous.items():
            new = incoming.get(key)
            if not new or not new['enabled'] or (old['projectId'],old['command']) != (new['projectId'],new['command']):
                self.stop(key)
        atomic(self.root/'config.json', json.dumps({'policy_version': version, 'sites': sites}).encode())
        self.sites, self.policy_version = incoming, version
        for key, site in incoming.items():
            old = previous.get(key)
            changed = not old or not old['enabled'] or (old['projectId'],old['command']) != (site['projectId'],site['command'])
            if changed and site['enabled'] and site['command']:
                self.manual_stop.discard(key); self.failures.pop(key, None)
                with contextlib.suppress(SiteError): self.start(key)
        return self.status()

    def tick(self):
        with self.lock:
            for key, process in list(self.processes.items()):
                if process.poll() is None: continue
                site = self.sites.get(key)
                if not site or not site['enabled'] or not site['autostart'] or key in self.manual_stop: continue
                self.errors[key] = 'SITE_PROCESS_EXITED'
                if key not in self.retry_at:
                    self.failures[key] = min(self.failures.get(key, 0) + 1, 7)
                    self.retry_at[key] = time.monotonic() + min(60, 2**self.failures[key])
                elif time.monotonic() >= self.retry_at[key]:
                    with contextlib.suppress(SiteError): self.start(key)

    def site_status(self, site):
        key = site['id']; process = self.processes.get(key)
        if not site['command']: state = 'unmanaged'
        elif process is not None and process.poll() is None: state = 'running'
        elif key in self.manual_stop or not site['enabled']: state = 'stopped'
        else: state = 'failed' if key in self.errors or process is not None else 'stopped'
        online = reachable(site['port']) if site['enabled'] else False
        status = 'disabled' if not site['enabled'] else 'running' if online else 'stopped' if state == 'stopped' else 'unreachable'
        proc = {'state':state}
        if state == 'running': proc['pid'] = process.pid
        return {'id':key, 'version':site['version'], 'status':status, 'reachable':online,
                'process':proc, 'lastError':self.errors.get(key)}

    def status(self):
        return {'policy_version': self.policy_version, 'sites': [self.site_status(s) for s in self.sites.values()]}

    def logs(self, key):
        if key not in self.sites: raise SiteError('SITE_NOT_FOUND')
        path = self.log_path(key)
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(descriptor, 'rb') as handle:
                size = os.fstat(handle.fileno()).st_size
                handle.seek(max(0, size-LOG_READ))
                text = handle.read(LOG_READ).decode('utf-8', errors='replace')
            encoded = text.encode('utf-8')
            clipped = encoded[:LOG_READ].decode('utf-8', errors='ignore')
            shortened = size>LOG_READ or len(encoded)>LOG_READ
            # Control characters may expand sixfold on the JSON wire. Keep
            # the entire broker response below its separate 256 KiB cap.
            while len(json.dumps(clipped,ensure_ascii=False).encode())>131072:
                clipped=clipped[len(clipped)//4:]; shortened=True
            return {'site_id':key, 'logs':clipped, 'truncated':shortened}
        except FileNotFoundError:
            return {'site_id':key, 'logs':'', 'truncated':False}
        except OSError: raise SiteError('SITE_LOGS_UNAVAILABLE')

    def dispatch(self, request):
        with self.lock:
            action = request['action']
            if action == 'project':
                value, descriptor = project(request['project_id']); os.close(descriptor)
                return {'project':value}
            if action == 'sync': return self.sync(request['sites'], request['policy_version'])
            if action == 'status': return self.status()
            key = canonical_uuid(request['site_id'])
            if key not in self.sites: raise SiteError('SITE_NOT_FOUND')
            if action == 'logs': return self.logs(key)
            if action in ('start', 'restart'):
                if action == 'restart': self.stop(key)
                self.failures.pop(key, None); self.start(key)
            elif action == 'stop': self.stop(key)
            else: raise SiteError('SITE_INVALID_REQUEST')
            return {'site_id':key, 'site':self.site_status(self.sites[key])}

    def close(self):
        with self.lock:
            for key in list(self.processes): self.stop(key)


def rpc(request):
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(12); sock.connect(CONTROL)
        sock.sendall(json.dumps(request).encode() + b'\n')
        chunks = bytearray()
        while len(chunks) <= MAX_REQUEST*2:
            part = sock.recv(65536)
            if not part: break
            chunks.extend(part)
            if b'\n' in part: break
        return json.loads(chunks)


def daemon():
    ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(ROOT/'daemon.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try: fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError: os.close(fd); return
    supervisor = Supervisor()
    with contextlib.suppress(FileNotFoundError): os.unlink(CONTROL)
    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.request.settimeout(12)
            try:
                raw = self.rfile.readline(MAX_REQUEST+1)
                if len(raw)>MAX_REQUEST: raise ValueError()
                result = {'ok':True, **supervisor.dispatch(json.loads(raw))}
            except SiteError as exc: result = {'ok':False, 'error':str(exc)}
            except Exception: result = {'ok':False, 'error':'SITE_OPERATION_UNAVAILABLE'}
            with contextlib.suppress(OSError): self.wfile.write(json.dumps(result).encode() + b'\n')
    class Server(socketserver.UnixStreamServer):
        timeout = .5
    server = Server(CONTROL, Handler)
    os.chmod(CONTROL, 0o600)
    stopping = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    signal.signal(signal.SIGINT, lambda *_: stopping.set())
    try:
        while not stopping.is_set():
            server.handle_request(); supervisor.tick()
    finally:
        supervisor.close(); server.server_close()
        with contextlib.suppress(FileNotFoundError): os.unlink(CONTROL)
        os.close(fd)


def main():
    if len(sys.argv)>1 and sys.argv[1]=='daemon':
        daemon(); return
    raw = sys.stdin.buffer.read(MAX_REQUEST+1)
    try:
        if len(raw)>MAX_REQUEST: raise ValueError()
        request = json.loads(raw)
        # Project lookup needs no supervisor and never starts an application.
        if request.get('action') == 'project':
            info, descriptor = project(request['project_id']); os.close(descriptor)
            print(json.dumps({'ok':True, 'project':info})); return
        try: value = rpc(request)
        except (OSError, ValueError):
            subprocess.Popen([sys.executable,'-I','-B',str(Path(__file__).resolve()),'daemon'],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True, env=command_env())
            deadline=time.monotonic()+4
            while True:
                try: value=rpc(request); break
                except (OSError,ValueError):
                    if time.monotonic()>deadline: raise SiteError('SITE_SUPERVISOR_UNAVAILABLE')
                    time.sleep(.1)
        print(json.dumps(value))
    except SiteError as exc: print(json.dumps({'ok':False,'error':str(exc)}))
    except Exception: print(json.dumps({'ok':False,'error':'SITE_OPERATION_UNAVAILABLE'}))


if __name__ == '__main__': main()
