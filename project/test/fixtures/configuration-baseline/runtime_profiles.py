#!/usr/bin/env python3
"""One-user, Linux-container Hermes Gateway supervisor (Python stdlib only).

Install: /usr/local/lib/happynewmah/runtime_profiles.py
Run: /opt/hermes/.venv/bin/python <script> serve | request | ping
Request: one UTF-8 JSON object on stdin, followed by EOF; one JSON response.
Unix protocol: one JSON object followed by SHUT_WR/EOF, then one JSON reply.

Defaults: /runtime/home, /runtime/home/.hermes, /runtime/workspaces/NAME,
/tmp/hm-profiles.sock. HM_MAX_PROFILES=5 includes default; HM_MAX_RUNNING=2.
Creation/deletion are native CLI operations, never a copied Hermes implementation.
Configure REPLACES config.yaml and .env, only while stopped; JSON is valid YAML.
Interrupted configuration leaves autostart disabled until configured again.
Env values must be single-line strings without ${ interpolation. Explicit HOME,
HERMES_HOME, PATH and terminal cwd cannot be overridden through configuration.
Enable starts and persists autostart; stop is temporary; disable stops and clears
it. Default exists but cannot start until configured. Delete retains workspace
files deliberately. No automatic crash-restart loop; use restart/enable to retry.

"running" means the foreground CLI survived a 1-second startup observation, NOT
model/channel/API readiness. Native calls time out after 30 seconds. SIGTERM/
SIGINT shutdown kills owned process groups, including lingering descendants.
Use a container init to reap orphan descendants and a >=45s stop grace period.
SIGKILL/power loss cannot run cleanup: restart the WHOLE container, not this
process in-place with potentially orphaned Gateways. Never adopt stored PIDs.

This is not a security boundary between same-UID profiles or a replacement for
host quota enforcement. Container UID/GID, RO rootfs, mounts and network policy
are deployment responsibilities. Parent credentials are not inherited by child
processes. No shell/command endpoint, secret echo, or model/channel probes.
"""
from contextlib import suppress
import copy
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time


sys.path.insert(0, str(Path(__file__).resolve().parent))  # fixed read-only image directory

SOCKET_PATH = Path("/tmp/hm-profiles.sock")
RUNTIME_ROOT = Path("/runtime")
HERMES_CLI = "/opt/hermes/.venv/bin/hermes"
CHILD_PATH = "/opt/hermes/.venv/bin:/usr/local/bin:/usr/bin:/bin"
MAX_MESSAGE = 65536
MAX_STATE = 1048576
IO_TIMEOUT = 5.0
CLIENT_TIMEOUT = 60.0
NATIVE_TIMEOUT = 30.0
NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")
ENV_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
PINNED_ENV = frozenset({
    "HOME", "HERMES_HOME", "HERMES_REAL_HOME", "HERMES_PROFILE", "PATH",
    "USER", "LOGNAME", "PWD", "TMPDIR", "PYTHONPATH", "PYTHONHOME",
    "LD_PRELOAD", "LD_LIBRARY_PATH", "TERMINAL_CWD", "TERMINAL_ENV",
    "HERMES_GATEWAY_LOCK_DIR", "HERMES_SHARED_AUTH_DIR",
    "XDG_STATE_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_RUNTIME_DIR",
})
ACTIONS = frozenset({"list", "status", "create", "delete", "configure", "start", "stop", "restart", "enable", "disable", "provision", "bootstrap_status"})


class ProfileError(Exception):
    """Safe, fixed-text error suitable for returning to an untrusted client."""


def valid_name(name):
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise ProfileError("invalid profile name")
    return name


def safe_path(path):
    """Reject symlinks in every existing component; never silently resolve them.

    Not a same-UID TOCTOU security barrier: user agents own this entire runtime.
    """
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts:
        raise ProfileError("unsafe path")
    for part in (*reversed(path.parents), path):
        try:
            mode = part.lstat().st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(mode):
            raise ProfileError("symlink paths are not supported")
    return path


