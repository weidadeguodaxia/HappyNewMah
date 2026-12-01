"""Verify bounded, integrity-checked publication of files from the device bridge."""
import base64
import hashlib
import importlib.machinery
import importlib.util
import json
from pathlib import Path
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / 'codex/bin/hnm-devices'
loader = importlib.machinery.SourceFileLoader('hnm_devices_cli_test', str(SCRIPT))
spec = importlib.util.spec_from_loader(loader.name, loader)
cli = importlib.util.module_from_spec(spec)
loader.exec_module(cli)


class AuthorizationWaitTests(unittest.TestCase):
    def test_default_minute_includes_creation_and_approval_returns_early(self):
        now = [100.0]
        calls = []
        task = {'ok': True, 'status': 200, 'result': {'task': {'id': 'task', 'state': 'awaiting_approval'}}}
        def request(action, params, **kwargs):
            calls.append((action, kwargs['timeout']))
            if action == 'task':
                now[0] += 40
                return task
            return {**task, 'result': {'task': {'id': 'task', 'state': 'succeeded'}}}
        with patch.object(cli.sys, 'argv', ['hnm-devices', 'task', '--device', '00000000-0000-0000-0000-000000000001', '--action', 'system.info']), patch.object(cli.time, 'monotonic', side_effect=lambda: now[0]), patch.object(cli, 'request', side_effect=request):
            result = cli.main()
        self.assertEqual(result['result']['task']['state'], 'succeeded')
        self.assertEqual(calls, [('task', 60), ('status', 20)])

    def test_expired_budget_does_not_poll_or_replay(self):
        initial = {'ok': True, 'status': 200, 'result': {'task': {'id': 'same', 'state': 'awaiting_approval'}}}
        with patch.object(cli.time, 'monotonic', return_value=61), patch.object(cli, 'request') as request:
            result = cli.wait('device', 'same', 60, started=0, initial=initial)
        self.assertEqual(result, initial)
        request.assert_not_called()

    def test_failed_status_read_preserves_task_and_reports_uncertainty(self):
        initial = {'ok': True, 'status': 200, 'result': {'task': {'id': 'same', 'state': 'awaiting_approval'}}}
        with patch.object(cli, 'request', side_effect=cli.Error('network interrupted', status=503)) as request:
            result = cli.wait('device', 'same', 60, initial=initial)
        self.assertEqual(result['result']['task']['id'], 'same')
        self.assertFalse(result['completed'])
        self.assertEqual(result['observationError']['message'], 'network interrupted')
        self.assertEqual(request.call_args.args[0], 'status')
        self.assertEqual(request.call_count, 1)


class DownloadTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.destination = self.root / 'download.bin'
        self.transfer_id = 'transfer-test'

    def mocked_request(self, content, *, sha256=None, transform=None, chunk_size=None):
        metadata = {'status': 'complete', 'size': len(content),
                    'sha256': sha256 or hashlib.sha256(content).hexdigest()}
        calls = []

        def request(action, params):
            if action == 'file.meta':
                self.assertEqual(params, {'transferId': self.transfer_id})
                return {'result': {'transfer': metadata, **({'readChunkSize': chunk_size} if chunk_size is not None else {})}}
            self.assertEqual(action, 'file.read')
            calls.append(params.copy())
            part = content[params['offset']:params['offset'] + params['length']]
            result = {'offset': params['offset'], 'size': len(part),
                      'data': base64.b64encode(part).decode()}
            if transform:
                transform(result)
            return {'result': result}
        return request, calls

    def assert_no_temporary_files(self):
        self.assertEqual(list(self.root.glob('.hnm-device-*')), [])

    def test_download_is_bounded_and_verified(self):
        content = bytes(range(256)) * 512 + b'!'
        request, calls = self.mocked_request(content)
        with patch.object(cli, 'request', side_effect=request):
            result = cli.save_file(self.transfer_id, self.destination)
        self.assertEqual(self.destination.read_bytes(), content)
        self.assertTrue(result['result']['sha256Verified'])
        self.assertEqual([call['offset'] for call in calls], [0, 65536, 131072])
        self.assertEqual([call['length'] for call in calls], [65536, 65536, 1])
        self.assertTrue(all(call['transferId'] == self.transfer_id for call in calls))
        self.assert_no_temporary_files()

    def test_empty_file_does_not_request_chunks(self):
        request, calls = self.mocked_request(b'')
        with patch.object(cli, 'request', side_effect=request):
            result = cli.save_file(self.transfer_id, self.destination)
        self.assertEqual(self.destination.read_bytes(), b'')
        self.assertTrue(result['result']['sha256Verified'])
        self.assertEqual(calls, [])
        self.assert_no_temporary_files()

    def test_negotiated_large_reads_remove_fixed_wait_and_keep_integrity(self):
        content = bytes(range(256)) * 11000
        request, calls = self.mocked_request(content, chunk_size=1024 * 1024)
        with patch.object(cli, 'request', side_effect=request), patch.object(cli.time, 'sleep') as sleep:
            result = cli.save_file(self.transfer_id, self.destination)
        self.assertEqual([c['offset'] for c in calls], [0, 1024 * 1024, 2 * 1024 * 1024])
        self.assertTrue(all(0 < c['length'] <= 1024 * 1024 for c in calls))
        self.assertTrue(result['result']['sha256Verified'])
        self.assertEqual(self.destination.read_bytes(), content)
        sleep.assert_not_called()
        self.assert_no_temporary_files()

    def test_invalid_negotiated_chunk_size_never_starts_download(self):
        for chunk_size in (True, 1, 1024 * 1024 + 1, '1048576'):
            with self.subTest(chunk_size=chunk_size):
                request, calls = self.mocked_request(b'abc', chunk_size=chunk_size)
                with patch.object(cli, 'request', side_effect=request), self.assertRaises(cli.Error):
                    cli.save_file(self.transfer_id, self.destination)
                self.assertEqual(calls, [])
                self.assertFalse(self.destination.exists())

    def test_rate_limited_chunk_resumes_same_offset_and_verifies(self):
        content = bytes(range(256)) * 512
        normal, calls = self.mocked_request(content)
        attempts = []
        # Simulate a limit after a successfully saved first chunk.
        def limited(action, params):
            if action == 'file.read' and params['offset'] == 65536 and attempts.count(65536) == 0:
                attempts.append(65536)
                raise cli.Error('busy', code='DEVICE_AGENT_RATE_LIMITED', status=429)
            if action == 'file.read': attempts.append(params['offset'])
            return normal(action, params)
        with patch.object(cli, 'request', side_effect=limited), patch.object(cli.time, 'sleep') as sleep:
            result = cli.save_file(self.transfer_id, self.destination)
        self.assertEqual(attempts, [0, 65536, 65536])
        self.assertEqual([c['offset'] for c in calls], [0, 65536])
        self.assertEqual(sleep.call_count, 2)  # paced next chunk plus one retry
        self.assertTrue(result['result']['sha256Verified'])
        self.assertEqual(self.destination.read_bytes(), content)
        self.assert_no_temporary_files()

    def test_file_retry_is_bounded_and_only_for_transient_errors(self):
        for error, expected_calls in [(cli.Error('rate', code='DEVICE_AGENT_RATE_LIMITED', status=429), 6),
                                      (cli.Error('busy', code='DEVICE_AGENT_BUSY', status=429), 6),
                                      (cli.Error('other rate', code='OTHER', status=429), 1),
                                      (cli.Error('network', status=503), 6),
                                      (cli.Error('other unavailable', code='OTHER', status=503), 1)]:
            with self.subTest(error=error.value):
                with patch.object(cli, 'request', side_effect=error) as request, patch.object(cli.time, 'sleep'):
                    with self.assertRaises(cli.Error):
                        cli.file_request('file.read', {'transferId': self.transfer_id, 'offset': 42, 'length': 1})
                self.assertEqual(request.call_count, expected_calls)
                self.assertTrue(all(call.args[1]['offset'] == 42 for call in request.call_args_list))

    def test_wrong_digest_never_publishes_and_cleans_temp(self):
        request, _ = self.mocked_request(b'contents', sha256='0' * 64)
        with patch.object(cli, 'request', side_effect=request), self.assertRaises(cli.Error):
            cli.save_file(self.transfer_id, self.destination)
        self.assertFalse(self.destination.exists())
        self.assert_no_temporary_files()

    def test_existing_target_is_not_overwritten(self):
        self.destination.write_bytes(b'existing')
        request, calls = self.mocked_request(b'new')
        with patch.object(cli, 'request', side_effect=request), self.assertRaises(cli.Error):
            cli.save_file(self.transfer_id, self.destination)
        self.assertEqual(self.destination.read_bytes(), b'existing')
        self.assertEqual(calls, [])
        self.assert_no_temporary_files()

    def test_target_created_during_download_is_not_overwritten(self):
        request, _ = self.mocked_request(b'new')
        original_link = cli.os.link

        def competing_link(source, destination):
            self.destination.write_bytes(b'competitor')
            return original_link(source, destination)

        with patch.object(cli, 'request', side_effect=request), patch.object(cli.os, 'link', side_effect=competing_link):
            with self.assertRaises(FileExistsError):
                cli.save_file(self.transfer_id, self.destination)
        self.assertEqual(self.destination.read_bytes(), b'competitor')
        self.assert_no_temporary_files()

    def test_invalid_chunks_never_publish(self):
        cases = [
            {'offset': 1},
            {'size': 99},
            {'size': 0, 'data': ''},
            {'size': 4, 'data': base64.b64encode(b'tool').decode()},
            {'data': '%%%invalid-base64%%%'}
        ]
        for invalid in cases:
            with self.subTest(invalid=invalid):
                request, _ = self.mocked_request(b'abc', transform=lambda result: result.update(invalid))
                with patch.object(cli, 'request', side_effect=request):
                    with self.assertRaises((cli.Error, ValueError)):
                        cli.save_file(self.transfer_id, self.destination)
                self.assertFalse(self.destination.exists())
                self.assert_no_temporary_files()

    def test_incomplete_or_unbounded_metadata_is_rejected(self):
        for metadata in ({'status': 'uploading', 'size': 1}, {'status': 'complete', 'size': -1},
                         {'status': 'complete', 'size': 2 * 1024 ** 3 + 1},
                         {'status': 'complete', 'size': True}):
            with self.subTest(metadata=metadata):
                with patch.object(cli, 'request', return_value={'result': {'transfer': metadata}}):
                    with self.assertRaises(cli.Error):
                        cli.save_file(self.transfer_id, self.destination)
                self.assertFalse(self.destination.exists())
                self.assert_no_temporary_files()


