"""Deterministic release eligibility and submission receipt boundary tests."""
import copy
import datetime as dt
import hashlib
import importlib.util
import io
import json
import tarfile
import types
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / 'infra' / 'send-worker-release.py'
SPEC = importlib.util.spec_from_file_location('send_worker_release', SCRIPT)
sender = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sender)
REVISION = 'a' * 40
BASELINE = 'b' * 40
NOW = dt.datetime(2026, 12, 4, 12, tzinfo=dt.timezone.utc)
CREATED = '2026-12-04T10:00:00Z'


def run_metadata():
    return {
        'id': 42, 'run_attempt': 2, 'workflow_id': 9, 'status': 'completed',
        'conclusion': 'success', 'event': 'push', 'head_sha': REVISION,
        'head_branch': 'main', 'head_repository': {'full_name': sender.REPO},
        'repository': {'full_name': sender.REPO}, 'pull_requests': [],
        'created_at': CREATED, 'updated_at': '2026-12-04T11:00:00Z',
    }


def comparison(files=None):
    return {
        'status': 'ahead', 'base_commit': {'sha': BASELINE},
        'merge_base_commit': {'sha': BASELINE}, 'commits': [{'sha': REVISION}],
        'files': files if files is not None else [{'filename': 'backend/app/planner_core.py'}],
    }


@pytest.mark.parametrize('path', [
    'backend/app/drive_sync.py', 'backend/app/planner_core.py',
    'backend/tests/test_drive_sync.py', 'docs/operations/worker.txt',
    *sorted(sender.AUTOMATION),
])
def test_allowed_changes(path):
    sender.check_compare(comparison([{'filename': path}]), BASELINE, REVISION)


@pytest.mark.parametrize('path', [
    'backend/app/main.py', 'backend/app/planner/core.py', 'backend/app/planner.py',
    'backend/app/planner_x/secret.py', '.github/workflows/ci.yml', 'infra/deploy.sh',
    'infra/compose.yaml', 'docs/../infra/deploy.sh', 'docs//file', '/docs/file',
    'backend/pyproject.toml', 'frontend/app.ts', 'infra/schedule-drive.service.in',
])
def test_nonworker_changes_refused(path):
    with pytest.raises(sender.ReleaseError):
        sender.check_compare(comparison([{'filename': path}]), BASELINE, REVISION)


def test_rename_cannot_hide_unsafe_original():
    with pytest.raises(sender.ReleaseError):
        sender.check_compare(comparison([{
            'filename': 'docs/old-deploy.sh', 'previous_filename': 'infra/deploy.sh',
        }]), BASELINE, REVISION)


@pytest.mark.parametrize('change', [
    {'status': 'diverged'}, {'status': 'behind'}, {'status': 'identical'},
    {'base_commit': {'sha': 'c' * 40}}, {'merge_base_commit': {'sha': 'c' * 40}},
    {'files': []}, {'files': None},
    {'files': [{'filename': 'docs/a'}] * 300},
])
def test_comparison_fails_closed(change):
    data = comparison()
    data.update(change)
    with pytest.raises(sender.ReleaseError):
        sender.check_compare(data, BASELINE, REVISION)


@pytest.mark.parametrize('change', [
    {'status': 'in_progress'}, {'conclusion': 'failure'}, {'conclusion': 'cancelled'},
    {'event': 'pull_request'}, {'event': 'workflow_dispatch'}, {'head_branch': 'feature'},
    {'head_repository': {'full_name': 'fork/portfolio'}},
    {'repository': {'full_name': 'fork/portfolio'}}, {'head_sha': BASELINE},
    {'workflow_id': 10}, {'run_attempt': True}, {'run_attempt': 0}, {'id': '42'},
    {'pull_requests': [{'number': 1}]}, {'created_at': '2026-11-26T10:00:00Z'},
    {'updated_at': '2026-12-05T10:00:00Z'}, {'created_at': '2026-12-04T10:00:00+00:00'},
])
def test_unsafe_ci_run_refused(change):
    data = run_metadata()
    data.update(change)
    with pytest.raises(sender.ReleaseError):
        sender.validate_run(data, 9, REVISION, NOW)


