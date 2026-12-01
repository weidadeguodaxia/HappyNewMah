"""Bounded resource values shared by the web and privileged host layers."""
import re


def validate_limits(value):
    if (not isinstance(value, dict) or set(value) != {'cpuMillis', 'memoryMiB'}
            or type(value['cpuMillis']) is not int or not 100 <= value['cpuMillis'] <= 256000
            or value['cpuMillis'] % 100
            or type(value['memoryMiB']) is not int or not 128 <= value['memoryMiB'] <= 1048576
            or value['memoryMiB'] % 128):
        raise ValueError('Invalid resource limits')
    return dict(value)


def validate_update(value):
    if (not isinstance(value, dict) or set(value) != {'limits', 'expectedRevision'}
            or not isinstance(value['expectedRevision'], str)
            or not re.fullmatch(r'[a-f0-9]{64}', value['expectedRevision'])):
        raise ValueError('Invalid resource update')
    validate_limits(value['limits'])
    return value
