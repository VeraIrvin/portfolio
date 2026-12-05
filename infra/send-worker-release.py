#!/usr/bin/env python3
"""Submit an eligible, authenticated CI worker artifact through restricted SSH."""
import argparse
import datetime as dt
import fcntl
import gzip
import hashlib
import json
import os
import posixpath
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
from pathlib import Path, PurePosixPath

REPO = 'VeraIrvin/portfolio'
NAMESPACE = 'schedule-worker-release-v1'
MAX_WORKER = 256 * 1024 * 1024
MAX_IMAGE = 1200 * 1024 * 1024
MAX_FULL = MAX_IMAGE + MAX_WORKER + 16 * 1024 * 1024
MAX_UPLOAD = 2 * 1024 * 1024 * 1024
MAX_AGE = dt.timedelta(days=7)
SHA = re.compile(r'[0-9a-f]{40}\Z')
DIGEST = re.compile(r'[0-9a-f]{64}\Z')
AUTOMATION = {
    'infra/send-worker-release.py', 'infra/consume-worker-release.py',
    'infra/activate-worker.sh', 'infra/schedule-worker-promote.service',
    'infra/schedule-worker-promote.timer',
}


class ReleaseError(Exception):
    pass


def require(condition, message):
    if not condition:
        raise ReleaseError(message)


def positive(value):
    return type(value) is int and value > 0


def timestamp(value):
    require(isinstance(value, str) and re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ', value),
            'Invalid GitHub timestamp')
    try:
        return dt.datetime.strptime(value, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=dt.UTC)
    except ValueError:
        raise ReleaseError('Invalid GitHub timestamp') from None


