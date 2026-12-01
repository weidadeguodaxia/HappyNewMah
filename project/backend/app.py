import json
import logging
import os
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path

import psycopg
from fastapi import FastAPI, Request, WebSocket
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from starlette.exceptions import HTTPException

from .db import Database, ROOT
from .domain import DomainError, fail
from .security import hash_password, token, equal_token
from .service import authenticate, login, read_route, mutate_route
from .runtime import RuntimeWorker
from .runtime_client import RuntimeClient

CSP = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; connect-src 'self' https://c.device.hnm.151051.xyz:23989; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self' https://c.device.hnm.151051.xyz:23989"


def create_app(database=None, *, origin=None, secure_cookies=None, runtime_enabled=None, runtime=None, run_worker=True, verify_readiness=True):
    db = database or Database()
    canonical = origin or os.getenv('APP_ORIGIN', 'http://127.0.0.1:4174')
    secure = secure_cookies if secure_cookies is not None else os.getenv('COOKIE_SECURE') == 'true'
    enabled = runtime_enabled if runtime_enabled is not None else os.getenv('RUNTIME_ENABLED') == 'true'
    dist = ROOT / 'frontend' / 'dist'
    worker = RuntimeWorker(db, runtime or RuntimeClient())
    from .changes import Changes
    db.changes = Changes()
    from .environment import EnvironmentSync
    environment = EnvironmentSync(db, worker.runtime)
    from .sites import SitesSync
    sites = SitesSync(db, worker.runtime)
    from .devices import DeviceService
    devices = DeviceService(db)
    from .network import NetworkServer
    network = NetworkServer(db, devices)
    from .codex_protocol import ProtocolCollector
    codex_protocol = ProtocolCollector(db, worker.runtime)
    from .chat_history import HistoryUpdates
    history_updates = HistoryUpdates()
    history_updates.on_notify = lambda owner: db.changes.publish({'chat'}, owner)
    from .chat_read_sync import ChatReadSync
    chat_sync = ChatReadSync(db, worker.runtime, history_updates)
    if enabled and run_worker:
        worker.environment_sync = environment

    @asynccontextmanager
    async def lifespan(app):
        await db.open()
        try:
            if verify_readiness:
                await db.readiness()
            # An unrelated backend restart must not activate an unapproved production import.
            migration = await db.one('SELECT 1 FROM schema_migrations WHERE name=$1', ['023_platform_chat_history.sql'])
            app.state.chat_history_ready = bool(migration)
            app.state.dummy_hash = await hash_password(token())
            await devices.start()
            app.state.device_files.start()
            if enabled and run_worker:
                await network.start()
                environment.start()
                sites.start()
                worker.start()
                codex_protocol.start()
                if app.state.chat_history_ready:
                    history_updates.mirror = chat_sync
                    chat_sync.start()
            yield
        finally:
            await chat_sync.close()
            await codex_protocol.close()
            await network.close()
            await app.state.device_files.close()
            await devices.close()
            await sites.close()
            await worker.close()
            await environment.close()
            await db.close()

    app = FastAPI(title='HappyNewMah', version='0.3.0', lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.state.db, app.state.worker = db, worker
    app.state.environment = environment
    app.state.sites = sites
    app.state.devices = devices
    app.state.network = network
    app.state.codex_protocol = codex_protocol
    app.state.history_updates = history_updates
    app.state.chat_sync = chat_sync
    app.state.changes = db.changes

    def error_response(status, code, message):
        return JSONResponse({'error': {'code': code, 'message': message}}, status_code=status)

    @app.middleware('http')
    async def security_headers(request, call_next):
        response = await call_next(request)
        actor = getattr(request.state, 'change_actor', None)
        if actor and request.method in ('POST', 'PUT', 'PATCH', 'DELETE') and 200 <= response.status_code < 300:
            from .changes import mutation
            mutation(db, request.url.path, actor)
        response.headers.update({'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
            'Referrer-Policy': 'no-referrer', 'X-Frame-Options': 'DENY', 'Content-Security-Policy': CSP})
        return response

    @app.exception_handler(DomainError)
    async def domain_error(request, error):
        return error_response(error.status, error.code, error.message)

    @app.exception_handler(HTTPException)
    async def http_error(request, error):
        return error_response(error.status_code, 'NOT_FOUND' if error.status_code == 404 else 'METHOD_NOT_ALLOWED', '接口或页面不存在' if error.status_code == 404 else '请求方法不支持')

    @app.exception_handler(psycopg.Error)
    async def database_error(request, error):
        if error.sqlstate == '23505':
            return error_response(409, 'CONFLICT', '账号、名称或幂等标识已存在')
        if error.sqlstate == '23503':
            return error_response(409, 'REFERENCE_CONFLICT', '关联资源不存在或仍被使用')
        if error.sqlstate in ('40001', '40P01', '55P03', '57014'):
            return error_response(503, 'RETRY_REQUIRED', '服务繁忙，请使用相同幂等标识重试')
        logging.getLogger('happynewmah').error('Database operation unavailable')
        return error_response(500, 'INTERNAL_ERROR', '服务暂时不可用')

    @app.exception_handler(Exception)
    async def unexpected_error(request, error):
        logging.getLogger('happynewmah').error('Request unavailable')
        return error_response(500, 'INTERNAL_ERROR', '服务暂时不可用')

    async def body_json(request, limit=16384):
        if request.method == 'DELETE' and not request.headers.get('content-length') and not request.headers.get('transfer-encoding'):
            return {}
        if not request.headers.get('content-type', '').lower().split(';')[0].strip() == 'application/json':
            fail(415, 'JSON_REQUIRED', '请使用 JSON 请求')
        size, chunks = 0, []
        async for chunk in request.stream():
            size += len(chunk)
            if size > limit:
                fail(413, 'BODY_TOO_LARGE', f'请求内容超过 {limit} 字节，请缩短后重试')
            chunks.append(chunk)
        try:
            body = json.loads(b''.join(chunks))
            if not isinstance(body, dict):
                raise ValueError()
            return body
        except (ValueError, UnicodeError):
            fail(400, 'INVALID_JSON', 'JSON 格式不正确')

    @app.post('/device/pair')
    async def pair_device(request: Request):
        # Native clients have no browser Origin; cookies are never a device credential.
        if request.headers.get('origin') or request.headers.get('sec-fetch-site'):
            fail(403, 'ORIGIN_INVALID', '请通过电脑客户端完成绑定')
        from .devices import pair_source
        result = await devices.pair(await body_json(request), pair_source(request))
        return JSONResponse(jsonable_encoder(result))

    @app.websocket('/device/connect')
    async def device_connect(websocket: WebSocket):
        await devices.websocket(websocket)

    @app.get('/device/update/{arch}')
    async def device_update_manifest(request: Request, arch: str):
        from .devices import authenticate_device
        from .device_releases import release
        if request.headers.get('origin') or request.headers.get('sec-fetch-site') or request.query_params:
            fail(403, 'ORIGIN_INVALID', '请通过电脑客户端检查更新')
        device = await authenticate_device(db, request)
        envelope, _, _ = release(arch, device['platform'])
        return JSONResponse(envelope, headers={'Cache-Control': 'no-store'})

    @app.get('/device/releases/{filename}')
    async def device_update_package(request: Request, filename: str):
        from .devices import authenticate_device
        from .device_releases import DIST, MAC_DIST
        if request.headers.get('origin') or request.headers.get('sec-fetch-site') or request.query_params:
            fail(403, 'ORIGIN_INVALID', '请通过电脑客户端下载更新')
        device = await authenticate_device(db, request)
        if device['platform'] == 'ubuntu':
            fail(404, 'NOT_FOUND', 'Ubuntu 客户端请从网页下载更新')
        extension = 'zip' if device['platform'] == 'macos' else 'exe'
        if not re.fullmatch('[a-f0-9]{64}\\.' + extension, filename):
            fail(404, 'NOT_FOUND', '更新文件不存在')
        directory = MAC_DIST if device['platform'] == 'macos' else DIST
        target = directory / 'releases' / filename
        if target.is_symlink() or target.parent.is_symlink() or not target.is_file():
            fail(404, 'NOT_FOUND', '更新文件不存在')
        return FileResponse(target, media_type='application/zip' if extension == 'zip' else 'application/vnd.microsoft.portable-executable', headers={'Cache-Control': 'no-store'})

    @app.delete('/device/self')
    async def unbind_device(request: Request):
        from .devices import authenticate_device
        if request.headers.get('origin') or request.headers.get('sec-fetch-site'):
            fail(403, 'ORIGIN_INVALID', '请通过电脑客户端解除绑定')
        row = await authenticate_device(db, request)
        await devices.revoke({'id': row['owner_id'], 'authorization_version': row['authorization_version'],
                              'group_policy_version': row['group_policy_version']}, str(row['id']))
        return {'ok': True}

    # Register exact file routes before the generic /api dispatcher.
    from .device_files import register as register_device_files
    register_device_files(app, db, origin=canonical)

    @app.post('/internal/device-agent/{owner}')
    async def internal_device_agent(request: Request, owner: str):
        from . import device_agent
        from .domain import uid
        owner = uid(owner)
        size, chunks = 0, []
        async for chunk in request.stream():
            size += len(chunk)
            if size > device_agent.MAX_BODY:
                fail(413, 'BODY_TOO_LARGE', '请求内容过大')
            chunks.append(chunk)
        raw = b''.join(chunks)
        bridge = getattr(app.state, 'device_agent_bridge', None)
        if bridge is None:
            bridge = app.state.device_agent_bridge = device_agent.Bridge()
        bridge.verify(owner, request.headers.get('x-hm-timestamp'), request.headers.get('x-hm-signature'), raw)
        if not enabled:
            fail(503, 'RUNTIME_DISABLED', '运行管理尚未启用')
        result = await device_agent.handle(db, worker.runtime, devices, owner, raw, request.is_disconnected)
        return JSONResponse(jsonable_encoder(result))

    bridge_seen = {}
    from .site_agent import Bridge as SiteAgentBridge
    site_agent_bridge = SiteAgentBridge()
    app.state.site_agent_bridge = site_agent_bridge

    @app.post('/internal/site-agent/{owner}')
    async def internal_site_agent(request: Request, owner: str):
        from . import site_agent
        from .domain import uid
        from .runtime_client import RuntimeError
        owner = uid(owner)
        size, chunks = 0, []
        async for chunk in request.stream():
            size += len(chunk)
            if size > site_agent.MAX_BODY:
                fail(413, 'BODY_TOO_LARGE', '请求内容过大')
            chunks.append(chunk)
        raw = b''.join(chunks)
        site_agent_bridge.verify(owner, request.headers.get('x-hm-timestamp'), request.headers.get('x-hm-signature'), raw)
        if not enabled:
            fail(503, 'RUNTIME_DISABLED', '运行管理尚未启用')
        try:
            sites.runtime = worker.runtime
            result = await site_agent.handle(db, worker.runtime, sites, owner, raw, request.is_disconnected)
            return JSONResponse(jsonable_encoder(result))
        except RuntimeError as error:
            from .sites import host_error
            host_error(error)

    @app.post('/internal/model-route/{owner}/{suffix:path}')
    async def internal_model_route(request: Request, owner: str, suffix: str):
        from .models import bridge_key, bridge_signature, route_request, CODEX_REQUEST_MAX_BYTES
        from .domain import uid
        owner = uid(owner)
        suffix = '/' + suffix
        method = request.headers.get('x-hm-method', '')
        stamp = request.headers.get('x-hm-timestamp', '')
        if method not in ('GET','POST') or (method,suffix) not in {('GET','/models'),('POST','/chat/completions'),('POST','/responses')}:
            fail(404,'NOT_FOUND','接口不存在')
        if not stamp.isdigit() or len(stamp)!=19 or abs(time.time()-int(stamp)/1e9)>30:
            fail(401,'UNAUTHENTICATED','代理签名无效')
        limit = CODEX_REQUEST_MAX_BYTES if (method, suffix) == ('POST', '/responses') else 1048576
        size, chunks = 0, []
        async for chunk in request.stream():
            size += len(chunk)
            if size > limit: fail(413,'BODY_TOO_LARGE','请求内容过大')
            chunks.append(chunk)
        raw = b''.join(chunks)
        expected = bridge_signature(bridge_key(),stamp,owner,method,suffix,raw)
        if not equal_token(request.headers.get('x-hm-signature'),expected):
            fail(401,'UNAUTHENTICATED','代理签名无效')
        for key,created in list(bridge_seen.items()):
            if time.monotonic()-created>60: bridge_seen.pop(key,None)
        if expected in bridge_seen:
            fail(401,'UNAUTHENTICATED','代理请求已使用')
        if len(bridge_seen)>=10000: fail(503,'RETRY_REQUIRED','代理繁忙')
        bridge_seen[expected]=time.monotonic()
        return await route_request(db,owner,method,suffix,raw)

    @app.api_route('/api/{path:path}', methods=['GET', 'POST', 'PATCH', 'DELETE', 'PUT', 'HEAD', 'OPTIONS'])
    async def api(request: Request, path: str):
        path = '/api/' + path
        mutation = request.method not in ('GET', 'HEAD')
        if mutation and ((request.headers.get('origin') and request.headers['origin'] != canonical) or request.headers.get('sec-fetch-site') == 'cross-site'):
            fail(403, 'ORIGIN_INVALID', '请求来源不受信任')
        if path == '/api/health' and request.method == 'GET':
            await db.query('SELECT 1')
            return {'ok': True, 'stage': 'Codex-workspace', 'runtimeEnabled': enabled,
                    'backend': 'FastAPI', 'version': '0.3.0'}
        if path == '/api/events' and request.method == 'GET':
            from .events import stream_events
            return await stream_events(db, devices, request, changes=db.changes, runtime_enabled=enabled)
        if path.startswith('/api/device-client/'):
            from .devices import current_owner
            async with db.transaction() as c:
                actor = await authenticate(c, request)
                await current_owner(c, actor)
            downloads = {
                **{f'ubuntu-{arch}': (f'clients/ubuntu/dist/HappyNewMah-Ubuntu-{arch}.deb',
                    'application/vnd.debian.binary-package', f'ubuntu-{arch}') for arch in ('amd64', 'arm64')},
                'windows': ('clients/windows/dist/HappyNewMah-Windows-amd64.exe', 'application/vnd.microsoft.portable-executable', 'windows-amd64'),
                'macos': ('clients/macos/dist/HappyNewMah-macOS-arm64.zip', 'application/zip', 'macos-arm64'),
            }
            parts = path.split('/')
            platform = parts[3] if len(parts) > 3 else ''
            if request.method != 'GET' or platform not in downloads or path not in (f'/api/device-client/{platform}', f'/api/device-client/{platform}/manifest'):
                fail(404, 'NOT_FOUND', '客户端下载接口不存在')
            relative, media_type, target_platform = downloads[platform]
            executable = ROOT / relative
            if executable.is_symlink() or not executable.is_file():
                fail(503, 'DEVICE_CLIENT_NOT_BUILT', '客户端尚未构建')
            if path.endswith('/manifest'):
                import asyncio
                def manifest():
                    import hashlib
                    hashed = hashlib.sha256()
                    with executable.open('rb') as source:
                        for chunk in iter(lambda: source.read(1024 * 1024), b''):
                            hashed.update(chunk)
                    metadata = json.loads((executable.parent / 'manifest.json').read_text())
                    result = {'filename': executable.name, 'size': executable.stat().st_size,
                              'sha256': hashed.hexdigest(), 'platform': target_platform, 'signed': False,
                              'version': metadata['version']}
                    if platform == 'macos':
                        artifact = next(item for item in metadata['artifacts'] if item['name'] == executable.name)
                        result.update(signed=artifact.get('signed') is True and artifact.get('sha256') == result['sha256'],
                                      notarized=False, minimumMacOS=artifact['minimumMacOS'], runtimeVerified=metadata.get('macOSRuntimeVerified', False))
                    return result
                return await asyncio.to_thread(manifest)
            return FileResponse(executable, media_type=media_type, filename=executable.name)
        if path == '/api/devices' or path.startswith('/api/devices/'):
            async with db.transaction() as c:
                actor = await authenticate(c, request)
                if mutation and not equal_token(request.headers.get('x-csrf-token'), actor['csrf_token']):
                    fail(403, 'CSRF_INVALID', '请求验证失效，请刷新后重试')
            limit = 16384 if path.endswith('/permissions') else 32768
            result = await devices.handle(actor, request.method, path, await body_json(request, limit=limit) if mutation else {})
            return JSONResponse(jsonable_encoder(result))
        if path.startswith('/api/network/') or path == '/api/admin/network' or path.startswith('/api/admin/network/'):
            from . import network as network_routes
            async with db.transaction() as c:
                actor = await authenticate(c, request)
                if mutation and not equal_token(request.headers.get('x-csrf-token'), actor['csrf_token']):
                    fail(403, 'CSRF_INVALID', '请求验证失效，请刷新后重试')
            result = await network_routes.handle(db, actor, request.method, path,
                await body_json(request) if mutation else {}, devices)
            if mutation:
                await network.reconcile()
            return JSONResponse(jsonable_encoder(result))
        if path == '/api/models/routing' or re.match(r'^/api/(?:profiles|runtime|runtimes)(?:/|$)', path):
            fail(410, 'FEATURE_REMOVED', 'Hermes 服务及相关功能已移除，请使用 Codex 工作空间')
        if path == '/api/login' and request.method == 'POST':
            if request.headers.get('origin') != canonical:
                fail(403, 'ORIGIN_INVALID', '登录需要同源请求')
            value, data = await login(db, request, await body_json(request), app.state.dummy_hash, enabled)
            response = JSONResponse(jsonable_encoder(data))
            response.set_cookie('hm_session', value, httponly=True, samesite='strict', secure=secure, max_age=43200)
            return response
        if path in ('/api/me/usage', '/api/me/autollm/verify') or re.fullmatch(r'/api/admin/users/[^/]+/(?:usage(?:/reset)?|autollm/retry)', path):
            from .autollm_usage import handle
            async with db.transaction() as c:
                actor = await authenticate(c, request)
                if mutation and not equal_token(request.headers.get('x-csrf-token'), actor['csrf_token']):
                    fail(403, 'CSRF_INVALID', '请求验证失效，请刷新后重试')
            return await handle(db, request, actor, await body_json(request) if mutation else {})
        if path == '/api/account/password' or path == '/api/models' or path.startswith('/api/models/'):
            async with db.transaction() as c:
                actor = await authenticate(c,request)
                if mutation and not equal_token(request.headers.get('x-csrf-token'),actor['csrf_token']):
                    fail(403,'CSRF_INVALID','请求验证失效，请刷新后重试')
            if path == '/api/account/password':
                if request.method != 'POST': fail(405,'METHOD_NOT_ALLOWED','请求方法不支持')
                from .account import change_password
                result = await change_password(db,actor,await body_json(request))
                response = JSONResponse(result)
                response.delete_cookie('hm_session',httponly=True,samesite='strict',secure=secure)
                return response
            from .models import handle
            result = await handle(db,actor,request.method,path,await body_json(request) if mutation else {})
            return JSONResponse(jsonable_encoder(result))
        if re.match(r'^/api/(?:admin/)?sites(?:/|$)', path):
            from . import sites as site_routes
            from .runtime_client import RuntimeError
            async with db.transaction() as c:
                actor = await authenticate(c, request)
                if mutation and not equal_token(request.headers.get('x-csrf-token'), actor['csrf_token']):
                    fail(403, 'CSRF_INVALID', '请求验证失效，请刷新后重试')
            if not enabled:
                fail(503, 'RUNTIME_DISABLED', '运行管理尚未启用')
            try:
                sites.runtime = worker.runtime
                result = await site_routes.handle(db, worker.runtime, sites, actor, request.method, path,
                    await body_json(request) if mutation else {})
                return JSONResponse(jsonable_encoder(result))
            except RuntimeError as error:
                site_routes.host_error(error)
        resource_match = re.fullmatch(r'/api/admin/resources(?:/([^/]+))?', path)
        if resource_match:
            from . import resources
            from .domain import admin, uid
            from .runtime_client import RuntimeError
            async with db.transaction() as c:
                actor = await authenticate(c, request)
                admin(actor)
                if mutation and not equal_token(request.headers.get('x-csrf-token'), actor['csrf_token']):
                    fail(403, 'CSRF_INVALID', '请求验证失效，请刷新后重试')
            if not enabled:
                fail(503, 'RUNTIME_DISABLED', '运行管理尚未启用')
            owner = resource_match[1]
            try:
                if request.method == 'GET' and not owner:
                    result = await resources.listing(db, worker.runtime, actor)
                elif request.method == 'PATCH' and owner:
                    result = await resources.update(db, worker.runtime, actor, uid(owner), await body_json(request))
                else:
                    fail(405, 'METHOD_NOT_ALLOWED', '请求方法不支持')
                return JSONResponse(jsonable_encoder(result))
            except RuntimeError as error:
                resources.host_error(error)
        if path == '/api/admin/global-agents':
            from . import global_guidance
            from .domain import admin
            async with db.transaction() as c:
                actor = await authenticate(c, request)
                admin(actor)
                if mutation and not equal_token(request.headers.get('x-csrf-token'), actor['csrf_token']):
                    fail(403, 'CSRF_INVALID', '请求验证失效，请刷新后重试')
            return await global_guidance.handle(db, actor, request.method,
                                               await body_json(request, limit=256 * 1024) if mutation else {})
        personalization_match = re.fullmatch(r'/api/codex/([^/]+)/personalization', path)
        if personalization_match:
            if not enabled:
                fail(503, 'RUNTIME_DISABLED', '运行管理尚未启用')
            from . import personalization
            async with db.transaction() as c:
                actor = await authenticate(c, request)
                if mutation and not equal_token(request.headers.get('x-csrf-token'), actor['csrf_token']):
                    fail(403, 'CSRF_INVALID', '请求验证失效，请刷新后重试')
            return await personalization.handle(db, worker.runtime, actor, personalization_match[1], request.method,
                                               await body_json(request, limit=256 * 1024) if mutation else {})
        extensions_match = re.fullmatch(r'/api/codex/([^/]+)/extensions(.*)', path)
        if extensions_match:
            if not enabled:
                fail(503, 'RUNTIME_DISABLED', '运行管理尚未启用')
            from . import extensions
            from .domain import uid
            async with db.transaction() as c:
                actor = await authenticate(c, request)
                if mutation and not equal_token(request.headers.get('x-csrf-token'), actor['csrf_token']):
                    fail(403, 'CSRF_INVALID', '请求验证失效，请刷新后重试')
            result = await extensions.handle(db, worker.runtime, actor, uid(extensions_match[1]),
                request.method, extensions_match[2], await body_json(request, limit=65536) if mutation else {})
            return JSONResponse(jsonable_encoder(result))
        if path == '/api/admin/codex-protocol' or path.startswith('/api/admin/codex-protocol/'):
            from . import codex_protocol as protocol_routes
            from .domain import admin
            async with db.transaction() as c:
                actor = await authenticate(c, request)
                admin(actor)
                if mutation and not equal_token(request.headers.get('x-csrf-token'), actor['csrf_token']):
                    fail(403, 'CSRF_INVALID', '请求验证失效，请刷新后重试')
            result = await protocol_routes.handle(db, actor, request.method, path,
                await body_json(request, limit=16384) if mutation else {}, query=request.query_params)
            return JSONResponse(jsonable_encoder(result))
        codex_chat_match = re.fullmatch(r'/api/codex/([^/]+)/chat(.*)', path)
        if codex_chat_match:
            if not enabled: fail(503, 'RUNTIME_DISABLED', '运行管理尚未启用')
            from .chat import handle
            from .domain import uid
            owner = uid(codex_chat_match[1])
            if request.query_params.get('store') == 'platform' and not app.state.chat_history_ready:
                fail(503, 'CHAT_HISTORY_UNAVAILABLE', '平台历史库尚未启用，请刷新页面')
            result = await handle(db, worker.runtime, request, owner, codex_chat_match[2],
                                  await body_json(request, limit=65536) if mutation else {}, authenticate, codex_owner=owner,
                                  history_updates=history_updates)
            return result if isinstance(result, StreamingResponse) else JSONResponse(jsonable_encoder(result))
        codex_match = re.fullmatch(r'/api/codex/([^/]+)/(status|initialize|restart|upgrade|configure)', path)
        if codex_match:
            if not enabled: fail(503, 'RUNTIME_DISABLED', '运行管理尚未启用')
            from . import codex
            from .domain import uid
            owner, action = uid(codex_match[1]), codex_match[2]
            async with db.transaction(policy=mutation) as c:
                actor = await authenticate(c, request)
                if mutation and not equal_token(request.headers.get('x-csrf-token'), actor['csrf_token']):
                    fail(403, 'CSRF_INVALID', '请求验证失效，请刷新后重试')
                if request.method == 'POST' and action != 'status':
                    body = await body_json(request)
                    if 'ownerId' in body: fail(400, 'INVALID_FIELD', '请通过目标路径指定所属用户')
                    return await codex.enqueue(c, actor, request, action, {**body, 'ownerId': owner})
            if request.method != 'GET' or action != 'status':
                fail(405, 'METHOD_NOT_ALLOWED', '请求方法不支持')
            try:
                if request.query_params.get('view') == 'chat' and app.state.chat_history_ready:
                    return await codex.chat_settings(db, actor, owner)
                return await codex.read(db, worker.runtime, actor, owner)
            except Exception as error:
                from .runtime_client import RuntimeError
                if isinstance(error, RuntimeError):
                    fail(503, error.code, 'Codex 运行环境暂不可用，请核对容器状态')
                raise
        if request.method == 'GET':
            async with db.transaction() as c:
                data = await read_route(c, await authenticate(c, request), path, enabled)
        elif request.method in ('POST', 'PATCH', 'DELETE'):
            body = await body_json(request)
            async with db.transaction(policy=True) as c:
                actor = await authenticate(c, request)
                if not equal_token(request.headers.get('x-csrf-token'), actor['csrf_token']):
                    fail(403, 'CSRF_INVALID', '请求验证失效，请刷新后重试')
                data = await mutate_route(c, actor, request, path, body, enabled)
            if enabled and path.startswith('/api/admin/'):
                environment.wake.set()
                sites.wake.set()
                devices.wake.set()
        else:
            fail(405, 'METHOD_NOT_ALLOWED', '请求方法不支持')
        response = JSONResponse(jsonable_encoder(data))
        if path == '/api/logout':
            response.delete_cookie('hm_session', httponly=True, samesite='strict', secure=secure)
        return response

    @app.api_route('/{path:path}', methods=['GET', 'HEAD'])
    async def frontend(path: str):
        # No arbitrary project files or source maps. SPA routes use the index;
        # only generated assets and explicit icon paths are public files.
        if not path or path == 'index.html' or path in ('profiles', 'operations', 'account', 'users', 'groups', 'audit', 'models', 'sites', 'devices', 'codex-protocol'):
            target = dist / 'index.html'
        elif path.startswith('assets/') and '..' not in path.split('/') and Path(path).suffix in ('.js', '.css', '.woff2', '.svg'):
            target = (dist / path).resolve()
            if not target.is_relative_to(dist.resolve()):
                fail(404, 'NOT_FOUND', '页面不存在')
        else:
            fail(404, 'NOT_FOUND', '页面不存在')
        if not target.is_file():
            fail(503, 'FRONTEND_NOT_BUILT', '前端尚未构建，请先执行 npm run build')
        return FileResponse(target)

    return app
