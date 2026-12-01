#!/usr/bin/env python3
"""Disposable real-container checks of the new raw network broker boundary.

Uses two private network=none containers, a separate UID3122 platform test peer
and an ephemeral independent key. Production registry, users and keys unchanged.
"""
import argparse
import asyncio
import contextlib
import json
import os
from pathlib import Path
import secrets
import stat
import subprocess
import sys
import tempfile
from uuid import uuid4

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import broker

CLIENT = """import json,socket,sys
s=socket.socket(socket.AF_UNIX);s.settimeout(15)
try:
 s.connect(sys.argv[1]);s.sendall(sys.stdin.buffer.read(32768))
 f=s.makefile('rb');value=json.loads(f.readline())
 if value.get('ok'):
  s.sendall(b'IDENTITY\\n');data=f.readline();value=json.loads(data) if data else {'transportError':'EOF'}
 print(json.dumps(value))
except (OSError,ValueError):print(json.dumps({'transportError':'EOF'}))
finally:s.close()
"""
STREAM = """import hashlib,json,socket,sys
s=socket.socket(socket.AF_UNIX);s.settimeout(15);s.connect(sys.argv[1]);s.sendall(b'{"host":"echo.example","port":443}\\n')
f=s.makefile('rb');value=json.loads(f.readline());assert value.get('ok')
p=bytes(range(256))*128;total=0
for i in range(16):
 s.sendall(p);out=f.read(len(p));assert out==p;total+=len(out)
print(json.dumps({'ok':True,'bytes':total,'hash':hashlib.sha256(p).hexdigest()}));s.close()
"""
WAIT = """import json,socket,sys
s=socket.socket(socket.AF_UNIX);s.settimeout(15);s.connect(sys.argv[1]);s.sendall(b'{"host":"wait.example","port":443}\\n')
f=s.makefile('rb');assert json.loads(f.readline()).get('ok');s.sendall(b'x');assert f.read(1)==b'x'
print('READY',flush=True)
assert f.read(1)==b'';print(json.dumps({'revoked':True}),flush=True)
"""
HALF = """import json,socket,sys
s=socket.socket(socket.AF_UNIX);s.settimeout(15);s.connect(sys.argv[1]);s.sendall(b'{"host":"halfclose.example","port":443}\\n')
f=s.makefile('rb');assert json.loads(f.readline()).get('ok');s.sendall(b'request-body');s.shutdown(socket.SHUT_WR)
assert f.read()==b'r'*131072;print(json.dumps({'halfClose':True,'bytes':131072}));s.close()
"""


