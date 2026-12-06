#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
root=$PWD
engine=${CONTAINER_ENGINE:-docker}
case "$engine" in
  docker) engine_command_line=(docker --host unix:///var/run/docker.sock); compose_command=("${engine_command_line[@]}" compose) ;;
  podman) engine_command_line=(podman); compose_command=(podman-compose) ;;
  *) printf 'Use docker or podman as CONTAINER_ENGINE\n' >&2; exit 2 ;;
esac
project="schedule-smoke-$$-$RANDOM"
image=${SCHEDULE_SMOKE_IMAGE:-$project:synthetic}
port=${SCHEDULE_CONTAINER_TEST_PORT:-18766}
[[ "$port" =~ ^[0-9]{1,5}$ && "$image" =~ ^[a-zA-Z0-9][a-zA-Z0-9._/:@-]*$ ]] || exit 2
(( 10#$port >= 1 && 10#$port <= 65535 )) || exit 2
work=$(mktemp -d)
token=1:synthetic-offline-schedule-container
base="http://127.0.0.1:$port"
# Empty interpolation input and an isolated project prevent implicit .env, override,
# profile, credential and pre-existing volume use. No bot or network client runs.
: > "$work/empty.env"
mkdir "$work/docker"
printf '{}\n' > "$work/auth.json"
isolated() {
  env -i PATH="$PATH" HOME="$HOME" XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-}" \
    DOCKER_CONFIG="$work/docker" REGISTRY_AUTH_FILE="$work/auth.json" "$@"
}
compose() {
  isolated "${compose_command[@]}" --env-file "$work/empty.env" -f "$work/compose.yaml" -p "$project" "$@"
}
engine_command() {
  isolated "${engine_command_line[@]}" "$@"
}
cleanup() {
  status=$?
  if (( status != 0 )); then compose logs || true; fi
  compose down --volumes || true
  if [[ -z "${SCHEDULE_SMOKE_IMAGE:-}" ]]; then engine_command image rm "$image" >/dev/null || true; fi
  rm -rf "$work"
}
trap cleanup EXIT
cat > "$work/compose.yaml" <<YAML
services:
  schedule:
    image: "$image"
    pull_policy: never
    ports: ["127.0.0.1:$port:8765"]
    environment:
      SCHEDULE_DB_PATH: /app/data/schedule.sqlite3
      SCHEDULE_MEETING_MIN_MINUTES: "5"
    volumes: ["synthetic-data:/app/data"]
    read_only: true
    tmpfs: ["/tmp:rw,noexec,nosuid,nodev,size=320m,mode=1777"]
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
volumes:
  synthetic-data:
YAML
wait_ready() {
  for ((attempt=0; attempt<30; attempt++)); do
    if curl --noproxy '*' --max-time 2 -fs "$base/readyz" >/dev/null; then return; fi
    sleep 1
  done
  printf 'Schedule container did not become ready\n' >&2
  return 1
}
if [[ -z "${SCHEDULE_SMOKE_IMAGE:-}" ]]; then
  engine_command build -t "$image" "$root"
fi
compose up -d
wait_ready
curl --noproxy '*' -fs "$base/healthz" >/dev/null
curl --noproxy '*' -fs "$base/schedule/" | grep -q '<title>Schedule</title>'
test "$(curl --noproxy '*' -fs "$base/schedule/mini/")" = 'Telegram Mini App is no longer available.'
api="$base/schedule/api/public/calendar"
test "$(curl --noproxy '*' -s -o /dev/null -w '%{http_code}' "$api")" = 503
compose exec -T schedule python -m app.calendar_admin init - < backend/examples/calendar.synthetic.json
for route in calendar requests pending sync-status; do
  test "$(curl --noproxy '*' -s -o /dev/null -w '%{http_code}' "$base/schedule/api/owner/$route")" = 401
done
compose exec -T schedule env \
  OWNER_TELEGRAM_ID=42 TELEGRAM_BOT_TOKEN="$token" SCHEDULE_PUBLIC_URL=https://example.com/schedule/ \
  python -m app.run_owner_bot --check-config
compose exec -T schedule python -m app.calendar_admin publish
compose up -d --force-recreate
wait_ready
curl --noproxy '*' -fs "$api" | python3 -c '
import json, sys
data = json.load(sys.stdin)
assert data["timezone"] == "Europe/Moscow"
assert data["busy"] and all(item["label"] == "Busy" for item in data["busy"])
assert all(set(item) == {"label", "color", "start", "end"} for item in data["busy"])
'
compose exec -T schedule python -m app.calendar_admin pause
test "$(curl --noproxy '*' -s -o /dev/null -w '%{http_code}' "$api")" = 503
printf 'Container smoke passed: routes, Mini App retirement, migrations, public calendar, persistent SQLite volume and offline bot configuration\n'
