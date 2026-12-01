"""Protocol compatibility, privacy, durable ACK/retry and administrator access."""
import hashlib
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

import pytest

from deployment.codex.runtime_protocol import Observer, ShapeError, catalog, validate_shape
from backend.codex_protocol import ProtocolCollector, ingest, sync_catalog, validate_diagnostics


@pytest.mark.parametrize('version', ['0.164.0', '0.166.0', '0.170.0'])
def test_generated_catalog_covers_nested_items_requests_and_responses(version):
    entries = [entry for entry in catalog() if entry['version'] == version]
    assert len(entries) == (126 if version == '0.170.0' else 125)
    assert {entry['kind'] for entry in entries} == {'notification', 'request', 'item', 'response'}
    policies = {(entry['kind'], entry['eventType']): entry['policy'] for entry in entries}
    assert policies['notification', 'item/reasoning/textDelta'] == 'ignored'
    assert policies['request', 'item/tool/requestUserInput'] == 'unsupported'
    assert policies['request', 'item/fileChange/requestApproval'] == 'supported'
    assert policies['response', 'thread/items/list'] == 'supported'


def test_unknown_events_are_hashed_and_outbox_survives_restart_and_late_ack(tmp_path):
    secret = 'private-token-with-user-message'
    observer = Observer(tmp_path, '0.166.0')
    event = {'method': 'vendor/' + secret, 'params': {'message': secret}}
    assert observer.notification(event) is True
    initial = observer.export()
    validate_diagnostics(initial)
    assert secret not in json.dumps(initial)
    observer.notification(event)
    observer.ack([{'id': initial['records'][0]['id'], 'count': 1}])
    pending = observer.export()
    assert pending['records'][0]['count'] == 2
    assert pending['sourceId'] == initial['sourceId']
    observer.close()
    restored = Observer(tmp_path, '0.166.0')
    assert restored.export() == pending
    restored.ack([{'id': initial['records'][0]['id'], 'count': 2}])
    assert restored.export()['records'] == []
    with sqlite3.connect(tmp_path / 'protocol-events.sqlite3') as db:
        assert secret not in json.dumps(db.execute('SELECT data FROM outbox').fetchall())
    restored.close()


@pytest.mark.parametrize('version', ['0.164.0', '0.166.0', '0.170.0'])
def test_known_text_does_not_enter_outbox_and_invalid_terminal_is_rejected(tmp_path, version):
    observer = Observer(tmp_path, version)
    assert observer.notification({'method': 'item/agentMessage/delta', 'params': {'threadId': 'thread', 'turnId': 'turn', 'itemId': 'item', 'delta': 'private-text'}})
    assert observer.export()['records'] == []
    assert observer.notification({'method': 'turn/completed', 'params': {'threadId': 'thread', 'turn': 'private-token'}}) is False
    record = observer.export()['records'][0]
    assert record['eventType'] == 'turn/completed' and record['issue'] == 'invalid_shape'
    assert record['field'] == 'params.turn'
    assert 'private-token' not in json.dumps(observer.export())
    validate_diagnostics(observer.export())
    observer.close()


def test_unknown_items_and_unsupported_interactions_are_distinct(tmp_path):
    observer = Observer(tmp_path, '0.166.0')
    assert observer.response('thread/items/list', {'data': [{'item': {'type': 'private-new-item', 'id': 'x'}, 'turnId': 'turn'}], 'nextCursor': None}) is False
    assert observer.notification({'id': 1, 'method': 'item/tool/requestUserInput', 'params': {'threadId': 't', 'turnId': 'u', 'itemId': 'i', 'questions': [], 'isBlocking': True}}) is False
    issues = {record['issue'] for record in observer.export()['records']}
    assert issues == {'unknown_item_type', 'unsupported_interaction'}
    assert 'private-new-item' not in json.dumps(observer.export())
    validate_diagnostics(observer.export())
    observer.close()


