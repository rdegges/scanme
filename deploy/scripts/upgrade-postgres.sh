#!/usr/bin/env bash
# Move the database of a deploy/ stack from PostgreSQL 18 to 19 ("Upgrading PostgreSQL 18 → 19"
# in docs/self-hosting.md). Run it after `git pull`, from any directory:
#
#   deploy/scripts/upgrade-postgres.sh               upgrade; the 18 data stays in the volume
#   deploy/scripts/upgrade-postgres.sh --rollback    set the 19 data aside, to run postgres:18 again
#   deploy/scripts/upgrade-postgres.sh --remove-old  delete the 18 data, after you checked 19
#
# The upgrade is a dump and a restore. The postgres images keep each major in its own directory
# of the db volume (18/docker, 19/docker), so the 18 data is only read, never written:
#
#  1. Refuse unless compose.yaml runs postgres:19 and the volume holds 18 data and no other major.
#  2. Build the images, then stop the stack.
#  3. Start postgres:18 on its data and an empty postgres:19 next to it. Neither has a network;
#     they share a socket directory.
#  4. Dump with the pg_dumpall of 19 (the release notes ask for the new client), restore into 19
#     with ON_ERROR_STOP, and compare the row count of every table in every database.
#  5. Start db on 19, run `alembic upgrade head` in the migrate service, and start the services
#     that ran before.
#
# A marker file in the volume records the state: a second run changes nothing, and a run after a
# failure starts again from the 18 data. The dump stays in deploy/backups/ (git-ignored; set
# SCANME_UPGRADE_BACKUP_DIR for another directory). It holds every lead and the password hashes,
# so only its owner can read it.
#
# docker compose runs in deploy/ and reads deploy/.env, as `docker compose up` does there. The
# standard COMPOSE_PROJECT_NAME, COMPOSE_FILE, and COMPOSE_ENV_FILES variables select another
# stack; .github/scripts/test-postgres-upgrade.sh does that.
set -euo pipefail

from=18
to=19
old_image="postgres:$from"
new_image="postgres:$to"
root=/var/lib/postgresql
marker="scanme-upgrade-$from-to-$to"
docs="docs/self-hosting.md, \"Upgrading PostgreSQL $from → $to\""

deploy=$(cd "$(dirname "$0")/.." && pwd)
backups="${SCANME_UPGRADE_BACKUP_DIR:-$deploy/backups}"
cd "$deploy"

say() { printf 'upgrade-postgres: %s\n' "$*"; }
die() {
  printf 'upgrade-postgres: %s\n' "$*" >&2
  exit 1
}
usage() {
  sed -n '4,7p' "$0" | sed 's/^# *//'
  exit "$1"
}

mode=upgrade
yes=false
for arg in "$@"; do
  case "$arg" in
    --rollback) mode=rollback ;;
    --remove-old) mode=remove-old ;;
    --yes) yes=true ;;
    -h | --help) usage 0 ;;
    *) usage 1 >&2 ;;
  esac
done

compose() { docker compose "$@"; }

# --- The stack, and what its db volume holds.
project=$(compose config | sed -n 's/^name: //p' | head -1)
[ -n "$project" ] || die "docker compose config failed in $deploy; check deploy/.env"
image=$(compose config --images db)
user=$(compose config db | sed -n 's/^ *POSTGRES_USER: *//p' | tr -d '"')
user=${user:-postgres}
volume=$(docker volume ls -q --filter "label=com.docker.compose.project=$project" \
  --filter "label=com.docker.compose.volume=db_data")
[ -n "$volume" ] || die "project $project has no db_data volume. A new deployment needs no upgrade: docker compose up -d"
[ "$(wc -l <<<"$volume")" -eq 1 ] || die "project $project has more than one db_data volume: $volume"

docker image inspect "$new_image" >/dev/null 2>&1 || docker pull -q "$new_image" >/dev/null

# Runs a shell command in a throwaway container, in the volume (mounted at /var/lib/postgresql).
# The command reads the marker file's name from $marker.
in_volume() {
  docker run --rm --network none -v "$volume:$root" -w "$root" -e marker="$marker" \
    --entrypoint sh "$new_image" -c "$1"
}

