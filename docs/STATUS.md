# Status

## Foundation

Implemented the application shell, category migration, build/Compose and CI wiring, with synthetic-only fixtures. Calendar logic, owner features, imports and production setup are not part of this phase. No live service was changed or external paid API called.

### Verified locally

- `make run`: started on loopback with temporary SQLite; health and readiness returned OK and Chromium rendered `/schedule/` after the `/schedule` redirect.
- `make check`: private path guard, Ruff, three pytest cases, TypeScript, one Vitest case, Vite production build, and two Chromium Playwright cases passed. Tests cover missing/invalid/stale SQLite, schema upgrade and preservation, the unavailable state, robots/cache headers, and negative public routes. Chromium libraries and fonts were unpacked locally without system installation.
- `CONTAINER_ENGINE=podman bash infra/smoke-container.sh`: built and started the Compose service; health and routes worked, and a synthetic row survived container recreation. The temporary project and data volume were removed. Docker and the hosted GitHub Actions run were not exercised on this host.
- `git check-ignore`, a synthetic Podman build-context probe, and Gitleaks with redaction passed; no detected leaks. Workflow YAML parsed locally; it contains checks only, no deploy job. No push was made.

Next: Calendar MVP ([roadmap](../ROADMAP.md)). Owner provisioning and access to Google Drive and Telegram are not needed for this phase.

## Calendar MVP

Implemented Moscow Month/Week with a live clock, publication and navigation bounds, and a mobile timeline with a fixed time axis. Public responses expose only busy intervals, colors and calendar timing metadata. The domain covers recurring local-time rules, confirmed exceptions, vacation, trips, separate event and busy times, and free-slot calculation. Added the second SQLite migration and verified offline federal work-calendar datasets for 2026–2027.

