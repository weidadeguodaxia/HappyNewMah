"""Private stdio harness for cross-language contract tests; never an HTTP route."""
import asyncio
import json
import os
import sys
from .db import Database
from .runtime import RuntimeWorker
from .runtime_client import RuntimeClient

async def main():
    socket = os.environ.get('HM_TEST_RUNTIME_SOCKET', '')
    schema = os.environ.get('DATABASE_SCHEMA', '')
    if not schema.startswith('hm_') or not socket.startswith('/tmp/hm-python-'):
        raise SystemExit('Isolated test schema/socket required')
    db = Database()
    await db.open()
    worker = RuntimeWorker(db, RuntimeClient(socket_path=socket))
    try:
        while True:
            line = await asyncio.to_thread(sys.stdin.readline)
            if not line:
                return
            command = json.loads(line)
            if command.get('command') != 'drain':
                raise ValueError('Unknown test command')
            await worker.drain()
            print(json.dumps({'ok': True}), flush=True)
    finally:
        await worker.close()
        await db.close()

asyncio.run(main())
