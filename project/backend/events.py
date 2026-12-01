"""One authenticated SSE channel for platform liveness and device approvals."""
import asyncio
import json
import logging
import time
from contextlib import nullcontext
from datetime import datetime, timezone

from fastapi.encoders import jsonable_encoder
from fastapi.responses import StreamingResponse

from .domain import DomainError
from .service import authenticate, session_view

HEARTBEAT_SECONDS = 10


def event(name, value):
    return 'event: ' + name + '\ndata: ' + json.dumps(jsonable_encoder(value), ensure_ascii=False) + '\n\n'


async def stream_events(db, devices, request, *, changes=None, runtime_enabled=True):
    # Fail with a normal HTTP 401 before starting an unauthenticated stream.
    async with db.transaction() as c:
        actor = await authenticate(c, request)

    async def events():
        previous = None
        policy = None
        heartbeat_at = 0
        refresh = True
        previous_session = None
        # Subscribe before reading the initial snapshot to avoid a lost update.
        with devices.watch_authorization(actor['id']) as changed, (
                changes.watch(actor['id'], actor['role'] == 'admin') if changes else nullcontext(None)) as resources:
            try:
                while True:
                    if await request.is_disconnected():
                        return
                    refresh = refresh or changed.is_set()
                    changed.clear()
                    async with db.transaction() as c:
                        fresh = await authenticate(c, request)
                    current_policy = (fresh['authorization_version'], fresh['policy_version'],
                                      fresh['permissions'].get('startProfile', False), fresh['role'])
                    refresh = refresh or policy != current_policy
                    policy = current_policy
                    if time.monotonic() >= heartbeat_at:
                        yield event('platform', {'ok': True, 'serverTime': datetime.now(timezone.utc)})
                        heartbeat_at = time.monotonic() + HEARTBEAT_SECONDS
                    if resources:
                        snapshot = session_view(fresh, runtime_enabled)
                        signature = json.dumps(jsonable_encoder(snapshot), sort_keys=True)
                        if signature != previous_session:
                            yield event('session', snapshot)
                            previous_session = signature
                        notices = resources.take(fresh['role'] == 'admin')
                        if notices:
                            yield event('invalidate', {'changes': notices})
                    if refresh:
                        try:
                            value = await devices.authorization_waits(fresh)
                            value['available'] = True
                        except DomainError as error:
                            if error.status != 403:
                                raise
                            value = {'waits': [], 'available': False, 'serverTime': datetime.now(timezone.utc)}
                        # serverTime changes on every snapshot; compare only the
                        # observed state. A reconnect always sends a full snapshot.
                        signature = json.dumps(jsonable_encoder([value['waits'], value['available']]), sort_keys=True)
                        if signature != previous:
                            yield event('authorization-waits', value)
                            previous = signature
                    waits = [asyncio.create_task(changed.wait())]
                    if resources:
                        waits.append(asyncio.create_task(resources.changed.wait()))
                    try:
                        await asyncio.wait(waits, timeout=max(0, heartbeat_at - time.monotonic()),
                                           return_when=asyncio.FIRST_COMPLETED)
                        refresh = changed.is_set()
                    finally:
                        for pending in waits:
                            pending.cancel()
                        await asyncio.gather(*waits, return_exceptions=True)
            except DomainError as error:
                yield event('auth-error', {'status': error.status, 'code': error.code, 'message': error.message})
            except Exception:
                logging.getLogger('happynewmah').warning('Platform event stream unavailable')
                yield event('platform', {'ok': False})

    return StreamingResponse(events(), media_type='text/event-stream',
                             headers={'X-Accel-Buffering': 'no', 'Cache-Control': 'no-store'})
