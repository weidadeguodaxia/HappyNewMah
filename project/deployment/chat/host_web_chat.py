"""Ownership-checked short operations; never hold the global registry lock for a turn."""
import json
import re
from chat_contract import validate


def install(module):
    class WebChatController(module.Controller):
        def validate_request(self, request):
            if not isinstance(request, dict) or request.get('op') != 'web_chat':
                return super().validate_request(request)
            if set(request) != {'op', 'user_id', 'profile', 'chat'}:
                module.fail('invalid_request', 'Invalid chat request')
            module.canonical_uuid(request['user_id'])
            if not isinstance(request['profile'], str) or not re.fullmatch(r'default|p-[a-f0-9]{32}', request['profile']):
                module.fail('invalid_request', 'Invalid chat profile')
            try:
                validate(request['chat'])
            except (ValueError, TypeError):
                module.fail('invalid_request', 'Invalid chat operation')
            return request

        def dispatch(self, req):
            if req['op'] != 'web_chat':
                return super().dispatch(req)
            rec = self.load(req['user_id'])
            if rec['state'] != 'ready' or req['profile'] not in rec['profiles']:
                module.fail('not_ready', 'Profile unavailable')
            self.owned(rec, 'volume')
            if not self.owned(rec, 'container').get('State', {}).get('Running'):
                module.fail('not_running', 'Container is stopped')
            code, raw, _ = self.docker.run(['exec', '-i', '--user', '10000:10000', rec['container_id'],
                module.PYTHON, '-I', '-B', '/usr/local/lib/happynewmah/runtime_web_chat.py'],
                json.dumps({'profile': req['profile'], 'chat': req['chat']}, ensure_ascii=False, allow_nan=False).encode())
            try:
                value = json.loads(raw)
                if code or not isinstance(value, dict) or type(value.get('ok')) is not bool:
                    raise ValueError()
            except (ValueError, UnicodeError):
                module.fail('chat_unavailable', 'Chat bridge unavailable')
            return {'user_id': req['user_id'], 'profile': req['profile'], 'chat': value}
    module.Controller = WebChatController