read_state() {
  # One line per data directory ("<directory> <major>"), and "marker <state>" if it exists.
  # shellcheck disable=SC2016 # the container expands these
  state=$(in_volume 'for f in PG_VERSION data/PG_VERSION */docker/PG_VERSION; do
      [ -s "$f" ] && printf "%s %s\n" "$(dirname "$f")" "$(cat "$f")"
    done
    [ -f "$marker" ] && printf "marker %s\n" "$(head -1 "$marker" | cut -d" " -f1)"
    true')
  has_old=false
  has_new=false
  grep -qx "$from/docker $from" <<<"$state" && has_old=true
  grep -qx "$to/docker $to" <<<"$state" && has_new=true
  marked=$(sed -n 's/^marker //p' <<<"$state")
  others=$(grep -v -e '^marker ' -e "^$from/docker $from\$" -e "^$to/docker $to\$" <<<"$state" || true)
}

stop_stack() {
  say "stopping the $project stack"
  compose stop
  local left
  left=$(docker ps --filter "volume=$volume" --format '{{.Names}} ({{.Image}})')
  [ -z "$left" ] || die "these containers still run on volume $volume; stop them first:
$left"
}

# --- Rollback: set the 19 data aside, so that postgres:18 runs on the 18 data again.
if [ "$mode" = rollback ]; then
  read_state
  $has_old || die "volume $volume has no PostgreSQL $from data (removed with --remove-old?). Restore a dump instead ($docs)."
  if ! $has_new; then
    say "volume $volume has no PostgreSQL $to data; nothing to roll back"
    exit 0
  fi
  stop_stack
  aside=".scanme-rolled-back/$to-$(date -u +%Y%m%dT%H%M%SZ)"
  in_volume "mkdir -p .scanme-rolled-back && mv $to $aside && rm -f \"\$marker\""
  say "moved the $to data to $root/$aside in volume $volume."
  say "Changes made on $to after the upgrade are only there, not in the $from data."
  say "Now set 'image: $old_image' for db in deploy/compose.yaml (or check out the release you ran"
  say "before), then run: docker compose up -d"
  exit 0
fi

# --- Remove the old data, once the operator has checked the upgraded deploy.
if [ "$mode" = remove-old ]; then
  read_state
  if ! $has_old; then
    say "volume $volume has no PostgreSQL $from data; nothing to remove"
    exit 0
  fi
  { [ "$marked" = "done" ] && $has_new; } || die "the upgrade to $to has not finished; run $0 first"
  wrong=$(docker ps --filter "volume=$volume" --format '{{.Image}}' | grep -vx "$new_image" || true)
  [ -z "$wrong" ] || die "a $wrong container runs on volume $volume; it can use the $from data"
  if ! $yes; then
    printf 'This deletes the PostgreSQL %s data in volume %s. The dumps in %s stay.\n' \
      "$from" "$volume" "$backups"
    printf 'Type "delete %s" to continue: ' "$from"
    read -r answer
    [ "$answer" = "delete $from" ] || die "cancelled; nothing was deleted"
  fi
  # shellcheck disable=SC2016 # the container expands these
  in_volume "rm -rf $from"' && printf "removed %s\n" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >> "$marker"'
  say "deleted the PostgreSQL $from data from volume $volume"
  exit 0
fi

# --- Upgrade.
[ "$image" = "$new_image" ] || die "the db service runs '$image', not $new_image. Run git pull first ($docs)."
read_state
[ -z "$others" ] || die "volume $volume holds PostgreSQL data that is not $from or $to:
$others
This script upgrades $from to $to only. Nothing was changed."
if $has_new; then
  if [ "$marked" = "done" ]; then
    say "volume $volume is already upgraded to $to; nothing to do."
    $has_old && say "The $from data stays until you run: $0 --remove-old"
    exit 0
  fi
  if ! $has_old; then
    say "volume $volume holds PostgreSQL $to data and no $from data; nothing to upgrade"
    exit 0
  fi
  [ "$marked" = in-progress ] ||
    die "volume $volume holds $to data that this script did not make. Nothing was changed; see $docs."
  say "an earlier run stopped before it finished; its $to data is removed and the upgrade starts again"
fi
$has_old || die "volume $volume has no PostgreSQL data. A new deployment needs no upgrade: docker compose up -d"

docker pull -q "$old_image" >/dev/null
say "building the images before the stack stops"
compose build

# The services to start again at the end (db and migrate run anyway).
restart=$(compose ps --services --status running | grep -vx -e db -e migrate | tr '\n' ' ' || true)
stop_stack

old="$project-pgupgrade-$from"
new="$project-pgupgrade-$to"
socket="$project-pgupgrade-socket"
work=$(mktemp -d)
restored=false
cleanup() {
  status=$?
  if [ "$status" -ne 0 ] && ! $restored; then
    for c in "$old" "$new"; do
      docker logs --tail 30 "$c" 2>&1 | sed "s/^/$c: /" >&2 || true
    done
  fi
  docker rm -fv "$old" "$new" >/dev/null 2>&1 || true
  docker volume rm "$socket" >/dev/null 2>&1 || true
  if [ "$status" -ne 0 ] && ! $restored; then
    # Without its 19 directory, db refuses to start on 19 (scripts/db-entrypoint.sh), so nothing
    # can write to a half-restored database.
    # shellcheck disable=SC2016 # the container expands $marker
    in_volume "rm -rf $to"' "$marker"' || true
    say "the upgrade failed. The $from data is unchanged; fix the cause and run $0 again." >&2
  fi
  rm -rf "$work"
  exit "$status"
}
trap cleanup EXIT
docker rm -fv "$old" "$new" >/dev/null 2>&1 || true
docker volume rm "$socket" >/dev/null 2>&1 || true

# A crash before the end leaves "in-progress": db-entrypoint.sh then refuses to start.
# shellcheck disable=SC2016 # the container expands $marker
in_volume "rm -rf $to"' && echo in-progress > "$marker"'

wait_ready() {
  for _ in $(seq 1 120); do
    [ "$(docker inspect -f '{{.State.Running}}' "$1")" = true ] || die "$1 stopped"
    # TCP, as the compose healthcheck: the first-start init server listens on the socket only.
    docker exec "$1" pg_isready -q -h 127.0.0.1 && return 0
    sleep 1
  done
  die "$1 did not accept connections"
}

say "starting $old_image on the $from data"
docker run -d --name "$old" --network none -v "$volume:$root" \
  -v "$socket:/var/run/postgresql" "$old_image" >/dev/null
wait_ready "$old"

# The new server mounts the volume at another path: the image refuses to create its data
# directory at the default path while another major's data is next to it.
say "starting an empty $new_image next to it"
docker run -d --name "$new" --network none -v "$volume:/mnt/pgroot" \
  -e PGDATA="/mnt/pgroot/$to/docker" -e POSTGRES_USER="$user" -e POSTGRES_DB=postgres \
  -e POSTGRES_PASSWORD="$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')" \
  -v "$socket:/run/postgresql-$from" "$new_image" >/dev/null
wait_ready "$new"

# Both run in the new container, so the dump and the checks use the clients of 19.
old_psql=(docker exec "$new" psql -X -At -v ON_ERROR_STOP=1 -h "/run/postgresql-$from" -U "$user")
new_psql=(docker exec "$new" psql -X -At -v ON_ERROR_STOP=1 -U "$user")

# The exact row count of every table, in every database that takes connections.
count_sql="SELECT format('%I.%I', n.nspname, c.relname) || ' ' || (xpath('/row/n/text()',
  query_to_xml(format('SELECT count(*) AS n FROM %I.%I', n.nspname, c.relname), false, true, '')))[1]
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE c.relkind IN ('r', 'p') AND n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'
  ORDER BY 1"
