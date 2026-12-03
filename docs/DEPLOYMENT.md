# Schedule: production activation and recovery

Development, CI and production are separate environments. The private specification holds production coordinates and agreed paths. Do not connect, test a real integration or activate a release before the owner approves. Do not migrate, restart or reconfigure unrelated services.

## Release and restricted delivery

- CI tests an image tagged with the commit SHA and packages that exact image and the checked native worker on a default-branch push. CI does not contain real PDFs, runtime data, OAuth configuration or Telegram secrets. The release artifact is retained for seven days.
- To authorize delivery, protect the `production-upload` GitHub environment with reviewers, default-branch restrictions and no self-approval. Only then enable `SCHEDULE_PRODUCTION_UPLOAD_ENABLED`. A manual run requires the full revision and exact successful `Schedule CI` push run ID. `SCHEDULE_PRODUCTION_AUTO_UPLOAD`, if approved, still only delivers an artifact. Neither option activates a release.
- Set `SCHEDULE_UPLOAD_HOST`, `SCHEDULE_UPLOAD_PORT`, `SCHEDULE_UPLOAD_USER`, `SCHEDULE_UPLOAD_KEY` and independently verified `SCHEDULE_UPLOAD_KNOWN_HOSTS` in that protected environment. Use a separate SSH identity with `restrict`, the administrator-owned fixed command from `infra/receive-release.sh.in`, no interactive access, forwarding, sudo or Docker group, and a quota on its dedicated incoming directory. Do not reuse the development Git key or production administrator credentials.
- Compare the full revision and SHA-256 with the independently approved CI artifact before extraction. Extract as an unprivileged user in a new release directory. Keep accepted releases read-only to process and upload identities. Load only the approved image archive into the target Docker engine; record the local immutable image ID (`sha256:…`) and OCI revision. Install the reviewed `infra` operator scripts, templates and Compose files separately in one administrator-owned directory, updated only by the operator. Do not execute uploaded scripts as the administrator.

## One-time preparation, after approval

1. Confirm this is the intended host, Docker Compose supports `!override` (2.24.4+), UID/GID 10001 is available, and the chosen loopback port is free. If the UID is used by another service, stop and agree on a different identity. Create dedicated Schedule data, daily backup and separate predeploy directories outside each other's trees, all mode `0700` and owned by the Schedule identity. The trusted database utilities must be readable by the Schedule UID: opening SQLite in WAL mode may create sidecars, so even operator-triggered backup checks open the database as that non-root identity. Neither backup directory is mounted in the web or bot container.
2. Use a private `--env-file` from `infra/production.env.example` and a separate protected bot env file from `infra/bot.env.example`; the bot env path is needed even while the bot profile is off (the file can be empty). The base production config exposes only a loopback port and mounts Schedule data. The web root filesystem is read-only; its bounded `/tmp` tmpfs is required for PDF staging and retains no planner files across restarts. Do not print the rendered Compose configuration. Enable Mini App only explicitly: `--with-mini` adds the final `compose.mini.yaml` overlay, with host settings from `infra/mini.env.example`. Keep its separate non-symlink token file owned by UID 10001, mode `0600`; only web receives that read-only mount. The token must match the one used by the bot; the serving containers never receive rclone credentials.
3. Confirm where the existing site is served. Before changing its Caddy config, capture the baseline below and back up the existing config. Import only the reviewed `Caddyfile.schedule.in` fragment in its existing site block, substitute the same loopback port, run `caddy validate`, then use an approved graceful reload. Keep the existing site handlers and prefix; do not touch DNS, bind a second public proxy or expose `/healthz`, `/readyz`, or a worker endpoint. A first installation can briefly return 502 for **only** the new Schedule route until the release passes readiness.
4. Install the reviewed host worker [using the existing rclone connection](GOODNOTES_SETUP.md). Render `schedule-drive.service.in` with the approved paths, the native worker release behind the administrator-controlled `current` symlink and the isolated worker environment and state directory. Run `infra/check-worker-host.py` offline under the configured UID/GID. Leave the worker stopped until a live Drive read is approved. Never pass the original OAuth config into Docker or CI.

Capture the existing site's baseline from the trusted operator directory before modifying Caddy; `ORIGIN` is the HTTPS origin with no path:

```sh
python3 smoke-routes.py --origin "$ORIGIN" --capture-baseline "$BASELINE"
python3 smoke-routes.py --origin "$ORIGIN" --check-baseline "$BASELINE"
```

