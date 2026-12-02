#!/usr/bin/env bash
# Local self-check used before delivery.
# Runs unit/HTTP/concurrency tests, then the CLI walk, then a live UIC smoke test
# if a browser is available.
set -euo pipefail

cd "$(dirname "$0")/.."

PYTHON="${PYTHON:-python3}"

echo "== pytest =="
"$PYTHON" -m pytest

echo "== CLI: demo =="
"$PYTHON" -m build_pool.cli demo

echo "== CLI: walk (order must complete and release everything) =="
"$PYTHON" -m build_pool.cli walk

echo "== live HTTP smoke =="
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
POOL_DATABASE="$TMP/pool.sqlite3" PYTHONPATH="$(pwd)" \
  "$PYTHON" -m gunicorn --bind 127.0.0.1:8099 --workers 2 --threads 2 \
  --access-logfile - 'build_pool.app:create_app()' >"$TMP/server.log" 2>&1 &
SERVER_PID=$!
trap 'kill "$SERVER_PID" 2>/dev/null || true; rm -rf "$TMP"' EXIT
for _ in $(seq 1 40); do
  curl -fsS http://127.0.0.1:8099/healthz >/dev/null 2>&1 && break
  sleep 0.25
done
curl -fsS http://127.0.0.1:8099/ | grep -q "构建池演练"
curl -fsS http://127.0.0.1:8099/api/state \
  | "$PYTHON" -c 'import json,sys; d=json.load(sys.stdin)["state"]; assert d["safe"] and len(d["order"])==3; print("state ok:", d["capacity"], d["used"])'
echo "live smoke ok"
