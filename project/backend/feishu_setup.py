"""Durable, authorized Feishu apply/restart/verify task. Never stores plaintext."""
import asyncio
import re
from .credentials import ChannelCredentials
from .domain import fail
from .runtime_client import RuntimeError


def observation(result, owner, profile):
    value = result.get('feishu')
    if (result.get('user_id') != str(owner) or result.get('profile') != profile or not isinstance(value, dict)
            or type(value.get('connected')) is not bool or value.get('state') not in ('running', 'stopped', 'failed')
            or (value.get('operationId') is not None and not re.fullmatch(r'[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}', str(value['operationId'])))
            or (value.get('bindingVersion') is not None and (type(value['bindingVersion']) is not int or value['bindingVersion'] < 1))):
        raise RuntimeError('FEISHU_INVALID_OBSERVATION')
    return value


async def apply(worker, job, profile, snapshot, caps):
    if caps.get('feishuConfigurationVersion') != 1:
        raise RuntimeError('FEISHU_UNSUPPORTED')
    owner = await worker.authorize(job)
    if not owner['permissions']['startProfile']:
        fail(403, 'PERMISSION_DENIED', '所属用户组不允许重启 Hermes')
    row = await worker.db.one("SELECT * FROM channel_bindings WHERE profile_id=$1 AND status='saved'", [profile['id']])
    if not row or row['version'] != job['input'].get('bindingVersion') or not row['desired_enabled']:
        fail(409, 'FEISHU_BINDING_CHANGED', '飞书配置已变更或未启用，请重新保存后开始配置')
    secret = ChannelCredentials().decrypt(row['secret_ciphertext'], profile['owner_id'], profile['id'])
    target = {'user_id': str(job['owner_id']), 'profile': profile['native_name']}
    process = {'op': 'profile', **target}
    async def read():
        return observation(await worker.host(job, {'op': 'feishu_status', **target}), job['owner_id'], profile['native_name'])
    state = await read()
    applied = state.get('operationId') == str(job['id']) and state.get('bindingVersion') == row['version']
    if not applied:
        # Check start capacity before stopping/writing anything.
        occupied = sum(r['name'] != profile['native_name'] and (r['running'] or r['enabled']) for r in snapshot['reservations'])
        if occupied >= caps['limits']['max_running']:
            raise RuntimeError('HOST_RUNNING_PROFILE_LIMIT')
        await worker.stage(job, 'stopping_hermes')
        # Persist the prior state before the first side effect so a resumed
        # task can restore a previously running Gateway after an error.
        was_running = job['input'].get('restoreRunning')
        if was_running is None:
            was_running = state['state'] == 'running'
            job['input']['restoreRunning'] = was_running
            await worker.db.query('UPDATE operations SET input=$2 WHERE id=$1', [job['id'], job['input']])
        stopped = state['state'] == 'stopped'
        try:
            if not stopped:
                await worker.host(job, {**process, 'operation': 'stop'})
                stopped = True
            await worker.stage(job, 'applying_feishu')
            result = await worker.host(job, {'op': 'feishu_apply', **target, 'operation_id': str(job['id']),
                'binding_version': row['version'], 'app_id': row['app_id'], 'app_secret': secret,
                'allowed_users': row['allowed_users'], 'group_policy': row['group_policy']})
            state = observation(result, job['owner_id'], profile['native_name'])
            if state.get('operationId') != str(job['id']) or state.get('bindingVersion') != row['version']:
                raise RuntimeError('FEISHU_CONFIGURATION_NOT_CONFIRMED')
            await worker.db.query('UPDATE channel_bindings SET applied_version=$2,connection_verified_at=NULL WHERE id=$1', [row['id'], row['version']])
        except BaseException:
            if stopped and was_running:
                # Preserve the user's Gateway after an application failure, where
                # authorization still permits starting. Never hide the first failure.
                await worker.start_gateway(job, process)
            raise
    if state['state'] != 'running':
        await worker.stage(job, 'restarting_hermes')
        await worker.start_gateway(job, process)
    await worker.stage(job, 'connecting_feishu')
    for _ in range(45):
        state = await read()
        if state['state'] != 'running':
            raise RuntimeError('FEISHU_GATEWAY_STOPPED')
        if (state.get('operationId') == str(job['id']) and state.get('bindingVersion') == row['version'] and state['connected']):
            await worker.db.query('UPDATE channel_bindings SET applied_version=$2,connection_verified_at=now() WHERE id=$1 AND version=$2', [row['id'], row['version']])
            return
        await asyncio.sleep(2)
    raise RuntimeError('FEISHU_CONNECTION_TIMEOUT')
