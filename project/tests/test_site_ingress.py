"""Offline ingress validation and renewal-failure recovery; never contact SSH/DNS."""
import importlib.util
import io
import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def certificate():
    return load_module('site_certificate_review', ROOT / 'deployment/ingress/deploy_certificate.py')


@pytest.fixture
def provision():
    return load_module('site_ingress_review', ROOT / 'scripts/provision-site-ingress-host.py')


def pair(directory, prefix, suffix=''):
    directory.mkdir(parents=True, exist_ok=True)
    for name in ('fullchain.pem', 'privkey.pem'):
        (directory / (name + suffix)).write_text(prefix + name)


def assert_pair(directory, prefix):
    for name in ('fullchain.pem', 'privkey.pem'):
        assert (directory / name).read_text() == prefix + name


def local_setup(tmp_path, monkeypatch, certificate):
    lineage, local = tmp_path / 'lineage', tmp_path / 'local/tls'
    pair(lineage, 'new-')
    pair(local, 'old-')
    configuration = tmp_path / 'ingress.json'
    configuration.write_text(json.dumps({'sshKey': '/private/identity', 'sshPort': 33251, 'upstream': '192.0.2.1'}))
    monkeypatch.setattr(certificate, 'CONFIG', configuration)
    monkeypatch.setattr(certificate, 'LINEAGE', lineage)
    monkeypatch.setattr(certificate, 'LOCAL_TLS', local)
    monkeypatch.setattr(certificate.os, 'geteuid', lambda: 0)
    monkeypatch.delenv('RENEWED_LINEAGE', raising=False)
    monkeypatch.setattr(certificate, 'validate_certificate', lambda _: None)
    monkeypatch.setattr(certificate.subprocess, 'run', lambda *a, **k: SimpleNamespace(returncode=0))
    return lineage, local


def test_unrelated_lineage_does_not_read_configuration(certificate, monkeypatch, tmp_path):
    monkeypatch.setattr(certificate.os, 'geteuid', lambda: 0)
    monkeypatch.setenv('RENEWED_LINEAGE', '/etc/letsencrypt/live/another-business')
    monkeypatch.setattr(certificate, 'CONFIG', tmp_path / 'must-not-be-read')
    certificate.main()
    assert not (tmp_path / 'must-not-be-read').exists()


def test_local_pair_rolls_back_after_upload_failure(certificate, monkeypatch, tmp_path):
    _, local = local_setup(tmp_path, monkeypatch, certificate)
    loaded = []

    def fake_run(arguments, **kwargs):
        if arguments[0] == '/usr/sbin/nginx':
            loaded.append((local / 'fullchain.pem').read_text())
        if arguments[0] == 'scp':
            raise subprocess.CalledProcessError(1, ['scp'])
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(certificate, 'run', fake_run)
    with pytest.raises(subprocess.CalledProcessError):
        certificate.main()
    assert_pair(local, 'old-')
    assert loaded == ['new-fullchain.pem', 'old-fullchain.pem']
    assert (local.parent / 'certificate-deploy-pending').exists()


def test_local_validation_failure_never_reaches_upstream(certificate, monkeypatch, tmp_path):
    _, local = local_setup(tmp_path, monkeypatch, certificate)
    calls = []

    def fake_run(arguments, **kwargs):
        calls.append(arguments)
        if len(calls) == 1:
            raise subprocess.CalledProcessError(1, ['nginx'])
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(certificate, 'run', fake_run)
    with pytest.raises(subprocess.CalledProcessError):
        certificate.main()
    assert_pair(local, 'old-')
    assert not any(args[0] in ('ssh', 'scp') for args in calls)
    assert (local.parent / 'certificate-deploy-pending').exists()


def test_success_clears_retry_marker_and_keeps_secret_permissions(certificate, monkeypatch, tmp_path):
    _, local = local_setup(tmp_path, monkeypatch, certificate)
    uploaded_program = []

    def fake_run(arguments, **kwargs):
        if arguments[0] == 'ssh' and arguments[-1] == 'python3 - --remote':
            uploaded_program.append(kwargs['input'])
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(certificate, 'run', fake_run)
    certificate.main()
    assert_pair(local, 'new-')
    assert not (local.parent / 'certificate-deploy-pending').exists()
    assert (local / 'privkey.pem').stat().st_mode & 0o777 == 0o600
    assert local.stat().st_mode & 0o777 == 0o700
    assert b'def remote_deploy():' in uploaded_program[0]
    assert b'new-privkey.pem' not in uploaded_program[0]


def test_initial_deployment_failure_removes_partial_lineage(certificate, monkeypatch, tmp_path):
    _, local = local_setup(tmp_path, monkeypatch, certificate)
    for name in certificate.CERT_FILES:
        (local / name).unlink()
    monkeypatch.setattr(certificate.subprocess, 'run', lambda *a, **k: SimpleNamespace(returncode=3))
    monkeypatch.setattr(certificate, 'run', lambda *a, **k: (_ for _ in ()).throw(subprocess.CalledProcessError(1, ['ssh'])))
    with pytest.raises(subprocess.CalledProcessError):
        certificate.main()
    assert not any((local / name).exists() for name in certificate.CERT_FILES)
    assert (local.parent / 'certificate-deploy-pending').exists()


