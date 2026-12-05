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


@pytest.mark.parametrize('mode', ['worker', 'app'])
def test_optional_sender_mode(tmp_path, mode):
    path, config = local_config(tmp_path)
    config['mode'] = mode
    path.write_text(json.dumps(config))
    assert sender.load_config(path)['mode'] == mode


def test_unknown_sender_mode_refused(tmp_path):
    path, config = local_config(tmp_path)
    config['mode'] = 'all'
    path.write_text(json.dumps(config))
    with pytest.raises(sender.ReleaseError):
        sender.load_config(path)


@pytest.mark.parametrize('path', [
    'backend/app/main.py', 'frontend/src/app.tsx', 'Dockerfile', 'infra/deploy.sh',
    'infra/build-worker.sh', 'worker/bin/drive-worker', 'backend/uv.lock',
])
def test_app_changes_are_eligible(path):
    assert sender.check_compare(comparison([{'filename': path}]), BASELINE, REVISION, 'app')


@pytest.mark.parametrize('path', [
    'docs/deployment.md', 'backend/tests/test_app.py', 'frontend/src/app.test.tsx',
    'frontend/e2e/login.ts', 'infra/test-release.sh',
    'ROADMAP.md', 'SPEC.md',
])
def test_app_docs_and_tests_do_not_deploy(path):
    assert not sender.check_compare(comparison([{'filename': path}]), BASELINE, REVISION, 'app')


@pytest.mark.parametrize('path', [
    '.github/workflows/ci.yml', '.github/workflows/other.yml', 'infra/../secrets',
    'Schedule_Codex_SPEC_v1.1.md', 'private-input/synthetic.pdf',
])
def test_app_workflows_and_traversal_require_review(path):
    with pytest.raises(sender.ReleaseError):
        sender.check_compare(comparison([{'filename': path}]), BASELINE, REVISION, 'app')


def make_full(directory, revision=REVISION, fault=None):
    directory.mkdir(exist_ok=True)
    release = directory / 'release.tar'
    with tarfile.open(release, 'w') as archive:
        for name, payload in [
            ('./REVISION', (revision + '\n').encode()),
            ('./image.tar', b'container image fixture'),
            ('./infra/activate-app.sh', b'never execute or copy this artifact script'),
        ]:
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            if fault == 'link' and name == './image.tar':
                info.type, info.linkname, info.size = tarfile.SYMTYPE, 'elsewhere', 0
            archive.addfile(info, io.BytesIO(payload))
            if fault == 'duplicate' and name == './image.tar':
                archive.addfile(info, io.BytesIO(payload))
    digest = hashlib.sha256(release.read_bytes()).hexdigest()
    (directory / 'release.sha256').write_text(f'{digest}  release.tar\n')
    if fault == 'checksum':
        with release.open('ab') as stream:
            stream.write(b'changed')


def test_full_release_image_verified_without_extraction(tmp_path):
    make_full(tmp_path)
    image, digest = sender.verify_image(tmp_path, REVISION)
    assert b''.join(sender.file_chunks(*image)) == b'container image fixture'
    assert digest == hashlib.sha256(b'container image fixture').hexdigest()
    assert {path.name for path in tmp_path.iterdir()} == {'release.tar', 'release.sha256'}


@pytest.mark.parametrize('fault', ['revision', 'link', 'duplicate', 'checksum', 'size'])
def test_invalid_full_release_refused(tmp_path, monkeypatch, fault):
    make_full(tmp_path, BASELINE if fault == 'revision' else REVISION, fault)
    if fault == 'size':
        monkeypatch.setattr(sender, 'MAX_IMAGE', 1)
    with pytest.raises(sender.ReleaseError):
        sender.verify_image(tmp_path, REVISION)


@pytest.mark.parametrize('fault', ['attempt', 'run', 'size'])
def test_full_artifact_requires_same_attempt_and_bound(fault):
    github = FakeGitHub()
    artifact = artifact_metadata()
    artifact['name'] = f'schedule-release-{REVISION}-42-2'
    if fault == 'attempt':
        artifact['name'] = f'schedule-release-{REVISION}-42-1'
    elif fault == 'run':
        artifact['workflow_run']['id'] = 43
    else:
        artifact['size_in_bytes'] = sender.MAX_FULL + 1024 * 1024 + 1
    github.artifacts.append(artifact)
    with pytest.raises(sender.ReleaseError):
        sender.select_artifact(github, github.run, REVISION, NOW, 'release')


