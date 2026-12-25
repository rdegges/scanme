#!/usr/bin/env bash
# Boot the production stack in deploy/ (compose.yaml + compose.storage.yaml) on this machine,
# check it through Caddy, run one badge capture end to end, then remove it with its volumes.
# backend.yml runs it (deploy-smoke); run it the same way from the repository root:
# .github/scripts/deploy-smoke.sh
#
# It needs Docker, curl, and openssl. Caddy publishes host ports 8080 and 8443 (override with
# SCANME_HTTP_PORT and SCANME_HTTPS_PORT), because a CI runner can already use 80 and 443. It
# uses its own project name (scanme-smoke; override with SCANME_SMOKE_PROJECT) and a generated
# env file, so it never reads deploy/.env or touches another stack's volumes.
# deploy-smoke.compose.yaml (next to this script) adds Mailpit, which requires STARTTLS with a
# certificate from a throwaway CA, and a stand-in for the Anthropic API (anthropic-stub.py).
#
# What a pass proves: the images build, the migrations run as the owner role, the API boots
# with ENVIRONMENT=production as the app role and answers through Caddy over HTTPS, developer
# sign-in is off, both workers stay up, and a presigned upload through Caddy reaches the bundled
# store. Then, through Caddy: an email code goes out over verified STARTTLS and signs in the
# first user as owner, a badge photo goes through a presigned upload, the API queues its
# extraction in Redis, the worker reads the photo from the store, calls the claude provider,
# and writes the reply to the lead, and the CSV export has the lead. Then the api is recreated
# trusting a different CA, and refuses to send a code to Mailpit: the request answers 503 with
# the documented body, the log has the certificate error, and Mailpit gets no message. Last, an
# unexpected server error (a revoked table privilege) answers 500, and the POST right after it
# reaches the api through Caddy: no 502. It does not prove public certificates, a real mail
# relay, SSO, or what the real Anthropic API answers.
set -euo pipefail

repo=$(cd "$(dirname "$0")/../.." && pwd)
deploy="$repo/deploy"
work=$(mktemp -d)
env_file="$work/smoke.env"
export SCANME_HTTP_PORT="${SCANME_HTTP_PORT:-8080}"
export SCANME_HTTPS_PORT="${SCANME_HTTPS_PORT:-8443}"
compose=(docker compose -p "${SCANME_SMOKE_PROJECT:-scanme-smoke}" --env-file "$env_file"
  -f "$deploy/compose.yaml" -f "$deploy/compose.storage.yaml"
  -f "$repo/.github/scripts/deploy-smoke.compose.yaml")
# The overlay's mounts: compose resolves relative paths from deploy/, so these are absolute.
export SMOKE_SCRIPTS_DIR="$repo/.github/scripts"
export SMOKE_TLS_DIR="$work/tls"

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
# Email codes go to Mailpit, which refuses mail before STARTTLS.
set_env EMAIL_PROVIDER smtp
set_env SMTP_HOST mailpit
set_env SMTP_PORT 1025
# The real claude provider, pointed at anthropic-stub.py by the overlay. The stub accepts only
# this key.
set_env EXTRACTION_PROVIDER claude
set_env ANTHROPIC_API_KEY "smoke-$(openssl rand -hex 16)"

# A throwaway CA and a certificate for the name mailpit. The api trusts only this CA
# (SSL_CERT_FILE in the overlay), so STARTTLS verifies the chain and the name. The extensions
# satisfy the strict X.509 checks that Python's default context turns on.
mkdir -p "$SMOKE_TLS_DIR/ca" "$SMOKE_TLS_DIR/mailpit"
ec=(-newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes)
openssl req -x509 "${ec[@]}" -days 1 -subj "/CN=scanme deploy smoke CA" \
  -keyout "$work/ca-key.pem" -out "$SMOKE_TLS_DIR/ca/ca.pem" \
  -addext "basicConstraints=critical,CA:TRUE" \
  -addext "keyUsage=critical,keyCertSign,cRLSign" \
  -addext "subjectKeyIdentifier=hash"
openssl req "${ec[@]}" -subj "/CN=mailpit" \
  -keyout "$SMOKE_TLS_DIR/mailpit/key.pem" -out "$work/mailpit.csr"
