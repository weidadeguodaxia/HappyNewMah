"""Fixed per-tenant PostgreSQL resources; only the root broker uses this module.

The tenant sees a read-only client directory and socket directory, never PGDATA,
admin credentials, the platform network, Docker socket or the backing image.
"""
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
import time
import uuid

CONFIG = Path('/etc/happynewmah-runtime/postgresql.json')
ROOT = Path('/opt/HappyNewMah-user-postgresql')
CLIENT = '/run/hm-postgresql/client'
SOCKET = '/run/hm-postgresql/socket'
LABEL = 'happynewmah.database'
SIZE_MIB = 2048
ENV = {'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'LANG': 'C.UTF-8'}
# Delays between observations, not database-start retries.
RESTORE_DELAYS = (0, 2, 5, 15, 30)


def atomic(path, data, uid=0, gid=0, mode=0o600):
    fd, name = tempfile.mkstemp(prefix='.pending-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            os.fchown(stream.fileno(), uid, gid)
            os.fchmod(stream.fileno(), mode)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.lexists(name):
            os.unlink(name)


class Databases:
    def __init__(self, controller, module):
        self.c, self.m = controller, module

    def enabled(self):
        if not os.path.lexists(CONFIG):
            return False
        self.m.secure_path(CONFIG)
        value = json.loads(CONFIG.read_bytes())
        if (set(value) != {'enabled', 'image'} or type(value['enabled']) is not bool
                or not isinstance(value['image'], str) or not re.fullmatch(r'sha256:[a-f0-9]{64}', value['image'])):
            self.m.fail('invalid_config', 'Invalid PostgreSQL configuration')
        self.image = value['image']
        return value['enabled']

    def folder(self, uid):
        return ROOT / self.m.canonical_uuid(uid)

    def shell(self, args):
        try:
            return subprocess.run(args, check=True, capture_output=True, timeout=30, env=ENV).stdout
        except (OSError, subprocess.SubprocessError):
            self.m.fail('database_storage_failed', 'Database storage operation failed; inspect before retry')

    def load(self, uid):
        folder = self.folder(uid)
        self.m.secure_path(folder, directory=True)
        path = folder / 'metadata.json'
        self.m.secure_path(path)
        value = json.loads(path.read_bytes())
        if (value.get('owner') != uid or not re.fullmatch(r'[a-zA-Z0-9_-]{48,100}', value.get('password', ''))
                or not re.fullmatch(r'sha256:[a-f0-9]{64}', value.get('image', ''))
                or self.m.canonical_uuid(value.get('instance')) != value['instance']
                or self.m.canonical_uuid(value.get('filesystem')) != value['filesystem']
                or value.get('sizeMiB') != SIZE_MIB or type(value.get('initialized')) is not bool
                or type(value.get('storageReady')) is not bool
                or value.get('container') is not None and not re.fullmatch(r'[a-f0-9]{64}', value['container'])):
            self.m.fail('unsafe_registry', 'Invalid database metadata')
        return value

    def save(self, value):
        atomic(self.folder(value['owner']) / 'metadata.json', json.dumps(value).encode())

    def storage(self, uid):
        ROOT.mkdir(mode=0o700, exist_ok=True)
        self.m.secure_path(ROOT, directory=True)
        folder = self.folder(uid)
        if not folder.exists():
            if shutil.disk_usage(ROOT).free < (SIZE_MIB + 8192) * 1048576:
                self.m.fail('database_capacity', 'Insufficient reserved database disk capacity')
            folder.mkdir(mode=0o700)
            self.save({'owner': uid, 'instance': str(uuid.uuid4()), 'filesystem': str(uuid.uuid4()),
                       'password': secrets.token_urlsafe(48), 'image': self.image, 'sizeMiB': SIZE_MIB,
                       'container': None, 'initialized': False, 'storageReady': False})
        value = self.load(uid)
        disk = folder / 'data.ext4'
        target = folder / 'data'
        target.mkdir(mode=0o700, exist_ok=True)
        if not value['storageReady']:
            # Do not reformat a backing file left by an interrupted preparation.
            if os.path.lexists(disk):
                self.m.fail('database_storage_unconfirmed', 'Incomplete database disk preparation requires recovery')
            fd = os.open(disk, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            try:
                os.posix_fallocate(fd, 0, SIZE_MIB * 1048576)
                os.fsync(fd)
            finally:
                os.close(fd)
            self.shell(['/usr/sbin/mkfs.ext4', '-q', '-m', '0', '-E',
                        'nodiscard,lazy_itable_init=0,lazy_journal_init=0', '-U', value['filesystem'], str(disk)])
            value['storageReady'] = True
            self.save(value)
        self.mount_data(value)
        self.client_dirs(folder, create=True)
        client = folder / 'client'
        atomic(client/'pgpass', f'{SOCKET}:5432:app:app_user:{value["password"]}\n'.encode(), 10000, 10000, 0o400)
        atomic(client/'pg_service.conf', (f'[workspace]\nhost={SOCKET}\nport=5432\ndbname=app\nuser=app_user\n'
                f'passfile={CLIENT}/pgpass\nconnect_timeout=5\n').encode(), 0, 10000, 0o444)
        self.write_instructions(client, value)
        return value

    def mount_data(self, value):
        uid = value['owner']
        folder = self.folder(uid)
        disk, target = folder/'data.ext4', folder/'data'
        self.m.secure_path(disk)
        if disk.stat().st_size != SIZE_MIB * 1048576:
            self.m.fail('unsafe_path', 'Database disk capacity mismatch')
        mounted = os.path.ismount(target)
        if not mounted:
            self.m.secure_path(target, directory=True)
            if any(target.iterdir()):
                self.m.fail('unsafe_path', 'Database mount target must be empty')
            # The broker has a systemd mount namespace; Docker runs in PID 1's.
            # Only these fixed mount/umount commands enter the host namespace.
            self.shell(['/usr/bin/nsenter', '--mount=/proc/1/ns/mnt', '--', '/usr/bin/mount',
                        '-o', 'loop,nosuid,nodev,noexec', str(disk), str(target)])
        device = self.m.verify_ext4_mount(target)
        actual = self.shell(['/usr/sbin/blkid', '-s', 'UUID', '-o', 'value', device]).decode().strip()
        if actual != value['filesystem']:
            self.m.fail('unsafe_path', 'Database filesystem identity mismatch')
        marker = target / '.tenant-id'
        # This directory is exclusively mounted in the rootless PG container.
        if not os.path.lexists(marker) and not value['initialized']:
            atomic(marker, uid.encode(), 999, 10000, 0o400)
        # Never block the broker on a malformed marker inside a tenant filesystem.
        fd = os.open(marker, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode) or os.read(fd, len(uid) + 1) != uid.encode():
                self.m.fail('unsafe_path', 'Database owner marker mismatch')
        finally:
            os.close(fd)
        os.chown(target, 999, 10000)
        os.chmod(target, 0o700)

    def client_dirs(self, folder, *, create):
        for name, owner, mode in [('socket', 999, 0o2750), ('client', 0, 0o755)]:
            path = folder / name
            if create and not os.path.lexists(path):
                path.mkdir(mode=mode)
                os.chown(path, owner, 10000)
                os.chmod(path, mode)
            info = path.lstat()
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != owner or info.st_gid != 10000
                    or stat.S_IMODE(info.st_mode) != mode):
                self.m.fail('unsafe_path', 'Database client or socket directory mismatch')

    def write_instructions(self, client, value):
        # Installed from reviewed source, never copied from a tenant path.
        instructions = Path(__file__).with_name('README.assistant.md').read_bytes()
        atomic(client/'README.md', instructions, 0, 10000, 0o444)

    def name(self, uid):
        return 'happynewmah-postgresql-user-' + self.m.canonical_uuid(uid)

    def owned(self, value, missing=False):
        obj = self.c.inspect('container', self.name(value['owner']))
        if obj is None:
            if not missing:
                self.m.fail('database_missing', 'Registered database container is missing')
            return None
        folder = self.folder(value['owner'])
        labels = obj['Config'].get('Labels', {})
        mounts = {m['Destination']: m for m in obj['Mounts'] if m['Type'] != 'tmpfs'}
        host = obj['HostConfig']
        valid = (obj['Id'] == value['container'] and obj['Image'] == value['image']
                 and obj['Name'] == '/' + self.name(value['owner'])
                 and labels.get('owner') == value['owner'] and labels.get('instance') == value['instance']
                 and labels.get('app') == 'happynewmah-user-postgresql'
                 and host['NetworkMode'] == 'none' and host['ReadonlyRootfs']
                 and host['Memory'] == 512 * 1048576 and host['MemorySwap'] == 512 * 1048576
                 and host['NanoCpus'] == 500000000 and host['PidsLimit'] == 128
                 and host['RestartPolicy']['Name'] == 'no' and not host.get('Privileged')
                 and host.get('CapDrop') == ['ALL'] and obj['Config']['User'] == '999:10000'
                 and set(mounts) == {'/pgdata', '/run/postgresql'})
        for destination, source in [('/pgdata', folder/'data'), ('/run/postgresql', folder/'socket')]:
            mount = mounts.get(destination, {})
            valid = valid and (mount.get('Type') == 'bind' and mount.get('Source') == str(source)
                              and mount.get('RW') is True and mount.get('Propagation') == 'rprivate')
        if not valid:
            self.m.fail('ownership_mismatch', 'Database container ownership or limits mismatch')
        return obj

    def ensure(self, uid):
        if not self.enabled():
            return
        value = self.storage(uid)
        obj = self.c.inspect('container', self.name(uid))
        if obj is not None and value['container'] is None:
            # Recover a lost create acknowledgement, verifying the pre-saved nonce.
            candidate = dict(value, container=obj['Id'])
            self.owned(candidate)
            value = candidate
            self.save(value)
        elif obj is None:
            if value['container'] is not None:
                self.m.fail('database_missing', 'Database container missing; explicit recovery required')
            folder = self.folder(uid)
            self.c.command(['container', 'create', '--pull', 'never', '--name', self.name(uid),
                '--label', 'app=happynewmah-user-postgresql', '--label', 'owner='+uid,
                '--label', 'instance='+value['instance'], '--network', 'none', '--user', '999:10000',
                '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges:true', '--read-only',
                '--memory', '512m', '--memory-swap', '512m', '--cpus', '0.5', '--pids-limit', '128',
                '--stop-timeout', '30', '--restart', 'no', '--log-driver', 'local',
                '--log-opt', 'max-size=1m', '--log-opt', 'max-file=2',
                '--tmpfs', '/tmp:rw,nosuid,nodev,noexec,size=32m,mode=1777',
                '--tmpfs', '/var/lib/postgresql:rw,nosuid,nodev,noexec,size=1m,mode=0700',
                '--env', 'HM_DATABASE_OWNER='+uid,
                '--mount', f'type=bind,src={folder}/data,dst=/pgdata,bind-propagation=rprivate',
                '--mount', f'type=bind,src={folder}/socket,dst=/run/postgresql,bind-propagation=rprivate',
                '--health-cmd', 'pg_isready -h /run/postgresql -U postgres -d postgres',
                '--health-interval', '15s', '--health-timeout', '3s', '--health-start-period', '20s',
                value['image']])
            value['container'] = self.c.inspect('container', self.name(uid))['Id']
            self.save(value)
        obj = self.owned(value)
        if not obj['State']['Running']:
            self.c.command(['container', 'start', value['container']])
        deadline = time.monotonic() + 25
        while True:
            code, _, _ = self.c.docker.run(['exec', '--user', '999:10000', value['container'],
                'pg_isready', '-h', '/run/postgresql', '-U', 'postgres', '-d', 'postgres'])
            if not code:
                break
            if time.monotonic() >= deadline:
                self.m.fail('database_not_ready', 'PostgreSQL startup failed; inspect before retry')
            time.sleep(.2)
        if not value['initialized']:
            sql = ("SELECT 'CREATE ROLE app_user LOGIN' WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname='app_user') \\gexec\n"
                f"ALTER ROLE app_user WITH NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS CONNECTION LIMIT 10 PASSWORD '{value['password']}';\n"
                "SELECT 'CREATE DATABASE app' WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname='app') \\gexec\n"
                "REVOKE ALL ON DATABASE app FROM PUBLIC; GRANT CONNECT ON DATABASE app TO app_user;\n"
                "REVOKE CONNECT ON DATABASE postgres, template1 FROM PUBLIC;\n"
                "\\connect app\nREVOKE ALL ON SCHEMA public FROM PUBLIC;\n"
                "CREATE SCHEMA IF NOT EXISTS app AUTHORIZATION app_user;\n"
                "ALTER ROLE app_user IN DATABASE app SET search_path = app;\n")
            self.c.command(['exec', '-i', '--user', '999:10000', value['container'], 'psql', '-X',
                '-v', 'ON_ERROR_STOP=1', '-h', '/run/postgresql', '-U', 'postgres', '-d', 'postgres'], sql.encode())
            value['initialized'] = True
            self.save(value)
        if not self.owned(value)['State']['Running']:
            self.m.fail('database_not_ready', 'Database running state unconfirmed')

    def restore(self, uid):
        """Boot only: no provisioning, credential rewrite, or readiness wait under the lifecycle lock."""
        if not self.enabled():
            return
        value = self.load(uid)
        if not (value['storageReady'] and value['initialized'] and value['container']):
            self.m.fail('database_storage_unconfirmed', 'Incomplete database requires explicit recovery')
        if self.owned(value)['State']['Running']:
            return
        self.mount_data(value)
        self.client_dirs(self.folder(uid), create=False)
        self.c.command(['container', 'start', value['container']])
        # PostgreSQL's existing Docker health check observes readiness asynchronously.

    def stop(self, uid):
        if not self.folder(uid).exists():
            return
        value = self.load(uid)
        obj = self.owned(value, missing=True)
        if obj and obj['State']['Running']:
            self.c.command(['container', 'stop', '--time', '30', value['container']])
            if self.owned(value)['State']['Running']:
                self.m.fail('database_stop_unconfirmed', 'Database stop unconfirmed')

    def purge(self, uid):
        if not self.folder(uid).exists():
            return
        value = self.load(uid)
        obj = self.owned(value, missing=True)
        if obj:
            self.c.command(['container', 'rm', value['container']])
            if self.c.inspect('container', self.name(uid)) is not None:
                self.m.fail('database_purge_unconfirmed', 'Database removal unconfirmed')
        target = self.folder(uid)/'data'
        if os.path.ismount(target):
            device = self.m.verify_ext4_mount(target)
            if self.shell(['/usr/sbin/blkid', '-s', 'UUID', '-o', 'value', device]).decode().strip() != value['filesystem']:
                self.m.fail('ownership_mismatch', 'Database filesystem mismatch')
            self.shell(['/usr/bin/nsenter', '--mount=/proc/1/ns/mnt', '--', '/usr/bin/umount', str(target)])
        if not shutil.rmtree.avoids_symlink_attacks:
            self.m.fail('unsafe_path', 'Symlink-safe deletion required')
        shutil.rmtree(self.folder(uid))

    def view(self, uid):
        if not self.folder(uid).exists():
            return {'provisioned': False, 'running': False}
        value = self.load(uid)
        obj = self.owned(value, missing=True)
        return {'provisioned': value['initialized'], 'running': bool(obj and obj['State']['Running']),
                'cpuMillis': 500, 'memoryMiB': 512, 'storageMiB': SIZE_MIB, 'diskHardQuotaEnforced': True,
                'transport': 'unix', 'instructions': CLIENT+'/README.md'}


def install(module):
    class DatabaseController(module.Controller):
        def databases(self):
            return Databases(self, module)

        def runtime_extra_mounts(self, rec):
            if not rec.get('database_enabled'):
                return []
            folder = self.databases().folder(rec['user_id'])
            return [(str(folder/'socket'), SOCKET), (str(folder/'client'), CLIENT)]

        def proxy_mount(self, rec):
            args = super().proxy_mount(rec)
            db = self.databases()
            if db.enabled():
                if not rec.get('database_enabled'):
                    rec['database_enabled'] = True
                    self.save(rec)
                db.ensure(rec['user_id'])
                for source, destination in self.runtime_extra_mounts(rec):
                    args += ['--mount', f'type=bind,src={source},dst={destination},readonly,bind-propagation=rprivate']
                args += ['--env', 'PGSERVICE=workspace', '--env', 'PGSERVICEFILE='+CLIENT+'/pg_service.conf']
            return args

        def create(self, uid):
            try:
                super().create(uid)
            except (module.ControlError, OSError):
                self.databases().stop(uid)
                raise
            rec = self.load(uid)
            if self.databases().enabled():
                if not rec.get('database_enabled'):
                    module.fail('database_rebuild_required', 'Existing runtime requires retain-data rebuild for PostgreSQL')
                self.databases().ensure(uid)
            return self.status(rec)

        def load(self, uid, optional=False):
            rec = super().load(uid, optional)
            if rec is not None and type(rec.get('database_enabled', False)) is not bool:
                module.fail('unsafe_registry', 'Invalid database registration')
            return rec

        def dispatch(self, req):
            uid = req.get('user_id')
            if req['op'] == 'start_user':
                rec = self.load(uid)
                # Perform ownership and admission checks before starting any service.
                if rec['state'] != 'ready':
                    module.fail('not_ready', 'User runtime requires recovery before start')
                self.owned(rec, 'volume')
                self.owned(rec, 'container')
                self.admit(uid)
                if rec.get('database_enabled'):
                    self.databases().ensure(uid)
            result = super().dispatch(req)
            if req['op'] == 'stop_user':
                self.databases().stop(uid)
                result = self.status(self.load(uid))
            return result

        def delete(self, rec, purge):
            # Validate both resources before mutating either one.
            self.owned(rec, 'volume', allow_missing=True)
            self.owned(rec, 'container', allow_missing=True)
            if self.databases().folder(rec['user_id']).exists():
                self.databases().owned(self.databases().load(rec['user_id']), missing=True)
            self.databases().stop(rec['user_id'])
            result = super().delete(rec, False)
            if purge:
                # Keep retained metadata while removing PG, then purge runtime data.
                self.databases().purge(rec['user_id'])
                result = super().delete(self.load(rec['user_id']), True)
            return result

        def status(self, rec):
            return {**super().status(rec), 'database': self.databases().view(rec['user_id'])}

        def restore_databases(self):
            pending = sorted(path.stem for path in self.root.glob('*.json'))
            for delay in RESTORE_DELAYS:
                if not pending:
                    return
                if delay:
                    time.sleep(delay)
                later = []
                for name in pending:
                    uid = None
                    restoring = False
                    try:
                        uid = module.canonical_uuid(name)
                        with self.locked():
                            rec = self.load(uid, optional=True)
                            if not rec or not rec.get('database_enabled') or rec['state'] != 'ready':
                                continue
                            obj = self.owned(rec, 'container', allow_missing=True)
                            if not obj or obj['State']['Status'] != 'running' or not obj['State']['Running']:
                                later.append(uid)
                                continue
                            self.owned(rec, 'volume')
                            restoring = True
                            self.databases().restore(uid)
                    except (module.ControlError, OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError) as exc:
                        # Only retry read-only discovery. A start timeout has an unknown outcome.
                        code = exc.code if isinstance(exc, module.ControlError) else 'database_unavailable'
                        if not restoring and code in ('busy', 'docker_failed', 'docker_timeout', 'docker_unavailable'):
                            later.append(uid)
                        print(json.dumps({'action': 'database_restore', 'user_id': uid,
                                          'result': code}), file=module.sys.stderr, flush=True)
                pending = later

    module.Controller = DatabaseController
