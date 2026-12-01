"""Administrator protocol catalog and durable, at-least-once diagnostic collection."""
import asyncio
from datetime import datetime, timezone
import hashlib
import json
import logging
import math
import re
import time
from uuid import UUID

from deployment.codex.runtime_protocol import ADAPTER, BATCH_SIZE, ISSUES, KINDS, MAX_COUNT, catalog, load_baseline
from .domain import admin, audit, fail, fields, uid
from .runtime_client import RuntimeError, container_status, registry_users

BASE = '/api/admin/codex-protocol'
PAGE_SIZE = 30
COLLECTOR_ERRORS = {'RUNTIME_UNAVAILABLE': '运行环境诊断暂时无法读取', 'INVALID_DIAGNOSTICS': '诊断响应格式不兼容',
    'DIAGNOSTICS_STORAGE_UNAVAILABLE': '运行环境诊断持久化异常', 'COLLECTOR_UNAVAILABLE': '诊断采集暂不可用', 'DIAGNOSTICS_CAPACITY_EXCEEDED': '诊断记录达到容量限制，需要开发者核对'}


def _schema_tokens(value):
    tokens = {'item', 'structure'}
    if isinstance(value, dict):
        tokens.update(value.get('properties', {}))
        for child in value.values():
            tokens.update(_schema_tokens(child))
    elif isinstance(value, list):
        for child in value:
            tokens.update(_schema_tokens(child))
    return tokens


def validate_diagnostics(value):
    """Treat tenant diagnostics as untrusted; never persist arbitrary strings."""
    if (not isinstance(value, dict) or set(value) != {'sourceId', 'records', 'hasMore', 'storageHealthy'}
            or not isinstance(value['sourceId'], str) or str(UUID(value['sourceId'])) != value['sourceId']
            or type(value['hasMore']) is not bool or type(value['storageHealthy']) is not bool
            or not isinstance(value['records'], list) or len(value['records']) > BATCH_SIZE):
        raise ValueError('Invalid diagnostic envelope')
    if len(json.dumps(value, separators=(',', ':')).encode()) > 8192:
        raise ValueError('Diagnostic envelope too large')
    seen = set()
    for record in value['records']:
        if (not isinstance(record, dict) or set(record) != {'id', 'version', 'adapter', 'kind', 'eventType', 'issue', 'field', 'count', 'firstSeen', 'lastSeen'}
                or not isinstance(record['id'], str) or not re.fullmatch('[a-f0-9]{64}', record['id'])
                or record['id'] in seen or record['adapter'] != ADAPTER or record['kind'] not in KINDS or record['issue'] not in ISSUES
                or not isinstance(record['version'], str) or not re.fullmatch(r'0\.[0-9]+\.[0-9]+|unknown', record['version'])
                or type(record['count']) is not int or not 0 < record['count'] <= MAX_COUNT
                or not isinstance(record['field'], str) or len(record['field']) > 160):
            raise ValueError('Invalid diagnostic record')
        seen.add(record['id'])
        baseline = load_baseline(record['version'])
        if baseline is None and record['version'] != 'unknown':
            raise ValueError('Unapproved diagnostic version')
        known = {(entry['kind'], entry['eventType']) for entry in baseline['entries']} if baseline else set()
        if record['kind'] == 'observer':
            if (record['eventType'], record['issue']) not in {('baseline', 'unknown_version'), ('diagnostics', 'capacity_exceeded'), ('diagnostics', 'storage_unavailable'), ('envelope', 'invalid_shape')} or record['field']:
                raise ValueError('Invalid observer diagnostic')
        elif record['issue'] == 'unknown_type':
            if not isinstance(record['eventType'], str) or not re.fullmatch('unknown-[a-f0-9]{20}', record['eventType']) or record['field']:
                raise ValueError('Invalid unknown type digest')
        elif (record['kind'], record['eventType']) not in known:
            raise ValueError('Unknown diagnostic type')
        tokens = _schema_tokens(baseline) if baseline else {'item', 'structure'}
        if record['field'] and any(token not in tokens for token in record['field'].split('.')):
            raise ValueError('Unknown diagnostic field')
        expected = hashlib.sha256(json.dumps([record['version'], record['adapter'], record['kind'], record['eventType'], record['issue'], record['field']]).encode()).hexdigest()
        if record['id'] != expected:
            raise ValueError('Diagnostic identity does not match')
        if any(type(record[key]) not in (int, float) or not math.isfinite(record[key]) or not 1577836800 <= record[key] <= time.time() + 60 for key in ('firstSeen', 'lastSeen')) or record['firstSeen'] > record['lastSeen']:
            raise ValueError('Invalid diagnostic timestamps')
    return value


