#!/usr/bin/env bash
# Run only on a development/CI Linux host matching the production architecture/libc.
set -euo pipefail
cd "$(dirname "$0")/.."
out="${1:?Usage: build-worker.sh OUTPUT_DIRECTORY}"
mkdir -p "$out"
out="$(realpath "$out")"
[[ ! -e "$out/worker" ]] || { echo 'Worker output already exists' >&2; exit 2; }
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
export UV_PYTHON_INSTALL_DIR="$work/python"
python_version=3.14.6
uv python install "$python_version"
python_dir="$(dirname "$(dirname "$(uv python find --managed-python "$python_version")")")"
mkdir -p "$out/worker/bin"
cp -a "$python_dir" "$out/worker/python"
uv export --project backend --locked --no-dev --no-emit-project --format requirements-txt > "$work/requirements.txt"
uv pip install --python "$out/worker/python/bin/python3.14" --target "$out/worker/site-packages" \
  --require-hashes -r "$work/requirements.txt"
# Only versionable, preflight-checked application files enter the artifact.
python3 infra/check-private-paths.py
git ls-files --cached --others --exclude-standard -z -- \
  backend/app backend/migrations backend/alembic.ini backend/pyproject.toml backend/uv.lock |
  sort -zu | tar -cf - --null -T - | tar -xf - -C "$out"
cat > "$out/worker/bin/drive-worker" <<'SH'
#!/bin/sh
set -eu
root=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
export PYTHONPATH="$root/worker/site-packages:$root/backend"
export PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
exec "$root/worker/python/bin/python3.14" -m app.drive_sync "$@"
SH
chmod 0755 "$out/worker/bin/drive-worker"
