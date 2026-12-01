"""Offline boot/lifecycle tests. Run directly with the host's stdlib Python."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import UUID


PROJECT = Path(__file__).resolve().parents[1]


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {name: mod}):
        spec.loader.exec_module(mod)
    return mod


pg = load_module('boot_postgresql', PROJECT/'deployment/postgresql/host_postgresql.py')


def controller_module():
    # Use maintained source, not the installed controller, its config or its registry.
    source = Path(os.environ.get('HM_CONTROLLER_SOURCE', PROJECT.parent/'docker/controller/host_controller.py'))
    if not source.is_file():
        raise unittest.SkipTest('Requires the host controller source tree; run on the host')
    plugins = ('host_codex', 'host_resources', 'host_environment', 'host_sites', 'extensions_host')
    with patch.object(sys, 'path', sys.path[:]), patch.dict(sys.modules, {
        **{name: SimpleNamespace(install=lambda _: None) for name in plugins}, 'host_postgresql': pg,
    }):
        return load_module('boot_controller', source)


class RestoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.module = controller_module()
        self.host = object.__new__(self.module.Controller)
        self.host.root = self.root
        self.records, self.states, self.calls = {}, {}, []
        self.locked = False
        self.before_lock = lambda: None

        @contextlib.contextmanager
        def lock():
            self.assertFalse(self.locked)
            self.before_lock()  # lifecycle operation can win before acquisition
            self.locked = True
            try:
                yield
            finally:
                self.locked = False

        def read(uid, *, optional):
            self.assertTrue(self.locked and optional)
            rec = self.records.get(uid)
            if isinstance(rec, Exception):
                raise rec
            return rec

        def owned(rec, kind, **_):
            self.assertTrue(self.locked)
            self.calls.append((kind, rec['user_id']))
            if kind == 'container':
                state = self.states[rec['user_id']]
                if isinstance(state, Exception):
                    raise state
                if state is not None:
                    return {'State': {'Status': state, 'Running': state in ('running', 'paused', 'restarting')}}

        def restore(uid):
            self.assertTrue(self.locked)
            self.calls.append(('restore', uid))
            if uid == self.failed:
                self.module.fail('docker_timeout', 'private detail')

        self.failed = None
        self.host.load, self.host.owned, self.host.locked = read, owned, lock
        self.host.databases = lambda: SimpleNamespace(restore=restore)

    def record(self, n, state):
        uid = str(UUID(int=n))
        (self.root/(uid+'.json')).touch()
        self.records[uid] = {'user_id': uid, 'state': 'ready', 'database_enabled': True}
        self.states[uid] = state
        return uid

    def sweep(self, advance=lambda _: None):
        def sleep(delay):
            self.assertFalse(self.locked)
            advance(delay)
        with patch.object(pg.time, 'sleep', sleep), contextlib.redirect_stderr(io.StringIO()) as log:
            self.host.restore_databases()
        return log.getvalue()

    def test_delayed_running_stopped_paused_and_bounded_inspection(self):
        late = self.record(1, None)
        stopped = self.record(2, 'exited')
        paused = self.record(3, 'paused')
        def advance(delay):
            self.states[late] = 'restarting' if delay == pg.RESTORE_DELAYS[1] else 'running'
        self.sweep(advance)
        self.assertEqual([uid for op, uid in self.calls if op == 'restore'], [late])
        for uid in (stopped, paused):
            self.assertEqual(self.calls.count(('container', uid)), len(pg.RESTORE_DELAYS))

    def test_explicit_stop_and_delete_before_lock_are_respected(self):
        stopped = self.record(1, 'running')
        deleted = self.record(2, 'running')
        def lifecycle():
            self.states[stopped] = 'exited'
            self.records.pop(deleted, None)
        self.before_lock = lifecycle
        self.sweep()
        self.assertNotIn(('container', deleted), self.calls)
        self.assertFalse(any(op == 'restore' for op, _ in self.calls))

    def test_bad_tenants_do_not_block_peers_or_replay_uncertain_start(self):
        (self.root/'!private-filename.json').touch()
        self.record(1, self.module.ControlError('ownership_mismatch', 'private detail'))
        self.failed = self.record(2, 'running')
        delayed = self.record(3, self.module.ControlError('docker_failed', 'daemon not ready'))
        good = self.record(4, 'running')
        self.records[self.record(5, 'running')] = ValueError('private corrupt metadata')
        text = self.sweep(lambda _: self.states.update({delayed: 'running'}))
        self.assertNotIn('private', text)
        self.assertIn('ownership_mismatch', text)
        self.assertEqual([uid for op, uid in self.calls if op == 'restore'], [self.failed, good, delayed])

    def test_only_existing_initialized_database_started_and_only_once(self):
        db = pg.Databases(Mock(), self.module)
        uid = str(UUID(int=5))
        value = {'container': 'a'*64, 'initialized': True, 'storageReady': True}
        db.enabled = lambda: True
        db.load = lambda _: value
        state = {'Running': False}
        db.owned = lambda _: {'State': state}
        db.mount_data, db.client_dirs = Mock(), Mock()
        db.c.command.side_effect = lambda _: state.update(Running=True)
        db.restore(uid)
        db.restore(uid)
        db.mount_data.assert_called_once_with(value)
        db.client_dirs.assert_called_once_with(db.folder(uid), create=False)
        db.c.command.assert_called_once_with(['container', 'start', value['container']])
        db.c.docker.run.assert_not_called()  # no synchronous pg_isready
        value['initialized'] = False
        with self.assertRaises(self.module.ControlError):
            db.restore(uid)
        self.assertEqual(db.c.command.call_count, 1)

    def test_corrupt_disk_marker_does_not_block_restore(self):
        uid = str(UUID(int=9))
        (self.root/'data.ext4').touch()
        (self.root/'data').mkdir()
        os.mkfifo(self.root/'data/.tenant-id')
        db = pg.Databases(Mock(), self.module)
        db.folder = lambda _: self.root
        db.shell = lambda _: b'test-filesystem'
        with (patch.object(pg, 'SIZE_MIB', 0), patch.object(pg.os.path, 'ismount', return_value=True),
              patch.object(self.module, 'secure_path'), patch.object(self.module, 'verify_ext4_mount'),
              self.assertRaises(self.module.ControlError)):
            db.mount_data({'owner': uid, 'initialized': True, 'filesystem': 'test-filesystem'})

    def test_socket_serves_while_restore_is_pending(self):
        path = str(self.root/'test.sock')
        entered, release = threading.Event(), threading.Event()
        def restore():
            entered.set()
            release.wait(3)
        host = SimpleNamespace(config={'socket': path}, restore_databases=restore,
                               handle=lambda req: {'ok': True})
        # Run one real request on a temporary Unix socket; no service, Docker or root required.
        class StopServe(Exception):
            pass
        accept = socket.socket.accept
        def accept_once(listener):
            if getattr(accept_once, 'accepted', False):
                raise StopServe
            connection = accept(listener)
            accept_once.accepted = True
            return connection
        def run():
            with contextlib.suppress(StopServe):
                self.module.serve(host)
        with (patch.object(self.module, 'secure_path'), patch.object(self.module.os, 'chown'),
              patch.object(self.module, 'peer_allowed', return_value=True),
              patch.object(socket.socket, 'accept', accept_once)):
            thread = threading.Thread(target=run, daemon=True)
            thread.start()
            try:
                self.assertTrue(entered.wait(2))
                with socket.socket(socket.AF_UNIX) as client:
                    client.settimeout(1)
                    client.connect(path)
                    client.sendall(b'{}\n')
                    self.assertTrue(json.loads(client.recv(1024))['ok'])
            finally:
                release.set()
                thread.join(2)
            self.assertFalse(thread.is_alive())


if __name__ == '__main__':
    unittest.main()
