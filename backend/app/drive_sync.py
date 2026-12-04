"""Read-only single-object transport and private planner snapshot worker."""
from __future__ import annotations

import argparse
import configparser
import fcntl
import hashlib
import json
import os
import re
import resource
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from alembic.util import CommandError
from sqlalchemy import func, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import SQLAlchemyError

from app.config import Settings
from app.db import create_db_engine
from app.drive_store import snapshots, state
from app.dropbox_link import finish_link_job, read_link_job
from app.dropbox_transport import Dropbox, DropboxError, exchange_code
from app.migration import upgrade_database
from app.owner_types import OwnerError
from app.pdf_limits import pdf_max_bytes
from app.planner_ocr import runtime_signature

MAX_RESULT_BYTES = 8 * 1024 * 1024
POLL_SECONDS = 60
MAX_RATE_RETRY_SECONDS = 15 * 60
DRIVE_PACING = ("--tpslimit", "2", "--tpslimit-burst", "1")
GOOGLE_ERROR = re.compile(rb"googleapi: Error ([1-5][0-9]{2}):", re.I)
RATE_REASON = re.compile(
    rb"\b(?:(?:user)?rate_?limit_?exceeded|quota_?exceeded|downloadQuotaExceeded"
    rb"|dailyLimitExceeded|resource_exhausted)\b|(?:rate limit|quota)[^.:\r\n]{0,80}exceeded",
    re.I,
)
FORBIDDEN_REASONS = (
    (re.compile(rb"\b(?:insufficientPermissions|access_token_scope_insufficient)\b|insufficient authentication scopes",
                re.I), "drive_scope"),
    (re.compile(rb"\b(?:appNotAuthorizedToFile|insufficientFilePermissions|cannotDownloadFile)\b", re.I),
     "drive_file_permission"),
    (re.compile(rb"\b(?:domainPolicy|org_restriction_violation|vpc_service_controls|ip_referer_blocked)\b",
                re.I), "drive_policy"),
    (re.compile(rb"\b(?:accessNotConfigured|service_disabled|consumer_invalid|api_key_service_blocked)\b", re.I),
     "drive_api_disabled"),
)
RETRYABLE_FAILURES = frozenset({
    "rate_limited", "drive_unavailable", "drive_access", "drive_download_failed",
    "drive_scope", "drive_file_permission", "drive_policy", "drive_api_disabled",
    "dropbox_transport", "dropbox_timeout",
})
RECOGNITION_VERSION = 5
MAX_OCR_REUSE_BYTES = 512 * 1024
OCR_ENV = (
    "SCHEDULE_PLANNER_OCR", "SCHEDULE_PLANNER_TESSERACT",
    "SCHEDULE_PLANNER_TESSDATA", "SCHEDULE_PLANNER_OCR_LANGUAGES",
)


class SyncFailure(Exception):
    """Only a fixed diagnostic code may leave the worker."""


def _pdf_limit() -> int:
    try:
        return pdf_max_bytes()
    except ValueError:
        raise SyncFailure("configuration") from None


def _validate_source(source: str) -> None:
    remote, separator, path = source.partition(":")
    if (not separator or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", remote)
            or not path.lower().endswith(".pdf") or "\\" in path or ":" in path
            or any(part in ("", ".", "..") or part.startswith("-") for part in path.split("/"))
            or any(ord(char) < 32 or ord(char) == 127 or char in "*?[]" for char in path)):
        raise SyncFailure("configuration")


@dataclass(frozen=True)
class SyncConfig:
    database: Path
    destination: Path
    source: str
    rclone_config: Path
    executable: str = "rclone"

    @classmethod
    def from_env(cls) -> SyncConfig:
        try:
            source = os.environ["SCHEDULE_RCLONE_SOURCE"]
            config = Path(os.environ["SCHEDULE_RCLONE_CONFIG"])
            destination = Path(os.environ["SCHEDULE_IMPORT_PDF"])
        except KeyError:
            raise SyncFailure("configuration") from None
        _validate_source(source)
        _pdf_limit()
        return cls(Settings.from_env().database, destination, source, config)


def _limits(output_bytes: int, *, parser: bool = False) -> None:
    resource.setrlimit(resource.RLIMIT_FSIZE, (output_bytes, output_bytes))
    resource.setrlimit(resource.RLIMIT_CPU, (45 if parser else 90,) * 2)
    if parser:
        resource.setrlimit(resource.RLIMIT_AS, (1536 * 1024 * 1024,) * 2)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


