#!/bin/bash
# Installed by an administrator. The caller verifies the signed CI manifest.
set -euo pipefail
umask 077
[[ $EUID == 0 && $# == 3 && $1 =~ ^[0-9a-f]{40}$ && $2 =~ ^[0-9a-f]{64}$ ]]
revision=$1; digest=$2; archive=$3
base=/opt/schedule/runtime
ops=$base/ops
data=$base/data
releases=$base/worker-releases
backups=$base/worker-auto-backups
service=schedule-drive.service
as_worker=(setpriv --reuid=10001 --regid=10001 --clear-groups)
exec 8> "$ops/drive-activation.lock"; flock -xn 8
[[ -L "$releases/current" && -x "$releases/current/worker/bin/drive-worker" ]]
old=$(readlink -- "$releases/current")
if [[ "$old" == "$revision" ]]; then systemctl is-active --quiet "$service"; exit; fi
[[ ! -e "$releases/$revision" && ! -L "$releases/$revision" ]]
systemctl is-active --quiet "$service"
systemctl is-active --quiet schedule-backup.timer
snapshot_containers() {
    docker inspect --format '{{.Id}} {{.State.Running}} {{.State.StartedAt}}' schedule-schedule-1 schedule-bot-1 schedule-telegram-relay-1
}
containers=$(snapshot_containers)
[[ $(grep -c ' true ' <<< "$containers") == 3 ]]
printf '%s  %s\n' "$digest" "$archive" | sha256sum --status -c -
[[ $(tar -xOzf "$archive" REVISION) == "$revision" ]]
ready=$(mktemp -d "$releases/.incoming.XXXXXXXX")
cutover=0
success=0
cleanup() {
    if [[ $cutover == 1 && $success == 0 ]]; then
        systemctl stop "$service" || :
        if ln -sT -- "$old" "$ready/rollback" && mv -Tf -- "$ready/rollback" "$releases/current" && systemctl start "$service"; then
            echo 'Previous Drive worker restored. Live SQLite was not overwritten.' >&2
        else
            echo 'Drive worker rollback did not complete; operator action required.' >&2
        fi
    fi
    rm -rf -- "$ready"
}
trap cleanup EXIT
trap 'exit 1' INT TERM
chmod 0755 "$ready"
install -d -o 10001 -g 10001 -m 0700 "$ready/release"
"${as_worker[@]}" tar --extract --gzip --file=- --no-same-owner --no-same-permissions -C "$ready/release" worker backend < "$archive" >/dev/null 2>&1
chown -hR root:root "$ready/release"
chmod -R u+rwX,go+rX,go-w "$ready/release"
ln -sT release "$ready/current"
"${as_worker[@]}" python3 "$ops/check-worker-host.py" "$ready" "$data" "$base/drive-state"
"${as_worker[@]}" "$ready/release/worker/bin/drive-worker" --help >/dev/null
install -d -o 10001 -g 10001 -m 0700 "$backups"
name=$("${as_worker[@]}" python3 "$ops/sqlite-backup.py" backup --database "$data/schedule.sqlite3" --directory "$backups" --kind daily --keep-days 14)
[[ "$name" =~ ^schedule-daily-[0-9]{8}T[0-9]{12}Z-[0-9a-f]{32}\.sqlite3$ ]]
"${as_worker[@]}" python3 "$ops/sqlite-backup.py" check --database "$backups/$name"
publication=$("${as_worker[@]}" python3 - "$data/schedule.sqlite3" <<'PY'
import sqlite3,sys
from pathlib import Path
with sqlite3.connect(Path(sys.argv[1]).as_uri()+'?mode=ro', uri=True) as db:
    value,=db.execute('SELECT published FROM calendar_settings WHERE id=1').fetchone()
    assert value in (0,1)
    print(value)
PY
)
[[ "$publication" == 1 ]] && public_status=200 || public_status=503
mv -T -- "$ready/release" "$releases/$revision"
: > "$releases/$revision/.auto-managed"
ln -sT "$revision" "$ready/promotion"
cutover=1
systemctl stop "$service"
"${as_worker[@]}" python3 - "$data/schedule.sqlite3" <<'PY'
import sqlite3,sys
with sqlite3.connect(sys.argv[1],timeout=5) as db:
    assert db.execute('SELECT 1 FROM drive_sync_state WHERE id=1').fetchone()
    db.execute("INSERT INTO drive_sync_state(id,data) VALUES(2,'1') ON CONFLICT DO NOTHING")
PY
mv -Tf -- "$ready/promotion" "$releases/current"
systemctl start "$service"
report=''
for _ in $(seq 1 36); do
    systemctl is-active --quiet "$service"
    if report=$("${as_worker[@]}" python3 - "$data/schedule.sqlite3" "$publication" <<'PY'
import json,sqlite3,sys
from pathlib import Path
try:
    with sqlite3.connect(Path(sys.argv[1]).as_uri()+'?mode=ro', uri=True, timeout=1) as db:
        db.execute('BEGIN')
        assert db.execute('SELECT 1 FROM drive_sync_state WHERE id=2').fetchone() is None
        state=json.loads(db.execute('SELECT data FROM drive_sync_state WHERE id=1').fetchone()[0]); assert not state.get('failure_code')
        accepted=state['accepted']
        snap=db.execute('SELECT result FROM planner_snapshots WHERE sha256=? AND horizon_start=? AND horizon_end=?',
                        (accepted['sha256'],*accepted['horizon'])).fetchone()
        payload=json.loads(snap[0]); assert payload['recognition_input_version']==accepted['recognition_version']
        assert db.execute('SELECT published FROM calendar_settings WHERE id=1').fetchone()==(int(sys.argv[2]),)
        print(len(payload['cells']),len({c['month'] for c in payload['cells']}))
except (AssertionError, KeyError, TypeError, ValueError, sqlite3.Error):
    raise SystemExit(1) from None
PY
    ); then break; fi
    sleep 4
done
[[ "$report" =~ ^[0-9]+\ [0-9]+$ ]]
[[ $(snapshot_containers) == "$containers" ]]
for spec in "/api/public/calendar $public_status" '/mini/ 200' '/api/owner/calendar 401'; do
    read -r route expected <<< "$spec"
    status=$(curl --noproxy '*' --connect-timeout 4 --max-time 7 -sS -o /dev/null -w '%{http_code}' "http://127.0.0.1:8765/schedule$route")
    [[ $status == "$expected" ]]
done
success=1
printf 'Goodnotes worker activated; verified cell/month totals: %s. Web, Mini App and Telegram unchanged.\n' "$report"
# Only releases created by this activator participate in automatic retention.
old_absolute=$(realpath -m -- "$releases/$old")
[[ "$old" == /* ]] && old_absolute=$(realpath -m -- "$old")
for prior in "$releases"/*; do
    [[ "${prior##*/}" =~ ^[0-9a-f]{40}$ && -d "$prior" && ! -L "$prior" && -f "$prior/.auto-managed" ]] || continue
    [[ "$prior" == "$old_absolute" || "$prior" == "$releases/$revision" ]] || rm -rf -- "$prior"
done