printf '%s\n' "basicConstraints=critical,CA:FALSE" "keyUsage=critical,digitalSignature" \
  "extendedKeyUsage=serverAuth" "subjectAltName=DNS:mailpit" \
  "subjectKeyIdentifier=hash" "authorityKeyIdentifier=keyid" >"$work/mailpit.ext"
openssl x509 -req -in "$work/mailpit.csr" -days 1 -CA "$SMOKE_TLS_DIR/ca/ca.pem" \
  -CAkey "$work/ca-key.pem" -CAserial "$work/ca.srl" -CAcreateserial \
  -extfile "$work/mailpit.ext" -out "$SMOKE_TLS_DIR/mailpit/cert.pem"
# For the negative check at the end: an impostor CA with the same name and its own key. It did
# not sign Mailpit's certificate, so an api that trusts only this CA must refuse the chain.
openssl req -x509 "${ec[@]}" -days 1 -subj "/CN=scanme deploy smoke CA" \
  -keyout "$work/untrusted-ca-key.pem" -out "$SMOKE_TLS_DIR/ca/untrusted-ca.pem" \
  -addext "basicConstraints=critical,CA:TRUE" \
  -addext "keyUsage=critical,keyCertSign,cRLSign" \
  -addext "subjectKeyIdentifier=hash"
