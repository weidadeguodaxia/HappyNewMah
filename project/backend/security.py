"""Keep the existing Node scrypt format, including its UTF-8 hexadecimal salt."""
import asyncio
import hashlib
import hmac
import re
import secrets


def token():
    return secrets.token_urlsafe(32)


def _key(value, salt):
    return hashlib.scrypt(value.encode(), salt=salt.encode(), n=32768, r=8, p=1, dklen=64, maxmem=64*1024*1024)


async def hash_password(value):
    salt = secrets.token_hex(16)
    key = await asyncio.to_thread(_key, value, salt)
    return f'scrypt${salt}${key.hex()}'


async def verify_password(value, encoded):
    parts = encoded.split('$')
    if len(parts) != 3 or parts[0] != 'scrypt' or not re.fullmatch('[a-f0-9]{32}', parts[1]) or not re.fullmatch('[a-f0-9]{128}', parts[2]):
        return False
    actual = await asyncio.to_thread(_key, value, parts[1])
    return hmac.compare_digest(actual, bytes.fromhex(parts[2]))


def equal_token(a, b):
    return isinstance(a, str) and isinstance(b, str) and hmac.compare_digest(a.encode(), b.encode())
