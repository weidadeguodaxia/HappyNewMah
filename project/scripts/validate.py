"""Scoped development checks with per-stage timings; run inside the manager."""
import argparse
from pathlib import Path
import subprocess
import sys
from time import monotonic

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=('related', 'api', 'ui', 'all', 'frontend', 'release'))
    options, arguments = parser.parse_known_args()
    if options.mode in ('frontend', 'release') and arguments:
        parser.error('frontend/release do not accept pytest arguments')
    if options.mode == 'related':
        selectors = [ROOT / value.split('::', 1)[0] for value in arguments]
        if not any(path.is_file() and path.suffix == '.py'
                   and path.resolve().is_relative_to((ROOT / 'tests').resolve())
                   for path in selectors):
            parser.error('related requires an explicit tests/test_*.py file or node ID')

    steps = []
    if options.mode == 'release':
        steps.extend([
            ('JavaScript syntax', ['node', 'scripts/check.mjs']),
            ('Python syntax', [sys.executable, '-m', 'compileall', '-q', 'backend']),
        ])
    if options.mode in ('frontend', 'release'):
        steps.extend([
            ('TypeScript', ['node', 'node_modules/typescript/bin/tsc', '-p', 'frontend/tsconfig.json']),
            ('Vite build', ['node', 'node_modules/vite/bin/vite.js', 'build', '--config', 'frontend/vite.config.ts', 'frontend']),
        ])
    else:
        selection = {'api': ['-m', 'not browser'], 'ui': ['-m', 'browser']}.get(options.mode, [])
        steps.append(('pytest ' + options.mode, [sys.executable, '-m', 'pytest', '-ra', '--durations=10', *selection, *arguments]))

    started = monotonic()
    try:
        for label, command in steps:
            step_started = monotonic()
            print(f'\n[validation] {label} started', flush=True)
            try:
                result = subprocess.run(command, cwd=ROOT, check=False)
            except OSError as error:
                print(f'[validation] {label}: {error}', file=sys.stderr, flush=True)
                return 1
            print(f'[validation] {label}: exit={result.returncode}, {monotonic() - step_started:.2f}s', flush=True)
            if result.returncode:
                return result.returncode if result.returncode > 0 else 128 - result.returncode
        return 0
    except KeyboardInterrupt:
        return 130
    finally:
        print(f'[validation] total: {monotonic() - started:.2f}s', flush=True)


if __name__ == '__main__':
    raise SystemExit(main())
