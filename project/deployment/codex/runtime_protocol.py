"""Versioned Codex protocol observer and bounded durable diagnostic outbox.

Only trusted schema names, fixed problem codes and hashes of unknown names leave
this process. Conversation values, reasoning and tool output are never retained.
"""
import hashlib
from functools import lru_cache
import json
from pathlib import Path
import re
import sqlite3
import threading
import time
from uuid import uuid4

ADAPTER = 'native-web-v1'
BASELINES = Path(__file__).with_name('protocol-baselines')
VERSION = re.compile(r'0\.[0-9]+\.[0-9]+\Z')
KINDS = ('notification', 'request', 'item', 'response', 'observer')
ISSUES = ('unknown_type', 'invalid_shape', 'unsupported_interaction', 'unknown_item_type', 'unknown_version', 'capacity_exceeded', 'storage_unavailable')
MAX_RECORDS = 512
BATCH_SIZE = 8
MAX_COUNT = 9007199254740991


@lru_cache(maxsize=8)
def load_baseline(version):
    if not isinstance(version, str) or not VERSION.fullmatch(version):
        return None
    path = BASELINES / (version + '.json')
    if not path.is_file():
        return None
    value = json.loads(path.read_text())
    if value.get('version') != version or value.get('adapter') != ADAPTER:
        raise ValueError('Invalid protocol baseline')
    return value


def catalog():
    for path in sorted(BASELINES.glob('*.json')):
        baseline = load_baseline(path.stem)
        if baseline:
            for entry in baseline['entries']:
                yield {'version': baseline['version'], 'adapter': ADAPTER, 'kind': entry['kind'],
                       'eventType': entry['eventType'], 'policy': entry['policy'],
                       'requiredFields': entry['schema'].get('required', []),
                       'schemaDigest': hashlib.sha256(json.dumps(entry['schema'], sort_keys=True, separators=(',', ':')).encode()).hexdigest()}


class ShapeError(Exception):
    def __init__(self, field='', issue='invalid_shape'):
        self.field, self.issue = field, issue


def validate_shape(value, schema, definitions, path='', budget=None):
    """Check schema structure only; error paths originate solely in trusted schema."""
    if schema is True:
        return
    if schema is False or not isinstance(schema, dict):
        raise ShapeError(path)
    budget = [20000] if budget is None else budget
    budget[0] -= 1
    if budget[0] < 0 or path.count('.') > 32:
        raise ShapeError('structure')
    if '$ref' in schema:
        name = schema['$ref'].removeprefix('#/definitions/')
        if name == 'ThreadItem' and isinstance(value, dict):
            known = {b['properties']['type']['enum'][0] for b in definitions[name]['oneOf']}
            if isinstance(value.get('type'), str) and value['type'] not in known:
                raise ShapeError((path + '.type').strip('.'), 'unknown_item_type')
        return validate_shape(value, definitions[name], definitions, path, budget)
    for mode in ('oneOf', 'anyOf'):
        if mode in schema:
            # Discriminated unions avoid checking unrelated item variants.
            branches = schema[mode]
            if isinstance(value, dict):
                for key in ('type', 'method'):
                    matching = [b for b in branches if value.get(key) in b.get('properties', {}).get(key, {}).get('enum', [])]
                    if matching:
                        branches = matching
                        break
            last = None
            for branch in branches:
                try:
                    validate_shape(value, branch, definitions, path, budget)
                    return
                except ShapeError as error:
                    last = error
            raise last or ShapeError(path)
    for branch in schema.get('allOf', []):
        validate_shape(value, branch, definitions, path, budget)
    kind = schema.get('type')
    if kind:
        kinds = kind if isinstance(kind, list) else [kind]
        valid = any((k == 'null' and value is None or k == 'object' and isinstance(value, dict)
                     or k == 'array' and isinstance(value, list) or k == 'string' and isinstance(value, str)
                     or k == 'integer' and type(value) is int or k == 'number' and type(value) in (int, float)
                     or k == 'boolean' and type(value) is bool) for k in kinds)
        if not valid:
            raise ShapeError(path)
    if 'enum' in schema and value not in schema['enum'] or 'const' in schema and value != schema['const']:
        raise ShapeError(path)
    if isinstance(value, dict):
        for required in schema.get('required', []):
            if required not in value:
                raise ShapeError((path + '.' + required).strip('.'))
        for key, child in schema.get('properties', {}).items():
            if key in value:
                validate_shape(value[key], child, definitions, (path + '.' + key).strip('.'), budget)
    if isinstance(value, list) and isinstance(schema.get('items'), dict):
        for child in value:
            validate_shape(child, schema['items'], definitions, (path + '.item').strip('.'), budget)