def test_invalid_envelope_boolean_schema_and_future_version_are_safe(tmp_path):
    validate_shape({'arbitrary': 'value'}, True, {})
    with pytest.raises(ShapeError):
        validate_shape({}, False, {})
    observer = Observer(tmp_path, '0.166.0')
    assert observer.notification(['private-token']) is False
    validate_diagnostics(observer.export())
    assert 'private-token' not in json.dumps(observer.export())
    observer.close()
    unknown = Observer(tmp_path / 'future', '0.999.0')
    assert unknown.notification({'method': 'turn/completed'}) is False
    assert unknown.export()['records'][0]['version'] == 'unknown'
    validate_diagnostics(unknown.export())
    unknown.close()


def test_installed_or_upgraded_release_refreshes_baseline_without_new_outbox(tmp_path):
    observer = Observer(tmp_path)
    assert observer.version == 'unknown'
    source = observer.source
    for version in ('0.164.0', '0.166.0', '0.170.0'):
        target = tmp_path / 'releases' / version
        target.mkdir(parents=True)
        (tmp_path / 'current').unlink(missing_ok=True)
        (tmp_path / 'current').symlink_to(target)
        observer.refresh_version()
        assert observer.version == version and observer.baseline['version'] == version
        assert observer.source == source
    observer.close()


def test_outbox_is_bounded_and_overflow_reported(tmp_path):
    observer = Observer(tmp_path, '0.166.0')
    for index in range(530):
        observer.notification({'method': f'unknown/{index}'})
    assert len(observer.records) == 513
    assert any(record['issue'] == 'capacity_exceeded' for record in observer.records.values())
    assert len(json.dumps(observer.export()).encode()) < 8192
    observer.close()


@pytest.mark.parametrize('field', ['eventType', 'field', 'version', 'adapter'])
def test_tenant_cannot_splice_raw_values_into_admin_diagnostics(tmp_path, field):
    observer = Observer(tmp_path, '0.166.0')
    observer.notification({'method': 'unknown/vendor'})
    value = observer.export()
    value['records'][0][field] = 'private-token'
    with pytest.raises(ValueError):
        validate_diagnostics(value)
    observer.close()


async def _login(client, password):
    response = await client.post('/api/login', headers={'Origin': 'http://127.0.0.1:4174'}, json={'username': 'test_admin', 'password': password})
    assert response.status_code == 200
    return {'Origin': 'http://127.0.0.1:4174', 'X-CSRF-Token': response.json()['csrfToken']}


async def test_catalog_route_admin_only_and_catalog_filters(app_client):
    app, client, actor, password = app_client
    base = '/api/admin/codex-protocol'
    assert (await client.get(base + '/summary')).status_code == 401
    await sync_catalog(app.state.db)
    await _login(client, password)
    summary = (await client.get(base + '/summary')).json()
    assert summary['catalogCount'] == 376 and summary['pendingCount'] == 0
    response = await client.get(base + '/catalog?version=0.166.0&policy=unsupported')
    assert response.status_code == 200
    assert response.json()['entries'] and all(row['version'] == '0.166.0' and row['policy'] == 'unsupported' for row in response.json()['entries'])
    assert (await client.get(base + '/catalog?offset=-1')).status_code == 400
    await app.state.db.query("UPDATE users SET role='user' WHERE id=$1", [actor['id']])
    assert (await client.get(base + '/summary')).status_code == 403


