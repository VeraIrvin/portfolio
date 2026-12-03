#!/usr/bin/env bash
# Operator-only local activation. Never invoked by the artifact receiver or CI.
set -euo pipefail
umask 077
export _SCHEDULE_DEPLOY_SCRIPT="${BASH_SOURCE[0]}"
exec python3 - "$@" <<'PY'
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import time
import urllib.parse
import urllib.request

DOCKER = ['docker', '--host', 'unix:///var/run/docker.sock']


class RolloutError(Exception):
    pass


def sqlite_identity(data_dir, backup_dir):
    source, backups = data_dir.stat(), backup_dir.stat()
    owner = (source.st_uid, source.st_gid)
    if (stat.S_IMODE(source.st_mode) != 0o700 or stat.S_IMODE(backups.st_mode) != 0o700
            or owner != (backups.st_uid, backups.st_gid)):
        raise RolloutError('Data and predeploy directories must be private and use the same Schedule identity.')
    if os.geteuid() == 0:
        if owner != (10001, 10001):
            raise RolloutError('Runtime directories must belong to Schedule UID/GID 10001.')
        # Even a read-only WAL connection can create -wal/-shm files. Never open
        # the live database as the root operator and leave root-owned sidecars.
        return {'user': owner[0], 'group': owner[1], 'extra_groups': []}
    if os.geteuid() != owner[0]:
        raise RolloutError('Use the trusted administrator or the Schedule database owner.')
    return {}


def run(command, environment, capture=False, *, identity=None):
    result = subprocess.run(command, env=environment, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, text=True, timeout=120, **(identity or {}))
    if result.returncode:
        raise RolloutError('A local command failed; activation stopped (command output withheld).')
    return result.stdout.strip() if capture else ''


def ready(port, timeout):
    deadline = time.monotonic() + timeout
    # Do not let host proxy settings redirect the loopback readiness check.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    while True:
        try:
            with opener.open(f'http://127.0.0.1:{port}/readyz', timeout=2) as response:
                if response.status == 200:
                    return
        except (OSError, ValueError):
            pass
        if time.monotonic() >= deadline:
            raise RolloutError('Loopback readiness deadline expired.')
        time.sleep(min(1, max(0, deadline - time.monotonic())))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def arguments(argv):
    parser = argparse.ArgumentParser(description='Explicit local operator rollout; never run from CI.')
    parser.add_argument('--image', required=True, help='Approved immutable local sha256 image ID')
    parser.add_argument('--revision', required=True, help='Approved OCI source revision')
    parser.add_argument('--previous-image', help='Previously approved immutable image ID for safe rollback')
    parser.add_argument('--previous-revision')
    parser.add_argument('--env-file', required=True, type=Path)
    parser.add_argument('--database', required=True, type=Path)
    parser.add_argument('--backup-dir', required=True, type=Path)
    parser.add_argument('--origin', required=True)
    parser.add_argument('--baseline', required=True, type=Path)
    parser.add_argument('--root-marker-file', type=Path)
    parser.add_argument('--publication', choices=['paused', 'published'], default='paused')
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--timeout', type=int, default=60)
    parser.add_argument('--with-bot', action='store_true', help='Explicitly stop/start the optional bot too')
    parser.add_argument('--with-mini', action='store_true', help='Explicitly enable the production Mini overlay')
    parser.add_argument('--initial', action='store_true', help='First activation only: no database, sidecars, or existing containers')
    parser.add_argument('--worker-quiesced', action='store_true', required=True,
                        help='Affirm independent database writers/Drive worker are stopped or absent')
    args = parser.parse_args(argv)
    for image, revision in [(args.image, args.revision), (args.previous_image, args.previous_revision)]:
        if image is None and revision is None:
            continue
        if not image or not revision or not re.fullmatch(r'sha256:[0-9a-f]{64}', image) or not re.fullmatch(r'[0-9a-f]{40}', revision):
            parser.error('Each approved image needs an immutable sha256 ID and a 40-character revision.')
    if args.initial and args.previous_image:
        parser.error('Initial activation cannot approve a previous image.')
    if not 1 <= args.port <= 65535 or not 1 <= args.timeout <= 300:
        parser.error('Port or readiness timeout out of bounds (timeout: 1..300 seconds).')
    origin = urllib.parse.urlsplit(args.origin)
    if (origin.username or origin.password or origin.query or origin.fragment or origin.path not in ('', '/')
            or not origin.hostname or origin.scheme not in ('https', 'http')
            or (origin.scheme == 'http' and origin.hostname not in ('localhost', '127.0.0.1', '::1'))):
        parser.error('Origin must be HTTPS, or loopback HTTP, without credentials or a path.')
    return args


