-- Local-dev parity with managed Postgres (e.g. Render): the application connects as
-- a NON-superuser role so Row-Level Security actually applies. The bootstrap
-- superuser (scanme) can't drop its own SUPERUSER attribute, so we add a separate
-- app role. Migrations run as the superuser (owner); the app runs as scanme_app.
--
-- DEFAULT PRIVILEGES makes every table the superuser later creates (via migrations)
-- automatically grant DML to the app role, so the portable migration needs no
-- environment-specific GRANT statements. (On Render there is no scanme_app — the
-- single app role owns the tables and connects as itself; the migration's FORCE
-- RLS makes isolation apply there.)
CREATE ROLE scanme_app LOGIN PASSWORD 'scanme_app';
GRANT USAGE ON SCHEMA public TO scanme_app;
ALTER DEFAULT PRIVILEGES FOR ROLE scanme IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO scanme_app;