def test_successful_exact_ci_run_eligible():
    sender.validate_run(run_metadata(), 9, REVISION, NOW)


def artifact_metadata():
    return {
        'id': 81, 'name': f'schedule-worker-{REVISION}-42-2', 'expired': False,
        'size_in_bytes': 1024,
        'created_at': '2026-12-04T10:30:00Z', 'expires_at': '2026-12-11T10:30:00Z',
        'workflow_run': {'id': 42, 'head_sha': REVISION, 'head_branch': 'main'},
    }


class FakeGitHub:
    def __init__(self):
        self.run = run_metadata()
        self.artifacts = [artifact_metadata()]
        self.runs = [self.run]
        self.workflow = {'id': 9, 'path': '.github/workflows/ci.yml', 'state': 'active'}

    def api(self, endpoint):
        if endpoint.endswith('/actions/workflows/ci.yml'):
            return self.workflow
        if endpoint.endswith('/actions/runs/42'):
            return self.run
        if '/compare/' in endpoint:
            return comparison()
        raise AssertionError(endpoint)

    def pages(self, endpoint, field):
        assert 'per_page=100' in endpoint
        return self.artifacts if field == 'artifacts' else self.runs

    def head(self):
        return REVISION

    def command(self, *args):
        assert args == ('run', 'download', '42', '--repo', sender.REPO,
                        '--name', f'schedule-worker-{REVISION}-42-2', '--dir', args[-1])
        make_worker(Path(args[-1]))


def test_documentation_only_has_no_release_to_deploy():
    assert not sender.check_compare(comparison([{'filename': 'docs/operations/worker.txt'}]), BASELINE, REVISION)


def test_multiple_ci_runs_are_ambiguous():
    github = FakeGitHub()
    github.runs.append(copy.deepcopy(github.run))
    with pytest.raises(sender.ReleaseError):
        sender.select_run(github, REVISION, NOW)


@pytest.mark.parametrize('change', [
    {'expired': True}, {'expires_at': '2026-12-04T11:00:00Z'}, {'id': '81'},
    {'workflow_run': {'id': 43, 'head_sha': REVISION, 'head_branch': 'main'}},
    {'name': f'schedule-worker-{REVISION}-42-1'},
])
def test_wrong_or_expired_artifact_refused(change):
    github = FakeGitHub()
    github.artifacts[0].update(change)
    with pytest.raises(sender.ReleaseError):
        sender.select_artifact(github, github.run, REVISION, NOW)


def test_duplicate_artifacts_refused():
    github = FakeGitHub()
    github.artifacts *= 2
    with pytest.raises(sender.ReleaseError):
        sender.select_artifact(github, github.run, REVISION, NOW)


def make_worker(directory, revision=REVISION, duplicate=False, unsafe=None):
    path = directory / 'worker.tar.gz'
    with tarfile.open(path, 'w:gz') as archive:
        for _ in range(2 if duplicate else 1):
            info = tarfile.TarInfo('REVISION')
            payload = (revision + '\n').encode()
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))
        info = tarfile.TarInfo('backend/app/drive_sync.py')
        info.size = 3
        archive.addfile(info, io.BytesIO(b'x=1'))
        info = tarfile.TarInfo('worker/bin/drive-worker')
        archive.addfile(info)
        if unsafe == 'traversal':
            archive.addfile(tarfile.TarInfo('backend/../outside'))
        if unsafe == 'link':
            info = tarfile.TarInfo('worker/bin/escape')
            info.type, info.linkname = tarfile.SYMTYPE, '../../outside'
            archive.addfile(info)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    (directory / 'worker.sha256').write_text(f'{digest}  worker.tar.gz\n')
    return digest


