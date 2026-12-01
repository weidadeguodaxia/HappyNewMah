"""Fixed JSON/Unix protocol; the browser never supplies native targets or commands."""
import asyncio
import json
import re

UUID = re.compile(r'[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}')
MAX_RESPONSE = 1024 * 1024


class RuntimeError(Exception):
    def __init__(self, code='CONTROLLER_UNAVAILABLE'):
        self.code = code
        super().__init__('运行控制器不可用或响应无法核验')


class RuntimeClient:
    def __init__(self, socket_path='/run/happynewmah-runtime/control.sock', timeout=180):
        self.socket_path, self.timeout = socket_path, timeout

    async def call(self, payload):
        op = payload.get('op') if isinstance(payload, dict) else None
        site_op = op in ('sites_sync', 'sites_status', 'site_project', 'site_process', 'site_logs')
        extension_op = op == 'extensions'
        personalization_op = op == 'codex_personalization'
        if personalization_op:
            from deployment.codex.personalization_contract import validate
            try:
                if set(payload) != {'op', 'user_id', 'personalization'}:
                    raise ValueError()
                validate(payload['personalization'])
            except (ValueError, TypeError, KeyError):
                raise RuntimeError('INVALID_RUNTIME_TARGET') from None
        if extension_op:
            from deployment.extensions.contract import validate
            try:
                if set(payload) != {'op', 'user_id', 'extension'}:
                    raise ValueError()
                validate(payload['extension'])
            except (ValueError, TypeError, AttributeError, KeyError):
                raise RuntimeError('INVALID_RUNTIME_TARGET') from None
        if site_op:
            from deployment.sites.contract import validate_request
            try:
                validate_request(payload)
            except (ValueError, TypeError, AttributeError):
                raise RuntimeError('INVALID_RUNTIME_TARGET') from None
        allowed = (set(payload) if site_op or extension_op or personalization_op else
                   {'op', 'user_id', 'action', *({'operation_id'} if payload.get('action') in ('restart', 'upgrade', 'configure') else set()), *({'version'} if payload.get('action') == 'upgrade' else set()), *({'expected_revision', 'alias', 'model'} if payload.get('action') == 'configure' else set())} if op == 'codex' else
                   {'op', 'user_id', 'policy'} if op == 'environment_sync' else
                   {'op', 'user_id', 'configuration'} if op == 'resource_update' else
                   {'op'} if op == 'resource_list' else
                   {'op', 'user_id', 'chat'} if op == 'codex_chat' else
                   {'op', 'user_id', 'profile', 'chat'} if op == 'web_chat' else
                   {'op', 'user_id', 'profile', 'operation_id', 'binding_version', 'app_id', 'app_secret', 'allowed_users', 'group_policy'} if op == 'feishu_apply' else
                   {'op', 'user_id', 'profile'} if op == 'feishu_status' else
                   {'op', 'user_id', 'profile', 'operation_id', 'expected_revision', 'max_tokens', *({'routing_alias'} if 'routing_alias' in payload else set())} if op == 'configure_profile' else
                   {'op', 'user_id', 'profile'} if op == 'profile_configuration' else
                   {'op', 'user_id', 'operation', 'profile'} if op == 'profile' else {'op'} if op == 'list_users' else {'op', 'user_id'})
        if not isinstance(payload, dict) or set(payload) - allowed or op not in ('codex_personalization', 'extensions', 'sites_sync', 'sites_status', 'site_project', 'site_process', 'site_logs', 'environment_sync', 'resource_list', 'resource_update', 'list_users', 'status_user', 'create_user', 'start_user', 'stop_user', 'profile', 'profile_configuration', 'configure_profile', 'feishu_apply', 'feishu_status', 'web_chat', 'codex', 'codex_chat'):
            raise RuntimeError('INVALID_RUNTIME_TARGET')
        if op == 'environment_sync':
            from deployment.environment.contract import validate_policy
            try:
                if set(payload) != allowed:
                    raise ValueError()
                validate_policy(payload['policy'])
            except (ValueError, TypeError, AttributeError):
                raise RuntimeError('INVALID_RUNTIME_TARGET') from None
        if op == 'resource_update':
            from deployment.resources.contract import validate_update
            try:
                validate_update(payload.get('configuration'))
            except (ValueError, TypeError):
                raise RuntimeError('INVALID_RUNTIME_TARGET') from None
        if op == 'codex' and (set(payload) != allowed or payload.get('action') not in ('status', 'restart', 'upgrade', 'configure')
                or payload['action'] != 'status' and not UUID.fullmatch(str(payload.get('operation_id', '')))
                or payload['action'] == 'upgrade' and (not isinstance(payload.get('version'), str) or not re.fullmatch(r'latest|0\.[0-9]+\.[0-9]+', payload['version']))):
            raise RuntimeError('INVALID_RUNTIME_TARGET')
        if op == 'codex' and payload.get('action') == 'configure' and (
                not isinstance(payload.get('expected_revision'), str) or not re.fullmatch(r'[a-f0-9]{64}', payload['expected_revision'])
                or payload.get('alias') != 'hm-codex-' + payload['operation_id'].replace('-', '')
                or not isinstance(payload.get('model'), str) or not re.fullmatch(r'[^\W_][\w.:/@+-]{0,199}', payload['model'])):
            raise RuntimeError('INVALID_RUNTIME_TARGET')
        if op not in ('list_users', 'resource_list') and not UUID.fullmatch(str(payload.get('user_id', ''))):
            raise RuntimeError('INVALID_RUNTIME_TARGET')
        if op == 'profile' and (payload.get('operation') not in ('list', 'status', 'create', 'start', 'stop', 'delete') or
            (payload.get('operation') != 'list' and not re.fullmatch(r'(default|p-[a-f0-9]{32})', payload.get('profile', ''))) or
            (payload.get('operation') == 'list' and set(payload) != {'op', 'user_id', 'operation'})):
            raise RuntimeError('INVALID_RUNTIME_TARGET')
        if op in ('profile_configuration', 'configure_profile'):
            if set(payload) != allowed or not isinstance(payload.get('profile'), str) or not re.fullmatch(r'(default|p-[a-f0-9]{32})', payload['profile']):
                raise RuntimeError('INVALID_RUNTIME_TARGET')
            if op == 'configure_profile' and (not UUID.fullmatch(str(payload['operation_id']))
                    or not isinstance(payload['expected_revision'], str) or not re.fullmatch(r'[a-f0-9]{64}', payload['expected_revision'])
                    or type(payload['max_tokens']) is not int or not 1 <= payload['max_tokens'] <= 65536):
                raise RuntimeError('INVALID_RUNTIME_TARGET')
        if op == 'web_chat':
            from deployment.chat.contract import validate
            try:
                validate(payload.get('chat'))
            except (ValueError, TypeError):
                raise RuntimeError('INVALID_RUNTIME_TARGET') from None
            if set(payload) != allowed or not isinstance(payload.get('profile'), str) or not re.fullmatch(r'default|p-[a-f0-9]{32}', payload['profile']):
                raise RuntimeError('INVALID_RUNTIME_TARGET')
        if op == 'codex_chat':
            from deployment.codex.chat_contract import validate
            try:
                validate(payload.get('chat'))
            except (ValueError, TypeError):
                raise RuntimeError('INVALID_RUNTIME_TARGET') from None
            if set(payload) != allowed:
                raise RuntimeError('INVALID_RUNTIME_TARGET')
        if op in ('feishu_apply', 'feishu_status') and (set(payload) != allowed or not isinstance(payload.get('profile'), str) or not re.fullmatch(r'default|p-[a-f0-9]{32}', payload['profile'])):
            raise RuntimeError('INVALID_RUNTIME_TARGET')
        if 'routing_alias' in payload and (not isinstance(payload['routing_alias'], str) or not re.fullmatch(r'hm-model-[a-f0-9]{32}', payload['routing_alias'])):
            raise RuntimeError('INVALID_RUNTIME_TARGET')
        writer = None
        try:
            async with asyncio.timeout(self.timeout):
                reader, writer = await asyncio.open_unix_connection(self.socket_path, limit=MAX_RESPONSE + 1)
                writer.write(json.dumps(payload, separators=(',', ':'), ensure_ascii=False).encode() + b'\n')
                await writer.drain()
                data = await reader.readline()
                if len(data) > MAX_RESPONSE or not data.endswith(b'\n'):
                    raise RuntimeError('INVALID_RUNTIME_RESPONSE')
                result = json.loads(data)
                if not isinstance(result, dict) or type(result.get('ok')) is not bool:
                    raise RuntimeError('INVALID_RUNTIME_RESPONSE')
                if not result['ok']:
                    error = result.get('error')
                    code = error.get('code') if isinstance(error, dict) else None
                    raise RuntimeError('HOST_' + code.upper() if isinstance(code, str) and re.fullmatch('[a-z_]{1,64}', code) else 'HOST_REJECTED')
                return result
        except TimeoutError:
            raise RuntimeError('CONTROLLER_TIMEOUT') from None
        except (ValueError, UnicodeError):
            raise RuntimeError('INVALID_RUNTIME_RESPONSE') from None
        except OSError:
            raise RuntimeError() from None
        finally:
            if writer:
                writer.close()
                await writer.wait_closed()