async def test_duplicate_delivery_resolve_race_recurrence_and_csrf(app_client, tmp_path):
    app, client, actor, password = app_client
    headers = await _login(client, password)
    owner, base = str(actor['id']), '/api/admin/codex-protocol'
    observer = Observer(tmp_path, '0.166.0')
    observer.notification({'method': 'vendor/new-event'})
    value = observer.export()
    await ingest(app.state.db, owner, value)
    await ingest(app.state.db, owner, value)
    rows = (await client.get(base + '/alerts')).json()['alerts']
    assert len(rows) == 1 and rows[0]['occurrences'] == 1
    identity = rows[0]['id']
    request = {'status': 'resolved', 'expectedOccurrences': 1}
    assert (await client.patch(base + '/alerts/' + identity, json=request)).status_code == 403
    assert (await client.patch(base + '/alerts/' + identity, headers={**headers, 'Origin': 'https://other.example'}, json=request)).status_code == 403
    assert (await client.patch(base + '/alerts/' + identity, headers=headers, json={'status': 'acknowledged', 'expectedOccurrences': 1})).status_code == 200
    assert (await client.patch(base + '/alerts/' + identity, headers=headers, json=request)).status_code == 200
    assert (await client.get(base + '/summary')).json()['pendingCount'] == 0
    observer.notification({'method': 'vendor/new-event'})
    await ingest(app.state.db, owner, observer.export())
    row = (await client.get(base + '/alerts')).json()['alerts'][0]
    assert row['id'] == identity and row['occurrences'] == 2 and row['status'] == 'open'
    assert (await client.patch(base + '/alerts/' + identity, headers=headers, json=request)).status_code == 409
    assert 'vendor/new-event' not in json.dumps(row)
    observer.close()


async def test_collector_acks_only_committed_valid_records_and_retry_does_not_double_count(app_client, tmp_path):
    app, _, actor, _ = app_client
    owner = str(actor['id'])
    observer = Observer(tmp_path, '0.166.0')
    observer.notification({'method': 'vendor/new-event'})
    class Runtime:
        calls = []
        fail_ack = True
        async def call(self, payload):
            self.calls.append(payload)
            if payload['op'] == 'list_users':
                return {'users': [{'user_id': owner, 'state': 'ready', 'container_id': 'fixture'}]}
            if payload['op'] == 'status_user':
                return {'user_id': owner, 'state': 'ready', 'container_present': True, 'running': True, 'volume_present': True, 'container_id': 'fixture'}
            if payload['chat']['action'] == 'diagnostics':
                return {'user_id': owner, 'chat': {'ok': True, 'protocol': observer.export()}}
            if payload['chat']['action'] == 'diagnostics_ack':
                if self.fail_ack:
                    from backend.runtime_client import RuntimeError
                    raise RuntimeError('response lost')
                observer.ack(payload['chat']['records'])
                return {'user_id': owner, 'chat': {'ok': True, 'acknowledged': True}}
            raise AssertionError(payload)
    runtime = Runtime()
    collector = ProtocolCollector(app.state.db, runtime)
    await collector.sync()
    assert observer.export()['records']
    runtime.fail_ack = False
    await collector.sync()
    assert observer.export()['records'] == []
    row = await app.state.db.one('SELECT occurrences FROM codex_protocol_alerts')
    assert row['occurrences'] == 1
    assert (await app.state.db.one('SELECT error_code FROM codex_protocol_collection'))['error_code'] is None
    observer.notification({'method': 'vendor/another'})
    observer.storage_healthy = False
    before = len([call for call in runtime.calls if call.get('chat', {}).get('action') == 'diagnostics_ack'])
    await collector.sync()
    after = len([call for call in runtime.calls if call.get('chat', {}).get('action') == 'diagnostics_ack'])
    assert after == before and observer.export()['records']
    assert (await app.state.db.one('SELECT error_code FROM codex_protocol_collection'))['error_code'] == 'DIAGNOSTICS_STORAGE_UNAVAILABLE'
    observer.close()


async def test_collection_capacity_is_visible_instead_of_unbounded_source_growth(app_client, tmp_path):
    app, _, actor, _ = app_client
    owner = str(actor['id'])
    record_id = 'a' * 64
    for _ in range(16):
        await app.state.db.query('INSERT INTO codex_protocol_receipts VALUES($1,$2,$3,1)', [owner, str(uuid4()), record_id])
    observer = Observer(tmp_path, '0.166.0')
    observer.notification({'method': 'vendor/event'})
    with pytest.raises(ValueError, match='DIAGNOSTICS_CAPACITY_EXCEEDED'):
        await ingest(app.state.db, owner, observer.export())
    assert (await app.state.db.one('SELECT count(*) AS n FROM codex_protocol_receipts'))['n'] == 16
    assert not await app.state.db.one('SELECT 1 FROM codex_protocol_alerts')
    observer.close()
