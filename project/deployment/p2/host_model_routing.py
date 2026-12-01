"""Per-owner bridge to platform model routing, preserving the existing egress gate."""
import hashlib
import hmac
import http.client
import json
import re
import time
import socket
import stat
from pathlib import Path

CONFIG = '/etc/happynewmah-model-proxy/platform-routing.json'
CODEX_MAX_OUTPUT_TOKENS = 65536
LEGACY_REQUEST_MAX_BYTES = 1024 * 1024
CODEX_REQUEST_MAX_BYTES = 16 * 1024 * 1024


def install(module):
    config = json.loads(module.trusted_file(CONFIG, 0o600))
    if set(config) != {'socket','key_file'} or config['socket'] not in {'/opt/HappyNewMah/.lion-home/.config/happynewmah/model-routing.sock', '/data/HappyNewMah/.lion-home/.config/happynewmah/model-routing.sock'}:
        raise ValueError('Invalid fixed platform bridge')
    key = module.trusted_file(config['key_file'],0o600,128).strip()
    if len(key)!=64: raise ValueError('Invalid bridge key')
    original_validate = module.validate_body
    original_body_limit = module.Handler.request_body_limit

    def request_body_limit(handler, target):
        if target == '/v1/responses':
            return CODEX_REQUEST_MAX_BYTES
        return original_body_limit(handler, target)

    module.Handler.request_body_limit = request_body_limit

    def client_tools(tools, depth=0):
        if not isinstance(tools, list) or depth > 4 or len(tools) > 128:
            raise ValueError('Invalid client tools')
        for tool in tools:
            if not isinstance(tool, dict):
                raise ValueError('Invalid client tool')
            kind = tool.get('type')
            if kind == 'namespace':
                client_tools(tool.get('tools'), depth + 1)
            elif kind == 'image_generation' and depth == 0:
                continue
            elif kind not in ('function', 'custom'):
                raise ValueError('Only client-executed tools permitted')

    def validate_body(data, path, model):
        if len(data) > CODEX_REQUEST_MAX_BYTES:
            raise ValueError('Request body too large')
        obj = module.strict_json(data)
        alias = obj.get('model') if isinstance(obj, dict) else None
        codex_alias = isinstance(alias, str) and re.fullmatch(r'hm-codex-[a-f0-9]{32}', alias) is not None
        if len(data) > LEGACY_REQUEST_MAX_BYTES and (path != '/v1/responses' or not codex_alias):
            raise ValueError('Large requests require a Codex Responses model')
        if isinstance(alias, str) and re.fullmatch(r'hm-(?:model|codex)-[a-f0-9]{32}', alias):
            model = alias
        if codex_alias and path == '/v1/responses':
            # New Codex versions group local agent functions into namespaces.
            # Validate every leaf; never enable upstream web/MCP/computer tools.
            tools = obj.get('tools', [])
            client_tools(tools)
            obj['tools'] = [tool for tool in tools if tool.get('type') == 'image_generation']
            # The legacy 8192 default truncates Codex's JSON tool arguments,
            # including reasoning tokens. Do not invent a limit for Codex;
            # preserve an explicit client budget within the admission bound.
            has_limit = 'max_output_tokens' in obj
            output_limit = obj.pop('max_output_tokens', None)
            if has_limit and output_limit is not None and (type(output_limit) is not int or not 1 <= output_limit <= CODEX_MAX_OUTPUT_TOKENS):
                raise ValueError('Invalid Codex output limit')
            validated = json.loads(original_validate(json.dumps(obj, allow_nan=False).encode(), path, model))
            validated.pop('max_output_tokens', None)
            if has_limit:
                validated['max_output_tokens'] = output_limit
            validated['tools'] = tools
            return json.dumps(validated, allow_nan=False, separators=(',', ':')).encode()
        return original_validate(data, path, model)
    module.validate_body = validate_body
    original_init = module.UnixServer.__init__

    class UnixHTTP(http.client.HTTPConnection):
        def connect(self):
            info = Path(config['socket']).lstat()
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != 3122 or stat.S_IMODE(info.st_mode) != 0o600:
                raise ValueError('Untrusted platform bridge socket')
            self.sock = socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
            self.sock.settimeout(self.timeout)
            self.sock.connect(config['socket'])

    class RoutingTransport(module.Transport):
        def __init__(self, legacy, owner):
            self.legacy, self.owner = legacy, owner
            self.config = legacy.config

        def __call__(self, method, path, body, *, deadline=None):
            deadline = deadline or module.UpstreamDeadline(self.config['upstream_timeout'])
            suffix = path[3:]
            raw = body or b''
            stamp = str(time.time_ns())
            message = '\n'.join((stamp,self.owner,method,suffix,hashlib.sha256(raw).hexdigest())).encode()
            signature = hmac.new(key,message,hashlib.sha256).hexdigest()
            conn = UnixHTTP('localhost',timeout=deadline.remaining())
            response = None
            try:
                conn.connect();deadline.track(conn.sock)
                conn.request('POST','/internal/model-route/'+self.owner+suffix,body=raw,
                             headers={'X-HM-Method':method,'X-HM-Timestamp':stamp,'X-HM-Signature':signature,
                                      'Content-Type':'application/json','Accept-Encoding':'identity'})
                response = conn.getresponse();deadline.remaining()
                if response.status==409 and response.getheader('X-HM-Model-Route')=='legacy':
                    response.close();conn.close()
                    return self.legacy(method,path,body,deadline=deadline)
                return module.UpstreamConnection(conn,response,deadline),response
            except BaseException:
                if response is not None:response.close()
                conn.close();deadline.close()
                raise

    def init(server, path, owner, token, config, quota, transport):
        original_init(server,path,owner,token,config,quota,RoutingTransport(transport,owner))
    module.UnixServer.__init__ = init
