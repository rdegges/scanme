#!/usr/bin/env bash
# Test deploy/scripts/upgrade-postgres.sh: move a deploy/ stack with real data from PostgreSQL 18
# to 19. backend.yml runs it (postgres-upgrade); run it the same way from the repository root:
# .github/scripts/test-postgres-upgrade.sh
#
# It needs Docker and openssl, and no free host port: it starts db, redis, migrate, and api, not
# Caddy. It uses its own project name (SCANME_UPGRADE_TEST_PROJECT, default scanme-pgupgrade)
# and a generated env file, so it never reads deploy/.env or touches another stack, and it
# always removes its containers, volumes, and built images.
#
# On postgres:18 (an overlay changes the db image, and runs the api in development so that the
# demo kit can sign in): run the migrations, seed teammates, an event, and leads through the API
# with the demo kit, and give one lead a note that needs escaping. Then record a snapshot: the
# row count and an md5 of the rows of every table, the roles with their password hashes, the
# grants and default privileges, the columns, constraints, and indexes, the sequences, and the
# alembic version.
#
# What a pass proves, on the committed compose.yaml (postgres:19):
#  1. db refuses to start on the 18 volume, and its log names the upgrade script.
#  2. The upgrade gives the same snapshot on 19, alembic is at head, and the api is healthy
#     in production as the app role. The columns, constraints, and indexes are also the same as
#     in a new install on 19.
#  3. A second run changes nothing.
#  4. --rollback brings back the 18 data as it was, and the upgrade then runs again.
#  5. --remove-old deletes the 18 data only.
#  6. The script refuses a volume with another major or no data, and changes nothing.
# It does not prove the bundled store, Caddy, or the workers on 19; the deploy smoke does that.
set -euo pipefail

repo=$(cd "$(dirname "$0")/../.." && pwd)
deploy="$repo/deploy"
upgrade="$deploy/scripts/upgrade-postgres.sh"
work=$(mktemp -d)
project="${SCANME_UPGRADE_TEST_PROJECT:-scanme-pgupgrade}"
other="$project-other"

export COMPOSE_PROJECT_NAME="$project"
export COMPOSE_ENV_FILES="$work/test.env"
export SCANME_UPGRADE_BACKUP_DIR="$work/backups"
on19="$deploy/compose.yaml"
on18="$deploy/compose.yaml:$work/postgres-18.yaml"
export COMPOSE_FILE="$on18"
compose() { docker compose "$@"; }

step() { printf -- '--- %s\n' "$*"; }
fail() {
  printf 'FAIL: %s\n' "$*" >&2
  exit 1
}

cleanup() {
  status=$?
  if [ "$status" -ne 0 ]; then
    echo "postgres upgrade test failed (exit $status); container state and logs follow" >&2
    compose ps -a || true
    compose logs --no-color --tail 100 || true
  fi
  compose down -v --remove-orphans --rmi local >/dev/null 2>&1 || true
  docker volume rm "${other}_db_data" >/dev/null 2>&1 || true
  rm -rf "$work"
  exit "$status"
}
trap cleanup EXIT

# The documented flow: start from .env.example and fill in each value it names.
cp "$deploy/.env.example" "$work/test.env"
set_env() {
  grep -q "^$1=" "$work/test.env" || fail "deploy/.env.example has no $1= line"
  sed -i.bak "s|^$1=.*|$1=$2|" "$work/test.env"
}
set_env COMPOSE_FILE compose.yaml
set_env SCANME_DOMAIN localhost
set_env JWT_SECRET "$(openssl rand -hex 32)"
set_env POSTGRES_PASSWORD "$(openssl rand -hex 32)"
set_env SCANME_APP_DB_PASSWORD "$(openssl rand -hex 32)"
set_env S3_ACCESS_KEY_ID "$(openssl rand -hex 16)"
set_env S3_SECRET_ACCESS_KEY "$(openssl rand -hex 32)"
set_env SMTP_HOST smtp.example.invalid
set_env EXTRACTION_PROVIDER disabled
# The demo kit's owner and teammates (app/demo/data.py).
set_env ALLOWED_EMAIL_DOMAINS scanme.app,booth-crew.example

cat >"$work/postgres-18.yaml" <<'YAML'
services:
  db:
    image: postgres:18
  api:
    environment:
      ENVIRONMENT: development
      AUTH_DEV_BYPASS: "true"
YAML

psql_db() { compose exec -T db psql -X -At -v ON_ERROR_STOP=1 -U scanme -d scanme "$@"; }

