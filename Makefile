UV ?= uv
SERVE = $(UV) run --locked --no-sync --directory backend python -m app.serve

.PHONY: run serve build backend-deps frontend-deps backend-check frontend-check smoke privacy check

run: backend-deps build
	$(SERVE)

serve: backend-deps
	$(SERVE)

backend-deps:
	$(UV) sync --project backend --locked

frontend-deps:
	npm --prefix frontend ci --no-audit --no-fund

build: frontend-deps
	npm --prefix frontend run build

backend-check: backend-deps
	$(UV) run --project backend --locked ruff check backend
	$(UV) run --locked --directory backend pytest

frontend-check: frontend-deps
	npm --prefix frontend run typecheck
	npm --prefix frontend test

smoke: backend-deps build
	@set -eu; db_dir=$$(mktemp -d); trap 'rm -rf "$$db_dir"' EXIT; \
	  UV="$(UV)" SCHEDULE_DB_PATH="$$db_dir/test.sqlite3" SCHEDULE_HOST=127.0.0.1 \
	    npm --prefix frontend run test:e2e

privacy:
	python3 infra/check-private-paths.py

check: privacy backend-check frontend-check smoke