@pytest.mark.parametrize('unreachable', [None, '192.0.2.1', '192.0.2.2'])
def test_multi_ingress_renewal_attempts_every_node_and_retains_retry_on_failure(
    certificate, monkeypatch, tmp_path, unreachable,
):
    _, local = local_setup(tmp_path, monkeypatch, certificate)
    targets = [dict(sshKey='/private/identity', sshPort=33251, upstream=address)
               for address in ('192.0.2.1', '192.0.2.2')]
    certificate.CONFIG.write_text(json.dumps({'upstreams': targets}))
    visited = []

    def deploy(target):
        visited.append(target['upstream'])
        if target['upstream'] == unreachable:
            raise ConnectionError('ingress unavailable')

    monkeypatch.setattr(certificate, 'deploy_upstream', deploy)
    monkeypatch.setattr(certificate, 'run', lambda *a, **k: SimpleNamespace(returncode=0))
    if unreachable:
        with pytest.raises(ConnectionError, match='ingress unavailable'):
            certificate.main()
        assert_pair(local, 'old-')
    else:
        certificate.main()
        assert_pair(local, 'new-')
    assert visited == ['192.0.2.1', '192.0.2.2']
    assert (local.parent / 'certificate-deploy-pending').exists() == bool(unreachable)


def test_remote_reload_failure_restores_previous_pair(certificate, monkeypatch, tmp_path):
    remote = tmp_path / 'remote'
    pair(remote, 'old-')
    pair(remote, 'new-', '.new')
    monkeypatch.setattr(certificate, 'REMOTE_TLS', remote)
    monkeypatch.setattr(certificate, 'validate_certificate', lambda _: None)
    reloaded = []

    def fake_run(arguments, **kwargs):
        if arguments[:2] == ['systemctl', 'reload']:
            reloaded.append((remote / 'fullchain.pem').read_text())
            if len(reloaded) == 1:
                raise subprocess.CalledProcessError(1, ['systemctl'])
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(certificate, 'run', fake_run)
    with pytest.raises(subprocess.CalledProcessError):
        certificate.remote_deploy()
    assert_pair(remote, 'old-')
    assert reloaded == ['new-fullchain.pem', 'old-fullchain.pem']
    assert not list(remote.glob('*.new'))


def test_remote_bad_candidate_does_not_touch_existing_pair(certificate, monkeypatch, tmp_path):
    remote = tmp_path / 'remote'
    pair(remote, 'old-')
    pair(remote, 'new-', '.new')
    monkeypatch.setattr(certificate, 'REMOTE_TLS', remote)
    monkeypatch.setattr(certificate, 'validate_certificate', lambda _: (_ for _ in ()).throw(ValueError('invalid candidate')))
    monkeypatch.setattr(certificate, 'run', lambda *a, **k: pytest.fail('must not reload existing business'))
    with pytest.raises(ValueError):
        certificate.remote_deploy()
    assert_pair(remote, 'old-')
    assert not list(remote.glob('*.new'))


@pytest.mark.parametrize('failure', ['syntax', 'reload'])
def test_upstream_configuration_failure_restores_only_own_file(provision, monkeypatch, tmp_path, failure):
    target = tmp_path / 'happynewmah.conf'
    target.write_bytes(b'previous-happynewmah')
    unrelated = tmp_path / 'existing-business.conf'
    unrelated.write_bytes(b'existing-business-configuration')
    program = provision.UPSTREAM_APPLY_PROGRAM.replace(
        "pathlib.Path('/etc/nginx/conf.d/happynewmah.conf')", 'pathlib.Path(' + repr(str(target)) + ')')
    reloaded, checked = [], []

    def fake_run(arguments, **kwargs):
        if arguments[:2] == ['nginx', '-t']:
            checked.append(target.read_bytes())
            if failure == 'syntax' and len(checked) == 1:
                raise subprocess.CalledProcessError(1, ['nginx'])
        if arguments[:2] == ['systemctl', 'reload']:
            reloaded.append(target.read_bytes())
            if failure == 'reload' and len(reloaded) == 1:
                raise subprocess.CalledProcessError(1, ['systemctl'])
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, 'run', fake_run)
    monkeypatch.setattr('sys.stdin', SimpleNamespace(buffer=io.BytesIO(b'candidate-happynewmah')))
    with pytest.raises(SystemExit, match='previous configuration restored and reloaded'):
        exec(compile(program, '<isolated-upstream-apply>', 'exec'), {})
    assert target.read_bytes() == b'previous-happynewmah'
    assert unrelated.read_bytes() == b'existing-business-configuration'
    assert reloaded == ([b'candidate-happynewmah', b'previous-happynewmah'] if failure == 'reload' else [b'previous-happynewmah'])
    assert not target.with_suffix('.candidate').exists()


