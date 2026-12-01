"""Ownership-checked Feishu operations for the host runtime broker."""
import re
import os
import time
from pathlib import Path
import stat

OPERATIONS = {'feishu_apply', 'feishu_status'}
ERRORS = {'FEISHU_REQUIRES_STOPPED', 'FEISHU_PROFILE_NOT_READY', 'FEISHU_CUSTOM_POLICY', 'FEISHU_CONFIGURATION_FAILED'}


def install(module):
    class FeishuController(module.Controller):
        def policy(self):
            return {**super().policy(), 'feishuConfigurationVersion': 1}

        def validate_request(self, request):
            if not isinstance(request, dict) or request.get('op') not in OPERATIONS:
                return super().validate_request(request)
            allowed = {'op', 'user_id', 'profile'}
            if request['op'] == 'feishu_apply':
                allowed |= {'operation_id', 'binding_version', 'app_id', 'app_secret', 'allowed_users', 'group_policy'}
            if set(request) != allowed:
                module.fail('invalid_request', 'Invalid Feishu operation')
            module.canonical_uuid(request['user_id'])
            if not isinstance(request['profile'], str) or not re.fullmatch(r'default|p-[a-f0-9]{32}', request['profile']):
                module.fail('invalid_request', 'Invalid profile')
            if request['op'] == 'feishu_apply':
                module.canonical_uuid(request['operation_id'])
                if (type(request['binding_version']) is not int or request['binding_version'] < 1
                    or not isinstance(request['app_id'], str) or not re.fullmatch(r'cli_[A-Za-z0-9]{8,64}', request['app_id'])
                    or not isinstance(request['app_secret'], str) or not re.fullmatch(r'[A-Za-z0-9_-]{16,256}', request['app_secret'])
                    or not isinstance(request['allowed_users'], list) or len(request['allowed_users']) > 50
                    or any(not isinstance(u, str) or not re.fullmatch(r'ou_[A-Za-z0-9_-]{3,125}', u) for u in request['allowed_users'])
                    or request['group_policy'] not in ('open', 'allowlist', 'disabled')):
                    module.fail('invalid_request', 'Invalid Feishu configuration')
            return request

        def enable_egress(self, rec):
            # Created only in response to the authorized apply operation, never
            # merely because a user has a model proxy socket.
            parent = Path('/var/lib/happynewmah-feishu')
            parent.mkdir(mode=0o700, exist_ok=True)
            directory = parent / 'users'
            directory.mkdir(mode=0o700, exist_ok=True)
            for folder in (parent, directory):
                info = folder.lstat()
                if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
                    module.fail('feishu_egress_unavailable', 'Unsafe egress registration directory')
            registration = directory / rec['user_id']
            created = False
            try:
                fd = os.open(registration, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(b'feishu-v1\n'); stream.flush(); os.fsync(stream.fileno())
                created = True
            except FileExistsError:
                info = registration.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
                    module.fail('feishu_egress_unavailable', 'Unsafe egress registration')
            path = self.proxy_folder(rec['user_id']) / 'feishu.sock'
            for _ in range(30):
                try:
                    info = path.lstat()
                    if stat.S_ISSOCK(info.st_mode) and info.st_uid == 0 and info.st_gid == 10000:
                        return registration, created
                except FileNotFoundError:
                    pass
                time.sleep(.2)
            if created:
                registration.unlink(missing_ok=True)
            module.fail('feishu_egress_unavailable', 'Controlled Feishu egress unavailable')

        def dispatch(self, req):
            if req['op'] not in OPERATIONS:
                return super().dispatch(req)
            rec = self.load(req['user_id'])
            if rec['state'] != 'ready' or req['profile'] not in rec['profiles']:
                module.fail('not_ready', 'Profile unavailable')
            self.owned(rec, 'volume')
            if not self.owned(rec, 'container').get('State', {}).get('Running'):
                module.fail('not_running', 'Container is stopped')
            registration, created = None, False
            if req['op'] == 'feishu_apply':
                if not rec.get('proxy_enabled'):
                    module.fail('feishu_egress_unavailable', 'Controlled Feishu egress unavailable')
                registration, created = self.enable_egress(rec)
            try:
                payload = {k: v for k, v in req.items() if k not in ('op', 'user_id')}
                payload['action'] = req['op']
                code, raw, _ = self.docker.run(['exec', '-i', '--user', '10000:10000', rec['container_id'],
                                              module.PYTHON, module.HELPER, 'request'], module.encoded(payload) + b'\n')
                try:
                    result = module.decode_json(raw)
                except module.ControlError:
                    module.fail('feishu_configuration_failed', 'Native Feishu response unavailable')
                if code or result.get('ok') is not True:
                    if created:
                        registration.unlink(missing_ok=True)
                    error = result.get('code')
                    module.fail(error.lower() if error in ERRORS else 'feishu_configuration_failed', 'Feishu operation rejected')
                data = result.get('feishu')
                if (not isinstance(data, dict) or type(data.get('connected')) is not bool
                    or data.get('state') not in ('running', 'stopped', 'failed')
                    or (data.get('operationId') is not None and not re.fullmatch(r'[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}', str(data['operationId'])))
                    or (data.get('bindingVersion') is not None and (type(data['bindingVersion']) is not int or data['bindingVersion'] < 1))):
                    module.fail('feishu_configuration_failed', 'Invalid Feishu response')
                return {'user_id': req['user_id'], 'profile': req['profile'],
                        'feishu': {k: data.get(k) for k in ('operationId', 'bindingVersion', 'connected', 'state')}}
            except BaseException:
                if created:
                    registration.unlink(missing_ok=True)
                raise

    module.Controller = FeishuController
