FROM docker.io/library/node:24-bookworm-slim AS frontend-build
WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/index.html frontend/tsconfig.json frontend/vite.config.ts ./
COPY frontend/src ./src
COPY frontend/mini ./mini
RUN npm run build

FROM docker.io/library/python:3.14-slim-bookworm AS backend-deps
ENV UV_PROJECT_ENVIRONMENT=/opt/venv UV_PYTHON_DOWNLOADS=never
WORKDIR /build/backend
COPY backend/pyproject.toml backend/uv.lock ./
RUN pip install --no-cache-dir uv==0.11.26 && uv sync --locked --no-dev

FROM docker.io/library/python:3.14-slim-bookworm
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    SCHEDULE_HOST=0.0.0.0 SCHEDULE_DB_PATH=/app/data/schedule.sqlite3
RUN install -d -m 0700 -o 10001 -g 10001 /app/data
WORKDIR /app/backend
COPY --from=backend-deps /opt/venv /opt/venv
COPY --from=frontend-build /build/frontend/dist /app/frontend/dist
COPY backend/alembic.ini ./
COPY backend/app ./app
COPY backend/migrations ./migrations
USER 10001:10001
EXPOSE 8765
CMD ["python", "-m", "app.serve"]
