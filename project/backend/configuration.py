"""Safe configuration projections and short-transaction, live authorized reads."""
import re
from .domain import fail, fields, owned_profile, audit, uid
from .runtime_client import RuntimeError


def validate_patch(body):
    fields(body, ['expectedRevision', 'maxTokens', 'modelSelection'])
    if not isinstance(body.get('expectedRevision'), str) or not re.fullmatch(r'[a-f0-9]{64}', body['expectedRevision']):
        fail(400, 'INVALID_CONFIGURATION_REVISION', '配置版本无效，请重新读取配置')
    if type(body.get('maxTokens')) is not int or not 1 <= body['maxTokens'] <= 65536:
        fail(400, 'INVALID_MAX_TOKENS', '最大输出 Token 须为 1—65536 的整数')
    result = {'expectedRevision': body['expectedRevision'], 'maxTokens': body['maxTokens']}
    if 'modelSelection' in body:
        selection = body['modelSelection']
        fields(selection, ['mode', 'providerId', 'model'])
        if selection.get('mode') == 'auto' and set(selection) == {'mode'}:
            result['modelSelection'] = {'mode': 'auto'}
        elif selection.get('mode') == 'fixed' and set(selection) == {'mode', 'providerId', 'model'}:
            from .models import model_id
            result['modelSelection'] = {'mode': 'fixed', 'providerId': uid(selection['providerId']), 'model': model_id(selection['model'])}
        else:
            fail(400, 'INVALID_MODEL_SELECTION', '请选择自动调用或指定一个大模型配置')
    return result


async def validate_selection(c, owner, selection):
    if selection is None:
        fail(400, 'MODEL_SELECTION_REQUIRED', '请指定大模型；开启个人模型队列后可选择自动调用')
    policy = await c.one('SELECT g.permissions FROM users u JOIN user_groups g ON g.id=u.group_id WHERE u.id=$1', [owner])
    if not policy or not policy['permissions']['invokeModel']:
        fail(403, 'PERMISSION_DENIED', '所属用户组不允许调用大模型')
    if selection['mode'] == 'auto':
        settings = await c.one('SELECT routing_active FROM user_model_settings WHERE owner_id=$1', [owner])
        if not settings or not settings['routing_active']:
            fail(409, 'MODEL_QUEUE_DISABLED', '请先在大模型管理中启用个人模型队列，或指定大模型')
    else:
        provider = await c.one('SELECT models,enabled FROM model_providers WHERE owner_id=$1 AND id=$2', [owner, selection['providerId']])
        if not provider or not provider['enabled'] or selection['model'] not in provider['models']:
            fail(409, 'MODEL_SELECTION_UNAVAILABLE', '指定的模型已删除或厂商已禁用，请重新选择')


async def model_options(c, profile, alias):
    settings = await c.one('SELECT routing_active FROM user_model_settings WHERE owner_id=$1', [profile['owner_id']])
    providers = await c.query('SELECT id,name,models,enabled FROM model_providers WHERE owner_id=$1 ORDER BY created_at,id', [profile['owner_id']])
    selection = None
    if isinstance(alias, str) and re.fullmatch(r'hm-model-[a-f0-9]{32}', alias):
        from uuid import UUID
        binding = await c.one('SELECT * FROM profile_model_bindings WHERE id=$1 AND owner_id=$2 AND profile_id=$3', [str(UUID(alias[9:])), profile['owner_id'], profile['id']])
        if binding:
            selection = {'mode': binding['mode']}
            if binding['mode'] == 'fixed':
                selection.update(providerId=str(binding['provider_id']), model=binding['model'])
    return {'routingActive': bool(settings and settings['routing_active']), 'selection': selection,
            'choices': [{'providerId': str(p['id']), 'providerName': p['name'], 'model': m}
                        for p in providers if p['enabled'] for m in p['models']]}



def configuration_view(result, owner, native):
    value = result.get('configuration') if isinstance(result, dict) else None
    if (not isinstance(result, dict) or result.get('user_id') != owner or result.get('profile') != native
            or type(result.get('profileConfigurationVersion')) is not int or result['profileConfigurationVersion'] != 1 or not isinstance(value, dict)
            or not {'version', 'name', 'configured', 'editable', 'revision', 'maxTokens', 'reason'} <= set(value)
            or type(value.get('version')) is not int or value['version'] != 1 or value.get('name') != native
            or type(value.get('configured')) is not bool or type(value.get('editable')) is not bool
            or not isinstance(value.get('revision'), str) or not re.fullmatch(r'[a-f0-9]{64}', value['revision'])
            or not (value.get('maxTokens') is None or type(value.get('maxTokens')) is int and 1 <= value['maxTokens'] <= 65536)
            or value.get('reason') not in (None, 'CONFIGURATION_RECOVERY_REQUIRED', 'CONFIGURATION_FORMAT_UNSUPPORTED')
            or value['editable'] != (value.get('reason') is None)):
        raise RuntimeError('INVALID_CONFIGURATION_RESPONSE')
    view = {key: value[key] for key in ('configured', 'editable', 'revision', 'maxTokens', 'reason')}
    alias = value.get('modelAlias')
    if alias is not None:
        if not isinstance(alias, str) or len(alias) > 200:
            raise RuntimeError('INVALID_CONFIGURATION_RESPONSE')
        view['modelAlias'] = alias
    return view


async def read_configuration(db, runtime, actor_id, profile_id):
    from .runtime import owner_policy, permitted
    async def authorized(c):
        actor = await owner_policy(c, actor_id)
        profile = await owned_profile(c, actor, profile_id)
        owner = await owner_policy(c, profile['owner_id'])
        permitted(actor, owner, 'configure_profile')
        if not profile['native_name'] or profile['status'] in ('reserved', 'deleted', 'failed_cleaned', 'creating', 'deleting'):
            fail(409, 'INVALID_STATE', '请先完成原生 Profile 创建')
        return profile, actor['authorization_version'], owner['authorization_version']
    async with db.transaction() as c:
        profile, actor_version, owner_version = await authorized(c)
    try:
        result = await runtime.call({'op': 'profile_configuration', 'user_id': str(profile['owner_id']), 'profile': profile['native_name']})
        view = configuration_view(result, str(profile['owner_id']), profile['native_name'])
    except RuntimeError as error:
        code = 'CONFIGURATION_UNSUPPORTED' if error.code == 'HOST_INVALID_REQUEST' else error.code
        fail(503, code, '暂时无法读取配置，请核对运行容器及宿主配置扩展')
    # Do not return data when a role/account/group change happened during I/O.
    async with db.transaction(policy=True) as c:
        _, current_actor_version, current_owner_version = await authorized(c)
        if actor_version != current_actor_version or owner_version != current_owner_version:
            fail(403, 'AUTHORIZATION_REVOKED', '配置读取期间授权已变更，请重新读取')
        view['modelOptions'] = await model_options(c, profile, view.pop('modelAlias', None))
        await audit(c, actor_id, 'profile.configuration.read', profile_id)
    return {'configuration': view}
