"""Install one existing read-only Drive remote without printing credentials."""

import argparse
import configparser
import json
import os
import re
import secrets
import stat
from pathlib import Path


MAX_CONFIG_SIZE = 1024 * 1024


def load_remote(source: Path, remote: str) -> configparser.ConfigParser:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", remote):
        raise ValueError("Invalid remote")
    fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "r", encoding="utf-8") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            raise ValueError("The source must be a protected regular file")
        data = stream.read(MAX_CONFIG_SIZE + 1)
    if len(data) > MAX_CONFIG_SIZE:
        raise ValueError("Source config too large")
    configuration = configparser.ConfigParser(interpolation=None)
    configuration.read_string(data)
    if configuration.defaults() or not configuration.has_section(remote):
        raise ValueError("Cannot isolate one remote")
    values = configuration[remote]
    if values.get("type") != "drive" or values.get("scope") != "drive.readonly":
        raise ValueError("Use an existing drive.readonly remote")
    token = json.loads(values.get("token", "{}"))
    if not isinstance(token, dict) or not isinstance(token.get("refresh_token"), str) or not token["refresh_token"]:
        raise ValueError("A refreshable OAuth token is required")
    result = configparser.ConfigParser(interpolation=None)
    result[remote] = dict(values)
    return result


def stage(source: Path, remote: str, destination: Path, uid: int, gid: int) -> None:
    if uid <= 0 or gid <= 0:
        raise ValueError("Use a non-root identity")
    configuration = load_remote(source, remote)
    directory = os.open(destination, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
    try:
        info = os.fstat(directory)
        if (info.st_uid, info.st_gid) != (uid, gid) or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError("The dedicated destination directory must be owned by the sync user with mode 0700")
        temp = ".rclone.conf-" + secrets.token_hex(16)
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                os.fchown(stream.fileno(), uid, gid)
                configuration.write(stream, space_around_delimiters=True)
                stream.flush()
                os.fsync(stream.fileno())
            # Refuse to overwrite an existing (possibly already refreshed) config.
            os.link(temp, "rclone.conf", src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
        finally:
            os.unlink(temp, dir_fd=directory)
        os.fsync(directory)
    finally:
        os.close(directory)


def main() -> None:
    parser = argparse.ArgumentParser(description="Stage one existing read-only rclone Drive remote")
    parser.add_argument("source", type=Path)
    parser.add_argument("remote")
    parser.add_argument("destination_directory", type=Path)
    parser.add_argument("--uid", required=True, type=int)
    parser.add_argument("--gid", required=True, type=int)
    args = parser.parse_args()
    try:
        stage(args.source, args.remote, args.destination_directory, args.uid, args.gid)
    except FileExistsError:
        raise SystemExit("Protected sync configuration already exists; it was not overwritten.") from None
    except (OSError, configparser.Error, ValueError):
        raise SystemExit("Could not stage a protected read-only Drive configuration. Check source, scope and permissions locally.") from None
    print("One read-only Drive remote staged; no network call was made.")


if __name__ == "__main__":
    main()