async def sync_catalog(db):
    async with db.transaction() as c:
        for entry in catalog():
            await c.query('''INSERT INTO codex_protocol_catalog(version,adapter,kind,event_type,policy,required_fields,schema_digest)
                VALUES($1,$2,$3,$4,$5,$6::jsonb,$7) ON CONFLICT(version,adapter,kind,event_type)
                DO UPDATE SET policy=excluded.policy,required_fields=excluded.required_fields,schema_digest=excluded.schema_digest,updated_at=now()''',
                [entry['version'], entry['adapter'], entry['kind'], entry['eventType'], entry['policy'], json.dumps(entry['requiredFields']), entry['schemaDigest']])


async def ingest(db, owner, diagnostics):
    value = validate_diagnostics(diagnostics)
    if not value['storageHealthy']:
        raise ValueError('DIAGNOSTICS_STORAGE_UNAVAILABLE')
    changed = False
    async with db.transaction() as c:
        await c.query("SELECT pg_advisory_xact_lock(hashtext(current_schema() || ':codex-protocol-ingest'))")
        sources = await c.query('SELECT DISTINCT source_id FROM codex_protocol_receipts WHERE owner_id=$1', [owner])
        if value['records'] and value['sourceId'] not in {str(row['source_id']) for row in sources} and len(sources) >= 16:
            raise ValueError('DIAGNOSTICS_CAPACITY_EXCEEDED')
        receipt_count = (await c.one('SELECT count(*) AS n FROM codex_protocol_receipts WHERE owner_id=$1 AND source_id=$2', [owner, value['sourceId']]))['n']
        for record in value['records']:
            existing_receipt = await c.one('SELECT 1 FROM codex_protocol_receipts WHERE owner_id=$1 AND source_id=$2 AND record_id=$3', [owner, value['sourceId'], record['id']])
            if not existing_receipt and receipt_count >= 513:
                raise ValueError('DIAGNOSTICS_CAPACITY_EXCEEDED')
            if not existing_receipt:
                receipt_count += 1
            args = [owner, value['sourceId'], record['id']]
            await c.query('''INSERT INTO codex_protocol_receipts(owner_id,source_id,record_id,observed_count)
                VALUES($1,$2,$3,0) ON CONFLICT DO NOTHING''', args)
            receipt = await c.one('''SELECT observed_count FROM codex_protocol_receipts
                WHERE owner_id=$1 AND source_id=$2 AND record_id=$3 FOR UPDATE''', args)
            delta = record['count'] - receipt['observed_count']
            if delta <= 0:
                continue
            changed = True
            existing_alert = await c.one('SELECT 1 FROM codex_protocol_alerts WHERE version=$1 AND adapter=$2 AND kind=$3 AND event_type=$4 AND issue=$5 AND field=$6',
                [record['version'], record['adapter'], record['kind'], record['eventType'], record['issue'], record['field']])
            if not existing_alert and (await c.one('SELECT count(*) AS n FROM codex_protocol_alerts'))['n'] >= 5000:
                raise ValueError('DIAGNOSTICS_CAPACITY_EXCEEDED')
            await c.query('''INSERT INTO codex_protocol_alerts(version,adapter,kind,event_type,issue,field,occurrences,first_seen,last_seen)
                VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)
                ON CONFLICT(version,adapter,kind,event_type,issue,field) DO UPDATE SET
                occurrences=least(9007199254740991,codex_protocol_alerts.occurrences+excluded.occurrences),
                first_seen=least(codex_protocol_alerts.first_seen,excluded.first_seen),last_seen=greatest(codex_protocol_alerts.last_seen,excluded.last_seen),
                status=CASE WHEN codex_protocol_alerts.status='resolved' THEN 'open' ELSE codex_protocol_alerts.status END,
                updated_by=CASE WHEN codex_protocol_alerts.status='resolved' THEN NULL ELSE codex_protocol_alerts.updated_by END,updated_at=now()''',
                [record['version'], record['adapter'], record['kind'], record['eventType'], record['issue'], record['field'], delta,
                 datetime.fromtimestamp(record['firstSeen'], timezone.utc), datetime.fromtimestamp(record['lastSeen'], timezone.utc)])
            await c.query('''UPDATE codex_protocol_receipts SET observed_count=$4
                WHERE owner_id=$1 AND source_id=$2 AND record_id=$3''', [*args, record['count']])
    if changed:
        from .changes import publish
        publish(db, {'protocol'})
    return [{'id': record['id'], 'count': record['count']} for record in value['records']]