@pytest.mark.parametrize('stale', [False, True])
def test_app_promotes_only_signed_image_and_worker(tmp_path, monkeypatch, stale):
    github = FakeGitHub()
    created = dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    github.run.update(created_at=created, updated_at=created)
    github.artifacts[0].update(
        created_at=created,
        expires_at=(dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)).strftime('%Y-%m-%dT%H:%M:%SZ'),
    )
    artifact = copy.deepcopy(github.artifacts[0])
    artifact['name'] = f'schedule-release-{REVISION}-42-2'
    github.artifacts.append(artifact)
    downloads, uploaded = [], []

    def download(*args):
        name, directory = args[-3], Path(args[-1])
        downloads.append(name)
        if name.startswith('schedule-release-'):
            make_full(directory)
            if stale:
                github.run = {**github.run, 'run_attempt': 3}
        else:
            make_worker(directory)

    def command(argv, **kwargs):
        if argv[0] == 'ssh-keygen':
            assert argv[4] == sender.NAMESPACE
            Path(argv[-1] + '.sig').write_bytes(b'signature fixture')
        else:
            payload = kwargs['stdin'].read()
            assert argv[-1] == f'upload {REVISION} {hashlib.sha256(payload).hexdigest()}'
            with tarfile.open(fileobj=io.BytesIO(payload)) as archive:
                assert archive.getnames() == ['manifest.json', 'manifest.json.sig', 'worker.tar.gz', 'image.tar']
                manifest = json.load(archive.extractfile('manifest.json'))
                assert manifest == {
                    'kind': 'schedule-app-v1', 'repo': sender.REPO, 'revision': REVISION,
                    'run': 42, 'attempt': 2, 'created_at': created,
                    'sha256': hashlib.sha256(archive.extractfile('worker.tar.gz').read()).hexdigest(),
                    'image_sha256': hashlib.sha256(archive.extractfile('image.tar').read()).hexdigest(),
                }
                assert archive.extractfile('image.tar').read() == b'container image fixture'
            uploaded.append(payload)
        return types.SimpleNamespace(
            returncode=0, stderr=b'',
            stdout=b'Release uploaded and checksum verified; operator activation required',
        )

    monkeypatch.setattr(github, 'command', download)
    monkeypatch.setattr(sender, 'GitHub', lambda _: github)
    monkeypatch.setattr(sender.subprocess, 'run', command)
    config = {'mode': 'app', 'state_dir': str(tmp_path), 'baseline': BASELINE,
              'signing_key': '/not-used/key', 'upload_argv': ['/usr/bin/ssh', 'schedule-upload@host']}
    if stale:
        with pytest.raises(sender.ReleaseError):
            sender.promote(config)
    else:
        assert sender.promote(config) == 'accepted'
    assert len(downloads) == 2
    assert bool(uploaded) is not stale
    assert (tmp_path / 'receipt.json').exists() is not stale


def test_reviewed_app_rebaseline_supersedes_older_receipt(tmp_path, monkeypatch):
    github = FakeGitHub()
    reviewed = 'c' * 40
    sender.save_receipt(tmp_path, {'revision': BASELINE})
    endpoints = []

    def api(endpoint):
        endpoints.append(endpoint)
        if endpoint.endswith(f'{BASELINE}...{reviewed}'):
            return {'status': 'ahead', 'merge_base_commit': {'sha': BASELINE}}
        if endpoint.endswith(f'{reviewed}...{REVISION}'):
            result = comparison([{'filename': 'docs/operations/worker.txt'}])
            result.update(base_commit={'sha': reviewed}, merge_base_commit={'sha': reviewed})
            return result
        raise AssertionError(endpoint)

    monkeypatch.setattr(github, 'api', api)
    monkeypatch.setattr(sender, 'GitHub', lambda _: github)
    assert sender.promote({'mode': 'app', 'baseline': reviewed, 'state_dir': str(tmp_path)}) == \
        'unchanged: no app code changes'
    assert endpoints[-1].endswith(f'{reviewed}...{REVISION}')


def test_app_receipt_does_not_block_normal_future_commits(tmp_path, monkeypatch):
    github = FakeGitHub()
    submitted = 'c' * 40
    sender.save_receipt(tmp_path, {'revision': submitted})

    def api(endpoint):
        if endpoint.endswith(f'{submitted}...{BASELINE}'):
            return {'status': 'behind', 'merge_base_commit': {'sha': BASELINE}}
        if endpoint.endswith(f'{submitted}...{REVISION}'):
            result = comparison([{'filename': 'frontend/src/app.test.tsx'}])
            result.update(base_commit={'sha': submitted}, merge_base_commit={'sha': submitted})
            return result
        raise AssertionError(endpoint)

    monkeypatch.setattr(github, 'api', api)
    monkeypatch.setattr(sender, 'GitHub', lambda _: github)
    assert sender.promote({'mode': 'app', 'baseline': BASELINE, 'state_dir': str(tmp_path)}) == \
        'unchanged: no app code changes'


def test_app_without_disk_room_never_downloads(tmp_path, monkeypatch):
    github = FakeGitHub()
    monkeypatch.setattr(sender, 'GitHub', lambda _: github)
    monkeypatch.setattr(sender, 'select_run', lambda *_: github.run)
    monkeypatch.setattr(sender, 'select_artifact', lambda *args: 'selected-artifact')
    monkeypatch.setattr(sender.shutil, 'disk_usage', lambda _: types.SimpleNamespace(free=1))
    monkeypatch.setattr(github, 'command', lambda *_: pytest.fail('must refuse before download'))
    with pytest.raises(sender.ReleaseError, match='temporary disk space'):
        sender.promote({'mode': 'app', 'baseline': BASELINE, 'state_dir': str(tmp_path)})
    assert not (tmp_path / 'receipt.json').exists()
