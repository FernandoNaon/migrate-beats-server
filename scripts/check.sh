#!/usr/bin/env bash
# Every server check, the same way CI runs it:
#
#   1. build the real image (the one Railway builds from this Dockerfile)
#   2. run the tests inside it against a throwaway Postgres
#   3. boot the image and make sure it answers
#   4. boot the image BEFORE its database is reachable and make sure it recovers
#
#   ./scripts/check.sh
#
# Needs Docker and nothing else. It uses its own containers and network and removes
# them when it finishes, so it does not touch your dev database or the running API.
set -euo pipefail
cd "$(dirname "$0")/.."

RUN="mb-check-$$"
IMAGE="audiora-server:check"
NET="$RUN-net"
DB="$RUN-db"
API="$RUN-api"
LATE_DB="$RUN-late-db"
LATE_API="$RUN-late-api"

cleanup() {
  docker rm -f "$API" "$DB" "$LATE_API" "$LATE_DB" >/dev/null 2>&1 || true
  docker network rm "$NET" >/dev/null 2>&1 || true
}
trap cleanup EXIT

step() { printf '\n==> %s\n' "$*"; }
fail() { printf '\nFAILED: %s\n' "$*" >&2; exit 1; }

# Not a secret: a database that lives for one run on a private Docker network.
db_url() { echo "postgresql://check:check@$1:5432/audiora_test"; }

start_postgres() {
  docker run --detach --name "$1" --network "$NET" \
    -e POSTGRES_USER=check -e POSTGRES_PASSWORD=check -e POSTGRES_DB=audiora_test \
    postgres:15-alpine >/dev/null
  for _ in $(seq 1 60); do
    # Over TCP on purpose: during first-time setup Postgres only listens on its socket.
    if docker exec "$1" pg_isready --quiet --host 127.0.0.1 --username check --dbname audiora_test; then
      return 0
    fi
    sleep 1
  done
  fail "Postgres did not start"
}

start_api() {  # start_api <container> <database host>
  # FRONTEND_URL ends in a slash on purpose: that is how an address gets pasted into a
  # host's settings, and the site must still be let in.
  docker run --detach --name "$1" --network "$NET" \
    -e DATABASE_URL="$(db_url "$2")" -e FERNET_KEY="$KEY" -e PORT=5000 \
    -e FRONTEND_URL="https://site.example/" \
    "$IMAGE" >/dev/null
}

probe() {  # probe <container>: exits non-zero and says why unless the server is healthy
  docker exec -i "$1" python - <<'PY'
import json
import sys
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:5000"


def call(path, body=None, token=None):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(BASE + path, data=data, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        raw = error.read()
        try:
            return error.code, json.loads(raw)
        except ValueError:
            return error.code, {"not_json": raw[:80].decode(errors="replace")}


def allowed_site(origin):
    """Who the server says may call it, asked the way a browser asks before a request."""
    request = urllib.request.Request(BASE + "/auth/me", method="OPTIONS", headers={
        "Origin": origin, "Access-Control-Request-Method": "POST"})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.headers.get("Access-Control-Allow-Origin")
    except urllib.error.HTTPError as error:
        return f"HTTP {error.code}"


checks = [
    ("database reachable and tables in place", call("/db/health"), (200, "healthy"), lambda r: (r[0], r[1].get("status"))),
    ("session gate is on", call("/auth/me", {}), 401, lambda r: r[0]),
    ("a session lookup reaches its table", call("/auth/me", {}, token="unknown-session"), 401, lambda r: r[0]),
    ("token encryption key loads", call("/auth/tidal/poll", {"login_id": "x"}), (200, True), lambda r: (r[0], r[1].get("expired"))),
    ("record shelf is behind the gate", call("/shelf/records", {}), 401, lambda r: r[0]),
    ("the site is let in, as a browser names it", allowed_site("https://site.example"), "https://site.example", lambda r: r),
    ("another site is not", allowed_site("https://elsewhere.example"), None, lambda r: r),
]
bad = [f"{name}: got {result}" for name, result, expected, read in checks if read(result) != expected]
if bad:
    sys.exit("; ".join(bad))
PY
}

wait_healthy() {  # wait_healthy <container> <seconds>
  for _ in $(seq 1 "$2"); do
    if [ "$(docker inspect --format '{{.State.Running}}' "$1" 2>/dev/null)" != "true" ]; then
      break  # the server process exited
    fi
    if probe "$1" >/dev/null 2>&1; then
      echo "healthy: database reachable, tables in place, session gate on, token encryption key loads, site let in"
      return 0
    fi
    sleep 1
  done
  echo "--- what the probe saw"
  probe "$1" || true
  echo "--- server log"
  docker logs "$1" 2>&1 | tail -60
  fail "the image did not become a healthy server"
}

step "Build the image"
docker build --quiet --tag "$IMAGE" . >/dev/null
KEY="$(docker run --rm "$IMAGE" python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')"

step "Start a throwaway Postgres"
docker network create "$NET" >/dev/null
start_postgres "$DB"

step "Run the tests inside the image"
docker run --rm --network "$NET" \
  -e TEST_DATABASE_URL="$(db_url "$DB")" -e REQUIRE_API_TESTS=1 \
  "$IMAGE" python -m unittest discover -s tests

step "Boot the image and check that it answers"
start_api "$API" "$DB"
wait_healthy "$API" 30

# Production, Dec 2026: a new container could not reach its database for its first
# seconds, gave up creating the new tables and then ran without them.
step "Boot the image before its database is reachable; it has to recover on its own"
start_api "$LATE_API" "$LATE_DB"
sleep 6
start_postgres "$LATE_DB"
wait_healthy "$LATE_API" 90

step "All server checks passed"
