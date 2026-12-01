"""Only the tenant's global AGENTS.md is exposed by this protocol."""
import base64
import re

MAX_BYTES = 8 * 1024
# Previously saved larger files remain readable so users can shorten them.
READ_MAX_BYTES = 32 * 1024


def validate(value):
    if not isinstance(value, dict):
        raise ValueError('PERSONALIZATION_INVALID_REQUEST')
    if value == {'action': 'read'}:
        return
    if set(value) != {'action', 'contentBase64', 'expectedRevision'} or value.get('action') != 'save':
        raise ValueError('PERSONALIZATION_INVALID_REQUEST')
    if not isinstance(value['expectedRevision'], str) or not re.fullmatch('[a-f0-9]{64}', value['expectedRevision']):
        raise ValueError('PERSONALIZATION_INVALID_REQUEST')
    if not isinstance(value['contentBase64'], str):
        raise ValueError('PERSONALIZATION_INVALID_REQUEST')
    if len(value['contentBase64']) > (MAX_BYTES + 2) // 3 * 4:
        raise ValueError('PERSONALIZATION_TOO_LARGE')
    try:
        raw = base64.b64decode(value['contentBase64'], validate=True)
        content = raw.decode('utf-8')
    except (ValueError, UnicodeError):
        raise ValueError('PERSONALIZATION_INVALID_REQUEST') from None
    if len(raw) > MAX_BYTES:
        raise ValueError('PERSONALIZATION_TOO_LARGE')
    if '\x00' in content:
        raise ValueError('PERSONALIZATION_INVALID_REQUEST')
