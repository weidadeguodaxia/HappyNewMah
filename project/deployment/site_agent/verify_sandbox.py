#!/usr/bin/env python3
"""Run the disposable real-container test with the production broker's sandbox."""
import argparse
import contextlib
from datetime import datetime,timezone
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
from uuid import uuid4

HERE=Path(__file__).resolve().parent
DEFAULT_PROOF=Path('/opt/HappyNewMah/deployment-archives/site-agent-publishing-20261107/isolated-verification.json')
PROPERTIES=(
    'NoNewPrivileges=yes','PrivateTmp=yes','ProtectSystem=strict','ProtectHome=yes',
    'ProtectKernelTunables=yes','ProtectKernelModules=yes','ProtectControlGroups=yes',
    'RestrictAddressFamilies=AF_UNIX',
    'CapabilityBoundingSet=CAP_DAC_OVERRIDE CAP_DAC_READ_SEARCH CAP_CHOWN CAP_FOWNER CAP_SYS_PTRACE',
    'LimitNOFILE=1024','TasksMax=128','MemoryMax=256M','CPUQuota=100%',
)


def main():
    if os.geteuid()!=0:raise SystemExit('Host root is required')
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--proof',type=Path,default=DEFAULT_PROOF)
    args=parser.parse_args()
    start=time.monotonic();unit='hnm-site-agent-sandbox-'+uuid4().hex[:12]
    report={'passed':False,'cleanupErrors':[],'sandboxProperties':list(PROPERTIES),
        'time':datetime.now(timezone.utc).isoformat(),'checks':[]}
    output_error=''
    try:
        with tempfile.TemporaryDirectory(prefix='sa-',dir='/opt') as directory:
            props=[*PROPERTIES,'ReadWritePaths='+directory]
            command=['systemd-run','--quiet','--wait','--collect','--pipe','--unit='+unit,
                *['--property='+prop for prop in props],'/usr/bin/python3','-I','-B',
                str(HERE/'verify_isolated.py'),'--root',directory]
            completed=subprocess.run(command,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=120)
            output_error=completed.stderr.decode(errors='replace')[-6000:]
            try:
                result=json.loads(completed.stdout.decode().strip().splitlines()[-1])
            except (IndexError,ValueError,UnicodeError):result={}
            report.update({'passed':completed.returncode==0 and result.get('passed') is True and result.get('cleanupErrors')==[],
                'cleanupErrors':result.get('cleanupErrors',[]),'checks':result.get('checks',[]),
                'exitCode':completed.returncode,'elapsedSeconds':round(time.monotonic()-start,3)})
    except Exception as error:
        report['error']=type(error).__name__
    finally:
        # The test's own finally checks each temporary container and peer. This
        # outer guard also stops a transient sandbox after a timeout or crash.
        subprocess.run(['systemctl','stop',unit],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=10)
        if subprocess.run(['systemctl','is-active','--quiet',unit],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=10).returncode==0:
            report['cleanupErrors'].append('Temporary sandbox unit remains active');report['passed']=False
        args.proof.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        descriptor,name=tempfile.mkstemp(prefix='.site-agent-proof-',dir=args.proof.parent)
        try:
            with os.fdopen(descriptor,'w') as handle:
                json.dump(report,handle,indent=2);handle.write('\n');handle.flush();os.fsync(handle.fileno())
            os.replace(name,args.proof)
        finally:
            with contextlib.suppress(FileNotFoundError):os.unlink(name)
    print(json.dumps(report))
    if not report['passed']:
        if output_error:print(output_error,file=__import__('sys').stderr)
        raise SystemExit('Site agent sandbox verification failed')


if __name__=='__main__':main()
