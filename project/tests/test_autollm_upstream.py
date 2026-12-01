import json
import pytest
from backend import autollm_upstream as al


@pytest.fixture
def transport(monkeypatch):
    queue, sent = [], []
    monkeypatch.setenv('auto_llm_token', 'integration-test-only')

    def request(base, bearer, method, path, body):
        sent.append((base, bearer, method, path, json.loads(body) if body else None))
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(al, 'request_json', request)
    return queue, sent


@pytest.mark.asyncio
async def test_narrow_grant_and_separate_credentials(transport):
    queue, sent = transport
    queue.extend([
        (200, {'providers': [{'id': 'other', 'name': 'Other'}, {'id': 'a', 'name': 'x-api'}]}),
        (200, {'policies': [{'id': 'p', 'name': '开发策略'}]}),
        (201, {'virtual_key': {'id': 'k', 'name': 'hnm-owner', 'enabled': False}, 'api_key': 'virtual-test-only'}),
        (200, {'virtual_key': {'id': 'k', 'enabled': True}}),
        (200, {'data': [{'id': v, 'endpoint': 'private'} for v in ('Astra', '自动优选', 'Sol', 'Terra', 'Luna', 'Astra', 'invalid id')]}),
    ])
    provider, policy = await al.options()
    key, secret = await al.create_key('hnm-owner', provider, policy)
    await al.set_enabled(key, True)
    assert await al.validate_key(secret) == ['自动优选', 'Astra', 'Sol', 'Terra', 'Luna']
    assert [r[3] for r in sent] == ['/virtual-key-options', '/virtual-key-options?provider_ids=a',
                                      '/virtual-keys', '/virtual-keys/k', '/models']
    assert sent[2][4] == {'name': 'hnm-owner', 'provider_ids': ['a'], 'enabled': False,
                          'auto_enabled': True, 'policy_id': 'p'}
    assert {r[:2] for r in sent[:-1]} == {('https://auto-llm.151051.xyz/api/integration', 'integration-test-only')}
    assert sent[-1][:2] == ('https://auto-llm.151051.xyz/v1', 'virtual-test-only')


@pytest.mark.asyncio
@pytest.mark.parametrize('providers,policies,calls', [
    ([], [], 1),
    ([{'id':'a','name':'x-api'}, {'id':'b','name':'x-api'}], [], 1),
    ([{'id':'a','name':'x-api'}], [{'id':'p','name':'其他策略'}], 2),
])
async def test_ambiguous_grants_never_widen_or_write(transport, providers, policies, calls):
    queue, sent = transport
    queue.extend([(200, {'providers': providers}), (200, {'policies':policies})])
    with pytest.raises(al.UpstreamError) as e:
        await al.options()
    assert e.value.code == 'AUTOLLM_GRANT_UNAVAILABLE'
    assert len(sent) == calls and all(item[2] == 'GET' for item in sent)


@pytest.mark.asyncio
async def test_quota_and_usage_project_own_identity_only(transport):
    queue, sent = transport
    key = {'id':'key-a', 'name':'hidden-name', 'endpoint':'https://upstream.private'}
    window = {'used_usd':'0.000000000000000001', 'limit_usd':'20', 'remaining_usd':'19.999999999999999999',
              'expires_at':None, 'private':'hidden'}
    quota = {'virtual_key':key, 'key_id':'key-a', 'enabled':False, 'currency':'USD', 'plan_id':None,
             'effective_plan':{'name':'默认套餐', 'policy':'hidden'}, 'windows':{'5h':window, '7d':window},
             'pending_count':1, 'inflight_count':3}
    stats = {'virtual_key':key, 'start':1, 'end':2, 'retention_days':0,
             'stats':{'total':2, 'errors':1, 'unpriced':1, 'unknown_usage':1, 'output_tokens':6,
                      'input_tokens':None, 'reasoning_tokens':1, 'cached_tokens':None, 'cost_usd':None}}
    queue.extend([(200,quota), (200,stats), (200,dict(stats, stats=dict(stats['stats'], input_tokens=5, cost_usd=0)))])
    q = await al.quota('key-a')
    assert q == {'planName':'默认套餐', 'followsDefault':True, 'enforced':False, 'currency':'USD',
                 'windows':{p:{'usedUsd':'0.000000000000000001', 'limitUsd':'20',
                               'remainingUsd':'19.999999999999999999', 'expiresAt':None} for p in ('5h','7d')},
                 'pendingCount':1, 'inflightCount':3}
    u = await al.usage('key-a', 1, 2)
    assert u == {'start':1, 'end':2, 'retentionDays':0, 'requests':2, 'errors':1, 'unpricedRequests':1,
                 'unknownUsageRequests':1, 'inputTokens':None, 'outputTokens':6, 'reasoningTokens':1,
                 'cachedTokens':None, 'totalTokens':None, 'estimatedCostUsd':None}
    known = await al.usage('key-a', 1, 2)
    assert known['totalTokens'] == 11 and known['estimatedCostUsd'] == '0'
    assert sent[0][4] == {'key_id':'key-a'} and sent[1][4] == {'key_id':'key-a', 'start':1, 'end':2}
    queue.extend([(200,dict(quota, virtual_key={'id':'another-key'})), (200,dict(stats, virtual_key={'id':'another-key'}))])
    for operation in (al.quota, al.usage):
        with pytest.raises(al.UpstreamError):
            await operation('key-a')