def capabilities(result):
    if result.get('runtimeIntegrationAllowed') is not True or result.get('network') != 'none':
        raise RuntimeError('RUNTIME_CAPABILITY_MISMATCH')
    limits = result.get('limits', {})
    keys = ['max_profiles', 'max_named_profiles', 'max_running', 'max_users', 'max_running_users']
    if any(type(limits.get(k)) is not int or limits[k] < 0 for k in keys):
        raise RuntimeError('INVALID_RUNTIME_RESPONSE')
    return {'feishuConfigurationVersion': 1 if result.get('feishuConfigurationVersion') == 1 else None, 'profileConfigurationVersion': 1 if result.get('profileConfigurationVersion') == 1 else None, 'network': 'none', 'limits': {k: limits[k] for k in keys}, 'diskHardQuotaEnforced': result.get('diskHardQuotaEnforced') is True}


def registry_users(result):
    if not isinstance(result, dict) or not isinstance(result.get('users'), list):
        raise RuntimeError('INVALID_RUNTIME_RESPONSE')
    seen, users = set(), []
    for u in result['users']:
        if not isinstance(u, dict) or not UUID.fullmatch(str(u.get('user_id', ''))) or u['user_id'] in seen or not isinstance(u.get('state'), str) or not u['state'] or 'container_id' not in u or (u['container_id'] is not None and (not isinstance(u['container_id'], str) or not u['container_id'])):
            raise RuntimeError('INVALID_RUNTIME_RESPONSE')
        seen.add(u['user_id'])
        users.append({k: u[k] for k in ('user_id', 'container_id', 'state')})
    return users