def ensure_directory(path):
    path = safe_path(path)
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not path.is_dir():
        raise ProfileError("expected directory")
    return path


def read_regular(path, limit=MAX_MESSAGE):
    path = safe_path(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ProfileError("expected regular file")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ProfileError("file exceeds size limit")
    return data


def atomic_write(path, data):
    """Private atomic replacement + file and directory fsync."""
    path = safe_path(path)
    if path.exists() and not stat.S_ISREG(path.stat().st_mode):
        raise ProfileError("expected regular file")
    fd, temporary = tempfile.mkstemp(prefix=".hm-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        safe_path(path)
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temporary)


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ProfileError("duplicate JSON key")
        result[key] = value
    return result


def _invalid_constant(value):
    raise ProfileError("non-finite JSON number")


def decode_request(data, limit=MAX_MESSAGE):
    if len(data) > limit:
        raise ProfileError("message exceeds size limit")
    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_pairs, parse_constant=_invalid_constant)
        if not isinstance(value, dict):
            raise ProfileError("expected JSON object")
        pending = [(value, 0)]
        while pending:
            item, depth = pending.pop()
            if depth > 32:
                raise ProfileError("JSON nesting exceeds limit")
            if isinstance(item, (list, dict)):
                pending.extend((child, depth + 1) for child in (item.values() if isinstance(item, dict) else item))
        return value
    except (UnicodeError, ValueError, RecursionError):
        raise ProfileError("invalid JSON") from None


def _json_bytes(value):
    return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("utf-8")


def quota(key, default):
    try:
        result = int(os.environ.get(key, str(default)))
    except ValueError:
        raise ProfileError("invalid quota setting") from None
    if not 1 <= result <= 1000:
        raise ProfileError("quota must be between 1 and 1000")
    return result


