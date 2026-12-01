"""Fixed native Feishu configuration, preserving unrelated profile settings."""
import hashlib
import re
import time

ACTIONS = {'feishu_apply', 'feishu_status'}
KEYS = {'FEISHU_APP_ID', 'FEISHU_APP_SECRET', 'FEISHU_ALLOWED_USERS', 'FEISHU_ALLOW_ALL_USERS',
        'FEISHU_GROUP_POLICY', 'FEISHU_DOMAIN', 'FEISHU_CONNECTION_MODE'}


def install(module):
    class FeishuSupervisor(module.Supervisor):
        def _spawn(self, argv, name):
            if argv[-2:] == ['gateway', 'run']:
                argv = ['/opt/hermes/.venv/bin/python', '/usr/local/lib/happynewmah/feishu_gateway.py', *argv[1:]]
            return super()._spawn(argv, name)

        def _feishu_status(self, name):
            home, _ = self._paths(name)
            applied = {}
            try:
                applied = module.decode_request(module.read_regular(home / '.hm-feishu-applied.json'))
            except FileNotFoundError:
                pass
            connected = False
            try:
                state = module.decode_request(module.read_regular(home / '.hm-feishu-connection.json'))
                process = self.processes.get(name)
                connected = bool(process and process.poll() is None and state.get('pid') == process.pid
                    and state.get('operationId') == applied.get('operationId') and state.get('connected') is True
                    and 0 <= time.time() - state.get('checkedAt', 0) < 15)
            except (FileNotFoundError, TypeError):
                pass
            return {'operationId': applied.get('operationId'), 'bindingVersion': applied.get('bindingVersion'),
                    'connected': connected, 'state': self._status(name)['state']}

        def _feishu_apply(self, payload):
            name = payload['profile']
            if name in self.processes:
                return {'ok': False, 'code': 'FEISHU_REQUIRES_STOPPED'}
            current = self._configuration(name)
            if not current['configured'] or not current['editable']:
                return {'ok': False, 'code': 'FEISHU_PROFILE_NOT_READY'}
            home, values = self._configuration_files(name)
            config = module.decode_request(values[0], module.MAX_STATE)
            platforms = config.setdefault('platforms', {})
            feishu = platforms.setdefault('feishu', {})
            if not isinstance(feishu, dict):
                raise ValueError()
            extra = feishu.setdefault('extra', {})
            if not isinstance(extra, dict) or extra.get('group_rules') or extra.get('admins'):
                return {'ok': False, 'code': 'FEISHU_CUSTOM_POLICY'}
            for key in ('app_id', 'app_secret', 'domain', 'connection_mode', 'allow_all_users', 'allowed_users'):
                extra.pop(key, None)
            feishu['enabled'] = True
            env = values[1].decode()
            from dotenv import dotenv_values
            from io import StringIO
            existing = dotenv_values(stream=StringIO(env), interpolate=False)
            # A global allow-all or union allowlist can override the selected scope.
            if (existing.get('GATEWAY_ALLOW_ALL_USERS', '').lower() in ('true', '1', 'yes')
                    or existing.get('GATEWAY_ALLOWED_USERS')):
                return {'ok': False, 'code': 'FEISHU_CUSTOM_POLICY'}
            filtered = [line for line in env.splitlines() if not any(re.match(r'^\s*(?:export\s+)?' + key + r'\s*=', line) for key in KEYS)]
            users = payload['allowed_users']
            settings = {'FEISHU_APP_ID': payload['app_id'], 'FEISHU_APP_SECRET': payload['app_secret'],
                        'FEISHU_DOMAIN': 'feishu', 'FEISHU_CONNECTION_MODE': 'websocket',
                        'FEISHU_ALLOWED_USERS': ','.join(users), 'FEISHU_ALLOW_ALL_USERS': 'false' if users else 'true',
                        'FEISHU_GROUP_POLICY': payload['group_policy']}
            env = '\n'.join(filtered) + '\n' + '\n'.join(key + '=' + value for key, value in settings.items()) + '\n'
            self._replace_configuration(name, [module._json_bytes(config), env.encode()])
            # Single-profile state has no credentials. It is written after the config
            # transaction; a lost acknowledgement can safely reapply while stopped.
            module.atomic_write(home / '.hm-feishu-applied.json', module._json_bytes({
                'operationId': payload['operation_id'], 'bindingVersion': payload['binding_version']}))
            return {'ok': True, 'feishu': self._feishu_status(name)}

        def handle(self, payload):
            if not isinstance(payload, dict) or payload.get('action') not in ACTIONS:
                return super().handle(payload)
            try:
                allowed = {'action', 'profile'}
                if payload['action'] == 'feishu_apply':
                    allowed |= {'operation_id', 'binding_version', 'app_id', 'app_secret', 'allowed_users', 'group_policy'}
                if set(payload) != allowed or not re.fullmatch(r'default|p-[a-f0-9]{32}', payload['profile']):
                    raise ValueError()
                if payload['action'] == 'feishu_apply':
                    if (not re.fullmatch(r'[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}', payload['operation_id'])
                        or type(payload['binding_version']) is not int or payload['binding_version'] < 1
                        or not re.fullmatch(r'cli_[A-Za-z0-9]{8,64}', payload['app_id'])
                        or not re.fullmatch(r'[A-Za-z0-9_-]{16,256}', payload['app_secret'])
                        or not isinstance(payload['allowed_users'], list) or len(payload['allowed_users']) > 50
                        or any(not isinstance(u, str) or not re.fullmatch(r'ou_[A-Za-z0-9_-]{3,125}', u) for u in payload['allowed_users'])
                        or payload['group_policy'] not in ('open', 'allowlist', 'disabled')):
                        raise ValueError()
                with self.lock:
                    self.reap()
                    if payload['profile'] not in self._names():
                        raise ValueError()
                    if payload['action'] == 'feishu_status':
                        return {'ok': True, 'feishu': self._feishu_status(payload['profile'])}
                    return self._feishu_apply(payload)
            except Exception:
                return {'ok': False, 'code': 'FEISHU_CONFIGURATION_FAILED'}
    module.Supervisor = FeishuSupervisor
