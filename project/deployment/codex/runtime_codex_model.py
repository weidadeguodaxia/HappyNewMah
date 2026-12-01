"""Private platform overlay; never modifies the user's Codex config or auth files."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile

ROOT = Path('/runtime/codex')
MODEL = re.compile(r'[^\W_][\w.:/@+-]{0,199}\Z')
ALIAS = re.compile(r'hm-codex-[a-f0-9]{32}\Z')
TOKEN = re.compile(r'[A-Za-z0-9_-]{32,256}\Z')


def raw():
    try:
        fd = os.open(ROOT / 'model.json', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return b''
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError('Invalid model configuration permissions')
        result = stream.read(16385)
    if len(result) > 16384:
        raise ValueError('Invalid model configuration length')
    return result

def read():
    data = raw()
    if not data:
        return None
    value = json.loads(data)
    validate(value)
    return value


def validate(value):
    if (not isinstance(value, dict) or set(value) != {'alias', 'model', 'token'}
            or not isinstance(value['alias'], str) or not ALIAS.fullmatch(value['alias'])
            or not isinstance(value['model'], str) or not MODEL.fullmatch(value['model'])
            or not isinstance(value['token'], str) or not TOKEN.fullmatch(value['token'])):
        raise ValueError('Invalid managed model')


def projection():
    value = read()
    return {'modelConfigured': value is not None, 'modelRevision': hashlib.sha256(raw()).hexdigest(),
            'modelAlias': value['alias'] if value else None, 'modelId': value['model'] if value else None}


def write(data):
    ROOT.mkdir(mode=0o700, exist_ok=True, parents=True)
    if not data:
        (ROOT / 'model.json').unlink(missing_ok=True)
        return
    fd, name = tempfile.mkstemp(prefix='.model-', dir=ROOT)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data); stream.flush(); os.fsync(stream.fileno())
        os.replace(name, ROOT / 'model.json')
    finally:
        Path(name).unlink(missing_ok=True)


def configure(request, service):
    validate({k: request[k] for k in ('alias', 'model', 'token')})
    previous = raw()
    if hashlib.sha256(previous).hexdigest() != request['expected_revision']:
        raise ValueError('CODEX_MODEL_CONFLICT')
    data = json.dumps({k: request[k] for k in ('alias', 'model', 'token')}, separators=(',', ':')).encode()
    write(data)
    try:
        service.start()
    except Exception:
        write(previous)
        try: service.start()
        except Exception: pass
        raise


def launch(args):
    value = read()
    base = ROOT / 'current'
    if not (base / 'bin/codex').is_file():
        raise SystemExit('CODEX_NOT_INSTALLED')
    env = dict(os.environ, CODEX_HOME='/runtime/home/.codex')
    env['PATH'] = str(base / 'codex-path') + ':' + env.get('PATH', '/usr/bin:/bin')
    flags = []
    if value:
        env['HM_CODEX_PROXY_TOKEN'] = value['token']
        overrides = {'model': value['model'], 'model_provider': 'happynewmah', 'web_search': 'disabled',
            'model_providers.happynewmah.name': 'HappyNewMah API',
            'model_providers.happynewmah.base_url': 'http://127.0.0.1:18889/' + value['alias'] + '/v1',
            'model_providers.happynewmah.env_key': 'HM_CODEX_PROXY_TOKEN',
            'model_providers.happynewmah.wire_api': 'responses',
            'model_providers.happynewmah.requires_openai_auth': False,
            'model_providers.happynewmah.supports_websockets': False,
            'model_providers.happynewmah.request_max_retries': 0,
            'model_providers.happynewmah.stream_max_retries': 0}
        for key, val in overrides.items():
            # TOML rejects JSON's surrogate-pair escapes for supplementary Chinese characters.
            flags += ['-c', key + '=' + json.dumps(val, ensure_ascii=False)]
    os.execvpe(str(base / 'bin/codex'), [str(base / 'bin/codex'), *flags, *args], env)


if __name__ == '__main__':
    launch(sys.argv[1:])
