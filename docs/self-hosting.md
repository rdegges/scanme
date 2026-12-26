# Self-hosting

One backend deployment serves one company. The iOS app connects to your backend by URL, so
nothing else needs wiring.

This guide covers local Docker, configuration, single sign-on, production deployment with Docker
Compose, and the management portal. For a first local run, use the [Quickstart](QUICKSTART.md).

## Run the backend locally (Docker)

Docker Compose runs the API, two ARQ workers, Postgres, Redis, and a local RustFS object store (S3-compatible).
`make` targets in `server/` wrap the common steps. The Quickstart lists the commands. The raw
equivalent of `make dev` is `docker compose up --build --wait --remove-orphans`. Migrations run when the API starts.

**Real badge reading.** Set `ANTHROPIC_API_KEY` in `server/.env`. Compose passes it to the API and
the worker. Without a key, the stack still runs. Photo leads sync and go to manual review, and
scanme keeps the photo. After you set a key and restart the worker, the worker reads those leads
again within about five minutes. Run `make eval` to check real extraction against the
labeled images.

**Sign-in.** In development, the email code is written to the API log instead of being sent. Read
it with `make otp`. Compose also sets `AUTH_DEV_BYPASS=true`. This enables `POST /v1/auth/dev`,
a sign-in with no code, and the **Developer sign-in (no code)** button in the app. The endpoint
exists only when `ENVIRONMENT` is `development` or `test`. While it is on, anyone who can reach
port 8000 can sign in as any allowed email. Compose publishes that port on every network interface of
your computer. Run the local stack only on your own machine or a trusted network, or set
`AUTH_DEV_BYPASS=false` in `server/.env`.