def protected(path, directory=False):
    info = path.lstat()
    require((stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
            and info.st_uid == os.getuid() and not info.st_mode & 0o077,
            'Local configuration must be owner-only and not a symlink')


def load_config(path):
    protected(path)
    require(path.stat().st_size <= 16384, 'Configuration too large')
    config = json.loads(path.read_text())
    require(isinstance(config, dict) and set(config) - {'mode'} == {
        'repo', 'gh', 'gh_config_dir', 'state_dir', 'signing_key', 'upload_argv', 'baseline',
    } and config.get('mode', 'worker') in ('worker', 'app'), 'Invalid configuration fields')
    require(config['repo'] == REPO and isinstance(config['baseline'], str)
            and SHA.fullmatch(config['baseline']), 'Invalid repository or baseline')
    for key in ('gh', 'gh_config_dir', 'state_dir', 'signing_key'):
        require(isinstance(config[key], str) and Path(config[key]).is_absolute(),
                'Configuration paths must be absolute')
    protected(Path(config['gh_config_dir']), directory=True)
    protected(Path(config['signing_key']))
    argv = config['upload_argv']
    require(isinstance(argv, list) and len(argv) > 1
            and all(isinstance(arg, str) and arg and '\x00' not in arg for arg in argv)
            and Path(argv[0]).is_absolute() and Path(argv[0]).name == 'ssh'
            and re.fullmatch(r'schedule-upload@[A-Za-z0-9][A-Za-z0-9.:-]*', argv[-1]),
            'Invalid restricted SSH argv')
    # The protected config is trusted; require explicit pinning rather than ambient SSH defaults.
    options = {}
    index = 1
    while index < len(argv) - 1:
        option = argv[index]
        if option == '--' and index == len(argv) - 2:
            break
        require(option in ('-F', '-i', '-p', '-o') and index + 1 < len(argv) - 1,
                'Unsupported SSH option')
        value = argv[index + 1]
        if option == '-o':
            key, separator, value = value.partition('=')
            require(separator and key.lower() not in options, 'Duplicate or invalid SSH option')
            options[key.lower()] = value
        else:
            require(option not in options, 'Duplicate SSH option')
            options[option] = value
        index += 2
    for key, value in {'-F': '/dev/null', 'batchmode': 'yes', 'identitiesonly': 'yes',
                       'stricthostkeychecking': 'yes', 'globalknownhostsfile': '/dev/null',
                       'verifyhostkeydns': 'no', 'updatehostkeys': 'no'}.items():
        require(options.get(key) == value, 'Explicit pinned SSH options required')
    require(Path(options.get('userknownhostsfile', '')).is_absolute()
            and options['userknownhostsfile'] != '/dev/null'
            and Path(options.get('-i', '')).is_absolute(), 'SSH key and pinned hosts required')
    state = Path(config['state_dir'])
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    protected(state, directory=True)
    return config


class GitHub:
    def __init__(self, config):
        self.config = config
        self.environment = os.environ.copy()
        # Never let an ambient token override the dedicated authenticated gh account.
        for name in ('GH_TOKEN', 'GITHUB_TOKEN', 'GH_ENTERPRISE_TOKEN', 'GITHUB_ENTERPRISE_TOKEN',
                     'GH_HOST', 'GH_DEBUG'):
            self.environment.pop(name, None)
        self.environment.update(GH_CONFIG_DIR=config['gh_config_dir'], GH_HOST='github.com',
                                GH_PROMPT_DISABLED='1')

    def command(self, *args):
        result = subprocess.run([self.config['gh'], *args], env=self.environment,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False, timeout=600)
        require(result.returncode == 0, 'Authenticated GitHub request failed')
        return result.stdout

    def api(self, endpoint):
        return json.loads(self.command('api', '--hostname', 'github.com', endpoint))

    def pages(self, endpoint, field):
        # Older gh versions emit one JSON document per page without --slurp.
        raw = self.command('api', '--hostname', 'github.com', '--paginate', endpoint).decode()
        decoder = json.JSONDecoder()
        items = []
        require(raw.strip(), 'Invalid GitHub pagination')
        while raw := raw.lstrip():
            page, end = decoder.raw_decode(raw)
            require(isinstance(page, dict) and isinstance(page.get(field), list), 'Invalid GitHub pagination')
            items.extend(page[field])
            raw = raw[end:]
        return items

    def head(self):
        branch = self.api(f'repos/{REPO}/branches/main')
        revision = branch['commit']['sha']
        require(branch['name'] == 'main' and isinstance(revision, str) and SHA.fullmatch(revision),
                'Invalid main branch revision')
        return revision


def worker_path(path):
    return path == 'backend/app/drive_sync.py' or re.fullmatch(r'backend/app/planner_[^/]+', path) is not None


def allowed_path(path):
    if not isinstance(path, str) or any(part in ('', '.', '..') for part in path.split('/')):
        return False
    return (worker_path(path) or path in AUTOMATION
            or re.fullmatch(r'backend/tests/test_[^/]+', path) is not None
            or path.startswith('docs/'))


def app_path(path):
    if not isinstance(path, str) or any(part in ('', '.', '..') for part in path.split('/')):
        return False
    return (allowed_path(path) or path.startswith(('backend/app/', 'backend/tests/', 'frontend/',
                                                 'worker/', 'infra/'))
            or path in {'Dockerfile', '.dockerignore', 'Makefile', 'backend/pyproject.toml',
                        'backend/uv.lock', 'ROADMAP.md', 'SPEC.md'})


def app_payload_path(path):
    return (app_path(path) and not path.startswith(('docs/', 'backend/tests/', 'frontend/tests/',
                                                   'frontend/e2e/'))
            and not path.endswith(('.md', '.rst', '.txt'))
            and re.search(r'(^|/)(__tests__|tests|test[^/]*|[^/]+\.(test|spec)\.[^/]+)(/|$)', path) is None)


def check_compare(compare, baseline, revision, mode='worker'):
    require(compare.get('status') == 'ahead'
            and compare.get('base_commit', {}).get('sha') == baseline
            and compare.get('merge_base_commit', {}).get('sha') == baseline,
            'Candidate is not strictly ahead of submitted baseline')
    files = compare.get('files')
    require(isinstance(files, list) and 0 < len(files) < 300,
            'Changed-file list missing or potentially truncated')
    allow = app_path if mode == 'app' else allowed_path
    for change in files:
        require(allow(change.get('filename'))
                and ('previous_filename' not in change or allow(change['previous_filename'])),
                'Candidate changes files outside release allowlist; review and rebaseline workflow changes')
    payload = app_payload_path if mode == 'app' else worker_path
    return any(payload(change['filename']) or payload(change.get('previous_filename', '')) for change in files)


def select_run(github, revision, now):
    workflow = github.api(f'repos/{REPO}/actions/workflows/ci.yml')
    require(positive(workflow.get('id')) and workflow.get('path') == '.github/workflows/ci.yml'
            and workflow.get('state') == 'active', 'Invalid CI workflow')
    runs = github.pages(f'repos/{REPO}/actions/workflows/ci.yml/runs?branch=main&event=push'
                        f'&head_sha={revision}&per_page=100', 'workflow_runs')
    require(len(runs) == 1, 'Exact unique CI run required')
    run = runs[0]
    require(positive(run.get('id')), 'Invalid CI run ID')
    # Read the authoritative current attempt, not only a listing snapshot.
    run = github.api(f'repos/{REPO}/actions/runs/{run["id"]}')
    validate_run(run, workflow['id'], revision, now)
    return run


def validate_run(run, workflow_id, revision, now):
    require(positive(run.get('id')) and positive(run.get('run_attempt'))
            and run.get('workflow_id') == workflow_id and run.get('status') == 'completed'
            and run.get('conclusion') == 'success' and run.get('event') == 'push'
            and run.get('head_sha') == revision and run.get('head_branch') == 'main'
            and run.get('head_repository', {}).get('full_name') == REPO
            and run.get('repository', {}).get('full_name') == REPO
            and run.get('pull_requests') == [], 'Unsafe or unsuccessful CI run')
    created = timestamp(run.get('created_at'))
    updated = timestamp(run.get('updated_at'))
    require(now - MAX_AGE < created <= updated <= now, 'CI run expired or has invalid dates')


def select_artifact(github, run, revision, now, kind='worker'):
    name = f'schedule-{kind}-{revision}-{run["id"]}-{run["run_attempt"]}'
    artifacts = github.pages(f'repos/{REPO}/actions/runs/{run["id"]}/artifacts?per_page=100', 'artifacts')
    matches = [item for item in artifacts if item.get('name') == name]
    require(len(matches) == 1, 'Exact unique worker artifact required')
    artifact = matches[0]
    require(positive(artifact.get('id')) and artifact.get('expired') is False
            and timestamp(artifact.get('expires_at')) > now
            and timestamp(run['created_at']) <= timestamp(artifact.get('created_at')) <= now,
            'Worker artifact expired or invalid')
    origin = artifact.get('workflow_run', {})
    require(origin.get('id') == run['id'] and origin.get('head_sha') == revision
            and origin.get('head_branch') == 'main', 'Artifact does not belong to exact CI run')
    require(positive(artifact.get('size_in_bytes'))
            and artifact['size_in_bytes'] <= (MAX_FULL if kind == 'release' else MAX_WORKER) + 1024 * 1024,
            'Artifact exceeds download size bound')
    return name


class BoundedReader:
    def __init__(self, stream):
        self.stream = stream
        self.remaining = 1024 * 1024 * 1024

    def read(self, size):
        require(0 <= size <= 1024 * 1024 and size <= self.remaining,
                'Worker archive metadata or expanded content too large')
        data = self.stream.read(size)
        self.remaining -= len(data)
        return data


def verify_worker(directory, revision):
    require({item.name for item in directory.iterdir()} == {'worker.tar.gz', 'worker.sha256'},
            'Unexpected worker artifact contents')
    worker = directory / 'worker.tar.gz'
    checksum = directory / 'worker.sha256'
    for path in (worker, checksum):
        require(stat.S_ISREG(path.lstat().st_mode), 'Artifact must contain regular files')
    require(0 < worker.stat().st_size <= MAX_WORKER and checksum.stat().st_size <= 128,
            'Worker artifact exceeds size bound')
    match = re.fullmatch(r'([0-9a-f]{64})  worker\.tar\.gz\n', checksum.read_text())
    require(match is not None, 'Invalid worker checksum file')
    with worker.open('rb') as stream:
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    require(digest == match[1], 'Worker checksum mismatch')
    required = {'REVISION', 'worker/bin/drive-worker', 'backend/app/drive_sync.py'}
    found = set()
    with gzip.open(worker, 'rb') as stream, tarfile.open(fileobj=BoundedReader(stream), mode='r|') as archive:
        for count, member in enumerate(archive):
            require(count < 100000, 'Too many worker archive entries')
            path = PurePosixPath(member.name)
            name = path.as_posix()
            require(not path.is_absolute() and '..' not in path.parts and path.parts
                    and path.parts[0] in ('REVISION', 'worker', 'backend'),
                    'Unsafe worker archive path')
            require(member.isreg() or member.isdir() or member.issym() or member.islnk(),
                    'Unsupported worker archive entry')
            if member.issym() or member.islnk():
                link_base = str(path.parent) if member.issym() else ''
                target = PurePosixPath(posixpath.normpath(posixpath.join(link_base, member.linkname)))
                require(not target.is_absolute() and target.parts
                        and target.parts[0] in ('worker', 'backend'), 'Unsafe worker archive link')
            if name in required:
                require(name not in found and member.isreg(), 'Invalid required worker entry')
                found.add(name)
                if name == 'REVISION':
                    require(member.name == name and member.size == 41
                            and archive.extractfile(member).read() == (revision + '\n').encode(),
                            'Embedded worker revision mismatch')
    require(found == required, 'Missing required worker entry')
    return digest


def verify_image(directory, revision):
    require({item.name for item in directory.iterdir()} == {'release.tar', 'release.sha256'},
            'Unexpected full artifact contents')
    release, checksum = directory / 'release.tar', directory / 'release.sha256'
    require(all(stat.S_ISREG(path.lstat().st_mode) for path in (release, checksum)),
            'Full artifact must contain regular files')
    require(0 < release.stat().st_size <= MAX_FULL and checksum.stat().st_size <= 128,
            'Full artifact exceeds size bound')
    match = re.fullmatch(r'([0-9a-f]{64})  release\.tar\n', checksum.read_text())
    require(match is not None, 'Invalid full release checksum')
    with release.open('rb') as stream:
        require(hashlib.file_digest(stream, 'sha256').hexdigest() == match[1],
                'Full release checksum mismatch')
    found = set()
    image = None
    with tarfile.open(release, 'r:') as archive:
        for count, member in enumerate(archive):
            require(count < 100000, 'Too many full release entries')
            name = member.name.removeprefix('./')
            path = PurePosixPath(name)
            require(not path.is_absolute() and '..' not in path.parts, 'Unsafe full release path')
            if name in ('REVISION', 'image.tar'):
                require(name not in found and member.isreg(), 'Invalid full release entry')
                found.add(name)
                if name == 'REVISION':
                    require(member.size == 41 and archive.extractfile(member).read() ==
                            (revision + '\n').encode(), 'Embedded full release revision mismatch')
                else:
                    require(0 < member.size <= MAX_IMAGE, 'Image exceeds size bound')
                    image = (release, member.offset_data, member.size)
        require(found == {'REVISION', 'image.tar'}, 'Missing full release image or revision')
    digest = hashlib.sha256()
    for block in file_chunks(*image):
        digest.update(block)
    return image, digest.hexdigest()


def file_chunks(path, offset, size):
    with path.open('rb') as stream:
        stream.seek(offset)
        while size:
            block = stream.read(min(size, 1024 * 1024))
            require(block, 'Truncated release file')
            size -= len(block)
            yield block


def app_archive(directory, image):
    # Read image bytes in place from the authenticated full tar; never extract its scripts
    # or duplicate a gigabyte image/outer tar on the sender's bounded temporary volume.
    total = 0
    for name in ('manifest.json', 'manifest.json.sig', 'worker.tar.gz', 'image.tar'):
        path, offset, size = image if name == 'image.tar' else (
            directory / name, 0, (directory / name).stat().st_size)
        info = tarfile.TarInfo(name)
        info.size, info.mode = size, 0o600
        yield info.tobuf(format=tarfile.USTAR_FORMAT)
        yield from file_chunks(path, offset, size)
        padding = -size % 512
        if padding:
            yield b'\0' * padding
        total += 512 + size + padding
    yield b'\0' * (1024 + (-(total + 1024) % tarfile.RECORDSIZE))


def upload_app(config, revision, digest, directory, image):
    errors = []
    read_fd, write_fd = os.pipe()

    def produce():
        try:
            with os.fdopen(write_fd, 'wb') as stream:
                for block in app_archive(directory, image):
                    stream.write(block)
        except BrokenPipeError:
            pass
        except (ReleaseError, OSError, ValueError, tarfile.TarError, EOFError) as error:
            errors.append(error)

    producer = threading.Thread(target=produce)
    with os.fdopen(read_fd, 'rb') as stream:
        producer.start()
        try:
            result = subprocess.run([*config['upload_argv'], f'upload {revision} {digest}'],
                                    stdin=stream, capture_output=True, check=False, timeout=900)
        finally:
            stream.close()
            producer.join()
    require(not errors, 'Could not stream app release')
    return result


def build_release(config, directory, run, revision, digest, image=None, image_digest=None):
    manifest = directory / 'manifest.json'
    fields = {
        'kind': 'schedule-app-v1' if image else 'schedule-worker-v1',
        'repo': REPO, 'revision': revision,
        'run': run['id'], 'attempt': run['run_attempt'], 'created_at': run['created_at'],
        'sha256': digest,
    }
    if image:
        fields['image_sha256'] = image_digest
    manifest.write_text(json.dumps(fields, sort_keys=True, separators=(',', ':')) + '\n')
    signed = subprocess.run(['ssh-keygen', '-Y', 'sign', '-n', NAMESPACE,
                             '-f', config['signing_key'], str(manifest)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False, timeout=30)
    require(signed.returncode == 0, 'Release signing failed')
    archive_path = directory / 'release.tar'
    if image:
        digest = hashlib.sha256()
        size = 0
        for block in app_archive(directory, image):
            size += len(block)
            require(size <= MAX_UPLOAD, 'App release exceeds receiver size bound')
            digest.update(block)
        return None, digest.hexdigest()
    with tarfile.open(archive_path, 'w', format=tarfile.USTAR_FORMAT) as archive:
        for name in ('manifest.json', 'manifest.json.sig', 'worker.tar.gz'):
            archive.add(directory / name, arcname=name, recursive=False)
    with archive_path.open('rb') as stream:
        return archive_path, hashlib.file_digest(stream, 'sha256').hexdigest()


def save_receipt(state, receipt):
    descriptor, temporary = tempfile.mkstemp(prefix='.receipt-', dir=state)
    try:
        with os.fdopen(descriptor, 'w') as stream:
            json.dump(receipt, stream, sort_keys=True)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, state / 'receipt.json')
        directory = os.open(state, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


def promote(config):
    state = Path(config['state_dir'])
    with (state / 'send.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 'pending: sender busy'
        mode = config.get('mode', 'worker')
        baseline = config['baseline']
        github = GitHub(config)
        receipt = state / 'receipt.json'
        if receipt.exists():
            protected(receipt)
            previous = json.loads(receipt.read_text())
            baseline = previous['revision']
            require(isinstance(baseline, str) and SHA.fullmatch(baseline), 'Invalid submission receipt')
            if mode == 'app' and baseline != config['baseline']:
                # Only an explicitly reviewed protected-config baseline may supersede
                # an older receipt (including workflow changes reviewed by the operator).
                ancestry = github.api(f'repos/{REPO}/compare/{baseline}...{config["baseline"]}')
                if ancestry.get('status') == 'ahead':
                    require(ancestry.get('merge_base_commit', {}).get('sha') == baseline,
                            'Reviewed baseline is not descended from receipt')
                    baseline = config['baseline']
                else:
                    require(ancestry.get('status') == 'behind'
                            and ancestry.get('merge_base_commit', {}).get('sha') == config['baseline'],
                            'Reviewed baseline and receipt are unrelated')
        revision = github.head()
        if revision == baseline:
            return 'unchanged'
        comparison = github.api(f'repos/{REPO}/compare/{baseline}...{revision}')
        if not check_compare(comparison, baseline, revision, mode):
            return f'unchanged: no {mode} code changes'
        now = dt.datetime.now(dt.UTC)
        run = select_run(github, revision, now)
        name = select_artifact(github, run, revision, now)
        full_name = select_artifact(github, run, revision, now, 'release') if mode == 'app' else None
        with tempfile.TemporaryDirectory(prefix='schedule-worker-') as temporary:
            directory = Path(temporary)
            require(shutil.disk_usage(directory).free >=
                    (MAX_FULL + MAX_WORKER + 16 * 1024 * 1024 if full_name else 2 * MAX_WORKER),
                    'Insufficient temporary disk space')
            github.command('run', 'download', str(run['id']), '--repo', REPO,
                           '--name', name, '--dir', str(directory))
            digest = verify_worker(directory, revision)
            image = image_digest = None
            if full_name:
                # Only retain the original full tar: image and outer tar are never copied.
                full = directory / 'full'
                full.mkdir()
                github.command('run', 'download', str(run['id']), '--repo', REPO,
                               '--name', full_name, '--dir', str(full))
                image, image_digest = verify_image(full, revision)
            archive, outer_digest = build_release(config, directory, run, revision, digest, image, image_digest)
            current = github.api(f'repos/{REPO}/actions/runs/{run["id"]}')
            validate_run(current, run['workflow_id'], revision, dt.datetime.now(dt.UTC))
            require(current['run_attempt'] == run['run_attempt'], 'CI attempt changed during download')
            require(github.head() == revision, 'Main branch changed before upload')
            if image:
                uploaded = upload_app(config, revision, outer_digest, directory, image)
            else:
                with archive.open('rb') as stream:
                    uploaded = subprocess.run([*config['upload_argv'], f'upload {revision} {outer_digest}'],
                                              stdin=stream, capture_output=True, check=False, timeout=900)
            if uploaded.returncode != 0:
                if uploaded.stderr.strip() == b'Upload slot occupied; operator review required':
                    return 'pending: upload slot occupied'
                raise ReleaseError('Restricted upload failed; no receipt saved')
            require(uploaded.stdout.strip() ==
                    b'Release uploaded and checksum verified; operator activation required',
                    'Upload acceptance not acknowledged; no receipt saved')
            save_receipt(state, {'revision': revision, 'run': run['id'], 'attempt': run['run_attempt'],
                                 'sha256': outer_digest})
            return 'accepted'


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, type=Path, help='Owner-only local JSON configuration')
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        print(promote(load_config(args.config)))
        return 0
    except (ReleaseError, OSError, ValueError, KeyError, TypeError, tarfile.TarError, EOFError,
            subprocess.TimeoutExpired):
        # Never echo GitHub payloads, subprocess output, paths, or authentication details.
        print('Worker promotion refused; configuration, eligibility, artifact or upload failed', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
