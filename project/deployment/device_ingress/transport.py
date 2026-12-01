#!/usr/bin/env python3
"""Bounded, read-only transport readiness check; not a device control service."""
import asyncio
from http import HTTPStatus
import json
import logging

from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

HEALTH = {'ok': True, 'scope': 'transport-probe'}


def process_request(connection, request):
    if request.path == '/health':
        response = connection.respond(HTTPStatus.OK, json.dumps(HEALTH) + '\n')
        response.headers['Content-Type'] = 'application/json'
    elif request.path == '/transport/probe' and request.headers.get('Upgrade', '').lower() == 'websocket':
        return None
    else:
        status = HTTPStatus.SERVICE_UNAVAILABLE if request.path in ('/device/connect', '/files') else HTTPStatus.NOT_FOUND
        response = connection.respond(status, 'Device operations are not enabled\n' if status == 503 else 'Not found\n')
    response.headers['Cache-Control'] = 'no-store'
    return response


async def probe(connection):
    try:
        message = await asyncio.wait_for(connection.recv(), timeout=5)
        if message != 'ping':
            await connection.close(1008, 'Only the transport ping is supported')
            return
        await connection.send(json.dumps({'type': 'pong', 'scope': 'transport-probe'}))
        await connection.close(1000, 'Transport check completed')
    except asyncio.TimeoutError:
        await connection.close(1008, 'Transport check expired')
    except ConnectionClosed:
        pass


async def main():
    # Never log client message content or handshake headers.
    logging.getLogger('websockets.server').setLevel(logging.CRITICAL)
    async with serve(probe, '127.0.0.1', 23988, process_request=process_request,
                     max_size=1024, max_queue=1, compression=None, open_timeout=5,
                     close_timeout=2, ping_interval=20, ping_timeout=20):
        await asyncio.Future()


if __name__ == '__main__':
    asyncio.run(main())
