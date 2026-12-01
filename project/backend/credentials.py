"""Encrypted channel credentials. A separate private key never enters the database."""
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import stat

from cryptography.fernet import Fernet, InvalidToken
from .domain import fail, compact


def key_path():
    return Path(os.getenv('HM_CHANNEL_KEY_FILE', '/home/lion/.config/happynewmah/channel-credentials.key'))


def read_key():
    path = key_path()
    if not path.is_absolute() or '..' in path.parts:
        raise ValueError('Invalid key path')
    for component in (*reversed(path.parents), path):
        if component.is_symlink():
            raise ValueError('Key path cannot contain symlinks')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError('Key must be privately owned')
        key = file.read(129).strip()
    Fernet(key)
    return key


class ChannelCredentials:
    def __init__(self):
        try:
            self.key = read_key()
            self.cipher = Fernet(self.key)
        except (OSError, ValueError):
            self.key = self.cipher = None

    @property
    def ready(self):
        return self.cipher is not None

    def require(self):
        if not self.ready:
            fail(503, 'CHANNEL_CREDENTIAL_STORAGE_UNAVAILABLE', '聊天工具凭据存储尚未配置，请联系管理员')

    def encrypt(self, secret, owner, profile):
        self.require()
        return self.cipher.encrypt(compact({'ownerId': str(owner), 'profileId': str(profile), 'provider': 'feishu', 'secret': secret}).encode()).decode()

    def decrypt(self, ciphertext, owner, profile):
        self.require()
        try:
            value = json.loads(self.cipher.decrypt(ciphertext.encode()))
            if (not isinstance(value, dict) or value.get('ownerId') != str(owner) or value.get('profileId') != str(profile)
                    or value.get('provider') != 'feishu' or not isinstance(value.get('secret'), str)):
                raise ValueError()
            return value['secret']
        except (InvalidToken, ValueError, TypeError, AttributeError):
            fail(409, 'CHANNEL_CREDENTIAL_UNREADABLE', '已有凭据无法读取，请重新填写 App Secret')

    def fingerprint(self, value):
        self.require()
        return hmac.new(base64.urlsafe_b64decode(self.key), b'channel-request-v1:' + compact(value).encode(), hashlib.sha256).hexdigest()


def initialize_key():
    path = key_path()
    if not path.is_absolute() or '..' in path.parts:
        raise ValueError('Invalid key path')
    for component in (*reversed(path.parent.parents), path.parent):
        if component.is_symlink(): raise ValueError('Unsafe key parent')
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'wb') as file:
        file.write(Fernet.generate_key() + b'\n'); file.flush(); os.fsync(file.fileno())
    parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try: os.fsync(parent)
    finally: os.close(parent)
