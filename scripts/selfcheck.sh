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
if ! curl -fsS http://127.0.0.1:8099/healthz >/dev/null 2>&1; then
  echo "server failed to start; log:" >&2
  cat "$TMP/server.log" >&2 || true
  exit 1
fi
curl -fsS http://127.0.0.1:8099/ | grep -q "构建池演练"
curl -fsS http://127.0.0.1:8099/api/state \
  | "$PYTHON" -c 'import json,sys; d=json.load(sys.stdin)["state"]; assert d["safe"] and len(d["order"])==3; print("state ok:", d["capacity"], d["used"])'

echo "== live HTTP: withdraw -> wait -> auto restore =="
BASE_URL="http://127.0.0.1:8099" "$PYTHON" - <<'PYCHECK'
import json, sys, time, urllib.request

base = "http://127.0.0.1:8099"

def call(method, path, payload=None):
    data = json.dumps(payload or {}).encode()
    req = urllib.request.Request(
        base + path, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())

# Fresh sample.
call("POST", "/api/demo/reset")
state = call("GET", "/api/state")[1]["state"]
dsp = next(b for b in state["builds"] if b["name"] == "fpga-dsp-core")
video = next(b for b in state["builds"] if b["name"] == "fpga-video-pipe")

# 1) A recorded completion remembers exactly what was returned.
call("POST", f"/api/builds/{dsp['id']}/finish")
state = call("GET", "/api/state")[1]["state"]
rec = next(r for r in state["finish_records"] if r["build_name"] == "fpga-dsp-core")
assert (rec["returned_slots"], rec["returned_licenses"]) == (2, 1), rec
print("finish record ok:", rec["id"], rec["returned_slots"], rec["returned_licenses"])

# 2) Hog the freed units so the withdraw cannot restore yet.
_, body = call("POST", "/api/builds",
               {"name": "hog", "peak_slots": 5, "peak_licenses": 2})
hog = next(b for b in body["state"]["builds"] if b["name"] == "hog")
call("POST", f"/api/builds/{hog['id']}/acquire", {"slots": 4, "licenses": 2})

# 3) Withdraw -> waiting (one-deep queue, no resources held).
status, body = call("POST", f"/api/finish-records/{rec['id']}/withdraw")
assert status == 200 and body["result"]["outcome"] == "waiting", body
assert body["state"]["waiting"]["record_id"] == rec["id"]
dsp_after = next(b for b in body["state"]["builds"] if b["id"] == dsp["id"])
assert dsp_after["status"] == "finished" and dsp_after["alloc_slots"] == 0
print("waiting ok, reason:", body["result"]["reason"][:48], "...")

# 4) Repeat submission is idempotent.
_, body = call("POST", f"/api/finish-records/{rec['id']}/withdraw")
assert body["result"]["duplicate"] is True and body["result"]["outcome"] == "waiting"

# 5) Stale record ids stop working after a reload (queue cancelled).
call("POST", "/api/demo/reset")
status, body = call("POST", f"/api/finish-records/{rec['id']}/withdraw")
assert status == 409 and "旧记录已失效" in body["error"], body
print("reset invalidation ok")

# 6) Rebuild the wait, then let the service auto-restore it.
state = call("GET", "/api/state")[1]["state"]
dsp = next(b for b in state["builds"] if b["name"] == "fpga-dsp-core")
call("POST", f"/api/builds/{dsp['id']}/finish")
state = call("GET", "/api/state")[1]["state"]
rec = next(r for r in state["finish_records"] if r["build_name"] == "fpga-dsp-core")
_, body = call("POST", "/api/builds",
               {"name": "hog", "peak_slots": 5, "peak_licenses": 2})
hog = next(b for b in body["state"]["builds"] if b["name"] == "hog")
call("POST", f"/api/builds/{hog['id']}/acquire", {"slots": 4, "licenses": 2})
_, body = call("POST", f"/api/finish-records/{rec['id']}/withdraw")
assert body["result"]["outcome"] == "waiting"
call("POST", f"/api/builds/{hog['id']}/acquire", {"slots": 1, "licenses": 0})
call("POST", f"/api/builds/{hog['id']}/finish")

# The background worker (or the post-mutation pump) must restore dsp.
deadline = time.time() + 8
while time.time() < deadline:
    state = call("GET", "/api/state")[1]["state"]
    if state["waiting"] is None:
        break
    time.sleep(0.2)
assert state["waiting"] is None, state
dsp_after = next(b for b in state["builds"] if b["id"] == dsp["id"])
assert dsp_after["status"] == "running"
assert (dsp_after["alloc_slots"], dsp_after["alloc_licenses"]) == (2, 1)
# Other builds kept their holdings.
video_after = next(b for b in state["builds"] if b["name"] == "fpga-video-pipe")
assert (video_after["alloc_slots"], video_after["alloc_licenses"]) == (1, 2)
assert state["safe"] is True
print("auto restore ok: dsp back to 2/1, state safe =", state["safe"])
PYCHECK

echo "live smoke ok"
