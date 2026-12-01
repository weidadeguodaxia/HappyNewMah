"""Owner-bound extension management, independent from general internet access."""
import asyncio
import logging
import re

from .domain import audit, fail, fields, uid
from .runtime import owner_policy
from .runtime_client import RuntimeError as HostError
from deployment.extensions.contract import validate, repository, MAX_CHUNK, MAX_UPLOAD

CATALOG = [
    {'repository': 'Leonxlnx/taste-skill', 'title': 'Taste Skill', 'skills': ['design-taste-frontend'], 'description': '网站设计、开发与已有页面改版；完整检查流程需要 Node.js 与浏览器。'},
    {'repository': 'Leonxlnx/imagegen-skills', 'title': '界面图像设计', 'skills': ['imagegen-frontend-web', 'imagegen-frontend-mobile'], 'description': '网站与移动界面设计图指引；需要另行接入图像生成工具。'},
    {'repository': 'Leonxlnx/taste-skill-classics', 'title': 'Taste Classics', 'skills': ['high-end-visual-design', 'minimalist-ui', 'industrial-brutalist-ui', 'gpt-taste'], 'description': '四种设计风格，按名称主动指定时使用。'},
    {'repository': 'nextlevelbuilder/ui-ux-pro-max-skill', 'title': 'UI UX Pro Max', 'skills': ['ui-ux-pro-max'], 'description': '设计系统、配色、排版和交互参考，包含本地检索数据与脚本。'},
    {'repository': 'DietrichGebert/ponytail', 'title': 'Ponytail', 'skills': ['ponytail', 'ponytail-review', 'ponytail-audit', 'ponytail-debt', 'ponytail-gain', 'ponytail-help'], 'description': '简洁实现、代码复用与审查；仅安装 Skills，不启用插件 Hooks。'},
]
ERRORS = {
    'EXTENSIONS_REPAIR_BUSY': (409, '依赖正在处理中，请等待完成后再修改扩展'),
    'EXTENSIONS_CONFLICT': (409, '扩展列表已变化，请刷新后重试'),
    'EXTENSIONS_ALREADY_INSTALLED': (409, '此 Skill 已安装，请从已安装列表更新'),
    'EXTENSIONS_LOCAL_CHANGES': (409, '已安装文件有本地修改，请先保留修改再更新'),
    'EXTENSIONS_NOT_FOUND': (404, '未找到此 Skill'),
    'EXTENSIONS_INVALID_SOURCE': (400, '请输入公开 GitHub 仓库地址，分支或提交标识须有效'),
    'EXTENSIONS_INVALID_PATH': (400, 'Skill 路径无效'),
    'EXTENSIONS_INVALID_REQUEST': (400, '扩展请求字段无效'),
    'EXTENSIONS_INVALID_REVISION': (400, '请先刷新扩展列表'),
    'EXTENSIONS_INVALID_ID': (400, 'Skill 标识无效'),
    'EXTENSIONS_PACKAGE_TOO_LARGE': (413, '安装包超出大小限制'),
    'EXTENSIONS_TOO_MANY_SKILLS': (400, '仓库包含太多 Skills，请选择更小的来源'),
    'EXTENSIONS_UNSAFE_ARCHIVE': (400, '安装包包含不支持的链接或特殊文件'),
    'EXTENSIONS_INVALID_ARCHIVE': (400, '无法读取 ZIP 安装包'),
    'EXTENSIONS_INVALID_SKILL': (400, 'SKILL.md 缺少有效的名称或说明'),
    'EXTENSIONS_SKILL_NOT_FOUND': (404, '所选路径中没有有效的 SKILL.md'),
    'EXTENSIONS_INTEGRITY_FAILED': (409, '安装包校验不一致，请重新预览'),
    'EXTENSIONS_PACKAGE_UNAVAILABLE': (409, '安装材料尚未准备好，请先预览仓库再安装'),
    'EXTENSIONS_DEFAULTS_UNAVAILABLE': (503, '默认套件尚未准备好，请稍后重试'),
    'EXTENSIONS_INVALID_UPLOAD': (400, '上传标识或分块无效，请重新上传'),
    'EXTENSIONS_UPLOAD_CONFLICT': (409, '上传进度不一致，请重新上传'),
    'EXTENSIONS_UPLOAD_QUOTA': (413, '临时上传空间已满，请稍后重试'),
    'EXTENSIONS_PATH_CONFLICT': (409, '安装位置已存在文件，请先核对'),
    'EXTENSIONS_UNSAFE_PATH': (409, '扩展管理目录已被修改，请核对后重试'),
}


def error(code):
    code = code.removeprefix('HOST_')
    status, message = ERRORS.get(code, (503, '扩展操作暂未完成，请刷新核对实际状态后重试'))
    fail(status, code, message)


async def allowed(db, actor, owner, write=False):
    from .network import authorize_extensions, policy
    owner = uid(owner)
    if write:
        return await authorize_extensions(db, actor, owner)
    async with db.transaction() as c:
        current = await owner_policy(c, str(actor['id']))
        if current['status'] != 'active' or str(actor['id']) != owner and current['role'] != 'admin':
            fail(403, 'PERMISSION_DENIED', '仅可查看本人扩展')
        target = await owner_policy(c, owner)
        if not target:
            fail(404, 'NOT_FOUND', '未找到用户')
    return await policy(db, owner)