def _transport_failure(diagnostic) -> str:
    diagnostic.seek(0)
    # rclone's JSON log keeps the entire upstream error (including its reason)
    # in one record. Only fixed diagnostic codes leave this process.
    code = "transport"
    for line in diagnostic.read(65536).splitlines():
        try:
            record = json.loads(line)
            message = record.get("msg") if isinstance(record, dict) else None
        except (ValueError, UnicodeError):
            message = None
        raw = message.encode("utf-8", errors="replace") if isinstance(message, str) else line
        match = GOOGLE_ERROR.search(raw)
        if match:
            status = match[1]
            if status == b"429" or (status == b"403" and RATE_REASON.search(raw, match.end())):
                return "rate_limited"
            if status == b"403":
                classified = next((name for pattern, name in FORBIDDEN_REASONS if pattern.search(raw, match.end())), None)
                if classified:
                    return classified
                code = "drive_access"
            elif status in (b"401", b"404"):
                code = "drive_auth" if status == b"401" else "drive_not_found"
            elif status.startswith(b"5"):
                code = "drive_unavailable"
        elif code == "transport":
            lowered = raw.lower()
            if b"invalid_grant" in lowered or b"invalid_client" in lowered:
                code = "drive_auth"
            elif b"unknown flag:" in lowered:
                code = "rclone_cli"
            elif b"timeout" in lowered or b"context deadline exceeded" in lowered:
                code = "drive_timeout"
            elif b"no such host" in lowered:
                code = "drive_dns"
            elif b"config file" in lowered and (b"permission denied" in lowered or b"not found" in lowered):
                code = "rclone_config"
            elif any(reason in lowered for reason in (b"directory not found", b"object not found", b"file not found")):
                code = "drive_not_found"
            elif b"x509:" in lowered or b"tls:" in lowered or b"certificate verify" in lowered:
                code = "drive_tls"
            elif any(reason in lowered for reason in (b"connection reset", b"connection refused",
                                                       b"network is unreachable", b"unexpected eof")):
                code = "drive_network"
    return code


def _run(argv: list[str] | tuple[str, ...], *, limit: int, parser: bool = False,
         input_bytes: bytes | None = None, destination: Path | None = None) -> bytes:
    # Disk-backed output is bounded even when an untrusted parser floods stdout.
    environment = None
    if parser:
        # Native releases locate bundled dependencies via PYTHONPATH. No OAuth,
        # bot tokens, HOME-based configs, or unrelated owner environment is inherited.
        environment = {
            "PATH": os.defpath, "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
            "PYTHONNOUSERSITE": "1", "SCHEDULE_PDF_MAX_BYTES": str(_pdf_limit()),
        }
        if "PYTHONPATH" in os.environ:
            environment["PYTHONPATH"] = os.environ["PYTHONPATH"]
        if os.environ.get("SCHEDULE_PLANNER_OCR") == "1":
            environment.update((name, os.environ[name]) for name in OCR_ENV if name in os.environ)
    with (
        (tempfile.TemporaryFile() if destination is None else destination.open("wb")) as output,
        (nullcontext(subprocess.DEVNULL) if parser else tempfile.TemporaryFile()) as diagnostic,
    ):
        try:
            subprocess.run(
                argv, input=input_bytes, stdin=subprocess.DEVNULL if input_bytes is None else None,
                stdout=output, stderr=diagnostic,
                check=True, timeout=60 if parser else 120, umask=0o077, env=environment,
                preexec_fn=lambda: _limits(limit, parser=parser),
            )
        except subprocess.TimeoutExpired:
            raise SyncFailure("parser_timeout" if parser else "drive_timeout") from None
        except subprocess.CalledProcessError as exc:
            if parser:
                code = "parser_resources" if exc.returncode < 0 else "parser"
            else:
                code = _transport_failure(diagnostic)
                if code == "transport":
                    if exc.returncode in (3, 4):
                        code = "drive_not_found"
                    elif exc.returncode < 0:
                        code = "rclone_interrupted"
                    else:
                        code = "drive_download_failed" if destination is not None else "drive_lookup_failed"
            raise SyncFailure(code) from None
        except (OSError, subprocess.SubprocessError):
            raise SyncFailure("parser" if parser else "rclone_runtime") from None
        if output.tell() > limit:
            raise SyncFailure("parser" if parser else "transport")
        if destination is not None:
            return b""
        output.seek(0)
        return output.read(limit)


def _drive_root_options(config: SyncConfig) -> tuple[str, ...]:
    # rclone otherwise resolves the canonical My Drive root over the API for
    # every subprocess. Its Drive backend uses this same alias when a root
    # lookup returns 404. Preserve all explicit roots, Shared Drives and overrides.
    remote = config.source.partition(":")[0]
    profile = configparser.ConfigParser(interpolation=None)
    try:
        with config.rclone_config.open(encoding="utf-8") as stream:
            data = stream.read(65537)
        if len(data) > 65536:
            return ()
        profile.read_string(data)
    except (OSError, configparser.Error, UnicodeError):
        return ()
    if not profile.has_section(remote):
        return ()
    settings = profile[remote]
    options = ("root_folder_id", "team_drive", "resource_key")
    env_prefixes = ("RCLONE_DRIVE_", f"RCLONE_CONFIG_{remote.upper().replace('-', '_')}_")
    if settings.get("type") != "drive" or any(
        settings.get(name) or any(os.environ.get(prefix + name.upper()) for prefix in env_prefixes)
        for name in options
    ):
        return ()
    return ("--drive-root-folder-id", "root")


