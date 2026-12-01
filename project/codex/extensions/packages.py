"""Download immutable GitHub archives; inspect ZIPs without executing package code."""
import hashlib
import io
import json
import re
import stat
import uuid
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

try:
    from .contract import repository, path, COMMIT, MAX_UPLOAD
except ImportError:
    try:
        from extensions_contract import repository, path, COMMIT, MAX_UPLOAD
    except ImportError:
        from contract import repository, path, COMMIT, MAX_UPLOAD

MAX_EXPANDED = 192 * 1024 * 1024
MAX_FILES = 12000
MAX_SKILL = 120 * 1024


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError('EXTENSIONS_DOWNLOAD_REDIRECT')


def fetch(url, limit):
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != 'https' or parsed.hostname not in ('api.github.com', 'codeload.github.com') or parsed.port or parsed.username or parsed.password:
        raise ValueError('EXTENSIONS_INVALID_SOURCE')
    request = urllib.request.Request(url, headers={'User-Agent': 'HappyNewMah-Extensions/1', 'Accept': 'application/vnd.github+json'})
    with urllib.request.build_opener(NoRedirect).open(request, timeout=40) as response:
        length = response.headers.get('Content-Length')
        if length and int(length) > limit:
            raise ValueError('EXTENSIONS_PACKAGE_TOO_LARGE')
        raw = response.read(limit + 1)
    if len(raw) > limit:
        raise ValueError('EXTENSIONS_PACKAGE_TOO_LARGE')
    return raw


def resolve(repo, ref='HEAD'):
    repo = repository(repo)
    if COMMIT.fullmatch(ref):
        return ref
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_./-]{0,149}', ref) or '..' in ref:
        raise ValueError('EXTENSIONS_INVALID_SOURCE')
    value = json.loads(fetch('https://api.github.com/repos/' + repo + '/commits/' + urllib.parse.quote(ref, safe=''), 1024 * 1024))
    commit = value.get('sha')
    if not isinstance(commit, str) or not COMMIT.fullmatch(commit):
        raise ValueError('EXTENSIONS_INVALID_SOURCE')
    return commit


def download(repo, commit, cache=None, expected=None):
    repo = repository(repo)
    if not COMMIT.fullmatch(commit):
        raise ValueError('EXTENSIONS_INVALID_SOURCE')
    target = Path(cache) / (hashlib.sha256((repo.lower() + '@' + commit).encode()).hexdigest() + '.zip') if cache else None
    if target and target.is_file() and not target.is_symlink():
        raw = target.read_bytes()
    else:
        raw = fetch('https://codeload.github.com/' + repo + '/zip/' + commit, MAX_UPLOAD)
    if len(raw) > MAX_UPLOAD:
        raise ValueError('EXTENSIONS_PACKAGE_TOO_LARGE')
    if expected and hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError('EXTENSIONS_INTEGRITY_FAILED')
    inspect(raw)
    if target and not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Default packages stay pinned; other preview caches are evictable.
        protected = set()
        manifest = target.parent / 'manifest.json'
        if manifest.is_file() and not manifest.is_symlink():
            for source in json.loads(manifest.read_text()):
                protected.add(hashlib.sha256((source['repository'].lower() + '@' + source['commit']).encode()).hexdigest() + '.zip')
        entries = [p for p in target.parent.glob('*.zip') if p.is_file() and not p.is_symlink()]
        size = sum(p.stat().st_size for p in entries)
        for old in sorted(entries, key=lambda p: p.stat().st_mtime):
            if size + len(raw) <= 512 * 1024 * 1024:
                break
            if old.name not in protected:
                size -= old.stat().st_size
                old.unlink()
        if size + len(raw) > 512 * 1024 * 1024:
            raise ValueError('EXTENSIONS_CACHE_FULL')
        temporary = target.with_name('.archive-' + uuid.uuid4().hex)
        temporary.write_bytes(raw)
        temporary.chmod(0o600)
        temporary.replace(target)
    return raw