class Observer:
    def __init__(self, root=Path('/runtime/codex'), version=None):
        self.root = Path(root)
        self.auto_version = version is None
        if callable(version):
            version = version()
        if version is None:
            version = (self.root / 'current').resolve().name
        self.baseline = load_baseline(version)
        self.version = version if self.baseline else 'unknown'
        self.entries = {(e['kind'], e['eventType']): e for e in self.baseline['entries']} if self.baseline else {}
        self.lock = threading.RLock()
        self.db, self.source, self.records = None, str(uuid4()), {}
        self.storage_healthy = True
        self._open()

    def refresh_version(self):
        if self.auto_version:
            with self.lock:
                version = (self.root / 'current').resolve().name
                self.baseline = load_baseline(version)
                self.version = version if self.baseline else 'unknown'
                self.entries = {(e['kind'], e['eventType']): e for e in self.baseline['entries']} if self.baseline else {}

    def _open(self):
        try:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.db = sqlite3.connect(self.root / 'protocol-events.sqlite3', check_same_thread=False)
            self.db.row_factory = sqlite3.Row
            self.db.executescript('''PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS identity(id TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS outbox(id TEXT PRIMARY KEY,data TEXT NOT NULL,ack_count INTEGER NOT NULL DEFAULT 0);
            ''')
            with self.db:
                row = self.db.execute('SELECT id FROM identity LIMIT 1').fetchone()
                if row:
                    self.source = row['id']
                else:
                    self.db.execute('INSERT INTO identity VALUES(?)', (self.source,))
                for row in self.db.execute('SELECT data,ack_count FROM outbox LIMIT ?', (MAX_RECORDS + 1,)):
                    entry = json.loads(row['data'])
                    entry['_ack'] = row['ack_count']
                    self.records.setdefault(entry['id'], entry)
        except (OSError, sqlite3.Error, ValueError, KeyError):
            self.storage_healthy = False

    def _persist(self, record):
        try:
            if self.db is None:
                self._open()
            if self.db is None:
                raise OSError()
            value = {k: v for k, v in record.items() if not k.startswith('_')}
            with self.db:
                self.db.execute('INSERT INTO outbox(id,data,ack_count) VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data,ack_count=excluded.ack_count',
                                (record['id'], json.dumps(value, separators=(',', ':')), record['_ack']))
            record['_dirty'] = False
            self.storage_healthy = True
        except (OSError, sqlite3.Error, ValueError):
            record['_dirty'] = True
            self.storage_healthy = False

    def _issue(self, kind, event_type, issue, field=''):
        # event_type/field are either generated schema constants or generated hashes.
        field = field if len(field) <= 160 else 'structure'
        key = hashlib.sha256(json.dumps([self.version, ADAPTER, kind, event_type, issue, field]).encode()).hexdigest()
        with self.lock:
            if key not in self.records and len(self.records) >= MAX_RECORDS:
                kind, event_type, issue, field = 'observer', 'diagnostics', 'capacity_exceeded', ''
                key = hashlib.sha256(json.dumps([self.version, ADAPTER, kind, event_type, issue, field]).encode()).hexdigest()
            now = time.time()
            record = self.records.setdefault(key, {'id': key, 'version': self.version, 'adapter': ADAPTER,
                'kind': kind, 'eventType': event_type, 'issue': issue, 'field': field[:160], 'count': 0,
                'firstSeen': now, 'lastSeen': now, '_ack': 0})
            record['count'] = min(MAX_COUNT, record['count'] + 1)
            record['lastSeen'] = now
            self._persist(record)

    def _check(self, kind, event_type, value):
        if not self.baseline:
            self._issue('observer', 'baseline', 'unknown_version')
            return False
        entry = self.entries.get((kind, event_type)) if isinstance(event_type, str) else None
        if entry is None:
            # Never persist arbitrary upstream names, even syntactically plausible names.
            digest = hashlib.sha256(str(event_type).encode()).hexdigest()[:20]
            self._issue(kind, 'unknown-' + digest, 'unknown_type')
            return kind == 'notification'
        try:
            validate_shape(value, entry['schema'], self.baseline['definitions'])
        except ShapeError as error:
            self._issue(kind, event_type, error.issue, error.field)
            return False
        if entry['policy'] == 'unsupported':
            self._issue(kind, event_type, 'unsupported_interaction')
            return False
        return True

    def notification(self, value):
        if not isinstance(value, dict):
            self._issue('observer', 'envelope', 'invalid_shape')
            return False
        return self._check('request' if 'id' in value else 'notification', value.get('method'), value)

    def response(self, method, result):
        return self._check('response', method, result)

    def export(self):
        with self.lock:
            for record in self.records.values():
                if record.get('_dirty'):
                    self._persist(record)
            pending = sorted((r for r in self.records.values() if r['count'] > r['_ack']), key=lambda r: (r['lastSeen'], r['id']))
            records = [{k: v for k, v in row.items() if not k.startswith('_')} for row in pending[:BATCH_SIZE]]
            return {'sourceId': self.source, 'records': records, 'hasMore': len(pending) > BATCH_SIZE,
                    'storageHealthy': self.storage_healthy and not any(r.get('_dirty') for r in self.records.values())}

    def ack(self, records):
        with self.lock:
            for ack in records:
                record = self.records.get(ack['id'])
                if record and type(ack['count']) is int and 0 < ack['count'] <= record['count']:
                    record['_ack'] = max(record['_ack'], ack['count'])
                    self._persist(record)

    def close(self):
        with self.lock:
            for record in self.records.values():
                if record.get('_dirty'):
                    self._persist(record)
            if self.db:
                self.db.close()
                self.db = None
