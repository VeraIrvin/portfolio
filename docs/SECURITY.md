# Schedule: privacy and security

| Boundary | What crosses it | What must stay private |
| --- | --- | --- |
| Public site | Busy intervals, public colors and calendar metadata; visitors can submit a request and receive a receipt | Confirmed titles, category names, notes, planner identity, request data, sync status, Telegram IDs and tokens |
| Telegram owner | Private bot chat and Mini App API after numeric owner-ID verification | Do not share the owner's chat, initData, bearer tokens, PDFs, or diagnostic exports |
| Google Drive | Host rclone reads one configured planner with the existing read-only remote | Host OAuth configuration; the web and bot containers and CI never receive it |
| CI → production | Exact tested release archive (image and native worker) via pinned SSH, only after approval | Runtime config, private inputs, databases and backup files; the receiving identity has no activation rights |

- A public link and `noindex` are not access control. A calendar viewer can infer patterns from times or colors; use monochrome when colors are sensitive, and pause publication if availability itself is sensitive. Do not publish until the owner reviews the private calendar and its public projection.
- Private API auth uses a short-lived header token rather than cookies. The token must not enter query strings, analytics, screenshots or request logs. The public and private UI load no analytics. The Mini App loads Telegram's SDK; test with the real client only after explicit authorization. Do not add a Caddy access log format that records headers, query strings or bodies for Schedule; keep bot and rclone debug output disabled.
- Only the authenticated owner can request a planner preview in the private bot chat. The bot renders one verified day cell from the current accepted PDF locally, without a persistent image, and requests Telegram content protection for delivery. Telegram still receives that requested image; automatic notifications never attach it.
- Provision web and bot as the dedicated non-root numeric UID/GID. The rclone credential staging directory is separate from application data and released code. The optional Mini App web mount contains only its bot token file, read-only; without that overlay web gets no Telegram token. This token is shared with the bot: turn off Mini App if giving the web process that capability is unacceptable. Protect administrator-readable env files, mount sources, SQLite/WAL, PDFs and backups from other local users. Root and Docker administrators can still access that data.
- Runtime files stay out of Git, Docker build input, test fixtures and GitHub artifacts. CI scans the tracked tree with redacted output. Run `make privacy` and do not put sensitive data into source under a benign name. Treat unexpected presence in Git, logs or an artifact as disclosure: pause publication if relevant, revoke/rotate the affected credential, and resolve the disclosure before resuming; deleting the live file alone is insufficient.
- Backups are protected local SQLite snapshots, not encryption or off-host disaster recovery. They can contain deleted data until they expire. Keep predeploy retention under explicit operator control. Do not upload backups to CI or a public/shared location.

See [operator activation](DEPLOYMENT.md), [owner operations](RUNBOOK.md) and [verification status](STATUS.md).