class ProtocolCollector:
    def __init__(self, db, runtime, interval=15):
        self.db, self.runtime, self.interval = db, runtime, interval
        self.task = None
        self.lock = asyncio.Lock()
        self.catalog_ready = False
        self.runtime_states = {}

    def _runtime_observed(self, owner, state):
        previous = self.runtime_states.get(owner)
        self.runtime_states[owner] = state
        if previous is not None and previous != state:
            # Reuse the collector's existing host observations. No extra status
            # polling is introduced for browser subscriptions.
            from .changes import publish
            publish(self.db, {'runtime'}, owner)

    async def _health(self, error=None):
        previous = await self.db.one('SELECT error_code FROM codex_protocol_health WHERE singleton')
        await self.db.query('''INSERT INTO codex_protocol_health(singleton,last_success,error_code)
            VALUES(true,CASE WHEN $1::text IS NULL THEN now() ELSE NULL END,$1)
            ON CONFLICT(singleton) DO UPDATE SET last_attempt=now(),error_code=excluded.error_code,
            last_success=CASE WHEN excluded.error_code IS NULL THEN now() ELSE codex_protocol_health.last_success END''', [error])
        if previous is None or previous['error_code'] != error:
            from .changes import publish
            publish(self.db, {'protocol'})
            if previous is not None:
                for row in await self.db.query('SELECT id FROM users'):
                    publish(self.db, {'runtime'}, row['id'])

    async def _owner_health(self, owner, error=None):
        previous = await self.db.one('SELECT error_code FROM codex_protocol_collection WHERE owner_id=$1', [owner])
        await self.db.query('''INSERT INTO codex_protocol_collection(owner_id,last_success,error_code)
            VALUES($1,CASE WHEN $2::text IS NULL THEN now() ELSE NULL END,$2)
            ON CONFLICT(owner_id) DO UPDATE SET last_attempt=now(),error_code=excluded.error_code,
            last_success=CASE WHEN excluded.error_code IS NULL THEN now() ELSE codex_protocol_collection.last_success END''', [owner, error])
        if previous is None or previous['error_code'] != error:
            from .changes import publish
            publish(self.db, {'protocol'})
            if previous is not None:
                publish(self.db, {'runtime'}, owner)

    async def _collect(self, owner):
        # Bound each pass so an adversarial stream cannot starve other tenants.
        for _ in range(8):
            response = await self.runtime.call({'op': 'codex_chat', 'user_id': owner, 'chat': {'action': 'diagnostics'}})
            if not isinstance(response, dict) or response.get('user_id') != owner or not isinstance(response.get('chat'), dict) or response['chat'].get('ok') is not True:
                raise ValueError('INVALID_DIAGNOSTICS')
            value = validate_diagnostics(response['chat'].get('protocol'))
            if not value['storageHealthy']:
                raise ValueError('DIAGNOSTICS_STORAGE_UNAVAILABLE')
            records = await ingest(self.db, owner, value)
            if records:
                acknowledged = await self.runtime.call({'op': 'codex_chat', 'user_id': owner, 'chat': {'action': 'diagnostics_ack', 'records': records}})
                if (not isinstance(acknowledged, dict) or acknowledged.get('user_id') != owner
                        or not isinstance(acknowledged.get('chat'), dict) or acknowledged['chat'].get('ok') is not True
                        or acknowledged['chat'].get('acknowledged') is not True):
                    raise ValueError('INVALID_DIAGNOSTICS')
            if not value['hasMore']:
                break

    async def sync(self):
        async with self.lock:
            if not self.catalog_ready:
                await sync_catalog(self.db)
                self.catalog_ready = True
                from .changes import publish
                publish(self.db, {'protocol'})
            try:
                registered = registry_users(await self.runtime.call({'op': 'list_users'}))
            except (RuntimeError, ValueError, TypeError):
                await self._health('RUNTIME_UNAVAILABLE')
                return
            await self._health()
            owners = {str(row['id']) for row in await self.db.query('SELECT id FROM users')}
            registered_ids = {row['user_id'] for row in registered}
            for owner in owners - registered_ids:
                self._runtime_observed(owner, ('missing', False))
            self.runtime_states = {key: value for key, value in self.runtime_states.items() if key in owners}
            removed = await self.db.query('DELETE FROM codex_protocol_collection WHERE NOT (owner_id=ANY($1::uuid[])) RETURNING owner_id', [list(registered_ids)])
            if removed:
                from .changes import publish
                publish(self.db, {'protocol'})
            for registration in registered:
                owner = registration['user_id']
                if owner not in owners:
                    continue
                if registration['state'] != 'ready':
                    self._runtime_observed(owner, (registration['state'], False))
                    await self._owner_health(owner)
                    continue
                try:
                    observed = await self.runtime.call({'op': 'status_user', 'user_id': owner})
                    running = container_status(observed, owner)['running']
                    self._runtime_observed(owner, ('ready', running))
                    if not running:
                        await self._owner_health(owner)
                        continue
                    await self._collect(owner)
                    await self._owner_health(owner)
                except RuntimeError:
                    await self._owner_health(owner, 'RUNTIME_UNAVAILABLE')
                except (ValueError, TypeError, KeyError) as error:
                    code = str(error) if str(error) in ('DIAGNOSTICS_STORAGE_UNAVAILABLE', 'DIAGNOSTICS_CAPACITY_EXCEEDED') else 'INVALID_DIAGNOSTICS'
                    await self._owner_health(owner, code)

    async def loop(self):
        while True:
            try:
                await self.sync()
            except Exception:
                logging.getLogger('happynewmah').warning('Codex compatibility diagnostic collection unavailable')
                try:
                    await self._health('COLLECTOR_UNAVAILABLE')
                except Exception:
                    pass
            await asyncio.sleep(self.interval)

    def start(self):
        self.task = asyncio.create_task(self.loop())

    async def close(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)


