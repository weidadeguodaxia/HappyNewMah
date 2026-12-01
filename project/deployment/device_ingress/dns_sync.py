#!/usr/bin/env python3
"""Synchronize the two allowlisted device entries without changing other DNS names."""
import argparse
from datetime import datetime, timezone
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request

CONFIG = Path('/etc/happynewmah-devices/ingress.json')
STATUS = Path('/var/lib/happynewmah-devices/dns-status.json')
NAME = 'c.device.hnm.151051.xyz'
SOURCE = 'mobile.ddns.151051.com'
ZONE = '151051.xyz'
TTL = 120
ENTRIES = {NAME: SOURCE, 'u.device.hnm.151051.xyz': 'home.ddns.151051.com'}


class SyncError(RuntimeError):
    pass


def atomic_json(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix='.' + path.name, dir=path.parent)
    try:
        with os.fdopen(descriptor, 'w') as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.write('\n')
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def read_token(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(descriptor) as handle:
        info = os.fstat(handle.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > 16384):
            raise SyncError('Cloudflare credentials require a root-owned 0600 regular file')
        match = re.search(r'^\s*dns_cloudflare_api_token\s*=\s*(\S+)\s*$', handle.read(), re.M)
    if not match:
        raise SyncError('Cloudflare token is unavailable')
    return match.group(1)


class Cloudflare:
    def __init__(self, token, name=NAME):
        if name not in ENTRIES: raise SyncError('Unapproved device entry')
        self.token = token
        self.name = name

    def api(self, method, path, data=None):
        request = urllib.request.Request(
            'https://api.cloudflare.com/client/v4' + path,
            data=json.dumps(data).encode() if data is not None else None,
            method=method,
            headers={'Authorization': 'Bearer ' + self.token, 'Content-Type': 'application/json'},
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                result = json.load(response)
        except (OSError, ValueError) as error:
            # Never log the request, authorization header or response body.
            raise SyncError('Cloudflare request failed: ' + type(error).__name__) from None
        if not isinstance(result, dict) or result.get('success') is not True:
            raise SyncError('Cloudflare rejected the DNS operation')
        if result.get('result_info', {}).get('total_pages', 1) > 1:
            raise SyncError('Ambiguous Cloudflare DNS response')
        return result['result']

    def records(self):
        zones = self.api('GET', '/zones?' + urllib.parse.urlencode({'name': ZONE}))
        if len(zones) != 1 or zones[0].get('name') != ZONE:
            raise SyncError('Expected exactly one matching DNS zone')
        zone_id = zones[0]['id']
        if not re.fullmatch('[a-f0-9]{32}', zone_id):
            raise SyncError('Invalid DNS zone identity')
        base = '/zones/' + zone_id + '/dns_records'
        records = self.api('GET', base + '?' + urllib.parse.urlencode({'name': self.name, 'per_page': 100}))
        if any(record.get('name') != self.name for record in records):
            raise SyncError('Unexpected DNS record name')
        return base, records


def resolve_source(source=SOURCE):
    if source not in ENTRIES.values(): raise SyncError('Unapproved DDNS source')
    try:
        result = subprocess.run(
            ['/usr/bin/dig', '+time=3', '+tries=1', '+short', 'A', source],
            check=True, capture_output=True, text=True, timeout=8,
        )
    except (OSError, subprocess.SubprocessError):
        raise SyncError('Source DNS lookup failed; previous record preserved') from None
    addresses = set()
    for line in result.stdout.splitlines():
        try:
            address = ipaddress.ip_address(line.strip())
        except ValueError:
            continue  # dig can also print the source's CNAME chain.
        if address.version != 4 or not address.is_global:
            raise SyncError('Source DNS returned a non-public IPv4 address')
        addresses.add(str(address))
    if len(addresses) != 1:
        raise SyncError('Source DNS must resolve to exactly one public IPv4 address')
    return addresses.pop()


def synchronize(client, resolve=None, name=NAME):
    if name not in ENTRIES: raise SyncError('Unapproved device entry')
    source = ENTRIES[name]
    address = (resolve or (lambda: resolve_source(source)))()  # Resolve before making any DNS changes.
    parsed = ipaddress.ip_address(address)
    if parsed.version != 4 or not parsed.is_global:
        raise SyncError('Source DNS returned a non-public IPv4 address')
    base, records = client.records()
    if len(records) > 1 or (records and records[0].get('type') != 'A'):
        raise SyncError('Conflicting DNS records; no record was deleted or overwritten')
    desired = {'type': 'A', 'name': name, 'content': address, 'ttl': TTL, 'proxied': False}
    if records and all(records[0].get(key) == value for key, value in desired.items()):
        return {'name': name, 'source': source, 'address': address, 'action': 'unchanged'}
    if records:
        record_id = records[0]['id']
        if not re.fullmatch('[a-f0-9]{32}', record_id):
            raise SyncError('Invalid DNS record identity')
        result = client.api('PATCH', base + '/' + record_id, desired)
    else:
        result = client.api('POST', base, desired)
    if not isinstance(result, dict) or any(result.get(key) != value for key, value in desired.items()):
        raise SyncError('DNS update result is unconfirmed; recheck required')
    return {'name': name, 'source': source, 'address': address,
            'action': 'updated' if records else 'created'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--snapshot', action='store_true', help='Read existing records without modifying DNS')
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise SystemExit('Device DNS synchronization requires root')
    os.umask(0o077)
    with Path('/run/happynewmah-device-dns.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        config = json.loads(CONFIG.read_text())
        names = config.get('enabledEntries', [NAME])
        if not isinstance(names, list) or not names or len(names) != len(set(names)) or any(name not in ENTRIES for name in names):
            raise SyncError('Only confirmed device entries may be synchronized')
        credential = read_token(config['credentials'])
        if args.snapshot:
            snapshots = {}
            for name in names:
                base, records = Cloudflare(credential, name).records()
                snapshots[name] = {'base': base, 'records': records}
            print(json.dumps(snapshots))
            return
        stamp = datetime.now(timezone.utc).isoformat()
        previous = json.loads(STATUS.read_text()) if STATUS.exists() else {}
        results = {}
        for name in names:
            try:
                result = synchronize(Cloudflare(credential, name), name=name)
                result.update(checkedAt=stamp, lastSuccessAt=stamp, ok=True)
            except (SyncError, OSError, ValueError) as error:
                old = previous.get('entries', {}).get(name, {})
                result = {**old, 'name': name, 'checkedAt': stamp, 'ok': False,
                          'error': str(error) if isinstance(error, SyncError) else type(error).__name__}
            results[name] = result
        report = {'checkedAt': stamp, 'ok': all(r['ok'] for r in results.values()), 'entries': results}
        atomic_json(STATUS, report)
        print(json.dumps(report))
        if not report['ok']: raise SyncError('Some device DNS entries failed; prior records preserved')



if __name__ == '__main__':
    try:
        main()
    except (SyncError, OSError, ValueError) as error:
        raise SystemExit(str(error) if isinstance(error, SyncError) else type(error).__name__) from None
