import importlib.util
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location('schedule_operations',
                                              Path(__file__).resolve().parents[2] / 'infra/schedule-operations.py')
ops = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ops)


@pytest.mark.parametrize('command', ['', 'bash', 'status; id', 'restart-drive unrelated.service', 'status extra'])
def test_forced_ssh_never_delegates_shell_or_unlisted_arguments(monkeypatch, command):
    monkeypatch.setattr(ops.os, 'geteuid', lambda: 1002)
    monkeypatch.setattr(ops.sys, 'argv', [ops.INSTALLED])
    monkeypatch.setenv('SSH_ORIGINAL_COMMAND', command)
    monkeypatch.setattr(ops.os, 'execve', lambda *_: pytest.fail('arbitrary sudo command'))
    assert ops.main() == 2


def test_status_uses_only_exact_sudo_rule(monkeypatch):
    monkeypatch.setattr(ops.os, 'geteuid', lambda: 1002)
    monkeypatch.setattr(ops.sys, 'argv', [ops.INSTALLED])
    monkeypatch.setenv('SSH_ORIGINAL_COMMAND', 'status')
    monkeypatch.setenv('PYTHONPATH', '/synthetic/untrusted')

    def launch(executable, argv, environment):
        assert executable == '/usr/bin/sudo'
        assert argv == ['sudo', '-n', '--', ops.INSTALLED, 'status']
        assert 'PYTHONPATH' not in environment
        raise SystemExit(0)

    monkeypatch.setattr(ops.os, 'execve', launch)
    with pytest.raises(SystemExit) as result:
        ops.main()
    assert result.value.code == 0


def test_drive_status_redacts_values_and_reprocess_preserves_retry_time(tmp_path):
    db_path = tmp_path / 'synthetic.sqlite3'
    data = {'source': 'synthetic', 'accepted': {'recognition_version': 5, 'pdf_path': 'synthetic-private-value'},
            'failure_code': 'rate_limited', 'retry_at': '2031-02-04T06:00:00+00:00', 'failures': 2}
    with sqlite3.connect(db_path) as connection:
        connection.execute('CREATE TABLE drive_sync_state(id INTEGER PRIMARY KEY, data TEXT)')
        connection.execute('INSERT INTO drive_sync_state VALUES(1,?)', (json.dumps(data),))

    def command(operation):
        return subprocess.check_output([sys.executable, '-I', '-c', ops.SQLITE_ACTION, str(db_path), operation], text=True)

    assert json.loads(command('status')) == {'parser_version': 5, 'failure_code': 'rate_limited', 'failures': 2,
                                             'retry_at': '2031-02-04T06:00:00+00:00'}
    command('reprocess')
    command('reprocess')
    with sqlite3.connect(db_path) as connection:
        rows = connection.execute('SELECT id,data FROM drive_sync_state ORDER BY id').fetchall()
    assert [(1, json.dumps(data)), (2, '1')] == rows