def docker(args, data=None, timeout=30):
    value = subprocess.run(['/usr/bin/docker', '--host', 'unix:///var/run/docker.sock', *args], input=data,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    if value.returncode:
        raise RuntimeError('Disposable network Docker check failed')
    return value.stdout


def record(registry, identity, state='ready'):
    path = registry / (identity.owner + '.json')
    temporary = path.with_suffix('.pending')
    temporary.write_text(json.dumps({'user_id': identity.owner, 'name': identity.name, 'container_id': identity.container_id,
                                    'instance': identity.instance, 'state': state}))
    temporary.chmod(0o600)
    temporary.replace(path)


def raw_call(container, path='/run/hm-postgresql/client/network.sock', value=None, user='10000:10000', code=CLIENT):
    data = json.dumps(value or {'host': 'identity.example', 'port': 443}).encode() + b'\n'
    output = docker(['exec', '-i', '--user', user, container, '/usr/local/bin/python', '-I', '-B', '-c', code, path], data)
    return json.loads(output)


async def call(*args, **kwargs):
    return await asyncio.to_thread(raw_call, *args, **kwargs)


def launch(image, owner, instance, runtime, client, cross=None):
    args = ['run', '-d', '--name', 'happynewmah-runtime-' + owner, '--network', 'none', '--read-only', '--cap-drop', 'ALL',
            '--security-opt', 'no-new-privileges', '--pids-limit', '64', '--memory', '128m', '--cpus', '.5', '--user', '10000:10000',
            '--label', 'app=happynewmah-runtime', '--label', 'owner=' + owner, '--label', 'instance=' + instance,
            '--mount', 'type=bind,src=' + str(runtime) + ',dst=/runtime',
            '--mount', 'type=bind,src=' + str(client) + ',dst=/run/hm-postgresql/client,readonly',
            '--tmpfs', '/tmp:rw,nosuid,nodev,size=8m,uid=10000,gid=10000']
    if cross:
        args += ['--mount', 'type=bind,src=' + str(cross) + ',dst=/other-client,readonly']
    args += ['--entrypoint', '/usr/local/bin/python', image, '-c', 'import time;time.sleep(900)']
    return docker(args).decode().strip()


async def verify(root, containers, background):
    root.chmod(0o755)
    identity = broker.load_identity()
    registry = root / 'registry'; registry.mkdir(mode=0o700)
    clients = root / 'clients'; clients.mkdir(mode=0o755)
    platform = root / 'platform'; platform.mkdir(mode=0o700); os.chown(platform, 3122, 3122)
    private = root / 'bridge.key'; key = secrets.token_hex(32); private.write_text(key); private.chmod(0o600)
    unit = 'hnm-network-test-platform-' + uuid4().hex[:10]
    peer = subprocess.Popen(['systemd-run', '--quiet', '--collect', '--pipe', '--unit=' + unit,
        '--property=NoNewPrivileges=yes', '--property=ProtectSystem=strict', '--property=ReadWritePaths=' + str(platform),
        '/usr/bin/setpriv', '--reuid=3122', '--regid=3122', '--clear-groups',
        '/usr/bin/python3', '-I', '-B', str(HERE / 'fake_platform.py')], stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    peer.unit = unit; background.append(peer)
    peer.stdin.write(json.dumps({'socket': str(platform / 'bridge.sock'), 'key': key}).encode()); peer.stdin.close()
    for _ in range(60):
        if (platform / 'bridge.sock').exists():
            break
        if peer.poll() is not None:
            raise RuntimeError('Disposable platform peer failed')
        await asyncio.sleep(.05)
    else:
        raise RuntimeError('Disposable platform peer did not start')
    image = json.loads(Path('/etc/happynewmah-runtime/config.json').read_text())['image']
    owners = [str(uuid4()), str(uuid4())]; rows = []
    for index, owner in enumerate(owners):
        client = clients / owner / 'client'; client.mkdir(parents=True, mode=0o755); os.chown(client, 0, 10000)
        runtime = root / ('runtime-' + str(index)); runtime.mkdir(); os.chown(runtime, 10000, 10000)
        instance = str(uuid4())
        container = await asyncio.to_thread(launch, image, owner, instance, runtime, client, clients / owners[0] / 'client' if index else None)
        containers.append(container)
        row = identity.Identity(owner, container, instance, 'happynewmah-runtime-' + owner)
        record(registry, row); rows.append((row, runtime, client))
    broker.PLATFORM_SOCKET = platform / 'bridge.sock'; broker.KEY = private
    instance = broker.make_broker(identity)(registry=registry, client_root=clients)
    async def no_proxy(_):
        return  # This test exercises raw UDS, not the separately-tested loopback bridge.
    instance.ensure_proxy = no_proxy
    try:
        await instance.reconcile()
        assert len(instance.listeners) == 2
        for row, runtime, client in rows:
            result = await call(row.container_id)
            assert result['owner'] == row.owner and result['containerId'] == row.container_id and result['instance'] == row.instance
            assert result['signatureVerified'] and result['platformUid'] == 3122
            info = (client / 'network.sock').stat()
            assert info.st_uid == 0 and info.st_gid == 10000 and stat.S_IMODE(info.st_mode) == 0o660
        a, aruntime, aclient = rows[0]; b, bruntime, bclient = rows[1]
        output = await asyncio.to_thread(docker, ['exec', '--user', '10000:10000', a.container_id, '/usr/local/bin/python', '-c',
            "from pathlib import Path\ntry: Path('/run/hm-postgresql/client/no-write').write_text('x'); print('WRITABLE')\nexcept OSError: print('READ_ONLY')"])
        assert output.strip() == b'READ_ONLY'
        assert (await call(a.container_id, user='0:0'))['status'] == 403
        assert (await call(b.container_id, path='/other-client/network.sock'))['status'] == 403
        assert not (await call(a.container_id, value={'host': 'identity.example', 'port': 443, 'owner': b.owner})).get('ok')
        assert not (await call(a.container_id, value={'host': 'identity.example', 'port': 22})).get('ok')
        denied = await call(a.container_id, value={'host': 'deny.example', 'port': 443})
        assert denied['status'] == 403 and denied['error']['code'] == 'TEST_POLICY_DENIED'
        stream = await call(a.container_id, code=STREAM)
        assert stream['ok'] and stream['bytes'] == 524288
        half = await call(a.container_id, code=HALF)
        assert half['halfClose'] and half['bytes'] == 131072
        host = await asyncio.to_thread(subprocess.run, ['systemd-run', '--quiet', '--wait', '--collect', '--pipe',
            '--unit=hnm-network-test-host-' + uuid4().hex[:10], '--property=NoNewPrivileges=yes', '--property=ProtectSystem=strict',
            '/usr/bin/setpriv', '--reuid=10000', '--regid=10000', '--clear-groups',
            '/usr/bin/python3', '-I', '-B', '-c', CLIENT, str(aclient / 'network.sock')],
            input=b'{"host":"identity.example","port":443}\n', stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
        assert host.returncode == 0 and json.loads(host.stdout)['status'] == 403
        pending = subprocess.Popen(['/usr/bin/docker', 'exec', '--user', '10000:10000', a.container_id,
                                    '/usr/local/bin/python', '-I', '-B', '-c', WAIT, '/run/hm-postgresql/client/network.sock'],
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        background.append(pending)
        assert await asyncio.to_thread(pending.stdout.readline) == b'READY\n'
        record(registry, a, state='retained')
        await instance.reconcile()
        result = await asyncio.to_thread(pending.communicate, timeout=5)
        assert pending.returncode == 0 and json.loads(result[0])['revoked']
        assert not (aclient / 'network.sock').exists()
        assert (await call(b.container_id))['owner'] == b.owner
        await asyncio.to_thread(docker, ['stop', '-t', '1', b.container_id]); await instance.reconcile()
        assert b.owner not in instance.listeners and not (bclient / 'network.sock').exists()
        return {'checks': ['two-network-none-containers', 'UID10000-kernel-peer', 'readonly-client-mount',
            'UID3122-platform-peer', 'independent-signed-stream-handshake', 'container-root-rejected', 'cross-user-cgroup-rejected',
            'host-same-UID-rejected', 'owner-spoof-rejected', 'non-HTTP-port-rejected', 'platform-policy-denial-preserved',
            '524288-byte-transparent-stream', '131072-byte-delayed-half-close-response', 'active-stream-revoked', 'other-user-preserved', 'stopped-container-revoked']}
    finally:
        for owner in list(instance.listeners):
            await instance.remove(owner)


def execute(root):
    containers = []; background = []; errors = []; result = None; failure = None
    try:
        result = asyncio.run(verify(root, containers, background))
    except Exception as error:
        failure = error
    finally:
        for value in containers:
            with contextlib.suppress(Exception):
                docker(['rm', '-f', value])
        for process in background:
            if getattr(process, 'unit', None):
                with contextlib.suppress(Exception):
                    subprocess.run(['systemctl', 'stop', process.unit], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
            if process.poll() is None:
                process.terminate()
            with contextlib.suppress(Exception):
                process.wait(timeout=3)
            if process.poll() is None:
                process.kill(); process.wait()
        for value in containers:
            check = subprocess.run(['/usr/bin/docker', 'inspect', '--format', '{{.Id}}', value],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
            if check.returncode == 0:
                errors.append('Temporary container remains')
    report = {**(result or {}), 'passed': failure is None and not errors, 'cleanupErrors': errors}
    print(json.dumps(report), flush=True)
    if failure:
        raise failure
    if errors:
        raise RuntimeError('Temporary network resources not cleaned')


def main():
    if os.geteuid() != 0:
        raise SystemExit('Host root required for disposable kernel verification')
    parser = argparse.ArgumentParser(description=__doc__); parser.add_argument('--root', type=Path)
    args = parser.parse_args()
    if args.root:
        if any(args.root.iterdir()):
            raise SystemExit('Verification root must be empty')
        execute(args.root)
    else:
        with tempfile.TemporaryDirectory(prefix='network-verify-', dir='/opt') as folder:
            execute(Path(folder))


if __name__ == '__main__':
    main()
