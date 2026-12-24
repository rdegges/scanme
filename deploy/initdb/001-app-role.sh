#!/bin/sh
# The app connects as a least-privilege NON-superuser role (DML only); the migrate service runs
# the migrations as the owner (POSTGRES_USER, scanme). The same role as the local dev stack
# (server/docker/initdb/001-app-role.sql), with the password from SCANME_APP_DB_PASSWORD.
#
# DEFAULT PRIVILEGES makes every table the owner later creates (through migrations) grant DML
# to the app role, so the migrations need no deployment-specific GRANT statements.
#
# Postgres runs this script once, on the first start with an empty data volume. To change the
# password later, run ALTER ROLE scanme_app PASSWORD '...' as the owner.
set -eu

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  -v owner="$POSTGRES_USER" -v app_password="${SCANME_APP_DB_PASSWORD:?}" <<'SQL'
CREATE ROLE scanme_app LOGIN PASSWORD :'app_password';
GRANT USAGE ON SCHEMA public TO scanme_app;
ALTER DEFAULT PRIVILEGES FOR ROLE :"owner" IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO scanme_app;
SQL
