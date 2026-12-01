import os
from urllib.parse import urlsplit
from dotenv import load_dotenv
import uvicorn

# Explicitly load only the caller-selected file; never auto-discover a project
# .env or print credentials. Supervisor already supplies the protected env.
if os.getenv('HM_ENV_FILE'):
    load_dotenv(os.environ['HM_ENV_FILE'], override=False)
host = os.getenv('HOST', '127.0.0.1')
port = int(os.getenv('PORT', '4174'))
origin = os.getenv('APP_ORIGIN', f'http://127.0.0.1:{port}')
url = urlsplit(origin)
if host not in ('127.0.0.1', '::1') or not 1 <= port <= 65535:
    raise SystemExit('Backend must listen on loopback with a valid port')
if url.scheme not in ('http', 'https') or origin != f'{url.scheme}://{url.netloc}' or url.username or url.password:
    raise SystemExit('APP_ORIGIN must be an exact HTTP(S) origin')
if url.scheme == 'http' and url.hostname not in ('localhost', '127.0.0.1', '::1'):
    raise SystemExit('Non-loopback APP_ORIGIN requires HTTPS')
if url.scheme == 'https' and os.getenv('COOKIE_SECURE') != 'true':
    raise SystemExit('HTTPS requires COOKIE_SECURE=true')
from .app import create_app
# The stdio integration harness disables background execution only in its own
# isolated hm_* schema; production always starts the durable worker.
test_mode = os.getenv('HM_TEST_NO_WORKER') == 'true' and os.getenv('DATABASE_SCHEMA', '').startswith('hm_')
from .listeners import routing_sockets
sockets = None if test_mode else routing_sockets(host, port)
server = uvicorn.Server(uvicorn.Config(create_app(run_worker=not test_mode), host=host, port=port,
    proxy_headers=False, access_log=False, timeout_graceful_shutdown=10,
    ws_max_size=65536, ws_max_queue=8, ws_per_message_deflate=False))
try:
    server.run(sockets=sockets)
finally:
    for listener in sockets or []: listener.close()
