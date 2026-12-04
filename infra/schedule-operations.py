#!/usr/bin/python3 -I
"""Forced SSH command and narrowly scoped sudo entry point for Schedule."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

INSTALLED = '/usr/local/libexec/schedule-operations'
BASE = Path('/opt/schedule/runtime')
WORKER = 'schedule-drive.service'
PROMOTER = 'schedule-worker-promote.service'
OPERATIONS = frozenset({'status', 'restart-drive', 'reprocess', 'deploy-queued'})
REVISION = re.compile('[0-9a-f]{40}')
RUN_AS_SCHEDULE = ['/usr/bin/setpriv', '--reuid=10001', '--regid=10001', '--clear-groups']
SQLITE_ACTION = '''
import datetime,json,re,sqlite3,sys
from pathlib import Path
path=Path(sys.argv[1]); operation=sys.argv[2]
uri=path.as_uri()+'?mode='+('rw' if operation=='reprocess' else 'ro')
with sqlite3.connect(uri,uri=True,timeout=5) as conn:
    if operation=='reprocess': conn.execute('BEGIN IMMEDIATE')
    row=conn.execute('SELECT data FROM drive_sync_state WHERE id=1').fetchone()
    state=json.loads(row[0]) if row else {}
    if operation=='reprocess':
        if not state.get('source'): raise SystemExit(1)
        conn.execute("INSERT INTO drive_sync_state(id,data) VALUES(2,'1') ON CONFLICT DO NOTHING")
        print('Reprocess queued; the Drive retry schedule is unchanged.')
    else:
        report={}
        for name in ('last_success','failure_since','retry_at'):
            value=state.get(name)
            if isinstance(value,str):
                try: report[name]=datetime.datetime.fromisoformat(value).isoformat()
                except ValueError: pass
        failure=state.get('failure_code')
        if isinstance(failure,str) and re.fullmatch('[a-z_]{1,48}',failure): report['failure_code']=failure
        count=state.get('failures')
        if type(count) is int: report['failures']=count
        parser=state.get('accepted',{}).get('recognition_version')
        if type(parser) is int: report['parser_version']=parser
        print(json.dumps(report,sort_keys=True))
'''


def run(command, *, timeout=10):
    return subprocess.run(command, env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'}, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=timeout, text=True).stdout.strip()


def database(operation):
    return run([*RUN_AS_SCHEDULE, '/usr/bin/python3', '-I', '-c', SQLITE_ACTION,
                str(BASE / 'data/schedule.sqlite3'), operation])


def status():
    ledger = BASE / 'ops/worker-auto-state/state.json'
    data = json.loads(ledger.read_text()) if ledger.is_file() else {}
    worker = os.readlink(BASE / 'worker-releases/current')
    result = {'drive': json.loads(database('status'))}
    if REVISION.fullmatch(worker):
        result['worker_revision'] = worker
    revision, phase = data.get('revision'), data.get('status')
    if isinstance(revision, str) and REVISION.fullmatch(revision) and phase in ('pending', 'completed', 'failed'):
        result['release'] = {'revision': revision, 'status': phase}
    for unit in (WORKER, 'schedule-worker-promote.timer'):
        value = run(['/usr/bin/systemctl', 'show', '-p', 'ActiveState', '--value', unit])
        if value in ('active', 'inactive', 'activating', 'deactivating', 'failed', 'reloading'):
            result[unit] = value
    print(json.dumps(result, sort_keys=True))


def privileged(operation):
    if operation == 'status':
        status()
    elif operation == 'reprocess':
        print(database(operation))
    elif operation == 'restart-drive':
        run(['/usr/bin/systemctl', 'restart', WORKER], timeout=100)
        print('Schedule Drive worker restarted.')
    elif operation == 'deploy-queued':
        run(['/usr/bin/systemctl', 'start', '--no-block', PROMOTER])
        print('Schedule signature verification and activation queued.')


def main():
    if os.geteuid() != 0:
        operation = os.environ.get('SSH_ORIGINAL_COMMAND', '')
        if len(sys.argv) == 1 and operation in OPERATIONS:
            os.execve('/usr/bin/sudo', ['sudo', '-n', '--', INSTALLED, operation],
                      {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'})
        print('Allowed Schedule operations: status, restart-drive, reprocess, deploy-queued.', file=sys.stderr)
        return 2
    if len(sys.argv) != 2 or sys.argv[1] not in OPERATIONS:
        return 2
    try:
        privileged(sys.argv[1])
    except (OSError, ValueError, subprocess.SubprocessError):
        print('Schedule operation failed; no private details logged.', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