def container_status(result, owner):
    if not isinstance(result, dict) or result.get('user_id') != owner or not UUID.fullmatch(owner) or result.get('state') not in ('creating', 'ready', 'retained', 'purged', 'cleanup_required', 'deleting') or any(type(result.get(k)) is not bool for k in ('container_present', 'running', 'volume_present')) or 'container_id' not in result or (result['container_id'] is not None and (not isinstance(result['container_id'], str) or not result['container_id'])) or (result['container_present'] and result['container_id'] is None) or (not result['container_present'] and result['running']):
        raise RuntimeError('INVALID_CONTAINER_OBSERVATION')
    return dict(registryState=result['state'], containerId=result['container_id'], present=result['container_present'], running=result['running'], dataRetained=result['volume_present'])


def profile_list(result, owner):
    if not isinstance(result, dict) or result.get('operation') != 'list' or result.get('user_id') != owner or not UUID.fullmatch(owner) or not isinstance(result.get('profiles'), list) or not isinstance(result.get('runtime_observations'), list):
        raise RuntimeError('INVALID_PROFILE_OBSERVATION')
    managed, reservations, observations, seen = set(), [], [], set()
    for p in result['profiles']:
        if not isinstance(p, dict) or not isinstance(p.get('name'), str) or not re.fullmatch('[a-z][a-z0-9_-]{0,47}', p['name']) or p['name'] in managed or any(type(p.get(k)) is not bool for k in ('running', 'enabled', 'uncertain')):
            raise RuntimeError('INVALID_PROFILE_OBSERVATION')
        managed.add(p['name'])
        reservations.append({k: p[k] for k in ('name', 'running', 'enabled', 'uncertain')})
    for p in result['runtime_observations']:
        if not isinstance(p, dict) or p.get('name') not in managed or p['name'] in seen or ('state' in p and p['state'] not in ('running', 'stopped', 'failed', 'starting', 'stopping', 'unknown')) or ('enabled' in p and type(p['enabled']) is not bool):
            raise RuntimeError('INVALID_PROFILE_OBSERVATION')
        seen.add(p['name'])
        observations.append(dict(name=p['name'], state=p.get('state', 'unknown'), enabled=p.get('enabled')))
    return dict(reservations=reservations, observations=observations)