def _offset(query):
    value = query.get('offset', '0')
    if not isinstance(value, str) or not re.fullmatch('[0-9]{1,6}', value):
        fail(400, 'INVALID_PAGINATION', '分页位置无效')
    return int(value)


def _alert(row):
    return {'id': str(row['id']), 'version': row['version'], 'adapter': row['adapter'], 'kind': row['kind'],
            'eventType': row['event_type'], 'issue': row['issue'], 'field': row['field'], 'occurrences': row['occurrences'],
            'firstSeen': row['first_seen'], 'lastSeen': row['last_seen'], 'status': row['status']}


async def summary(db):
    row = await db.one('''SELECT count(*) FILTER(WHERE status='open') AS open,
        count(*) FILTER(WHERE status='acknowledged') AS acknowledged,count(*) FILTER(WHERE status='resolved') AS resolved
        FROM codex_protocol_alerts''')
    owners = await db.query('SELECT owner_id,error_code,last_success,last_attempt FROM codex_protocol_collection WHERE error_code IS NOT NULL ORDER BY last_attempt DESC LIMIT 30')
    global_health = await db.one('SELECT last_success,last_attempt,error_code FROM codex_protocol_health WHERE singleton')
    failures = len(owners) + int(bool(global_health and global_health['error_code']))
    count = await db.one('SELECT count(*) AS n FROM codex_protocol_catalog')
    return {'pendingCount': row['open'] + failures, 'openCount': row['open'], 'acknowledgedCount': row['acknowledged'],
            'resolvedCount': row['resolved'], 'collectionDegradedCount': failures, 'catalogCount': count['n'],
            'collection': [{'ownerId': str(r['owner_id']), 'error': r['error_code'], 'message': COLLECTOR_ERRORS[r['error_code']],
                            'lastSuccess': r['last_success'], 'lastAttempt': r['last_attempt']} for r in owners],
            'collector': global_health}


