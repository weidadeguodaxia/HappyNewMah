#!/usr/bin/env python3
"""Install just the AutoLLM integration token for the manager, without shell evaluation."""
import os
from pathlib import Path
import re
import stat
import sys
import tempfile

SOURCE = Path('/opt/HappyNewMah/.env')
DIRECTORY = Path('/opt/HappyNewMah/.lion-home/.config/happynewmah')
TARGET = DIRECTORY / 'autollm-integration.token'
UID = 3122


def install():
    if os.geteuid() != 0:
        raise ValueError()
    directory = DIRECTORY.lstat()
    if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != UID or directory.st_mode & 0o077:
        raise ValueError()
    token = os.environ.get('auto_llm_token')
    if token is None:
        with os.fdopen(os.open(SOURCE, os.O_RDONLY | os.O_NOFOLLOW)) as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                raise ValueError()
            matches = re.findall(r'^\s*(?:export\s+)?auto_llm_token\s*=\s*([^\r\n]+)$', source.read(), re.M)
            if len(matches) != 1:
                raise ValueError()
            token = matches[0].strip()
            if token[:1] in ('"', "'") and token[-1:] == token[:1]:
                token = token[1:-1]
    if not re.fullmatch(r'[!-~]{1,4096}', token):
        raise ValueError()
    # The host bootstrap file is not mounted into user or manager containers.
    # Replace the manager copy atomically, never follow an old destination link.
    fd, temp = tempfile.mkstemp(dir=DIRECTORY, prefix='.autollm-')
    try:
        with os.fdopen(fd, 'w') as target:
            target.write(token + '\n')
            target.flush()
            os.fchown(target.fileno(), UID, directory.st_gid)
            os.fsync(target.fileno())
        os.replace(temp, TARGET)
    finally:
        Path(temp).unlink(missing_ok=True)


if __name__ == '__main__':
    try:
        install()
    except (OSError, ValueError):
        sys.exit('Cannot install the integration token; check its source and manager directory permissions.')
    print('AutoLLM integration token installed for the manager.')