async def call(runtime, owner, value):
    try:
        validate(value)
    except (ValueError, TypeError) as exc:
        error(str(exc))
    try:
        result = await runtime.call({'op': 'extensions', 'user_id': owner, 'extension': value})
    except HostError as exc:
        error(exc.code)
    if result.get('user_id') != owner or not isinstance(result.get('extensions'), dict):
        fail(503, 'EXTENSIONS_INVALID_RESPONSE', '扩展状态暂时无法核验')
    return result['extensions']


async def handle(db, runtime, actor, owner, method, suffix, body):
    """app authenticates session, same-origin and CSRF before calling this."""
    owner = uid(owner)
    method = method.upper()
    writable = method != 'GET'
    policy = await allowed(db, actor, owner, write=writable)
    if method == 'GET' and suffix in ('', '/'):
        result = await call(runtime, owner, {'action': 'list'})
        await allowed(db, actor, owner)
        return {**result, 'catalog': CATALOG, 'canManage': str(actor['id']) == owner and policy['active'] and policy['installExtensions'],
                'maxUploadBytes': MAX_UPLOAD, 'uploadChunkBytes': MAX_CHUNK}
    match = re.fullmatch(r'/([a-f0-9]{20})(/readme|/update)?', suffix)
    if method == 'GET' and match and match[2] == '/readme':
        result = await call(runtime, owner, {'action': 'readme', 'id': match[1]})
        await allowed(db, actor, owner)
        return result
    if method == 'POST' and suffix == '/preview':
        fields(body, ['repository', 'ref', 'path'])
        try:
            repo = repository(body.get('repository'))
        except ValueError as exc:
            error(str(exc))
        value = {'action': 'preview', 'repository': repo, **{k: body[k] for k in ('ref', 'path') if k in body and body[k]}}
        result = await call(runtime, owner, value)
        await allowed(db, actor, owner, write=True)
        return result
    if method == 'POST' and suffix == '/resolve-dependencies':
        fields(body, [])
        value = {'action': 'resolve_dependencies'}
    elif method == 'POST' and suffix == '/install':
        fields(body, ['repository', 'commit', 'paths', 'expectedRevision', 'archiveSha256'])
        try:
            body = {**body, 'repository': repository(body.get('repository'))}
        except ValueError as exc:
            error(str(exc))
        value = {'action': 'install', **body}
    elif method == 'POST' and suffix == '/defaults':
        fields(body, ['expectedRevision'])
        value = {'action': 'defaults', **body}
    elif method == 'POST' and suffix == '/upload':
        fields(body, ['uploadId', 'offset', 'data', 'final'])
        value = {'action': 'upload', **body}
    elif method == 'POST' and suffix in ('/upload-preview', '/upload-install'):
        fields(body, ['uploadId'] if suffix == '/upload-preview' else ['uploadId', 'paths', 'expectedRevision'])
        value = {'action': 'upload_preview' if suffix == '/upload-preview' else 'upload_install', **body}
    elif match and method == 'PATCH' and not match[2]:
        fields(body, ['enabled', 'expectedRevision'])
        value = {'action': 'toggle', 'id': match[1], **body}
    elif match and method == 'DELETE' and not match[2]:
        fields(body, ['expectedRevision'])
        value = {'action': 'uninstall', 'id': match[1], **body}
    elif match and method == 'POST' and match[2] == '/update':
        fields(body, ['expectedRevision'])
        if not isinstance(body.get('expectedRevision'), str):
            error('EXTENSIONS_INVALID_REVISION')
        current = await call(runtime, owner, {'action': 'list'})
        if body['expectedRevision'] != current.get('revision'):
            error('EXTENSIONS_CONFLICT')
        installed = next((i for i in current.get('installed', []) if i['id'] == match[1]), None)
        if not installed:
            error('EXTENSIONS_NOT_FOUND')
        if installed['repository'].startswith('upload/'):
            fail(400, 'EXTENSIONS_UPLOAD_UPDATE', '上传的 Skill 请重新上传新版 ZIP')
        preview = await call(runtime, owner, {'action': 'preview', 'repository': installed['repository']})
        await allowed(db, actor, owner, write=True)
        value = {'action': 'install', 'repository': installed['repository'], 'commit': preview['commit'],
                 'archiveSha256': preview['archiveSha256'], 'paths': [installed['sourcePath']], 'expectedRevision': body['expectedRevision']}
    else:
        fail(405, 'METHOD_NOT_ALLOWED', '扩展请求方法不支持')
    # Authorization is checked again immediately before every tenant mutation.
    await allowed(db, actor, owner, write=True)
    result = await call(runtime, owner, value)
    if value['action'] not in ('upload', 'upload_preview'):
        async with db.transaction() as c:
            await audit(c, actor['id'], 'codex.extensions.' + value['action'], owner,
                        {k: value[k] for k in ('id', 'repository', 'commit', 'paths', 'enabled') if k in value})
    return result


async def initialize_defaults(db, runtime, owner, new_environment=False):
    """Called only when a new registry was created, never for retained users."""
    if not new_environment:
        return False
    from .network import policy
    current = await policy(db, owner)
    if not current['active'] or not current['installExtensions']:
        return False
    try:
        result = await runtime.call({'op': 'extensions', 'user_id': owner, 'extension': {'action': 'bootstrap'}})
        if result.get('user_id') != owner or not isinstance(result.get('extensions'), dict):
            raise HostError('INVALID_RUNTIME_RESPONSE')
        return bool(result['extensions'].get('defaultsInitialized'))
    except HostError:
        logging.getLogger('happynewmah').warning('Default Codex extension initialization incomplete for %s', owner)
        return False
