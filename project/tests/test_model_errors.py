import json

import pytest

from deployment.codex.model_errors import MAX_ERROR_BYTES, decode_error, error_code, public_error, retryable_error


@pytest.mark.parametrize('status,body,code', [
    (501, {'detail': '自动路由的任务续接尚未支持；private-secret'}, 'MODEL_CAPABILITY_UNSUPPORTED'),
    (409, {'detail': '自动优选未找到可关联的工具结果；private-secret'}, 'MODEL_CONTEXT_REQUIRED'),
    (503, {'error': {'code': 'continuation_not_supported', 'message': 'private-secret'}}, 'continuation_not_supported'),
    (502, {'detail': {'code': 'context_missing', 'message': 'private-secret'}}, 'context_missing'),
    (429, {'error': {'code': 'insufficient_quota'}}, 'insufficient_quota'),
    (401, {'error': {'code': 'private-secret'}}, 'MODEL_AUTH_REJECTED'),
    (422, {'code': ['private-secret']}, 'MODEL_REQUEST_REJECTED'),
    (501, '<html>private-secret</html>', 'MODEL_CAPABILITY_UNSUPPORTED'),
])
def test_safe_error_classification(status, body, code):
    assert error_code(status, body) == code
    assert not retryable_error(status, code)
    result = public_error(status, body)
    assert result['code'] == code
    assert 'private-secret' not in json.dumps(result)


@pytest.mark.parametrize('status', [408, 425, 429, 500, 502, 503, 504])
def test_transient_statuses_remain_retryable(status):
    assert retryable_error(status, error_code(status))


@pytest.mark.parametrize('status', [400, 401, 402, 403, 404, 409, 413, 422, 501, 505, 507])
def test_unknown_errors_only_retry_explicit_transient_statuses(status):
    assert not retryable_error(status, error_code(status, {'code': 'random-private-token'}))


def test_error_bodies_are_bounded_and_invalid_json_is_ignored():
    assert decode_error(b'x' * (MAX_ERROR_BYTES + 1)) is None
    assert decode_error(b'\xff') is None
    assert decode_error(b'{') is None
    assert decode_error(b'{"error":{"code":"context_missing"}}')['error']['code'] == 'context_missing'