# The containers run as other users. A throwaway key for one run may be world-readable.
chmod 755 "$work" "$SMOKE_TLS_DIR" "$SMOKE_TLS_DIR/ca" "$SMOKE_TLS_DIR/mailpit"
chmod 644 "$SMOKE_TLS_DIR"/ca/*.pem "$SMOKE_TLS_DIR"/mailpit/*.pem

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

# --- One badge capture, end to end, through Caddy.
# No retries here: a repeated POST is not the same request (a second code start is throttled).
# A failed request prints its body.
call() {
  local out
  if ! out=$(curl -sS -k --fail-with-body \
    --connect-to "localhost:443:127.0.0.1:$SCANME_HTTPS_PORT" \
    --connect-to "storage.localhost:443:127.0.0.1:$SCANME_HTTPS_PORT" "$@"); then
    printf 'request failed: %s\n%s\n' "${*: -1}" "$out" >&2
    return 1
  fi
  printf '%s' "$out"
}
api() { call -H 'Content-Type: application/json' "$@"; }
# The first string value of a JSON key. Enough for the IDs and tokens below.
field() { grep -o "\"$1\":\"[^\"]*\"" <<<"$2" | head -1 | cut -d'"' -f4; }
new_uuid() {
  local h
  h=$(openssl rand -hex 16)
  echo "${h:0:8}-${h:8:4}-4${h:13:3}-a${h:17:3}-${h:20:12}"
}
# Mailpit's API is on the compose network only; the api container has Python.
mailpit_get() {
  "${compose[@]}" exec -T api python -c "import urllib.request; \
print(urllib.request.urlopen('http://mailpit:8025/api/v1/$1').read().decode())"
}
mailpit_latest() { mailpit_get message/latest; }

echo "--- email sign-in: the code goes out over STARTTLS to Mailpit"
email=owner@example.com
start=$(api -X POST -d "{\"email\":\"$email\"}" https://localhost/v1/auth/email/start)
auth_request_id=$(field auth_request_id "$start")
[ -n "$auth_request_id" ] || { echo "no auth_request_id: $start" >&2; exit 1; }
message=""
for _ in $(seq 1 20); do
  message=$(mailpit_latest 2>/dev/null) && break
  sleep 1
done
grep -qF "\"Address\":\"$email\"" <<<"$message" || { echo "no message to $email" >&2; exit 1; }
code=$(grep -o 'verification code is [0-9]*' <<<"$message" | head -1 | grep -o '[0-9]*$')
[ -n "$code" ] || { echo "no code in the message" >&2; exit 1; }
echo "Mailpit has the message to $email"

echo "--- email sign-in: verify the code; the first user is the owner"
tokens=$(api -X POST -d "{\"auth_request_id\":\"$auth_request_id\",\"code\":\"$code\"}" \
  https://localhost/v1/auth/email/verify)
token=$(field access_token "$tokens")
[ -n "$token" ] || { echo "verify returned no access token" >&2; exit 1; }
bearer=(-H "Authorization: Bearer $token")
me=$(api "${bearer[@]}" https://localhost/v1/me)
echo "$me"
grep -qF '"role":"owner"' <<<"$me"

echo "--- create an event"
event=$(api "${bearer[@]}" -X POST \
  -d '{"name":"Deploy smoke","timezone":"UTC","starts_at":"2026-01-01"}' https://localhost/v1/events)
event_id=$(field id "$event")
[ -n "$event_id" ] || { echo "no event id: $event" >&2; exit 1; }
echo "event $event_id"

echo "--- upload a badge photo through the storage domain"
upload=$(api "${bearer[@]}" -X POST -d '{"content_type":"image/jpeg","ext":"jpg"}' \
  https://localhost/v1/uploads)
upload_url=$(field upload_url "$upload")
object_key=$(field object_key "$upload")
case "$upload_url" in https://storage.localhost/*) ;; *) echo "unexpected upload URL host" >&2; exit 1 ;; esac
call -X PUT -H 'Content-Type: image/jpeg' -o /dev/null \
  --data-binary @"$repo/server/eval/images/img01_clean_card_full.jpg" "$upload_url"
echo "uploaded $object_key"

echo "--- capture a photo lead (Idempotency-Key)"
lead=$(api "${bearer[@]}" -X POST -H "Idempotency-Key: $(new_uuid)" \
  -d "{\"client_uuid\":\"$(new_uuid)\",\"captured_at\":\"$(date -u +%Y-%m-%dT%H:%M:%SZ)\",\
\"source_type\":\"photo\",\"image_object_key\":\"$object_key\"}" \
  "https://localhost/v1/events/$event_id/leads")
lead_id=$(field id "$lead")
[ -n "$lead_id" ] || { echo "no lead id: $lead" >&2; exit 1; }
grep -qF '"extraction_state":"pending"' <<<"$lead"
echo "lead $lead_id is pending extraction"

echo "--- the worker reads the photo through the claude provider (the Anthropic stub)"
extraction=""
for _ in $(seq 1 60); do
  extraction=$(api "${bearer[@]}" "https://localhost/v1/leads/$lead_id/extraction")
  grep -qF '"extraction_state":"pending"' <<<"$extraction" || break
  sleep 1
done
echo "$extraction"
for pair in '"extraction_state":"done"' '"job_state":"done"' '"needs_review":false' \
  '"model_used":"claude-sonnet-4-6"'; do
  grep -qF "$pair" <<<"$extraction" || { echo "extraction has no $pair" >&2; exit 1; }
done
lead=$(api "${bearer[@]}" "https://localhost/v1/leads/$lead_id")
for pair in '"email":"grace.hopper@example.com"' '"first_name":"Grace"' '"last_name":"Hopper"' \
  '"company":"Smoke Test Labs"' '"job_title":"Rear Admiral"' '"country":"United States"'; do
  grep -qF "$pair" <<<"$lead" || { echo "the lead has no $pair: $lead" >&2; exit 1; }
done
echo "the stub's contact fields are on the lead"

echo "--- the CSV export has the lead"
csv=$(call "${bearer[@]}" "https://localhost/v1/events/$event_id/export?format=csv")
head -1 <<<"$csv"
grep -F 'grace.hopper@example.com' <<<"$csv"
grep -qF 'Grace,Hopper,grace.hopper@example.com,Rear Admiral,Smoke Test Labs,' <<<"$csv"

# --- Negative check: the api refuses a mail server whose certificate it does not trust.
echo "--- an untrusted mail certificate: the api refuses to send the code"
# Recreate only the api, trusting only the impostor CA. Mailpit keeps its certificate.
SMOKE_API_CA=untrusted-ca.pem "${compose[@]}" up -d --no-deps --wait --wait-timeout 120 api
trusted=$("${compose[@]}" exec -T api printenv SSL_CERT_FILE)
echo "the api now trusts only $trusted"
[ "$trusted" = /tls/ca/untrusted-ca.pem ]
mailpit_total() { mailpit_get messages | grep -o '"total":[0-9]*' | cut -d: -f2; }
before=$(mailpit_total)
[ -n "$before" ] || { echo "no message count from Mailpit" >&2; exit 1; }
# The failed send stores no code, so the second try is a 503 again, not a 429. No retries: a
# 502 here fails the smoke.
not_sent='{"detail":"could not send the sign-in code; try again later, or ask your administrator to check the mail server settings"}'
for attempt in 1 2; do
  http_status=$(curl -sS -k -o "$work/start.json" -w '%{http_code}' \
    --connect-to "localhost:443:127.0.0.1:$SCANME_HTTPS_PORT" \
    -H 'Content-Type: application/json' -X POST -d '{"email":"untrusted-ca@example.com"}' \
    https://localhost/v1/auth/email/start)
  body=$(cat "$work/start.json")
  echo "attempt $attempt: HTTP $http_status $body"
  [ "$http_status" = 503 ] || { echo "expected HTTP 503, got $http_status" >&2; exit 1; }
  [ "$body" = "$not_sent" ] || { echo "unexpected body" >&2; exit 1; }
done
api_log=$("${compose[@]}" logs --no-color api)
grep -F 'starttls failed (SSLCertVerificationError: [SSL: CERTIFICATE_VERIFY_FAILED]' \
  <<<"$api_log" || { echo "the api log has no certificate verification failure" >&2; exit 1; }
starts=$(grep -cF '"POST /v1/auth/email/start HTTP/1.1" 503' <<<"$api_log" || true)
echo "email starts that reached the api: $starts, each a 503"
[ "$starts" = 2 ]
after=$(mailpit_total)
echo "Mailpit messages: $before before, $after after"
[ "$after" = "$before" ]

# --- An unexpected server error must not break the next request.
echo "--- after an unhandled 500, the next POST reaches the api (no 502)"
# Revoke the app role's privileges on one table, so an email start fails with a database error
# that nothing handles. The api answers 500 and keeps the connection open. Before, uvicorn closed
# it, Caddy sent the next request on it, and answered 502: Caddy does not retry a POST. Each
# curl sends the second POST right after the first, on the same connection to Caddy.
psql_owner() {
  "${compose[@]}" exec -T db psql -U scanme -d scanme -v ON_ERROR_STOP=1 -qc "$1"
}
psql_owner 'REVOKE ALL ON auth_request FROM scanme_app'
rounds=20
pairs=$(for i in $(seq 1 "$rounds"); do
  curl -sS -k -o /dev/null -w '%{http_code}\n' \
    --connect-to "localhost:443:127.0.0.1:$SCANME_HTTPS_PORT" \
    -H 'Content-Type: application/json' -X POST -d "{\"email\":\"error-$i@example.com\"}" \
    https://localhost/v1/auth/email/start \
    --next -sS -k -o /dev/null -w '%{http_code}\n' \
    --connect-to "localhost:443:127.0.0.1:$SCANME_HTTPS_PORT" \
    -H 'Content-Type: application/json' -X POST -d '{"refresh_token":"not-a-token"}' \
    https://localhost/v1/auth/refresh | paste -sd' ' -
done)
psql_owner 'GRANT SELECT, INSERT, UPDATE, DELETE ON auth_request TO scanme_app'
echo "status pairs (email start, then refresh): $(sort <<<"$pairs" | uniq -c | xargs)"
[ "$(grep -cx '500 401' <<<"$pairs")" = "$rounds" ] ||
  { echo "expected $rounds pairs of 500 then 401" >&2; exit 1; }
api_log=$("${compose[@]}" logs --no-color api)
refreshes=$(grep -cF '"POST /v1/auth/refresh HTTP/1.1" 401' <<<"$api_log" || true)
echo "refresh requests that reached the api: $refreshes"
[ "$refreshes" = "$rounds" ]
grep -qF 'unhandled error in POST /v1/auth/email/start' <<<"$api_log" ||
  { echo "the api log has no unhandled-error line" >&2; exit 1; }

echo "deploy smoke passed"
