#!/usr/bin/env python3
"""Managed skills only; invoked as the tenant UID via a fixed read-only helper."""
import base64
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
from contract import validate, MAX_UPLOAD, ID
from packages import skill_files, inspect, metadata
import dependencies as dependencies_module

ROOT = Path('/runtime/codex/extensions')
SKILLS = Path('/runtime/home/.agents/skills')


def directory(path):
    """Never traverse an existing link while creating management directories."""
    if path == path.parent:
        return
    directory(path.parent)
    if path.is_symlink():
        raise ValueError('EXTENSIONS_UNSAFE_PATH')
    path.mkdir(mode=0o700, exist_ok=True)
    if not path.is_dir():
        raise ValueError('EXTENSIONS_UNSAFE_PATH')


def read_json(path, default):
    if not path.exists():
        return default
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 512 * 1024:
        raise ValueError('EXTENSIONS_UNSAFE_PATH')
    return json.loads(path.read_text())


def atomic(path, value):
    temporary = path.with_name('.' + path.name + '-' + uuid.uuid4().hex)
    with open(temporary, 'x', encoding='utf-8') as handle:
        json.dump(value, handle, ensure_ascii=False, separators=(',', ':'))
        handle.flush()
        os.fsync(handle.fileno())
    temporary.chmod(0o600)
    temporary.replace(path)


