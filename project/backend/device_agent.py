"""Signed owner-only access to devices from the existing isolated Agent host."""
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import stat
import time

from .domain import DomainError, fail, uid
from . import site_agent, sites

MAX_BODY = 17408
ACTIONS = {
    'whoami': (set(), set()), 'list': (set(), set()),
    'task': ({'deviceId', 'requestId', 'action', 'params'}, set()),
    'tasks': ({'deviceId'}, set()),
    'status': ({'deviceId', 'taskId'}, set()),
    'cancel': ({'deviceId', 'taskId'}, set()),
    'file.meta': ({'transferId'}, set()),
    'file.read': ({'transferId', 'offset', 'length'}, set()),
}


def bridge_key():
    path = Path(os.getenv('HM_DEVICE_AGENT_BRIDGE_KEY_FILE', '/home/lion/.config/happynewmah/device-agent-bridge.key'))
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(descriptor, 'rb') as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
                raise ValueError()
            key = handle.read(129).strip()
        if not re.fullmatch(rb'[a-f0-9]{64}', key):
            raise ValueError()
        return key
    except (OSError, ValueError):
        fail(503, 'DEVICE_AGENT_UNAVAILABLE', '电脑操作工具入口尚未配置')


def signature(key, stamp, owner, raw):
    message = '\n'.join(('hnm-device-agent-v1', stamp, owner, hashlib.sha256(raw).hexdigest())).encode()
    return hmac.new(key, message, hashlib.sha256).hexdigest()


class Bridge:
    def __init__(self):
        self.seen = {}

    def verify(self, owner, stamp, supplied, raw):
        if (not isinstance(stamp, str) or not re.fullmatch('[0-9]{19}', stamp)
                or abs(time.time_ns() - int(stamp)) > 30_000_000_000
                or not isinstance(supplied, str) or not re.fullmatch('[a-f0-9]{64}', supplied)):
            fail(401, 'DEVICE_AGENT_SIGNATURE_INVALID', '电脑工具签名无效')
        expected = signature(bridge_key(), stamp, owner, raw)
        if not hmac.compare_digest(supplied, expected):
            fail(401, 'DEVICE_AGENT_SIGNATURE_INVALID', '电脑工具签名无效')
        now = time.monotonic()
        for value, created in list(self.seen.items()):
            if now - created > 60:
                self.seen.pop(value, None)
        if expected in self.seen:
            fail(401, 'DEVICE_AGENT_REPLAY_REJECTED', '电脑工具请求已经使用')
        if len(self.seen) >= 4096:
            fail(503, 'DEVICE_AGENT_BUSY', '电脑工具入口繁忙，请稍后重试')
        self.seen[expected] = now


def envelope(raw):
    try:
        value = json.loads(raw, object_pairs_hook=site_agent.unique_object,
                           parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        if not isinstance(value, dict) or set(value) != {'instance', 'containerId', 'request'}:
            raise ValueError()
        if uid(value['instance']) != value['instance'] or not re.fullmatch('[a-f0-9]{64}', value['containerId']):
            raise ValueError()
        request = value['request']
        if not isinstance(request, dict) or set(request) != {'action', 'params'}:
            raise ValueError()
        action, params = request['action'], request['params']
        if not isinstance(action, str) or action not in ACTIONS or not isinstance(params, dict):
            raise ValueError()
        required, optional = ACTIONS[action]
        if required - set(params) or set(params) - required - optional:
            raise ValueError()
        return value
    except (ValueError, TypeError, KeyError, DomainError, UnicodeError, RecursionError):
        fail(400, 'DEVICE_AGENT_INVALID_REQUEST', '电脑工具请求格式无效')


async def handle(db, runtime, devices, owner, raw, disconnected=None):
    import base64
    from .device_files import FileService, OWNER_READ_SIZE
    value = envelope(raw)
    # The host broker checked kernel peer credentials, immutable container ID,
    # registry instance and the read-only client mount before signing this.
    actor = await site_agent.principal(db, owner, value['instance'], disconnected)
    action, params = value['request']['action'], value['request']['params']
    async with db.transaction() as connection:
        await sites.current_actor(connection, actor)
    if action == 'whoami':
        result = {'ownerId': str(actor['id']), 'instance': value['instance']}
    elif action == 'list':
        result = await devices.list_devices(actor)
    elif action == 'task':
        result = await devices.create_task(actor, uid(params['deviceId']),
                                          {key: params[key] for key in ('requestId', 'action', 'params')})
    elif action == 'tasks':
        result = await devices.list_tasks(actor, uid(params['deviceId']), assistant=True)
        # Fifty full task parameters/results can exceed the bounded host bridge.
        # Keep history as summaries; status returns one complete task on demand.
        result = {'tasks': [{**task, 'params': None, 'result': None, 'summary': True,
                             'error': task['error'][:256] if task['error'] is not None else None}
                            for task in result['tasks']]}
    elif action == 'status':
        result = await devices.get_task(actor, uid(params['deviceId']), uid(params['taskId']), assistant=True)
    elif action == 'cancel':
        result = await devices.cancel_task(actor, uid(params['deviceId']), uid(params['taskId']), assistant=True)
    else:
        files = FileService(db)
        identity = uid(params['transferId'])
        if action == 'file.meta':
            result = {'transfer': await files.owner_metadata(actor['id'], identity), 'readChunkSize': OWNER_READ_SIZE}
        else:
            offset, length = params['offset'], params['length']
            if type(offset) is not int or offset < 0 or type(length) is not int or not 1 <= length <= OWNER_READ_SIZE:
                fail(400, 'DEVICE_AGENT_INVALID_REQUEST', '文件读取范围无效')
            data = await files.owner_read(actor['id'], identity, offset, length)
            result = {'offset': offset, 'size': len(data), 'data': base64.b64encode(data).decode()}
    async with db.transaction() as connection:
        await sites.current_actor(connection, actor)
    return result
