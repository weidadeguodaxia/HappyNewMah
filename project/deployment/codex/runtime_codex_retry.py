"""Bounded, private response buffering. Never release a failed attempt to Codex."""
import contextlib
import http.client
import json
import re
import socket
import tempfile
import threading
from model_errors import MAX_ERROR_BYTES, decode_error, error_code, retryable_error

RETRIES = 5
RETRY_DELAY = 5
MAX_RESPONSE = 32 * 1024 * 1024


class UpstreamError(Exception):
    def __init__(self, retryable=True, code=None):
        self.retryable = retryable
        self.code = code


class BufferedResponse:
    def __init__(self, response):
        self.status = response.status
        self.content_type = response.getheader('Content-Type', 'application/json')
        self.file = tempfile.SpooledTemporaryFile(max_size=1024 * 1024)
        self.size = 0

    def close(self):
        self.file.close()

    def read(self, response, cancelled):
        media = self.content_type.split(';')[0].strip().lower()
        if '\r' in self.content_type or '\n' in self.content_type or media not in ('application/json', 'text/event-stream'):
            raise UpstreamError()
        pending = b''
        completed = False
        while not cancelled.is_set():
            chunk = response.read1(65536)
            if not chunk:
                break
            self.size += len(chunk)
            if self.size > MAX_RESPONSE:
                raise UpstreamError(False)
            self.file.write(chunk)
            if media != 'text/event-stream':
                continue
            pending += chunk
            while True:
                boundary = re.search(rb'\r\n\r\n|\n\n|\r\r', pending)
                if boundary is None:
                    break
                frame, pending = pending[:boundary.start()], pending[boundary.end():]
                lines = [line[5:].lstrip(b' ') for line in frame.splitlines() if line.startswith(b'data:')]
                if not lines or lines == [b'[DONE]']:
                    continue
                event = json.loads(b'\n'.join(lines))
                if not isinstance(event, dict):
                    raise UpstreamError()
                kind = event.get('type')
                if kind in ('error', 'response.failed', 'response.incomplete'):
                    code = error_code(502, event.get('response', event))
                    raise UpstreamError(retryable_error(502, code), code)
                if kind == 'response.completed':
                    response_value = event.get('response')
                    completed = isinstance(response_value, dict) and response_value.get('status') == 'completed'
                    if not completed:
                        raise UpstreamError()
        if cancelled.is_set():
            raise UpstreamError(False)
        if media == 'text/event-stream':
            if not completed or pending.strip():
                raise UpstreamError()
        else:
            self.file.seek(0)
            value = json.load(self.file)
            if not isinstance(value, dict) or value.get('error') or value.get('status') in ('failed', 'incomplete'):
                code = error_code(502, value)
                raise UpstreamError(retryable_error(502, code), code)
        self.file.seek(0)


class PendingResponse:
    """One cancellable client request; each attempt has its own upstream budget."""
    def __init__(self, connect, body, authorization, retries=RETRIES):
        self.connect, self.body, self.authorization = connect, body, authorization
        self.retries = retries
        self.cancelled, self.done = threading.Event(), threading.Event()
        self.lock = threading.Lock()
        self.connection = self.response = self.result = None
        self.error_status = 502
        self.error_code = 'MODEL_UPSTREAM_UNAVAILABLE'
        self.exhausted = False
        self.worker = threading.Thread(target=self.run, daemon=True)

    def cancel(self):
        self.cancelled.set()
        # HTTPResponse may have detached a Connection:close socket. Shutdown
        # either owner to interrupt read1/getresponse without closing a buffer
        # concurrently with its reader.
        with self.lock:
            sock = getattr(self.connection, 'sock', None)
            if sock is None:
                sock = getattr(getattr(getattr(self.response, 'fp', None), 'raw', None), '_sock', None)
            if sock is not None:
                with contextlib.suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)

    def run(self):
        try:
            for attempt in range(self.retries + 1):
                if self.cancelled.is_set():
                    return
                connection = response = buffered = None
                self.error_status = 502
                self.error_code = 'MODEL_UPSTREAM_UNAVAILABLE'
                retryable = True
                try:
                    connection = self.connect()
                    with self.lock:
                        self.connection = connection
                    if self.cancelled.is_set():
                        return
                    connection.request('POST', '/v1/responses', body=self.body,
                        headers={'Authorization': self.authorization, 'Content-Type': 'application/json', 'Connection': 'close'})
                    response = connection.getresponse()
                    with self.lock:
                        self.response = response
                    if self.cancelled.is_set():
                        return
                    if response.status >= 400:
                        self.error_status = response.status
                        self.error_code = error_code(response.status)
                        retryable = retryable_error(response.status, self.error_code)
                        raw = response.read(MAX_ERROR_BYTES + 1)
                        self.error_code = error_code(response.status, decode_error(raw))
                        raise UpstreamError(retryable_error(response.status, self.error_code))
                    buffered = BufferedResponse(response)
                    buffered.read(response, self.cancelled)
                    self.result, buffered = buffered, None
                    return
                except UpstreamError as error:
                    retryable = error.retryable
                    if error.code is not None:
                        self.error_code = error.code
                except (OSError, ValueError, http.client.HTTPException):
                    pass
                finally:
                    with self.lock:
                        self.connection = self.response = None
                    if buffered is not None:
                        buffered.close()
                    if response is not None:
                        response.close()
                    if connection is not None:
                        connection.close()
                if not retryable or self.cancelled.is_set():
                    return
                if attempt == self.retries:
                    self.exhausted = self.retries > 0
                    return
                if self.cancelled.wait(RETRY_DELAY):
                    return
        finally:
            if self.cancelled.is_set() and self.result is not None:
                self.result.close()
            self.done.set()


def retries_for(payload):
    # Function/custom/namespace tools run in the client; hosted web search is
    # read-only. Hosted image/computer/MCP tools can act inside the vendor's
    # request and must retain their one-attempt policy.
    safe = ('function', 'custom', 'namespace', 'web_search', 'web_search_preview')
    choice = payload.get('tool_choice')
    if isinstance(choice, dict) and choice.get('type') not in safe:
        return 0
    tools = payload.get('tools') or []
    if not isinstance(tools, list) or any(not isinstance(tool, dict) or tool.get('type') not in safe for tool in tools):
        return 0
    return RETRIES
