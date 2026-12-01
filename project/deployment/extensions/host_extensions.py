"""Trusted controller extension: fixed downloads and tenant-UID helper only."""
import base64
import hashlib
import json
from pathlib import Path
import sys

# Host modules are copied under their own names, never loaded from tenant code.
try:
    from extensions_contract import validate, repository, COMMIT
    from extensions_packages import download, resolve, inspect
except ImportError:
    from contract import validate, repository, COMMIT
    from packages import download, resolve, inspect

CACHE = Path('/var/cache/happynewmah-extensions')
HELPER = '/etc/codex/extensions/runtime.py'


def cached(repo, commit, expected=None):
    target = CACHE / (hashlib.sha256((repo.lower() + '@' + commit).encode()).hexdigest() + '.zip')
    if not target.is_file() or target.is_symlink():
        raise ValueError('EXTENSIONS_PACKAGE_UNAVAILABLE')
    # download() revalidates archive and digest even when reading an offline hit.
    return download(repo, commit, CACHE, expected)


def defaults():
    target = CACHE / 'manifest.json'
    if not target.is_file() or target.is_symlink() or target.stat().st_size > 65536:
        raise ValueError('EXTENSIONS_DEFAULTS_UNAVAILABLE')
    values = json.loads(target.read_text())
    if not isinstance(values, list) or not 1 <= len(values) <= 8:
        raise ValueError('EXTENSIONS_DEFAULTS_UNAVAILABLE')
    return values


def install(module):
    class ExtensionsController(module.Controller):
        def validate_request(self, request):
            if not isinstance(request, dict) or request.get('op') != 'extensions':
                return super().validate_request(request)
            if set(request) != {'op', 'user_id', 'extension'}:
                module.fail('invalid_request', 'Invalid extension request')
            module.canonical_uuid(request.get('user_id'))
            try:
                validate(request['extension'])
            except (ValueError, TypeError, KeyError):
                module.fail('invalid_request', 'Invalid extension request')
            return request

        def dispatch(self, req):
            if req['op'] != 'extensions':
                return super().dispatch(req)
            rec = self.load(req['user_id'])
            self.owned(rec, 'volume')
            obj = self.owned(rec, 'container')
            if not obj.get('State', {}).get('Running') or obj['Config'].get('Labels', {}).get('happynewmah.codex') != '1':
                module.fail('codex_runtime_stopped', 'Codex runtime unavailable')
            value = dict(req['extension'])
            try:
                action = value['action']
                if action == 'preview':
                    commit = resolve(value['repository'], value.get('ref', 'HEAD'))
                    raw = download(value['repository'], commit, CACHE)
                    preview = {**inspect(raw, value.get('path', '')), 'repository': value['repository'], 'commit': commit}
                    return {'user_id': req['user_id'], 'extensions': preview}
                if action in ('install', 'defaults', 'bootstrap'):
                    sources = []
                    selections = defaults() if action in ('defaults', 'bootstrap') else [value]
                    for source in selections:
                        raw = cached(source['repository'], source['commit'], source.get('archiveSha256'))
                        sources.append({'repository': source['repository'], 'commit': source['commit'], 'paths': source['paths'],
                                        'archiveSha256': hashlib.sha256(raw).hexdigest(), 'archive': base64.b64encode(raw).decode()})
                    value = {'action': 'install_many', 'sources': sources, 'defaults': action in ('defaults', 'bootstrap'),
                             'bootstrap': action == 'bootstrap', 'replaceExisting': True, 'expectedRevision': value.get('expectedRevision')}
                code, raw, _ = self.docker.run(['exec', '-i', '--user', '10000:10000', rec['container_id'],
                                               '/usr/local/bin/python', '-I', '-B', HELPER],
                                              json.dumps(value, ensure_ascii=False).encode())
                result = json.loads(raw)
                if result.get('ok') is not True:
                    error = result.get('error', 'EXTENSIONS_OPERATION_FAILED')
                    if isinstance(error, str) and error.startswith('EXTENSIONS_') and error.replace('_', '').isalnum():
                        module.fail(error.lower(), 'Extension operation failed; inspect status before retrying')
                    raise ValueError('EXTENSIONS_OPERATION_FAILED')
                if code or not isinstance(result.get('extensions'), dict):
                    raise ValueError('EXTENSIONS_OPERATION_FAILED')
                return {'user_id': req['user_id'], 'extensions': result['extensions']}
            except (ValueError, TypeError, KeyError, OSError) as error:
                reason = str(error)
                if not reason.startswith('EXTENSIONS_') or not reason.replace('_', '').isalnum():
                    reason = 'EXTENSIONS_OPERATION_FAILED'
                module.fail(reason.lower(), 'Extension package unavailable or failed validation')
    module.Controller = ExtensionsController
