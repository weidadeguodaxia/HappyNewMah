"""Fixed user-scoped Codex chat protocol; model choices are authorized by the platform."""
import re

UUID = re.compile(r'[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}\Z')


def project_path(value):
    # Relative project names only, rooted inside this user's persistent mount.
    if (not isinstance(value, str) or len(value) > 160 or
            not re.fullmatch(r'[\w. -]+(?:/[\w. -]+)*', value) or
            any(part in ('.', '..') or part != part.strip() or len(part) > 64 for part in value.split('/'))):
        raise ValueError('Invalid project directory')
    return value


def project_name(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 64 or value != value.strip()
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise ValueError('Invalid project name')
    return value


def validate(data):
    if not isinstance(data, dict):
        raise ValueError('Invalid chat')
    action = data.get('action')
    keys = {'projects': {'offset'}, 'create_project': {'projectId', 'name'}, 'list': {'offset'}, 'create': {'sessionId'}, 'messages': {'sessionId', 'offset'},
            'send': {'sessionId', 'requestId', 'message'}, 'poll': {'requestId', 'cursor'},
            'stop': {'requestId'}, 'approve': {'requestId', 'approvalId', 'decision'},
            'archive': {'sessionId'}, 'restore': {'sessionId'}, 'delete': {'sessionId'},
            'rename': {'sessionId', 'title'}, 'pin': {'sessionId', 'pinned'},
            'file': {'sessionId', 'path', 'start', 'length', 'revision'},
            'migrate_native': set(), 'diagnostics': set(), 'diagnostics_ack': {'records'}}.get(action)
    if action == 'file':
        if (not isinstance(data.get('path'), str) or not 1 <= len(data['path']) <= 4096
                or any(ord(c) < 32 or ord(c) == 127 for c in data['path'])
                or type(data.get('start')) is not int or not 0 <= data['start'] <= 2**53-1
                or type(data.get('length')) is not int or not 0 <= data['length'] <= 131072
                or not isinstance(data.get('revision'), str) or len(data['revision']) > 160):
            raise ValueError('Invalid file request')
    if action == 'diagnostics_ack':
        records = data.get('records')
        if not isinstance(records, list) or not 1 <= len(records) <= 8:
            raise ValueError('Invalid diagnostic acknowledgement')
        for record in records:
            if (not isinstance(record, dict) or set(record) != {'id', 'count'} or
                    not isinstance(record['id'], str) or not re.fullmatch(r'[a-f0-9]{64}', record['id']) or
                    type(record['count']) is not int or not 1 <= record['count'] <= 2**53-1):
                raise ValueError('Invalid diagnostic acknowledgement')
    if action == 'rename':
        project_name(data.get('title'))
    if action == 'pin' and type(data.get('pinned')) is not bool:
        raise ValueError('Invalid pin state')
    if action == 'list' and 'archived' in data:
        keys = keys | {'archived'}
        if type(data['archived']) is not bool:
            raise ValueError('Invalid archive filter')
    if action == 'send' and 'effort' in data:
        keys = keys | {'effort'}
        if data['effort'] not in ('low', 'medium', 'high', 'xhigh', 'max'):
            raise ValueError('Invalid reasoning effort')
    if action == 'send' and 'model' in data:
        keys = keys | {'model'}
        if not isinstance(data['model'], str) or not re.fullmatch(r'[^\W_][\w.:/@+-]{0,199}', data['model']):
            raise ValueError('Invalid model')
    if action == 'send' and 'maxConcurrentSessions' in data:
        keys = keys | {'maxConcurrentSessions'}
        if type(data['maxConcurrentSessions']) is not int or not 1 <= data['maxConcurrentSessions'] <= 5:
            raise ValueError('Invalid concurrent session limit')
    if action == 'create_project':
        project_name(data.get('name'))
    if action == 'create' and 'projectId' in data:
        keys = keys | {'projectId'}
    if action == 'create' and 'projectPath' in data:
        keys = keys | {'projectPath'}
        project_path(data['projectPath'])
    if keys is None or set(data) != keys | {'action'}:
        raise ValueError('Invalid action')
    if action == 'create' and 'projectId' in data and 'projectPath' in data:
        raise ValueError('Ambiguous project')
    for key in ('sessionId', 'requestId', 'approvalId', 'projectId'):
        if key in data and (not isinstance(data[key], str) or not UUID.fullmatch(data[key])):
            raise ValueError('Invalid identity')
    for key in ('offset', 'cursor'):
        if key not in data:
            continue
        if key == 'offset' and action == 'messages' and isinstance(data[key], str):
            if not re.fullmatch(r'[A-Za-z0-9_=-]{1,4096}', data[key]):
                raise ValueError('Invalid cursor')
        elif type(data[key]) is not int or not 0 <= data[key] <= 1000000:
            raise ValueError('Invalid offset')
    if action == 'send' and (not isinstance(data['message'], str) or not data['message'].strip() or len(data['message']) > 8000):
        raise ValueError('Invalid message')
    if action == 'approve' and data['decision'] not in ('accept', 'decline'):
        raise ValueError('Invalid decision')
    return data