The local owner rules are in a permission-restricted, ignored profile, not loaded into the demo or published. See [owner setup](CALENDAR.md) and the [synthetic demo commands](../README.md#calendar-data).

### Verified locally

- `make check`, then `make frontend-check smoke` after the mobile-scroll adjustment: Ruff and TypeScript passed; 71 pytest, 10 Vitest, Vite build, and 11 final Chromium tests passed. Covered the old-schema upgrade, overlap vs. availability, exception precedence, holidays/vacations/trip buffers, month/year and midnight boundaries, browser time zones, mobile scroll, pause and response allowlist.
- Chromium rendered both views against the native server and a disposable synthetic SQLite database; checked desktop Month and touch/mobile Week.
- `CONTAINER_ENGINE=podman bash infra/smoke-container.sh`: container startup, local provisioning, public API allowlist, persistent publication across container recreation, and neutral response after pause.
- Git exclusions, a synthetic Podman build-context probe and Gitleaks passed. The owner profile schema was checked locally without import; no real records were used in test inputs. No push, hosted CI run or deployment.

Next: Owner bot. Calendar MVP has no meeting form, bot, or Goodnotes/Google Drive integration; those remain in their roadmap phases.

## Owner bot

Implemented private aiogram long polling, checked every message/callback against the numeric owner ID and private chat, and added calendar queries, deterministic Russian input, event and occurrence changes, routine/category configuration, travel/vacations and undo. The bot uses the same SQLite calendar as the public API; confirmed changes do not expose private titles. Risky changes use short-lived buttons and are rechecked transactionally. Daily summaries and delivery retries persist in SQLite.

### Verified locally

- `make backend-check`: Ruff and 138 pytest cases passed. Tests cover synthetic Telegram messages and callbacks, denied users/groups/forged callbacks, exact dates and overnight input, repeat identity, private read and edit reflected in public projections, undo/stale revisions, trip conflicts, scheduling at 10:00/22:00 and restart-safe delivery.
- `make smoke`: Vite build and 11 Chromium public-calendar scenarios passed against the migrated backend. `CONTAINER_ENGINE=podman bash infra/smoke-container.sh` checked container startup, the public API, persistent SQLite data, and the bot's offline config command.
- `python -m app.run_owner_bot --check-config` passed with synthetic settings and no network call. The local owner profile passed schema validation without importing or publishing it. Privacy path checking and Gitleaks passed.

Live Telegram is not connected here. For an authorized smoke with a real bot, use [private owner setup](OWNER_BOT.md). No paid APIs, production connections, push or deployment. Deployment is planned on a host separate from development; addresses stay in the ignored specification.

Next: Meeting requests. Pending requests, import status, Google Drive and Mini App are not enabled by this phase.

## Goodnotes Drive transport and production handoff

The owner reported existing Google Drive Auto Backup and an authorized read-only host rclone, including a successful test download. This iteration added an isolated 60-second metadata poll, guarded atomic PDF reception, checksum and stale/unstable revision checks, one-file domain safety, staged recovery, private snapshots with SHA-256 deduplication, and owner-only `/sync` plus durable notification retries. The first parser slice extracts and fingerprints validated calendar cells. A snapshot is not a recognition or event publication decision; it cannot delete or adjust the public calendar.

The release configuration separates the development checkout, an opt-in protected CI upload, and explicit operator activation on the hosting VPS. A non-root native unit uses the existing host rclone. The refreshable config lives in a separate worker-only directory, not in application containers or the release. See [Drive setup](GOODNOTES_SETUP.md) and [deployment](DEPLOYMENT.md).

### Verified locally

- `make backend-check`: Ruff and 191 pytest cases passed, including mocked transport/notifications, metadata-only unchanged polling, competing workers, corruption, stale/partial/duplicate versions, horizon changes, crash recovery, credential staging and a fresh manual database.
- Built and relocated the native worker artifact; two manual imports of the closed local PDF yielded one private snapshot, no event mutations and no Telegram notices. Diagnostics found 14 monthly candidates among 734 pages: 13 verified layouts, one held pending on a date-label mismatch. No private text or crops were printed. Removed the disposable database.
- Rootless Podman container smoke passed. Validated production Compose, the rendered systemd unit, workflow YAML, Caddy route scope and restricted release receiver locally. Privacy path guard and Gitleaks passed.

No hosted CI or production run, deployment, Telegram/Drive network call, or production service changes were made in the transport phase.

## Goodnotes recognition and reconciliation

- Validated monthly cells are compared by text and render fingerprints. Changed cells and their neighbors are classified locally using visible text, configured categories and approved sticker signatures. Duplicate monthly layouts and unrecognized markings become private review items.
- Unambiguous events are added or matched to existing identities. Timed changes preserve the identity when the match is unique. Routine duplicates do not create extra events; configured lesson categories can move a single occurrence within its week. Manual overrides take priority. A missing mark never cancels a confirmed event or restores work without the owner's decision. Travel remains pending until exact dates and times are supplied.
- After checking the Drive revision again, the worker commits reconciliation, accepted metadata and the summary outbox together. The owner can review the queue with `/pending` and request reprocessing with `/sync reprocess`. Pending items do not change public availability.

### Verified locally

- Ruff; 181 targeted pytest cases passed (one opt-in private test skipped); Alembic schema check, privacy path guard and offline dependency lock check passed.
- Two imports of the closed local PDF into a disposable database yielded one snapshot and no duplicates or notices. The parser verified 13 monthly layouts among 734 pages and examined 90 cells for the requested horizon. It added no events; 10 markings needed owner review. Publication remained off. Only aggregate counts were printed.
- No production access, deployment or external recognition calls. Live device → Drive → worker → Telegram acceptance has not been run.

## Local Goodnotes OCR

- Opt-in Tesseract reads bounded grayscale cell crops, including raster text and vector ink. Printed PDF text and date labels are masked. The private snapshot keeps hashed labels and validated clock values, not OCR transcripts or crops. OCR can suggest a one-off event for owner approval; it cannot move or cancel confirmed events.
- Ruff and 214 targeted pytest cases passed (three opt-in tests skipped in the normal run). Separately, both real-engine synthetic sticker tests passed, including approval through the owner queue. The real engine also produced a review-only proposal from synthetic hand-drawn vector lettering.
- On the closed PDF, Tesseract attempted 10 of 90 cells: nine yielded readable output, one was uncertain, and none yielded a complete event proposal. Repeated import did not duplicate the queue; no events or notices were created, and publication stayed paused.
- Privacy guard and offline lockfile check passed. The development OCR runtime was unpacked under an ignored directory; no system package installation, production access, deployment or external recognition API calls.

## Meeting requests

- Month and Week offer **Propose a meeting** with Moscow times, exact-minute input, quick durations and an explicit next-day end. The public route returns only a receipt. A repeated submission with the same key and details does not create another request or notification.
- Requests and notification references are saved atomically. The authenticated owner can open requests in Telegram, accept, decline, save another time or open a normal chat. Acceptance checks the live calendar inside the same SQLite write transaction that creates the event. Pending requests and counterproposals never reserve time; the bot never messages guests automatically.
- Verified locally: Ruff and 128 targeted backend tests, including competing accepts, idempotent retries, midnight bounds, migration checks, and offline Telegram authorization and delivery. TypeScript check, 21 Vitest tests, Vite build, and 12 Chromium Playwright tests passed. A separate Chromium run submitted to the real local API and verified that only `Busy` appeared after owner approval. Privacy guard and local Compose config validation passed.
- All requests and profiles used for verification were synthetic. No live Telegram messages, production access, or deployment.

## Telegram Mini App

- The separate `/schedule/mini/` entry opens from an owner-only Telegram button. The backend verifies signed, fresh initData and the exact owner ID before issuing a ten-minute Bearer session. The session lives only in page memory, not cookies, URL parameters or browser storage. The private UI works while public availability is paused.
- Month/Week, event and occurrence editing, categories, routines, trips, vacations, undo, pending reviews, meeting requests and import status share the existing SQLite domain. Mutations use preview and explicit approval; stale revisions cannot overwrite newer changes. A protected PDF upload uses the local importer. In a Drive-managed database it produces review proposals without altering the accepted Drive file or the calendar.
- Verified locally: Ruff and 286 targeted pytest cases passed (one opt-in test skipped). TypeScript, 12 Vitest cases, the two-entry Vite build and three Chromium Playwright cases passed. A separate mobile Chromium run used independently signed synthetic initData against the real local API: a foreign ID was denied, an owner could read Week, add an event after preview and confirmation, and upload a synthetic PDF. Public availability remained paused and browser storage stayed empty.
- Privacy guard and offline dependency lock check passed. No live Telegram session, production access, deployment or external recognition calls.

## Production readiness — development verification

- **OPS-01:** Rootless Podman built the release image and ran the exact image with a disposable SQLite volume. The smoke initialized and published a synthetic calendar, recreated the container, verified that only `Busy` survived in the public API, and paused again. It also checked the Mini App with signed synthetic launches, denied a non-owner ID and unauthenticated upload, and processed a synthetic PDF on the bounded writable scratch mount while the container root filesystem stayed read-only.
- **OPS-01:** The SQLite tests restored committed WAL data, rejected corruption and destination collisions, rotated only daily snapshots, and migrated a restored old-schema copy without touching its backup. A separate local user-namespace drill confirmed that operator checks leave WAL sidecars under UID 10001, not root. `systemd-analyze verify` accepted the rendered service and timer; neither was installed.
- **OPS-02:** Ruff, shell syntax, actionlint, Docker Compose config, the native worker artifact startup, and 167 targeted pytest tests passed (one opt-in test skipped). Simulated activation covered concurrent and interrupted runs, an unhealthy release returning to the approved image, and a schema change or uncertain migration timeout that kept activation stopped without an automatic database restore. The CI promotion code was exercised locally with synthetic GitHub metadata and rejected red CI, PR/fork, wrong branch/revision, old attempt and expired artifact. Pinned SSH command configuration was verified with a stub, not a connection.
- **OPS-03 and PRIV-01–02:** Disposable real Caddy validated/reloaded only a localhost sandbox, preserved the existing-site baseline and checked canonical `/schedule`, both sets of assets, paused/published public responses and owner API denial. A deliberately broken `/schedulefoo` route failed the smoke. TypeScript, Vite, 12 Vitest and 13 Chromium Playwright cases passed. `make privacy`, redacted Gitleaks and the offline backend lock check passed.
- [Activation and recovery](DEPLOYMENT.md), [privacy and security](SECURITY.md) and [owner runbook](RUNBOOK.md) describe operational limits. Still pending explicit approval: hosted GitHub CI/delivery on the protected branch, the actual VPS/Caddy and existing-site smoke, real Telegram and Drive import/notification, and a restore drill on the target host. No production connection, deployment, live request or push was made. Local backups do not cover VPS loss.