@pytest.fixture
def signed_pair(tmp_path):
    if not shutil.which('openssl'):
        pytest.skip('OpenSSL is not installed')
    directory = tmp_path / 'certificate'
    directory.mkdir()
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
        '-keyout', str(directory / 'privkey.pem'), '-out', str(directory / 'fullchain.pem'),
        '-days', '2', '-subj', '/CN=hnm.151051.xyz',
        '-addext', 'subjectAltName=DNS:hnm.151051.xyz,DNS:*.site.hnm.151051.xyz'],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return directory


def test_real_nginx_accepts_quoted_domain_regex(provision, signed_pair, tmp_path):
    nginx = shutil.which('nginx')
    if not nginx:
        pytest.skip('Nginx is not installed')
    (tmp_path / 'logs').mkdir()
    virtual_host = provision.upstream_configuration().replace('/etc/nginx/happynewmah/tls', str(signed_pair))
    virtual_host = virtual_host.replace('/var/log/nginx/happynewmah-error.log', 'stderr')
    configuration = tmp_path / 'nginx.conf'
    configuration.write_text('error_log stderr;\npid ' + str(tmp_path / 'nginx.pid') + ';\nevents {}\nhttp {\n' + virtual_host + '\n}\n')
    result = subprocess.run([nginx, '-t', '-c', str(configuration), '-p', str(tmp_path)], capture_output=True)
    assert result.returncode == 0, result.stderr.decode()


def test_japan_stream_route_preserves_existing_routes_and_real_nginx_accepts_it(signed_pair, tmp_path):
    japan = load_module('japan_ingress_review', ROOT / 'scripts/provision-japan-ingress-host.py')
    original = '''stream {
    map $ssl_preread_server_name $tls_upstream {
        jp.391970.xyz 127.0.0.1:9443;
        api.151051.xyz 127.0.0.1:9444;
        default vless_reality;
    }
    upstream vless_reality { server 127.0.0.1:8443; }
    server { listen 127.0.0.1:14443; ssl_preread on; proxy_pass $tls_upstream; }
}
'''
    candidate = japan.stream_configuration(original)
    assert candidate.replace(candidate.split('    map $ssl_preread_server_name $tls_upstream {\n')[1].split('        jp.391970.xyz')[0], '', 1) == original
    with pytest.raises(RuntimeError, match='Unexpected SNI map'):
        japan.stream_configuration(candidate)
    nginx = shutil.which('nginx')
    module = Path('/usr/lib/nginx/modules/ngx_stream_module.so')
    if not nginx or not module.exists():
        pytest.skip('Nginx stream module is not installed')
    (tmp_path / 'logs').mkdir()
    http = japan.http_configuration().replace('/etc/nginx/happynewmah/tls', str(signed_pair))
    http = http.replace('/var/log/nginx/happynewmah-error.log', 'stderr')
    config = tmp_path / 'nginx.conf'
    config.write_text('load_module ' + str(module) + ';\nerror_log stderr;\npid ' + str(tmp_path/'nginx.pid')
                      + ';\nevents {}\nhttp {\n' + http + '\n}\n' + candidate)
    result = subprocess.run([nginx, '-t', '-c', str(config), '-p', str(tmp_path)], capture_output=True)
    assert result.returncode == 0, result.stderr.decode()


def test_real_certificate_checks_domain_chain_and_key_pair(certificate, monkeypatch, signed_pair, tmp_path):
    def trusted_test_run(arguments, **kwargs):
        arguments = list(arguments)
        if arguments[:2] == ['openssl', 'verify']:
            arguments[arguments.index('-CAfile') + 1] = str(signed_pair / 'fullchain.pem')
        return subprocess.run(arguments, check=True, **kwargs)

    monkeypatch.setattr(certificate, 'run', trusted_test_run)
    certificate.validate_certificate(signed_pair)
    # A valid unrelated private key must not be deployed with this certificate.
    wrong_key = tmp_path / 'wrong-key.pem'
    subprocess.run(['openssl', 'genpkey', '-algorithm', 'ED25519', '-out', str(wrong_key)],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    shutil.copyfile(wrong_key, signed_pair / 'privkey.pem')
    with pytest.raises(RuntimeError, match='do not match'):
        certificate.validate_certificate(signed_pair)
    subprocess.run(['openssl', 'req', '-x509', '-key', str(wrong_key),
        '-out', str(signed_pair / 'fullchain.pem'), '-days', '2',
        '-subj', '/CN=unrelated.invalid', '-addext', 'subjectAltName=DNS:unrelated.invalid'],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    with pytest.raises(subprocess.CalledProcessError):
        certificate.validate_certificate(signed_pair)
