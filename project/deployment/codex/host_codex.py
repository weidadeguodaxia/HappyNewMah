"""Fixed Codex operations, always checked against the registered tenant container."""
import json
from pathlib import Path
import re
import time
import uuid
from codex_packages import download, resolve, approved, VERSION

SHARED = '/opt/HappyNewMah/project/codex'
HELPER = '/usr/local/lib/happynewmah/runtime_codex.py'
CACHE = Path('/var/cache/happynewmah-codex')


def install(module):
    module.PYTHON = '/usr/local/bin/python'
    class CodexController(module.Controller):
        def proxy_mount(self, rec):
            args = super().proxy_mount(rec)
            # The feature label is part of the immutable image; no client mount selection.
            raw = self.command(['image', 'inspect', '--format', '{{index .Config.Labels "happynewmah.codex"}}', rec['image']])
            if raw == b'1':
                folder = Path(SHARED)
                if folder.is_symlink() or not folder.is_dir():
                    module.fail('codex_config_unavailable', 'Shared Codex configuration unavailable')
                args += ['--mount', 'type=bind,src=' + SHARED + ',dst=/etc/codex,readonly,bind-propagation=rprivate']
            return args

        def validate_request(self, request):
            if isinstance(request, dict) and request.get('op') == 'codex_personalization':
                from codex_personalization_contract import validate
                if set(request) != {'op', 'user_id', 'personalization'}:
                    module.fail('invalid_request', 'Invalid personalization request')
                module.canonical_uuid(request['user_id'])
                try:
                    validate(request['personalization'])
                except (ValueError, TypeError):
                    module.fail('invalid_request', 'Invalid personalization request')
                return request
            if isinstance(request, dict) and request.get('op') in ('profile', 'provision_profile', 'profile_configuration', 'configure_profile', 'feishu_apply', 'feishu_status', 'chat', 'web_chat', 'usage_user'):
                module.fail('feature_removed', 'Hermes operations have been removed')
            if isinstance(request, dict) and request.get('op') == 'codex_chat':
                from codex_chat_contract import validate
                if set(request) != {'op', 'user_id', 'chat'}:
                    module.fail('invalid_request', 'Invalid chat request')
                module.canonical_uuid(request['user_id'])
                try:
                    validate(request['chat'])
                except (ValueError, TypeError):
                    module.fail('invalid_request', 'Invalid chat request')
                return request
            if not isinstance(request, dict) or request.get('op') != 'codex':
                return super().validate_request(request)
            action = request.get('action')
            expected = {'op', 'user_id', 'action'}
            if action in ('restart', 'upgrade', 'configure'):
                expected.add('operation_id')
                module.canonical_uuid(request.get('operation_id'))
            if action == 'upgrade':
                expected.add('version')
                version = request.get('version')
                if version != 'latest' and (not isinstance(version, str) or not VERSION.fullmatch(version)):
                    module.fail('invalid_request', 'Invalid Codex version')
                try:
                    approved(version, allow_latest=True)
                except (ValueError, OSError):
                    module.fail('codex_version_not_approved', 'Codex version has not been published by the platform')
            if action == 'configure':
                expected |= {'expected_revision', 'alias', 'model'}
                if (not isinstance(request.get('expected_revision'), str) or not re.fullmatch(r'[a-f0-9]{64}', request['expected_revision'])
                        or request.get('alias') != 'hm-codex-' + request['operation_id'].replace('-', '')
                        or not isinstance(request.get('model'), str) or not re.fullmatch(r'[^\W_][\w.:/@+-]{0,199}', request['model'])):
                    module.fail('invalid_request', 'Invalid Codex model configuration')
            if set(request) != expected or action not in ('status', 'restart', 'upgrade', 'configure'):
                module.fail('invalid_request', 'Unsupported Codex action')
            module.canonical_uuid(request.get('user_id'))
            return request

        def dispatch(self, req):
            if req['op'] == 'codex_personalization':
                rec = self.load(req['user_id'])
                self.owned(rec, 'volume')
                obj = self.owned(rec, 'container')
                if not obj.get('State', {}).get('Running') or obj['Config'].get('Labels', {}).get('happynewmah.codex') != '1':
                    module.fail('codex_runtime_stopped', 'Codex runtime unavailable')
                code, raw, _ = self.docker.run(['exec', '-i', '--user', '10000:10000', rec['container_id'],
                    module.PYTHON, '-I', '-B', '/etc/codex/bin/hnm-personalization'], json.dumps(req['personalization'], ensure_ascii=False).encode())
                try:
                    value = json.loads(raw)
                    if value.get('ok') is not True:
                        error = value.get('error')
                        if error in ('PERSONALIZATION_INVALID_REQUEST', 'PERSONALIZATION_TOO_LARGE', 'PERSONALIZATION_CONFLICT', 'PERSONALIZATION_UNSAFE_PATH'):
                            module.fail(error.lower(), 'Personalization operation failed')
                        raise ValueError()
                    if code or not isinstance(value.get('personalization'), dict):
                        raise ValueError()
                except (ValueError, TypeError, AttributeError):
                    module.fail('personalization_unavailable', 'Personalization unavailable')
                return {'user_id': req['user_id'], 'personalization': value['personalization']}
            if req['op'] == 'codex_chat':
                rec = self.load(req['user_id'])
                self.owned(rec, 'volume')
                obj = self.owned(rec, 'container')
                if not obj.get('State', {}).get('Running') or obj['Config'].get('Labels', {}).get('happynewmah.codex') != '1':
                    module.fail('codex_runtime_stopped', 'Codex runtime unavailable')
                helper = ['/etc/codex/bin/hnm-chat-files'] if req['chat']['action'] == 'file' else ['/etc/codex/bin/hnm-chat']
                code, raw, _ = self.docker.run(['exec', '-i', '--user', '10000:10000', rec['container_id'], module.PYTHON, '-I', '-B', *helper],
                    json.dumps(req['chat'], ensure_ascii=False).encode())
                try:
                    value = json.loads(raw)
                    if code or not isinstance(value, dict) or type(value.get('ok')) is not bool:
                        raise ValueError()
                except (ValueError, UnicodeError):
                    module.fail('codex_chat_unavailable', 'Codex chat unavailable')
                return {'user_id': req['user_id'], 'chat': value}
            if req['op'] != 'codex':
                return super().dispatch(req)
            rec = self.load(req['user_id'])
            self.owned(rec, 'volume')
            obj = self.owned(rec, 'container', allow_missing=True)
            if not obj or not obj.get('State', {}).get('Running'):
                module.fail('codex_runtime_stopped', 'User runtime must be running')
            if obj['Config'].get('Labels', {}).get('happynewmah.codex') != '1':
                module.fail('codex_unsupported', 'Runtime image lacks Codex')
            argv = ['exec', '-i', '--user', '10000:10000', rec['container_id'], module.PYTHON, '-I', '-B', HELPER]
            action = req['action']
            data = None
            args = [action] if action == 'status' else [action, req['operation_id']]
            if action == 'configure':
                args = ['configure']
                data = json.dumps({k: req[k] for k in ('operation_id', 'alias', 'model', 'expected_revision')} | {
                    'token': self.register_proxy(rec['user_id'])}).encode()
            if action == 'upgrade':
                try:
                    approved(req['version'], allow_latest=True)
                except (ValueError, OSError):
                    module.fail('codex_version_not_approved', 'Codex version has not been published by the platform')
                # Pin the release before download. Retry after a lost response cannot
                # resolve a different latest release or restart an already applied job.
                CACHE.mkdir(mode=0o700, exist_ok=True, parents=True)
                plan = CACHE / (req['operation_id'] + '.json')
                identity = {'owner': req['user_id'], 'requested': req['version']}
                if plan.exists():
                    saved = json.loads(plan.read_bytes())
                    # A legacy "latest" plan may be replayed by a newer backend
                    # using its already-pinned concrete version, never a new one.
                    if (saved.get('owner') != identity['owner']
                            or saved.get('requested') != identity['requested']
                            and not (saved.get('requested') == 'latest' and saved.get('version') == identity['requested'])):
                        module.fail('codex_conflict', 'Operation identity conflict')
                    version = saved['version']
                else:
                    try:
                        version = resolve(req['version'])
                    except Exception:
                        module.fail('codex_download_failed', 'Official Codex release unavailable')
                    temporary = CACHE / ('.plan-' + str(uuid.uuid4()))
                    temporary.write_text(json.dumps({**identity, 'version': version}))
                    temporary.replace(plan)
                try:
                    approved(version)
                except (ValueError, OSError):
                    module.fail('codex_version_not_approved', 'Pinned Codex version is no longer published')
                try:
                    binary = download(version, CACHE)
                    data = binary.read_bytes()
                except Exception:
                    module.fail('codex_download_failed', 'Official Codex package failed validation')
                args = ['install', version, req['operation_id']]
            code, raw, _ = self.docker.run(argv + args, data)
            try:
                value = json.loads(raw)
                if value.get('error') == 'CODEX_MODEL_CONFLICT':
                    module.fail('codex_model_conflict', 'Codex configuration changed; refresh and retry')
                if code or value.get('ok') is not True:
                    raise ValueError()
                codex = value['codex']
                if not isinstance(codex, dict) or type(codex.get('running')) is not bool:
                    raise ValueError()
                if action != 'status' and (not codex['running'] or action == 'upgrade' and codex.get('version') != version):
                    raise ValueError()
            except (ValueError, TypeError, KeyError):
                module.fail('codex_operation_failed', 'Codex operation failed; inspect current status')
            return {'user_id': req['user_id'], 'codex': codex}
    module.Controller = CodexController
