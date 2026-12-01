"""Allowlisted platform policy snapshot; never accepts prose, SQL or credentials."""
from uuid import UUID


def validate_policy(value):
    if not isinstance(value, dict) or set(value) != {'sourceVersion', 'accountStatus', 'role', 'groupId', 'authorizationVersion', 'groupPolicyVersion', 'permissions'}:
        raise ValueError('Invalid policy snapshot')
    if value['accountStatus'] not in ('active', 'disabled') or value['role'] not in ('admin', 'user'):
        raise ValueError('Invalid account policy')
    if not isinstance(value['groupId'], str) or str(UUID(value['groupId'])) != value['groupId']:
        raise ValueError('Invalid group identity')
    for key in ('sourceVersion', 'authorizationVersion', 'groupPolicyVersion'):
        if type(value[key]) is not int or not 1 <= value[key] <= 9223372036854775807:
            raise ValueError('Invalid policy revision')
    permissions = value['permissions']
    if (not isinstance(permissions, dict) or set(permissions) != {'runCodex', 'configureModels', 'invokeModels'}
            or any(type(v) is not bool for v in permissions.values())):
        raise ValueError('Invalid effective permissions')
    if value['accountStatus'] != 'active' and any(permissions.values()):
        raise ValueError('Disabled account cannot have effective platform permissions')
    return value