class Rclone:
    def __init__(self, config: SyncConfig):
        self.config = config
        self.root_options = _drive_root_options(config)

    def _argv(self, *args: str) -> tuple[str, ...]:
        return (self.config.executable, "--config", str(self.config.rclone_config),
                *args, "--use-json-log", *self.root_options)

    def stat(self) -> dict:
        args = (
            "lsjson", self.config.source, "--stat", "--hash",
            "--contimeout", "5s", "--timeout", "15s", "--retries", "1", "--low-level-retries", "1", *DRIVE_PACING,
        )
        try:
            raw = _run(self._argv(*args), limit=65536)
        except SyncFailure as exc:
            if not self.root_options or str(exc) != "drive_not_found":
                raise
            # Some roots require the canonical ID. Retry only a missing-path
            # result, never permission or quota failures, and remember fallback.
            self.root_options = ()
            raw = _run(self._argv(*args), limit=65536)
        try:
            item = json.loads(raw)
            size = item["Size"]
            # rclone builds differ in hash-name casing. Conflicting MD5 values
            # are invalid metadata, not a basis for reusing a cached PDF.
            md5, = {value.lower() for key, value in item["Hashes"].items() if key.casefold() == "md5"}
            modified = item["ModTime"]
            identity = item["ID"]
            if (item.get("IsDir") or type(size) is not int or not 0 < size <= _pdf_limit()
                    or len(md5) != 32 or any(c not in "0123456789abcdef" for c in md5)
                    or not isinstance(identity, str) or not identity):
                raise ValueError
            _mtime(modified)
        except (KeyError, TypeError, ValueError, AttributeError):
            raise SyncFailure("metadata") from None
        return {"size": size, "md5": md5, "mtime": modified, "id": identity}

    def fetch(self, path: Path) -> None:
        # A literal one-entry file list plus no-traverse prevents Cat from
        # reading sibling files even if the configured path becomes a directory.
        remote, _, relative = self.config.source.partition(":")
        limit = _pdf_limit()
        _run(self._argv("cat", remote + ":", "--files-from-raw", "-", "--no-traverse",
                        "--count", str(limit + 1), "--retries", "1", "--low-level-retries", "1", *DRIVE_PACING),
             limit=limit, input_bytes=(relative + "\n").encode(), destination=path)


def _mtime(value: str) -> datetime:
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError
    return result.astimezone(UTC)


