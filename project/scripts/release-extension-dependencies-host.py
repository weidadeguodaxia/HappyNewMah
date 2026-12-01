#!/usr/bin/env python3
"""Activate fixed extension dependency helpers without rebuilding user containers."""
import argparse
import ast
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

PROJECT = Path('/opt/HappyNewMah/project')
HOST = Path('/usr/local/lib/happynewmah-runtime')
PROXY = Path('/usr/local/lib/happynewmah-model-proxy')


def replace_function(current, desired, name):
    def location(source):
        return next(node for node in ast.parse(source).body if isinstance(node, ast.FunctionDef) and node.name == name)
    original = location(current)
    replacement = location(desired)
    original_lines, desired_lines = current.splitlines(keepends=True), desired.splitlines(keepends=True)
    return ''.join([*original_lines[:original.lineno - 1],
                    *desired_lines[replacement.lineno - 1:replacement.end_lineno],
                    *original_lines[original.end_lineno:]])


def atomic(target, data, mode=0o644):
    descriptor, name = tempfile.mkstemp(prefix='.dependencies-', dir=target.parent)
    try:
        with os.fdopen(descriptor, 'wb') as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
            os.fchmod(output.fileno(), mode)
        os.replace(name, target)
    finally:
        Path(name).unlink(missing_ok=True)


def run(command):
    subprocess.run(command, check=True, timeout=180)


def activate():
    started = time.monotonic()
    package = PROJECT / 'codex/extensions/browser-package'
    if not (package / 'manifest.json').is_file() or not (package / 'node').is_file():
        raise ValueError('Prepare and verify the browser package before activation')
    baseline = (PROJECT / 'deployment/p2/host_model_proxy.baseline.py').read_text()
    current = (PROXY / 'host_model_proxy.py').read_text()
    if '_routing_module.install' not in current or 'daily_request_limit' in current:
        raise ValueError('Unexpected live proxy variant; inspect before applying a function-only patch')
    updated = replace_function(current, baseline, 'validate_body')
    compile(updated, str(PROXY / 'host_model_proxy.py'), 'exec')
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    archive = Path('/opt/HappyNewMah/deployment-archives') / ('extension-dependencies-' + stamp)
    archive.mkdir(mode=0o700)
    targets = {
        HOST / 'extensions_contract.py': (PROJECT / 'deployment/extensions/contract.py').read_bytes(),
        PROXY / 'host_model_proxy.py': updated.encode(),
        PROXY / 'host_model_routing.py': (PROJECT / 'deployment/p2/host_model_routing.py').read_bytes(),
    }
    for target in targets:
        shutil.copy2(target, archive / (target.parent.name + '-' + target.name))
    before = subprocess.check_output(['docker', 'ps', '--format', '{{.ID}} {{.Names}}'], text=True)
    (archive / 'containers-before.txt').write_text(before)
    files = ('runtime.py', 'contract.py', 'dependencies.py', 'browser-fonts.conf')
    for name in files:
        atomic(PROJECT / 'codex/extensions' / name, (PROJECT / 'deployment/extensions' / name).read_bytes())
    for target, data in targets.items():
        atomic(target, data)
    try:
        run(['systemctl', 'restart', 'happynewmah-runtime.service', 'happynewmah-model-proxy.service'])
        run(['docker', 'exec', 'happynewmah-manager', 'managerctl', 'restart'])
        run(['systemctl', 'is-active', '--quiet', 'happynewmah-runtime.service', 'happynewmah-model-proxy.service'])
        after = subprocess.check_output(['docker', 'ps', '--format', '{{.ID}} {{.Names}}'], text=True)
        if sorted(before.splitlines()) != sorted(after.splitlines()):
            raise ValueError('Running container identities changed; inspect deployment')
    except BaseException:
        for target in targets:
            atomic(target, (archive / (target.parent.name + '-' + target.name)).read_bytes())
        subprocess.run(['systemctl', 'restart', 'happynewmah-runtime.service', 'happynewmah-model-proxy.service'], check=False)
        raise
    result = {'activated': True, 'tenantRebuild': False, 'schemaChange': False,
              'seconds': round(time.monotonic() - started, 2), 'archive': str(archive)}
    (archive / 'activation.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--activate', action='store_true', required=True)
    parser.parse_args()
    activate()