def activate(args, infra):
    if infra.stat().st_mode & 0o022 or infra.stat().st_uid != os.geteuid():
        raise RolloutError('The stable operator directory must be owned and writable only by the operator.')
    if args.database.is_symlink() or args.database.parent.is_symlink():
        raise RolloutError('The database path must not use a symlink.')
    database = args.database.resolve(strict=not args.initial)
    backup_dir = args.backup_dir.resolve(strict=True)
    env_file = args.env_file.resolve(strict=True)
    baseline = args.baseline.resolve(strict=True)
    if ((not args.initial and not database.is_file()) or not database.parent.is_dir()
            or not backup_dir.is_dir() or not env_file.is_file() or not baseline.is_file()):
        raise RolloutError('Required local files or directories are unavailable.')
    if env_file.stat().st_mode & 0o077:
        raise RolloutError('The host environment file must not be group/world accessible.')
    if backup_dir == database.parent or database.parent in backup_dir.parents:
        raise RolloutError('Backups must be outside the live database directory.')
    identity = sqlite_identity(database.parent, backup_dir)
    environment = {key: value for key, value in os.environ.items()
                   if not key.startswith(('COMPOSE_', 'DOCKER_', 'SCHEDULE_')) and key != 'OWNER_TELEGRAM_ID'}
    environment.update(SCHEDULE_IMAGE=args.image, SCHEDULE_DATA_DIR=str(database.parent),
                       SCHEDULE_PORT=str(args.port))
    # The fixed production mount exposes exactly this database filename.
    if database.name != 'schedule.sqlite3':
        raise RolloutError('The production database must be named schedule.sqlite3.')
    # Project-wide, not per database: alternate arguments must not bypass exclusion.
    lock_path = infra / '.schedule-rollout.lock'
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RolloutError('Another schedule rollout holds the lock.') from None
        pending = infra / '.schedule-rollout.pending'
        if pending.exists() or pending.is_symlink():
            raise RolloutError('Interrupted rollout marker present; inspect schema and services manually before clearing it.')
        # A profile is included for inspection even when no command may start the bot.
        compose = DOCKER + ['compose', '--project-name', 'schedule', '--profile', 'bot',
                            '--env-file', str(env_file), '-f', str(infra / 'compose.yaml'),
                            '-f', str(infra / 'compose.production.yaml')]
        if args.with_mini:
            compose += ['-f', str(infra / 'compose.mini.yaml')]
        roles = ['schedule', 'bot'] if args.with_bot else ['schedule']

        def command(tail, capture=False):
            return run(compose + tail, environment, capture)

        def sqlite_command(operation, *flags, path=database, capture=False):
            return run(['python3', str(infra / 'sqlite-backup.py'), operation, '--database', str(path), *flags],
                       environment, capture, identity=identity)

        def schema(path=database):
            fingerprint = sqlite_command('schema', path=path, capture=True)
            if not re.fullmatch(r'[0-9a-f]{64}', fingerprint):
                raise RolloutError('Unable to verify the database schema fingerprint.')
            return fingerprint

        def verify_image(image, revision):
            metadata = json.loads(run(DOCKER + ['image', 'inspect', image], environment, True))
            labels = metadata[0].get('Config', {}).get('Labels') if len(metadata) == 1 else None
            if (len(metadata) != 1 or metadata[0]['Id'] != image
                    or (labels or {}).get('org.opencontainers.image.revision') != revision):
                raise RolloutError('Approved image identity or revision does not match local metadata.')

        verify_image(args.image, args.revision)
        if args.initial:
            candidates = [database] + [Path(str(database) + suffix) for suffix in ('-wal', '-shm', '-journal')]
            if any(path.exists() or path.is_symlink() for path in candidates):
                raise RolloutError('Initial activation requires absent database and sidecars.')
            if command(['ps', '--all', '-q', 'schedule', 'bot'], True):
                raise RolloutError('Initial activation requires no existing schedule or bot containers.')
        if not args.initial:
            ids = command(['ps', '--all', '-q', 'schedule'], True).splitlines()
            if len(ids) != 1:
                raise RolloutError('An update requires exactly one existing schedule container.')
            metadata, = json.loads(run(DOCKER + ['container', 'inspect', ids[0]], environment, True))
            if not any(mount.get('Type') == 'bind' and mount.get('Destination') == '/app/data'
                       and mount.get('Source') == str(database.parent) for mount in metadata.get('Mounts', [])):
                raise RolloutError('The current schedule container does not use this database directory.')
            if args.previous_image:
                verify_image(args.previous_image, args.previous_revision)
                if metadata['Image'] != args.previous_image:
                    raise RolloutError('Previously approved image is not the current schedule image.')
        bot_ids = command(['ps', '--status', 'running', '-q', 'bot'], True).splitlines()
        if bot_ids and args.with_bot and args.previous_image:
            metadata = json.loads(run(DOCKER + ['container', 'inspect', bot_ids[0]], environment, True))
            if len(bot_ids) != 1 or len(metadata) != 1 or metadata[0]['Image'] != args.previous_image:
                raise RolloutError('Running bot does not match the previously approved rollback image.')
        if not args.with_bot and bot_ids:
            raise RolloutError('Bot is running; explicitly opt in with --with-bot before migrating.')
        command(['config', '--quiet'])
        smoke = ['python3', str(infra / 'smoke-routes.py'), '--origin', args.origin]
        if args.root_marker_file:
            smoke += ['--root-marker-file', str(args.root_marker_file.resolve(strict=True))]
        run(smoke + ['--check-baseline', str(baseline)], environment)
        before = None if args.initial else schema()
        migration_name = 'schedule-rollout-migration'
        migration_query = DOCKER + ['ps', '--all', '--filter', 'name=^/' + migration_name + '$',
                                    '--format', '{{.ID}}']
        if run(migration_query, environment, True):
            raise RolloutError('An existing migration container requires operator reconciliation.')
        # Durable marker precedes any service mutation. A killed process cannot silently retry.
        with pending.open('x') as marker:
            marker.write('Operator reconciliation required if activation was interrupted.\n')
            marker.flush()
            os.fsync(marker.fileno())
        directory_fd = os.open(infra, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        try:
            command(['stop', '--timeout', '20'] + roles)
            if not args.initial:
                if schema() != before:
                    raise RolloutError('Live schema changed before backup; refusing migration.')
                name = sqlite_command('backup', '--directory', str(backup_dir), '--kind', 'predeploy', capture=True)
                if not name or Path(name).name != name or name in ('.', '..'):
                    raise RolloutError('Backup did not return a local basename.')
                backup = backup_dir / name
                if backup.is_symlink() or not backup.is_file():
                    raise RolloutError('Backup file is unavailable.')
                sqlite_command('check', path=backup)
                if schema(backup) != before or schema() != before:
                    raise RolloutError('Independently checked backup schema does not match the live database.')
            command(['run', '--rm', '--name', migration_name, '--no-deps', 'schedule', 'python', '-c',
                     'from app.config import Settings; from app.migration import upgrade_database; '
                     'upgrade_database(Settings.from_env().database)'])
            command(['up', '-d', '--no-deps', '--no-build', 'schedule'])
            ready(args.port, args.timeout)
            run(smoke + ['--baseline', str(baseline), '--publication', args.publication], environment)
            if args.with_bot:
                command(['up', '-d', '--no-deps', '--no-build', 'bot'])
        except (Exception, KeyboardInterrupt) as failure:
            # A timeout/interruption can leave a daemon request in flight. Its state is unknown.
            compatible = False
            try:
                command(['stop', '--timeout', '20'] + roles)
                if run(migration_query, environment, True):
                    run(DOCKER + ['stop', '--time', '20', migration_name], environment)
                compatible = (not args.initial and not isinstance(failure, (subprocess.TimeoutExpired, KeyboardInterrupt))
                              and schema() == before)
            except Exception:
                pass
            if compatible and args.previous_image:
                try:
                    environment['SCHEDULE_IMAGE'] = args.previous_image
                    command(['up', '-d', '--no-deps', '--no-build', 'schedule'])
                    ready(args.port, args.timeout)
                    if args.with_bot and bot_ids:
                        command(['up', '-d', '--no-deps', '--no-build', 'bot'])
                except Exception:
                    try:
                        command(['stop', '--timeout', '20'] + roles)
                    except Exception:
                        pass
                else:
                    pending.unlink()
                    raise RolloutError('Activation failed; the approved previous image is ready. No database restore performed.') from None
            raise RolloutError('Activation failed closed; services stopped or unconfirmed. Keep the interrupted marker and reconcile manually; no database restore performed.') from None
        pending.unlink()
        print('Approved schedule release is ready; route smoke passed. ' +
              ('Initial activation; no predeploy database existed.' if args.initial else 'Predeploy backup retained.'))


def main(argv):
    args = arguments(argv)
    # Bash passes its own trusted location; never discover scripts from cwd or env-file.
    infra = Path(os.environ.pop('_SCHEDULE_DEPLOY_SCRIPT')).resolve(strict=True).parent
    def interrupted(signum, frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, interrupted)
    try:
        activate(args, infra)
    except (Exception, KeyboardInterrupt):
        # Unexpected exception text can contain host secrets or private paths.
        error = sys.exc_info()[1]
        print(str(error) if isinstance(error, RolloutError) else 'Local activation failed; inspect local state before retrying.', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
PY
