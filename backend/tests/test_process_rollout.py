"""Exercise the operator wrapper with a fake command runner and disposable SQLite only."""
import json
import os
import sqlite3
import subprocess
import sys
import types
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / 'infra' / 'deploy.sh'
NEW = 'sha256:' + '1' * 64
OLD = 'sha256:' + '2' * 64
REVISION = 'a' * 40
PREVIOUS_REVISION = 'b' * 40


@pytest.fixture
def rollout(tmp_path, monkeypatch):
    source = SCRIPT.read_text().split("<<'PY'\n", 1)[1].rsplit('\nPY', 1)[0]
    module = types.ModuleType('operator_rollout')
    exec(compile(source, str(SCRIPT), 'exec'), module.__dict__)
    run_sqlite = module.run
    if os.geteuid() == 0:
        # Test storage is owned by the test runner, not the fixed production UID.
        monkeypatch.setattr(module, 'sqlite_identity', lambda *_: {})
    data = tmp_path / 'data'
    data.mkdir(mode=0o700)
    infra = tmp_path / 'infra'
    infra.mkdir()
    database = data / 'schedule.sqlite3'
    with sqlite3.connect(database) as db:
        db.executescript("CREATE TABLE alembic_version(version_num TEXT); INSERT INTO alembic_version VALUES ('old'); CREATE TABLE events(id INTEGER);")
    backup_dir = tmp_path / 'backups'
    backup_dir.mkdir(mode=0o700)
    env_file = tmp_path / 'production.env'
    env_file.write_text('PRIVATE_TOKEN=never-print-this\n')
    env_file.chmod(0o600)
    baseline = tmp_path / 'baseline.json'
    baseline.write_text('{}')
    args = module.arguments([
        '--image', NEW, '--revision', REVISION,
        '--previous-image', OLD, '--previous-revision', PREVIOUS_REVISION,
        '--env-file', str(env_file), '--database', str(database), '--backup-dir', str(backup_dir),
        '--origin', 'http://127.0.0.1:8080', '--baseline', str(baseline), '--timeout', '1',
        '--worker-quiesced',
    ])
    state = types.SimpleNamespace(module=module, args=args, database=database,
                                  calls=[], starts=[], readiness=[], fail=None,
                                  changed_schema=False, bot_running=False,
                                  migration_alive=False, mismatch=False, mount_mismatch=False)

    def runner(command, environment, capture=False, *, identity=None):
        state.calls.append(command[:])
        if command[3:5] == ['image', 'inspect']:
            image = command[-1]
            labels = {'org.opencontainers.image.revision':
                      '0' * 40 if state.mismatch else REVISION if image == NEW else PREVIOUS_REVISION}
            return json.dumps([{'Id': image, 'Config': {'Labels': labels}}])
        if command[3:5] == ['container', 'inspect']:
            return json.dumps([{'Image': OLD, 'Mounts': [
                {'Destination': '/app/data', 'Type': 'bind',
                 'Source': str(tmp_path if state.mount_mismatch else data)},
            ]}])
        if command[3:4] == ['ps']:
            return 'migration-container' if state.migration_alive else ''
        if command[3:4] == ['stop']:
            state.migration_alive = False
            return ''
        if command[0] == 'python3':
            if 'check' in command and state.fail == 'backup-check':
                raise module.RolloutError('Independent backup verification failed.')
            if Path(command[1]).name == 'sqlite-backup.py':
                actual = [sys.executable, str(SCRIPT.with_name('sqlite-backup.py')), *command[2:]]
                return run_sqlite(actual, environment, capture, identity=identity)
            if '--check-baseline' in command and state.fail == 'preflight':
                raise module.RolloutError('Baseline mismatch.')
            if '--baseline' in command and state.fail == 'smoke':
                raise module.RolloutError('Route smoke failed.')
            return ''
        if 'ps' in command:
            if command[-1] == 'bot':
                return 'bot-container' if state.bot_running else ''
            return 'old-container'
        if 'stop' in command and state.fail == 'stop-once':
            state.fail = None
            raise module.RolloutError('Stop failed.')
        if 'run' in command:
            if args.initial:
                with sqlite3.connect(database) as db:
                    db.executescript('CREATE TABLE alembic_version(version_num TEXT); CREATE TABLE events(id INTEGER);')
            if state.changed_schema:
                with sqlite3.connect(database) as db:
                    db.execute('ALTER TABLE events ADD COLUMN title TEXT')
                    db.execute("UPDATE alembic_version SET version_num = 'new'")
            if state.fail == 'migration-timeout':
                state.migration_alive = True
                raise subprocess.TimeoutExpired(command, 120)
            if state.fail == 'migration':
                raise module.RolloutError('Migration failed.')
        if 'up' in command:
            state.starts.append((environment['SCHEDULE_IMAGE'], command[:]))
        return ''

    def readiness(port, timeout):
        state.readiness.append((port, timeout))
        if state.fail == 'readiness' and len(state.readiness) == 1:
            raise module.RolloutError('Readiness failed.')

    monkeypatch.setattr(module, 'run', runner)
    monkeypatch.setattr(module, 'ready', readiness)
    state.infra = infra
    state.activate = lambda: module.activate(args, infra)
    return state


