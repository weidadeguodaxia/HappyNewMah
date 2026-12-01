"""Fixed, ownership-checked configuration operations for the Docker broker."""
import re

OPERATIONS = {'profile_configuration', 'configure_profile'}
ERRORS = {'CONFIGURATION_REQUIRES_STOPPED', 'CONFIGURATION_CONFLICT', 'CONFIGURATION_IDEMPOTENCY_CONFLICT',
          'CONFIGURATION_RECOVERY_REQUIRED', 'CONFIGURATION_FORMAT_UNSUPPORTED', 'CONFIGURATION_BOOTSTRAP_REQUIRED',
          'CONFIGURATION_NOT_CONFIRMED', 'CONFIGURATION_UNAVAILABLE'}


def install(module):
    class ConfigurationController(module.Controller):
        def policy(self):
            return {**super().policy(), 'profileConfigurationVersion': 1}

        def validate_request(self, request):
            if not isinstance(request, dict) or request.get('op') not in OPERATIONS:
                return super().validate_request(request)
            allowed = {'op', 'user_id', 'profile'}
            if request['op'] == 'configure_profile':
                allowed |= {'expected_revision', 'operation_id', 'max_tokens'}
                if 'routing_alias' in request:
                    allowed.add('routing_alias')
                    if not isinstance(request['routing_alias'], str) or not re.fullmatch(r'hm-model-[a-f0-9]{32}', request['routing_alias']):
                        module.fail('invalid_request', 'Invalid model routing alias')
            if set(request) != allowed:
                module.fail('invalid_request', 'Invalid configuration fields')
            module.canonical_uuid(request['user_id'])
            if not isinstance(request['profile'], str) or not re.fullmatch(r'default|p-[a-f0-9]{32}', request['profile']):
                module.fail('invalid_request', 'Invalid managed profile')
            if request['op'] == 'configure_profile':
                module.canonical_uuid(request['operation_id'])
                if (type(request['max_tokens']) is not int or not 1 <= request['max_tokens'] <= 65536
                        or not isinstance(request['expected_revision'], str)
                        or not re.fullmatch(r'[a-f0-9]{64}', request['expected_revision'])):
                    module.fail('invalid_request', 'Invalid configuration values')
            return request

        def configuration_call(self, rec, payload):
            # Unlike the legacy command wrapper, decode only this fixed helper's
            # bounded, structured error even when it exits nonzero. Never relay
            # stderr, arbitrary messages, raw config, env or other result fields.
            code, raw, _ = self.docker.run(['exec', '-i', '--user', '10000:10000', rec['container_id'],
                                          module.PYTHON, module.HELPER, 'request'], module.encoded(payload) + b'\n')
            try:
                result = module.decode_json(raw)
            except module.ControlError:
                module.fail('configuration_unavailable', 'Configuration response unavailable')
            if not isinstance(result, dict) or result.get('ok') is not True or code != 0:
                error = result.get('code') if isinstance(result, dict) else None
                module.fail(error.lower() if error in ERRORS else 'configuration_unavailable', 'Configuration operation rejected')
            data = result.get('configuration')
            if (not isinstance(data, dict) or not {'version', 'name', 'configured', 'editable', 'revision', 'maxTokens', 'reason', 'apiPort'} <= set(data)
                    or type(data.get('version')) is not int or data['version'] != 1 or data.get('name') != payload['profile']
                    or type(data.get('configured')) is not bool or type(data.get('editable')) is not bool
                    or not isinstance(data.get('revision'), str) or not re.fullmatch(r'[a-f0-9]{64}', data['revision'])
                    or not (data.get('maxTokens') is None or type(data.get('maxTokens')) is int and 1 <= data['maxTokens'] <= 65536)
                    or not (data.get('apiPort') is None or type(data.get('apiPort')) is int and 19000 <= data['apiPort'] <= 19004)
                    or data.get('reason') not in (None, 'CONFIGURATION_RECOVERY_REQUIRED', 'CONFIGURATION_FORMAT_UNSUPPORTED')):
                module.fail('configuration_unavailable', 'Configuration response invalid')
            return {k: data[k] for k in ('version', 'name', 'configured', 'editable', 'revision', 'maxTokens', 'reason', 'apiPort')} | ({'modelAlias': data['modelAlias']} if 'modelAlias' in data else {})

        def dispatch(self, req):
            if req['op'] not in OPERATIONS:
                return super().dispatch(req)
            rec = self.load(req['user_id'])
            if rec['state'] != 'ready' or req['profile'] not in rec['profiles']:
                module.fail('not_ready', 'Managed runtime/profile unavailable')
            self.owned(rec, 'volume')
            if not self.owned(rec, 'container').get('State', {}).get('Running'):
                module.fail('not_running', 'Container is stopped')
            payload = {'action': 'configuration', 'profile': req['profile']}
            current = self.configuration_call(rec, payload)
            if req['op'] == 'configure_profile':
                payload = {**req, 'action': 'configure_managed'}
                payload.pop('op'); payload.pop('user_id')
                if not current['configured'] and current['editable']:
                    if not self.config['model_proxy_enabled'] or not rec.get('proxy_enabled'):
                        module.fail('configuration_bootstrap_required', 'Controlled model proxy is required')
                    used = set()
                    for name in rec['profiles']:
                        other = self.configuration_call(rec, {'action': 'configuration', 'profile': name})
                        if other['configured'] and other['apiPort'] is None:
                            module.fail('configuration_recovery_required', 'Existing local API port cannot be confirmed')
                        if name != req['profile'] and other['apiPort'] is not None:
                            used.add(other['apiPort'])
                    bootstrap = rec.setdefault('bootstrap', {})
                    rec['schema_version'] = 2
                    used.update(v['port'] for name, v in bootstrap.items() if name != req['profile'])
                    if req['profile'] not in bootstrap:
                        port = next((p for p in range(19000, 19005) if p not in used), None)
                        if port is None:
                            module.fail('profile_quota', 'No local API port available')
                        bootstrap[req['profile']] = {'port': port, 'state': 'pending'}
                        self.save(rec)
                    if bootstrap[req['profile']]['port'] in used:
                        module.fail('configuration_recovery_required', 'Reserved local API port conflicts')
                    payload.update(model=self.config['model'], token=self.register_proxy(req['user_id']),
                                   port=bootstrap[req['profile']]['port'])
                current = self.configuration_call(rec, payload)
                if req['profile'] in rec.get('bootstrap', {}):
                    rec['bootstrap'][req['profile']]['state'] = 'ready'
                    self.save(rec)
            return {'user_id': req['user_id'], 'profile': req['profile'], 'configuration': current, **self.policy()}
    module.Controller = ConfigurationController
