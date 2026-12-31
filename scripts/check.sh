#!/usr/bin/env bash
# Every server check, the same way CI runs it:
#
#   1. build the real image (the one Railway builds from this Dockerfile)
#   2. run the tests inside it against a throwaway Postgres
#   3. boot the image and make sure it answers
#
#   ./scripts/check.sh
#
# Needs Docker and nothing else. It uses its own containers and network and removes
# them when it finishes, so it does not touch your dev database or the running API.
set -euo pipefail
cd "$(dirname "$0")/.."

RUN="mb-check-$$"
IMAGE="migrate-beats-server:check"
NET="$RUN-net"
DB="$RUN-db"
API="$RUN-api"
# Not a secret: a database that lives for one run on a private Docker network.
DB_URL="postgresql://check:check@$DB:5432/migrate_beats_test"

cleanup() {
  docker rm -f "$API" "$DB" >/dev/null 2>&1 || true
  docker network rm "$NET" >/dev/null 2>&1 || true
}
trap cleanup EXIT

step() { printf '\n==> %s\n' "$*"; }
fail() { printf '\nFAILED: %s\n' "$*" >&2; exit 1; }

step "Build the image"
docker build --quiet --tag "$IMAGE" . >/dev/null

step "Start a throwaway Postgres"
docker network create "$NET" >/dev/null
docker run --detach --name "$DB" --network "$NET" \
  -e POSTGRES_USER=check -e POSTGRES_PASSWORD=check -e POSTGRES_DB=migrate_beats_test \
  postgres:15-alpine >/dev/null
ready=""
for _ in $(seq 1 60); do
  # Over TCP on purpose: during first-time setup Postgres only listens on its socket.
  if docker exec "$DB" pg_isready --quiet --host 127.0.0.1 --username check --dbname migrate_beats_test; then
    ready=1
    break
  fi
  sleep 1
done
[ -n "$ready" ] || fail "Postgres did not start"

step "Run the tests inside the image"
docker run --rm --network "$NET" \
  -e TEST_DATABASE_URL="$DB_URL" -e REQUIRE_API_TESTS=1 \
  "$IMAGE" python -m unittest discover -s tests

step "Boot the image and check that it answers"
KEY="$(docker run --rm "$IMAGE" python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')"
docker run --detach --name "$API" --network "$NET" \
  -e DATABASE_URL="$DB_URL" -e FERNET_KEY="$KEY" -e PORT=5000 \
  "$IMAGE" >/dev/null

probe() {
  docker exec -i "$API" python - <<'PY'
import json
import sys
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:5000"


def call(path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(BASE + path, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"{}")


checks = [
    ("database reachable", call("/db/health"), (200, "healthy"), lambda r: (r[0], r[1].get("status"))),
    ("session gate is on", call("/auth/me", {}), 401, lambda r: r[0]),
    ("token encryption key loads", call("/auth/tidal/poll", {"login_id": "x"}), (200, True), lambda r: (r[0], r[1].get("expired"))),
]
bad = [f"{name}: got {result}" for name, result, expected, read in checks if read(result) != expected]
if bad:
    sys.exit("; ".join(bad))
PY
}

booted=""
for _ in $(seq 1 30); do
  if [ "$(docker inspect --format '{{.State.Running}}' "$API" 2>/dev/null)" != "true" ]; then
    break  # the server process exited
  fi
  if probe >/dev/null 2>&1; then
    booted=1
    break
  fi
  sleep 1
done
if [ -z "$booted" ]; then
  echo "--- what the probe saw"
  probe || true
  echo "--- server log"
  docker logs "$API" 2>&1 | tail -60
  fail "the image did not boot into a healthy server"
fi
echo "healthy: database reachable, session gate on, token encryption key loads"

step "All server checks passed"
