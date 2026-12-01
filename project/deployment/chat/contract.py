"""Fixed browser-chat operations shared by the host and isolated runtime helper."""
import re

SID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}\Z')
UUID = re.compile(r'[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}\Z')


def validate(data):
    if not isinstance(data, dict):
        raise ValueError()
    action = data.get('action')
    keys = {'list': {'offset'}, 'create': {'sessionId'}, 'messages': {'sessionId', 'offset'},
            'send': {'sessionId', 'requestId', 'message'}, 'poll': {'requestId', 'cursor'},
            'stop': {'requestId'}}.get(action)
    if keys is None or set(data) != keys | {'action'}:
        raise ValueError()
    for key in ('sessionId', 'requestId'):
        if key in data and (not isinstance(data[key], str) or not (SID if key == 'sessionId' else UUID).fullmatch(data[key])):
            raise ValueError()
    for key in ('offset', 'cursor'):
        if key in data and (type(data[key]) is not int or not 0 <= data[key] <= 1000000):
            raise ValueError()
    if action == 'send' and (not isinstance(data['message'], str) or not data['message'].strip()
                              or len(data['message']) > 8000):
        raise ValueError()
    if action == 'create' and not UUID.fullmatch(data['sessionId']):
        raise ValueError()
    return data
