#!/bin/bash
# Root-owned activation policy. Only verified artifacts, never uploaded scripts.
set -euo pipefail
umask 077
[[ $EUID == 0 && $# == 5 && $1 =~ ^[0-9a-f]{40}$ && $2 =~ ^[0-9a-f]{64}$ && $4 =~ ^[0-9a-f]{64}$ ]]
rev=$1 worker_hash=$2 worker_tar=$3 image_hash=$4 image_tar=$5
base=/opt/schedule/runtime
ops=$base/ops
data=$base/data
releases=$base/worker-releases
backups=$base/worker-auto-backups
unit=schedule-drive.service
as_worker=(setpriv --reuid=10001 --regid=10001 --clear-groups)
exec 8> "$ops/drive-activation.lock"; flock -xn 8
[[ ! -e "$ops/.schedule-app-activation" && ! -L "$ops/.schedule-app-activation" ]]
[[ -L "$releases/current" ]]
old_worker=$(readlink -- "$releases/current")
docker_local=(docker --host unix:///var/run/docker.sock)
compose=("${docker_local[@]}" compose --project-name schedule --profile bot
         --env-file "$ops/production.env" --env-file "$ops/telegram.env"
         -f "$ops/compose.yaml" -f "$ops/compose.production.yaml" -f "$ops/compose.edge.yaml"
         -f "$ops/compose.mini.yaml" -f "$ops/compose.telegram-transport.yaml")
for name in "$ops/production.env" "$ops/telegram.env"; do
    [[ -f "$name" && ! -L "$name" && $(stat -c '%u %a' "$name") == '0 600' ]]
done
old_image=$("${docker_local[@]}" inspect --format '{{.Image}}' schedule-schedule-1)
[[ "$old_image" =~ ^sha256:[0-9a-f]{64}$ ]]
[[ $("${docker_local[@]}" inspect --format '{{.Image}}' schedule-bot-1) == "$old_image" ]]
relay=$("${docker_local[@]}" inspect --format '{{.Id}} {{.State.Running}} {{.State.StartedAt}}' schedule-telegram-relay-1)
[[ "$relay" == *' true '* ]]
for active in "$unit" schedule-telegram.socket schedule-backup.timer; do
    systemctl is-active --quiet "$active"
done

ready=$(mktemp -d "$releases/.incoming.XXXXXXXX")
marker=$ops/.schedule-app-activation
cutover=0
committed=0
new_image=''
publication=''
api() { curl --noproxy '*' -fsS --connect-timeout 2 --max-time 4 -o /dev/null "http://127.0.0.1:8765$1"; }
probe_routes() {
    local route code expected
    for spec in "/api/public/calendar $publication" '/mini/ 200' '/api/owner/calendar 401'; do
        read -r route expected <<< "$spec"
        code=$(curl --noproxy '*' -sS --connect-timeout 4 --max-time 7 -o /dev/null -w '%{http_code}' "https://verairvin.com/schedule$route")
        [[ "$code" == "$expected" ]] || return 1
    done
    return 0
}
ready_web() {
    for _ in {1..30}; do if api /readyz 2>/dev/null; then return 0; fi; sleep 1; done
    return 1
}
cleanup() {
    local code=$?
    trap - EXIT
    if [[ $cutover == 1 && $committed == 0 ]]; then
        set +e
        systemctl stop "$unit"
        if [[ $(readlink -- "$releases/current") != "$old_worker" ]]; then
            ln -sT -- "$old_worker" "$ready/rollback" && mv -Tf -- "$ready/rollback" "$releases/current"
        fi
        if [[ $(readlink -- "$releases/current") == "$old_worker" ]] &&
            SCHEDULE_IMAGE="$old_image" "${compose[@]}" up -d --no-deps --no-build schedule bot >/dev/null 2>&1 &&
            systemctl start "$unit" && ready_web && probe_routes; then
            rm -f -- "$marker"
            echo 'Schedule rollout failed; previous image and worker restored. Live SQLite was not overwritten.' >&2
        else
            echo 'Schedule rollback could not be verified; reconciliation marker retained.' >&2
        fi
    fi
    rm -rf -- "$ready"
    exit "$code"
}
trap cleanup EXIT
trap 'exit 1' INT TERM
chmod 0755 "$ready"
printf '%s  %s\n%s  %s\n' "$worker_hash" "$worker_tar" "$image_hash" "$image_tar" | sha256sum --status -c -
[[ $(tar -xOzf "$worker_tar" REVISION) == "$rev" ]]
# `docker load` may replace all named tags in an archive. Permit exactly one Schedule tag.
python3 - "$image_tar" "$rev" <<'PY'
import json,sys,tarfile
with tarfile.open(sys.argv[1], 'r:') as image:
    manifest=image.getmember('manifest.json')
    if not manifest.isreg() or manifest.size>65536: raise SystemExit(1)
    record,=json.load(image.extractfile(manifest))
    if record.get('RepoTags')!=['schedule:'+sys.argv[2]]: raise SystemExit(1)
PY
"${docker_local[@]}" image load -i "$image_tar" >/dev/null 2>&1
new_image=$("${docker_local[@]}" image inspect --format '{{.Id}} {{index .Config.Labels "org.opencontainers.image.revision"}}' "schedule:$rev")
read -r new_image image_rev extra <<< "$new_image"
[[ "$new_image" =~ ^sha256:[0-9a-f]{64}$ && "$image_rev" == "$rev" && -z "$extra" ]]
if [[ "$old_worker" != "$rev" ]]; then
    [[ ! -e "$releases/$rev" && ! -L "$releases/$rev" ]]
    install -d -o 10001 -g 10001 -m 0700 "$ready/release"
    "${as_worker[@]}" tar --extract --gzip --file=- --no-same-owner --no-same-permissions -C "$ready/release" worker backend < "$worker_tar" >/dev/null 2>&1
    chown -hR root:root "$ready/release"
    chmod -R u+rwX,go+rX,go-w "$ready/release"
    ln -sT release "$ready/current"
    "${as_worker[@]}" python3 "$ops/check-worker-host.py" "$ready" "$data" "$base/drive-state"
    "${as_worker[@]}" "$ready/release/worker/bin/drive-worker" --help >/dev/null
fi
SCHEDULE_IMAGE="$new_image" "${compose[@]}" config --quiet >/dev/null 2>&1
SCHEDULE_IMAGE="$new_image" "${compose[@]}" run --rm --no-deps -T bot python -m app.run_owner_bot --check-config >/dev/null 2>&1
install -d -o 10001 -g 10001 -m 0700 "$backups" "$ready/migration"
backup() { "${as_worker[@]}" python3 "$ops/sqlite-backup.py" "$@"; }
backup_name=$(backup backup --database "$data/schedule.sqlite3" --directory "$backups" --kind daily --keep-days 14)
[[ "$backup_name" =~ ^schedule-daily-[0-9]{8}T[0-9]{12}Z-[0-9a-f]{32}\.sqlite3$ ]]
backup check --database "$backups/$backup_name"
schema=$(backup schema --database "$backups/$backup_name")
backup restore --backup "$backups/$backup_name" --target "$ready/migration/schedule.sqlite3"
# Refuse automatic irreversible migrations: validate startup migration on an isolated copy first.
"${docker_local[@]}" run --rm --network none --read-only --user 10001:10001 --cap-drop ALL \
    --security-opt no-new-privileges --mount "type=bind,src=$ready/migration,dst=/app/data" \
    --entrypoint python "$new_image" -c 'from pathlib import Path; from app.migration import upgrade_database; upgrade_database(Path("/app/data/schedule.sqlite3"))' >/dev/null 2>&1
if [[ $(backup schema --database "$ready/migration/schedule.sqlite3") != "$schema" || $(backup schema --database "$data/schedule.sqlite3") != "$schema" ]]; then
    echo 'Automated activation refused a schema change; review the migration separately.' >&2
    exit 1
fi
publication=$(curl --noproxy '*' -sS --connect-timeout 3 --max-time 5 -o /dev/null -w '%{http_code}' 'http://127.0.0.1:8765/schedule/api/public/calendar')
[[ "$publication" == 200 || "$publication" == 503 ]]
probe_routes
# The persistent marker is deliberately retained across process/host interruption.
( set -o noclobber; printf '%s\n' "$rev" > "$marker" )
sync -f "$marker"
cutover=1
systemctl stop "$unit"
if [[ "$old_worker" != "$rev" ]]; then
    mv -T -- "$ready/release" "$releases/$rev"
    : > "$releases/$rev/.auto-managed"
    ln -sT "$rev" "$ready/promotion"
    mv -Tf -- "$ready/promotion" "$releases/current"
fi
SCHEDULE_IMAGE="$new_image" "${compose[@]}" up -d --no-deps --no-build schedule >/dev/null 2>&1
ready_web
probe_routes
SCHEDULE_IMAGE="$new_image" "${compose[@]}" up -d --no-deps --no-build bot >/dev/null 2>&1
"${docker_local[@]}" exec schedule-bot-1 python -c $'from urllib.request import ProxyHandler, build_opener\nfrom app.run_owner_bot import BotConfig\ntry:\n    cfg=BotConfig.from_env()\n    with build_opener(ProxyHandler({})).open("https://api.telegram.org/bot"+cfg.token+"/getMe",timeout=12) as result:\n        assert result.status==200\nexcept Exception:\n    raise SystemExit(1) from None' >/dev/null 2>&1
systemctl start "$unit"
systemctl is-active --quiet "$unit"
[[ $("${docker_local[@]}" inspect --format '{{.Image}} {{.State.Running}}' schedule-bot-1) == "$new_image true" ]]
[[ $("${docker_local[@]}" inspect --format '{{.Id}} {{.State.Running}} {{.State.StartedAt}}' schedule-telegram-relay-1) == "$relay" ]]
python3 - "$ops/production.env" "$new_image" <<'PY'
import os,sys,tempfile
from pathlib import Path
path=Path(sys.argv[1]); lines=path.read_text().splitlines(keepends=True)
indices=[i for i,line in enumerate(lines) if line.startswith('SCHEDULE_IMAGE=')]
if len(indices)!=1: raise SystemExit(1)
lines[indices[0]]='SCHEDULE_IMAGE='+sys.argv[2]+'\n'
fd, tmp=tempfile.mkstemp(prefix='.production-env-',dir=path.parent)
try:
    with os.fdopen(fd,'w') as stream:
        stream.writelines(lines); stream.flush(); os.fsync(stream.fileno())
    os.replace(tmp,path)
finally:
    Path(tmp).unlink(missing_ok=True)
PY
committed=1
rm -- "$marker"
# Remove only worker directories created by automation, keeping the previous and current revisions.
for prior in "$releases"/*; do
    [[ "${prior##*/}" =~ ^[0-9a-f]{40}$ && -d "$prior" && ! -L "$prior" && -f "$prior/.auto-managed" ]] || continue
    [[ "$prior" == "$releases/$rev" || "$prior" == "$releases/$old_worker" ]] || rm -rf -- "$prior"
done
printf 'Schedule release activated: %s. Web, Mini App and authenticated Telegram API checked.\n' "$rev"
