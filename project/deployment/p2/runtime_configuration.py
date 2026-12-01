"""Native configuration extension. Files and credentials stay inside the user runtime."""
import copy
import hashlib
import re
import secrets

VERSION = 1
ACTIONS = {'configuration', 'configure_managed'}


def install(module):
    class ConfigurationSupervisor(module.Supervisor):
        def _native(self, args):
            result = super()._native(args)
            if (len(args) == 5 and args[:2] == ['profile', 'create']
                    and args[3:] == ['--no-alias', '--no-skills']):
                # Record the exact files produced by Hermes immediately after
                # creation, before exposing them for a first managed setup.
                # A changed or partial file must still require recovery.
                name = args[2]
                home, values = self._configuration_files(name)
                marker = {'version': 1, 'profile': name,
                          'sha256': [hashlib.sha256(v).hexdigest() if v is not None else None for v in values]}
                module.atomic_write(home / '.hm-initial-configuration.json', module._json_bytes(marker))
            return result

        def _initial_configuration_matches(self, name, home, values):
            try:
                marker = module.decode_request(module.read_regular(home / '.hm-initial-configuration.json'))
            except (FileNotFoundError, module.ProfileError, ValueError):
                return False
            expected = {'version': 1, 'profile': name,
                        'sha256': [hashlib.sha256(v).hexdigest() if v is not None else None for v in values]}
            return marker == expected

        def _configuration_files(self, name):
            home, _ = self._paths(name)
            values = []
            for filename in ('config.yaml', '.env'):
                try:
                    values.append(module.read_regular(home / filename, module.MAX_STATE))
                except FileNotFoundError:
                    values.append(None)
            return home, values

        def _revision(self, name, values):
            raw = module._json_bytes(self._record(name))
            for value in values:
                raw += b'|' + (b'absent' if value is None else str(len(value)).encode() + b':' + value)
            return hashlib.sha256(raw).hexdigest()

        def _configuration(self, name):
            home, values = self._configuration_files(name)
            configured = self._record(name)['configured']
            reason, config = None, {}
            if (not configured and any(v is not None for v in values)
                    and not self._initial_configuration_matches(name, home, values)):
                reason = 'CONFIGURATION_RECOVERY_REQUIRED'
            elif configured and any(v is None for v in values):
                reason = 'CONFIGURATION_RECOVERY_REQUIRED'
            elif configured:
                try:
                    config = module.decode_request(values[0], module.MAX_STATE)
                    if not isinstance(config.get('model'), dict):
                        raise ValueError()
                except (module.ProfileError, ValueError):
                    reason = 'CONFIGURATION_FORMAT_UNSUPPORTED'
            model = config.get('model')
            maximum = model.get('max_tokens') if isinstance(model, dict) else None
            maximum = maximum if type(maximum) is int and 1 <= maximum <= 65536 else None
            port = None
            if values[1] is not None:
                try:
                    matches = re.findall(r'''(?m)^API_SERVER_PORT=(?:'([0-9]+)'|"([0-9]+)"|([0-9]+))[ \t]*\r?$''', values[1].decode())
                    if len(matches) == 1:
                        candidate = int(next(v for v in matches[0] if v))
                        port = candidate if 19000 <= candidate <= 19004 else None
                except (UnicodeError, ValueError):
                    pass
            return {'version': VERSION, 'name': name, 'configured': configured, 'apiPort': port,
                    'revision': self._revision(name, values), 'maxTokens': maximum,
                    'modelAlias': model.get('default') if isinstance(model, dict) else None,
                    'editable': reason is None, 'reason': reason}

        def _replace_configuration(self, name, replacements):
            # Same fail-closed two-file protocol as the baseline configure. The
            # existing .env bytes are passed unchanged for every later edit.
            home, previous = self._configuration_files(name)
            old_record = self._record(name).copy()
            self.records[name] = {'enabled': False, 'configured': False}
            try:
                self._save()
            except Exception:
                self.records[name] = old_record
                raise
            try:
                for filename, data in zip(('config.yaml', '.env'), replacements):
                    module.atomic_write(home / filename, data)
                self.records[name] = {**old_record, 'configured': True}
                self._save()
            except Exception:
                self.records[name] = {'enabled': False, 'configured': False}
                for filename, data in zip(('config.yaml', '.env'), previous):
                    path = home / filename
                    if data is None:
                        module.safe_path(path).unlink(missing_ok=True)
                    else:
                        module.atomic_write(path, data)
                self.records[name] = old_record
                try:
                    self._save()
                except Exception:
                    self.records[name] = {'enabled': False, 'configured': False}
                raise

        def _configure_managed(self, payload):
            name = payload['profile']
            if name in self.processes:
                return {'ok': False, 'code': 'CONFIGURATION_REQUIRES_STOPPED'}
            current = self._configuration(name)
            home, values = self._configuration_files(name)
            journal_path = home / '.hm-configuration-operation.json'
            request = {key: payload[key] for key in ('operation_id', 'expected_revision', 'max_tokens')}
            if 'routing_alias' in payload:
                request['routing_alias'] = payload['routing_alias']
            journal = None
            try:
                journal = module.decode_request(module.read_regular(journal_path))
            except FileNotFoundError:
                pass
            if journal and journal.get('request', {}).get('operation_id') == payload['operation_id']:
                if journal.get('request') != request:
                    return {'ok': False, 'code': 'CONFIGURATION_IDEMPOTENCY_CONFLICT'}
                if journal.get('result_revision') == current['revision']:
                    return {'ok': True, 'configuration': current}
            if payload['expected_revision'] != current['revision']:
                return {'ok': False, 'code': 'CONFIGURATION_CONFLICT'}
            if not current['editable']:
                return {'ok': False, 'code': current['reason']}
            if current['configured']:
                config = module.decode_request(values[0], module.MAX_STATE)
                # Preserve provider, transport, channels and secrets.
                if 'routing_alias' in payload:
                    config['model']['default'] = payload['routing_alias']
                config['model']['max_tokens'] = payload['max_tokens']
                replacements = [module._json_bytes(config) + b'\n', values[1]]
            else:
                model, token, port = (payload.get(key) for key in ('model', 'token', 'port'))
                if (not isinstance(model, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}', model)
                        or not isinstance(token, str) or not re.fullmatch(r'[A-Za-z0-9_-]{32,256}', token)
                        or type(port) is not int or not 19000 <= port <= 19004):
                    return {'ok': False, 'code': 'CONFIGURATION_BOOTSTRAP_REQUIRED'}
                _, workspace = self._paths(name)
                config = {'model': {'default': payload.get('routing_alias', model), 'provider': 'custom',
                          'base_url': 'http://127.0.0.1:18888/v1', 'api_key': token,
                          'max_tokens': payload['max_tokens']}, 'terminal': {'cwd': str(workspace)}}
                env = {'API_SERVER_ENABLED': 'true', 'API_SERVER_HOST': '127.0.0.1',
                       'API_SERVER_PORT': str(port), 'API_SERVER_KEY': secrets.token_urlsafe(48),
                       'API_SERVER_MODEL_NAME': 'hermes-agent'}
                replacements = [module._json_bytes(config) + b'\n',
                                ''.join(f"{key}='{value}'\n" for key, value in sorted(env.items())).encode()]
            if any(len(data) > module.MAX_STATE for data in replacements):
                return {'ok': False, 'code': 'CONFIGURATION_FORMAT_UNSUPPORTED'}
            # Persist the predicted revision BEFORE any file replacement. A lost
            # acknowledgement is recognized after process/container restart.
            record = self._record(name)
            original = copy.copy(record)
            try:
                record['configured'] = True
                result_revision = self._revision(name, replacements)
            finally:
                record.update(original)
            module.atomic_write(journal_path, module._json_bytes({'request': request, 'result_revision': result_revision}))
            self._replace_configuration(name, replacements)
            actual = self._configuration(name)
            if actual['revision'] != result_revision:
                return {'ok': False, 'code': 'CONFIGURATION_NOT_CONFIRMED'}
            return {'ok': True, 'configuration': actual}

        def handle(self, payload):
            if not isinstance(payload, dict) or payload.get('action') not in ACTIONS:
                return super().handle(payload)
            try:
                payload = module.decode_request(module._json_bytes(payload))
                action = payload['action']
                allowed = {'action', 'profile'}
                if action == 'configure_managed':
                    allowed |= {'expected_revision', 'operation_id', 'max_tokens'}
                    if 'routing_alias' in payload:
                        allowed.add('routing_alias')
                        if not isinstance(payload['routing_alias'], str) or not re.fullmatch(r'hm-model-[a-f0-9]{32}', payload['routing_alias']):
                            raise ValueError()
                    optional = {'model', 'token', 'port'}
                else:
                    optional = set()
                if not allowed <= set(payload) or set(payload) - allowed - optional or (set(payload) & optional not in (set(), optional)):
                    raise ValueError()
                name = module.valid_name(payload['profile'])
                if not re.fullmatch(r'default|p-[a-f0-9]{32}', name):
                    raise ValueError()
                if action == 'configure_managed' and (type(payload['max_tokens']) is not int or not 1 <= payload['max_tokens'] <= 65536
                        or not re.fullmatch(r'[a-f0-9]{64}', str(payload['expected_revision']))
                        or not re.fullmatch(r'[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}', str(payload['operation_id']))):
                    raise ValueError()
                with self.lock:
                    self.reap()
                    if name not in self._names():
                        raise ValueError()
                    if action == 'configuration':
                        return {'ok': True, 'configuration': self._configuration(name)}
                    return self._configure_managed(payload)
            except Exception:
                return {'ok': False, 'code': 'CONFIGURATION_UNAVAILABLE'}
    module.Supervisor = ConfigurationSupervisor