counts() {
  local db
  "$@" -d postgres -c "SELECT datname FROM pg_database WHERE datallowconn ORDER BY 1" |
    while IFS= read -r db; do
      printf '%s (database)\n' "$db"
      "$@" -d "$db" -c "$count_sql" | sed "s|^|$db |"
    done
}

say "dumping the $from data with pg_dumpall $to"
mkdir -p "$backups"
dump="$backups/postgres-$from-$(date -u +%Y%m%dT%H%M%SZ).sql"
(umask 077 && docker exec "$new" pg_dumpall -h "/run/postgresql-$from" -U "$user" >"$dump.partial")
grep -qx -- '-- PostgreSQL database cluster dump complete' <<<"$(tail -n 5 "$dump.partial")" ||
  die "the dump in $dump.partial is incomplete"
mv "$dump.partial" "$dump"
counts "${old_psql[@]}" >"$work/before"

# pg_dumpall writes CREATE ROLE for the role it connects as, and the new cluster has that role
# already. Leave out that one line, so that any other error stops the restore.
create_self=$("${old_psql[@]}" -d postgres -c "SELECT format('CREATE ROLE %I;', rolname) FROM pg_roles WHERE oid = 10")
[ "$(grep -cxF -- "$create_self" "$dump")" -eq 1 ] || die "the dump has no single '$create_self' line"
say "restoring into $to"
if ! grep -vxF -- "$create_self" "$dump" |
  docker exec -i "$new" psql -X -q -v ON_ERROR_STOP=1 -U "$user" -d postgres >"$work/restore.log" 2>&1; then
  cat "$work/restore.log" >&2
  die "the restore failed"
fi
counts "${new_psql[@]}" >"$work/after"
diff -u "$work/before" "$work/after" >&2 ||
  die "the restored databases or row counts differ from the $from data (- $from, + $to)"
version=$("${new_psql[@]}" -d postgres -c "SHOW server_version_num")
[ "${version:0:2}" = "$to" ] || die "the new server is $version, not $to"
say "every row count matches ($(grep -vc ' (database)$' "$work/after") tables)"

docker stop -t 60 "$new" "$old" >/dev/null
in_volume "printf 'done %s %s\n' \"\$(date -u +%Y-%m-%dT%H:%M:%SZ)\" '$(basename "$dump")' > \"\$marker\""
restored=true
say "the dump is $dump. Keep a copy off this machine: it holds every lead and the password hashes."

say "starting db on $new_image"
compose up -d --wait db
say "running the migrations (alembic upgrade head in the migrate service)"
compose run --rm migrate ||
  die "the migrations failed. The data is on $to, and the $from data is unchanged. Fix the cause, then run: docker compose run --rm migrate && docker compose up -d"
if [ -n "$restart" ]; then
  say "starting the services that ran before: $restart"
  # shellcheck disable=SC2086 # one word per service
  compose up -d $restart
else
  say "start the stack with: docker compose up -d"
fi
say "done. Check the deploy: docker compose ps, /health, then sign in and open a lead."
say "The $from data stays in volume $volume until you run: $0 --remove-old"
say "To go back to $from instead, run: $0 --rollback"