def test_exact_worker_checksum_and_revision(tmp_path):
    digest = make_worker(tmp_path)
    assert sender.verify_worker(tmp_path, REVISION) == digest


@pytest.mark.parametrize('fault', ['revision', 'duplicate', 'checksum', 'extra', 'checksum-path', 'traversal', 'link'])
def test_unsafe_worker_contents_refused(tmp_path, fault):
    make_worker(tmp_path, BASELINE if fault == 'revision' else REVISION, fault == 'duplicate', unsafe=fault)
    if fault == 'checksum':
        with (tmp_path / 'worker.tar.gz').open('ab') as stream:
            stream.write(b'changed')
    if fault == 'extra':
        (tmp_path / 'release.tar').write_bytes(b'wrong artifact')
    if fault == 'checksum-path':
        text = (tmp_path / 'worker.sha256').read_text().replace('worker.tar.gz', '../worker.tar.gz')
        (tmp_path / 'worker.sha256').write_text(text)
    with pytest.raises(sender.ReleaseError):
        sender.verify_worker(tmp_path, REVISION)


@pytest.mark.parametrize('outcome', ['accepted', 'occupied', 'failed', 'unacknowledged', 'stale'])
def test_submission_receipt_only_after_acceptance(tmp_path, monkeypatch, outcome):
    github = FakeGitHub()
    github.run['created_at'] = dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    github.run['updated_at'] = github.run['created_at']
    github.artifacts[0]['created_at'] = github.run['created_at']
    github.artifacts[0]['expires_at'] = (
        dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)
    ).strftime('%Y-%m-%dT%H:%M:%SZ')
    monkeypatch.setattr(sender, 'GitHub', lambda _: github)
    config = {'state_dir': str(tmp_path), 'baseline': BASELINE,
              'signing_key': '/not-used/key', 'upload_argv': ['/usr/bin/ssh', 'schedule-upload@host']}
    uploads = []

    def command(argv, **kwargs):
        if argv[0] == 'ssh-keygen':
            Path(argv[-1] + '.sig').write_bytes(b'detached signature fixture')
            return types.SimpleNamespace(returncode=0)
        uploads.append(argv)
        with tarfile.open(fileobj=kwargs['stdin'], mode='r:') as archive:
            assert archive.getnames() == ['manifest.json', 'manifest.json.sig', 'worker.tar.gz']
            manifest = json.load(archive.extractfile('manifest.json'))
            assert manifest == {
                'kind': 'schedule-worker-v1', 'repo': sender.REPO, 'revision': REVISION,
                'run': 42, 'attempt': 2, 'created_at': github.run['created_at'],
                'sha256': manifest['sha256'],
            }
            assert manifest['sha256'] == hashlib.sha256(archive.extractfile('worker.tar.gz').read()).hexdigest()
        return types.SimpleNamespace(
            returncode=1 if outcome in ('occupied', 'failed') else 0,
            stdout=(b'not accepted' if outcome == 'unacknowledged' else
                    b'Release uploaded and checksum verified; operator activation required\n'),
            stderr=(b'Upload slot occupied; operator review required\n' if outcome == 'occupied' else b''),
        )

    monkeypatch.setattr(sender.subprocess, 'run', command)
    if outcome == 'stale':
        heads = iter([REVISION, BASELINE])
        monkeypatch.setattr(github, 'head', lambda: next(heads))
    if outcome in ('failed', 'unacknowledged', 'stale'):
        with pytest.raises(sender.ReleaseError):
            sender.promote(config)
    else:
        assert sender.promote(config) == ('accepted' if outcome == 'accepted' else 'pending: upload slot occupied')
    receipt = tmp_path / 'receipt.json'
    assert receipt.exists() == (outcome == 'accepted')
    assert bool(uploads) == (outcome != 'stale')
    if receipt.exists():
        assert json.loads(receipt.read_text())['revision'] == REVISION
        assert receipt.stat().st_mode & 0o077 == 0
        assert sender.promote(config) == 'unchanged'
        assert len(uploads) == 1


