"""Device policy wire contract. Never resolve a device path on the manager."""
import re
import unicodedata
from pathlib import PurePosixPath, PureWindowsPath

from .domain import fail, fields

BROWSE = 'permissions.browse'
SAFE_ACTIONS = ('system.info', 'disk.diagnose')
FILE_ACTIONS = ('fs.read', 'fs.list', 'fs.write')
BOUNDED_READS = (BROWSE, 'system.info', 'fs.read', 'fs.list')
# Darwin cannot fence a directory rename during file creation.
BOUNDED_ACTIONS = {
    'macos': BOUNDED_READS,
    'windows': (*BOUNDED_READS, 'fs.write'),
    'ubuntu': (*BOUNDED_READS, 'fs.write', 'disk.diagnose', 'browser.snapshot'),
}
FLOORS = {'ubuntu': (0, 5, 0), 'windows': (0, 10, 0), 'macos': (0, 8, 12)}
WINDOWS_DEVICE = re.compile(r'(CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|CLOCK\$|(?:COM|LPT)[0-9¹²³])', re.I)
MAX_REVISION = 2**53 - 1  # exactly representable by all protocol peers


def path_key(value, platform, *, roots=False):
    if roots and value == '':
        return ''
    try:
        valid = (isinstance(value, str) and 0 < len(value.encode()) <= 2048
                 and not any(unicodedata.category(ch) == 'Cc' for ch in value))
    except UnicodeError:
        valid = False
    if valid:
        if platform == 'windows':
            path = PureWindowsPath(value)
            # Check the wire spelling, not just the normalized pathlib parts:
            # normalization discards repeated separators, slash variants and ".".
            valid = (re.match(r'^[A-Za-z]:\\', value) and str(path) == value
                     and all(part == part.strip() and not re.search(r'[<>:"|?*]|[.]$|~[0-9]+', part)
                             and not WINDOWS_DEVICE.fullmatch(part.partition('.')[0].rstrip(' '))
                             for part in path.parts[1:]))
        else:
            path = PurePosixPath(value)
            valid = (not value.startswith('//') and str(path) == value
                     and all(part.strip() not in ('.', '..') for part in path.parts))
        if valid and path.is_absolute() and '..' not in path.parts:
            return path
    fail(400, 'DEVICE_PERMISSION_PATH', '请选择该电脑上的绝对路径，不支持上级路径或设备命名空间')


def policy_update(body, current, platform, configured):
    fields(body, ('noDeleteMove', 'protect', 'directories', 'revision'))
    revision = body.get('revision')
    if type(revision) is not int or not 1 <= revision <= MAX_REVISION:
        fail(400, 'DEVICE_PERMISSION_INVALID', '策略修订号无效')
    if revision != current['revision']:
        fail(409, 'DEVICE_PERMISSION_CONFLICT', '策略已被修改，请刷新后重试')
    rules = body.get('directories')
    if (type(body.get('noDeleteMove')) is not bool or type(body.get('protect')) is not bool
            or not isinstance(rules, list) or len(rules) > 128):
        fail(400, 'DEVICE_PERMISSION_INVALID', '请提交完整的权限策略，最多支持 128 个目录')
    seen = set()
    for rule in rules:
        fields(rule, ('path', 'access'))
        key = path_key(rule.get('path'), platform)
        if key in seen or rule.get('access') not in ('readonly', 'none'):
            fail(400, 'DEVICE_PERMISSION_INVALID', '目录重复或目录权限无效')
        seen.add(key)
    policy = {**body, 'revision': current['revision']}
    if policy != current or not configured:
        if policy['revision'] >= MAX_REVISION:
            fail(409, 'DEVICE_PERMISSION_CONFLICT', '修订号已达上限')
        policy['revision'] += 1
    return policy


def browse_result(value, platform):
    fields(value, ('directories', 'truncated'))
    if not isinstance(value.get('directories'), list) or type(value.get('truncated')) is not bool:
        fail(400, 'DEVICE_INVALID_RESULT', '目录浏览结果格式无效')
    for entry in value['directories']:
        fields(entry, ('name', 'path'))
        if not isinstance(entry.get('name'), str) or not entry['name'].strip() or any(ord(c) < 32 for c in entry['name']):
            fail(400, 'DEVICE_INVALID_RESULT', '目录名称无效')
        path_key(entry.get('path'), platform)


def protected(policy):
    return policy['noDeleteMove'] or policy['protect']


def applied(live, policy):
    return bool(live and live.permissions_capable and live.permissions_revision == policy['revision']
                and live.offered_revision == policy['revision'])


def requires_handshake(row, live=None):
    from .device_releases import version_tuple
    floor = FLOORS[row['platform']]
    return (row['permission_protocol_seen'] or (version_tuple(row['client_version']) or ()) >= floor
            or (live is not None and (version_tuple(live.version) or ()) >= floor))


def require_action(live, row, action, params):
    policy = row['permission_policy']
    if action == BROWSE and not live.permissions_capable:
        fail(409, 'DEVICE_PERMISSIONS_UNSUPPORTED', '此客户端不支持目录选择')
    if live.permissions_capable:
        if not applied(live, policy):
            fail(409, 'DEVICE_PERMISSIONS_PENDING', '请等待客户端确认当前权限策略')
        bounded = protected(policy) or live.unattended
        platform = row['platform']
        if bounded and action not in BOUNDED_ACTIONS[platform]:
            fail(403, 'DEVICE_PERMISSION_DENIED', '当前保护策略不允许此操作')
        rules = policy['directories'] if policy['protect'] else ()
        if action in FILE_ACTIONS and bounded and (platform != 'ubuntu' or rules):
            # Only a lexical first line of defense. Symlinks, the share root,
            # and directory listing redaction must be checked on the device.
            target = path_key(params['path'], row['platform'])
            for rule in rules:
                root = path_key(rule['path'], row['platform'])
                if target.is_relative_to(root) and (rule['access'] == 'none' or action == 'fs.write'):
                    fail(403, 'DEVICE_PERMISSION_DENIED', '目录不允许访问')
    elif requires_handshake(row, live):
        fail(409, 'DEVICE_PERMISSIONS_PENDING', '请用支持权限策略的客户端重新连接并确认策略')
    elif row['permission_configured'] and protected(policy) and action not in SAFE_ACTIONS:
        fail(409, 'DEVICE_PERMISSIONS_UNSUPPORTED', '旧客户端无法执行已保存的保护规则，请先升级客户端')


def network_allowed(live, row):
    # Public TCP carries opaque TLS, not enforceable file operations. Block
    # the device egress entirely when restricted. Platform egress is separate.
    policy = row['permission_policy']
    if live.permissions_capable:
        return applied(live, policy) and not protected(policy) and not live.unattended
    return not requires_handshake(row, live) and not (row['permission_configured'] and protected(policy))