Keep the original baseline. The smoke checks `/`, `/schedulefoo`, `/healthz` and `/readyz` against it without recording response bodies or following redirects. For a changing homepage, add `--root-marker-file "$MARKER_FILE"` to capture, check and deploy; the protected local file contains one stable literal substring from the existing homepage. Investigate unrelated changes rather than capturing a new baseline just to pass a failed rollout.

## Activate or update one release

1. Record approved new and previous immutable image IDs and revisions, the publication state, and whether the bot and Mini App are already enabled. Leave publication paused for initial review. Stop only the Schedule Drive unit before an update and keep it stopped through the rollout. Keep both worker releases available.
2. Always use the same administrator-owned operator directory and the local Docker socket. The directory holds the project-wide lock and interruption marker; do not run the script from a different release directory to bypass it. From that directory, run the equivalent of:

```sh
bash deploy.sh --image "$IMAGE_ID" --revision "$REVISION" \
  --env-file "$PRODUCTION_ENV" --database "$DATA_DIR/schedule.sqlite3" \
  --backup-dir "$PREDEPLOY_DIR" --port "$LOOPBACK_PORT" \
  --origin "$ORIGIN" --baseline "$BASELINE" --publication paused --worker-quiesced
```

Use `--initial` only for an empty first installation and `--previous-image "$OLD_IMAGE_ID" --previous-revision "$OLD_REVISION"` for a controlled application rollback on an update. Use `--publication published` only if already published. Add `--with-bot` and `--with-mini` only when intentionally operating those configured components. The script validates the previous site, serializes activations, verifies a WAL-safe predeploy backup on updates, migrates, checks loopback readiness and checks canonical `/schedule`, built assets, public projection, private access denial and preservation of the old routes through Caddy. It does not configure Caddy, SSH or the host worker.

3. After successful activation, change the worker's `current` release only if that worker release was approved. Start only the Schedule Drive service after approval; inspect status and owner `/sync`. Do not enable the bot or Drive just to test deployment. Test one deliberate Goodnotes change end to end and open Mini App in the real Telegram client only in a separately authorized acceptance window. Before allowing public availability, ask the owner to check the private calendar and Busy view; use the local `app.calendar_admin publish` command in the Schedule container. Use `app.calendar_admin pause` for immediate temporary withdrawal.

## Daily copies and restore drill

Render `schedule-backup.service.in` and `schedule-backup.timer.in` with approved data, backup and administrator-owned ops paths. Only enable the timer on approval. The non-root service has no network access; it runs daily at 03:00 UTC plus jitter, including one catch-up after downtime. Check the timer/service status locally. SQLite **online backup** includes committed WAL data; copies are verified before atomic publication. Daily copies expire after 14 days; separately kept predeploy copies are never rotated automatically. Do not copy just the main live DB file. These copies do not protect against full VPS loss. No S3 is configured.

Before go-live and periodically after that, use a selected verified backup and an **empty, private test directory**; do not pass a live destination:

```sh
python3 sqlite-backup.py restore --backup "$BACKUP" --target "$TEST_DIR/restored.sqlite3"
python3 sqlite-backup.py check --database "$TEST_DIR/restored.sqlite3"
```

An existing destination or SQLite sidecar is refused. When checking migration compatibility, run the approved target release against **the scratch copy only** with a separate loopback port and no proxy route. Keep Telegram and Drive disabled. Verify the recovered schema, readiness and representative calendar state locally without logging its contents. Database copies do not replace the accepted planner PDF; preserve the protected import directory as well. Never put copies in Git, CI artifacts, shared links or logs.

## Failed rollout or outage

- Keep the worker off. If the schema and migration revision are unchanged, the deploy script can return to the explicitly approved previous image; rerun the previous release's smoke. It never restores SQLite automatically. No unrelated site or service should be restarted in response to a Schedule failure.
- If the schema changed or a run was interrupted, do not start an old image against the database. Keep the interruption marker until an operator has inspected the running/stopped state, migration revision and independently checked backup. Prefer an approved forward fix when possible. For destructive restore, obtain explicit owner approval, agree the recovery point, stop all Schedule writers, quarantine the current main file **and all its sidecars** as one set without deleting them, restore to an absent target, assign Schedule ownership and verify it before starting a compatible image/worker. Keep the archived state for investigation. Never use `down --volumes` on production.

[Privacy and security](SECURITY.md) · [Инструкция для владелицы](RUNBOOK.md) · [Local verification](STATUS.md)
