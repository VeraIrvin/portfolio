from contextlib import asynccontextmanager

from alembic.runtime.migration import MigrationContext
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.calendar_api import calendar_router
from app.calendar_store import calendar_settings
from app.config import BASE_PATH, Settings
from app.db import Category, create_db_engine
from app.meeting_api import meeting_router
from app.migration import current_head
from app.work_calendar import load_work_calendar

MINI_PATH = f"{BASE_PATH}/mini"
OWNER_API = f"{BASE_PATH}/api/owner"
MINI_CSP = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    holidays = load_work_calendar(settings.work_calendar)
    engine = create_db_engine(settings.database)
    head = current_head()

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        try:
            yield
        finally:
            engine.dispose()

    app = FastAPI(
        lifespan=lifespan,
        redirect_slashes=False,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.include_router(calendar_router(settings, engine, holidays))
    app.include_router(meeting_router(settings, engine, holidays))

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request: Request, _exc: RequestValidationError) -> Response:
        return JSONResponse({"detail": "Invalid request"}, status_code=422)

    @app.middleware("http")
    async def response_headers(request: Request, call_next):
        path = request.url.path
        is_owner = path == OWNER_API or path.startswith(f"{OWNER_API}/")
        is_mini = path == MINI_PATH or path.startswith(f"{MINI_PATH}/")
        if is_owner:
            response = JSONResponse(
                {"detail": "Authentication required"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        else:
            response = await call_next(request)
        if path == BASE_PATH or path.startswith(f"{BASE_PATH}/"):
            response.headers["X-Robots-Tag"] = "noindex, nofollow"
            response.headers["Cache-Control"] = "no-store"
        if is_owner or is_mini:
            response.headers["Referrer-Policy"] = "no-referrer"
            response.headers["X-Content-Type-Options"] = "nosniff"
        if is_mini:
            response.headers["Content-Security-Policy"] = MINI_CSP
        return response

    @app.get("/healthz")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    def ready() -> Response:
        if settings.database.is_file():
            try:
                with engine.connect() as connection:
                    heads = MigrationContext.configure(connection).get_current_heads()
                    if heads == (head,):
                        connection.execute(select(Category.id).limit(0))
                        connection.execute(select(calendar_settings.c.id).limit(0))
                        return JSONResponse({"status": "ready"})
            except SQLAlchemyError:
                pass
        return JSONResponse({"status": "unavailable"}, status_code=503)

    @app.get(BASE_PATH)
    def canonical_schedule() -> Response:
        return RedirectResponse(f"{BASE_PATH}/", status_code=308)

    @app.get(f"{BASE_PATH}/")
    def schedule() -> Response:
        index = settings.frontend / "index.html"
        if not index.is_file():
            return JSONResponse({"detail": "Schedule unavailable"}, status_code=503)
        return FileResponse(index, media_type="text/html")

    @app.get(MINI_PATH)
    def canonical_mini() -> Response:
        return RedirectResponse(f"{MINI_PATH}/", status_code=308)

    @app.get(f"{MINI_PATH}/")
    def mini_app() -> Response:
        return PlainTextResponse("Telegram Mini App is no longer available.")

    assets = settings.frontend / "assets"
    if assets.is_dir():
        app.mount(f"{BASE_PATH}/assets", StaticFiles(directory=assets), name="schedule-assets")

    return app
