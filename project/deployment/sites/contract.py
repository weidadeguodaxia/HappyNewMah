"""Strict, shared wire contract for tenant HTTP publishing."""
import re
from uuid import UUID

MAX_SITES = 16
MAX_COMMAND = 2048
RESERVED_PORTS = frozenset((4174, 18889, 37000, 33251))
RESERVED_SLUGS = frozenset(('www','admin','api','auth','login','mail','smtp','ftp','status','support','hnm','site','sites','localhost'))
SITE_FIELDS = {'id', 'projectId', 'slug', 'port', 'enabled', 'command', 'autostart', 'version'}


def canonical_uuid(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError('Invalid UUID')
    return value


def validate_site(site):
    if not isinstance(site, dict) or set(site) != SITE_FIELDS:
        raise ValueError('Invalid site fields')
    canonical_uuid(site['id']); canonical_uuid(site['projectId'])
    if (not isinstance(site['slug'], str) or not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', site['slug'])
            or site['slug'] in RESERVED_SLUGS):
        raise ValueError('Invalid site name')
    if type(site['port']) is not int or not 1024 <= site['port'] <= 65535 or site['port'] in RESERVED_PORTS:
        raise ValueError('Invalid site port')
    if any(type(site[k]) is not bool for k in ('enabled', 'autostart')):
        raise ValueError('Invalid site switches')
    if not isinstance(site['command'], str) or len(site['command'].encode('utf-8')) > MAX_COMMAND or '\x00' in site['command']:
        raise ValueError('Invalid startup command')
    if type(site['version']) is not int or not 1 <= site['version'] <= 2**53-1:
        raise ValueError('Invalid site version')
    return dict(site)


def validate_sites(sites):
    if not isinstance(sites, list) or len(sites) > MAX_SITES:
        raise ValueError('Invalid site list')
    result = [validate_site(s) for s in sites]
    if len({s['id'] for s in result}) != len(result) or len({s['slug'] for s in result}) != len(result):
        raise ValueError('Duplicate site')
    return result


def validate_request(request):
    if not isinstance(request, dict):
        raise ValueError('Invalid request')
    op = request.get('op')
    fields = {'op', 'user_id'}
    if op == 'sites_sync':
        fields |= {'policy_version', 'sites'}
        if type(request.get('policy_version')) is not int or not 0 <= request['policy_version'] <= 2**63-1:
            raise ValueError('Invalid policy version')
        validate_sites(request.get('sites'))
    elif op == 'site_project':
        fields.add('project_id'); canonical_uuid(request.get('project_id'))
    elif op in ('site_process', 'site_logs'):
        fields.add('site_id'); canonical_uuid(request.get('site_id'))
        if op == 'site_process':
            fields.add('action')
            if request.get('action') not in ('start', 'stop', 'restart'):
                raise ValueError('Invalid process action')
    elif op != 'sites_status':
        raise ValueError('Unsupported site operation')
    if set(request) != fields:
        raise ValueError('Invalid request fields')
    canonical_uuid(request.get('user_id'))
    return request
