"""Bounded model-chat wire helpers; no tenant-selected executable or URL."""
import json
import os
import selectors
import subprocess
import tempfile
import time

MAX_STREAM = 4 * 1024 * 1024
MAX_FRAME = 65536
STREAM_TIMEOUT = 180


class StreamError(Exception):
    pass


def validate_messages(messages):
    if not isinstance(messages, list) or not 1 <= len(messages) <= 128:
        raise ValueError('Invalid messages')
    total = 0
    for message in messages:
        if (not isinstance(message, dict) or set(message) != {'role', 'content'}
                or message['role'] not in ('user', 'assistant')
                or not isinstance(message['content'], str)):
            raise ValueError('Invalid messages')
        size = len(message['content'].encode('utf-8'))
        if size > 60000:
            raise ValueError('Message too large')
        total += size
    if total > 64000:
        raise ValueError('Messages too large')
    return messages


def clean_frame(frame):
    if not isinstance(frame, dict):
        raise StreamError()
    kind = frame.get('type')
    if kind == 'delta' and isinstance(frame.get('text'), str):
        return {'type': 'delta', 'text': frame['text']}
    if kind == 'done':
        usage = frame.get('usage') or {}
        if not isinstance(usage, dict):
            raise StreamError()
        # Never forward arbitrary runtime/provider metadata or exception strings.
        return {'type': 'done', 'usage': {key: usage[key] for key in
                ('prompt_tokens', 'completion_tokens', 'total_tokens')
                if type(usage.get(key)) is int and 0 <= usage[key] <= 10**12}}
    raise StreamError()


def docker_stream(args, data, *, timeout=STREAM_TIMEOUT, max_bytes=MAX_STREAM):
    """Yield NDJSON frames as they arrive; never accumulate a whole response.

    stderr is discarded, stdin is a bounded file (no pipe deadlocks). Closing
    the iterator or a client disconnect kills/reaps the docker CLI. The runtime
    helper also has its own deadline, since Docker exec is not a process group.
    """
    argv = ['/usr/bin/docker', '--host', 'unix:///var/run/docker.sock', *args]
    env = {'PATH': '/usr/bin:/bin', 'HOME': '/root', 'LANG': 'C.UTF-8'}
    with tempfile.TemporaryFile() as stdin:
        stdin.write(data)
        stdin.seek(0)
        process = subprocess.Popen(argv, stdin=stdin, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, env=env, shell=False)
        try:
            deadline, total, pending, done = time.monotonic() + timeout, 0, bytearray(), None
            with selectors.DefaultSelector() as selector:
                os.set_blocking(process.stdout.fileno(), False)
                selector.register(process.stdout, selectors.EVENT_READ)
                while selector.get_map():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise StreamError()
                    for key, _ in selector.select(min(remaining, 0.2)):
                        block = os.read(key.fileobj.fileno(), 8192)
                        if not block:
                            selector.unregister(key.fileobj)
                            continue
                        total += len(block)
                        if total > max_bytes:
                            raise StreamError()
                        pending.extend(block)
                        while b'\n' in pending:
                            line, _, rest = pending.partition(b'\n')
                            pending = bytearray(rest)
                            if len(line) > MAX_FRAME or done is not None:
                                raise StreamError()
                            frame = clean_frame(json.loads(line))
                            if frame['type'] == 'done':
                                done = frame
                            else:
                                yield frame
                        if len(pending) > MAX_FRAME:
                            raise StreamError()
            if pending or done is None or time.monotonic() >= deadline:
                raise StreamError()
            if process.wait(timeout=max(0.001, deadline - time.monotonic())) != 0:
                raise StreamError()
            yield done
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            process.stdout.close()