def revision(index):
    return hashlib.sha256(json.dumps(index, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def safe_tree(root):
    if root.is_symlink() or not root.is_dir():
        raise ValueError('EXTENSIONS_UNSAFE_PATH')
    result = hashlib.sha256()
    for path in sorted(root.rglob('*')):
        if path.is_symlink():
            raise ValueError('EXTENSIONS_LOCAL_CHANGES')
        if not path.is_file():
            continue
        result.update(str(path.relative_to(root)).encode())
        result.update(b'\x00')
        result.update(path.read_bytes())
    return result.hexdigest()


def managed_path(item):
    identity = item.get('id')
    if not isinstance(identity, str) or not ID.fullmatch(identity):
        raise ValueError('EXTENSIONS_INVALID_INDEX')
    return (SKILLS if item.get('enabled') else ROOT / 'disabled') / ('hnm-' + identity)


def discovery():
    rpc = None
    try:
        from websockets.sync.client import unix_connect
        rpc = unix_connect('/tmp/hm-codex-app.sock', open_timeout=2, close_timeout=1, max_size=2 * 1024 * 1024)
        rpc.send(json.dumps({'id': 'extensions-init', 'method': 'initialize', 'params': {'clientInfo': {'name': 'happynewmah_extensions', 'version': '1.0'}}}))
        end = time.monotonic() + 5
        while True:
            reply = json.loads(rpc.recv(timeout=max(.1, end - time.monotonic())))
            if reply.get('id') == 'extensions-init':
                if 'error' in reply:
                    return None
                break
        rpc.send(json.dumps({'method': 'initialized'}))
        rpc.send(json.dumps({'id': 'extensions-list', 'method': 'skills/list', 'params': {'cwds': ['/runtime/workspaces/default'], 'forceReload': True}}))
        while True:
            reply = json.loads(rpc.recv(timeout=max(.1, end - time.monotonic())))
            if reply.get('id') == 'extensions-list':
                if 'error' in reply:
                    return None
                result = reply.get('result', {})
                items = result.get('data', [])
                return [s for item in items if isinstance(item, dict) for s in item.get('skills', []) if isinstance(s, dict)]
    except Exception:
        return None
    finally:
        if rpc:
            with contextlib.suppress(Exception):
                rpc.close()


def status(index, discover=True):
    detected = discovery() if discover else None
    detected_paths = {str(s.get('path', '')) for s in detected or []}
    installed = []
    active = [item for item in index.get('skills', []) if item.get('enabled')]
    design = any(item['name'] == 'design-taste-frontend' for item in active)
    node_ready = dependencies_module.node_ready() if design else True
    browser_ready = dependencies_module.browser_ready(ROOT) if design else True
    image_ready = dependencies_module.image_ready(ROOT) if any(item['name'].startswith('imagegen-') for item in active) else True
    for item in index.get('skills', []):
        entry = dict(item)
        location = managed_path(item)
        entry['present'] = not location.is_symlink() and (location / 'SKILL.md').is_file()
        entry['recognized'] = (str(location / 'SKILL.md') in detected_paths) if detected is not None and item['enabled'] else False if not item['enabled'] else None
        entry['state'] = 'disabled' if not item['enabled'] else 'missing' if not entry['present'] else 'ready' if entry['recognized'] else 'installed'
        dependencies = []
        if item['enabled'] and item['name'].startswith('imagegen-') and not image_ready:
            dependencies.append('图像生成尚未验证，可一键检查并接通当前已配置的上游能力')
        if item['enabled'] and item['name'] == 'design-taste-frontend':
            if not node_ready:
                dependencies.append('完整构建与检查流程需要 Node.js 22+')
            if not browser_ready:
                dependencies.append('浏览器视觉检查需要可用浏览器')
        if dependencies and item['enabled'] and entry['present']:
            entry['state'] = 'needs_dependency'
        entry['dependencies'] = dependencies
        installed.append(entry)
    managed_names = {i['name'] for i in installed}
    provided = []
    for item in detected or []:
        name = item.get('name')
        path = str(item.get('path', ''))
        if name not in managed_names and path.startswith(('/etc/codex/', '/runtime/home/.codex/skills/.system/')):
            provided.append({'name': str(name)[:100], 'description': str(item.get('description', ''))[:1200], 'readOnly': True, 'state': 'provided'})
    return {'revision': revision(index), 'installed': installed, 'provided': provided[:32], 'discoveryChecked': detected is not None,
            'defaultsInitialized': bool(index.get('defaultsInitialized')), 'hooksEnabled': False, 'mcpEnabled': False,
            'dependencyRepair': dependencies_module.progress(ROOT)}


def check_revision(index, request):
    if request.get('expectedRevision') != revision(index):
        raise ValueError('EXTENSIONS_CONFLICT')


def install_many(index, sources, replace_existing=False, defaults=False):
    entries = {item['id']: dict(item) for item in index.get('skills', [])}
    jobs = []
    seen = set()
    temp = Path(tempfile.mkdtemp(prefix='.install-', dir=ROOT))
    moved = []
    try:
        for source in sources:
            raw = base64.b64decode(source['archive'], validate=True)
            if len(raw) > MAX_UPLOAD or hashlib.sha256(raw).hexdigest() != source['archiveSha256']:
                raise ValueError('EXTENSIONS_INTEGRITY_FAILED')
            inspect(raw)
            for folder in source['paths']:
                identity = hashlib.sha256((source['repository'].lower() + '\n' + folder).encode()).hexdigest()[:20]
                if identity in seen:
                    raise ValueError('EXTENSIONS_INVALID_REQUEST')
                seen.add(identity)
                old = entries.get(identity)
                if old and defaults:
                    continue
                if old and old['commit'] == source['commit']:
                    continue
                if old and not replace_existing:
                    raise ValueError('EXTENSIONS_ALREADY_INSTALLED')
                if old and (not managed_path(old).exists() or safe_tree(managed_path(old)) != old['contentSha256']):
                    raise ValueError('EXTENSIONS_LOCAL_CHANGES')
                files, data = skill_files(raw, folder)
                entry = {**data, 'id': identity, 'repository': source['repository'], 'commit': source['commit'],
                         'sourcePath': folder, 'archiveSha256': source['archiveSha256'], 'enabled': old['enabled'] if old else True,
                         'installedAt': old.get('installedAt') if old else int(time.time()), 'updatedAt': int(time.time()), 'kind': 'skill'}
                dest = managed_path(entry)
                if not old and (dest.exists() or dest.is_symlink()):
                    raise ValueError('EXTENSIONS_PATH_CONFLICT')
                staging = temp / identity
                staging.mkdir()
                # Upstream UI UX examples assume Claude plugin layout. Preserve
                # the original source hash and adapt only its path placeholder.
                if data['name'] == 'ui-ux-pro-max':
                    text = files['SKILL.md'].decode('utf-8')
                    text = text.replace('${CLAUDE_PLUGIN_ROOT}/.claude/skills/ui-ux-pro-max', str(SKILLS / ('hnm-' + identity)))
                    files['SKILL.md'] = text.encode()
                if source['repository'].lower() == 'leonxlnx/taste-skill-classics':
                    policy_path = 'agents/openai.yaml'
                    policy_text = files.get(policy_path, b'').decode('utf-8')
                    if not re.search(r'allow_implicit_invocation:\s*false', policy_text):
                        policy_text = policy_text.rstrip() + '\npolicy:\n  allow_implicit_invocation: false\n'
                    files[policy_path] = policy_text.encode()
                for name, content in files.items():
                    target = staging / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with open(target, 'xb') as handle:
                        handle.write(content)
                    target.chmod(0o600)
                entry['contentSha256'] = safe_tree(staging)
                jobs.append((staging, dest, old, entry))
        for staging, dest, old, entry in jobs:
            backup = temp / ('backup-' + entry['id'])
            if old:
                dest.rename(backup)
            try:
                staging.rename(dest)
            except Exception:
                if old:
                    backup.rename(dest)
                raise
            moved.append((dest, backup, old))
            entries[entry['id']] = entry
        new_index = {**index, 'skills': sorted(entries.values(), key=lambda i: (i['installedAt'], i['id']))}
        if defaults:
            new_index['defaultsInitialized'] = True
        atomic(ROOT / 'index.json', new_index)
        return new_index
    except Exception:
        for dest, backup, old in reversed(moved):
            if dest.is_dir() and not dest.is_symlink():
                shutil.rmtree(dest)
            if old and backup.exists():
                backup.rename(dest)
        raise
    finally:
        shutil.rmtree(temp)


def perform(request):
    action = request.get('action')
    if action not in ('install_many',):
        validate(request)
    directory(ROOT)
    directory(SKILLS)
    directory(ROOT / 'disabled')
    directory(ROOT / 'uploads')
    lock = os.open(ROOT / 'lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(lock, 'a+') as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            index = read_json(ROOT / 'index.json', {'skills': [], 'defaultsInitialized': False})
            if not isinstance(index, dict) or not isinstance(index.get('skills'), list):
                raise ValueError('EXTENSIONS_INVALID_INDEX')
            if action == 'list':
                return status(index)
            if action == 'resolve_dependencies':
                return {'dependencyRepair': dependencies_module.start(ROOT, Path(__file__).resolve())}
            repair = dependencies_module.progress(ROOT)
            if repair and repair.get('state') in ('queued', 'running') and action != 'readme':
                raise ValueError('EXTENSIONS_REPAIR_BUSY')
            if action == 'install_many':
                if request.get('bootstrap') and index.get('defaultsInitialized'):
                    return status(index)
                if not request.get('bootstrap'):
                    check_revision(index, request)
                index = install_many(index, request['sources'], request.get('replaceExisting', False), request.get('defaults', False))
                return status(index)
            if action in ('toggle', 'uninstall', 'readme'):
                item = next((i for i in index['skills'] if i['id'] == request['id']), None)
                if not item:
                    raise ValueError('EXTENSIONS_NOT_FOUND')
                location = managed_path(item)
                if action == 'readme':
                    if location.is_symlink() or (location / 'SKILL.md').is_symlink() or (location / 'SKILL.md').stat().st_size > 120 * 1024:
                        raise ValueError('EXTENSIONS_UNSAFE_PATH')
                    return {'name': item['name'], 'content': (location / 'SKILL.md').read_text()}
                check_revision(index, request)
                if action == 'toggle' and item['enabled'] != request['enabled']:
                    if location.is_symlink() or not location.is_dir():
                        raise ValueError('EXTENSIONS_UNSAFE_PATH')
                    updated = {**item, 'enabled': request['enabled']}
                    destination = managed_path(updated)
                    if destination.exists() or destination.is_symlink():
                        raise ValueError('EXTENSIONS_PATH_CONFLICT')
                    location.rename(destination)
                    item['enabled'] = request['enabled']
                    try:
                        atomic(ROOT / 'index.json', index)
                    except Exception:
                        destination.rename(location)
                        raise
                    return status(index)
                elif action == 'uninstall':
                    if location.is_symlink():
                        raise ValueError('EXTENSIONS_UNSAFE_PATH')
                    # First move the exact managed folder into a private tombstone;
                    # an index-write failure restores all files to their location.
                    tombstone = ROOT / ('.removed-' + uuid.uuid4().hex)
                    moved = location.exists()
                    if moved:
                        location.rename(tombstone)
                    index['skills'] = [i for i in index['skills'] if i['id'] != item['id']]
                    try:
                        atomic(ROOT / 'index.json', index)
                    except Exception:
                        if moved:
                            tombstone.rename(location)
                        raise
                    if moved:
                        shutil.rmtree(tombstone)
                    return status(index)
                atomic(ROOT / 'index.json', index)
                return status(index)
            upload = ROOT / 'uploads' / (request.get('uploadId', '') + '.zip')
            # Bound abandoned uploads: owner requests cannot consume unbounded disk.
            for old in (ROOT / 'uploads').glob('*.zip'):
                if old.is_symlink():
                    raise ValueError('EXTENSIONS_UNSAFE_PATH')
                if old.stat().st_mtime < time.time() - 3600:
                    old.unlink()
            if action == 'upload':
                raw = base64.b64decode(request['data'], validate=True)
                flags = os.O_RDWR | os.O_NOFOLLOW | (os.O_CREAT if request['offset'] == 0 else 0)
                fd = os.open(upload, flags, 0o600)
                with os.fdopen(fd, 'r+b') as handle:
                    handle.seek(0, os.SEEK_END)
                    size = handle.tell()
                    if size == request['offset']:
                        if sum(p.stat().st_size for p in upload.parent.glob('*.zip')) + len(raw) > MAX_UPLOAD * 2:
                            raise ValueError('EXTENSIONS_UPLOAD_QUOTA')
                        handle.write(raw)
                    elif size >= request['offset'] + len(raw):
                        handle.seek(request['offset'])
                        if handle.read(len(raw)) != raw:
                            raise ValueError('EXTENSIONS_UPLOAD_CONFLICT')
                    else:
                        raise ValueError('EXTENSIONS_UPLOAD_CONFLICT')
                return {'uploadId': request['uploadId'], 'offset': request['offset'] + len(raw)}
            if upload.is_symlink() or not upload.is_file() or upload.stat().st_size > MAX_UPLOAD:
                raise ValueError('EXTENSIONS_INVALID_UPLOAD')
            raw = upload.read_bytes()
            if action == 'upload_preview':
                return {**inspect(raw), 'uploadId': request['uploadId'], 'repository': 'upload/' + request['uploadId'], 'commit': hashlib.sha256(raw).hexdigest()[:40]}
            if action == 'upload_install':
                check_revision(index, request)
                source = {'repository': 'upload/' + request['uploadId'], 'commit': hashlib.sha256(raw).hexdigest()[:40],
                          'archiveSha256': hashlib.sha256(raw).hexdigest(), 'archive': base64.b64encode(raw).decode(), 'paths': request['paths']}
                index = install_many(index, [source])
                upload.unlink()
                return status(index)
            raise ValueError('EXTENSIONS_INVALID_REQUEST')
    finally:
        pass


def main():
    try:
        if sys.argv[1:] == ['--repair-dependencies']:
            index = read_json(ROOT / 'index.json', {'skills': []})
            items = [item for item in index['skills'] if (managed_path(item) / 'SKILL.md').is_file()]
            dependencies_module.repair(ROOT, items)
            return
        raw = sys.stdin.buffer.read(192 * 1024 * 1024 + 1)
        if len(raw) > 192 * 1024 * 1024:
            raise ValueError('EXTENSIONS_PACKAGE_TOO_LARGE')
        result = perform(json.loads(raw))
        print(json.dumps({'ok': True, 'extensions': result}, ensure_ascii=False))
    except Exception as error:
        code = str(error) if isinstance(error, ValueError) and re.fullmatch(r'EXTENSIONS_[A-Z_]+', str(error)) else 'EXTENSIONS_OPERATION_FAILED'
        print(json.dumps({'ok': False, 'error': code}))
        raise SystemExit(1)


if __name__ == '__main__':
    main()
