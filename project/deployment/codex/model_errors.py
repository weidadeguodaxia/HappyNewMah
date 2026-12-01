"""Shared, bounded public model errors; never forward arbitrary vendor text."""
import json

MAX_ERROR_BYTES = 65536
MESSAGES = {
    'MODEL_CAPABILITY_UNSUPPORTED': '模型服务不支持本次请求的能力，请改用明确模型或受支持的请求方式；本次未自动重试。',
    'MODEL_CONTEXT_REQUIRED': '模型服务缺少续接所需的上下文，请核对历史并补充完整上下文或重新开始任务；本次未自动重试。',
    'MODEL_REQUEST_REJECTED': '模型服务拒绝本次请求，请检查输入和所选模型是否兼容；本次未自动重试。',
    'MODEL_AUTH_REJECTED': '模型服务认证或授权失败，请检查 API Key 和模型权限；本次未自动重试。',
    'MODEL_QUOTA_EXCEEDED': '模型服务额度不足，请检查账户余额或额度；本次未自动重试。',
    'MODEL_UPSTREAM_UNAVAILABLE': '模型连接中断或服务暂不可用，请稍后再试。',
}
ALIASES = {
    'capability_not_supported': 'MODEL_CAPABILITY_UNSUPPORTED',
    'unsupported_capability': 'MODEL_CAPABILITY_UNSUPPORTED',
    'continuation_not_supported': 'MODEL_CAPABILITY_UNSUPPORTED',
    'unsupported_continuation': 'MODEL_CAPABILITY_UNSUPPORTED',
    'task_continuation_not_supported': 'MODEL_CAPABILITY_UNSUPPORTED',
    'continuation_unsupported': 'MODEL_CAPABILITY_UNSUPPORTED',
    'context_required': 'MODEL_CONTEXT_REQUIRED',
    'context_missing': 'MODEL_CONTEXT_REQUIRED',
    'missing_context': 'MODEL_CONTEXT_REQUIRED',
    'continuation_context_missing': 'MODEL_CONTEXT_REQUIRED',
    'continuation_not_found': 'MODEL_CONTEXT_REQUIRED',
    'insufficient_quota': 'MODEL_QUOTA_EXCEEDED',
    'insufficient_balance': 'MODEL_QUOTA_EXCEEDED',
}
SAFE_ERRORS = dict(MESSAGES)
for alias, category in ALIASES.items():
    SAFE_ERRORS[alias] = SAFE_ERRORS[alias.upper()] = MESSAGES[category]


def decode_error(raw):
    if len(raw) > MAX_ERROR_BYTES:
        return None
    try:
        return json.loads(raw)
    except (ValueError, UnicodeError):
        return None


def error_code(status, value=None):
    if isinstance(value, dict):
        for error in (value.get('error'), value.get('detail'), value):
            if isinstance(error, dict):
                code = error.get('code')
                if isinstance(code, str) and code in SAFE_ERRORS:
                    return code
        detail = value.get('detail')
        if isinstance(detail, str):
            if any(marker in detail for marker in ('自动路由的任务续接尚未支持', '当前仅支持无状态 Responses',
                    '后台 Responses 尚未支持', '尚未支持按 Last-Event-ID')):
                return 'MODEL_CAPABILITY_UNSUPPORTED'
            if '自动优选未找到可关联的工具结果' in detail:
                return 'MODEL_CONTEXT_REQUIRED'
    if status in (501, 505):
        return 'MODEL_CAPABILITY_UNSUPPORTED'
    if status in (401, 403):
        return 'MODEL_AUTH_REJECTED'
    if status == 402:
        return 'MODEL_QUOTA_EXCEEDED'
    if status in (408, 425, 429, 500, 502, 503, 504):
        return 'MODEL_UPSTREAM_UNAVAILABLE'
    return 'MODEL_REQUEST_REJECTED'


def retryable_error(status, code):
    category = ALIASES.get(code.lower(), code)
    return category == 'MODEL_UPSTREAM_UNAVAILABLE' and status in (408, 425, 429, 500, 502, 503, 504)


def public_error(status, value=None):
    code = error_code(status, value)
    return {'code': code, 'message': SAFE_ERRORS[code]}
