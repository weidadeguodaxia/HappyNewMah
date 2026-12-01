"""Read-only history SSE with coalesced invalidation in the single manager."""
import asyncio
from contextlib import contextmanager, suppress
import json
import logging
import time

from fastapi.responses import StreamingResponse

from .domain import DomainError, fail

HEARTBEAT_SECONDS = 10
RECONCILE_SECONDS = 60
TERMINAL = ('completed', 'failed', 'interrupted', 'reconciliation_required')
VISIBLE_PAGE_SIZE = 10
MAX_NATIVE_PAGES = 32


class HistoryUpdates:
    def __init__(self):
        self.listeners = {}

    @contextmanager
    def watch(self, owner):
        key = str(owner)
        changed = asyncio.Event()
        self.listeners.setdefault(key, set()).add(changed)
        try:
            yield changed
        finally:
            self.listeners[key].discard(changed)
            if not self.listeners[key]:
                del self.listeners[key]

    def notify(self, owner):
        callback = getattr(self, 'on_notify', None)
        if callback:
            callback(owner)
        self.history_only(owner)

    def history_only(self, owner):
        for changed in self.listeners.get(str(owner), ()):
            changed.set()


def event(name, value):
    return 'event: ' + name + '\ndata: ' + json.dumps(value, ensure_ascii=False) + '\n\n'


def stream_history(request, updates, owner, read, authorize, follow=False, *, read_next=None, offset=0, batch=False):
    async def events():
        pending = None
        previous = None
        streamed = False
        # Subscribe before the read so a completion during it is not lost.
        with updates.watch(owner) as changed:
            try:
                while True:
                    changed.clear()
                    yield event('heartbeat', {})
                    position, collected, seen, pending_visible, positions = offset, [], {str(offset)}, [], []
                    for index in range(MAX_NATIVE_PAGES if batch else 1):
                        positions.append(position)
                        pending = asyncio.create_task(read() if index == 0 else read_next(position))
                        while True:
                            done, _ = await asyncio.wait({pending}, timeout=HEARTBEAT_SECONDS)
                            if await request.is_disconnected():
                                return
                            await authorize()
                            if done:
                                break
                            yield event('heartbeat', {})
                        value = pending.result()
                        pending = None
                        if batch:
                            # Hidden tool items must not cost another public
                            # HTTP round trip. Stream visible pages as found.
                            collected = value['messages'] + collected
                            next_position = value.get('nextOffset', 0)
                            if value.get('hasMore') and (not next_position or str(next_position) in seen):
                                fail(409, 'CHAT_HISTORY_STALLED', '历史分页没有进展，请刷新后重试')
                            more = bool(value.get('hasMore') and len(collected) < VISIBLE_PAGE_SIZE
                                        and index + 1 < MAX_NATIVE_PAGES)
                            value = {**value, 'messages': collected, 'pageOffset': position,
                                     'coveredOffsets': list(positions), 'loadingMore': more, 'nativePages': index + 1}
                        else:
                            more = False
                        signature = json.dumps(value, sort_keys=True, ensure_ascii=False)
                        # Empty middle pages only advance the private cursor;
                        # the first/final frames still expose batch state.
                        if signature != previous and (not more or not streamed and (
                                index == 0 or value['messages'] and pending_visible != value['messages'])):
                            yield event('messages', value)
                        if not more:
                            previous = signature
                        pending_visible = value.get('messages', [])
                        if not more:
                            break
                        position = next_position
                        seen.add(str(position))
                    streamed = True
                    if not follow:
                        yield event('done', {})
                        return
                    refresh_at = time.monotonic() + RECONCILE_SECONDS
                    while not changed.is_set() and time.monotonic() < refresh_at:
                        try:
                            await asyncio.wait_for(changed.wait(), min(HEARTBEAT_SECONDS, max(0, refresh_at - time.monotonic())))
                        except asyncio.TimeoutError:
                            pass
                        if await request.is_disconnected():
                            return
                        await authorize()
                        yield event('heartbeat', {})
            except DomainError as error:
                yield event('error', {'status': error.status, 'code': error.code, 'message': error.message})
            except Exception:
                logging.getLogger('happynewmah').warning('Chat history stream unavailable')
                yield event('error', {'status': 503, 'code': 'CHAT_UNAVAILABLE', 'message': '暂时无法读取会话，请稍后重试'})
            finally:
                if pending is not None:
                    pending.cancel()
                    with suppress(asyncio.CancelledError, Exception):
                        await pending

    return StreamingResponse(events(), media_type='text/event-stream',
                             headers={'X-Accel-Buffering': 'no', 'Cache-Control': 'no-store'})
