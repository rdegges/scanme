#!/usr/bin/env bash
# Boot the production stack in deploy/ (compose.yaml + compose.storage.yaml) on this machine,
# check it through Caddy, then remove it with its volumes. backend.yml runs it (deploy-smoke);
# run it the same way from the repository root: .github/scripts/deploy-smoke.sh
#
# It needs Docker, curl, and openssl. Caddy publishes host ports 8080 and 8443 (override with
# SCANME_HTTP_PORT and SCANME_HTTPS_PORT), because a CI runner can already use 80 and 443. It
# uses its own project name and a generated env file, so it never reads deploy/.env or touches
# another stack's volumes.
#
# What a pass proves: the images build, the migrations run as the owner role, the API boots
# with ENVIRONMENT=production as the app role and answers through Caddy over HTTPS, developer
# sign-in is off, both workers stay up, and a presigned upload through Caddy reaches the bundled
# store. It does not prove public certificates, SMTP delivery, SSO, or Claude extraction.
set -euo pipefail

repo=$(cd "$(dirname "$0")/../.." && pwd)
deploy="$repo/deploy"
work=$(mktemp -d)
env_file="$work/smoke.env"
export SCANME_HTTP_PORT="${SCANME_HTTP_PORT:-8080}"
export SCANME_HTTPS_PORT="${SCANME_HTTPS_PORT:-8443}"
compose=(docker compose -p scanme-smoke --env-file "$env_file"
  -f "$deploy/compose.yaml" -f "$deploy/compose.storage.yaml")

cleanup() {
  status=$?
  if [ "$status" -ne 0 ]; then
    echo "deploy smoke failed (exit $status); container state and logs follow" >&2
    "${compose[@]}" ps -a || true
    "${compose[@]}" logs --no-color || true
  fi
  "${compose[@]}" down -v --remove-orphans || true
  rm -rf "$work"
  exit "$status"
}
trap cleanup EXIT

# The documented flow: start from .env.example and fill in each value it names.
cp "$deploy/.env.example" "$env_file"
set_env() {
  grep -q "^$1=" "$env_file" || { echo "deploy/.env.example has no $1= line" >&2; exit 1; }
  sed -i.bak "s|^$1=.*|$1=$2|" "$env_file"
}
# Caddy issues an internal certificate for localhost names, so no ACME request leaves.
set_env SCANME_DOMAIN localhost
set_env STORAGE_DOMAIN storage.localhost
set_env JWT_SECRET "$(openssl rand -hex 32)"
set_env POSTGRES_PASSWORD "$(openssl rand -hex 32)"
set_env SCANME_APP_DB_PASSWORD "$(openssl rand -hex 32)"
set_env S3_ACCESS_KEY_ID "$(openssl rand -hex 16)"
set_env S3_SECRET_ACCESS_KEY "$(openssl rand -hex 32)"
# The boot checks need a sign-in method; the API connects to SMTP only to send a code.
set_env EMAIL_PROVIDER smtp
set_env SMTP_HOST smtp.invalid

"${compose[@]}" up -d --build --wait --wait-timeout 420

# The URLs keep port 443, as the phones see them; --connect-to sends them to the published port
# with the same Host header and TLS name.
https() {
  curl -fsSk --retry 10 --retry-delay 3 --retry-all-errors \
    --connect-to "localhost:443:127.0.0.1:$SCANME_HTTPS_PORT" \
    --connect-to "storage.localhost:443:127.0.0.1:$SCANME_HTTPS_PORT" "$@"
}

echo "--- /health through Caddy"
health=$(https https://localhost/health)
echo "$health"
grep -qF '"status":"ok"' <<<"$health"

echo "--- /v1/auth/config: developer sign-in is off"
config=$(https https://localhost/v1/auth/config)
echo "$config"
grep -qF '"dev_bypass":false' <<<"$config"

echo "--- migrate exited 0"
migrate=$("${compose[@]}" ps -aq migrate)
[ -n "$migrate" ]
[ "$(docker inspect -f '{{.State.ExitCode}}' "$migrate")" = 0 ]

echo "--- the workers stay up"
sleep 20
for service in worker marketo-worker; do
  id=$("${compose[@]}" ps -q "$service")
  [ -n "$id" ] || { echo "$service has no running container" >&2; exit 1; }
  state=$(docker inspect -f '{{.State.Status}} restarts={{.RestartCount}}' "$id")
  echo "$service: $state"
  [ "$state" = "running restarts=0" ]
done

echo "--- the bundled store answers through Caddy"
https -o /dev/null https://storage.localhost/health

echo "--- a presigned upload through Caddy keeps its signature"
key=smoke/check.jpg
url=$("${compose[@]}" exec -T api python -c \
  "from app.core.storage import presign_put; print(presign_put('$key')['upload_url'])")
case "$url" in https://storage.localhost/*) ;; *) echo "unexpected upload URL host" >&2; exit 1 ;; esac
printf 'smoke' >"$work/check.jpg"
https -X PUT -H 'Content-Type: image/jpeg' --data-binary @"$work/check.jpg" "$url" -o /dev/null
size=$("${compose[@]}" exec -T api python -c \
  "from app.core.storage import object_size; print(object_size('$key'))")
echo "stored size: $size"
[ "$size" = 5 ]

echo "deploy smoke passed"