def horizon(today: date) -> tuple[date, date]:
    start = today.replace(day=1)
    month = start.month + 3
    return start, date(start.year + (month - 1) // 12, (month - 1) % 12 + 1, 1) - timedelta(days=1)


def analyze(path: Path, *, horizon_start: date, horizon_end: date, reuse_ocr: dict | None = None) -> dict:
    argv = [sys.executable, "-m", "app.planner_parser", str(path), horizon_start.isoformat(),
            horizon_end.isoformat()]
    evidence = None
    if reuse_ocr:
        data = json.dumps(reuse_ocr, ensure_ascii=True, separators=(",", ":")).encode()
        if len(data) <= MAX_OCR_REUSE_BYTES:
            argv.append("--reuse-ocr")
            evidence = data
    raw = _run(argv, limit=MAX_RESULT_BYTES, parser=True, input_bytes=evidence)
    try:
        result = json.loads(raw)
        if (not isinstance(result, dict) or type(result.get("page_count")) is not int
                or result["page_count"] < 1 or not isinstance(result.get("months"), list)
                or not isinstance(result.get("cells"), list)):
            raise ValueError
        return result
    except (ValueError, TypeError):
        raise SyncFailure("parser") from None


def _hashes(path: Path, *, dropbox: bool = False) -> tuple[int, str, str]:
    if path.is_symlink() or not path.is_file():
        raise SyncFailure("file")
    size = path.stat().st_size
    limit = _pdf_limit()
    if not 0 < size <= limit:
        raise SyncFailure("size")
    sha = hashlib.sha256()
    content = hashlib.sha256() if dropbox else hashlib.md5(usedforsecurity=False)
    block_size = 4 * 1024 * 1024
    block_hash = hashlib.sha256() if dropbox else None
    total = 0
    with path.open("rb") as stream:
        if stream.read(5) != b"%PDF-":
            raise SyncFailure("pdf")
        stream.seek(0)
        while block := stream.read(min(128 * 1024, block_size - total % block_size) if dropbox else 128 * 1024):
            total += len(block)
            if total > limit:
                raise SyncFailure("size")
            sha.update(block)
            if block_hash is None:
                content.update(block)
            else:
                block_hash.update(block)
                if total % block_size == 0:
                    content.update(block_hash.digest())
                    block_hash = hashlib.sha256()
    if total != size:
        raise SyncFailure("file")
    if block_hash is not None and total % block_size:
        content.update(block_hash.digest())
    return size, content.hexdigest(), sha.hexdigest()


def _file_stamp(path: Path) -> list[int] | None:
    try:
        value = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(value.st_mode) or value.st_mode & 0o077:
        return None
    return [value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns]


def _preview_path(database: Path, destination: Path) -> str | None:
    data = Path(os.path.abspath(database)).parent
    pdf = Path(os.path.abspath(destination))
    return pdf.relative_to(data).as_posix() if pdf.is_relative_to(data) else None


@contextmanager
def owner_lock(database: Path):
    # Database-local identity makes manual and automatic workers mutually exclusive.
    descriptor = os.open(str(database.resolve()) + ".sync.lock",
                         os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise SyncFailure("locked")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SyncFailure("locked") from None
        yield
    finally:
        os.close(descriptor)


class SyncWorker:
    def __init__(self, config: SyncConfig, *, transport=None, parser=analyze):
        self.config = config
        self.transport = transport if transport is not None else Rclone(config)
        self.parser = parser
        self.engine = create_db_engine(config.database)
        self._dropbox = None
        self._dropbox_identity = None
        self._dropbox_settings = (config.rclone_config.parent / "schedule-dropbox.key"
                                  if transport is None and config.source else None)

    def close(self) -> None:
        self.engine.dispose()

    def _select_dropbox(self) -> None:
        path = self._dropbox_settings
        if path is None:
            return
        job = read_link_job(self.config.database)
        if job is not None:
            try:
                refresh_token, account_id = exchange_code(job["app_key"], job["verifier"], job["code"])
                credentials = {"app_key": job["app_key"], "refresh_token": refresh_token,
                               "account_id": account_id, "path": job["path"]}
                candidate = Dropbox(job["app_key"], refresh_token, job["path"])
                candidate.stat()  # Do not replace working credentials with an inaccessible path.
                fd, temporary = tempfile.mkstemp(prefix=".dropbox-", dir=path.parent)
                try:
                    with os.fdopen(fd, "w") as stream:
                        json.dump(credentials, stream)
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.replace(temporary, path)
                    directory = os.open(path.parent, os.O_DIRECTORY)
                    try:
                        os.fsync(directory)
                    finally:
                        os.close(directory)
                finally:
                    Path(temporary).unlink(missing_ok=True)
            except DropboxError as error:
                outcome = "not_found" if str(error) == "dropbox_not_found" else "failed"
            except OSError:
                outcome = "failed"
            else:
                self._set_dropbox(credentials, candidate)
                outcome = "connected"
            finish_link_job(self.config.database, job["id"], outcome)
        if self._dropbox is None:
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd) as stream:
                    info = os.fstat(stream.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_size > 16384:
                        raise SyncFailure("dropbox_config")
                    credentials = json.load(stream)
                self._set_dropbox(credentials, Dropbox(credentials["app_key"], credentials["refresh_token"],
                                                       credentials["path"]))
            except FileNotFoundError:
                return
            except (OSError, KeyError, TypeError, ValueError, DropboxError):
                raise SyncFailure("dropbox_config") from None

    def _set_dropbox(self, credentials: dict, transport) -> None:
        identity = "\0".join(("dropbox", credentials["account_id"], credentials["path"].casefold()))
        self._dropbox_identity = hashlib.sha256(identity.encode()).hexdigest()
        self._dropbox = transport

    def _read(self) -> dict:
        with self.engine.connect() as connection:
            raw = connection.scalar(select(state.c.data).where(state.c.id == 1))
        return json.loads(raw) if raw else {}

    @staticmethod
    def _reconcile(connection, payload: dict, sha: str, window: list[str]) -> dict:
        from app.planner_reconcile import reconcile

        try:
            return reconcile(connection, payload, "planner", ":".join((sha, *window, str(RECOGNITION_VERSION))))
        except OwnerError:
            raise SyncFailure("recognition_configuration") from None

    def _save(
        self, data: dict, notice: tuple[str, str] | None = None, *,
        payload: dict | None = None, reprocess: bool = False,
    ) -> None:
        from app.planner_reconcile import pending as planner_pending
        from app.sync_notices import enqueue_notice

        with self.engine.begin() as connection:
            if payload is not None:
                connection.exec_driver_sql("BEGIN IMMEDIATE")
                # IDs allocated by this transaction are the notification batch, not the existing queue.
                prior = connection.scalar(select(func.max(planner_pending.c.id))) or 0
                if reprocess:
                    payload["reprocess"] = True
                accepted = data["accepted"]
                result = self._reconcile(connection, payload, accepted["sha256"], accepted["horizon"])
                if result.get("new_pending"):
                    start = func.json_extract(planner_pending.c.proposal, "$.start")
                    end = func.json_extract(planner_pending.c.proposal, "$.end")
                    first, last = connection.execute(select(
                        func.min(planner_pending.c.id), func.max(planner_pending.c.id),
                    ).where(
                        planner_pending.c.id > prior, planner_pending.c.source == "planner",
                        planner_pending.c.state == "pending",
                        planner_pending.c.kind.in_(("add", "ocr_add", "delete")),
                        start.is_not(None), end.is_not(None),
                    )).one()
                    if first is not None:
                        enqueue_notice(connection, f"planner-review:{first}:{last}",
                                       "Есть новые предложения Goodnotes на подтверждение.")
                if notice or result["added"] or result["updated"] or result.get("new_pending", 0):
                    key = notice[0] if notice else "sync-horizon:" + ":".join((
                        accepted["sha256"], *accepted["horizon"], str(RECOGNITION_VERSION),
                    ))
                    notice = (key, (
                        f"Goodnotes: добавлено {result['added']}, изменено {result['updated']}, "
                        f"ожидают проверки {result['pending']}, конфликтов {result['conflicts']}. /pending"
                    ) + (" До проверки занятость может отображаться неполно." if result["pending"] else ""))
                if reprocess:
                    connection.execute(state.delete().where(state.c.id == 2))
            connection.execute(insert(state).values(id=1, data=json.dumps(data)).on_conflict_do_update(
                index_elements=[state.c.id], set_={"data": json.dumps(data)}))
            if notice:
                enqueue_notice(connection, *notice)

    def _snapshot(
        self, path: Path, sha: str, start: date, end: date, *, reprocess: bool = False,
        ocr_signature: str | None = None, accepted: dict | None = None,
    ) -> dict:
        window = [start.isoformat(), end.isoformat()]
        key = {"sha256": sha, "horizon_start": window[0], "horizon_end": window[1]}
        reuse = {}
        with self.engine.connect() as connection:
            previous = connection.scalar(select(snapshots.c.result).filter_by(**key))
            payload = json.loads(previous) if previous is not None else None
            same_policy = (payload is not None and payload.get("recognition_input_version") == RECOGNITION_VERSION
                           and payload.get("ocr_signature") == ocr_signature)
            continuation = same_policy and any(c.get("ocr", {}).get("status") == "deferred"
                                               for c in payload["cells"])
            if same_policy and not reprocess and not continuation:
                return payload
            if ocr_signature is not None:
                if not same_policy and accepted and accepted.get("ocr_signature") == ocr_signature:
                    first, last = accepted["horizon"]
                    raw = connection.scalar(select(snapshots.c.result).filter_by(
                        sha256=accepted["sha256"], horizon_start=first, horizon_end=last,
                    ))
                    payload = json.loads(raw) if raw is not None else None
                if payload is not None and payload.get("ocr_signature") == ocr_signature and (not reprocess or continuation):
                    reuse = {cell["ocr_key"]: cell["ocr"] for cell in payload["cells"]
                             if cell.get("ocr_key") and cell.get("ocr", {}).get("status") in {"read", "uncertain"}}
        options = {"reuse_ocr": reuse} if reuse else {}
        result = self.parser(path, horizon_start=start, horizon_end=end, **options)
        result["ocr_signature"] = ocr_signature
        result["recognition_input_version"] = RECOGNITION_VERSION
        with self.engine.begin() as connection:
            values = {"result": json.dumps(result), "analyzed_at": datetime.now(UTC).isoformat()}
            connection.execute(insert(snapshots).values(**key, **values).on_conflict_do_update(
                index_elements=[snapshots.c.sha256, snapshots.c.horizon_start, snapshots.c.horizon_end],
                set_=values,
            ))
        return result

    def _prune(self, data: dict) -> None:
        cutoff = (datetime.now(UTC) - timedelta(days=30)).isoformat()
        condition = (snapshots.c.analyzed_at < cutoff) & snapshots.c.result.is_not(None)
        accepted = data.get("accepted")
        if accepted:
            condition &= ~((snapshots.c.sha256 == accepted["sha256"])
                           & (snapshots.c.horizon_start == accepted["horizon"][0])
                           & (snapshots.c.horizon_end == accepted["horizon"][1]))
        if data.get("pending"):
            condition &= snapshots.c.sha256 != data["pending"]["sha256"]
        with self.engine.begin() as connection:
            connection.exec_driver_sql("PRAGMA secure_delete = ON")
            connection.execute(update(snapshots).where(condition).values(result=None))

    def run_once(
        self, *, today: date | None = None, local: Path | None = None, apply_local: bool = False,
        reprocess_local: bool = False, owner_import: bool = False,
    ) -> str:
        try:
            with owner_lock(self.config.database):
                data = self._read()
                try:
                    if local is None:
                        self._select_dropbox()
                        if self._dropbox is not None and data.get("checking_source", data.get("source")) != self._dropbox_identity:
                            if data.get("pending"):
                                old_file = Path(data["pending"]["path"])
                                if old_file != self.config.destination:
                                    old_file.unlink(missing_ok=True)
                            data.update(checking_source=self._dropbox_identity, pending=None, observed=None,
                                        failure_since=None, failure_code=None, failures=0, poll_provider="dropbox")
                            data.pop("rate_limit_delay", None)
                            data.pop("retry_at", None)
                            self._save(data)
                        if data.get("retry_at") and datetime.now(UTC) < _mtime(data["retry_at"]):
                            return "deferred: " + data["failure_code"]
                    self._prune(data)
                    ocr_signature = runtime_signature()
                    start, end = horizon(today or datetime.now(ZoneInfo("Europe/Moscow")).date())
                    if local is not None:
                        review_only = owner_import and bool(data.get("source") or data.get("checking_source"))
                        if owner_import:
                            apply_local = not review_only
                        if apply_local and data.get("source"):
                            raise SyncFailure("drive_managed")
                        # Copy bounded evidence before parsing; manual input never changes Drive state.
                        expected = _hashes(local)
                        with tempfile.TemporaryDirectory(prefix="planner-local-") as directory:
                            staged = Path(directory) / "input.pdf"
                            with local.open("rb") as source, staged.open("xb") as target:
                                os.chmod(staged, 0o600)
                                total = 0
                                while block := source.read(128 * 1024):
                                    total += len(block)
                                    if total > _pdf_limit():
                                        raise SyncFailure("size")
                                    target.write(block)
                            if _hashes(staged) != expected:
                                raise SyncFailure("file")
                            # Separate cache identity prevents a review from rewriting accepted Drive evidence.
                            snapshot_sha = (hashlib.sha256(("manual-review:" + expected[2]).encode()).hexdigest()
                                            if review_only else expected[2])
                            payload = self._snapshot(staged, snapshot_sha, start, end,
                                                     ocr_signature=ocr_signature, reprocess=reprocess_local)
                        if review_only:
                            from app.planner_reconcile import reconcile

                            with self.engine.begin() as connection:
                                connection.exec_driver_sql("BEGIN IMMEDIATE")
                                try:
                                    reconcile(connection, payload, "manual-review", expected[2], review_only=True)
                                except OwnerError:
                                    raise SyncFailure("recognition_configuration") from None
                            return "local snapshot reviewed"
                        if apply_local:
                            if reprocess_local:
                                payload["reprocess"] = True
                            with self.engine.begin() as connection:
                                connection.exec_driver_sql("BEGIN IMMEDIATE")
                                self._reconcile(connection, payload, expected[2], [start.isoformat(), end.isoformat()])
                            return "local snapshot reconciled"
                        return "local snapshot accepted"
                    return self._sync(data, start, end, ocr_signature)
                except (SyncFailure, DropboxError, OSError, SQLAlchemyError, sqlite3.Error) as exc:
                    code = str(exc) if isinstance(exc, (SyncFailure, DropboxError)) else "storage"
                    if local is not None:
                        return "unavailable: " + code
                    # Do not accidentally persist a failed final transaction's in-memory acceptance.
                    data = self._read()
                    now = datetime.now(UTC)
                    fresh = not data.get("failure_since")
                    limited = code == "rate_limited"
                    if code in RETRYABLE_FAILURES:
                        previous_delay = data.get("rate_limit_delay", POLL_SECONDS)
                        delay = min(MAX_RATE_RETRY_SECONDS, 2 * previous_delay)
                        data.update(rate_limit_delay=delay, retry_at=(now + timedelta(seconds=delay)).isoformat())
                    else:
                        data.pop("rate_limit_delay", None)
                        data.pop("retry_at", None)
                    stamp = now.isoformat()
                    data.update(failure_since=data.get("failure_since") or stamp,
                                failure_code=code, failures=data.get("failures", 0) + 1)
                    provider = "Dropbox" if self._dropbox is not None else "Google Drive"
                    notice = (f"{provider} временно ограничил запросы. Повторю автоматически; "
                              "последний принятый снимок сохранён." if limited else
                              "Синхронизация планера недоступна. Последний принятый снимок сохранён.")
                    self._save(data, ("sync-failure:" + stamp, notice) if fresh else None)
                    return "unavailable: " + code
        except SyncFailure as exc:
            return "unavailable: " + str(exc)
        except (OSError, SQLAlchemyError, sqlite3.Error):
            return "unavailable: storage"

    def _sync(self, data: dict, start: date, end: date, ocr_signature: str | None) -> str:
        _validate_source(self.config.source)
        _pdf_limit()
        dropbox = self._dropbox is not None
        transport = self._dropbox if dropbox else self.transport
        identity = (self._dropbox_identity if dropbox else hashlib.sha256(
            (self.config.source + "\0" + str(self.config.rclone_config.resolve())).encode()).hexdigest())
        if data.get("checking_source", data.get("source")) not in (None, identity):
            raise SyncFailure("source_changed")
        # Keep the accepted Drive source until a validated Dropbox PDF is reconciled.
        if not dropbox:
            data["source"] = identity
        window = [start.isoformat(), end.isoformat()]
        with self.engine.connect() as connection:
            reprocess = connection.scalar(select(state.c.id).where(state.c.id == 2)) is not None
        for _attempt in range(3):
            before = transport.stat()
            remote_hash = before["content_hash" if dropbox else "md5"]
            if data.get("observed") and _mtime(before["mtime"]) < _mtime(data["observed"]["mtime"]):
                raise SyncFailure("older_revision")
            data["observed"] = before
            accepted = data.get("accepted")
            pending = data.get("pending")
            if (not reprocess and accepted and not pending and accepted["fingerprint"] == before
                    and accepted.get("recognition_version") == RECOGNITION_VERSION
                    and accepted.get("ocr_signature") == ocr_signature
                    and accepted["horizon"] == window and accepted.get("file_stamp") is not None
                    and _file_stamp(self.config.destination) == accepted["file_stamp"]):
                accepted["pdf_path"] = _preview_path(self.config.database, self.config.destination)
                data.pop("rate_limit_delay", None)
                data.pop("retry_at", None)
                data.update(last_success=datetime.now(UTC).isoformat(),
                            failure_since=None, failure_code=None, failures=0)
                self._save(data)
                return "unchanged"
            self._save(data)
            if pending and pending["fingerprint"] != before:
                stale = Path(pending["path"])
                if stale != self.config.destination:
                    stale.unlink(missing_ok=True)
                data["pending"] = None
                pending = None
            path = None
            hashes = None
            # Matching local bytes bootstrap existing installations and recover rename-before-commit.
            candidates = []
            if pending and pending["fingerprint"] == before:
                candidates.append(Path(pending["path"]))
            candidates.append(self.config.destination)
            for candidate in candidates:
                try:
                    found = _hashes(candidate, dropbox=dropbox)
                    if found[:2] == (before["size"], remote_hash):
                        path, hashes = candidate, found
                        break
                    if candidate != self.config.destination:
                        candidate.unlink(missing_ok=True)
                except (OSError, SyncFailure):
                    if candidate != self.config.destination:
                        candidate.unlink(missing_ok=True)
                    continue
            downloaded = path is None
            if path is None:
                self.config.destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                fd, name = tempfile.mkstemp(prefix=".planner-", dir=self.config.destination.parent)
                os.close(fd)
                path = Path(name)
                try:
                    transport.fetch(path)
                    hashes = _hashes(path, dropbox=dropbox)
                except BaseException:
                    path.unlink(missing_ok=True)
                    raise
            assert hashes is not None
            matches = hashes[:2] == (before["size"], remote_hash)
            if matches:
                data["pending"] = {"fingerprint": before, "path": str(path), "sha256": hashes[2]}
            else:
                if path != self.config.destination:
                    path.unlink(missing_ok=True)
                data["pending"] = None
            self._save(data)
            # A fresh download can race an export replacement. Check before
            # parsing it; already verified local bytes only need the final check.
            if downloaded:
                after = transport.stat()
                if after != before:
                    path.unlink(missing_ok=True)
                    data["pending"] = None
                    if _mtime(after["mtime"]) > _mtime(before["mtime"]):
                        data["observed"] = after
                    self._save(data)
                    continue
            if not matches:
                raise SyncFailure("hash")
            sha = hashes[2]
            payload = self._snapshot(path, sha, start, end, reprocess=reprocess,
                                     ocr_signature=ocr_signature, accepted=accepted)
            # Source may change during expensive parsing; never publish a knowingly obsolete export.
            final = transport.stat()
            if final != before:
                if path != self.config.destination:
                    path.unlink(missing_ok=True)
                data["pending"] = None
                if _mtime(final["mtime"]) > _mtime(before["mtime"]):
                    data["observed"] = final
                    self._save(data)
                continue
            if path != self.config.destination:
                os.chmod(path, 0o600)
                with path.open("rb") as stream:
                    os.fsync(stream.fileno())
                os.replace(path, self.config.destination)
                directory = os.open(self.config.destination.parent, os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            else:
                os.chmod(path, 0o600)
            changed = not accepted or accepted["sha256"] != sha or accepted["horizon"] != window
            data.pop("rate_limit_delay", None)
            data.pop("retry_at", None)
            version_changed = not accepted or accepted["sha256"] != sha
            data.update(source=identity, accepted={"fingerprint": before, "sha256": sha, "horizon": window,
                                  "recognition_version": RECOGNITION_VERSION,
                                  "ocr_signature": ocr_signature,
                                  "pdf_path": _preview_path(self.config.database, self.config.destination),
                                  "file_stamp": _file_stamp(self.config.destination)},
                        pending=None, last_success=datetime.now(UTC).isoformat(),
                        failure_since=None, failure_code=None, failures=0)
            key = hashlib.sha256((sha + ":" + json.dumps(before, sort_keys=True)).encode()).hexdigest()
            self._save(data, ("sync-accepted:" + key, "") if version_changed else None,
                       payload=payload, reprocess=reprocess)
            if changed:
                return "accepted"
            if reprocess or (accepted and (
                accepted.get("recognition_version") != RECOGNITION_VERSION
                or accepted.get("ocr_signature") != ocr_signature
            )):
                return "reprocessed"
            return "unchanged"
        raise SyncFailure("unstable_revision")


def request_reprocess(database: Path) -> str:
    engine = create_db_engine(database)
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            raw = connection.scalar(select(state.c.data).where(state.c.id == 1))
            if not raw or not json.loads(raw).get("source"):
                return "Повторный разбор недоступен: Drive ещё не подключён."
            connection.execute(insert(state).values(id=2, data="1").on_conflict_do_nothing())
        return "Повторный разбор запрошен. Worker проверит следующую доступную версию."
    finally:
        engine.dispose()


def sync_status(database: Path) -> str:
    engine = create_db_engine(database)
    try:
        with engine.connect() as connection:
            raw = connection.scalar(select(state.c.data).where(state.c.id == 1))
        data = json.loads(raw) if raw else {}
        success = data.get("last_success") or "ещё не было"
        outage = data.get("failure_since")
        failure = data.get("failure_code")
        detail = {
            "rate_limited": "; " + ("Dropbox" if data.get("poll_provider") == "dropbox" else "Google Drive")
            + " ограничил запросы",
            "dropbox_config": "; настройки Dropbox недоступны",
            "dropbox_auth": "; Dropbox не принял авторизацию",
            "dropbox_access": "; Dropbox отклонил запрос",
            "dropbox_not_found": "; PDF не найден в Dropbox",
            "dropbox_transport": "; не удалось связаться с Dropbox",
            "dropbox_timeout": "; Dropbox не ответил вовремя",
            "dropbox_metadata": "; Dropbox вернул неполные сведения о PDF",
            "dropbox_changed": "; файл изменился во время скачивания",
            "drive_auth": "; Google не принял авторизацию",
            "drive_access": "; Google отклонил запрос",
            "drive_scope": "; приложению не хватает прав доступа к Google Drive",
            "drive_file_permission": "; Google ограничил приложению доступ к файлу",
            "drive_policy": "; запрос запрещён политикой Google",
            "drive_api_disabled": "; API Google Drive недоступен для текущего подключения",
            "drive_not_found": "; файл не найден или недоступен",
            "drive_timeout": "; Google Drive не ответил вовремя",
            "drive_dns": "; не удалось найти сервер Google",
            "drive_tls": "; не удалось проверить защищённое соединение с Google",
            "drive_network": "; соединение с Google прервалось",
            "drive_download_failed": "; rclone не смог скачать PDF",
            "drive_lookup_failed": "; rclone не смог найти метаданные PDF",
            "rclone_config": "; rclone не смог открыть настройки подключения",
            "rclone_interrupted": "; процесс rclone был остановлен",
            "drive_unavailable": "; Google Drive временно недоступен",
            "rclone_cli": "; rclone не принял параметры запуска",
            "rclone_runtime": "; не удалось запустить rclone",
        }.get(failure, "")
        if data.get("retry_at"):
            detail += "; следующая попытка не раньше " + data["retry_at"]
        accepted_from_dropbox = (data.get("poll_provider") == "dropbox"
                                 and data.get("source") == data.get("checking_source"))
        label = "Планер (Dropbox)" if accepted_from_dropbox else "Планер"
        return label + ": последняя успешная синхронизация — " + success + (
            "; недоступен с " + outage + detail if outage else "; сбоев не зарегистрировано")
    except (OSError, SQLAlchemyError):
        return "Планер: статус синхронизации недоступен"
    finally:
        engine.dispose()


def main() -> int:
    argument_parser = argparse.ArgumentParser(description="Read-only private planner sync")
    argument_parser.add_argument("--once", action="store_true")
    argument_parser.add_argument("--local", type=Path, help="Analyze local PDF without changing Drive state")
    argument_parser.add_argument("--apply-local", action="store_true", help="Reconcile a local planner in a non-Drive database")
    argument_parser.add_argument("--reprocess-local", action="store_true", help="Repeat or continue recognition of a local PDF")
    arguments = argument_parser.parse_args()
    if arguments.apply_local and arguments.local is None:
        argument_parser.error("--apply-local requires --local")
    if arguments.reprocess_local and arguments.local is None:
        argument_parser.error("--reprocess-local requires --local")
    try:
        if arguments.local:
            settings = Settings.from_env()
            config = SyncConfig(settings.database, arguments.local, "", Path("."))
            config.database.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            upgrade_database(config.database)
        else:
            config = SyncConfig.from_env()
        worker = SyncWorker(config)
    except (CommandError, SQLAlchemyError):
        print("Planner sync unavailable: storage", file=sys.stderr)
        return 1
    except (SyncFailure, OSError):
        print("Planner sync unavailable: configuration", file=sys.stderr)
        return 1
    try:
        while True:
            started = time.monotonic()
            result = worker.run_once(local=arguments.local, apply_local=arguments.apply_local,
                                     reprocess_local=arguments.reprocess_local)
            if arguments.once or arguments.local or not result.startswith("deferred"):
                print("Planner sync: " + result, flush=True)
            if arguments.once or arguments.local:
                return int(result.startswith(("unavailable", "deferred")))
            time.sleep(max(0, POLL_SECONDS - (time.monotonic() - started)))
    except KeyboardInterrupt:
        return 0
    finally:
        worker.close()


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(main())
