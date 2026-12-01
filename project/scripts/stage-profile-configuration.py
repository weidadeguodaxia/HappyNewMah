#!/usr/bin/env python3
"""Create a fresh staging directory. Never install/restart host services or containers."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil

ROOT = Path(__file__).resolve().parents[1]
BASELINES = {'host_controller.py': '4ec4eb9c137c296aff7008c7cf09db52e2f1acc8177614f478da4bf7882f6bed',
             'runtime_profiles.py': 'b1e0f0ac0ba03936ec32e0d4b2da343815df5b59b6e98f8b9fb856a1dc782d9e'}


def stage(source, output):
    sources = {}
    for filename, expected in BASELINES.items():
        raw = (source / filename).read_bytes()
        if hashlib.sha256(raw).hexdigest() != expected:
            raise ValueError('Source baseline mismatch: ' + filename)
        sources[filename] = raw.decode()
    if output.exists():
        raise ValueError('Output must be a new directory')
    output.mkdir(parents=True)
    for filename, text in sources.items():
        if filename == 'host_controller.py':
            original = 'require(WEB_PROFILE.fullmatch(name) and isinstance(item, dict)'
            replacement = "require((WEB_PROFILE.fullmatch(name) or re.fullmatch(r'default|p-[a-f0-9]{32}', name)) and isinstance(item, dict)"
            if text.count(original) != 1:
                raise ValueError('Bootstrap validation marker mismatch')
            text = text.replace(original, replacement)
        extension = 'host_configuration' if filename == 'host_controller.py' else 'runtime_configuration'
        marker = 'if __name__ == "__main__":'
        if text.count(marker) != 1:
            raise ValueError('Entrypoint marker mismatch')
        text = text.replace(marker, f'import {extension}\n{extension}.install(sys.modules[__name__])\n\n' + marker)
        (output / filename).write_text(text)
        shutil.copyfile(ROOT / 'deployment/p2' / (extension + '.py'), output / (extension + '.py'))
    manifest = {'baselineSha256': BASELINES, 'outputSha256': {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(output.glob('*.py'))},
        'profileConfigurationVersion': 1, 'installed': False}
    (output / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
    return manifest


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    stage(args.source, args.output)
    print('Configuration extension staged; no deployment performed.')
