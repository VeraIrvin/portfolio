# Schedule

Single-owner availability calendar. `/schedule/` shows published busy intervals in Moscow time. Until a calendar is initialized and explicitly published, it shows `Schedule unavailable`. See [ROADMAP.md](ROADMAP.md) for owner workflows and imports.

## Local launch

With Docker and the Compose plugin, from the repository root:

```sh
docker compose -f infra/compose.yaml -p schedule up --build
```

With rootless Podman use `podman-compose -f "$PWD/infra/compose.yaml" -p schedule up --build`. Open <http://127.0.0.1:8765/schedule/>. The `/schedule` URL redirects there. Data lives on a named volume; don't use `down --volumes` on an instance whose data you want to keep. Set `SCHEDULE_PORT` to choose another host port.

Without containers, install Python 3.14, Node 24 LTS/npm, `uv` and Make, then run `make run`. It installs locked dependencies, builds the frontend, migrates local SQLite, and starts the app on loopback. Native state defaults to `data/schedule.sqlite3`; override it with `SCHEDULE_DB_PATH` pointing to an absolute path. No Telegram, Google or AI credentials are needed.

`/healthz` checks the HTTP process; `/readyz` requires the current schema and a readable database. Both are local endpoints, not production public routes.

## Calendar data

For a synthetic local demo, use a fresh temporary database in both terminals. In the first terminal:

```sh
export SCHEDULE_DB_PATH="$(mktemp -d)/demo.sqlite3"
printf 'Copy this SCHEDULE_DB_PATH to the second terminal: %s\n' "$SCHEDULE_DB_PATH"
make run
```

In the second terminal, set the same `SCHEDULE_DB_PATH`, then run:

```sh
uv run --directory backend python -m app.calendar_admin init examples/calendar.synthetic.json
uv run --directory backend python -m app.calendar_admin publish
```

Open `/schedule/` on the local listener. `calendar_admin pause` hides the schedule immediately; `status` reports publication and warns if a year in the horizon lacks verified production-calendar data.

For private setup, use the same commands with an absolute path to the owner JSON stored under the ignored `private-input/` directory, and skip `publish` until ready. `init` is a one-time transaction, not a way to overwrite an existing calendar. For Compose, pass the private file through stdin (`docker compose -f infra/compose.yaml -p schedule exec -T schedule python -m app.calendar_admin init - < private-input/calendar-owner.json`) instead of adding it to the image. No runtime configuration goes into Git.

The [owner data guide](docs/CALENDAR.md) describes the input and offline production-calendar updates.

## Private Telegram bot

The web app starts without Telegram credentials. The separate `bot` Compose profile is opt-in. See [owner bot setup](docs/OWNER_BOT.md) for private local configuration, commands, summaries, and an offline configuration check.

## Goodnotes sync

The local worker imports a PDF manually or polls an existing read-only Drive remote through the host's rclone. See [Goodnotes setup](docs/GOODNOTES_SETUP.md) and [production activation](docs/DEPLOYMENT.md). No WebDAV endpoint or automatic public calendar publication is enabled by the worker.

## Checks

```sh
make frontend-deps
(cd frontend && npx --no-install playwright install chromium)
make check
bash infra/smoke-container.sh
bash infra/smoke-caddy.sh   # local Caddy binary and built frontend required
```

`make check` runs the Git path guard, Ruff, pytest, TypeScript, Vitest, Vite build and a Chromium smoke using a temporary SQLite database. Install Playwright's system dependencies if missing (`playwright install --with-deps chromium`). Use `CONTAINER_ENGINE=podman bash infra/smoke-container.sh` for the container smoke with a separate project, port and volume. Override smoke ports with `SCHEDULE_TEST_PORT` and `SCHEDULE_CONTAINER_TEST_PORT` if needed.

Do not copy the planner, private rules or secrets into source or fixtures. See [SPEC.md](SPEC.md), [AGENTS.md](AGENTS.md), and [verification status](docs/STATUS.md).

For approval-gated release delivery, activation, rollback and restore, see [Deployment](docs/DEPLOYMENT.md). For privacy boundaries and routine owner actions, see [Security](docs/SECURITY.md) and [the owner runbook](docs/RUNBOOK.md).