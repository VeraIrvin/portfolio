import os

import uvicorn

from app.config import Settings
from app.main import create_app
from app.migration import upgrade_database


def main() -> None:
    os.umask(0o077)
    settings = Settings.from_env()
    settings.database.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    upgrade_database(settings.database)
    uvicorn.run(
        create_app(settings),
        host=os.environ.get("SCHEDULE_HOST", "127.0.0.1"),
        port=int(os.environ.get("SCHEDULE_PORT", "8765")),
        access_log=False,
        proxy_headers=False,
    )


if __name__ == "__main__":
    main()
