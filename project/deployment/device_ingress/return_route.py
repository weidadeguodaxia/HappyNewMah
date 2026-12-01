#!/usr/bin/env python3
"""Pin only device TCP replies to the router that delivered their forwarded flow."""
import argparse
import ipaddress
import json
from pathlib import Path
import re
import subprocess
import time

CONFIG = Path('/etc/happynewmah-devices/return-route.json')
TABLE = 'hnm_device_return'
ROUTE_TABLE = '23989'
PREFERENCE = '12389'
MARK = '0x484e0002'
RETRY_DELAYS = (1, 3, 5, 10, 20, 40, 60)

def run(args, **kwargs):
    return subprocess.run(args, check=True, capture_output=True, text=True, timeout=10, **kwargs)

def validate(config):
    interface = config['interface']
    if not re.fullmatch(r'[a-zA-Z0-9_.-]{1,15}', interface):
        raise ValueError('Invalid interface')
    local = ipaddress.IPv4Interface(config['localAddress'])
    gateway = ipaddress.IPv4Address(config['gateway'])
    if gateway not in local.network or not gateway.is_private or local.ip == gateway:
        raise ValueError('Return gateway must be another private address on the LAN')
    return interface, local, gateway

def render(config, mac):
    interface, local, _ = validate(config)
    if not re.fullmatch(r'(?:[a-fA-F0-9]{2}:){5}[a-fA-F0-9]{2}', mac):
        raise ValueError('Invalid gateway MAC')
    return f'''table ip {TABLE} {{
 comment "HappyNewMah device-only Unicom return routing"
 chain ingress {{
  type filter hook prerouting priority -90; policy accept;
  iifname "{interface}" ether saddr {mac} ip daddr {local.ip} tcp dport 23989 ct direction original ct state new counter ct mark set {MARK}
 }}
 chain reply {{
  type route hook output priority mangle; policy accept;
  ip saddr {local.ip} tcp sport 23989 ct direction reply ct mark {MARK} counter meta mark set ct mark
 }}
}}
'''

def assert_owned_routes(config):
    interface, local, gateway = validate(config)
    result = subprocess.run(['ip', '-j', '-4', 'route', 'show', 'table', ROUTE_TABLE], capture_output=True, text=True, timeout=10)
    if result.returncode not in (0, 2):
        raise RuntimeError('Cannot inspect reserved return-route table')
    routes = json.loads(result.stdout or '[]')
    for route in routes:
        dst = route.get('dst', 'default')
        if (route.get('dev') != interface or dst not in ('default', str(local.network))
                or dst == 'default' and route.get('gateway') != str(gateway)):
            raise RuntimeError('Reserved return-route table already has foreign routes')
    rules = json.loads(run(['ip', '-j', '-4', 'rule', 'show']).stdout)
    for rule in rules:
        if rule.get('priority') == int(PREFERENCE) and (
                str(rule.get('table')) != ROUTE_TABLE or rule.get('fwmark') not in (MARK, MARK + '/0xffffffff')):
            raise RuntimeError('Reserved route-rule priority is already used')
    return any(rule.get('priority') == int(PREFERENCE) for rule in rules)

def apply(config):
    interface, local, gateway = validate(config)
    has_rule = assert_owned_routes(config)
    subprocess.run(['ping', '-n', '-c', '1', '-W', '1', '-I', interface, str(gateway)],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
    neighbors = json.loads(run(['ip', '-j', 'neigh', 'show', 'to', str(gateway), 'dev', interface]).stdout)
    if len(neighbors) != 1 or not neighbors[0].get('lladdr') or 'FAILED' in neighbors[0].get('state', []):
        raise RuntimeError('Return gateway neighbor is unresolved; no rules changed')
    rules = render(config, neighbors[0]['lladdr'])
    table = subprocess.run(['nft', 'list', 'table', 'ip', TABLE], capture_output=True, text=True)
    exists = table.returncode == 0
    if exists and 'HappyNewMah device-only Unicom return routing' not in table.stdout:
        raise RuntimeError('Reserved nftables table belongs to another service')
    batch = (f'delete table ip {TABLE}\n' if exists else '') + rules
    run(['nft', '--check', '-f', '-'], input=batch)
    run(['ip', 'route', 'replace', str(local.network), 'dev', interface, 'src', str(local.ip), 'table', ROUTE_TABLE])
    run(['ip', 'route', 'replace', 'default', 'via', str(gateway), 'dev', interface, 'table', ROUTE_TABLE])
    if not has_rule:
        run(['ip', 'rule', 'add', 'pref', PREFERENCE, 'fwmark', MARK, 'lookup', ROUTE_TABLE])
    run(['nft', '-f', '-'], input=batch)
    print(json.dumps({'ok': True, 'interface': interface, 'gateway': str(gateway),
                      'scope': 'router-forwarded-device-tcp-23989-replies-only', 'table': ROUTE_TABLE}))

def apply_with_retry(config):
    # Keep the oneshot unit activating so dependent TLS ingress starts only
    # after routing succeeds, even if network-online precedes address setup.
    validate(config)
    failures = 0
    while True:
        try:
            apply(config)
            return
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            delay = RETRY_DELAYS[min(failures, len(RETRY_DELAYS) - 1)]
            failures += 1
            print(json.dumps({'ok': False, 'action': 'retry-return-route',
                              'attempt': failures, 'retryInSeconds': delay,
                              'error': str(error)}), flush=True)
            time.sleep(delay)

def remove(config):
    has_rule = assert_owned_routes(config)
    table = subprocess.run(['nft', 'list', 'table', 'ip', TABLE], capture_output=True, text=True)
    if table.returncode == 0:
        if 'HappyNewMah device-only Unicom return routing' not in table.stdout:
            raise RuntimeError('Reserved nftables table belongs to another service')
        run(['nft', 'delete', 'table', 'ip', TABLE])
    if has_rule:
        run(['ip', 'rule', 'del', 'pref', PREFERENCE, 'fwmark', MARK, 'lookup', ROUTE_TABLE])
    run(['ip', 'route', 'flush', 'table', ROUTE_TABLE])

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['apply', 'remove'])
    parser.add_argument('--retry', action='store_true', help='Retry apply until the network is ready (maximum delay 60s)')
    args = parser.parse_args()
    if args.retry and args.action != 'apply':
        parser.error('--retry is only supported with apply')
    if not Path('/etc/happynewmah-devices/return-route.json').exists():
        raise SystemExit('Return routing is not configured')
    import os
    if os.geteuid() != 0:
        raise SystemExit('Return routing requires root')
    config = json.loads(CONFIG.read_text())
    (apply_with_retry if args.retry else apply if args.action == 'apply' else remove)(config)