class Supervisor:
    def __init__(self, root=RUNTIME_ROOT, *, startup_seconds=1.0):
        self.root = ensure_directory(Path(root).absolute())
        self.home = ensure_directory(self.root / "home")
        self.hermes_home = ensure_directory(self.home / ".hermes")
        self.profiles_root = ensure_directory(self.hermes_home / "profiles")
        self.workspaces = ensure_directory(self.root / "workspaces")
        ensure_directory(self.workspaces / "default")
        self.state_path = safe_path(self.root / "profiles-state.json")
        self.maximum_profiles = quota("HM_MAX_PROFILES", 5)
        self.maximum_running = quota("HM_MAX_RUNNING", 2)
        self.startup_seconds = startup_seconds
        self.lock = threading.RLock()
        self.processes = {}
        self.failed = set()
        self.records = {}
        self._load()

    def profile_home(self, name):
        valid_name(name)
        return safe_path(self.hermes_home if name == "default" else self.profiles_root / name)

    def _names(self):
        safe_path(self.profiles_root)
        names = ["default"]
        for path in self.profiles_root.iterdir():
            safe_path(path)
            # Count all valid directories conservatively, including partial creates.
            if path.is_dir() and NAME.fullmatch(path.name) and path.name != "default":
                names.append(path.name)
        return sorted(names)

    def _record(self, name):
        return self.records.setdefault(name, {"enabled": False, "configured": False})

    def _load(self):
        try:
            data = decode_request(read_regular(self.state_path, MAX_STATE), MAX_STATE)
        except FileNotFoundError:
            return
        if set(data) != {"version", "profiles"} or type(data["version"]) is not int or data["version"] != 1 or not isinstance(data["profiles"], dict):
            raise ProfileError("invalid persisted state")
        for name, record in data["profiles"].items():
            valid_name(name)
            if not isinstance(record, dict) or set(record) != {"enabled", "configured"} or any(type(value) is not bool for value in record.values()):
                raise ProfileError("invalid persisted state")
            if record["enabled"] and not record["configured"]:
                raise ProfileError("enabled profile is not configured")
        self.records = data["profiles"]

    def _save(self):
        records = {name: self._record(name) for name in self._names()}
        data = _json_bytes({"version": 1, "profiles": records})
        if len(data) > MAX_STATE:
            raise ProfileError("persistent state exceeds size limit")
        atomic_write(self.state_path, data)

    def _paths(self, name):
        home = self.profile_home(name)
        if not home.is_dir():
            raise ProfileError("profile does not exist")
        workspace = ensure_directory(self.workspaces / valid_name(name))
        for filename in ("config.yaml", ".env", "gateway.pid", "gateway_state.json"):
            path = safe_path(home / filename)
            if path.exists() and not stat.S_ISREG(path.stat().st_mode):
                raise ProfileError("expected regular profile file")
        return home, workspace

    def _environment(self, name):
        home, workspace = self._paths(name)
        # Deliberately not os.environ.copy(): don't inherit controller credentials.
        return {"HOME": str(self.home), "HERMES_HOME": str(home),
                "HERMES_REAL_HOME": str(self.home), "PATH": CHILD_PATH,
                "USER": "hermes", "LOGNAME": "hermes", "LANG": "C.UTF-8",
                "TMPDIR": "/tmp", "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1",
                "TERMINAL_CWD": str(workspace), "TERMINAL_ENV": "local"}

    def _spawn(self, argv, name):
        _, workspace = self._paths(name)
        return subprocess.Popen(argv, env=self._environment(name), cwd=str(workspace),
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True,
                                close_fds=True)

    @staticmethod
    def _terminate(process):
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        # Even if the leader exited, descendants may still occupy its group.
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            raise ProfileError("process did not terminate") from None

    def _native(self, args):
        process = self._spawn([HERMES_CLI, "--profile", "default", *args], "default")
        try:
            code = process.wait(timeout=NATIVE_TIMEOUT)
        except subprocess.TimeoutExpired:
            self._terminate(process)
            raise ProfileError("native profile operation timed out") from None
        if code != 0:
            raise ProfileError("native profile operation failed")

    def reap(self):
        with self.lock:
            for name, process in list(self.processes.items()):
                if process.poll() is not None:
                    self._terminate(process)
                    del self.processes[name]
                    self.failed.add(name)

    def _status(self, name):
        process = self.processes.get(name)
        return {"name": name, "state": "running" if process else ("failed" if name in self.failed else "stopped"),
                "pid": process.pid if process else None, "enabled": self._record(name)["enabled"]}

    def _stop(self, name):
        process = self.processes.get(name)
        if process is not None:
            self._terminate(process)
            del self.processes[name]
        self.failed.discard(name)

    def _start(self, name):
        if name in self.processes:
            return
        if not self._record(name)["configured"]:
            raise ProfileError("configure profile before starting")
        if len(self.processes) >= self.maximum_running:
            raise ProfileError("running profile quota exceeded")
        home, _ = self._paths(name)
        for filename in ("config.yaml", ".env"):
            if not (home / filename).is_file():
                raise ProfileError("configured profile files are missing")
        try:
            process = self._spawn([HERMES_CLI, "-p", name, "gateway", "run"], name)
        except (OSError, subprocess.SubprocessError):
            self.failed.add(name)
            raise ProfileError("gateway process could not be started") from None
        self.processes[name] = process
        deadline = time.monotonic() + self.startup_seconds
        while True:
            if process.poll() is not None:
                self._terminate(process)
                del self.processes[name]
                self.failed.add(name)
                raise ProfileError("gateway exited during startup")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.05, remaining))
        self.failed.discard(name)

    def _configure(self, name, config, env):
        if name in self.processes:
            raise ProfileError("stop profile before configuring")
        if not isinstance(config, dict) or not isinstance(env, dict):
            raise ProfileError("config and env must be objects")
        home, workspace = self._paths(name)
        config = copy.deepcopy(config)
        terminal = config.setdefault("terminal", {})
        if not isinstance(terminal, dict):
            raise ProfileError("terminal config must be an object")
        if terminal.get("cwd", str(workspace)) != str(workspace):
            raise ProfileError("terminal cwd must be the profile workspace")
        terminal["cwd"] = str(workspace)
        lines = []
        for key, value in sorted(env.items()):
            if not isinstance(key, str) or not ENV_KEY.fullmatch(key) or key in PINNED_ENV or key.startswith("HM_"):
                raise ProfileError("invalid or reserved environment key")
            if not isinstance(value, str) or any(char in value for char in ("\x00", "\r", "\n", "${")):
                raise ProfileError("environment values must be literal single-line strings")
            # python-dotenv single-quote escaping; forbid interpolation explicitly.
            value = value.replace("\\", "\\\\").replace("'", "\\'")
            lines.append(key + "='" + value + "'\n")
        replacements = [(home / "config.yaml", _json_bytes(config) + b"\n"),
                        (home / ".env", "".join(lines).encode("utf-8"))]
        previous = []
        for path, _ in replacements:
            try:
                previous.append((path, read_regular(path, MAX_STATE)))
            except FileNotFoundError:
                previous.append((path, None))
        old_record = self._record(name).copy()
        # Fail closed on a crash between the two file replacements. Ordinary
        # exceptions roll back both files and metadata; SIGKILL leaves disabled.
        self.records[name] = {"enabled": False, "configured": False}
        try:
            self._save()
        except Exception:
            self.records[name] = old_record
            raise
        try:
            for path, data in replacements:
                atomic_write(path, data)
            self.records[name] = {"enabled": old_record["enabled"], "configured": True}
            self._save()
        except Exception:
            self.records[name] = {"enabled": False, "configured": False}
            for path, data in previous:
                if data is None:
                    safe_path(path).unlink(missing_ok=True)
                else:
                    atomic_write(path, data)
            self.records[name] = old_record
            try:
                self._save()
            except Exception:
                self.records[name] = {"enabled": False, "configured": False}
            raise

    def _bootstrap_status(self, name):
        from runtime_online import local_endpoint
        home, _ = self._paths(name)
        _, port, _ = local_endpoint(home)
        return {'ok': True, **self._status(name),
                'configured': self._record(name)['configured'], 'port': port}

    def _provision(self, payload, names):
        from runtime_online import WEB_PROFILE, TOKEN, local_endpoint
        name, model, token, port = (payload[key] for key in ('profile', 'model', 'token', 'port'))
        if (not isinstance(name, str) or not WEB_PROFILE.fullmatch(name)
                or not isinstance(model, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}', model)
                or not isinstance(token, str) or not TOKEN.fullmatch(token)
                or type(port) is not int or not 19000 <= port <= 19004):
            raise ProfileError('invalid bootstrap parameters')
        if name not in names:
            if len(names) >= self.maximum_profiles:
                raise ProfileError('maximum four named profiles plus default')
            self._native(['profile', 'create', name, '--no-alias', '--no-skills'])
            if not self.profile_home(name).is_dir():
                raise ProfileError('native create did not create profile')
            self._paths(name)
            self.records[name] = {'enabled': False, 'configured': False}
            self._save()
        home, _ = self._paths(name)
        if self._record(name)['configured']:
            config, actual_port, _ = local_endpoint(home)
            expected = {'default': model, 'provider': 'custom',
                        'base_url': 'http://127.0.0.1:18888/v1', 'api_key': token}
            if actual_port != port or not isinstance(config.get('model'), dict) or any(config['model'].get(k) != v for k, v in expected.items()):
                raise ProfileError('existing configured profile differs; explicit operator recovery required')
            # An acknowledgement lost after configuration must not rotate keys,
            # erase tenant configuration, stop a running profile, or reset state.
            return self._bootstrap_status(name)
        if name in self.processes:
            raise ProfileError('stop profile before provisioning')
        config = {'model': {'default': model, 'provider': 'custom',
                            'base_url': 'http://127.0.0.1:18888/v1', 'api_key': token, 'max_tokens': 8192}}
        env = {'API_SERVER_ENABLED': 'true', 'API_SERVER_HOST': '127.0.0.1',
               'API_SERVER_PORT': str(port), 'API_SERVER_KEY': secrets.token_urlsafe(48),
               'API_SERVER_MODEL_NAME': 'hermes-agent'}
        self._configure(name, config, env)
        return self._bootstrap_status(name)

    def handle(self, payload):
        try:
            # Apply protocol validation even to direct in-process callers.
            payload = decode_request(_json_bytes(payload))
            with self.lock:
                action = payload.get("action")
                if not isinstance(action, str) or action not in ACTIONS:
                    raise ProfileError("unknown action")
                allowed = {"action"} if action == "list" else {"action", "profile"}
                if action == "configure":
                    allowed |= {"config", "env"}
                if action == 'provision':
                    allowed |= {'model', 'token', 'port'}
                if set(payload) != allowed:
                    raise ProfileError("missing or unexpected request fields")
                self.reap()
                names = self._names()
                if action == "list":
                    return {"ok": True, "profiles": [self._status(name) for name in names]}
                name = valid_name(payload["profile"])
                if action == 'provision':
                    return self._provision(payload, names)
                if action == 'bootstrap_status':
                    if name not in names:
                        raise ProfileError('profile does not exist')
                    return self._bootstrap_status(name)
                if action == "create":
                    if name in names:
                        raise ProfileError("profile already exists")
                    self.profile_home(name)
                    safe_path(self.workspaces / name)
                    if len(names) >= self.maximum_profiles:
                        raise ProfileError("profile quota exceeded")
                    self._native(["profile", "create", name, "--no-alias", "--no-skills"])
                    if not self.profile_home(name).is_dir():
                        raise ProfileError("native create did not create profile")
                    self._paths(name)
                    self.records[name] = {"enabled": False, "configured": False}
                    self._save()
                else:
                    if name not in names:
                        raise ProfileError("profile does not exist")
                    self._paths(name)
                    if action == "delete":
                        if name == "default":
                            raise ProfileError("cannot delete default profile")
                        self._stop(name)
                        self._native(["profile", "delete", name, "--yes"])
                        if self.profile_home(name).exists():
                            raise ProfileError("native delete did not remove profile")
                        self.records.pop(name, None)
                        self._save()
                        return {"ok": True, "name": name, "deleted": True, "workspace_retained": True}
                    if action == "configure":
                        self._configure(name, payload["config"], payload["env"])
                    elif action in {"stop", "disable"}:
                        if action == "disable":
                            previous = self._record(name)["enabled"]
                            self._record(name)["enabled"] = False
                            try:
                                self._save()
                            except Exception:
                                self._record(name)["enabled"] = previous
                                raise
                        self._stop(name)
                    elif action in {"start", "restart", "enable"}:
                        if action == "restart":
                            self._stop(name)
                        was_running = name in self.processes
                        self._start(name)
                        if action == "enable":
                            previous = self._record(name)["enabled"]
                            self._record(name)["enabled"] = True
                            try:
                                self._save()
                            except Exception:
                                self._record(name)["enabled"] = previous
                                if not was_running:
                                    self._stop(name)
                                raise
                return {"ok": True, **self._status(name)}
        except ProfileError as exc:
            return {"ok": False, "error": str(exc)}
        except Exception:
            # Never return CLI output, config content, env values or exception text.
            return {"ok": False, "error": "operation failed"}

    def autostart(self):
        with self.lock:
            for name in self._names():
                if self._record(name)["enabled"]:
                    try:
                        self._start(name)
                    except Exception:
                        self.failed.add(name)

    def shutdown(self):
        errors = []
        with self.lock:
            for name in list(self.processes):
                try:
                    self._stop(name)
                except Exception:
                    errors.append(name)
        if errors:
            raise ProfileError("one or more process groups failed to stop")