def test_success_is_scoped_and_backup_checked_before_migration(rollout):
    rollout.activate()
    calls = rollout.calls
    stopped = next(i for i, call in enumerate(calls) if 'stop' in call)
    check = next(i for i, call in enumerate(calls) if 'check' in call)
    migration = next(i for i, call in enumerate(calls) if 'run' in call)
    assert stopped < check < migration
    assert rollout.starts[0][0] == NEW
    assert rollout.starts[0][1][-1] == 'schedule'
    assert '--no-deps' in rollout.starts[0][1]
    assert not (rollout.infra / '.schedule-rollout.pending').exists()
    assert len(list(rollout.args.backup_dir.glob('schedule-predeploy-*.sqlite3'))) == 1


def test_preflight_failure_never_mutates_services(rollout):
    rollout.fail = 'preflight'
    with pytest.raises(rollout.module.RolloutError):
        rollout.activate()
    assert not any('stop' in command or 'run' in command or 'up' in command for command in rollout.calls)
    assert not (rollout.infra / '.schedule-rollout.pending').exists()


@pytest.mark.parametrize('failure', ['stop-once', 'backup-check', 'migration', 'readiness', 'smoke'])
def test_same_schema_failure_rolls_back_only_approved_image(rollout, failure):
    rollout.fail = failure
    with pytest.raises(rollout.module.RolloutError, match='previous image is ready'):
        rollout.activate()
    assert rollout.starts[-1][0] == OLD
    assert not rollout.migration_alive
    assert not (rollout.infra / '.schedule-rollout.pending').exists()
    assert all('restore' not in command and 'down' not in command for command in rollout.calls)


@pytest.mark.parametrize(('failure', 'changed_schema'), [
    ('migration', True), ('migration-timeout', True), ('readiness', True), ('smoke', True),
    ('migration-timeout', False),
])
def test_unknown_or_changed_schema_never_restarts_old_image_or_restores(rollout, failure, changed_schema):
    rollout.changed_schema = changed_schema
    rollout.fail = failure
    with pytest.raises(rollout.module.RolloutError, match='failed closed'):
        rollout.activate()
    assert all(image != OLD for image, _ in rollout.starts)
    assert not rollout.migration_alive
    assert (rollout.infra / '.schedule-rollout.pending').exists()
    with sqlite3.connect(rollout.database) as db:
        assert db.execute('SELECT version_num FROM alembic_version').fetchone() == (
            'new' if changed_schema else 'old',
        )
    assert all('restore' not in command and 'down' not in command for command in rollout.calls)


def test_failure_without_explicit_previous_approval_stays_stopped(rollout):
    rollout.args.previous_image = rollout.args.previous_revision = None
    rollout.fail = 'migration'
    with pytest.raises(rollout.module.RolloutError, match='failed closed'):
        rollout.activate()
    assert rollout.starts == []
    assert (rollout.infra / '.schedule-rollout.pending').exists()


