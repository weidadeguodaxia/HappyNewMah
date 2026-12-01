#!/usr/bin/env python3
"""Build checked-in protocol shapes from an exact Codex generated JSON schema.

Run the pinned binary's `app-server generate-json-schema --out <schema-dir>`
first. This script does not approve a Codex release or download executable code.
"""
import argparse
import hashlib
import json
from pathlib import Path
import re

SUPPORTED_NOTIFICATIONS = {'error', 'thread/started', 'thread/status/changed', 'thread/name/updated', 'thread/archived', 'thread/unarchived', 'turn/started', 'turn/completed', 'item/started', 'item/completed', 'item/agentMessage/delta', 'serverRequest/resolved'}
SUPPORTED_REQUESTS = {'item/commandExecution/requestApproval', 'item/fileChange/requestApproval'}
SUPPORTED_ITEMS = {'userMessage', 'agentMessage', 'commandExecution', 'fileChange', 'mcpToolCall', 'dynamicToolCall', 'collabAgentToolCall'}
RESPONSES = {'initialize': 'v1/InitializeResponse.json', 'thread/start': 'v2/ThreadStartResponse.json', 'thread/resume': 'v2/ThreadResumeResponse.json', 'thread/read': 'v2/ThreadReadResponse.json', 'thread/list': 'v2/ThreadListResponse.json', 'thread/name/set': 'v2/ThreadSetNameResponse.json', 'thread/archive': 'v2/ThreadArchiveResponse.json', 'thread/unarchive': 'v2/ThreadUnarchiveResponse.json', 'thread/items/list': 'v2/ThreadItemsListResponse.json', 'turn/start': 'v2/TurnStartResponse.json', 'turn/interrupt': 'v2/TurnInterruptResponse.json'}
KEYS = {'$ref', 'type', 'required', 'properties', 'items', 'enum', 'const', 'anyOf', 'oneOf', 'allOf', 'additionalProperties'}


def shape(value):
    if isinstance(value, list):
        return [shape(v) for v in value]
    if not isinstance(value, dict):
        return value
    return {k: ({n: shape(v) for n, v in child.items()} if k == 'properties' else shape(child)) for k, child in value.items() if k in KEYS}


def generate(folder, version):
    definitions, entries = {}, []
    def read(relative):
        document = json.loads((folder / relative).read_text())
        for key, value in document.get('definitions', {}).items():
            reduced = shape(value)
            if key in definitions and definitions[key] != reduced:
                raise ValueError('Inconsistent schema definition: ' + key)
            definitions[key] = reduced
        return document
    for kind, filename in [('notification', 'ServerNotification.json'), ('request', 'ServerRequest.json')]:
        document = read(filename)
        for branch in document['oneOf']:
            event = branch['properties']['method']['enum'][0]
            supported = event in (SUPPORTED_NOTIFICATIONS if kind == 'notification' else SUPPORTED_REQUESTS)
            policy = 'supported' if supported else 'ignored' if kind == 'notification' else 'unsupported'
            entries.append({'kind': kind, 'eventType': event, 'policy': policy, 'schema': shape(branch)})
    for branch in definitions['ThreadItem']['oneOf']:
        event = branch['properties']['type']['enum'][0]
        entries.append({'kind': 'item', 'eventType': event, 'policy': 'supported' if event in SUPPORTED_ITEMS else 'ignored', 'schema': branch})
    for method, filename in RESPONSES.items():
        entries.append({'kind': 'response', 'eventType': method, 'policy': 'supported', 'schema': shape(read(filename))})
    # Store only referenced definitions, no descriptions or examples containing user data.
    referenced = set()
    def visit(node):
        if isinstance(node, dict):
            ref = node.get('$ref')
            if ref:
                key = ref.removeprefix('#/definitions/')
                if key not in referenced:
                    referenced.add(key)
                    visit(definitions[key])
            for key, value in node.items():
                if key != '$ref':
                    visit(value)
        elif isinstance(node, list):
            for value in node:
                visit(value)
    visit(entries)
    result = {'version': version, 'adapter': 'native-web-v1', 'entries': sorted(entries, key=lambda e: (e['kind'], e['eventType'])), 'definitions': {key: definitions[key] for key in sorted(referenced)}}
    result['schemaDigest'] = hashlib.sha256(json.dumps(result, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('schema', type=Path)
    parser.add_argument('version')
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    if not re.fullmatch(r'0\.\d+\.\d+', args.version):
        parser.error('Expected exact stable Codex version')
    value = generate(args.schema, args.version)
    args.output.write_text(json.dumps(value, ensure_ascii=False, separators=(',', ':')) + '\n')
    print(json.dumps({'version': args.version, 'entries': len(value['entries']), 'schemaDigest': value['schemaDigest']}))