@pytest.mark.asyncio
@pytest.mark.parametrize('result,uncertain', [
    (TimeoutError('sensitive transport text'),True), ((503,{'detail':'sensitive'}),True),
    ((422,{'detail':'sensitive'}),False), ((403,{'detail':'sensitive'}),False),
    ((201,{'virtual_key':{'name':'wrong'}, 'api_key':'sensitive'}), True),
])
async def test_failed_creation_not_retried_and_errors_private(transport, result, uncertain):
    queue, sent = transport
    queue.append(result)
    with pytest.raises(al.UpstreamError) as e:
        await al.create_key('hnm-user','vendor','policy')
    assert len(sent) == 1 and e.value.uncertain == uncertain
    assert 'sensitive' not in str(e.value) and 'integration-test-only' not in str(e.value)


@pytest.mark.asyncio
async def test_reset_checks_single_subject(transport):
    queue, sent = transport
    queue.extend([(200,{'key_id':'key-a', 'period':'5h', 'count':1}), (200,{'key_id':'key-b','period':'all','count':1})])
    await al.reset_quota('key-a','5h','用户申请')
    assert sent[0][2:] == ('POST','/quota/reset', {'key_id':'key-a', 'period':'5h','reason':'用户申请','confirm':True})
    with pytest.raises(al.UpstreamError) as e:
        await al.reset_quota('key-a','all','用户申请')
    assert e.value.uncertain
    with pytest.raises(al.UpstreamError):
        await al.reset_quota('key-a','all',' ')
    assert len(sent) == 2


@pytest.mark.asyncio
async def test_exact_reconciliation_and_catalog_validation(transport):
    queue, sent = transport
    queue.extend([(200,{'virtual_keys':[{'id':'b', 'name':'hnm-user-2', 'enabled':True},
                                        {'id':'a', 'name':'hnm-user', 'enabled':False}]}),
                  (200,{'data':[{'id':'somethingElse'}]})])
    assert await al.find_keys('hnm-user') == [('a',False)]
    with pytest.raises(al.UpstreamError):
        await al.validate_key('business-test')
    assert sent[-1][1:] == ('business-test','GET','/models',None)
    with pytest.raises(al.UpstreamError):
        await al.validate_key(None)
    assert len(sent) == 2


def test_token_file_rejects_links_and_insecure_modes(tmp_path, monkeypatch):
    monkeypatch.delenv('auto_llm_token', raising=False)
    path = tmp_path/'credential'
    path.write_text('file-test-only\n')
    path.chmod(0o600)
    monkeypatch.setenv('HNM_AUTOLLM_TOKEN_FILE',str(path))
    assert al._token() == 'file-test-only'
    path.chmod(0o644)
    with pytest.raises(al.UpstreamError, match='尚未就绪'):
        al._token()
    path.chmod(0o600)
    link = tmp_path/'link'
    link.symlink_to(path)
    monkeypatch.setenv('HNM_AUTOLLM_TOKEN_FILE',str(link))
    with pytest.raises(al.UpstreamError):
        al._token()
    link.unlink()
    link.symlink_to(tmp_path)
    monkeypatch.setenv('HNM_AUTOLLM_TOKEN_FILE',str(link/'credential'))
    with pytest.raises(al.UpstreamError):
        al._token()

async def test_rename_only_bound_id_even_when_names_collide(transport):
    queue,sent=transport
    queue.extend([(200,{'virtual_keys':[{'id':'other','name':'同名','enabled':False},
                                       {'id':'bound','name':'同名','enabled':True}]}),
                  (200,{'virtual_key':{'id':'bound','name':'新显示名'}})])
    assert await al.key_metadata('bound') == ('同名',True)
    await al.set_name('bound','新显示名')
    assert sent[-1][2:] == ('PATCH','/virtual-keys/bound',{'name':'新显示名'})
