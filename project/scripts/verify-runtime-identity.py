#!/usr/bin/env python3
"""Compare runtime supplementary groups using only synthetic data and zero-byte opens.

No account/group changes. No credential contents are read. Needs existing sudo
rights to launch fixed setpriv probes, but does not modify services or mounts.
"""
import argparse
import json
import os
import pwd
import subprocess
import tempfile
from pathlib import Path

CHILD = r'''
import errno,json,os,sys
paths=json.loads(sys.argv[1])
checks=[]
for path in paths:
    item={'path':path,'readable':os.access(path,os.R_OK),'writable':os.access(path,os.W_OK)}
    try:
        fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        os.close(fd)  # Deliberately never read a single byte.
        item['openWithoutReading']='allowed'
    except OSError as error:
        item['openWithoutReading']=errno.errorcode.get(error.errno,str(error.errno))
    checks.append(item)
status={}
with open('/proc/self/status',encoding='utf8') as source:
    for line in source:
        key,_,value=line.partition(':')
        if key in ['Uid','Gid','Groups','CapEff','CapPrm','CapAmb','NoNewPrivs']:
            status[key]=value.strip()
print(json.dumps({'uid':os.getresuid(),'gid':os.getresgid(),'groups':os.getgroups(),'processStatus':status,'checks':checks}))
'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--strict', action='store_true', help='exit 2 if the existing runtime identity has unsafe access')
    args = parser.parse_args()
    runtime = pwd.getpwnam('hermes')
    paths = ['/home/lion', '/home/lion/.config/happynewmah/postgresql.env',
             '/workspace/HappyNewMah/demo/app.js', '/home/hermes/.hermes',
             '/run/happynewmah-supervisor.sock']
    with tempfile.TemporaryDirectory(prefix='hm-p0-dac-', dir='/tmp') as temporary:
        os.chmod(temporary, 0o755)
        canary = Path(temporary) / 'mode000-canary'
        canary.write_text('synthetic-public-canary\n', encoding='utf8')
        canary.chmod(0)
        paths.append(str(canary))
        results = {}
        for label, groups in [('without_supplementary_groups', []), ('hermes_group_only', [runtime.pw_gid]), ('hostdata_group_only', [1000])]:
            command = ['/usr/bin/sudo', '-n', '/usr/bin/setpriv',
                       f'--reuid={runtime.pw_uid}', f'--regid={runtime.pw_gid}',
                       '--inh-caps=-all', '--ambient-caps=-all', '--no-new-privs']
            command += ['--groups=' + ','.join(map(str, groups))] if groups else ['--clear-groups']
            command += ['/usr/local/bin/python3', '-I', '-B', '-c', CHILD, json.dumps(paths)]
            completed = subprocess.run(command, capture_output=True, text=True, timeout=10, env={'PATH': '/usr/local/bin:/usr/bin:/bin'})
            if completed.returncode:
                results[label] = {'status': 'unavailable', 'exitCode': completed.returncode}
            else:
                results[label] = {'status': 'checked', **json.loads(completed.stdout)}
        # Only remove the canary created by this invocation.
        canary.chmod(0o600)
    good = results.get('without_supplementary_groups', {})
    bad = results.get('hostdata_group_only', {})
    def credential_open(result):
        return next((c['openWithoutReading'] for c in result.get('checks', []) if c['path'].endswith('postgresql.env')), 'unverified')
    unsafe = credential_open(bad) == 'allowed'
    print(json.dumps({
        'scope': 'identity diagnostic; not cross-user container acceptance',
        'credentialContentRead': False,
        'groupsModified': False,
        'matrix': results,
        'hostdataChangesCredentialAccess': unsafe and credential_open(good) == 'EACCES',
        'runtimeIntegrationAllowed': False,
        'nextStep': 'Use independently isolated runtime containers and validate storage without hostdata; do not remove groups from the existing gateway account.'
    }, indent=2, ensure_ascii=False))
    return 2 if args.strict and (unsafe or any(r['status'] != 'checked' for r in results.values())) else 0


if __name__ == '__main__':
    raise SystemExit(main())
