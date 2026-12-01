"""Local validator regression tests. These do NOT execute or attest Docker isolation."""
import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('container_validation', ROOT / 'scripts/verify-runtime-containers.py')
checks = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checks)
IMAGE = 'sha256:' + 'a' * 64


def locked(entries):
    lock = {'schema': 1, 'scope': 'installed-source-and-dependency-lockfiles',
            'upstream': {'commit': 'b' * 40}, 'exclusions': checks.EXCLUSIONS, 'entries': entries}
    lock['treeSha256'] = hashlib.sha256(json.dumps(lock, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
    return lock


def entry(path='module.py', content=b'pass\n'):
    return {'path': path, 'bytes': len(content), 'sha256': hashlib.sha256(content).hexdigest(), 'executable': False}


def inspected():
    return {'Image': IMAGE, 'State': {'Running': True},
            'Config': {'User': '10000:10000'}, 'Mounts': [],
            'NetworkSettings': {'Networks': {'none': {}}},
            'HostConfig': {'ReadonlyRootfs': True, 'NetworkMode': 'none',
                           'CapDrop': ['ALL'], 'SecurityOpt': ['no-new-privileges:true'],
                           'Tmpfs': {'/runtime': 'rw,nosuid,nodev,noexec', '/tmp': 'rw,nosuid,nodev,noexec'},
                           'RestartPolicy': {'Name': 'no'}, 'PidsLimit': 128,
                           'Memory': 1024 ** 3, 'NanoCpus': 10 ** 9}}


class ContainerContractTests(unittest.TestCase):
    def test_reject_mutable_and_malformed_image_ids(self):
        for value in ['hermes:latest', 'hermes:v1', 'sha256:abc', IMAGE + ':latest', None]:
            with self.subTest(value=value), self.assertRaises(checks.CheckFailed):
                checks.validate_image_id(value)
        result = subprocess.run([sys.executable, str(ROOT / 'scripts/verify-runtime-containers.py'),
                                 '--image', 'hermes:latest'], capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn('immutable', result.stderr)

    def test_contract_rejects_unsafe_host_options(self):
        # Fixture acceptance checks parsing only, never a real container.
        checks.validate_runtime(inspected(), IMAGE)
        unsafe = {
            'ReadonlyRootfs': False, 'NetworkMode': 'host', 'Privileged': True,
            'GroupAdd': ['1000'], 'PidMode': 'host', 'IpcMode': 'host',
            'UTSMode': 'host', 'UsernsMode': 'host', 'CapAdd': ['SYS_ADMIN'],
            'CapDrop': [], 'SecurityOpt': ['no-new-privileges:true', 'seccomp=unconfined'],
            'PortBindings': {'80/tcp': []}, 'Binds': ['/home:/home'],
            'VolumesFrom': ['unrelated'], 'Devices': [{'PathOnHost': '/dev/sda'}],
            'DeviceRequests': [{'Count': -1}], 'DeviceCgroupRules': ['a *:* rwm'],
            'ExtraHosts': ['host.docker.internal:host-gateway'], 'Links': ['other'],
            'Tmpfs': {}, 'RestartPolicy': {'Name': 'always'}, 'PidsLimit': -1,
            'Memory': 0, 'NanoCpus': 0,
        }
        for key, value in unsafe.items():
            with self.subTest(key=key):
                info = inspected()
                info['HostConfig'][key] = value
                with self.assertRaises(checks.CheckFailed):
                    checks.validate_runtime(info, IMAGE)

    def test_rejects_implicit_volumes_external_network_and_unexpected_mounts(self):
        for location, key, value in [
            ('Config', 'Volumes', {'/data': {}}),
            ('Config', 'User', '0'),
            ('NetworkSettings', 'Networks', {'none': {}, 'bridge': {}}),
            ('State', 'Running', False),
        ]:
            with self.subTest(key=key):
                info = inspected()
                info[location][key] = value
                with self.assertRaises(checks.CheckFailed):
                    checks.validate_runtime(info, IMAGE)
        for mount in [{'Type': 'bind', 'Destination': '/tmp'},
                      {'Type': 'volume', 'Destination': '/runtime'},
                      {'Type': 'tmpfs', 'Destination': '/home'}]:
            info = inspected()
            info['Mounts'] = [mount]
            with self.assertRaises(checks.CheckFailed):
                checks.validate_runtime(info, IMAGE)

    def test_cleanup_cannot_remove_another_run_and_uses_verified_id(self):
        name, token, identifier = 'hm-p0-test-a', 'current-run', 'd' * 64
        record = {'Id': identifier, 'Name': '/' + name,
                  'Config': {'Labels': {checks.LABEL: token}}}
        for altered in [dict(record, Name='/someone-else'), dict(record, Id='invalid'),
                        dict(record, Config={'Labels': {checks.LABEL: 'another-run'}})]:
            with patch.object(checks, 'docker', return_value=json.dumps([altered])) as fake:
                with self.assertRaises(checks.CheckFailed):
                    checks.remove_owned_container(name, token)
                self.assertEqual(fake.call_count, 1)
                self.assertEqual(fake.call_args.args[0], 'inspect')
        with patch.object(checks, 'docker', side_effect=[json.dumps([record]), '']) as fake:
            checks.remove_owned_container(name, token)
            self.assertEqual(fake.call_args.args, ('rm', '-f', '-v', identifier))
        # Only command selection is mocked; this is not cleanup execution proof.


class SourceInventoryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='hm-container-source-test-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        (self.root / 'module.py').write_bytes(b'pass\n')
        (self.root / 'module.py').chmod(0o644)
        self.lock = locked([entry()])

    def test_exact_inventory_and_real_checked_in_lock(self):
        checks.validate_lock(self.lock)
        self.assertTrue(checks.verify_source_tree(self.root, self.lock)['exactInventory'])
        checks.validate_lock(json.loads((ROOT / 'docs/hermes-build-lock.json').read_text()))

    def test_reject_extra_missing_modified_and_executable_files(self):
        extra = self.root / 'extra.py'
        extra.write_text('untracked')
        with self.assertRaisesRegex(RuntimeError, 'inventory'):
            checks.verify_source_tree(self.root, self.lock)
        extra.unlink()
        (self.root / 'module.py').write_text('else\n')
        with self.assertRaisesRegex(RuntimeError, 'bytes'):
            checks.verify_source_tree(self.root, self.lock)
        (self.root / 'module.py').write_bytes(b'pass\n')
        (self.root / 'module.py').chmod(0o755)
        with self.assertRaisesRegex(RuntimeError, 'executable'):
            checks.verify_source_tree(self.root, self.lock)
        (self.root / 'module.py').unlink()
        with self.assertRaisesRegex(RuntimeError, 'inventory'):
            checks.verify_source_tree(self.root, self.lock)

    def test_reject_symlinks_even_at_excluded_directories(self):
        for name in ['extra', '.venv', '__pycache__']:
            link = self.root / name
            link.symlink_to('/tmp', target_is_directory=True)
            with self.subTest(name=name), self.assertRaisesRegex(RuntimeError, 'Symlink'):
                checks.verify_source_tree(self.root, self.lock)
            link.unlink()
        (self.root / 'module.py').unlink()
        (self.root / 'module.py').symlink_to('/etc/passwd')
        with self.assertRaisesRegex(RuntimeError, 'Symlink'):
            checks.verify_source_tree(self.root, self.lock)

    def test_reject_special_files_without_opening_them(self):
        os.mkfifo(self.root / 'pipe')
        with self.assertRaisesRegex(RuntimeError, 'Special'):
            checks.verify_source_tree(self.root, self.lock)

    def test_reject_unsafe_duplicate_or_modified_locks(self):
        for path in ['../escape', '/etc/passwd', 'a//b', '.venv/payload', 'a\\b']:
            with self.subTest(path=path), self.assertRaises(checks.CheckFailed):
                checks.validate_lock(locked([entry(path)]))
        with self.assertRaises(checks.CheckFailed):
            checks.validate_lock(locked([entry(), entry()]))
        self.lock['entries'][0]['sha256'] = 'c' * 64
        with self.assertRaises(checks.CheckFailed):
            checks.validate_lock(self.lock)


if __name__ == '__main__':
    unittest.main()
