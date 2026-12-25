#!/bin/sh
# The db service's entrypoint in compose.yaml. It runs the image's own docker-entrypoint.sh,
# except in one case: the volume holds data of another PostgreSQL major and none of this one.
#
# That happens when a deployment pulls a compose.yaml with a new major onto its old volume. The
# image refuses to start then too, but its message is about pg_upgrade. This one names the
# scanme upgrade script and its documentation instead.
#
# It also refuses while deploy/scripts/upgrade-postgres.sh has not finished a restore into this
# major, so nothing writes to a half-restored database.
set -eu

for marker in /var/lib/postgresql/scanme-upgrade-*-to-"$PG_MAJOR"; do
  [ -f "$marker" ] && [ "$(cut -d' ' -f1 "$marker" | head -1)" = in-progress ] || continue
  echo "scanme: an upgrade to PostgreSQL $PG_MAJOR did not finish ($marker)." >&2
  echo "scanme: Run deploy/scripts/upgrade-postgres.sh again; see docs/self-hosting.md." >&2
  exit 1
done

if [ ! -s "$PGDATA/PG_VERSION" ]; then
  for version_file in /var/lib/postgresql/PG_VERSION /var/lib/postgresql/data/PG_VERSION \
    /var/lib/postgresql/*/docker/PG_VERSION; do
    [ -s "$version_file" ] || continue
    cat >&2 <<EOF
scanme: this volume holds PostgreSQL $(cat "$version_file") data in ${version_file%/PG_VERSION},
scanme: and this image runs PostgreSQL $PG_MAJOR. PostgreSQL does not read the data of another major.
scanme: Nothing was changed. Upgrade the data with deploy/scripts/upgrade-postgres.sh, or put
scanme: back the image you ran before. See "Upgrading PostgreSQL 18 → 19" in docs/self-hosting.md:
scanme: https://github.com/rdegges/scanme/blob/main/docs/self-hosting.md#upgrading-postgresql-18--19
EOF
    exit 1
  done
fi

exec docker-entrypoint.sh "$@"
