import subprocess
from pathlib import PurePosixPath

PRIVATE_DIRS = {"private-input", "private-fixtures", "data", "backups", "logs"}
PRIVATE_SUFFIXES = {".pdf", ".db", ".log", ".pem", ".key"}


def is_private(path: PurePosixPath) -> bool:
    name = path.name.lower()
    return (
        any(part.lower() in PRIVATE_DIRS for part in path.parts[:-1])
        or name.startswith("schedule_codex_spec") and name.endswith(".md")
        or (name == ".env" or name.startswith(".env.")) and path != PurePosixPath(".env.example")
        or name.lstrip(".").startswith("rclone.conf")
        or path.suffix.lower() in PRIVATE_SUFFIXES
        or ".sqlite" in name
        or name.endswith((".db-shm", ".db-wal", ".db-journal"))
    )


def main() -> None:
    candidates = subprocess.check_output(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"]
    )
    if any(is_private(PurePosixPath(raw.decode(errors="surrogateescape")))
           for raw in candidates.split(b"\0") if raw):
        raise SystemExit("Private path among tracked or non-ignored files (names suppressed)")


if __name__ == "__main__":
    main()