class HelperTests(unittest.TestCase):
    device = '00000000-0000-0000-0000-000000000001'
    transfer = '00000000-0000-0000-0000-000000000002'
    points = [{'x': 100, 'y': 200}, {'x': 300, 'y': 400}, {'x': 200, 'y': 300}]

    def setUp(self):
        self.calls = []
        self.task_count = 0

    def response(self, action, params, **kwargs):
        self.calls.append((action, params))
        if action == 'list':
            return {'result': {'devices': [{'id': self.device, 'online': True, 'enabled': True}]}}
        self.assertEqual(action, 'task')
        self.task_count += 1
        data = {'transferId': self.transfer} if params['action'] == 'desktop.screenshot' else {}
        return {'ok': True, 'status': 200, 'result': {'task': {
            'id': str(self.task_count), 'state': 'succeeded', 'result': data}}}

    def actions(self):
        return [params['action'] for action, params in self.calls if action == 'task']

    def test_observe_captures_once_and_verifies_same_transfer(self):
        content = b'screen bytes'
        normal, chunks = DownloadTests.mocked_request(self, content, chunk_size=1024 * 1024)
        self.transfer_id = self.transfer
        def response(action, params, **kwargs):
            if action.startswith('file.'):
                return normal(action, params)
            return self.response(action, params, **kwargs)
        with tempfile.TemporaryDirectory() as directory, patch.object(cli, 'request', side_effect=response):
            path = Path(directory) / 'screen.png'
            result = cli.observe(self.device, path)
            self.assertEqual(path.read_bytes(), content)
        self.assertTrue(result['ok'])
        self.assertTrue(result['result']['sha256Verified'])
        self.assertEqual(result['result']['transferId'], self.transfer)
        self.assertEqual(self.actions(), ['system.info', 'desktop.screenshot'])
        self.assertEqual(chunks[0]['transferId'], self.transfer)

    def test_observe_save_errors_preserve_task_and_transfer_without_recapture(self):
        for error in (OSError('private/path'), ValueError('bad data'), cli.Error('digest failed')):
            with self.subTest(error=type(error)), tempfile.TemporaryDirectory() as directory:
                self.calls = []
                with patch.object(cli, 'request', side_effect=self.response), patch.object(cli, 'save_file', side_effect=error):
                    result = cli.observe(self.device, Path(directory) / 'screen.png')
                self.assertFalse(result['ok'])
                self.assertEqual(result['result']['transferId'], self.transfer)
                self.assertIn('taskId', result['result']['steps'][-1])
                self.assertEqual(self.actions(), ['system.info', 'desktop.screenshot'])
                self.assertNotIn('private/path', str(result))

    def test_observe_existing_file_never_calls_device(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(cli, 'request') as request:
            path = Path(directory) / 'existing'
            path.touch()
            with self.assertRaises(cli.Error):
                cli.observe(self.device, path)
            request.assert_not_called()

    def test_offline_or_disabled_device_never_creates_tasks(self):
        for flag in ('online', 'enabled'):
            def response(action, params, **kwargs):
                value = self.response(action, params, **kwargs)
                value['result']['devices'][0][flag] = False
                return value
            with self.subTest(flag=flag), patch.object(cli, 'request', side_effect=response):
                result = cli.move_sequence(self.device, self.points)
            self.assertFalse(result['ok'])
            self.assertEqual(result['result']['steps'], [])

    def test_move_sequence_three_points_is_serial_and_ends_session(self):
        with patch.object(cli, 'request', side_effect=self.response):
            result = cli.move_sequence(self.device, self.points)
        self.assertTrue(result['ok'])
        self.assertEqual(result['result']['completedMoves'], 3)
        self.assertTrue(result['result']['sessionEnded'])
        self.assertEqual(self.actions(), ['desktop.session.start'] + ['desktop.move'] * 3 + ['desktop.session.end'])
        sent = [params['params'] for action, params in self.calls if action == 'task' and params['action'] == 'desktop.move']
        self.assertEqual(sent, self.points)
        ids = [params['requestId'] for action, params in self.calls if action == 'task']
        self.assertEqual(len(ids), len(set(ids)))

    def test_failed_middle_move_stops_and_still_attempts_end(self):
        def response(action, params, **kwargs):
            value = self.response(action, params, **kwargs)
            if action == 'task' and self.task_count == 3:
                value['result']['task'].update(state='failed', error='cannot move')
            if action == 'task' and params['action'] == 'desktop.session.end':
                raise cli.Error('end unavailable', status=503)
            return value
        with patch.object(cli, 'request', side_effect=response):
            result = cli.move_sequence(self.device, self.points)
        self.assertFalse(result['ok'])
        self.assertEqual(result['result']['completedMoves'], 1)
        self.assertFalse(result['result']['sessionEnded'])
        self.assertEqual(result['result']['steps'][-1]['state'], 'failed')
        self.assertIn('cleanupError', result['result'])
        self.assertEqual(self.actions(), ['desktop.session.start', 'desktop.move', 'desktop.move', 'desktop.session.end'])

    def test_start_rejected_has_no_moves_or_session_end(self):
        def response(action, params, **kwargs):
            if action == 'task':
                raise cli.Error('busy', status=409)
            return self.response(action, params, **kwargs)
        with patch.object(cli, 'request', side_effect=response):
            result = cli.move_sequence(self.device, self.points)
        self.assertFalse(result['ok'])
        self.assertEqual(result['result']['steps'][0]['state'], 'rejected')
        self.assertIn('requestId', result['result']['steps'][0])
        self.assertEqual(result['result']['cleanup'], [])

    def test_unknown_creation_is_not_replayed_and_attempts_cleanup(self):
        def response(action, params, **kwargs):
            value = self.response(action, params, **kwargs)
            if action == 'task' and params['action'] == 'desktop.move':
                raise cli.Error('network unknown', status=503)
            return value
        with patch.object(cli, 'request', side_effect=response):
            result = cli.move_sequence(self.device, self.points)
        self.assertFalse(result['ok'])
        self.assertEqual(result['result']['completedMoves'], 0)
        self.assertEqual(result['result']['steps'][-1]['state'], 'unknown')
        self.assertTrue(result['result']['sessionEnded'])
        self.assertEqual(self.actions(), ['desktop.session.start', 'desktop.move', 'desktop.session.end'])

    def test_unsettled_move_cancel_failure_still_attempts_end(self):
        def response(action, params, **kwargs):
            if action == 'cancel':
                raise cli.Error('cancel unavailable', status=503)
            value = self.response(action, params, **kwargs)
            if action == 'task' and params['action'] == 'desktop.move':
                value['result']['task']['state'] = 'running'
            return value
        def wait(device, task, seconds, *, started=None, initial=None):
            if initial['result']['task']['state'] == 'running':
                return dict(initial, observationError={'code': 'NETWORK', 'message': 'unknown'})
            return initial
        with patch.object(cli, 'request', side_effect=response), patch.object(cli, 'wait', side_effect=wait):
            result = cli.move_sequence(self.device, self.points)
        self.assertFalse(result['ok'])
        self.assertEqual(result['result']['completedMoves'], 0)
        self.assertIn('cancelError', result['result'])
        self.assertIn('observationError', result['result']['steps'][-1])
        self.assertTrue(result['result']['sessionEnded'])

    def test_cancel_ack_is_not_reported_as_stopped(self):
        def response(action, params, **kwargs):
            if action == 'cancel':
                return {'result': {'task': {'id': params['taskId'], 'state': 'running'}}}
            value = self.response(action, params, **kwargs)
            if action == 'task' and params['action'] == 'desktop.move':
                value['result']['task']['state'] = 'running'
            return value
        with patch.object(cli, 'request', side_effect=response), patch.object(cli, 'wait', side_effect=lambda *a, **kw: kw['initial']):
            result = cli.move_sequence(self.device, self.points)
        self.assertFalse(result['ok'])
        self.assertEqual(result['result']['cancelledTask']['state'], 'running')
        self.assertEqual(result['result']['completedMoves'], 0)

    def test_move_sequence_rejects_invalid_points_before_remote_calls(self):
        for points in ([], self.points * 4, {}, [True], [{'x': True, 'y': 2}],
                       [{'x': 1, 'y': 2, 'extra': 3}], [{'x': 65537, 'y': 0}], [{'x': 1.5, 'y': 2}]):
            with self.subTest(points=points), patch.object(cli, 'request') as request:
                with self.assertRaises(cli.Error):
                    cli.move_sequence(self.device, points)
                request.assert_not_called()


class ResponseBoundsTests(unittest.TestCase):
    def call_with_unix_response(self, payload, action='file.meta'):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / 'bridge.sock')
            listener = socket.socket(socket.AF_UNIX)
            listener.bind(path)
            listener.listen(1)
            listener.settimeout(5)
            server_errors = []

            def serve():
                try:
                    with listener.accept()[0] as connection:
                        while not connection.recv(4096).endswith(b'\n'):
                            pass
                        try:
                            connection.sendall(payload)
                        except (BrokenPipeError, ConnectionResetError):
                            pass
                except OSError as error:
                    server_errors.append(error)
                finally:
                    listener.close()

            server = threading.Thread(target=serve, daemon=True)
            server.start()
            try:
                with patch.object(cli, 'SOCKET', path):
                    with self.assertRaises(cli.Error) as captured:
                        cli.request(action, {'transferId': 'example'})
                self.assertEqual(captured.exception.value['status'], 502)
                self.assertLess(len(json.dumps(captured.exception.value, ensure_ascii=False)), 512)
                self.assertNotIn('secret-marker', json.dumps(captured.exception.value))
            finally:
                server.join(timeout=6)
            self.assertFalse(server.is_alive())
            self.assertEqual(server_errors, [])

    def test_oversized_unix_response_is_bounded(self):
        self.call_with_unix_response(b'secret-marker' + b'x' * cli.MAX_RESPONSE)

    def test_large_file_response_is_allowed_only_for_file_reads_and_still_bounded(self):
        content = bytes(range(256)) * 4096
        value = {'ok': True, 'status': 200, 'result': {'data': base64.b64encode(content).decode()}}
        raw = json.dumps(value).encode() + b'\n'
        fake_socket = unittest.mock.MagicMock()
        fake_socket.__enter__.return_value.recv.side_effect = [raw[i:i+65536] for i in range(0, len(raw), 65536)]
        with patch.object(cli.socket, 'socket', return_value=fake_socket):
            result = cli.request('file.read', {'transferId': 'example', 'offset': 0, 'length': len(content)})
        self.assertEqual(result, value)
        self.call_with_unix_response(raw)
        self.call_with_unix_response(b'secret-marker' + b'x' * cli.MAX_FILE_RESPONSE, action='file.read')

    def test_truncated_unix_response_is_rejected(self):
        self.call_with_unix_response(b'{"secret-marker":')

    def test_extra_data_after_json_response_is_rejected(self):
        fake_socket = unittest.mock.MagicMock()
        fake_socket.__enter__.return_value.recv.return_value = b'{"ok":true,"status":200,"result":{}}\nextra'
        with patch.object(cli.socket, 'socket', return_value=fake_socket):
            with self.assertRaises(cli.Error) as captured:
                cli.request('whoami', {})
        self.assertEqual(captured.exception.value['status'], 502)

    def test_request_size_is_bounded_before_socket_connect(self):
        with patch.object(cli.socket, 'socket') as factory:
            with self.assertRaises(cli.Error):
                cli.request('task', {'value': 'x' * cli.MAX_REQUEST})
        factory.assert_not_called()


if __name__ == '__main__':
    unittest.main()