snapshot() {
  psql_db <<'SQL'
SELECT 'database', datname, pg_encoding_to_char(encoding), datcollate, datctype
  FROM pg_database WHERE datname = current_database();
SELECT 'role', rolname, rolsuper, rolcanlogin, rolpassword FROM pg_authid
  WHERE rolname !~ '^pg_' ORDER BY 2;
SELECT 'schema', nspname, nspowner::regrole::text, nspacl::text FROM pg_namespace
  WHERE nspname = 'public';
SELECT 'table', c.relname, x.n, x.h FROM pg_class c, LATERAL (
    SELECT (xpath('/row/n/text()', q))[1]::text AS n, (xpath('/row/h/text()', q))[1]::text AS h
    FROM query_to_xml(format('SELECT count(*) AS n, md5(coalesce(string_agg(t::text, chr(10)
      ORDER BY t::text), '''')) AS h FROM public.%I t', c.relname), false, true, '') AS q) x
  WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'r' ORDER BY 2;
SELECT 'acl', relname, relacl::text FROM pg_class
  WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'S', 'v') ORDER BY 2;
SELECT 'default_acl', pg_get_userbyid(defaclrole), defaclnamespace::regnamespace::text,
  defaclobjtype, defaclacl::text FROM pg_default_acl ORDER BY 2, 3, 4;
SELECT 'sequence', schemaname, sequencename, last_value FROM pg_sequences ORDER BY 2, 3;
SELECT 'alembic', version_num FROM alembic_version;
SQL
  schema scanme
}

# The columns, constraints, and indexes of a database. A restore reads back the CHECK and
# partial-index expressions as pg_dump printed them, and PostgreSQL (18 too) stores a list that it
# prints as `x = ANY ((ARRAY['a'::character varying])::text[])` in the equivalent form
# `x = ANY (ARRAY[('a'::character varying)::text])` when it reads it back. The definitions are
# compared in that second form.
schema() {
  compose exec -T db psql -X -At -v ON_ERROR_STOP=1 -U scanme -d "$1" <<'SQL'
SELECT 'column', table_name, column_name, data_type, column_default, is_nullable
  FROM information_schema.columns WHERE table_schema = 'public' ORDER BY 2, 3;
WITH defs AS (
  SELECT 'constraint' AS kind, conrelid::regclass::text AS owner, conname::text AS name,
      pg_get_constraintdef(oid) AS def
    FROM pg_constraint WHERE connamespace = 'public'::regnamespace
  UNION ALL
  SELECT 'index', indrelid::regclass::text, indexrelid::regclass::text, pg_get_indexdef(indexrelid)
    FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
    WHERE c.relnamespace = 'public'::regnamespace
)
SELECT kind, owner, name, regexp_replace(
    regexp_replace(def, '''([^'']*)''::character varying(?=[,\]])',
      '(''\1''::character varying)::text', 'g'),
    'ANY \(\(ARRAY\[(.*?)\]\)::text\[\]\)', 'ANY (ARRAY[\1])', 'g')
  FROM defs ORDER BY 1, 2, 3;
SQL
}

same_snapshot() { # same_snapshot <case>
  snapshot >"$work/now"
  if ! diff -u "$work/before" "$work/now"; then fail "$1: the data differs from the 18 snapshot"; fi
  echo "the snapshot matches ($(wc -l <"$work/now" | tr -d ' ') lines)"
}

server_major() { psql_db -c 'SHOW server_version_num' | cut -c1-2; }

# Lists the data directories and the marker file in the volume of a project.
volume_ls() {
  docker run --rm --network none -v "${1}_db_data:/v" --entrypoint sh postgres:19 -c \
    'cd /v && ls -d */docker scanme-upgrade-* 2>/dev/null; true'
}
has_dir() { grep -qx "$2" <<<"$(volume_ls "$1")"; } # has_dir <project> <directory>

api_healthy() {
  compose up -d --wait --wait-timeout 180 api
  [ "$(compose exec -T api printenv ENVIRONMENT)" = "$1" ] || fail "the api does not run in $1"
  health=$(compose exec -T api python -c \
    "import urllib.request; print(urllib.request.urlopen('http://localhost:8000/health').read().decode())")
  echo "$health"
  grep -qF '"status":"ok","db":"ok"' <<<"$health" || fail "the api is not healthy"
}

step "boot the stack on postgres:18 and run the migrations"
compose up -d --build --wait --wait-timeout 300 api
[ "$(server_major)" = 18 ] || fail "db does not run PostgreSQL 18"

step "seed data through the API with the demo kit"
compose run --rm --no-deps api python -m app.demo seed
# Quotes, a backslash, a tab, a newline, and non-ASCII text: the dump must escape all of them.
psql_db -c "UPDATE lead SET notes = E'O''Brien said: C:\\\\temp\\\\new\\tline one\\nline two, Zoë, 東京, 😀'
  WHERE id = (SELECT id FROM lead ORDER BY id LIMIT 1)"
snapshot >"$work/before"
for table in app_user event event_custom_field lead; do
  rows=$(grep "^table|$table|" "$work/before" | cut -d'|' -f3)
  [ "${rows:-0}" -gt 0 ] || fail "the seed wrote no rows to $table"
  echo "$table: $rows rows"
