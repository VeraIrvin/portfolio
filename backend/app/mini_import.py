"""Bounded owner-only local PDF import; never contacts the configured remote."""
from __future__ import annotations

import asyncio
import os
import re
import tempfile
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from app.drive_sync import SyncConfig, SyncFailure, SyncWorker, owner_lock
from app.owner_types import OwnerError
from app.pdf_limits import pdf_max_bytes

UPLOAD_SECONDS = 30


def _failure(code: str) -> HTTPException:
    if code in {"locked", "drive_managed", "file", "older_revision", "unstable_revision"}:
        return HTTPException(409, "Импорт занят или устарел. Повторите загрузку.")
    if code == "size":
        return HTTPException(413, "PDF превышает допустимый размер.")
    if code in {"pdf", "parser"}:
        return HTTPException(422, "Не удалось безопасно прочитать PDF.")
    return HTTPException(503, "Импорт временно недоступен.")


def _import(database: Path, path: Path) -> dict[str, str]:
    # These transport fields are deliberately inert: only run_once(local=...) is used.
    worker = SyncWorker(SyncConfig(database, path, "", path))
    try:
        result = worker.run_once(local=path, owner_import=True)
    finally:
        worker.close()
    if result == "local snapshot reconciled":
        return {"mode": "applied", "text": "PDF обработан. Распознанные события применены; уточнения — в предложениях."}
    if result == "local snapshot reviewed":
        return {"mode": "review", "text": "PDF обработан только для проверки. Проверьте предложения: события требуют явного подтверждения. Синхронизация Drive и расписание не изменены."}
    raise _failure(result.removeprefix("unavailable: "))


def import_router(settings, auth) -> APIRouter:
    router = APIRouter(prefix="/schedule/api/owner", dependencies=[Depends(auth.require)])

    @router.post("/import")
    async def upload(request: Request):
        try:
            limit = pdf_max_bytes()
            if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/pdf":
                raise _failure("pdf")
            length = request.headers.get("content-length")
            if length is not None:
                try:
                    size = int(length)
                except ValueError:
                    raise _failure("pdf") from None
                if size > limit:
                    raise _failure("size")
                if size < 20:
                    raise _failure("pdf")
            # Authentication has already run. Reject a busy DB before creating upload evidence.
            with tempfile.TemporaryDirectory(prefix="schedule-upload-") as directory:
                path = Path(directory) / "input.pdf"
                with owner_lock(settings.database):
                    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                    with os.fdopen(descriptor, "wb") as target:
                        total = 0
                        header = bytearray()
                        tail = b""
                        async with asyncio.timeout(UPLOAD_SECONDS):
                            async for block in request.stream():
                                total += len(block)
                                if total > limit:
                                    raise _failure("size")
                                if len(header) < 8:
                                    header.extend(block[:8 - len(header)])
                                tail = (tail + block[-1024:])[-1024:]
                                target.write(block)
                        if (total < 20 or not re.fullmatch(rb"%PDF-1\.[0-7]|%PDF-2\.0", header)
                                or not tail.rstrip().endswith(b"%%EOF")):
                            raise _failure("pdf")
                # run_once takes the same protected per-DB lock for parse + transaction.
                return await run_in_threadpool(_import, settings.database, path)
        except HTTPException:
            raise
        except SyncFailure as exc:
            raise _failure(str(exc)) from None
        except (OSError, SQLAlchemyError, OwnerError, ValueError, TimeoutError, ClientDisconnect):
            raise _failure("storage") from None

    return router
