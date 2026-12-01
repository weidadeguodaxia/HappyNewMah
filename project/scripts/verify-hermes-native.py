#!/usr/bin/env python3
"""Offline P0 checks against installed Hermes, using only disposable /tmp state.

Run with the installed interpreter as hermes, with supplemental groups cleared:
  sudo setpriv --reuid=10000 --regid=10000 --clear-groups \
    /opt/hermes/.venv/bin/python -I -B - < scripts/verify-hermes-native.py

No production profile, model, Gateway, or external memory provider is used.
The Python audit hook is an accidental-side-effect guard for this trusted test;
it is NOT the multi-user execution sandbox being evaluated by P0.
"""

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import uuid


class SideEffectGuard:
    def __init__(self, root):
        self.root = root.resolve()
        self.blocked = {}

    def reject(self, category):
        self.blocked[category] = self.blocked.get(category, 0) + 1
        raise PermissionError(f"P0 test denied {category}")

    def path(self, value, directory_fd=None):
        if isinstance(value, int):
            # fd-relative deletion in shutil.rmtree uses descriptors opened below root.
            return Path(os.readlink(f"/proc/self/fd/{value}")).resolve()
        value = Path(os.fsdecode(value))
        if not value.is_absolute() and directory_fd not in (None, -1):
            value = self.path(directory_fd) / value
        return value.resolve()

    def check_write(self, value, directory_fd=None):
        if not self.path(value, directory_fd).is_relative_to(self.root):
            self.reject("write_outside_test_root")

    def __call__(self, event, args):
        if event == "open":
            path, mode, flags = args
            resolved = self.path(path)
            if resolved == Path('/home') or resolved.is_relative_to('/home'):
                self.reject("real_home_read")
            if resolved.is_relative_to('/proc') and resolved.name in {'environ', 'mem'}:
                self.reject("process_private_read")
            writes = flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
            if writes:
                self.check_write(path)
        elif event in {'os.remove', 'os.rmdir'}:
            self.check_write(args[0], args[1])
        elif event in {'os.mkdir', 'os.chmod', 'os.chown'}:
            self.check_write(args[0], args[-1])
        elif event in {'os.rename', 'os.link'}:
            self.check_write(args[0], args[2])
            self.check_write(args[1], args[3])
        elif event == 'os.symlink':
            self.check_write(args[1], args[2])
            self.check_write(args[0])
        elif event in {'os.truncate', 'shutil.rmtree'}:
            self.check_write(args[0])
        elif event in {'subprocess.Popen', 'os.system', 'os.fork', 'os.forkpty', 'os.posix_spawn', 'os.exec', 'os.spawn'}:
            self.reject('subprocess')
        elif event in {'os.kill', 'os.killpg'}:
            self.reject('process_signal')
        elif event.startswith('socket.') and event not in {'socket.__new__'}:
            self.reject('network')


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def main():
    if os.getuid() != 10000 or os.geteuid() != 10000 or os.getgid() != 10000 or os.getegid() != 10000 or set(os.getgroups()) - {10000}:
        print(json.dumps({'ok': False, 'error': 'Run as uid/gid 10000 with supplementary groups cleared.'}))
        return 2
    if Path(sys.prefix).resolve() != Path('/opt/hermes/.venv').resolve():
        print(json.dumps({'ok': False, 'error': 'Use /opt/hermes/.venv/bin/python -I -B.'}))
        return 2

    os.umask(0o077)
    sys.dont_write_bytecode = True
    # Ignore inherited provider keys, tokens, profile selectors, proxies and all
    # environment-specific config paths before importing ANY Hermes module.
    os.environ.clear()
    with tempfile.TemporaryDirectory(prefix='happynewmah-p0-native-', dir='/tmp') as temporary:
        root = Path(temporary).resolve()
        home, hermes_home = root / 'home', root / 'home' / '.hermes'
        home.mkdir()
        hermes_home.mkdir()
        (root / 'tmp').mkdir()
        os.chdir(root)
        os.environ.update({
            'PATH': '/opt/hermes/.venv/bin:/usr/bin:/bin',
            'HOME': str(home), 'HERMES_HOME': str(hermes_home),
            'TMPDIR': str(root / 'tmp'), 'LANG': 'C.UTF-8',
            'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONNOUSERSITE': '1',
        })
        sys.path.insert(0, '/opt/hermes')
        guard = SideEffectGuard(root)
        sys.addaudithook(guard)
        report = {
            'ok': False, 'uid': os.getuid(), 'gid': os.getgid(),
            'supplementary_groups': os.getgroups(),
            'scope': 'native-files-and-builtin-memory-only',
            'service_side_effects': 'blocked_by_test_guard_not_verified',
            'checks': [],
            'not_verified': [
                'gateway_start_stop', 'web_chat', 'external_channel_roundtrip',
                'cross_user_execution_isolation', 'external_memory_sharing',
                'memory_migration', 'concurrent_memory_writes',
            ],
        }
        # Native CLI functions can print their paths. Keep output machine-readable
        # and avoid accidentally emitting future upstream diagnostic output.
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            try:
                from hermes_cli import profiles
                from hermes_cli.config import save_config, load_config_readonly
                from hermes_cli.service_manager import _s6_running
                from hermes_constants import get_default_hermes_root, get_hermes_home
                from tools.memory_tool_store import MemoryStore

                require(not _s6_running(), 'Refusing native lifecycle test on an s6-managed host')
                require(get_default_hermes_root().resolve() == hermes_home, 'Default root escaped test root')
                require(get_hermes_home().resolve() == hermes_home, 'Active home escaped test root')
                report['source_sha256'] = {
                    name: hashlib.sha256((Path('/opt/hermes') / name).read_bytes()).hexdigest()
                    for name in ('hermes_cli/profiles.py', 'hermes_cli/config.py', 'tools/memory_tool_store.py')
                }
                suffix = uuid.uuid4().hex[:12]
                names = [f'p0-{suffix}-a', f'p0-{suffix}-b']
                created = [profiles.create_profile(name, no_alias=True, no_skills=True) for name in names]
                for name, path in zip(names, created):
                    require(path.resolve() == hermes_home / 'profiles' / name, 'Unexpected profile directory')
                    require(profiles.profile_exists(name), 'Created profile missing')
                    require(path.stat().st_uid == 10000, 'Wrong profile owner')
                    require((path / '.env').stat().st_mode & 0o777 == 0o600, 'Unsafe placeholder secret mode')
                    env_lines = (path / '.env').read_text().splitlines()
                    require(all(not line.strip() or line.lstrip().startswith('#') for line in env_lines), 'Fresh profile unexpectedly contains secret values')
                require(not (home / '.local' / 'bin').exists(), 'Wrapper unexpectedly created')
                require(set(profiles.list_profile_names()) == {'default', *names}, 'Unexpected profile enumeration')
                report['checks'].append('create_two_fresh_profiles_no_alias_no_clone_no_credentials')

                for index, path in enumerate(created):
                    os.environ['HERMES_HOME'] = str(path)
                    workspace = path / 'workspace'
                    save_config({'terminal': {'cwd': str(workspace)}, 'model': {'default': 'p0-offline-placeholder'}})
                    loaded = load_config_readonly()
                    require(loaded['terminal']['cwd'] == str(workspace), 'Workspace config roundtrip failed')
                    require(get_hermes_home().resolve() == path, 'Wrong active profile home')
                    require(profiles.get_profile_dir(names[index]).resolve() == path, 'Profile lookup changed root')
                os.environ['HERMES_HOME'] = str(hermes_home)
                infos = {profile.name: profile for profile in profiles.list_profiles()}
                for name, path in zip(names, created):
                    require(infos[name].path.resolve() == path and not infos[name].gateway_running, 'Query reported unexpected runtime state')
                report['checks'].append('native_config_workspace_save_read_and_profile_query')

                # Both persistent targets must remain independent, not just MEMORY.md.
                for label, path in zip(('a', 'b'), created):
                    os.environ['HERMES_HOME'] = str(path)
                    store = MemoryStore()
                    store.load_from_disk()
                    require(store.memory_entries == [] and store.user_entries == [], 'New profile has inherited memory')
                    require(store.add('memory', f'p0 {label} keeps notes about gardens')['success'], 'Memory add failed')
                    require(store.add('user', f'p0 {label} likes quiet mornings')['success'], 'User memory add failed')
                    # Upstream deliberately freezes the prompt at load time.
                    require(store.format_for_system_prompt('memory') is None, 'Unexpected live prompt refresh')
                    store.load_from_disk()
                    require(f'p0 {label}' in store.format_for_system_prompt('memory'), 'Memory reload did not refresh snapshot')
                    require(f'p0 {label}' in store.format_for_system_prompt('user'), 'User memory snapshot missing')
                report['checks'].append('independent_memory_and_user_files_persist_and_reload')
                report['checks'].append('builtin_prompt_snapshot_stays_frozen_until_reload')

                b_before = {file: (created[1] / 'memories' / file).read_bytes() for file in ('MEMORY.md', 'USER.md')}
                os.environ['HERMES_HOME'] = str(created[0])
                store = MemoryStore()
                store.load_from_disk()
                for target in ('memory', 'user'):
                    require('p0 b' not in store.format_for_system_prompt(target), 'Cross-profile read through selected native API')
                    require(store.replace(target, 'p0 a', f'p0 a updated {target} entry')['success'], 'Memory replace failed')
                    require(store.remove(target, f'p0 a updated {target} entry')['success'], 'Memory remove failed')
                store.load_from_disk()
                require(store.memory_entries == [] and store.user_entries == [], 'Memory deletion did not persist')
                require(all((created[1] / 'memories' / file).read_bytes() == value for file, value in b_before.items()), 'Memory mutation affected sibling profile')
                report['checks'].append('builtin_memory_replace_remove_does_not_change_sibling')

                os.environ['HERMES_HOME'] = str(hermes_home)
                # No gateway PID/service file is ever created. Unique names avoid
                # matching existing --profile argv; private /proc reads are denied.
                profiles.delete_profile(names[0], yes=True)
                require(not created[0].exists() and not profiles.profile_exists(names[0]), 'Profile deletion failed')
                require(profiles.profile_exists(names[1]), 'Sibling profile deleted')
                require(all((created[1] / 'memories' / file).read_bytes() == value for file, value in b_before.items()), 'Sibling memory changed after deletion')
                require(set(profiles.list_profile_names()) == {'default', names[1]}, 'Deleted profile still enumerated')
                profiles.delete_profile(names[1], yes=True)
                require(not created[1].exists(), 'Second profile deletion failed')
                report['checks'].append('native_profile_delete_preserves_sibling_then_removes_both')
                report['ok'] = True
            except Exception as error:
                report['error'] = {'type': type(error).__name__, 'message': str(error)}
        report['guard_blocked_attempts'] = dict(guard.blocked)
        # The temporary root is removed by the context manager before reporting.
        os.chdir('/tmp')
    report['temporary_root_removed'] = not root.exists()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report['ok'] and report['temporary_root_removed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
