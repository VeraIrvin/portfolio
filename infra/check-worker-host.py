"""Offline first-install check, run as uid/gid 10001; never prints local paths."""

import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path


def require(ok: bool, message: str) -> None:
    if not ok:
        raise SystemExit(message)


def protected(path: Path, mode: int, directory: bool) -> None:
    info = path.lstat()
    require(
        info.st_uid == 10001
        and info.st_gid == 10001
        and stat.S_IMODE(info.st_mode) == mode
        and (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)),
        "Protected storage ownership/type/mode check failed",
    )


def _check_rclone_version(output: bytes) -> tuple[int, int, int]:
    first = output.partition(b"\n")[0]
    version = re.fullmatch(rb"rclone v(\d+)\.(\d+)\.(\d+)(?:[-+][A-Za-z0-9][A-Za-z0-9.-]*)?", first)
    if version is None:
        raise SystemExit("Unrecognized installed rclone version")
    major, minor, patch = map(int, version.groups())
    parsed = (major, minor, patch)
    require(parsed >= (1, 60, 1), "Installed rclone must be at least 1.60.1")
    return parsed


def main() -> None:
    require(len(sys.argv) == 4, "Usage: check-worker-host.py RELEASE_ROOT DATA_DIR WORKER_STATE_DIR")
    require(os.getuid() == 10001 and os.getgid() == 10001, "Run as the worker uid/gid 10001")
    release, data, state = map(Path, sys.argv[1:])
    protected(data, 0o700, True)
    protected(state, 0o700, True)
    protected(state / "rclone.conf", 0o600, False)
    require(data.resolve() != state.resolve(), "Worker credentials must be separate from shared data")
    require(
        not data.resolve().is_relative_to(state.resolve())
        and not state.resolve().is_relative_to(data.resolve()),
        "Worker and shared storage must not overlap",
    )
    require(os.access(data, os.W_OK) and os.access(state, os.W_OK), "Worker storage must be writable")
    current = (release / "current").resolve(strict=True)
    require(not os.access(current, os.W_OK), "Release must not be writable by the worker")
    python = current / "worker/python/bin/python3.14"
    version = subprocess.run([str(python), "--version"], capture_output=True, timeout=10, check=True)
    require(version.stdout.startswith(b"Python 3.14."), "Bundled Python 3.14 required")
    rclone = shutil.which("rclone")
    require(rclone is not None, "Existing host rclone is not on the service PATH")
    result = subprocess.run([rclone, "version"], capture_output=True, timeout=10, check=True)
    _check_rclone_version(result.stdout)
    print("Offline checks passed: isolated storage, credential permissions, bundled Python and installed rclone")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        raise SystemExit("Offline host check failed (details suppressed)") from None