done
grep -qF 'line one' <<<"$(psql_db -c "SELECT notes FROM lead WHERE notes LIKE 'O''Brien%'")" ||
  fail "the escaped note was not written"

step "the committed compose.yaml refuses to start db on the 18 volume"
export COMPOSE_FILE="$on19"
if compose up -d --wait --wait-timeout 60 db; then fail "db started on PostgreSQL 19 with 18 data"; fi
compose logs db | grep -F 'deploy/scripts/upgrade-postgres.sh' ||
  fail "the db log does not name the upgrade script"
has_dir "$project" 19/docker && fail "db created a 19 data directory"

step "upgrade"
"$upgrade"
[ "$(server_major)" = 19 ] || fail "db does not run PostgreSQL 19"
same_snapshot "after the upgrade"
head=$(compose run --rm --no-deps migrate alembic heads | awk 'NF { print $1 }')
current=$(psql_db -c 'SELECT version_num FROM alembic_version')
echo "alembic head $head, database at $current"
[ -n "$head" ] && [ "$head" = "$current" ] || fail "alembic is not at head"
api_healthy production
psql_db -c 'CREATE DATABASE scanme_fresh'
password=$(sed -n 's/^POSTGRES_PASSWORD=//p' "$work/test.env")
compose run --rm --no-deps -e \
  "ADMIN_DATABASE_URL=postgresql+asyncpg://scanme:$password@db:5432/scanme_fresh" migrate
schema scanme >"$work/schema-upgraded"
schema scanme_fresh >"$work/schema-new"
psql_db -c 'DROP DATABASE scanme_fresh'
diff -u "$work/schema-new" "$work/schema-upgraded" ||
  fail "the upgraded schema differs from a new install on 19 (- new, + upgraded)"
echo "the schema matches a new install on 19 ($(wc -l <"$work/schema-new" | tr -d ' ') lines)"
ls "$SCANME_UPGRADE_BACKUP_DIR"/postgres-18-*.sql >/dev/null || fail "no dump was kept"
[ "$(stat -c %a "$SCANME_UPGRADE_BACKUP_DIR"/postgres-18-*.sql 2>/dev/null ||
  stat -f %Lp "$SCANME_UPGRADE_BACKUP_DIR"/postgres-18-*.sql)" = 600 ] || fail "the dump is readable by others"

step "a second run changes nothing"
out=$("$upgrade")
echo "$out"
grep -qF 'already upgraded' <<<"$out" || fail "the second run did not say it was done"
same_snapshot "after the second run"

step "--rollback brings back the 18 data"
"$upgrade" --rollback
has_dir "$project" 18/docker || fail "the 18 data is gone"
has_dir "$project" 19/docker && fail "the 19 data was not set aside"
export COMPOSE_FILE="$on18"
compose up -d --wait --wait-timeout 120 db
[ "$(server_major)" = 18 ] || fail "db does not run PostgreSQL 18 after the rollback"
same_snapshot "after the rollback"

step "upgrade again after the rollback"
export COMPOSE_FILE="$on19"
"$upgrade"
same_snapshot "after the second upgrade"
api_healthy production

step "--remove-old deletes the 18 data only"
"$upgrade" --remove-old --yes
has_dir "$project" 18/docker && fail "the 18 data is still there"
has_dir "$project" 19/docker || fail "the 19 data is gone"
compose restart db
compose up -d --wait --wait-timeout 120 db
same_snapshot "after --remove-old"
"$upgrade" | grep -F 'already upgraded' || fail "a run after --remove-old did not say it was done"

step "the script refuses a volume with another major, and changes nothing"
docker volume create --label "com.docker.compose.project=$other" \
  --label com.docker.compose.volume=db_data "${other}_db_data" >/dev/null
docker run --rm --network none -v "${other}_db_data:/v" --entrypoint sh postgres:19 -c \
  'mkdir -p /v/data && echo 17 > /v/data/PG_VERSION'
if out=$(COMPOSE_PROJECT_NAME="$other" "$upgrade" 2>&1); then fail "the script ran on 17 data"; fi
echo "$out"
grep -qF 'not 18 or 19' <<<"$out" || fail "the refusal does not name the problem"
[ -z "$(volume_ls "$other")" ] || fail "the refused run changed the volume"

step "the script refuses a volume with no data"
docker run --rm --network none -v "${other}_db_data:/v" --entrypoint sh postgres:19 -c 'rm -rf /v/data'
if out=$(COMPOSE_PROJECT_NAME="$other" "$upgrade" 2>&1); then fail "the script ran on an empty volume"; fi
echo "$out"
grep -qF 'no PostgreSQL data' <<<"$out" || fail "the refusal does not name the problem"

echo "postgres upgrade test passed"