async def handle(db, actor, method, path, body, query=None):
    admin(actor)
    query = query or {}
    suffix = path.removeprefix(BASE)
    if suffix in ('', '/summary') and method == 'GET':
        return await summary(db)
    if suffix == '/catalog' and method == 'GET':
        version = query.get('version') or None
        policy = query.get('policy') or None
        if version is not None and not re.fullmatch(r'0\.[0-9]+\.[0-9]+', version) or policy is not None and policy not in ('supported', 'ignored', 'unsupported'):
            fail(400, 'INVALID_VALUE', '协议目录筛选无效')
        rows = await db.query('''SELECT * FROM codex_protocol_catalog WHERE ($1::text IS NULL OR version=$1)
            AND ($2::text IS NULL OR policy=$2) ORDER BY version DESC,kind,event_type LIMIT 31 OFFSET $3''', [version, policy, _offset(query)])
        versions = await db.query('SELECT DISTINCT version FROM codex_protocol_catalog ORDER BY version DESC')
        return {'entries': [{'version': r['version'], 'adapter': r['adapter'], 'kind': r['kind'], 'eventType': r['event_type'],
                            'policy': r['policy'], 'requiredFields': r['required_fields'], 'schemaDigest': r['schema_digest']} for r in rows[:PAGE_SIZE]],
                'versions': [r['version'] for r in versions], 'hasMore': len(rows) > PAGE_SIZE}
    if suffix == '/alerts' and method == 'GET':
        status = query.get('status', 'open')
        if status not in ('open', 'acknowledged', 'resolved', 'all'):
            fail(400, 'INVALID_VALUE', '告警状态筛选无效')
        rows = await db.query('''SELECT * FROM codex_protocol_alerts WHERE ($1='all' OR status=$1)
            ORDER BY last_seen DESC,id LIMIT 31 OFFSET $2''', [status, _offset(query)])
        return {'alerts': [_alert(r) for r in rows[:PAGE_SIZE]], 'hasMore': len(rows) > PAGE_SIZE}
    match = re.fullmatch('/alerts/([^/]+)', suffix)
    if match and method == 'PATCH':
        fields(body, ['status', 'expectedOccurrences'])
        if body.get('status') not in ('acknowledged', 'resolved') or type(body.get('expectedOccurrences')) is not int or not 0 < body['expectedOccurrences'] <= MAX_COUNT:
            fail(400, 'INVALID_VALUE', '告警处理参数无效')
        async with db.transaction() as c:
            row = await c.one('SELECT * FROM codex_protocol_alerts WHERE id=$1 FOR UPDATE', [uid(match[1])])
            if not row:
                fail(404, 'NOT_FOUND', '告警不存在')
            if row['occurrences'] != body['expectedOccurrences']:
                fail(409, 'PROTOCOL_ALERT_CHANGED', '告警已有新事件，请刷新后再处理')
            row = await c.one('''UPDATE codex_protocol_alerts SET status=$2,updated_by=$3,updated_at=now() WHERE id=$1 RETURNING *''', [row['id'], body['status'], actor['id']])
            await audit(c, actor['id'], 'codex.protocol.alert.' + body['status'], row['id'])
        return {'alert': _alert(row)}
    fail(404, 'NOT_FOUND', '兼容性管理接口不存在')
