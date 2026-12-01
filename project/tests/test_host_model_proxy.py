import importlib.util
import json
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('controller_model_proxy_test', ROOT/'deployment/p2/host_model_proxy.baseline.py')
proxy = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(proxy)


def validate(tools, path='/v1/responses', **options):
    return json.loads(proxy.validate_body(json.dumps(dict(model='applied-model', tools=tools, **options)).encode(), path, 'applied-model'))


@pytest.mark.parametrize('tool', [
    {'type': 'image_generation'},
    {'type': 'image_generation', 'size': '1024x1024', 'quality': 'low', 'output_format': 'png'},
    {'type': 'image_generation', 'background': 'transparent', 'moderation': 'auto',
     'input_fidelity': 'high', 'output_compression': 100, 'partial_images': 3},
])
def test_responses_allow_only_explicit_native_image_fields(tool):
    result = validate([tool], tool_choice={'type': 'image_generation'})
    assert result['tools'] == [tool]
    assert result['model'] == 'applied-model' and result['max_output_tokens'] == 8192


@pytest.mark.parametrize('path', ['/v1/responses', '/v1/chat/completions'])
@pytest.mark.parametrize('kind', ['function', 'custom'])
def test_existing_client_tools_are_preserved(path, kind):
    tool = {'type': kind, 'name': 'local-tool'}
    assert validate([tool], path, tool_choice={'type': kind, 'name': 'local-tool'})['tools'] == [tool]


def test_chat_completions_cannot_use_native_image_generation():
    with pytest.raises(ValueError):
        validate([{'type': 'image_generation'}], '/v1/chat/completions')


@pytest.mark.parametrize('kind', ['mcp', 'web_search', 'web_search_preview', 'computer_use_preview',
                                 'file_search', 'code_interpreter', 'shell', 'unknown'])
@pytest.mark.parametrize('path', ['/v1/responses', '/v1/chat/completions'])
def test_other_remote_tools_remain_denied(kind, path):
    with pytest.raises(ValueError):
        validate([{'type': kind}], path)
    with pytest.raises(ValueError):
        validate([], path, tool_choice={'type': kind})


@pytest.mark.parametrize('options', [
    {'server_url': 'https://attacker.invalid'}, {'model': 'another-model'}, {'headers': {'Authorization': 'secret'}},
    {'tools': [{'type': 'mcp'}]}, {'size': '256x256'}, {'size': {}}, {'quality': True},
    {'output_format': 'url'}, {'background': []}, {'moderation': 'disabled'},
    {'input_fidelity': 'auto'}, {'output_compression': -1}, {'output_compression': 101},
    {'output_compression': True}, {'partial_images': 4}, {'partial_images': False}, {'partial_images': 1.0},
])
def test_image_options_reject_unknown_fields_and_invalid_values(options):
    with pytest.raises(ValueError):
        validate([{'type': 'image_generation', **options}])


@pytest.mark.parametrize('tools', [None, {}, ['image_generation'], [None]])
def test_invalid_tool_shapes_are_denied(tools):
    with pytest.raises(ValueError):
        validate(tools)


def test_legacy_implicit_native_choice_remains_compatible():
    result = validate([], tool_choice={'type': 'image_generation'})
    assert result['tools'] == [] and result['tool_choice'] == {'type': 'image_generation'}


def test_native_choice_rejects_extra_fields():
    with pytest.raises(ValueError):
        validate([{'type': 'image_generation'}], tool_choice={'type': 'image_generation', 'server_url': 'https://attacker.invalid'})


def test_model_and_output_limits_are_still_enforced():
    with pytest.raises(ValueError, match='model not permitted'):
        proxy.validate_body(b'{"model":"other","tools":[{"type":"image_generation"}]}', '/v1/responses', 'applied-model')
    with pytest.raises(ValueError, match='invalid output limit'):
        validate([{'type': 'image_generation'}], max_output_tokens=8193)


@pytest.fixture
def routed_proxy(monkeypatch):
    spec = importlib.util.spec_from_file_location('routed_image_proxy_test', ROOT / 'deployment/p2/host_model_proxy.baseline.py')
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    routing_spec = importlib.util.spec_from_file_location('image_routing_test', ROOT / 'deployment/p2/host_model_routing.py')
    routing = importlib.util.module_from_spec(routing_spec)
    routing_spec.loader.exec_module(routing)
    configuration = json.dumps({'socket': '/data/HappyNewMah/.lion-home/.config/happynewmah/model-routing.sock', 'key_file': '/key'})
    monkeypatch.setattr(result, 'trusted_file', lambda path, *args: b'a' * 64 if path == '/key' else configuration)
    routing.install(result)
    return result


def test_routed_codex_allows_native_image_and_local_namespaces(routed_proxy):
    alias = 'hm-codex-' + 'a' * 32
    tools = [{'type': 'image_generation', 'quality': 'low'},
             {'type': 'namespace', 'name': 'local', 'tools': [{'type': 'function', 'name': 'shell'}]}]
    payload = {'model': alias, 'tools': tools, 'tool_choice': {'type': 'image_generation'}, 'max_output_tokens': 1024}
    result = json.loads(routed_proxy.validate_body(json.dumps(payload).encode(), '/v1/responses', 'other'))
    assert result['tools'] == tools and result['model'] == alias and result['max_output_tokens'] == 1024


@pytest.mark.parametrize('tools', [
    [{'type': 'image_generation', 'server_url': 'https://attacker.invalid'}],
    [{'type': 'image_generation', 'quality': True}],
    [{'type': 'namespace', 'tools': [{'type': 'image_generation'}]}],
    [{'type': 'namespace', 'tools': [{'type': 'mcp'}]}],
    [{'type': 'web_search'}],
])
def test_routed_native_images_do_not_bypass_tool_restrictions(routed_proxy, tools):
    payload = {'model': 'hm-codex-' + 'a' * 32, 'tools': tools}
    with pytest.raises(ValueError):
        routed_proxy.validate_body(json.dumps(payload).encode(), '/v1/responses', 'other')