def members(raw):
    if not isinstance(raw, bytes) or len(raw) > MAX_UPLOAD:
        raise ValueError('EXTENSIONS_PACKAGE_TOO_LARGE')
    try:
        archive = zipfile.ZipFile(io.BytesIO(raw))
    except (zipfile.BadZipFile, OSError):
        raise ValueError('EXTENSIONS_INVALID_ARCHIVE') from None
    infos = archive.infolist()
    if len(infos) > MAX_FILES or sum(i.file_size for i in infos) > MAX_EXPANDED:
        archive.close()
        raise ValueError('EXTENSIONS_PACKAGE_TOO_LARGE')
    files = {}
    total = 0
    try:
        for item in infos:
            value = item.filename.rstrip('/')
            if not value:
                continue
            path(value)
            mode = item.external_attr >> 16
            if item.flag_bits & 1 or stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR, stat.S_IFLNK):
                raise ValueError('EXTENSIONS_UNSAFE_ARCHIVE')
            if item.is_dir():
                continue
            if value in files or item.file_size > 64 * 1024 * 1024 or item.compress_size == 0 and item.file_size or item.compress_size and item.file_size / item.compress_size > 1000:
                raise ValueError('EXTENSIONS_UNSAFE_ARCHIVE')
            total += item.file_size
            if total > MAX_EXPANDED:
                raise ValueError('EXTENSIONS_PACKAGE_TOO_LARGE')
            files[value] = item
        # GitHub archives have one root. Uploaded archives may be a skill or a repo.
        roots = {name.split('/')[0] for name in files}
        strip = next(iter(roots)) + '/' if len(roots) == 1 and all('/' in n for n in files) and not any(n == 'SKILL.md' for n in files) else ''
        return archive, {name[len(strip):] if strip and name.startswith(strip) else name: item for name, item in files.items()}
    except Exception:
        archive.close()
        raise


def metadata(raw):
    if len(raw) > MAX_SKILL:
        raise ValueError('EXTENSIONS_SKILL_TOO_LARGE')
    text = raw.decode('utf-8')
    match = re.match(r'\A---\r?\n(.*?)\r?\n---(?:\r?\n|$)', text, re.S)
    if not match:
        raise ValueError('EXTENSIONS_INVALID_SKILL')
    name = re.search(r'^name:\s*[\'"]?([A-Za-z0-9][A-Za-z0-9_.-]{0,99})[\'"]?\s*$', match[1], re.M)
    desc = re.search(r'^description:\s*(.*?)(?=\n[A-Za-z_][A-Za-z0-9_-]*:|\Z)', match[1], re.M | re.S)
    if not name or not desc:
        raise ValueError('EXTENSIONS_INVALID_SKILL')
    description = ' '.join(desc[1].strip(' \t\r\n\'"').removeprefix('>-').removeprefix('>').removeprefix('|').split())
    return {'name': name[1], 'description': description[:1200]}, text


def inspect(raw, prefix=''):
    archive, files = members(raw)
    candidates = []
    try:
        for name, item in files.items():
            if name != 'SKILL.md' and not name.endswith('/SKILL.md'):
                continue
            folder = name[:-len('/SKILL.md')] if name != 'SKILL.md' else '.'
            if prefix and folder != prefix and not folder.startswith(prefix.rstrip('/') + '/'):
                continue
            if len(candidates) >= 64:
                raise ValueError('EXTENSIONS_TOO_MANY_SKILLS')
            if stat.S_ISLNK(item.external_attr >> 16):
                continue
            if item.file_size > MAX_SKILL:
                raise ValueError('EXTENSIONS_SKILL_TOO_LARGE')
            try:
                data, _ = metadata(archive.read(item))
            except (ValueError, UnicodeError):
                continue
            candidates.append({**data, 'path': folder})
        plugins = any(name.endswith(('.codex-plugin/plugin.json', '.claude-plugin/plugin.json')) for name in files)
        return {'skills': candidates, 'pluginBundle': plugins, 'hooksEnabled': False, 'mcpEnabled': False,
                'archiveSha256': hashlib.sha256(raw).hexdigest(), 'archiveBytes': len(raw)}
    finally:
        archive.close()


def skill_files(raw, folder):
    if folder != '.':
        path(folder)
    archive, files = members(raw)
    root = '' if folder == '.' else folder + '/'
    result = {}
    total = 0
    try:
        for name, item in files.items():
            if not name.startswith(root):
                continue
            relative = name[len(root):]
            if not relative or relative.startswith(('.git/', '.svn/')):
                continue
            path(relative)
            if stat.S_ISLNK(item.external_attr >> 16):
                raise ValueError('EXTENSIONS_UNSAFE_ARCHIVE')
            total += item.file_size
            if total > MAX_EXPANDED:
                raise ValueError('EXTENSIONS_PACKAGE_TOO_LARGE')
            result[relative] = archive.read(item)
        if 'SKILL.md' not in result:
            raise ValueError('EXTENSIONS_SKILL_NOT_FOUND')
        data, _ = metadata(result['SKILL.md'])
        for license_name in ('LICENSE', 'LICENSE.md', 'LICENSE.txt'):
            if license_name in files and license_name not in result and files[license_name].file_size <= 65536 and not stat.S_ISLNK(files[license_name].external_attr >> 16):
                result['UPSTREAM-LICENSE'] = archive.read(files[license_name])
                break
        return result, data
    finally:
        archive.close()