**Owner.** The first user to sign in becomes the `owner`. Everyone after that is a `member`.
Only owners and admins can create events and questions. A member who signs in first would see an
empty app. `make seed` creates an owner (`demo@scanme.app` by default, or the value of
`SEED_EMAIL`) and a demo event. Owners and admins change roles and deactivate teammates in the
portal or with `PATCH /v1/users/{id}` (see [Users](api.md#users-team-management)).

To run the tests as CI does, use `make test` in `server/`. See [Testing](testing.md).

## Corporate networks

Two things on a managed laptop can stop the local stack.

**A TLS-inspecting proxy** (Zscaler, for example) breaks `uv sync` inside the image build
because the container does not trust the proxy's root certificate. Export that root as a
PEM file, save it as `server/docker/certs/<name>.crt`, and run `make dev` again. The
Dockerfile adds every `.crt` in that directory to the system trust store. The directory is
git-ignored, so the certificate is not committed. It is baked into the image you build
locally, which is fine for a public root certificate. Only `.crt` files reach the image.

**Something already owns port 9000** (Zscaler's client connector binds `127.0.0.1:9000`).
Set `S3_HOST_PORT=9002` in `server/.env` and run `make dev` again. Compose maps local storage to
that host port and signs upload URLs against it, so the Simulator still reaches the bucket.

## Configuration

Copy `server/.env.example` to `server/.env`. Compose reads it for the local overrides
(`ANTHROPIC_API_KEY`, `S3_HOST_PORT`, `S3_PUBLIC_ENDPOINT_URL`, `MARKETO_*`, `ENRICHMENT_*`,
`SUMBLE_*`) and sets the rest
directly. A non-Docker run reads every variable from it. The variables that matter for a
real deployment:

| Variable | What it does |
|---|---|
| `ADMIN_PORTAL_ENABLED` / `ADMIN_BASE_URL` | The browser management portal at `/admin` (default on) and its exact public HTTPS origin. A hosted deployment refuses to boot with the portal on and a non-HTTPS origin. See [portal-auth.md](portal-auth.md) for the browser SSO client (`WEB_OIDC_*`). |
| `DATABASE_URL` / `ADMIN_DATABASE_URL` | App connects as a least-privilege DML role; migrations run as the owner. On managed Postgres (one role owns + connects) set both to the same URL. The Marketo worker needs a direct Postgres connection or a session-mode pooler, never a transaction-mode pgbouncer, because its push lock is session-level (see [Marketo worker](operations.md#marketo-worker)). |
| `REDIS_URL` | ARQ extraction queue + idempotency. |
| `JWT_SECRET` | **Set a strong random value** of at least 32 characters. Signs access/refresh tokens. |
| `ORGANIZATION_NAME` | The company name shown in-app and in the portal until an owner/admin saves company settings (`PATCH /v1/company` or the portal Company page); after that the saved value wins. |
| `ALLOWED_EMAIL_DOMAINS` | **Set this for any internet-reachable deploy.** Comma-separated domains allowed to sign in (e.g. `acme.com`); empty = anyone who can receive the OTP. |
| `AUTH_DEV_BYPASS` | Local only. Enables `POST /v1/auth/dev` (no-code sign-in for any allowlisted email) when `ENVIRONMENT` is `development` or `test`. Anyone who can reach the API port can then sign in. In production the API refuses to start with it on. |
| `EMAIL_FROM` | Sender for sign-in codes, e.g. `scanme <no-reply@example.com>`. Set it to an address your SMTP relay accepts; the default `.local` address is for development only. |
| `EMAIL_PROVIDER` | `console` (dev, logs the OTP), `smtp` (prod), `memory` (tests), or `disabled` (no email sign-in; the `/v1/auth/email/*` routes answer 404). With `smtp`, set `SMTP_HOST`/`SMTP_USER`/`SMTP_PASSWORD`. Any other value stops the server at startup. |
| `PRIVACY_POLICY_URL` | Optional. The privacy link shown before sign-in and in the app's Settings until an owner/admin saves company settings; after that the saved value (or a saved blank) wins. |
| `OIDC_ISSUER` / `OIDC_CLIENT_ID` | Optional. Turns on single sign-on through an OpenID Connect provider (see "Single sign-on" below). Both must be set. |
| `OIDC_REDIRECT_URI` | Default `scanme://oidc/callback`. Must match the redirect URI registered on the identity provider. |
| `EXTRACTION_PROVIDER` / `ANTHROPIC_API_KEY` | `claude` + a key enables server-side badge OCR. Without a key, photo leads still sync and route to manual review; once the key is added (and the worker restarted) those leads are extracted automatically. `disabled` skips real calls. `stub` is an offline fake for tests and local development: it answers every photo with the same canned contact, so a hosted deployment (`ENVIRONMENT` `staging` or `production`) refuses to start with it. |
| `EXTRACTION_MODEL_ID` | The Claude vision model. The default is `claude-sonnet-4-6`. Run the eval (`server/eval/`) again if you change it. |
| `S3_REGION`, `S3_BUCKET`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY` | The bucket that holds badge images. Photo capture needs them in production; the boot check does not verify them, so scan one badge after the deploy. On AWS, use a bucket name without dots. |
| `S3_ENDPOINT_URL` / `S3_PUBLIC_ENDPOINT_URL` | Leave both empty for AWS S3. Set them for MinIO, R2, or another S3-compatible store. Phones upload straight to the public endpoint through presigned URLs, so it must be reachable from the internet. |
| `MARKETO_PROVIDER` | `disabled` (the default; an empty value is also `disabled`) sends nothing to Marketo, and the worker's sync job writes nothing. `live` pushes the leads of each event that an admin has checked and enabled. `stub` is an in-memory fake for tests and local development; a hosted deployment (`ENVIRONMENT` `staging` or `production`) refuses to start with it. Set the same value on the API and the Marketo worker; in production, set it in `deploy/.env`, which gives it to both. |
| `MARKETO_BASE_URL`, `MARKETO_CLIENT_ID`, `MARKETO_CLIENT_SECRET` | The Marketo instance's REST base URL and an API user's client credentials. Needed for `live`. The base URL and the client id identify the connection: change either one and every event needs a new Check before it sends again. |
| `MARKETO_FIELD_CONFERENCE_NOTES`, `MARKETO_FIELD_LIST_UPLOAD_OPT_IN` | The API names of your Marketo fields for the conference notes and the list-upload opt-in. Empty = that field is not sent, and Check does not check it. Check fails when Marketo does not have a field that scanme writes, cannot write it, or the field does not take text. Change either name and every event needs a new Check before it sends again. See [Marketo lead fields](operations.md#marketo-lead-fields). |
| `MARKETO_CONFERENCE_NOTES_MAX_BYTES` | Default 30000, from 1 to 30000. The push cuts the Conference Notes to at most this many bytes of UTF-8. It shortens the free-text notes first, keeps the answers and `Hot lead: yes` after them whole, and ends the notes with "… (truncated, full notes in scanme)". The preview and the event's Marketo page show "Notes cut to fit" for such a lead. The CSV export keeps the notes whole. If the CRM field that Conference Notes syncs to is shorter, set this to that length. Set the same value on the API and the Marketo worker; in production, set it in `deploy/.env`. A changed value sends each lead it affects again. |
| `MARKETO_MAX_TRIES` | Default 5. Failed tries a lead gets before it shows as failed and waits for an admin Retry. A successful push starts the count again. A Marketo-side transient error (a 5xx, a timeout, a lost connection, an expired or invalid access token) does not use a try: scanme retries it forever. |
| `MARKETO_MAX_BACKOFF_SECONDS` | Default 3600, from 30 to 86400. The longest wait after a Marketo-side transient error. The wait is random, up to 30 seconds doubled for each error in a row, and never longer than this value. Set the same value on the API and the Marketo worker; in production, set it in `deploy/.env`. See [A long Marketo outage](operations.md#a-long-marketo-outage). |
| `MARKETO_LEASE_SECONDS` | Default 120, at least 60. How long one worker may hold the right to write a Marketo person before another worker can take it over. |
| `MARKETO_CALLS_PER_20S` | Default 80, from 10 to 100. The most Marketo requests that one process sends in any 20 seconds. Marketo allows 100 for each instance. See [Marketo call budgets](operations.md#marketo-call-budgets). |
| `MARKETO_SYNC_INTERVAL_SECONDS` | Default 10. One of 5, 10, 15, 20, 30, or 60. How often the Marketo worker sweeps the leads and sends the queued ones. A tick with nothing to do sends no Marketo request. Set it on the API and the Marketo worker; in production, set it in `deploy/.env`. See [Marketo worker](operations.md#marketo-worker). |
| `MARKETO_DAILY_CALL_BUDGET` | Empty by default: no daily cap. Your own cap on the Marketo requests of all scanme processes in one day. The day starts at 00:00 UTC-06:00. `0` stops every request. Set it on the API and the Marketo worker; in production, set it in `deploy/.env`. Set a real number before go-live: see [Marketo call budgets](operations.md#marketo-call-budgets). |
| `MARKETO_HEALTH_MAX_AGE_MINUTES` | Default 15, at least 1. A lead that waits longer than this for Marketo makes the Marketo sync unhealthy. Set the same value on the API and the worker. See [Marketo health](operations.md#marketo-health). |
| `ALERT_WEBHOOK_URL` | Optional. A Slack-compatible incoming webhook (`https://` only). The worker posts the Marketo health alert to it, with counts only. Empty = no alert, and with `MARKETO_PROVIDER=live` the portal shows "No alert target is configured". It is a credential: scanme never logs it. Set it on the worker and the API; in production, set it in `deploy/.env`, which gives it to both. See [Marketo health](operations.md#marketo-health). |
| `MARKETO_PROGRAM_FOLDER_IDS` | Empty by default: the program list holds every program the API user can see. Set Marketo folder ids, separated by commas (for example `1234,5678`), to keep only the programs in those folders and up to 10 levels below them. Pick a folder that does not change each year where you can. A folder with more than 5,000 folders and programs within 10 levels stops the refresh with an error on the Company page; list smaller folders. Set the same value on the API and the Marketo worker; in production, set it in `deploy/.env`. |
| `ENRICHMENT_PROVIDER` | Email lookup for leads captured without one. `disabled` (the default; an empty value is also `disabled`) queues and sends nothing. `waterfall` sends the first name, last name, and company to Sumble people search and to Claude web research (Claude also gets the job title, city, state, country, and LinkedIn URL when the lead has them), and writes the email only when both return the same address. `sumble` is Sumble alone: every answer goes to review. `stub` is an offline fake for tests and local development; its results show as simulated. A hosted deployment refuses to start with any value but `disabled`. Set the same value on the API and the worker. An admin turns lookups on per event with **Auto-look-up missing work emails** in the portal's event settings (or `PATCH /v1/events/{id}` with `{"auto_enrich": true}`). The portal's lead page shows each lookup, read-only, in its Work email lookup card. |
| `ENRICHMENT_DAILY_CAP` | Required when `ENRICHMENT_PROVIDER` is set: the API and the worker refuse to start without it, or with a negative value. At most this many provider attempts start per UTC day; `0` pauses lookups. A capped lookup waits and tries again. |
| `SUMBLE_API_KEY`, `SUMBLE_BASE_URL` | The Sumble key and the API base URL (`https://` only; default `https://api.sumble.com/v9`). `waterfall` and `sumble` need the key: the API and the worker refuse to start without it. Only the worker calls Sumble. |
| `ENRICHMENT_MODEL_ID` | Worker only. The Claude model for the research leg (default `claude-opus-5-5`). It uses `ANTHROPIC_API_KEY`, which `waterfall` needs: the API and the worker refuse to start without it. |
| `ENRICHMENT_CONFIDENCE_THRESHOLD`, `ENRICHMENT_MAX_TRIES`, `ENRICHMENT_CONCURRENCY` | Worker only. Defaults 0.90, 3, and 2: the confidence an agreed address needs before it is written (it must be at least 0.90; a lower value stops the process at startup), the attempts one lookup gets before it fails, and the lookups that run at once across every worker. |

## Production boot checks

When `ENVIRONMENT` is `staging` or `production`, the API refuses to start unless:

- `JWT_SECRET` is not the default and is at least 32 characters,
- `AUTH_DEV_BYPASS` is off,
- `EMAIL_PROVIDER` is `smtp` with an `SMTP_HOST`, or `disabled`,
- `ALLOWED_EMAIL_DOMAINS` lists at least one domain,
- at least one sign-in method is configured (email codes or OIDC),
- with the portal on (the default), `ADMIN_BASE_URL` is an HTTPS origin and at least one browser
  sign-in method is configured: email codes (`EMAIL_PROVIDER=smtp`) or the `WEB_OIDC_*` browser
  client. Set `ADMIN_PORTAL_ENABLED=false` to run without the portal.

The API and the worker also refuse to start there with the test-only stubs:
`EXTRACTION_PROVIDER=stub` or `MARKETO_PROVIDER=stub`.

In every environment, the API and the worker also refuse to start when `ENRICHMENT_PROVIDER` is
set and `ENRICHMENT_DAILY_CAP` is missing or negative.

The log names every failing check. A passing start proves only that these values are set. It does
not prove that the bucket, the Anthropic key, or the identity provider work.

## Single sign-on (OpenID Connect)

scanme can sign users in through the company identity provider instead of, or next to, email
codes. The server does the whole code exchange, so the app carries no identity-provider
configuration baked into the binary. The integration uses discovery and a userinfo endpoint;
test your provider's native/public-client flow before rollout. Synthetic hosted acceptance uses
Dex; a company's real Okta or Entra configuration is a separate launch check.
See [Stand-in identity and storage](operations.md#stand-in-identity-and-storage).

1. On the identity provider, create a **native** (public) OpenID Connect application that uses
   **Authorization Code with PKCE** and no client secret.
2. Set its sign-in redirect URI to `scanme://oidc/callback` (or the value you give
   `OIDC_REDIRECT_URI`).
3. Grant it the `openid`, `profile`, and `email` scopes, and make sure that the provider returns
   `email` from its userinfo endpoint.
4. Assign the users or groups who may sign in.
5. Set `OIDC_ISSUER` and `OIDC_CLIENT_ID` on the server, and redeploy. For Okta, use the org
   authorization server, with the issuer `https://<your Okta domain>` (for example
   `https://<org>.okta.com`, or the custom domain of the org). Use
   `https://<your Okta domain>/oauth2/<id>` (a custom authorization server) only when the org has
   one. Custom authorization servers need API Access Management. Integrator Free Plan orgs also
   come with the `default` server
   ([Okta: Authorization servers](https://developer.okta.com/docs/concepts/auth-servers/)). The
   value must match the `issuer` in `<issuer>/.well-known/openid-configuration` exactly.

`GET /v1/auth/config` then advertises the provider and the app shows a **Continue with single
sign-on** button that opens the provider in a system browser sheet. `ALLOWED_EMAIL_DOMAINS` still applies to SSO users. The first user to sign in by
any method becomes the owner. To run SSO-only, also set `EMAIL_PROVIDER=disabled`.

A user is matched by the provider's subject first and by email second, so someone who signed in
with an email code before SSO existed keeps their account. If a user's subject changes (the account
was re-provisioned, or the company moved to a new provider) `POST /v1/auth/oidc` answers 409 for
that email; clear `app_user.oidc_sub` for that user and they re-link on their next sign-in.

## Deploy to production (Docker Compose)

`deploy/` runs the whole production stack on one Linux VM with Docker:

- `caddy`: the only service with published ports (80, and 443 over TCP and UDP). It gets the
  HTTPS certificate for `SCANME_DOMAIN` and proxies to the API.
- `migrate`: a one-shot service that runs `alembic upgrade head` as the database owner.
- `api` (`python -m app.serve`), `worker` (extraction, sweeps, and the Marketo health alert), and
  `marketo-worker` (the Marketo push; exactly one). They start only after `migrate` exits 0, and
  they connect to Postgres as the least-privilege `scanme_app` role.
- `db` (Postgres 19) and `redis` (append-only, `noeviction`), each with a named volume.
- With the `compose.storage.yaml` overlay (the default): `s3`, a bundled RustFS object store, with
  its own HTTPS name `STORAGE_DOMAIN` on Caddy.

`deploy/compose.yaml` sets `ENVIRONMENT=production` on every app service, so the API refuses to
start with development defaults (see "Production boot checks"). Each container restarts unless you
stop it. With `MARKETO_PROVIDER=disabled` the Marketo worker runs and does nothing. If you changed
the Marketo instance or API user earlier, do the purge check in
[operations](operations.md#marketo-worker) before you stop it. Run one instance only.

### 1. Prepare the VM and DNS

- A Linux VM with Docker Engine and the Compose plugin. Two vCPUs, 4 GB of memory, and enough disk
  for the database and the photos are a good start. The first build needs internet access.
- Open ports 80 and 443 (TCP and UDP) to the internet. Caddy needs port 80 for its certificate
  challenge and for the redirect to HTTPS.
- A DNS A record (and AAAA, if the VM has IPv6) for `SCANME_DOMAIN`, for example
  `scanme.example.com`, that points at the VM. With the storage overlay, add a second record for
  `STORAGE_DOMAIN`, for example `storage.scanme.example.com`. Phones upload photos to that name.

### 2. Configure

```sh
git clone https://github.com/rdegges/scanme.git && cd scanme/deploy
cp .env.example .env
openssl rand -hex 32   # run once for each secret below
```

In `deploy/.env` (git-ignored), set:

- `SCANME_DOMAIN`, and `STORAGE_DOMAIN` with the storage overlay.
- `JWT_SECRET`, `POSTGRES_PASSWORD`, and `SCANME_APP_DB_PASSWORD`: a new `openssl rand -hex 32`
  value for each. Hex values are safe inside the database URLs.
- `S3_ACCESS_KEY_ID` and `S3_SECRET_ACCESS_KEY`. With the overlay, generate both
  (`openssl rand -hex 16` and `openssl rand -hex 32`): they become the bundled store's credentials.
  For an external bucket, use its key pair (see "Use an external bucket" below).
- `ALLOWED_EMAIL_DOMAINS` and `ORGANIZATION_NAME`.
- A sign-in method (next step).

Docker Compose refuses to start while a required value is empty, and names the value. Postgres
reads `SCANME_APP_DB_PASSWORD` only on the first start with an empty volume. To change it later,
run `ALTER ROLE scanme_app PASSWORD '<new value>'` as the owner, then update `deploy/.env`.

`.env.example` lists every setting with a comment. The table in [Configuration](#configuration)
explains each one. `ADMIN_BASE_URL` is always `https://<SCANME_DOMAIN>`.

### 3. Decide how people sign in

The API refuses to start without a sign-in method. Developer bypass is always off in production.
App refresh sessions last seven days (`REFRESH_TOKEN_TTL_SECONDS=604800`); deactivate accounts
in-app to revoke them immediately on their next server request.

- **Email codes:** set `EMAIL_PROVIDER=smtp`, `SMTP_HOST`, `SMTP_USER`, `SMTP_PASSWORD`, and an
  `EMAIL_FROM` that your relay accepts. Port 587 with validated STARTTLS is the default
  (`SMTP_PORT`). Email codes also sign in to the portal.
- **Single sign-on:** create the native identity-provider application (see
  [Single sign-on](#single-sign-on-openid-connect)) and set `OIDC_ISSUER` and `OIDC_CLIENT_ID`.
  For the portal, also register a browser client and set `WEB_OIDC_CLIENT_ID`,
  `WEB_OIDC_REDIRECT_URI` (exactly `https://<SCANME_DOMAIN>/admin/auth/oidc/callback`), and, for
  a secret-based registration, `WEB_OIDC_TOKEN_AUTH_METHOD` and `WEB_OIDC_CLIENT_SECRET` (see
  [portal-auth.md](portal-auth.md)). To run SSO-only, set `EMAIL_PROVIDER=disabled`.
- **Both:** set both groups.

Keep secrets in `deploy/.env` only. Never commit them.

### 4. Start the stack

```sh
docker compose up -d --build
```

The `COMPOSE_FILE` line in `deploy/.env` selects `compose.yaml` and `compose.storage.yaml`. The
first start builds the image from `server/`, creates the database roles, runs the migrations,
creates the bucket, and gets the certificates. Optional values, such as `ANTHROPIC_API_KEY` for
badge reading, can go in `deploy/.env` at any time; run `docker compose up -d` again to apply
them.

### 5. Check the deploy

```sh
docker compose ps                              # every service running and healthy; migrate and s3-init exited 0
docker compose logs api                        # the uvicorn start line, and no boot-check refusal
docker compose logs worker marketo-worker      # with Marketo on: "marketo sync: ..." lines
curl -s https://<SCANME_DOMAIN>/health          # {"status":"ok","db":"ok"}
curl -s https://<SCANME_DOMAIN>/v1/auth/config  # email_otp / oidc as you configured; dev_bypass false
```

A green `/health` proves the process is up and Postgres answers. It does not prove that the bucket,
the Anthropic key, or the identity provider work: sign in from the app and scan one badge.

To check the compose files without a real `deploy/.env`, run `make deploy-check` in `server/`.

CI also runs the deploy smoke (`.github/scripts/deploy-smoke.sh`). It boots this stack with the
storage overlay on `localhost`, a test mail server, and a stand-in for the Anthropic API. Through
Caddy, it signs in with an emailed code, runs one badge photo through extraction, and exports the
lead as CSV. Then it checks that the api refuses to send a code to a mail server whose certificate
it does not trust. To run it on your computer, see
[Production deploy smoke](testing.md#production-deploy-smoke). A pass does not prove your public
certificates, your mail relay, the real Anthropic API, or your identity provider, so still do the
sign-in and badge check above on your deploy.

### 6. Upgrade

```sh
git pull && docker compose up -d --build
```

`migrate` runs the new migrations before the new API and workers start. Keep schema changes
backward compatible, because during an upgrade the old and the new containers can run against the
same database. For a coordinated schema change, deploy the migration and the API first, check
`/health`, and then update the workers. See [operations](operations.md#deploy-safely). Back up the
database before each upgrade.

**PostgreSQL 19.** This release moves `db` from PostgreSQL 18 to 19. A deployment that ran 18
must move its data once. Do not run `docker compose up -d --build` for this release. Follow
[Upgrading PostgreSQL 18 → 19](#upgrading-postgresql-18--19) instead.

**Upgrading an older deployment.** Older versions deleted each photo after extraction. To upgrade:

1. Stop the old worker. It still deletes photos after extraction.
2. In the bucket's lifecycle configuration, remove the old `expire-badges` rule. Keep unrelated
   rules. Otherwise that rule destroys attached photos.
3. Back up the database. Apply migrations through `0010`. Deploy the matching API and worker.
   Then start the worker again. Do not run an old worker against the new API.
4. Remove `RETAIN_CAPTURE_IMAGE` from the worker environment. The setting no longer exists.

Photos that older versions deleted cannot be restored. Prefer a bucket without versioning. If you
turn on versioning, set separate retention for old versions and backups. The migration gives
photos that predate the capture-image registry a seven-day wait before deletion.

### 7. Back up

The data lives in named Docker volumes: `scanme-prod_db_data` (Postgres), `scanme-prod_s3_data`
(the bundled store's photos), `scanme-prod_redis_data` (the queue; it can be lost), and
`scanme-prod_caddy_data` (the certificates). Back up the database with `pg_dump` while the stack runs:

```sh
docker compose exec -T db pg_dump -U scanme -d scanme --format=custom > scanme-$(date +%F).dump
```

Back up the photos with the stack stopped, or copy them from the bucket with an S3 client:

```sh
docker compose stop
docker run --rm -v scanme-prod_s3_data:/data:ro -v "$PWD":/backup alpine \
  tar czf /backup/scanme-s3-$(date +%F).tgz -C /data .
docker compose up -d
```

Keep the backups off the VM, and keep `deploy/.env` with them in a secret store. To restore the
database, start `db` only, then run
`docker compose exec -T db pg_restore -U scanme -d scanme --clean --if-exists < <file>.dump`.
Test a restore before go-live (see [Backup and restore](operations.md#backup-and-restore)).

`docker compose down` keeps the volumes. `docker compose down -v` deletes them, and with them every
lead and photo.

### Upgrading PostgreSQL 18 → 19

This release moves the `db` service from PostgreSQL 18 to 19. PostgreSQL does not start on the
data of another major version, so a deployment that ran 18 must move its data once. A new
deployment needs no upgrade.

If you start the new `compose.yaml` on the old volume, nothing changes: `db` refuses to start,
`docker compose up` reports that the `db` container is unhealthy, and `docker compose logs db`
names this section.
Run the upgrade script below.

**Before you start:**

- Back up the database (see [7. Back up](#7-back-up)), and keep the copy off the VM.
- Plan for downtime. The API is down while the script runs. The app keeps new captures on the
  phone and sends them when the API is back.
- Make sure that the disk has free space for two more copies of the database: the dump and the
  new data.

**Upgrade.** Run this from the repository on the VM:

```sh
git pull
deploy/scripts/upgrade-postgres.sh
```

The script does these steps:

1. It refuses to run, and changes nothing, unless `deploy/compose.yaml` runs `postgres:19` and
   the volume holds PostgreSQL 18 data and no other version.
2. It builds the images, then stops the stack.
3. It starts `postgres:18` on the old data and an empty `postgres:19` next to it. Neither
   container has a network.
4. It dumps every database and role with the `pg_dumpall` of PostgreSQL 19, and restores the
   dump into 19. An error stops the restore. Then it checks that every table has the same number
   of rows in 18 and in 19.
5. It starts `db` on 19, runs `alembic upgrade head` in the `migrate` service, and starts the
   services that ran before.

You can run the script again. After a finished upgrade, it does nothing. After a failure, it
removes the partial 19 data, and the next run starts again from the 18 data. The script never
writes to the 18 data.

The script keeps the dump in `deploy/backups/`, which git ignores. The dump holds every lead and
the password hashes, so only its owner can read it. Copy it to your backup store, then delete it
from the VM. Set `SCANME_UPGRADE_BACKUP_DIR` to write it to another directory.

**Check.** Run `docker compose ps` and `curl -s https://<SCANME_DOMAIN>/health`. Then sign in
from the app, open a lead, and export an event.

**Remove the old data.** The 18 data stays in the volume (in `/var/lib/postgresql/18`) until you
remove it. When the deployment works on 19, run:

```sh
deploy/scripts/upgrade-postgres.sh --remove-old
```

The script asks you to type `delete 18`.

**Roll back.** Before `--remove-old`, you can go back to 18:

```sh
deploy/scripts/upgrade-postgres.sh --rollback
```

The script stops the stack and moves the 19 data to `/var/lib/postgresql/.scanme-rolled-back/` in
the volume. The 18 data is as it was before the upgrade, so changes made after the upgrade are not
in it. Then set `image: postgres:18` for `db` in `deploy/compose.yaml`, and run
`docker compose up -d`. To try the upgrade again later, set the image back to `postgres:19` and
run the script again. After `--remove-old`, the only way back is the backup that you made before
the upgrade.

**Why a dump and a restore.** `pg_upgrade` is faster on a large database, but it needs the
programs of both versions in one container, and the official images have only one. Images that
have both, such as `pgautoupgrade`, come from third parties. In its fast `--link` mode,
`pg_upgrade` also makes the old data unusable after the new server starts. A dump and a restore
use the official images only. The old data is only read, every error stops the restore, and the
indexes are built again by the new server. A scanme database is small, so the restore is short.

**Local development.** `server/docker-compose.yml` also runs PostgreSQL 19. On an old local
volume, `make dev` fails with "there appears to be PostgreSQL data in
/var/lib/postgresql/18/docker". Local data is for development only: run `make reset`, then
`make dev` and `make seed`.

CI runs this upgrade on a seeded stack for every change to `deploy/` (see
[Testing](testing.md#postgresql-upgrade-test)).

### Use an external bucket

Without the storage overlay, badge photos live in an external S3-compatible bucket that phones can
reach. Set `COMPOSE_FILE=compose.yaml` in `deploy/.env`, and leave `STORAGE_DOMAIN` empty. With AWS
S3:

```sh
BUCKET=acme-scanme-badges REGION=us-east-1   # no dots in the name: the app uses virtual-hosted URLs
aws s3api create-bucket --bucket "$BUCKET" --region "$REGION" \
  $( [ "$REGION" != us-east-1 ] && echo --create-bucket-configuration LocationConstraint="$REGION" )
aws s3api put-public-access-block --bucket "$BUCKET" --public-access-block-configuration \
  BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
```

Create an IAM user for the app with only these actions on `arn:aws:s3:::$BUCKET/*`:
`s3:PutObject`, `s3:GetObject`, `s3:DeleteObject`. Put its access key pair, `S3_BUCKET`, and
`S3_REGION` in `deploy/.env`, and leave `S3_ENDPOINT_URL` and `S3_PUBLIC_ENDPOINT_URL` empty. No
CORS rule is needed: the phone uploads with a presigned `PUT`, not from a browser.

For Cloudflare R2 or another S3-compatible store, create the bucket there and set
`S3_ENDPOINT_URL` (and `S3_PUBLIC_ENDPOINT_URL` if phones reach it at a different address).

Photos stay with their leads for review. Do **not** set a blanket expiration rule on current
capture objects. The worker deletes unattached uploads after at least 24 hours. When the last lead
of a photo is deleted, the worker queues the photo for deletion. It waits until the upload URL
expires, plus five minutes, and retries storage failures.

### Operate it

- Offboarding: deactivate the person in the app (Settings → Team, or `PATCH /v1/users/{id}`). SSO
  deactivation alone does not revoke the app's own refresh tokens.
- Watch the containers and the disk. `docker compose ps` shows an unhealthy or restarting
  service; send that and failed `/health` checks to an owned channel with your own monitoring.
- Point the app at `https://<SCANME_DOMAIN>` (next section).
- Before you commit a change to the files in `deploy/`, run `make deploy-check` in `server/`.

### Email codes do not arrive

When the api cannot give a code to the mail server, the sign-in request answers 503. The app and
the portal tell the person to try again later. No code is stored. The api log names the server,
the step that failed, and the error. It never has the code or the SMTP password:

```sh
docker compose logs api | grep 'the sign-in email'
```

- `starttls failed (SSLCertVerificationError: [SSL: CERTIFICATE_VERIFY_FAILED] ...)`: the api
  does not trust the certificate of `SMTP_HOST`, or the certificate is for another name. Set
  `SMTP_HOST` to the name in the certificate. For a certificate from a private CA, add the CA's
  root to the image as [Corporate networks](#corporate-networks) describes, and rebuild.
- `starttls failed (SMTPNotSupportedError ...)`: the server does not offer STARTTLS on
  `SMTP_PORT`. Use the submission port of your relay, usually 587. Port 465 (TLS from the first
  byte) is not supported.
- `connect failed`: the api cannot reach `SMTP_HOST:SMTP_PORT` in 15 seconds. Check the name, the
  port, and the firewall of the VM.
- `login failed (SMTPAuthenticationError ...)`: check `SMTP_USER` and `SMTP_PASSWORD`.
- `send failed`: the server refused the sender or the recipient. Check that the relay accepts
  `EMAIL_FROM`.

Run `docker compose up -d` after you change `deploy/.env`.

## Use the management portal

Open `<ADMIN_BASE_URL>/admin` in a browser and sign in with the same company identity the app
uses (SSO or an email code). The first person to sign in becomes the owner; owners and admins
see the portal, members are denied and keep their iPhone access. From there: prepare events
and their questions, keep company details and teammate access current, review and correct
leads, download original photos, export an event, watch photo storage, and remove an archived
event's photos after a preview and a typed confirmation. Every administration action is listed
under Activity for the configured retention period. A hosted deployment needs `ADMIN_BASE_URL`
and one browser sign-in method: with email codes (`EMAIL_PROVIDER=smtp`) the `WEB_OIDC_*`
settings can stay empty; an SSO-only deployment needs the `WEB_OIDC_*` browser client.

### Upgrading from a release without the portal

The portal is on by default from this release. A hosted deployment that has neither
`ADMIN_BASE_URL` nor a browser sign-in method refuses to start and names the missing settings in
its log. Before you deploy the new release, either add `ADMIN_BASE_URL` and the `WEB_OIDC_*`
client (or turn on email codes), or set `ADMIN_PORTAL_ENABLED=false` to keep running without the
portal. Migrations `0011` through `0018` add the portal's tables and columns; `alembic upgrade
head` runs in the `migrate` service before the API starts, as before.

## Point the iOS app at your backend

The app looks for its server in two places: a URL the user saved in Settings, then the URL baked
into the build. Debug builds bake `http://localhost:8000` (the Simulator reaches the Mac). A Release
build of the open-source repo bakes nothing, so the first run asks for a server URL.

To ship a build that points at your deployment, copy `ios/Config/Local.xcconfig.example` to
`ios/Config/Local.xcconfig` (git-ignored) and set:

```
DEVELOPMENT_TEAM = <your Apple team id>
PRODUCT_BUNDLE_IDENTIFIER = <a bundle id you own>
SCANME_DEFAULT_API_URL = https:/$()/scanme.example.com
```

`$()` keeps xcconfig from reading `//` as a comment. The team id and bundle id apply to Debug and
Release builds. The URL applies to Release builds only, because Debug builds always bake
`http://localhost:8000`. Then build the app with XcodeGen:

```sh
cd ios && xcodegen generate && open Scanme.xcodeproj
```

See [architecture.md](./architecture.md) for how the pieces fit and [api.md](./api.md) for the
endpoint contract.
