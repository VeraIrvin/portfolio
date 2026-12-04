import hashlib
import io
import json
import os
import subprocess
import tarfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / 'infra/activate-app.sh'
REV = 'a' * 40
OLD, NEW = 'sha256:' + '3' * 64, 'sha256:' + '4' * 64


@pytest.mark.parametrize('case', ['healthy', 'telegram_failure', 'migration_change', 'foreign_image'])
def test_scope_and_rollback_of_application_release(tmp_path, case):
    runtime = tmp_path / 'runtime'
    ops, releases = runtime / 'ops', runtime / 'worker-releases'
    bin_dir = tmp_path / 'bin'
    for path in (ops, releases / 'previous', bin_dir):
        path.mkdir(parents=True, exist_ok=True)
    (releases / 'current').symlink_to('previous')
    for filename, text in [('production.env', f'SCHEDULE_IMAGE={OLD}\n'), ('telegram.env', '')]:
        file = ops / filename
        file.write_text(text)
        file.chmod(0o600)
    (ops / 'check-worker-host.py').write_text('pass\n')
    (ops / 'sqlite-backup.py').write_text('''
import os,sys
if sys.argv[1]=='backup':
    print('schedule-daily-20310101T000000000000Z-00000000000000000000000000000000.sqlite3')
elif sys.argv[1]=='schema':
    print('changed' if os.environ['CASE']=='migration_change' and '/migration/' in sys.argv[-1] else 'same')
''')
    commands = r'''#!/bin/bash
set -eu
args=" $* "
case ${0##*/} in
  systemctl) echo "${1:-}:${2:-}" >> "$TRACE";;
  setpriv) shift 3; exec "$@";;
  stat) /usr/bin/stat "$@" | awk '{print "0",$2}';;
  chown) :;;
  install) out=(); while (($#)); do case "$1" in -o|-g) shift 2;; *) out+=("$1"); shift;; esac; done; exec /usr/bin/install "${out[@]}";;
  curl) case "$*" in */api/owner/calendar) printf 401;; *) printf 200;; esac;;
  docker)
    case "$args" in
      *' image inspect '*) echo "$NEW $REV";;
      *' image load '*) echo 'image-load' >> "$TRACE";;
      *' inspect '*schedule-telegram-relay-1*) echo 'relay true original';;
      *' inspect '*State.Running*schedule-bot-1*) echo "$NEW true";;
      *' inspect '*) echo "$OLD";;
      *' up -d '*) echo "up:$SCHEDULE_IMAGE:${*: -1}" >> "$TRACE";;
      *' exec schedule-bot-1 '*) [[ $CASE != telegram_failure ]];;
      *) :;;
    esac;;
esac
'''
    for name in ('systemctl', 'docker', 'curl', 'setpriv', 'chown', 'install', 'stat'):
        file = bin_dir / name
        file.write_text(commands)
        file.chmod(0o700)
    worker, image = tmp_path / 'worker.tar.gz', tmp_path / 'image.tar'

    def add(tar, name, data=b'', mode=0o644):
        entry = tarfile.TarInfo(name)
        entry.size, entry.mode = len(data), mode
        tar.addfile(entry, io.BytesIO(data))

    with tarfile.open(worker, 'w:gz') as tar:
        for dirname in ('worker', 'backend'):
            directory = tarfile.TarInfo(dirname)
            directory.type = tarfile.DIRTYPE
            directory.mode = 0o755
            tar.addfile(directory)
        add(tar, 'REVISION', (REV + '\n').encode())
        add(tar, 'worker/bin/drive-worker', b'#!/bin/sh\nexit 0\n', 0o755)
        add(tar, 'backend/demo.py')
    tag = 'other:stable' if case == 'foreign_image' else f'schedule:{REV}'
    with tarfile.open(image, 'w') as tar:
        add(tar, 'manifest.json', json.dumps([{'RepoTags': [tag]}]).encode())
    trace = tmp_path / 'trace'
    trace.touch()
    script = SCRIPT.read_text().replace('base=/opt/schedule/runtime', f'base={runtime}').replace('$EUID == 0', '1 == 1')
    result = subprocess.run(
        ['bash', '-c', script, 'test', REV, hashlib.sha256(worker.read_bytes()).hexdigest(), str(worker),
         hashlib.sha256(image.read_bytes()).hexdigest(), str(image)],
        env=dict(os.environ, PATH=f'{bin_dir}:{os.environ["PATH"]}', OLD=OLD, NEW=NEW, REV=REV, CASE=case, TRACE=str(trace)),
        capture_output=True, timeout=12, check=False,
    )
    assert (result.returncode == 0) is (case == 'healthy'), result.stderr
    assert os.readlink(releases / 'current') == (REV if case == 'healthy' else 'previous')
    assert (ops / 'production.env').read_text() == f'SCHEDULE_IMAGE={NEW if case == "healthy" else OLD}\n'
    actions = [line for line in trace.read_text().splitlines() if line.startswith(('up:', 'stop:', 'start:'))]
    if case == 'healthy':
        assert actions == ['stop:schedule-drive.service', f'up:{NEW}:schedule', f'up:{NEW}:bot', 'start:schedule-drive.service']
    elif case == 'telegram_failure':
        assert actions == ['stop:schedule-drive.service', f'up:{NEW}:schedule', f'up:{NEW}:bot',
                           'stop:schedule-drive.service', f'up:{OLD}:bot', 'start:schedule-drive.service']
    else:
        assert not actions
    if case == 'foreign_image':
        assert 'image-load' not in trace.read_text()
    assert not (ops / '.schedule-app-activation').exists(), result.stderr
