"""Fixed local HTTP bridge client; no URL, key, path or command from the caller."""
import http.client
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from chat_contract import validate
from runtime_profiles import read_regular, safe_path


def main():
    raw = sys.stdin.buffer.read(65537)
    if len(raw) > 65536:
        raise ValueError()
    request = json.loads(raw)
    import re
    if set(request) != {'profile', 'chat'} or not isinstance(request['profile'], str) or not re.fullmatch(r'default|p-[a-f0-9]{32}', request['profile']):
        raise ValueError()
    data = validate(request['chat'])
    home = Path('/runtime/home/.hermes')
    if request['profile'] != 'default':
        home = home / 'profiles' / request['profile']
    from dotenv import dotenv_values
    from io import StringIO
    env = dotenv_values(stream=StringIO(read_regular(safe_path(home / '.env')).decode()), interpolate=False)
    port, key = int(env['API_SERVER_PORT']), env['API_SERVER_KEY']
    if not 19000 <= port <= 19004 or not key or env.get('API_SERVER_HOST') != '127.0.0.1':
        raise ValueError()
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=15)
    try:
        connection.request('POST', '/api/hm-chat', json.dumps(data, ensure_ascii=False).encode(),
                           {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + key})
        response = connection.getresponse()
        raw = response.read(240001)
        if len(raw) > 240000:
            raise ValueError()
        result = json.loads(raw)
        if not isinstance(result, dict) or not isinstance(result.get('ok'), bool):
            raise ValueError()
        print(json.dumps(result, ensure_ascii=False))
    finally:
        connection.close()


if __name__ == '__main__':
    try:
        main()
    except Exception:
        print(json.dumps({'ok': False, 'code': 'CHAT_UNAVAILABLE'}))
