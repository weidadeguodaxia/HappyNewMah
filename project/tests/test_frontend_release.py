"""Exercise release file operations and rollback without touching real services."""
import importlib.util
import json
from pathlib import Path
import sys

import pytest


@pytest.fixture
def release(tmp_path, monkeypatch):
    source = Path(__file__).resolve().parents[1] / 'scripts/release-frontend-host.py'
    spec = importlib.util.spec_from_file_location('frontend_release_test', source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    project = tmp_path / 'project'
    project.mkdir()
    mode = tmp_path / 'frontend-mode.json'
    for name, path in [('PROJECT', project), ('LIVE', project / 'frontend/dist'),
                       ('STAGING', project / '.frontend-releases'), ('ARCHIVES', tmp_path / 'archives'),
                       ('MODE', mode), ('CONTAINER_ROOT', project)]:
        monkeypatch.setattr(module, name, path)
    return module


def bundle(path, version):
    (path / 'assets').mkdir(parents=True)
    (path / 'index.html').write_text(f'<script src="/assets/{version}.js"></script>')
    (path / 'assets' / f'{version}.js').write_text(version)


def test_isolated_build_retains_previous_assets_without_changing_live(release, monkeypatch):
    bundle(release.LIVE, 'old')
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        if '--outDir' in args:
            bundle(Path(args[-1]), 'new')

    monkeypatch.setattr(release, 'run', run)
    archive, output, record = release.build()
    assert len(calls) == 2
    assert release.LIVE.joinpath('assets/old.js').is_file()
    assert not release.LIVE.joinpath('assets/new.js').exists()
    assert output.joinpath('assets/new.js').is_file() and output.joinpath('assets/old.js').is_file()
    assert record['status'] == 'prepared'
    assert json.loads((archive / 'release.json').read_text())['digest'] == release.bundle(output)[2]
    assert not release.MODE.exists()


def test_build_failure_never_changes_live_or_mode(release, monkeypatch):
    bundle(release.LIVE, 'old')
    original = release.bundle(release.LIVE)[2]

    def fail(*args, **kwargs):
        raise RuntimeError('build failed')

    monkeypatch.setattr(release, 'run', fail)
    with pytest.raises(RuntimeError, match='build failed'):
        release.build()
    assert release.bundle(release.LIVE)[2] == original and not release.MODE.exists()


def test_atomic_publish_keeps_previous_bundle_and_commits_after_verification(release, tmp_path, monkeypatch):
    bundle(release.LIVE, 'old')
    candidate = tmp_path / 'candidate'
    bundle(candidate, 'new')
    seen = []

    def verify(mode, expected):
        assert release.current_mode() == mode == 'production'
        assert expected == release.LIVE.joinpath('index.html').read_bytes()
        assert candidate.joinpath('assets/old.js').is_file()
        seen.append('verified')

    monkeypatch.setattr(release, 'verify', verify)
    release.transition('production', candidate, lambda: seen.append('committed'))
    assert seen == ['verified', 'committed']
    assert release.LIVE.joinpath('assets/new.js').is_file()


@pytest.mark.parametrize('existing_mode', [None, 'development', 'production'])
def test_failed_activation_restores_bundle_and_exact_mode_file(release, tmp_path, monkeypatch, existing_mode):
    bundle(release.LIVE, 'old')
    candidate = tmp_path / 'candidate'
    bundle(candidate, 'new')
    if existing_mode:
        release.set_mode(existing_mode)
    before = release.MODE.read_bytes() if existing_mode else None
    calls = []

    def verify(mode, expected):
        calls.append(mode)
        if len(calls) == 1:
            raise RuntimeError('Nginx did not apply')
        assert release.LIVE.joinpath('assets/old.js').is_file()

    monkeypatch.setattr(release, 'verify', verify)
    with pytest.raises(RuntimeError, match='previous frontend bundle and mode restored'):
        release.transition('production', candidate)
    assert calls == ['production', existing_mode or 'development']
    assert (release.MODE.read_bytes() if release.MODE.exists() else None) == before
    assert candidate.joinpath('assets/new.js').is_file()


def test_commit_failure_restores_even_after_successful_health_check(release, tmp_path, monkeypatch):
    bundle(release.LIVE, 'old')
    candidate = tmp_path / 'candidate'
    bundle(candidate, 'new')
    monkeypatch.setattr(release, 'verify', lambda *args: None)

    def commit():
        raise OSError('disk full')

    with pytest.raises(RuntimeError, match='previous frontend bundle and mode restored'):
        release.transition('production', candidate, commit)
    assert release.LIVE.joinpath('assets/old.js').is_file() and not release.MODE.exists()


def test_stale_or_unsafe_bundle_is_rejected(release, tmp_path):
    bundle(release.LIVE, 'old')
    release.LIVE.joinpath('assets/old.js').unlink()
    with pytest.raises(RuntimeError, match='Missing or invalid'):
        release.bundle(release.LIVE)
    release.LIVE.joinpath('assets/old.js').symlink_to(tmp_path / 'outside')
    with pytest.raises(RuntimeError, match='symlinks'):
        release.bundle(release.LIVE)


def test_dry_run_does_not_create_release_files(release, monkeypatch, capsys):
    monkeypatch.setattr(sys, 'argv', ['release-frontend-host.py', 'publish', '--dry-run'])
    before = set(release.PROJECT.parent.rglob('*'))
    release.main()
    assert set(release.PROJECT.parent.rglob('*')) == before
    assert 'no changes' in capsys.readouterr().out


def test_verification_rejects_stale_route_and_bad_api_auth(release, monkeypatch):
    monkeypatch.setattr(release, 'fetch', lambda path: (200, b'old index'))
    with pytest.raises(RuntimeError, match='did not become healthy'):
        release.verify('production', b'new index', timeout=0)
    replies = {'/': (200, b'new index'), '/api/health': (200, b'{"ok":true}'), '/api/session': (200, b'{}')}
    monkeypatch.setattr(release, 'fetch', lambda path: replies[path])
    with pytest.raises(RuntimeError, match='unauthenticated session'):
        release.verify('production', b'new index', timeout=0)


def test_explicit_rollback_restores_previous_version_and_rejects_reuse(release, monkeypatch):
    identifier = '20261108T060000Z-abcdef'
    bundle(release.LIVE, 'new')
    previous = release.STAGING / identifier / 'dist'
    bundle(previous, 'old')
    archive = release.ARCHIVES / identifier
    archive.mkdir(parents=True)
    record = {'status': 'published', 'previous_mode': 'development', 'digest': release.bundle(release.LIVE)[2]}
    (archive / 'release.json').write_text(json.dumps(record))
    release.set_mode('production')
    monkeypatch.setattr(release, 'verify', lambda *args: None)
    release.rollback(identifier)
    assert release.current_mode() == 'development'
    assert release.LIVE.joinpath('assets/old.js').is_file()
    assert json.loads((archive / 'release.json').read_text())['status'] == 'rolled_back'
    with pytest.raises(RuntimeError, match='not current'):
        release.rollback(identifier)


def test_rollback_refuses_to_overwrite_a_later_release(release):
    identifier = '20261108T060000Z-abcdef'
    bundle(release.LIVE, 'later')
    archive = release.ARCHIVES / identifier
    archive.mkdir(parents=True)
    (archive / 'release.json').write_text(json.dumps({'status': 'published', 'digest': 'earlier'}))
    before = release.bundle(release.LIVE)[2]
    with pytest.raises(RuntimeError, match='not current'):
        release.rollback(identifier)
    assert release.bundle(release.LIVE)[2] == before and not release.MODE.exists()
