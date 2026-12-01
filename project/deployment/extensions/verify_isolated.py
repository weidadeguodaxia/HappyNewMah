#!/usr/bin/env python3
"""Verify public default materials in one disposable, unprivileged offline container."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import uuid

SCRIPT = r'''
import base64, hashlib, json, pathlib, subprocess, sys
sys.path.insert(0, '/ext')
import runtime
runtime.discovery = lambda: None
root = pathlib.Path('/runtime/home/.codex'); root.mkdir(parents=True)
(root/'config.toml').write_text('# personal config test fixture\n')
sources=[]
for item in json.loads(pathlib.Path('/packages/manifest.json').read_text()):
 key=hashlib.sha256((item['repository'].lower()+'@'+item['commit']).encode()).hexdigest()+'.zip'
 raw=(pathlib.Path('/packages')/key).read_bytes()
 assert hashlib.sha256(raw).hexdigest()==item['archiveSha256']
 sources.append({**item,'archive':base64.b64encode(raw).decode()})
result=runtime.perform({'action':'install_many','sources':sources,'bootstrap':True,'defaults':True})
assert len(result['installed'])==14 and result['defaultsInitialized']
assert all(i['present'] for i in result['installed'])
for i in result['installed']:
 location=runtime.SKILLS/('hnm-'+i['id'])
 if i['repository'].lower()=='leonxlnx/taste-skill-classics':
  assert 'allow_implicit_invocation: false' in (location/'agents/openai.yaml').read_text()
 if i['name']=='ui-ux-pro-max':
  run=subprocess.run([sys.executable,str(location/'scripts/search.py'),'dashboard','--design-system'],capture_output=True,timeout=20)
  assert run.returncode==0,run.stderr.decode()
  assert len(run.stdout)>500
  assert '${CLAUDE_PLUGIN_ROOT}' not in (location/'SKILL.md').read_text()
assert (root/'config.toml').read_text()=='# personal config test fixture\n'
# User files and disabled state survive an independent helper invocation.
i=result['installed'][0]
changed=runtime.perform({'action':'toggle','id':i['id'],'enabled':False,'expectedRevision':result['revision']})
proc=subprocess.run([sys.executable,'-I','-B','/ext/runtime.py'],input=b'{"action":"list"}',capture_output=True,timeout=20)
new=json.loads(proc.stdout)
assert new['ok'] and new['extensions']['revision']==changed['revision']
assert next(v for v in new['extensions']['installed'] if v['id']==i['id'])['state']=='disabled'
print(json.dumps({'checks':['UID10000','network-none','14-pinned-skills','all-installed-files','classics-explicit-policy','uiux-real-offline-design-system','personal-config-preserved','independent-process-persistence'],'installed':14,'uid':__import__('os').getuid()}))
'''


def main():
    parser=argparse.ArgumentParser(); parser.add_argument('--image',required=True); parser.add_argument('--packages',required=True)
    args=parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='hnm-extensions-verify-') as name:
        root=Path(name); root.chmod(0o755)
        public=root/'public'; public.mkdir(mode=0o755)
        for file in Path(args.packages).iterdir():
            if file.is_file() and (file.suffix=='.zip' or file.name=='manifest.json'):
                shutil.copyfile(file,public/file.name); (public/file.name).chmod(0o444)
        runtime=root/'runtime'; runtime.mkdir(mode=0o700); os.chown(runtime,10000,10000)
        cmd=['docker','run','--rm','--name','hnm-extensions-verify-'+uuid.uuid4().hex[:10],
             '--network','none','--read-only','--user','10000:10000','--cap-drop','ALL',
             '--security-opt','no-new-privileges','--tmpfs','/tmp:rw,mode=1777',
             '--mount',f'type=bind,source={runtime},target=/runtime',
             '--mount',f'type=bind,source={public},target=/packages,readonly',
             '--mount',f'type=bind,source={Path(__file__).resolve().parent},target=/ext,readonly',
             '--entrypoint','/usr/local/bin/python',args.image,'-I','-B','-c',SCRIPT]
        result=subprocess.run(cmd,capture_output=True,timeout=90)
        if result.returncode:
            raise RuntimeError(result.stderr.decode()[-5000:] or result.stdout.decode()[-5000:])
        print(result.stdout.decode().strip())


if __name__=='__main__': main()