def test_unsafe_branch_metadata_refused():
    github = sender.GitHub({'gh': '/usr/bin/gh', 'gh_config_dir': '/private/gh'})
    github.api = lambda _: {'name': 'feature', 'commit': {'sha': REVISION}}
    with pytest.raises(sender.ReleaseError):
        github.head()


def test_paginated_github_cli_without_slurp():
    github = sender.GitHub({'gh': '/usr/bin/gh', 'gh_config_dir': '/private/gh'})
    github.command = lambda *_: b'{"artifacts":[{"id":1}]}\n{"artifacts":[{"id":2}]}\n'
    assert github.pages('/example', 'artifacts') == [{'id': 1}, {'id': 2}]


def test_gh_uses_dedicated_authentication(monkeypatch):
    monkeypatch.setenv('GH_TOKEN', 'must-not-use')
    monkeypatch.setenv('GITHUB_TOKEN', 'must-not-use')
    github = sender.GitHub({'gh': '/usr/bin/gh', 'gh_config_dir': '/private/gh'})
    assert 'GH_TOKEN' not in github.environment
    assert 'GITHUB_TOKEN' not in github.environment
    assert github.environment['GH_CONFIG_DIR'] == '/private/gh'
    assert github.environment['GH_HOST'] == 'github.com'


def local_config(tmp_path):
    gh_dir = tmp_path / 'gh'
    gh_dir.mkdir(mode=0o700)
    key = tmp_path / 'signing-key'
    key.write_text('fixture only')
    key.chmod(0o600)
    config = {
        'repo': sender.REPO, 'gh': '/usr/bin/gh', 'gh_config_dir': str(gh_dir),
        'state_dir': str(tmp_path / 'state'), 'signing_key': str(key), 'baseline': BASELINE,
        'upload_argv': [
            '/usr/bin/ssh', '-F', '/dev/null', '-i', str(tmp_path / 'upload-key'),
            '-o', 'BatchMode=yes', '-o', 'IdentitiesOnly=yes',
            '-o', 'StrictHostKeyChecking=yes', '-o', 'GlobalKnownHostsFile=/dev/null',
            '-o', 'VerifyHostKeyDNS=no', '-o', 'UpdateHostKeys=no',
            '-o', f'UserKnownHostsFile={tmp_path / "known_hosts"}',
            '--', 'schedule-upload@worker.example',
        ],
    }
    path = tmp_path / 'sender.json'
    path.write_text(json.dumps(config))
    path.chmod(0o600)
    return path, config


def test_protected_standard_config(tmp_path):
    path, config = local_config(tmp_path)
    assert sender.load_config(path) == config
    assert (tmp_path / 'state').stat().st_mode & 0o077 == 0


@pytest.mark.parametrize('fault', ['permissions', 'symlink', 'root', 'unpinned', 'relative-gh', 'repo'])
def test_unsafe_local_configuration_refused(tmp_path, fault):
    path, config = local_config(tmp_path)
    if fault == 'root':
        config['upload_argv'][-1] = 'root@worker.example'
    elif fault == 'unpinned':
        index = config['upload_argv'].index('StrictHostKeyChecking=yes')
        config['upload_argv'][index] = 'StrictHostKeyChecking=no'
    elif fault == 'relative-gh':
        config['gh'] = 'gh'
    elif fault == 'repo':
        config['repo'] = 'fork/portfolio'
    path.write_text(json.dumps(config))
    if fault == 'permissions':
        path.chmod(0o644)
    elif fault == 'symlink':
        linked = tmp_path / 'linked.json'
        linked.symlink_to(path)
        path = linked
    with pytest.raises(sender.ReleaseError):
        sender.load_config(path)