def test_process_lock_rejects_concurrent_rollout_before_commands(rollout):
    lock_path = rollout.infra / '.schedule-rollout.lock'
    # Another real process owns the same flock; no container or network is involved.
    holder = subprocess.Popen([sys.executable, '-c',
                               'import fcntl,sys; f=open(sys.argv[1], "w"); fcntl.flock(f, fcntl.LOCK_EX); print("locked", flush=True); sys.stdin.read()',
                               str(lock_path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline() == 'locked\n'
        with pytest.raises(rollout.module.RolloutError, match='holds the lock'):
            rollout.activate()
        assert rollout.calls == []
    finally:
        holder.communicate(timeout=5)


def test_interrupted_rollout_marker_blocks_retry_after_lock_is_released(rollout):
    marker = rollout.infra / '.schedule-rollout.pending'
    holder = subprocess.Popen([sys.executable, '-c',
                               'import fcntl,sys; from pathlib import Path; f=open(sys.argv[1], "w"); fcntl.flock(f, fcntl.LOCK_EX); Path(sys.argv[2]).write_text("interrupted"); print("marked", flush=True); sys.stdin.read()',
                               str(rollout.infra / '.schedule-rollout.lock'), str(marker)],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline() == 'marked\n'
        holder.kill()
    finally:
        holder.communicate(timeout=5)
    with pytest.raises(rollout.module.RolloutError, match='Interrupted rollout'):
        rollout.activate()
    assert rollout.calls == []
    assert marker.exists()


def test_unapproved_revision_never_reaches_service_mutation(rollout):
    rollout.mismatch = True
    with pytest.raises(rollout.module.RolloutError, match='identity or revision'):
        rollout.activate()
    assert not any('stop' in command or 'run' in command or 'up' in command for command in rollout.calls)


def test_running_bot_requires_explicit_opt_in(rollout):
    rollout.bot_running = True
    with pytest.raises(rollout.module.RolloutError, match='explicitly opt in'):
        rollout.activate()
    assert rollout.starts == []


def test_explicit_bot_and_mini_are_the_only_optional_roles(rollout):
    rollout.args.with_bot = rollout.args.with_mini = True
    rollout.activate()
    command = rollout.starts[0][1]
    assert str(rollout.infra / 'compose.mini.yaml') in command
    assert command[-1] == 'schedule'
    assert rollout.starts[1][1][-1] == 'bot'
    smoke = next(i for i, call in enumerate(rollout.calls) if '--baseline' in call)
    bot_start = next(i for i, call in enumerate(rollout.calls) if 'up' in call and call[-1] == 'bot')
    assert smoke < bot_start
    assert '--profile' in command
    assert all('drive' not in part.lower() for call in rollout.calls for part in call)


def test_update_rejects_a_database_outside_the_live_mount(rollout):
    rollout.mount_mismatch = True
    with pytest.raises(rollout.module.RolloutError, match='does not use this database directory'):
        rollout.activate()
    assert not any('stop' in command or 'run' in command or 'up' in command for command in rollout.calls)


def test_initial_activation_has_no_fabricated_backup(rollout):
    rollout.database.unlink()
    rollout.args.initial = True
    rollout.args.previous_image = rollout.args.previous_revision = None
    rollout.activate()
    assert not any('backup' in call or 'check' in call for call in rollout.calls)
    assert rollout.database.exists()
    assert rollout.starts[0][0] == NEW


@pytest.mark.parametrize('sidecar', ['', '-wal', '-shm', '-journal'])
def test_initial_activation_rejects_existing_database_or_sidecars(rollout, sidecar):
    rollout.database.unlink()
    rollout.args.initial = True
    rollout.args.previous_image = rollout.args.previous_revision = None
    Path(str(rollout.database) + sidecar).touch()
    with pytest.raises(rollout.module.RolloutError, match='absent database'):
        rollout.activate()
    assert rollout.starts == []


def test_initial_activation_failure_never_restores_or_restarts(rollout):
    rollout.database.unlink()
    rollout.args.initial = True
    rollout.args.previous_image = rollout.args.previous_revision = None
    rollout.fail = 'migration'
    with pytest.raises(rollout.module.RolloutError, match='failed closed'):
        rollout.activate()
    assert rollout.starts == []
    assert (rollout.infra / '.schedule-rollout.pending').exists()
