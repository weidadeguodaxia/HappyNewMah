#!/usr/bin/env python3
"""Root-owned HappyNewMah Docker broker. See README.md for the wire contract.

Only this host process accesses Docker. The manager is an authenticated, trusted
control plane, not a browser endpoint. Neither it nor a tenant supplies argv.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import selectors
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
import threading
import uuid
sys.path.insert(0, str(Path(__file__).resolve().parent))  # fixed root-owned install directory; supports python -I
from online_support import docker_stream, validate_messages, clean_frame, StreamError

APP = "happynewmah-runtime"
DEFAULT_CONFIG = "/etc/happynewmah-runtime/config.json"
DEFAULT_SOCKET = "/run/happynewmah-runtime/control.sock"
MAX_REQUEST = 65536
MAX_RESPONSE = 1024 * 1024
MAX_STREAM = 4 * 1024 * 1024
STREAM_TIMEOUT = 180
MAX_FRAME = 65536
CHAT_HELPER = "/usr/local/lib/happynewmah/runtime_chat.py"
WEB_PROFILE = re.compile(r"p[a-f0-9]{32}\Z")
PYTHON = "/usr/local/bin/python"
HELPER = "/usr/local/lib/happynewmah/runtime_profiles.py"
OPS = frozenset(("create_user", "list_users", "status_user", "start_user", "stop_user", "delete_user", "profile", "provision_profile", "usage_user", "chat"))
PROFILE_OPS = frozenset(("list", "status", "create", "delete", "configure", "start", "stop", "restart", "enable", "disable"))
NAME_RE = re.compile(r"[a-z][a-z0-9_-]{0,47}\Z")
ID_RE = re.compile(r"[a-f0-9]{64}\Z")
# Fresh volume only; never recurse through tenant-controlled symlinks or files.
INIT_CODE = "import os; os.chmod('/runtime',0o700); os.chown('/runtime',10000,10000)"


class ControlError(Exception):
    def __init__(self, code, message):
        self.code, self.message = code, message
        super().__init__(message)


def fail(code, message):
    raise ControlError(code, message)


def require(condition):
    """Security checks must remain active under python -O."""
    if not condition:
        raise ValueError("Invalid trusted metadata")


def canonical_uuid(value):
    if not isinstance(value, str):
        fail("invalid_request", "user_id must be a canonical lowercase UUID")
    try:
        if str(uuid.UUID(value)) != value:
            raise ValueError()
    except (ValueError, AttributeError):
        fail("invalid_request", "user_id must be a canonical lowercase UUID")
    return value


def decode_json(data):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate key")
            result[key] = value
        return result
    try:
        return json.loads(data, object_pairs_hook=unique,
                          parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    except (ValueError, UnicodeError, RecursionError):
        fail("invalid_json", "Invalid JSON")


def encoded(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode()


def error_response(exc):
    return {"ok": False, "error": {"code": exc.code, "message": exc.message}}


def secure_path(path, directory=False):
    """Do not permit symlink components or non-root writable ancestors."""
    path = Path(path)
    if not path.is_absolute():
        fail("unsafe_path", "Host paths must be absolute")
    for parent in reversed((path, *path.parents)):
        s = parent.lstat()
        if stat.S_ISLNK(s.st_mode) or s.st_uid != 0:
            fail("unsafe_path", "Host paths must be root-owned without symlinks")
        # Root-owned sticky /tmp is acceptable for isolated local tests.
        if s.st_mode & 0o022 and not (stat.S_ISDIR(s.st_mode) and s.st_mode & stat.S_ISVTX):
            fail("unsafe_path", "Host paths must not be group/world writable")
    s = path.lstat()
    if (directory and not stat.S_ISDIR(s.st_mode)) or (not directory and not stat.S_ISREG(s.st_mode)):
        fail("unsafe_path", "Unexpected host path type")


def verify_ext4_mount(path):
    """Reject an underlying directory if the dedicated mount disappears."""
    with open('/proc/self/mountinfo', encoding='utf-8') as handle:
        for line in handle:
            left, right = line.rstrip().split(' - ', 1)
            mount = re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), left.split()[4])
            if mount == str(path) and right.split()[0] == 'ext4':
                return right.split()[1]
    fail('unsafe_path', 'storage_root must be a dedicated qualified ext4 mount')


def load_config(path):
    secure_path(path)
    with open(path, "rb") as handle:
        raw = handle.read(MAX_REQUEST + 1)
    if len(raw) > MAX_REQUEST:
        fail("invalid_config", "Host configuration too large")
    return validate_config(decode_json(raw))


def validate_config(config):
    if not isinstance(config, dict) or set(config) - {"image", "registry", "socket", "memory", "cpus", "pids_limit", "timeout", "storage_root", "storage_uuid", "model", "model_proxy_enabled", "online_enabled", "proxy_users_dir", "proxy_sockets_dir", "proxy_usage_db", "max_users", "max_running_users"}:
        fail("invalid_config", "Unknown host configuration field")
    cfg = {"registry": "/var/lib/happynewmah-runtime", "socket": DEFAULT_SOCKET,
           "memory": "1g", "cpus": "1", "pids_limit": 128, "timeout": 45,
           "model": "hermes-llm", "model_proxy_enabled": False, "online_enabled": False,
           "max_users": 16, "max_running_users": 8,
           "proxy_users_dir": "/var/lib/happynewmah-model-proxy/users",
           "proxy_sockets_dir": "/run/happynewmah-model-proxy/users",
           "proxy_usage_db": "/var/lib/happynewmah-model-proxy/usage.sqlite", **config}
    if any(type(cfg[key]) is not bool for key in ("model_proxy_enabled", "online_enabled")):
        fail("invalid_config", "Online gates must be booleans")
    if not isinstance(cfg["model"], str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}", cfg["model"]):
        fail("invalid_config", "Invalid model alias")
    for key in ("proxy_users_dir", "proxy_sockets_dir", "proxy_usage_db"):
        value = cfg[key]
        if not isinstance(value, str) or not os.path.isabs(value) or str(Path(value)) != value or ".." in Path(value).parts or any(c in value for c in ",\n\r\x00"):
            fail("invalid_config", "Proxy paths must be canonical absolute host paths")
    if not isinstance(cfg.get("image"), str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", cfg["image"]):
        fail("invalid_config", "image must be an immutable sha256 image ID")
    if not isinstance(cfg["memory"], str) or not re.fullmatch(r"[1-9][0-9]{0,5}[mg]", cfg["memory"]):
        fail("invalid_config", "Invalid memory limit")
    if not isinstance(cfg["cpus"], str) or not re.fullmatch(r"(?:[1-9][0-9]?(?:\.[0-9]{1,2})?|0\.(?:[1-9][0-9]?|0[1-9]))", cfg["cpus"]):
        fail("invalid_config", "Invalid CPU limit")
    for key, low, high in (("pids_limit", 16, 4096), ("timeout", 1, 120), ("max_users", 1, 1024), ("max_running_users", 1, 1024)):
        if type(cfg[key]) is not int or not low <= cfg[key] <= high:
            fail("invalid_config", "Invalid host resource limit")
    for key in ("registry", "socket", *(("storage_root",) if "storage_root" in cfg else ())):
        if not isinstance(cfg[key], str) or not os.path.isabs(cfg[key]) or ".." in Path(cfg[key]).parts:
            fail("invalid_config", "Host paths must be absolute")
    if 'storage_root' in cfg and (str(Path(cfg['storage_root'])) != cfg['storage_root'] or any(c in cfg['storage_root'] for c in ',\n\r\x00')):
        fail('invalid_config', 'storage_root must be a canonical host path')
    if 'storage_uuid' in cfg:
        if 'storage_root' not in cfg or not isinstance(cfg['storage_uuid'], str) or not re.fullmatch(r'[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}', cfg['storage_uuid']):
            fail('invalid_config', 'storage_uuid requires a canonical filesystem UUID and storage_root')
    return cfg


class Docker:
    """Bound time AND captured bytes. Never inherit Docker context/env settings."""
    def __init__(self, timeout=45):
        self.timeout = timeout

    def run(self, args, data=None):
        argv = ["/usr/bin/docker", "--host", "unix:///var/run/docker.sock", *args]
        env = {"PATH": "/usr/bin:/bin", "HOME": "/root", "LANG": "C.UTF-8"}
        try:
            with tempfile.TemporaryFile() as stdin:
                stdin.write(data or b"")
                stdin.seek(0)
                process = subprocess.Popen(argv, stdin=stdin, stdout=subprocess.PIPE,
                                           stderr=subprocess.PIPE, env=env, shell=False)
                output = {"stdout": bytearray(), "stderr": bytearray()}
                try:
                    deadline = time.monotonic() + self.timeout
                    with selectors.DefaultSelector() as selector:
                        for stream, key in ((process.stdout, "stdout"), (process.stderr, "stderr")):
                            os.set_blocking(stream.fileno(), False)
                            selector.register(stream, selectors.EVENT_READ, key)
                        while selector.get_map():
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                fail("docker_timeout", "Docker operation timed out; reconcile before retry")
                            for key, _ in selector.select(min(remaining, 0.2)):
                                chunk = os.read(key.fileobj.fileno(), 8192)
                                if not chunk:
                                    selector.unregister(key.fileobj)
                                else:
                                    output[key.data].extend(chunk)
                                    if sum(map(len, output.values())) > MAX_RESPONSE:
                                        fail("docker_output_limit", "Docker output exceeded limit")
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        fail("docker_timeout", "Docker operation timed out; reconcile before retry")
                    try:
                        code = process.wait(timeout=remaining)
                    except subprocess.TimeoutExpired:
                        fail("docker_timeout", "Docker operation timed out; reconcile before retry")
                    return code, bytes(output["stdout"]), bytes(output["stderr"])
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.wait(timeout=5)
                    process.stdout.close()
                    process.stderr.close()
        except OSError:
            fail("docker_unavailable", "Docker executable or daemon unavailable")

    def stream(self, args, data):
        return docker_stream(args, data)


class Controller:
    def __init__(self, config, runner=None):
        if os.geteuid() != 0:
            fail("forbidden", "Host controller requires root")
        self.config = validate_config(config)
        self.root = Path(self.config["registry"])
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        secure_path(self.root, directory=True)
        if self.root.stat().st_mode & 0o077:
            fail("unsafe_path", "Registry must be private (0700)")
        self.docker = runner or Docker(self.config["timeout"])
        self.chat_slots = threading.BoundedSemaphore(4)
        self.storage_root = Path(self.config['storage_root']) if 'storage_root' in self.config else None
        if self.storage_root is not None:
            self.check_storage_root()

    def check_storage_root(self):
        secure_path(self.storage_root, directory=True)
        s = self.storage_root.lstat()
        if s.st_gid != 0 or stat.S_IMODE(s.st_mode) != 0o700:
            fail('unsafe_path', 'storage_root must be root:root mode 0700')
        device = verify_ext4_mount(self.storage_root)
        if 'storage_uuid' in self.config:
            try:
                actual = subprocess.check_output(['/usr/sbin/blkid', '-s', 'UUID', '-o', 'value', device], timeout=5, stderr=subprocess.DEVNULL, env={'PATH':'/usr/sbin:/usr/bin:/bin'}).decode().strip()
            except (OSError, subprocess.SubprocessError, UnicodeError):
                fail('unsafe_path', 'Cannot verify storage filesystem UUID')
            if actual != self.config['storage_uuid']:
                fail('unsafe_path', 'Storage filesystem UUID mismatch')

    def bind_storage(self, rec):
        self.check_storage_root()
        path = self.storage_root / canonical_uuid(rec['user_id'])
        if rec.get('storage_path') != str(path):
            fail('unsafe_registry', 'Storage path mismatch')
        try:
            s = path.lstat()
        except FileNotFoundError:
            if not rec['volume_created'] and rec['storage_identity'] is None:
                return None
            fail('resource_missing', 'Registered bind storage is missing')
        if (not rec['volume_created'] or not stat.S_ISDIR(s.st_mode)
                or (s.st_uid, s.st_gid, stat.S_IMODE(s.st_mode)) != (10000, 10000, 0o700)
                or s.st_ino != rec['storage_identity'][1]
                or ('storage_uuid' not in self.config and s.st_dev != rec['storage_identity'][0])
                or s.st_dev != self.storage_root.stat().st_dev):
            fail('ownership_mismatch', 'Bind storage identity or metadata mismatch')
        return path

    def purge_bind(self, rec):
        # Called only after owned containers are removed. Never follow children.
        path = self.bind_storage(rec)
        if path is not None:
            if not shutil.rmtree.avoids_symlink_attacks:
                fail('unsafe_path', 'Symlink-safe rmtree is required')
            shutil.rmtree(path)
            if os.path.lexists(path):
                fail('verification_failed', 'Bind storage removal not confirmed')
            fd = os.open(self.storage_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        rec['volume_created'] = False
        rec['storage_identity'] = None
        self.save(rec)

    @contextlib.contextmanager
    def locked(self):
        fd = os.open(self.root / ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            s = os.fstat(fd)
            if s.st_uid != 0 or s.st_mode & 0o077 or not stat.S_ISREG(s.st_mode):
                fail("unsafe_registry", "Invalid registry lock")
            deadline = time.monotonic() + self.config["timeout"]
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        fail("busy", "Controller busy; retry later")
                    time.sleep(0.02)
            yield
        finally:
            os.close(fd)

    @staticmethod
    def names(uid):
        return APP + "-" + uid, APP + "-data-" + uid

    def save(self, record):
        target = self.root / (record["user_id"] + ".json")
        fd, temporary = tempfile.mkstemp(prefix=".record-", dir=self.root)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(encoded(record))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, target)
            self.sync_directory()
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def sync_directory(self):
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def load(self, uid, optional=False):
        path = self.root / (uid + ".json")
        if not path.exists() and not path.is_symlink():
            if optional:
                return None
            fail("not_registered", "User is not registered")
        secure_path(path)
        if path.stat().st_mode & 0o077:
            fail("unsafe_registry", "Registry records must be private")
        with path.open("rb") as handle:
            raw = handle.read(MAX_RESPONSE + 1)
        if len(raw) > MAX_RESPONSE:
            fail("unsafe_registry", "Invalid registry record")
        rec = decode_json(raw)
        try:
            name, volume = self.names(uid)
            require(rec["user_id"] == uid and rec["name"] == name and rec["volume"] == volume)
            require(canonical_uuid(rec["instance"]) == rec["instance"])
            require(rec["container_id"] is None or (isinstance(rec["container_id"], str) and ID_RE.fullmatch(rec["container_id"])))
            require(rec["helper_id"] is None or (isinstance(rec["helper_id"], str) and ID_RE.fullmatch(rec["helper_id"])))
            require(rec["state"] in {"creating", "ready", "retained", "purged", "cleanup_required", "deleting"})
            require(re.fullmatch(r"sha256:[a-f0-9]{64}", rec["image"]))
            require(type(rec["volume_created"]) is bool)
            backend = rec.get('storage_backend', 'volume')
            require(backend == ('bind' if self.storage_root is not None else 'volume'))
            if backend == 'bind':
                require(rec['storage_path'] == str(self.storage_root / uid))
                identity = rec['storage_identity']
                require((identity is None and not rec['volume_created']) or
                        (rec['volume_created'] and isinstance(identity, list) and len(identity) == 2
                         and all(type(n) is int and n >= 0 for n in identity)))
            require(isinstance(rec["profiles"], dict) and "default" in rec["profiles"] and len(rec["profiles"]) <= 5)
            require(type(rec.get('proxy_enabled', False)) is bool)
            require(rec.get('schema_version', 1) in (1, 2))
            bootstrap = rec.get('bootstrap', {})
            require(isinstance(bootstrap, dict) and set(bootstrap) <= set(rec['profiles']))
            ports = set()
            for name, item in bootstrap.items():
                require((WEB_PROFILE.fullmatch(name) or re.fullmatch(r'default|p-[a-f0-9]{32}', name)) and isinstance(item, dict) and set(item) == {'port', 'state'})
                require(type(item['port']) is int and 19000 <= item['port'] <= 19004 and item['port'] not in ports)
                require(item['state'] in ('pending', 'ready'))
                ports.add(item['port'])
            for profile, state in rec["profiles"].items():
                require(NAME_RE.fullmatch(profile) and isinstance(state, dict) and set(state) == {"running", "enabled", "uncertain"})
                require(all(type(v) is bool for v in state.values()))
        except (ValueError, KeyError, TypeError, ControlError):
            fail("unsafe_registry", "Registry identity or metadata mismatch")
        return rec

    def command(self, args, data=None):
        code, out, _ = self.docker.run(args, data)
        if code:
            fail("docker_failed", "Docker operation failed")
        return out.strip()

    def inspect(self, kind, identifier):
        code, out, err = self.docker.run([kind, "inspect", identifier])
        if code:
            # Distinguish missing resources from daemon/permission failures.
            expected = b"no such container" if kind == "container" else b"no such volume"
            if code == 1 and expected in err.lower() and identifier.encode() in err:
                return None
            fail("docker_failed", "Cannot inspect Docker resource")
        value = decode_json(out)
        if not isinstance(value, list) or len(value) != 1 or not isinstance(value[0], dict):
            fail("docker_invalid", "Invalid Docker inspect result")
        return value[0]

    @staticmethod
    def labels(rec):
        return {"app": APP, "owner": rec["user_id"], "instance": rec["instance"]}

    def label_args(self, rec):
        return [item for key, value in self.labels(rec).items() for item in ("--label", key + "=" + value)]

    def runtime_extra_mounts(self, rec):
        return []

    def owned(self, rec, kind, helper=False, allow_missing=False):
        if kind == 'volume' and rec.get('storage_backend') == 'bind':
            path = self.bind_storage(rec)
            if path is None and not allow_missing:
                fail('resource_missing', 'Registered bind storage is missing')
            return path
        name = rec["volume"] if kind == "volume" else rec["name"] + ("-init" if helper else "")
        obj = self.inspect(kind, name)
        if obj is None:
            if allow_missing:
                return None
            fail("resource_missing", "Registered resource is missing; explicit recovery required")
        try:
            labels = obj.get("Labels", {}) if kind == "volume" else obj["Config"].get("Labels", {})
            require(isinstance(labels, dict) and all(labels.get(k) == v for k, v in self.labels(rec).items()))
            if kind == "volume":
                require(obj["Name"] == name and obj["Driver"] == "local")
                require(not obj.get("Options"))
            else:
                require(obj["Name"] == "/" + name)
                require(ID_RE.fullmatch(obj["Id"]))
                require(obj["Id"] == rec["helper_id" if helper else "container_id"])
                require(obj["Image"] == rec["image"])
                mounts = obj["Mounts"]
                # Docker includes tmpfs mounts in some engine versions.
                volumes = [m for m in mounts if m.get("Type") != "tmpfs"]
                extra = [] if helper else self.runtime_extra_mounts(rec)
                for source, destination in extra:
                    selected = [m for m in volumes if m.get('Destination') == destination]
                    require(len(selected) == 1 and selected[0].get('Type') == 'bind'
                            and selected[0].get('Source') == source and selected[0].get('RW') is False
                            and selected[0].get('Propagation') == 'rprivate')
                    volumes = [m for m in volumes if m.get('Destination') != destination]
                proxy = rec.get('proxy_enabled', False) and not helper
                codex = not helper and obj['Config'].get('Labels', {}).get('happynewmah.codex') == '1'
                require(len(volumes) == (2 if proxy else 1) + int(codex))
                if codex:
                    shared = [m for m in volumes if m.get('Destination') == '/etc/codex']
                    require(len(shared) == 1 and shared[0].get('Type') == 'bind'
                            and shared[0].get('Source') == '/opt/HappyNewMah/project/codex'
                            and shared[0].get('RW') is False and shared[0].get('Propagation') == 'rprivate')
                    volumes = [m for m in volumes if m.get('Destination') != '/etc/codex']
                runtime_mounts = [m for m in volumes if m.get('Destination') == '/runtime']
                require(len(runtime_mounts) == 1)
                volumes = runtime_mounts + [m for m in volumes if m.get('Destination') != '/runtime']
                if proxy:
                    mount = volumes[1]
                    require(mount.get('Type') == 'bind' and mount.get('Source') == str(self.proxy_folder(rec['user_id'])))
                    require(mount.get('Destination') == '/run/hm-model' and mount.get('RW') is False and mount.get('Propagation') == 'rprivate')
                if rec.get('storage_backend') == 'bind':
                    require(volumes[0].get('Type') == 'bind' and volumes[0].get('Source') == rec['storage_path'])
                    require(volumes[0].get('RW') is True and volumes[0].get('Propagation') == 'rprivate')
                else:
                    require(volumes[0].get('Type') == 'volume' and volumes[0].get('Name') == rec['volume'])
        except (ValueError, KeyError, TypeError):
            fail("ownership_mismatch", "Docker resource ownership or identity mismatch")
        return obj

    def adopt_created(self, rec, helper=False):
        """Recover a lost create response using the pre-persisted instance nonce."""
        obj = self.inspect("container", rec["name"] + ("-init" if helper else ""))
        if obj is None:
            return None
        candidate = dict(rec)
        candidate["helper_id" if helper else "container_id"] = obj.get("Id")
        self.owned(candidate, "container", helper=helper)
        rec.update(candidate)
        self.save(rec)
        return obj["Id"]

    def validate_request(self, request):
        if not isinstance(request, dict) or not isinstance(request.get("op"), str) or request["op"] not in OPS:
            fail("invalid_request", "Unsupported operation")
        op = request["op"]
        allowed = {"op"} if op == "list_users" else {"op", "user_id"}
        if op == "delete_user":
            allowed.add("purge_data")
        if op == "profile":
            allowed |= {"operation", "profile", "config", "env"}
        if op in ("provision_profile", "chat"):
            allowed.add("profile")
        if op == "chat":
            allowed.add("messages")
        if set(request) - allowed:
            fail("invalid_request", "Unknown request field")
        if op != "list_users":
            canonical_uuid(request.get("user_id"))
        if "purge_data" in request and type(request["purge_data"]) is not bool:
            fail("invalid_request", "purge_data must be boolean")
        if op in ("provision_profile", "chat"):
            if not isinstance(request.get('profile'), str) or not WEB_PROFILE.fullmatch(request['profile']):
                fail('invalid_request', 'profile must be p followed by a lowercase UUID hex value')
        if op == 'chat':
            try:
                validate_messages(request.get('messages'))
            except (ValueError, UnicodeError):
                fail('invalid_request', 'messages require user/assistant text, max 60000 bytes each and 64000 total')
        if op == "profile":
            operation = request.get("operation")
            if not isinstance(operation, str) or operation not in PROFILE_OPS:
                fail("invalid_request", "Unsupported profile operation")
            if operation == "list":
                if set(request) - {"op", "user_id", "operation"}:
                    fail("invalid_request", "list accepts no profile or configuration")
            elif not isinstance(request.get("profile"), str) or not NAME_RE.fullmatch(request["profile"]):
                fail("invalid_request", "Invalid profile name")
            for field in ("config", "env"):
                if field in request:
                    if operation != "configure" or not isinstance(request[field], dict):
                        fail("invalid_request", "Configuration only allowed on configure")
                    if field == "env" and any(not re.fullmatch(r"[A-Z_][A-Z0-9_]{0,127}", k) or not isinstance(v, str) or "\x00" in v for k, v in request[field].items()):
                        fail("invalid_request", "Invalid environment mapping")
        if len(encoded(request)) > MAX_REQUEST:
            fail("request_too_large", "Request exceeds size limit")
        return request

    def handle(self, request):
        action, uid = "invalid", None
        try:
            request = self.validate_request(request)
            action, uid = request["op"], request.get("user_id")
            if action == 'chat':
                fail('stream_required', 'Chat requires the streaming socket protocol')
            with self.locked():
                result = self.dispatch(request)
            response = {"ok": True, **result}
            if len(encoded(response)) + 1 > MAX_RESPONSE:
                fail("response_too_large", "Response exceeds size limit")
            outcome = "ok"
        except ControlError as exc:
            response, outcome = error_response(exc), exc.code
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            response = error_response(ControlError("internal_error", "Host controller operation failed"))
            outcome = "internal_error"
        # Deliberately exclude profile/config/env, subprocess output, exception text.
        print(json.dumps({"action": action, "user_id": uid, "result": outcome}), file=sys.stderr, flush=True)
        return response

    def dispatch(self, req):
        op, uid = req["op"], req.get("user_id")
        if op == "list_users":
            users = []
            for path in sorted(self.root.glob("*.json")):
                canonical_uuid(path.stem)
                users.append(self.summary(self.load(path.stem)))
            return {"users": users, **self.policy()}
        if op == "create_user":
            return self.create(uid)
        if op == 'provision_profile':
            return self.provision(uid, req['profile'])
        rec = self.load(uid)
        if op == 'usage_user':
            return self.usage(rec)
        if op == "status_user":
            return self.status(rec)
        if op == "delete_user":
            return self.delete(rec, req.get("purge_data", False))
        if rec["state"] != "ready":
            fail("not_ready", "User is not ready; inspect status and recover explicitly")
        self.owned(rec, "volume")
        obj = self.owned(rec, "container")
        if op == "profile":
            if not obj.get("State", {}).get("Running"):
                fail("not_running", "User container is stopped")
            return self.profile(rec, req)
        if op == 'start_user' and not obj.get('State', {}).get('Running'):
            self.admit(uid)
        self.command(["container", "start" if op == "start_user" else "stop", *([] if op == "start_user" else ["--time", "60"]), rec["container_id"]])
        actual = self.owned(rec, "container")
        expected = op == "start_user"
        if bool(actual.get("State", {}).get("Running")) != expected:
            fail("verification_failed", "Container state did not match request")
        return self.status(rec)

    def policy(self):
        return {"runtimeIntegrationAllowed": self.config['online_enabled'] and self.config['model_proxy_enabled'], "network": "none", "diskHardQuotaEnforced": False,
                "limits": {"max_profiles": 5, "max_named_profiles": 4, "max_running": 2,
                           "max_users": self.config['max_users'], "max_running_users": self.config['max_running_users'],
                           "scope": "platform-managed profiles only"}}

    def summary(self, rec):
        return {"user_id": rec["user_id"], "container_id": rec["container_id"],
                "state": rec["state"], "volume": rec["volume"], "image": rec["image"]}

    def status(self, rec):
        obj = self.owned(rec, "container", allow_missing=True)
        volume = self.owned(rec, "volume", allow_missing=True)
        return {**self.summary(rec), "container_present": obj is not None, "volume_present": volume is not None,
                "running": bool(obj and obj.get("State", {}).get("Running")), **self.policy()}

    def sandbox(self, rec=None):
        c = dict(self.config)
        if rec and rec.get('resource_limits'):
            limits = rec['resource_limits']
            c.update(cpus=str(limits['cpuMillis'] / 1000), memory=str(limits['memoryMiB']) + 'm')
        return ["--init", "--stop-timeout", "60", "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true", "--read-only", "--network", "none",
                "--memory", c["memory"], "--memory-swap", c["memory"], "--cpus", c["cpus"], "--pids-limit", str(c["pids_limit"]),
                "--tmpfs", "/tmp:rw,nosuid,nodev,noexec,size=128m,mode=1777"]

    def proxy_folder(self, uid):
        return Path(self.config['proxy_sockets_dir']) / canonical_uuid(uid)

    def admit(self, uid, *, new_user=False):
        """Called only under the registry lock; retained registrations count."""
        records = [self.load(canonical_uuid(path.stem)) for path in self.root.glob('*.json')]
        if new_user and sum(rec['state'] != 'purged' for rec in records) >= self.config['max_users']:
            fail('user_quota', 'Registered user capacity reached (retained users count)')
        running = 0
        for rec in records:
            if rec['container_id'] is not None:
                obj = self.owned(rec, 'container', allow_missing=True)
                if obj and obj.get('State', {}).get('Running'):
                    if rec['user_id'] == uid:
                        return
                    running += 1
        if running >= self.config['max_running_users']:
            fail('running_user_quota', 'Running user container capacity reached')

    def register_proxy(self, uid):
        """Root-only token registration. The proxy daemon owns socket creation."""
        directory = Path(self.config['proxy_users_dir'])
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        secure_path(directory, directory=True)
        if directory.stat().st_mode & 0o077:
            fail('unsafe_path', 'Proxy registrations must be private')
        target = directory / (canonical_uuid(uid) + '.json')
        if not os.path.lexists(target):
            fd, temporary = tempfile.mkstemp(prefix='.proxy-', dir=directory)
            try:
                with os.fdopen(fd, 'wb') as handle:
                    handle.write(encoded({'user_id': uid, 'token': secrets.token_urlsafe(48), 'enabled': True}))
                    handle.flush()
                    os.fsync(handle.fileno())
                # Do not replace an existing credential, even after interrupted retries.
                try:
                    os.link(temporary, target)
                except FileExistsError:
                    pass
                fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            finally:
                os.unlink(temporary)
        secure_path(target)
        if stat.S_IMODE(target.stat().st_mode) != 0o600:
            fail('unsafe_path', 'Proxy registration must be root mode 0600')
        with target.open('rb') as handle:
            raw = handle.read(4097)
        if len(raw) > 4096:
            fail('unsafe_registry', 'Invalid proxy registration')
        registration = decode_json(raw)
        if (not isinstance(registration, dict) or registration.get('user_id') != uid
                or registration.get('enabled') is not True
                or not isinstance(registration.get('token'), str)
                or not re.fullmatch(r'[A-Za-z0-9_-]{32,256}', registration['token'])):
            fail('unsafe_registry', 'Invalid or disabled proxy registration')
        deadline = time.monotonic() + self.config['timeout']
        folder = self.proxy_folder(uid)
        while True:
            try:
                secure_path(folder, directory=True)
                s, sock = folder.lstat(), (folder / 'model.sock').lstat()
                if ((s.st_uid, s.st_gid, stat.S_IMODE(s.st_mode)) != (0, 10000, 0o750)
                        or not stat.S_ISSOCK(sock.st_mode)
                        or (sock.st_uid, sock.st_gid, stat.S_IMODE(sock.st_mode)) != (0, 10000, 0o660)):
                    fail('unsafe_path', 'Proxy socket ownership or permissions mismatch')
                return registration['token']
            except FileNotFoundError:
                if time.monotonic() >= deadline:
                    fail('proxy_unavailable', 'User model proxy socket is not ready')
                time.sleep(0.05)

    def proxy_mount(self, rec):
        if not rec.get('proxy_enabled', False):
            return []
        self.register_proxy(rec['user_id'])
        return ['--mount', 'type=bind,src=' + str(self.proxy_folder(rec['user_id']))
                + ',dst=/run/hm-model,readonly,bind-propagation=rprivate']

    def provision(self, uid, name):
        if not self.config['model_proxy_enabled']:
            fail('proxy_disabled', 'Model proxy must be enabled before provisioning')
        self.create(uid)
        rec = self.load(uid)
        if not rec.get('proxy_enabled'):
            fail('proxy_mount_required', 'Existing offline container requires explicit recreation with its own proxy mount')
        obj = self.owned(rec, 'container')
        if not obj.get('State', {}).get('Running'):
            self.admit(uid)
            self.command(['container', 'start', rec['container_id']])
            if not self.owned(rec, 'container').get('State', {}).get('Running'):
                fail('verification_failed', 'User container did not start')
        deadline = time.monotonic() + self.config['timeout']
        while True:
            try:
                self.runtime_call(rec, {'action': 'list'})
                break
            except ControlError as exc:
                if exc.code not in ('runtime_rejected', 'docker_failed') or time.monotonic() >= deadline:
                    raise
                time.sleep(0.1)
        profiles = rec['profiles']
        if name not in profiles:
            if len(profiles) >= 5:
                fail('profile_quota', 'Maximum four named profiles plus default (five native profiles total)')
            profiles[name] = {'running': False, 'enabled': False, 'uncertain': True}
        rec['schema_version'] = 2
        bootstrap = rec.setdefault('bootstrap', {})
        if name not in bootstrap:
            used = {item['port'] for item in bootstrap.values()}
            bootstrap[name] = {'port': next(port for port in range(19000, 19005) if port not in used), 'state': 'pending'}
        self.save(rec)  # Reserve name/port before native create or configuration.
        token = self.register_proxy(uid)
        self.runtime_call(rec, {'action': 'provision', 'profile': name,
                               'model': self.config['model'], 'token': token,
                               'port': bootstrap[name]['port']})
        actual = self.runtime_call(rec, {'action': 'bootstrap_status', 'profile': name})
        if (actual.get('name') != name or actual.get('configured') is not True
                or actual.get('port') != bootstrap[name]['port']):
            fail('verification_failed', 'Profile bootstrap could not be confirmed')
        bootstrap[name]['state'] = 'ready'
        profiles[name]['uncertain'] = False
        self.save(rec)
        return {'user_id': uid, 'profile': name, 'provisioned': True,
                'bootstrap': 'ready', **self.policy()}

    def usage(self, rec):
        # The proxy module implements a read-only, parameterized aggregate.
        try:
            from host_model_proxy import read_usage
            secure_path(self.config['proxy_usage_db'])
            value = read_usage(self.config['proxy_usage_db'], rec['user_id'])
        except Exception:
            fail('usage_unavailable', 'Model usage is unavailable')
        counts = ('requests_today', 'requests_total', 'active_requests', 'usage_known_requests', 'usage_unknown_requests')
        tokens = ('input_tokens', 'output_tokens', 'total_tokens')
        if not isinstance(value, dict) or value.get('user_id') != rec['user_id']:
            fail('usage_unavailable', 'Model usage is unavailable')
        if any(type(value.get(k)) is not int or not 0 <= value[k] <= 10**15 for k in counts):
            fail('usage_unavailable', 'Model usage is unavailable')
        if any(value.get(k) is not None and (type(value[k]) is not int or not 0 <= value[k] <= 10**15) for k in tokens):
            fail('usage_unavailable', 'Model usage is unavailable')
        date = value.get('date')
        if not isinstance(date, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', date):
            fail('usage_unavailable', 'Model usage is unavailable')
        return {'user_id': rec['user_id'], 'usage': {'date': date, **{key: value.get(key) for key in (*counts, *tokens)}}}

    def chat(self, request):
        """Authorize while locked, then stream without holding registry locks."""
        acquired, chat_fd = False, None
        try:
            req = self.validate_request(request)
            if req['op'] != 'chat':
                fail('invalid_request', 'Streaming requires chat')
            if not self.policy()['runtimeIntegrationAllowed']:
                fail('online_disabled', 'Online chat is disabled')
            acquired = self.chat_slots.acquire(blocking=False)
            if not acquired:
                fail('busy', 'Chat capacity reached; retry later')
            with self.locked():
                rec = self.load(req['user_id'])
                name = req['profile']
                if name not in rec['profiles']:
                    fail('profile_not_managed', 'Profile is not owned by this user')
                if rec.get('bootstrap', {}).get(name, {}).get('state') != 'ready' or not rec.get('proxy_enabled'):
                    fail('not_provisioned', 'Profile must be provisioned before chat')
                if rec['state'] != 'ready':
                    fail('not_ready', 'User is not ready')
                self.owned(rec, 'volume')
                if not self.owned(rec, 'container').get('State', {}).get('Running'):
                    fail('not_running', 'User container is stopped')
                actual = self.runtime_call(rec, {'action': 'status', 'profile': name})
                if actual.get('name') != name or actual.get('state') != 'running':
                    fail('not_running', 'Profile must be running before chat')
                args = ['exec', '-i', '--user', '10000:10000', rec['container_id'], PYTHON, CHAT_HELPER]
                payload = encoded({'profile': name, 'messages': req['messages']}) + b'\n'
                chat_fd = os.open(self.root / ('.chat-' + rec['user_id'] + '-' + name),
                                  os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
                s = os.fstat(chat_fd)
                if s.st_uid != 0 or s.st_mode & 0o077 or not stat.S_ISREG(s.st_mode):
                    fail('unsafe_registry', 'Invalid chat lock')
                try:
                    fcntl.flock(chat_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    fail('busy', 'Profile already has an active chat')
            total, done = 0, False
            deadline = time.monotonic() + STREAM_TIMEOUT
            with contextlib.closing(self.docker.stream(args, payload)) as stream:
                for raw in stream:
                    frame = clean_frame(raw)
                    size = len(encoded(frame)) + 1
                    total += size
                    if done or size > MAX_FRAME or total > MAX_STREAM or time.monotonic() >= deadline:
                        raise StreamError()
                    done = frame['type'] == 'done'
                    yield frame
            if not done:
                raise StreamError()
        except ControlError as exc:
            yield {'type': 'error', **error_response(exc)}
        except Exception:
            yield {'type': 'error', **error_response(ControlError('chat_failed', 'Chat failed or exceeded its limits'))}
        finally:
            if chat_fd is not None:
                os.close(chat_fd)
            if acquired:
                self.chat_slots.release()

    def create(self, uid):
        previous = self.load(uid, optional=True)
        if previous is None or previous['state'] == 'retained':
            self.admit(uid, new_user=previous is None)
        if self.config['model_proxy_enabled']:
            self.register_proxy(uid)
        if self.storage_root is not None:
            return self.create_bind(uid)
        old = self.load(uid, optional=True)
        if old is not None:
            if old["state"] == "ready":
                self.owned(old, "volume")
                self.owned(old, "container")
                return self.status(old)
            fail("already_registered", "User metadata exists; explicit recovery or purge required")
        name, volume = self.names(uid)
        for kind, identifier in (("container", name), ("container", name + "-init"), ("volume", volume)):
            if self.inspect(kind, identifier) is not None:
                fail("name_collision", "Unregistered Docker resource already uses reserved name")
        rec = {"user_id": uid, "name": name, "volume": volume, "instance": str(uuid.uuid4()),
               "container_id": None, "helper_id": None, "image": self.config["image"], "state": "creating",
               "volume_created": False, "proxy_enabled": self.config['model_proxy_enabled'], "profiles": {"default": {"running": False, "enabled": False, "uncertain": False}}}
        self.save(rec)
        try:
            self.command(["volume", "create", "--driver", "local", *self.label_args(rec), volume])
            self.owned(rec, "volume")
            rec["volume_created"] = True
            self.save(rec)
            mount = "type=volume,src=" + volume + ",dst=/runtime,volume-nocopy"
            # Explicit entrypoint and constant Python only. CAP_CHOWN is the sole
            # extra capability of the short-lived root initializer.
            helper_args = ["container", "create", "--pull", "never", "--name", name + "-init", *self.label_args(rec), *self.sandbox(),
                           "--user", "0:0", "--cap-add", "CHOWN", "--mount", mount, "--entrypoint", PYTHON,
                           rec["image"], "-c", INIT_CODE]
            self.command(helper_args)
            self.adopt_created(rec, helper=True)
            self.owned(rec, "container", helper=True)
            self.command(["container", "start", "--attach", rec["helper_id"]])
            helper = self.owned(rec, "container", helper=True)
            if helper.get("State", {}).get("Running") or helper.get("State", {}).get("ExitCode") != 0:
                fail("initialization_failed", "Volume initialization failed")
            self.command(["container", "rm", rec["helper_id"]])
            if self.owned(rec, "container", helper=True, allow_missing=True) is not None:
                fail("verification_failed", "Initializer removal not confirmed")
            rec["helper_id"] = None
            self.save(rec)
            self.owned(rec, "volume")
            self.command(["container", "create", "--pull", "never", "--name", name, *self.label_args(rec), *self.sandbox(rec),
                          "--user", "10000:10000", "--restart", "unless-stopped", "--mount", mount, *self.proxy_mount(rec), rec["image"]])
            self.adopt_created(rec)
            self.owned(rec, "container")
            self.command(["container", "start", rec["container_id"]])
            if not self.owned(rec, "container").get("State", {}).get("Running"):
                fail("verification_failed", "User container did not start")
            rec["state"] = "ready"
            self.save(rec)
            return self.status(rec)
        except (ControlError, OSError):
            # Preserve a durable journal before attempting owned-only rollback.
            rec["state"] = "cleanup_required"
            self.save(rec)
            try:
                self.rollback(rec)
            except (ControlError, OSError):
                self.save(rec)
            raise

    def create_bind(self, uid):
        self.check_storage_root()
        rec = self.load(uid, optional=True)
        path = self.storage_root / uid
        if rec is not None:
            if rec['state'] == 'ready':
                self.owned(rec, 'volume')
                self.owned(rec, 'container')
                return self.status(rec)
            if rec['state'] != 'retained':
                fail('already_registered', 'User metadata requires explicit recovery')
            self.owned(rec, 'volume')
            if rec['container_id'] is not None or rec['helper_id'] is not None:
                fail('unsafe_registry', 'Retained storage still has container identities')
        elif os.path.lexists(path):
            fail('name_collision', 'Unregistered storage exists')
        name, volume = self.names(uid)
        for kind, identifier in (('container', name), ('container', name + '-init'), ('volume', volume)):
            if self.inspect(kind, identifier) is not None:
                fail('name_collision', 'Reserved Docker resource already exists')
        if rec is None:
            rec = {'user_id': uid, 'name': name, 'volume': volume, 'instance': str(uuid.uuid4()),
                   'container_id': None, 'helper_id': None, 'image': self.config['image'],
                   'state': 'creating', 'volume_created': False, 'storage_backend': 'bind',
                   'storage_path': str(path), 'storage_identity': None, 'proxy_enabled': self.config['model_proxy_enabled'],
                   'profiles': {'default': {'running': False, 'enabled': False, 'uncertain': False}}}
        rec['state'] = 'creating'
        rec['proxy_enabled'] = self.config['model_proxy_enabled']
        self.save(rec)
        try:
            if not rec['volume_created']:
                path.mkdir(mode=0o700)
                fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    os.fchown(fd, 10000, 10000)
                    os.fchmod(fd, 0o700)
                    s = os.fstat(fd)
                    os.fsync(fd)
                finally:
                    os.close(fd)
                parent_fd = os.open(self.storage_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    os.fsync(parent_fd)
                finally:
                    os.close(parent_fd)
                rec['volume_created'] = True
                rec['storage_identity'] = [s.st_dev, s.st_ino]
                self.save(rec)
            self.owned(rec, 'volume')
            mount = 'type=bind,src=' + str(path) + ',dst=/runtime,bind-propagation=rprivate'
            self.command(['container', 'create', '--pull', 'never', '--name', name,
                          *self.label_args(rec), *self.sandbox(rec), '--user', '10000:10000',
                          '--restart', 'unless-stopped', '--mount', mount, *self.proxy_mount(rec), rec['image']])
            self.adopt_created(rec)
            self.owned(rec, 'container')
            self.command(['container', 'start', rec['container_id']])
            if not self.owned(rec, 'container').get('State', {}).get('Running'):
                fail('verification_failed', 'User container did not start')
            rec['state'] = 'ready'
            self.save(rec)
            return self.status(rec)
        except (ControlError, OSError):
            rec['state'] = 'cleanup_required'
            self.save(rec)
            try:
                self.rollback(rec)
            except (ControlError, OSError):
                self.save(rec)
            raise

    def rollback(self, rec):
        for helper in (False, True):
            field = "helper_id" if helper else "container_id"
            if rec[field] is None:
                self.adopt_created(rec, helper=helper)
            obj = self.owned(rec, "container", helper=helper, allow_missing=True)
            if obj:
                self.command(["container", "rm", "--force", rec[field]])
                if self.owned(rec, "container", helper=helper, allow_missing=True) is not None:
                    fail("verification_failed", "Container removal not confirmed")
            rec[field] = None
            self.save(rec)
        volume = self.owned(rec, "volume", allow_missing=True)
        if volume:
            if rec.get('storage_backend') == 'bind':
                rec['state'] = 'retained'
                self.save(rec)
                return
            self.command(["volume", "rm", rec["volume"]])
            if self.owned(rec, "volume", allow_missing=True) is not None:
                fail("verification_failed", "Volume removal not confirmed")
        (self.root / (rec["user_id"] + ".json")).unlink()
        self.sync_directory()

    def delete(self, rec, purge):
        # Check ALL resources before any mutation. Never adopt an unexpected ID.
        self.owned(rec, "volume", allow_missing=True)
        self.owned(rec, "container", allow_missing=True)
        self.owned(rec, "container", helper=True, allow_missing=True)
        rec["state"] = "deleting"
        self.save(rec)
        for helper in (False, True):
            field = "helper_id" if helper else "container_id"
            obj = self.owned(rec, "container", helper=helper, allow_missing=True)
            if obj:
                self.command(["container", "rm", "--force", rec[field]])
                if self.owned(rec, "container", helper=helper, allow_missing=True) is not None:
                    fail("verification_failed", "Container removal not confirmed")
            rec[field] = None
            self.save(rec)
        volume = self.owned(rec, "volume", allow_missing=True)
        if purge and volume:
            if rec.get('storage_backend') == 'bind':
                self.purge_bind(rec)
            else:
                self.command(["volume", "rm", rec["volume"]])
            if self.owned(rec, "volume", allow_missing=True) is not None:
                fail("verification_failed", "Volume removal not confirmed")
        rec["state"] = "purged" if purge else "retained"
        self.save(rec)
        return {**self.status(rec), "data_retained": bool(not purge and volume)}

    def profile(self, rec, req):
        operation, name = req["operation"], req.get("profile")
        profiles = rec["profiles"]
        if operation == "create":
            if name in profiles:
                fail("profile_exists", "Managed profile already exists")
            if len(profiles) >= 5:
                fail("profile_quota", "Maximum five platform-managed profiles, including default")
            profiles[name] = {"running": False, "enabled": False, "uncertain": True}
            self.save(rec)  # Reserve before forwarding: timeout cannot free quota.
        elif operation != "list":
            if name not in profiles:
                fail("profile_not_managed", "Profile is not platform-managed")
            if operation == "delete" and name == "default":
                fail("default_protected", "Default profile cannot be deleted")
        if operation in ("start", "restart", "enable"):
            occupied = sum(p["running"] or p["enabled"] for n, p in profiles.items() if n != name)
            if occupied >= 2:
                fail("running_quota", "Maximum two running or enabled platform-managed profiles")
            profiles[name]["enabled" if operation == "enable" else "running"] = True
            profiles[name]["uncertain"] = True
            self.save(rec)
        payload = {"action": operation, **{key: req[key] for key in ("profile", "config", "env") if key in req}}
        # No shell, caller-supplied image, path, container, flags or command.
        result = self.runtime_call(rec, payload)
        if operation not in ("list", "status"):
            # Read back the exact target rather than trusting a mutation ack.
            result = self.runtime_call(rec, {"action": "list"} if operation == "delete" else {"action": "status", "profile": name})
            if operation == "delete":
                entries = result.get("profiles")
                if not isinstance(entries, list) or any(not isinstance(p, dict) or p.get("name") == name for p in entries):
                    fail("verification_failed", "Profile deletion not confirmed")
            else:
                if result.get("name") != name:
                    fail("verification_failed", "Profile identity not confirmed")
                if operation in ("start", "restart", "enable") and result.get("state") != "running":
                    fail("verification_failed", "Profile running state not confirmed")
                if operation in ("stop", "disable") and result.get("state") != "stopped":
                    fail("verification_failed", "Profile stopped state not confirmed")
                if operation in ("enable", "disable") and result.get("enabled") is not (operation == "enable"):
                    fail("verification_failed", "Profile enabled state not confirmed")
        if operation == "delete":
            del profiles[name]
            rec.get('bootstrap', {}).pop(name, None)
        elif operation != "list":
            state = profiles[name]
            if operation in ("start", "restart"):
                state["running"] = True
            elif operation == "stop":
                state["running"] = False
            elif operation == "enable":
                state["enabled"] = True
                state["running"] = True
            elif operation == "disable":
                state["enabled"] = False
                state["running"] = False
            # status/configure cannot clear reservations or assert process state.
            if operation not in ("status", "configure"):
                state["uncertain"] = False
        self.save(rec)
        # Only fixed enums/booleans and host-known profile names may cross back.
        # Runtime observations do not release conservative host quota reservations.
        observed = []
        entries = result.get("profiles", [result])
        if isinstance(entries, list):
            seen = set()
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                observed_name = entry.get("name")
                if not isinstance(observed_name, str) or observed_name not in profiles or observed_name in seen:
                    continue
                seen.add(observed_name)
                item = {"name": observed_name}
                if entry.get("state") in ("running", "stopped", "failed", "starting", "stopping", "unknown"):
                    item["state"] = entry["state"]
                if type(entry.get("enabled")) is bool:
                    item["enabled"] = entry["enabled"]
                observed.append(item)
        return {"user_id": rec["user_id"], "operation": operation,
                "profiles": [{"name": n, **s} for n, s in sorted(profiles.items())],
                "runtime_observations": observed, **self.policy()}

    def runtime_call(self, rec, payload):
        raw = self.command(["exec", "-i", "--user", "10000:10000", rec["container_id"], PYTHON, HELPER, "request"], encoded(payload) + b"\n")
        result = decode_json(raw)
        if not isinstance(result, dict) or result.get("ok") is not True:
            fail("runtime_rejected", "Runtime rejected profile operation; reconcile reserved state")
        return result


def receive_line(connection, limit=MAX_REQUEST, timeout=5):
    deadline, data = time.monotonic() + timeout, bytearray()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            fail("request_timeout", "Request timed out")
        connection.settimeout(remaining)
        try:
            chunk = connection.recv(min(8192, limit + 1 - len(data)))
        except socket.timeout:
            fail("request_timeout", "Request timed out")
        if not chunk:
            break
        data.extend(chunk)
        if len(data) > limit:
            fail("request_too_large", "Request exceeds size limit")
        if b"\n" in data:
            line, rest = bytes(data).split(b"\n", 1)
            if rest.strip():
                fail("invalid_request", "One request per connection")
            return line
    return bytes(data)


def peer_allowed(connection):
    _, uid, _ = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
    return uid in (0, 3122)


def handle_connection(controller, connection):
    try:
        if not peer_allowed(connection):
            fail("forbidden", "Peer UID is not authorized")
        request = decode_json(receive_line(connection))
        if isinstance(request, dict) and request.get('op') == 'chat':
            with contextlib.closing(controller.chat(request)) as frames:
                for frame in frames:
                    connection.settimeout(5)
                    connection.sendall(encoded(frame) + b'\n')
            return
        response = controller.handle(request)
    except ControlError as exc:
        response = error_response(exc)
    except OSError:
        return
    try:
        connection.settimeout(5)
        connection.sendall(encoded(response) + b"\n")
    except OSError:
        pass


def serve(controller):
    path = Path(controller.config["socket"])
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    secure_path(path.parent, directory=True)
    # Separate lifetime lock prevents a second service unlinking a live socket.
    lock_fd = os.open(path.parent / ".server.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(lock_fd)
        fail("already_serving", "Another controller is serving")
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    bound = False
    try:
        if path.exists() or path.is_symlink():
            s = path.lstat()
            if not stat.S_ISSOCK(s.st_mode) or s.st_uid != 0:
                fail("unsafe_path", "Refusing to replace non-controller socket path")
            path.unlink()
        previous = os.umask(0o177)
        try:
            listener.bind(str(path))
            bound = True
        finally:
            os.umask(previous)
        os.chown(path, 0, 3122)
        os.chmod(path, 0o660)
        listener.listen(16)
        if hasattr(controller, 'restore_databases'):
            threading.Thread(target=controller.restore_databases, name='postgresql-restore', daemon=True).start()
        slots = threading.BoundedSemaphore(16)
        def worker(connection):
            try:
                with connection:
                    handle_connection(controller, connection)
            finally:
                slots.release()
        while True:
            connection, _ = listener.accept()
            if not slots.acquire(blocking=False):
                connection.close()
                continue
            try:
                threading.Thread(target=worker, args=(connection,), daemon=True).start()
            except Exception:
                connection.close()
                slots.release()
                raise
    finally:
        listener.close()
        if bound:
            path.unlink(missing_ok=True)
        os.close(lock_fd)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=DEFAULT_CONFIG)
    parser.add_argument("mode", choices=("serve", "request"))
    args = parser.parse_args(argv)
    try:
        controller = Controller(load_config(args.config))
        if args.mode == "serve":
            serve(controller)
            return 0
        raw = sys.stdin.buffer.read(MAX_REQUEST + 1)
        if len(raw) > MAX_REQUEST:
            fail("request_too_large", "Request exceeds size limit")
        response = controller.handle(decode_json(raw))
    except ControlError as exc:
        response = error_response(exc)
    except OSError:
        response = error_response(ControlError("host_error", "Host configuration or service unavailable"))
    except KeyboardInterrupt:
        return 0
    print(encoded(response).decode())
    return 0 if response["ok"] else 1


import host_codex
host_codex.install(sys.modules[__name__])

import host_resources
host_resources.install(sys.modules[__name__])

import host_postgresql
host_postgresql.install(sys.modules[__name__])

import host_environment
host_environment.install(sys.modules[__name__])

import host_sites
host_sites.install(sys.modules[__name__])

import extensions_host
extensions_host.install(sys.modules[__name__])

if __name__ == "__main__":
    raise SystemExit(main())
