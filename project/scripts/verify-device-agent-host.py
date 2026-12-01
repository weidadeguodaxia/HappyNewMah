#!/usr/bin/env python3
"""Read-only real tenant bridge identity checks, including a wrong container."""
import json
from pathlib import Path
import socket
import subprocess

ROOT=Path('/var/lib/happynewmah-runtime')

def run(args):return subprocess.run(args,check=True,capture_output=True,text=True,timeout=45)

def main():
    records=[]
    for path in ROOT.glob('*.json'):
        item=json.loads(path.read_text())
        if item.get('state')=='ready' and item.get('container_id'):records.append(item)
    results=[]
    for item in records:
        container=item['container_id'];owner=item['user_id']
        who=json.loads(run(['docker','exec','--user','10000:10000',container,'python3','/etc/codex/bin/hnm-devices','whoami']).stdout)
        listing=json.loads(run(['docker','exec','--user','10000:10000',container,'python3','/etc/codex/bin/hnm-devices','list']).stdout)
        if not who.get('ok') or who['result']['ownerId']!=owner or not listing.get('ok'):raise RuntimeError('Tenant bridge did not match owner')
        path=Path('/opt/HappyNewMah-user-postgresql')/owner/'client/device-agent.sock'
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(5);connection.connect(str(path));connection.sendall(b'{"action":"list","params":{}}\n')
            rejected=json.loads(connection.recv(4096))
        if rejected['status']!=403:raise RuntimeError('Host root peer was accepted')
        image=run(['docker','inspect','--format','{{.Config.Image}}',container]).stdout.strip()
        code="import json,socket; c=socket.socket(socket.AF_UNIX); c.settimeout(10); c.connect('/run/hm-postgresql/client/device-agent.sock'); c.sendall(b'{\"action\":\"list\",\"params\":{}}\\n'); v=json.loads(c.recv(4096)); print(json.dumps({'status':v['status']}))"
        out=run(['docker','run','--rm','--network','none','--user','10000:10000','--cap-drop','ALL','--security-opt','no-new-privileges','--read-only','--entrypoint','python3','--memory','96m','--cpus','0.25','--pids-limit','32','--mount','type=bind,source='+str(path.parent)+',target=/run/hm-postgresql/client,readonly',image,'-c',code])
        if json.loads(out.stdout)['status']!=403:raise RuntimeError('Unregistered container with same UID and mounted socket was accepted')
        results.append({'ownerMatched':True,'listAvailable':True,'hostRootRejected':True,'wrongContainerRejected':True})
    if not records:raise RuntimeError('No real ready tenant to verify')
    print(json.dumps({'passed':True,'realTenants':len(records),'results':results}))
if __name__=='__main__':main()
