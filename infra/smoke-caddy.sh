#!/usr/bin/env bash
# Disposable localhost-only Caddy + native Schedule with synthetic calendar data.
set -euo pipefail
cd "$(dirname "$0")/.."
root=$PWD
caddy=$(command -v "${CADDY_BIN:-caddy}")
uv=$(command -v "${UV:-uv}")
test -f frontend/dist/index.html
umask 077
work=$(mktemp -d)
app_pid= caddy_pid=
cleanup() {
  local status=$?
  if [[ -n "$caddy_pid" ]]; then kill "$caddy_pid" 2>/dev/null || :; wait "$caddy_pid" 2>/dev/null || :; fi
  if [[ -n "$app_pid" ]]; then kill "$app_pid" 2>/dev/null || :; wait "$app_pid" 2>/dev/null || :; fi
  if (( status != 0 )); then cat "$work"/*.log >&2; fi
  rm -rf "$work"
}
trap cleanup EXIT

read -r upstream public admin < <(python3 - <<'PY'
import socket
with socket.socket() as upstream, socket.socket() as public, socket.socket() as admin:
    for sock in (upstream, public, admin):
        sock.bind(("127.0.0.1", 0))
    print(*(sock.getsockname()[1] for sock in (upstream, public, admin)))
PY
)
origin="http://127.0.0.1:$public"
runtime=(env -i "PATH=$PATH" "HOME=$work" "XDG_CONFIG_HOME=$work" "XDG_DATA_HOME=$work")
app=("${runtime[@]}" "SCHEDULE_HOST=127.0.0.1" "SCHEDULE_PORT=$upstream" "SCHEDULE_DB_PATH=$work/synthetic.sqlite3"
     "$uv" run --offline --locked --no-sync --directory backend python -m)
proxy=("${runtime[@]}" "$caddy")
smoke=(python3 infra/smoke-routes.py --origin "$origin")

"${app[@]}" app.serve > "$work/app.log" 2>&1 & app_pid=$!
mkdir "$work/proxy"
cat > "$work/proxy/site" <<'EOF'
@existingHome path /
handle @existingHome {
  respond "Synthetic existing site" 200
}
handle /assets/images/favicon.png {
  respond "Synthetic existing favicon" 200
}
handle {
  respond "Synthetic existing site: not found" 404
}
EOF
render() {
  cat > "$work/proxy/Caddyfile" <<EOF
{
  admin 127.0.0.1:$admin
  auto_https off
}
http://127.0.0.1:$public {
  import site
  $1
}
EOF
}
wait_for() {
  for ((attempt=0; attempt<80; attempt++)); do
    if curl --noproxy '*' --max-time 1 -fs "$1" >/dev/null 2>&1; then return; fi
    sleep 0.1
  done
  printf 'Isolated smoke service did not start\n' >&2
  return 1
}
render ''
"${proxy[@]}" run --config "$work/proxy/Caddyfile" --adapter caddyfile > "$work/caddy.log" 2>&1 & caddy_pid=$!
wait_for "$origin/"
wait_for "http://127.0.0.1:$upstream/readyz"
"${smoke[@]}" --capture-baseline "$work/site.json"
"${smoke[@]}" --check-baseline "$work/site.json"
sed "s/@SCHEDULE_PORT@/$upstream/g" "$root/infra/Caddyfile.schedule.in" > "$work/proxy/schedule"
render 'import schedule'
"${proxy[@]}" validate --config "$work/proxy/Caddyfile" --adapter caddyfile
"${proxy[@]}" reload --address "127.0.0.1:$admin" --config "$work/proxy/Caddyfile" --adapter caddyfile
test "$(curl --noproxy '*' -fs "$origin/assets/images/favicon.png")" = 'Synthetic existing favicon'
"${smoke[@]}" --baseline "$work/site.json" --publication paused
"${app[@]}" app.calendar_admin init - < backend/examples/calendar.synthetic.json
"${app[@]}" app.calendar_admin publish
"${smoke[@]}" --baseline "$work/site.json" --publication published
"${app[@]}" app.calendar_admin pause
"${smoke[@]}" --baseline "$work/site.json" --publication paused

# Negative control: a broad matcher shadows /schedulefoo and must fail closed.
printf '\n@badPrefix path /schedulefoo\nhandle @badPrefix {\n  respond "Synthetic misroute" 200\n}\n' >> "$work/proxy/schedule"
"${proxy[@]}" reload --address "127.0.0.1:$admin" --config "$work/proxy/Caddyfile" --adapter caddyfile
if "${smoke[@]}" --baseline "$work/site.json" > "$work/negative.log" 2>&1; then
  printf 'Smoke accepted a changed existing route\n' >&2
  exit 1
fi
grep -q 'existing-site baseline changed' "$work/negative.log"
printf 'Local Caddy smoke passed: baseline, mount, assets, private denial, paused/published API and misroute detection\n'