def _receive(connection, timeout, limit=MAX_MESSAGE):
    chunks = bytearray()
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ProfileError("message timed out")
        connection.settimeout(remaining)
        block = connection.recv(min(4096, limit + 1 - len(chunks)))
        if not block:
            return bytes(chunks)
        chunks.extend(block)
        if len(chunks) > limit:
            raise ProfileError("message exceeds size limit")


def exchange(payload, socket_path=SOCKET_PATH):
    data = _json_bytes(payload)
    decode_request(data)
    path = safe_path(socket_path)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(CLIENT_TIMEOUT)
        connection.connect(str(path))
        connection.sendall(data)
        connection.shutdown(socket.SHUT_WR)
        response = decode_request(_receive(connection, CLIENT_TIMEOUT, MAX_STATE), MAX_STATE)
    if type(response.get("ok")) is not bool:
        raise ProfileError("invalid daemon response")
    return response


def serve(manager, socket_path=SOCKET_PATH, stop_event=None):
    stop_event = stop_event if stop_event is not None else threading.Event()
    path = safe_path(socket_path)
    lock_path = safe_path(manager.root / ".profiles-daemon.lock")
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    server = None
    inode = None
    acquired = False
    try:
        if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
            raise ProfileError("invalid daemon lock")
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ProfileError("daemon already running") from None
        acquired = True
        if path.exists():
            existing = path.lstat()
            if not stat.S_ISSOCK(existing.st_mode) or existing.st_uid != os.geteuid():
                raise ProfileError("unsafe existing socket path")
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.settimeout(0.2)
                try:
                    probe.connect(str(path))
                except (ConnectionRefusedError, FileNotFoundError):
                    path.unlink(missing_ok=True)
                else:
                    raise ProfileError("socket is already in use")
        # Bind only AFTER autostart: ping succeeds only once bootstrap finished.
        manager.autostart()
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(path))
        inode = path.lstat().st_ino
        os.chmod(path, 0o600)
        server.listen(16)
        server.settimeout(0.2)
        while not stop_event.is_set():
            manager.reap()
            try:
                connection, _ = server.accept()
            except socket.timeout:
                continue
            with connection:
                try:
                    _, uid, _ = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                    if uid != os.geteuid():
                        raise ProfileError("peer uid mismatch")
                    response = manager.handle(decode_request(_receive(connection, IO_TIMEOUT)))
                except ProfileError as exc:
                    response = {"ok": False, "error": str(exc)}
                except Exception:
                    response = {"ok": False, "error": "invalid or incomplete request"}
                with suppress(OSError):
                    connection.settimeout(IO_TIMEOUT)
                    connection.sendall(_json_bytes(response) + b"\n")
    finally:
        if server is not None:
            server.close()
        if inode is not None:
            with suppress(FileNotFoundError):
                if safe_path(path).lstat().st_ino == inode:
                    path.unlink()
        try:
            if acquired:
                manager.shutdown()
        finally:
            os.close(lock_fd)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv not in (["serve"], ["request"], ["ping"]):
        print('{"ok":false,"error":"usage: runtime_profiles.py serve|request|ping"}')
        return 2
    mode = argv[0]
    try:
        if mode == "serve":
            os.umask(0o077)
            if Path('/run/hm-model/model.sock').exists():
                from runtime_model_bridge import serve_in_thread
                serve_in_thread(socket_path='/run/hm-model/model.sock', port=18888)
            stop = threading.Event()
            for signum in (signal.SIGTERM, signal.SIGINT):
                signal.signal(signum, lambda *_: stop.set())
            serve(Supervisor(), stop_event=stop)
            return 0
        if mode == "ping":
            return 0 if exchange({"action": "list"})["ok"] else 1
        payload = decode_request(sys.stdin.buffer.read(MAX_MESSAGE + 1))
        response = exchange(payload)
    except ProfileError as exc:
        response = {"ok": False, "error": str(exc)}
    except Exception:
        response = {"ok": False, "error": "daemon unavailable or operation failed"}
    if mode == "ping":
        return 1
    print(json.dumps(response, separators=(",", ":")))
    return 0 if response["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
