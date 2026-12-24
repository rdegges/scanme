-- Local-dev parity with production (deploy/initdb/001-app-role.sh): the app connects as a
-- least-privilege NON-superuser role (DML only), while migrations run as the
-- superuser/owner (scanme). The bootstrap superuser can't drop its own SUPERUSER
-- attribute, so we add a separate app role for the app to connect as.
--
-- DEFAULT PRIVILEGES makes every table the superuser later creates (via migrations)
-- automatically grant DML to the app role, so the portable migration needs no
-- environment-specific GRANT statements. (On a managed Postgres with a single provided
-- role, there is no scanme_app: that role owns the tables and connects as itself.)
CREATE ROLE scanme_app LOGIN PASSWORD 'scanme_app';
GRANT USAGE ON SCHEMA public TO scanme_app;
ALTER DEFAULT PRIVILEGES FOR ROLE scanme IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO scanme_app;
