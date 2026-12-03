# Schedule development rules

- Work through [ROADMAP.md](ROADMAP.md) in order; record verified results in [docs/STATUS.md](docs/STATUS.md) and material decisions in [docs/DECISIONS.md](docs/DECISIONS.md). [SPEC.md](SPEC.md) is the repository-safe contract; the local original specification supplies private setup details and acceptance examples.
- Keep existing Git history. Do not initialize a new remote, change SSH, push, deploy or touch other services without the applicable owner approval. Do not modify the existing site, proxy or DNS for local work.
- The developer checkout and production are on separate hosts. Do not copy deployment coordinates into versioned files; consult the local ignored specification. Do not use the development SSH key or the production administrator account for CI deployment.
- Do not commit the original specification, local owner rules, planner files/images, secrets, databases, logs or backups. Do not include them in Docker contexts, test fixtures or CI artifacts. Check Git paths before a commit; inspect public payloads and rendered output for leakage.
- Use synthetic inputs and offline test adapters. Do not use paid APIs without explicit approval. The production app must work with AI disabled. Do not send the planner to external services for development.
- Keep public and owner response schemas separate. Persist instants in UTC; use Europe/Moscow for calendar rules. Use the same domain rules across web, bot, and Mini App. Apply numbered Alembic migrations; do not rebuild production databases.
- Goodnotes sync uses Google Drive, not WebDAV. Export only the planner; Schedule reads only from the isolated backup location. Leave manual import available.
- Run the smallest relevant checks for each change and demonstrate each phase locally. Do not report untested external integrations as complete.
