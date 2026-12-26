# Testing

Use fictional data. Never commit an attendee photo, a live token, a signing key, a private test
result bundle, or a company `.env` file. Hosted tests create data and can cost hosting and AI fees.

## Quick checks

These commands cover most changes.

```sh
cd server
make test          # ruff + pytest in Docker, with a disposable test database
make docs-check    # checks links, images, and heading anchors in README.md and docs/
make audit         # checks production Python dependencies for known vulnerabilities
make deploy-check  # checks ../deploy/compose.yaml alone and with compose.storage.yaml; no real .env needed
cd ../ios/ScanmeKit
swift run ScanmeKitChecks
```

CI runs the same checks. [CI](../.github/workflows/ci.yml) runs on every pull request and every
push to `main`. Its `changes` job compares the commit with its base and selects the suites to run:

- The backend suite ([backend.yml](../.github/workflows/backend.yml)) runs for changes to
  `server/`, `docs/`, `deploy/`, `README.md`, `.github/`, `contracts/`, `ios/.ruby-version`, and
  `ios/.tool-versions`. It also runs the browser tests and boots the production stack in
  `deploy/` with the storage overlay on `localhost` (the deploy smoke). It runs weekly on `main`
  as well, to catch new advisories and runner drift.
- The iOS suite ([ios.yml](../.github/workflows/ios.yml)) runs for changes to `ios/`,
  `contracts/`, and `.github/`. It runs ScanmeKit, the Simulator tests, an unsigned Release archive, and a fastlane
  check that installs the frozen bundle and audits it with bundler-audit.
- The `lint` job always runs. It checks the workflows with actionlint and zizmor, and tests the
  CI gate scripts in `.github/scripts/`.

If `changes` cannot compare the commit with a base, it runs every suite. The `ci-ok` check
always runs, and it is the check to require on `main`. It passes only when every selected job
passed.

A skipped check does not count as a pass. There is one exception: a suite that `changes` did
not select is not needed, and `ci-ok` accepts that skip. A check that skips because a tool, a
device, or a credential is missing did not run, and it is not a pass.

## All test commands

| Check | Command | Needs |
|---|---|---|
| Backend lint and tests | `cd server && make test` (starts Dex for the [OIDC interop tests](#oidc-interop-tests-dex)) | Docker |
| Portal browser tests | `cd server && make test-web` | Docker |
| Documentation links | `cd server && make docs-check` | Docker |
| Dependency audit | `cd server && make audit` | Docker |
| ScanmeKit checks | `cd ios/ScanmeKit && swift run ScanmeKitChecks` | Swift toolchain |
| Simulator tests | [Native Simulator tests](#native-simulator-tests) | macOS and Xcode |
| PostgreSQL 18 → 19 upgrade | `.github/scripts/test-postgres-upgrade.sh` (from the repository root; see [PostgreSQL upgrade test](#postgresql-upgrade-test)) | Docker and openssl |
| Production compose files | `cd server && make deploy-check` | Docker |
| Production deploy smoke | `.github/scripts/deploy-smoke.sh` (from the repository root; see [Production deploy smoke](#production-deploy-smoke)) | Docker, curl, and openssl; host ports 8080 and 8443 free |
| Extraction eval | `cd server && make eval` | Anthropic API key |
| Marketo read-only check | `cd server && make marketo-live` | Marketo credentials |
| Marketo asset probe | `cd server && make marketo-live-probe` | Marketo credentials |
| Email lookup check | `cd server && make enrichment-live` | Sumble and Anthropic keys, `ENRICHMENT_LIVE_*` test badge; paid |

Docker runs the backend, browser, documentation, audit, and deploy checks. Swift and Xcode run on
the host. `make test`, `make test-web`, and `make docs-check` need `docker compose build api`
after the Python dependencies change.

## Backend tests

The backend tests use a separate disposable database named `scanme_test`. Never point it at a shared
or production database. To run two test runs against one Postgres, give one run another name:
`SCANME_TEST_DB=scanme_test_2 uv run pytest -q` (inside the `api` container).

The tests cover sign-in, roles, idempotent capture, concurrent edits, deduplication, extraction
retries, required answers, exports, consent, and privacy.

### Coverage, skips, and schema checks

- `make test` and CI run pytest with `--cov=app`. The run fails when the total line coverage of
  `app/` is below `fail_under` in `server/pyproject.toml`. CI also writes the coverage table to
  the job summary. When your change raises the total, raise `fail_under` to the new total, rounded
  down to an integer.
- CI sets `CI=true`. Then a skipped test fails the run, unless `SKIP_ALLOWLIST` in
  `server/tests/conftest.py` lists it with a reason. A listed test that passes also fails the run:
  remove its entry. `xfail` markers are strict, so a known bug that starts to pass fails the run
  too: remove the marker.
- `make test` does not set `CI` and does not mount the repository, so the skip check is off. The
  tests that read files outside `server/` (`test_toolchain_pins.py`,
  `test_worker_split_deploy.py`, and `test_api_contract.py`) skip. To run the suite as CI does,
  with Dex for the OIDC interop tests, run this from `server/`:

  ```sh
  docker compose -f docker-compose.yml -f docker/dex/compose.test.yaml up -d --wait db redis dex
  docker compose -f docker-compose.yml -f docker/dex/compose.test.yaml run --rm --no-deps \
    -v "$PWD/..:/repo:ro" -e CI=true -e SCANME_REPO_ROOT=/repo api uv run pytest --cov=app
  ```

- `tests/test_migration_roundtrip.py` runs every migration up to head, down to base, and up again.
  `tests/test_schema_drift.py` compares `app/models.py` with the migrated schema, so a model
  change needs a migration. It ignores indexes and unique constraints for now
  ([#37](https://github.com/rdegges/scanme/issues/37)). `tests/test_clean_tables.py` checks
  that the truncate list in `tests/conftest.py` empties every table between tests.

### OIDC interop tests (Dex)

`tests/test_auth_oidc.py` and the browser tests use fake identity providers. The fakes come from
the same reading of the OpenID Connect specification as `app/core/oidc.py`, so a shared mistake
passes them. `tests/test_oidc_dex.py` signs in against [Dex](https://dexidp.io/), a real
OpenID Connect provider, with the app's real HTTP client.

- `server/docker/dex/config.yaml` has one fictional user with a password, a public native client
  (`scanme-native`, PKCE S256, redirect `scanme://oidc/callback`), and a confidential portal
  client (`scanme-portal`, with a client secret). The issuer is `http://localhost:5556/dex`.
- The test drives the Dex login with httpx: authorize, the login form, the approval screen, and
  the redirect with the code. Then it gives the code to `/v1/auth/oidc` (the native flow) and to
  the portal callback, with `client_secret_basic` and with `client_secret_post`.
- It also checks that Dex refuses a used code, a wrong PKCE verifier, and a wrong client secret,
  and that the app then refuses the sign-in.

CI starts Dex from `server/docker/dex/compose.yaml` before pytest, and runs pytest on the runner,
which reaches Dex at `localhost:5556`. With `CI=true`, a skip of these tests fails the run.

`make test` starts Dex with `server/docker/dex/compose.test.yaml`. That file runs the test
container in the network namespace of the Dex container, so the tests also reach Dex at
`localhost:5556`. `make down` stops Dex too. When Dex does not answer, the tests skip, and the skip
message tells you how to start Dex. To run only these tests, run this from `server/`:

```sh
docker compose -f docker-compose.yml -f docker/dex/compose.test.yaml up -d --wait db redis dex
docker compose -f docker-compose.yml -f docker/dex/compose.test.yaml run --rm --no-deps api \
  uv run pytest tests/test_oidc_dex.py
```

These tests prove that the app works with one real provider. They do not prove that it works with
Okta, Entra ID, or Google Workspace.

### Marketo tests (no network)

The test suite forces `MARKETO_PROVIDER=disabled` and blank Marketo credentials, so no test
calls Marketo.

- Most tests use `StubMarketoClient`, an in-memory fake. It refuses to start in production
  and staging.
- `tests/test_marketo_client.py` runs `LiveMarketoClient` against `httpx.MockTransport`.
  `tests/marketo_contract.py` lists each Marketo route with its source page in Adobe's
  documentation and the date of the check. A request that does not match its route fails the test.
- Log tests check that secrets and email addresses never reach the logs. Each test has a control
  run, which shows the secret when the log filter is off.
- `tests/test_marketo_sync*.py`, `test_marketo_controls.py`, and `test_marketo_claim.py`
  cover the sync rules, races, Check, Retry, and claiming. `tests/test_web_marketo.py` covers
  the portal pages.
- `tests/test_events_from_marketo*.py` and `tests/test_migration_0028.py` cover New from Marketo
  and the one-program-per-event index, including two saves of one program at the same time.

These tests do not prove that a real Marketo instance accepts any request. The two live checks below
do that for reads.

### Marketo read-only contract check

`eval/marketo_live_readonly.py` checks the live client against a real Marketo instance. It only
reads. Export these variables on your host. Do not write them to a file in the repository.

`MARKETO_BASE_URL`, `MARKETO_CLIENT_ID`, `MARKETO_CLIENT_SECRET`, `MARKETO_FIELD_CONFERENCE_NOTES`,
`MARKETO_FIELD_LIST_UPLOAD_OPT_IN`, `MARKETO_SMOKE_PROGRAM_ID`, and `MARKETO_SMOKE_STATUS`.

Compose can read a variable you did not export from `server/.env`. Then run:

```sh
cd server
make marketo-live
```

The script makes at most 10 calls: a token, Describe Lead, a lookup of one `.invalid` address,
Check on the given program and status, and Check on a program ID that does not exist. A request
hook refuses every other request, so no write reaches Marketo. The output names each check, each
field name, and each failure code. It shows no field value, secret, or token. A missing input exits
with code 1. CI and `make test` never run this target.

A pass proves that, on the day of the run, this instance:

- gave a token through a form body,
- accepted the read requests that the client makes,
- has the named fields (each written field is updateable, and `unsubscribed` and
  `marketingSuspended` are boolean), and
- passed Check for the given program and status.

A pass does not prove upsert, update by ID, membership, or anything about another instance.

### Marketo asset probe

`make marketo-live-probe` runs the same script with `--probe`. It reads the programs, folders, one
channel, and the lead fields of the instance. Export `MARKETO_BASE_URL`, `MARKETO_CLIENT_ID`,
`MARKETO_CLIENT_SECRET`, `MARKETO_PROBE_CHANNEL` (a channel name), and `MARKETO_PROBE_FOLDER_ID`
(the root folder to read). `MARKETO_FIELD_CONFERENCE_NOTES` and `MARKETO_FIELD_LIST_UPLOAD_OPT_IN`
are optional.

```sh
cd server
make marketo-live-probe
```

The probe allows only the token POST and GET requests to the asset routes. It makes at most 25
calls. A folder tree with more than 8 pages (1,600 folders and programs) can fail with
`call_budget`. Use a narrower root folder. On Marketo error 603, the probe exits with code 1 and
says that the API role lacks Read-Only Assets or Read-Only Lead.

The output shows no secret or token. It does print field names, channel statuses, folder names, and
program IDs, so keep it internal. A pass proves that the credential could read these routes on the
day of the run. It proves nothing about writes.

## API contract

The files in `contracts/api/` are the response bodies that the iOS app decodes. There is one file
for each response that the ScanmeKit API client reads, and one for each of the two error bodies
that the app tells apart (`account_disabled` and `capture_image_expired`). Both sides test the
same files:

- `server/tests/test_api_contract.py` runs one scenario through the real app with fixed,
  fictional data. It compares each response body with its file.
- `swift run ScanmeKitChecks` sends each file through the real `APIClient` and checks some key
  fields. It finds `contracts/api/` from its own source path, so it runs from any directory.

Each side also checks that its list of responses names exactly the files in `contracts/api/`.

Before the server test compares a body, it replaces these values with fixed values:

- server-made IDs (each ID has a name in the test; an unknown ID fails the test),
- the access and refresh tokens,
- the time in server-clock fields such as `created_at` (the format and the offset stay), and
- the signature values of the presigned upload URL.

`make test` mounts only `server/`, so the contract test skips there. To run it in Docker, mount the
repository:

```sh
cd server
docker compose up -d --wait db redis
docker compose run --rm --no-deps -v "$PWD/..:/repo:ro" -e SCANME_REPO_ROOT=/repo api \
  uv run pytest tests/test_api_contract.py
```

CI runs pytest from a full checkout. With `CI=true`, a missing `contracts/` directory fails the
test instead of skipping it.

To change the contract:

1. Change the server, and run the contract test. It fails and shows a diff for each changed file.
2. Edit the file in `contracts/api/` by hand to match. There is no command that writes the files,
   so each change is in the pull request for a reviewer to read.
3. If the app reads the changed field, change the ScanmeKit model and the check in
   `ios/ScanmeKit/Sources/ScanmeKitChecks/main.swift`. Then run `swift run ScanmeKitChecks`.
4. For a new response that the app decodes, add a step to the server scenario, a check to
   `contractChecks()`, and the new file.

Installed apps keep the old models. Add fields, but do not remove or rename a field, change its
type, or make a required field null, unless every supported app version can decode the result.

## Documentation check

`make docs-check` runs `server/tools/docs_links.py` on `README.md` and every Markdown file in
`docs/`. It checks links, images (including HTML `a` and `img` tags), and heading anchors. It does
not fetch external URLs.

The checker needs the repository mounted at `/repo`, as `make docs-check` does. Without the mount,
it exits with code 1. A "missing target" message means the linked file or image moved. A "missing
fragment" message means that the heading no longer matches the link.

## Production deploy smoke

`.github/scripts/deploy-smoke.sh` boots the production stack in `deploy/` with the storage overlay
on `localhost`. The `deploy-smoke` job in [backend.yml](../.github/workflows/backend.yml) runs it.
It also adds `.github/scripts/deploy-smoke.compose.yaml`, which the smoke uses only:

- Mailpit, the mail server. It requires STARTTLS. The script makes a throwaway CA and a certificate
  for the name `mailpit`. The api trusts only that CA (`SSL_CERT_FILE`), so the email code goes
  through the verifying STARTTLS path in `app/core/email.py`.
- `.github/scripts/anthropic-stub.py`, a stand-in for the Anthropic Messages API. The worker runs
  the real `claude` provider with `ANTHROPIC_BASE_URL` set to the stub. The stub checks the API
  key, the forced `record_lead` tool, and the JPEG. It answers with one `record_lead` tool call.
  For any other request it answers 400.

The script checks `/health`, the auth configuration, the migration, the workers, and a presigned
upload. Then it runs one capture through Caddy over HTTPS, one check that the api refuses a mail
server it does not trust, and one check that an unexpected error does not break the next request.
It prints a `---` line for each step:

1. Start an email sign-in for `owner@example.com`, and read the code from the Mailpit API.
2. Verify the code. The first user is the owner.
3. Create an event.
4. Get a presigned upload, and put a fictional badge photo (`server/eval/images/`) through the
   storage domain.
5. Capture a photo lead with an `Idempotency-Key`.
6. Poll the extraction status until it is `done`, and check that the stub's contact fields are on
   the lead. This step goes through the api, Redis and ARQ, the worker, the store, the stub, and
   Postgres.
7. Export the event as CSV, and check that the lead's row is in the file.
8. Recreate only the api, trusting only an impostor CA (`untrusted-ca.pem`: the same name as the
   smoke CA, with its own key). Start an email sign-in twice for a new address. Each request must
   answer 503 with the body that [API reference](api.md#auth) gives. The api log must show both
   requests and `CERTIFICATE_VERIFY_FAILED` at the `starttls` step, and Mailpit must not get a new
   message. The second request is a 503 and not a 429, so the failed start left no pending code.
   The script does not retry: a 502 fails the step.
9. Revoke the app role's privileges on the `auth_request` table, so that an email sign-in fails
   with an error that the api does not handle. Twenty times, send that request and then, on the
   same connection to Caddy, a `POST /v1/auth/refresh`. Each pair must answer 500 and then 401,
   and the api log must show all twenty refresh requests. Before the fix, uvicorn closed the
   connection after the 500, Caddy sent the next request on it, and answered 502. Caddy does not
   retry a `POST`. Then the script restores the privileges.

On failure, the script prints the container state and logs. It always runs `docker compose down
-v`. To run it on your computer, run this from the repository root:

```sh
.github/scripts/deploy-smoke.sh
```

It needs Docker, curl, and openssl, and host ports 8080 and 8443. To use other ports, set
`SCANME_HTTP_PORT` and `SCANME_HTTPS_PORT`. It uses its own project name (`scanme-smoke`; set
`SCANME_SMOKE_PROJECT` to use another) and a generated env file, so it does not touch
`deploy/.env` or another stack. The built images stay after the run.

A pass does not prove public certificates, a real mail relay, what the real Anthropic API answers,
or sign-in with a real identity provider (SSO). For those, check a real deploy as
[Check the deploy](self-hosting.md#5-check-the-deploy) describes.

## Browser portal tests

```sh
cd server
make test-web
```

This needs only Docker. The target builds `server/docker/Dockerfile.browser` (the Playwright
Chromium image plus the `browser` dependency group). The image tag must match the `playwright`
version in `uv.lock`. The tests start their own API and a synthetic OIDC server inside the container.
They use the `scanme_test` database, fictional users, and in-memory email.

- Do not run `make test-web` and `make test` at the same time. Both use `scanme_test`.
- A missing tool, an unavailable app, or a skipped scenario fails the target.
- `make test` skips `tests/browser`. CI runs those tests in a separate step.
- Screenshots go to the ignored `output/playwright/` folder.

The scenarios cover sign-in with and without JavaScript, owner and member access, logout, keyboard
focus, desktop and 375 px layouts, light and dark appearance, 200% text size, and the portal
pages. They do not cover real Okta, Safari, or the 10,000-lead performance goal. See
[Portal authentication](portal-auth.md).

## PostgreSQL upgrade test

`.github/scripts/test-postgres-upgrade.sh` tests `deploy/scripts/upgrade-postgres.sh` (see
[Upgrading PostgreSQL 18 → 19](self-hosting.md#upgrading-postgresql-18--19)). The
`postgres-upgrade` job in [backend.yml](../.github/workflows/backend.yml) runs it, so it runs with
the backend suite, which includes every change to `deploy/`.

The test starts `db`, `redis`, `migrate`, and `api` from `deploy/compose.yaml` on `postgres:18`.
It runs the migrations, and seeds teammates, an event, and leads through the API with the demo
kit. One lead gets a note with quotes, a backslash, control characters, and non-ASCII text. The
test records a snapshot of the database: the row count and an md5 of the rows of every table, the
roles and their password hashes, the grants, the columns, constraints, and indexes, the
sequences, and the alembic version. Then, on the committed `compose.yaml`:

1. `db` refuses to start on the 18 volume, and its log names the upgrade script.
2. The upgrade gives the same snapshot on 19. Alembic is at head, and the API answers `/health`
   in production. The columns, constraints, and indexes are also the same as in a new install on
   19.
3. A second run changes nothing.
4. `--rollback` brings back the 18 data as it was, and the upgrade then runs again.
5. `--remove-old` deletes the 18 data only.
6. The script refuses a volume with another major version or with no data, and changes nothing.

A restore stores the `IN (...)` lists of `CHECK` constraints and partial indexes in an equivalent
form, with a cast on each value. PostgreSQL 18 does the same. The test compares the definitions in
that form.

Run it from the repository root:

```sh
.github/scripts/test-postgres-upgrade.sh
```

It needs Docker and openssl, and no free host port. It uses its own project name
(`scanme-pgupgrade`, or `SCANME_UPGRADE_TEST_PROJECT`) and a generated env file. It always
removes its containers, volumes, and built images. A pass does not prove Caddy, the bundled store,
or the workers on 19. The deploy smoke checks those.

## Native Simulator tests

```sh
export DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer
cd ios
xcodegen generate
xcodebuild test -project Scanme.xcodeproj -scheme Scanme \
  -destination 'platform=iOS Simulator,name=iPhone 17 Pro' \
  -parallel-testing-enabled NO -resultBundlePath /tmp/scanme-tests.xcresult \
  CODE_SIGNING_ALLOWED=NO
```

- After you add a test, run `xcodebuild clean test` once. Without `clean`, a stale test bundle can
  run and report the old test count. Check that the new test name appears in the output.
- Use a new `-resultBundlePath` for each run. Run only one `xcodebuild` at a time on a Simulator.
- If several Simulators share a name, use `-destination 'id=<UDID>'`. This happens on Xcode 27.
  List the IDs with `xcrun simctl list devices available`.

The normal UI tests use `FakeAPI` and no backend. They cover navigation, accessibility, light and
dark appearance, offline caches, shared edits, exports, and the account lifecycle. The unit tests
cover the SwiftData queue recovery, event dates, contact-button layout, and color contrast.

`LocalBackendUITests` and `LiveBackendUITests` need a real backend, so CI never selects them
(`HOSTED_SKIP_CLASSES` in ios.yml). Each CI shard fails when its result bundle reports a number of
skipped tests other than `EXPECTED_SKIPPED_TESTS` (0).

Each CI shard creates a new Simulator with `.github/scripts/ios-sim-setup.sh`. The script turns
off keyboard features that the tests do not use (autocorrection, predictions, slide to type and
its tip), stops the push service, and detaches the hardware keyboard. Then the shard runs `SimulatorWarmUpUITests` once, so that the first keyboard does not
appear inside a timed test. The script changes only the Simulator that it creates. Do not run it
against a Simulator that you use for other work. The shard also turns off Spotlight indexing on
the runner.

On hosted runners, the Simulator sometimes drops a tap before the app gets it: backboardd logs
"skipping event" for the rest of the touch. During the CI tests, the test runner reads those
messages and taps once more after a dropped tap (`ios/UITests/DroppedTapGuard.swift`). The
"Simulator log summary" step lists each tap that it repeated. Without
`TEST_RUNNER_SCANME_DROPPED_TAP_LOG`, as in local runs, taps are not changed.

Two tests in `NativeAppearanceUITests` change real Simulator accessibility settings:
`testReducedTransparencyAndIncreasedContrast` and `testReducedMotion`. They skip on hosted CI
([#19](https://github.com/rdegges/scanme/issues/19)). Run them on a disposable,
English-language Simulator before a release. Do not use that Simulator while they run. If a run is
stopped early, check **Settings → Accessibility → Motion** and **Display & Text Size**.

Simulator tests do not replace a check on a physical iPhone. A passing run does not prove camera
behavior, VoiceOver on a real device, or that an installed mail app opens from a lead.

To export the screenshots from a run:

```sh
xcrun xcresulttool export attachments --path /tmp/scanme-tests.xcresult \
  --output-path /tmp/scanme-test-attachments
```

### App against a local backend

`LocalBackendUITests` uses a real backend instead of `FakeAPI`. It covers developer sign-in, event
creation, manual capture, QR import, photo upload with worker completion, Keychain persistence
across a restart, edits, export, remote photo review, lead deletion, and archiving. It expects the
`stub` extractor, so it tests the upload and queue path, not OCR accuracy.

Use a disposable local stack and a dedicated English-language Simulator. Start the stack without
paid OCR. Run this from `server/`:

```sh
EXTRACTION_PROVIDER=stub ANTHROPIC_API_KEY= AUTH_DEV_BYPASS=true make dev
make seed
```

Do not run this against a stack that holds real data. Then run this from `ios/`:

```sh
export DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer
xcodegen generate
xcrun simctl boot '<disposable-simulator-UDID>'
xcrun simctl bootstatus '<disposable-simulator-UDID>' -b
xcrun simctl addmedia '<disposable-simulator-UDID>' ../docs/samples_qr_badge.png
TEST_RUNNER_SCANME_LOCAL_E2E_CONFIRM=synthetic-data-only \
TEST_RUNNER_SCANME_LOCAL_E2E_URL=http://localhost:8000 \
TEST_RUNNER_SCANME_LOCAL_E2E_EMAIL=demo@scanme.app \
xcodebuild clean test -project Scanme.xcodeproj -scheme Scanme \
  -destination 'id=<disposable-simulator-UDID>' -parallel-testing-enabled NO \
  -only-testing:ScanmeUITests/LocalBackendUITests \
  -resultBundlePath /tmp/scanme-local-backend.xcresult \
  CODE_SIGNING_ALLOWED=YES CODE_SIGN_IDENTITY=- \
  CODE_SIGN_ENTITLEMENTS="$PWD/Config/SimulatorTesting.entitlements"
```

The test skips unless you set these variables, and it refuses a host that is not loopback. The
Simulator-only entitlements are required: without them, tokens live only in memory, and the
restart checks fail. The test signs out the Simulator's session, creates an event named
`Native Local QA ...`, and archives it on success. A failed run can leave that event behind. The
test never deletes other events or leads.

## Unsigned Release archive

```sh
cd ios
xcodebuild archive -project Scanme.xcodeproj -scheme Scanme -configuration Release \
  -destination 'generic/platform=iOS' -archivePath /tmp/Scanme.xcarchive \
  CODE_SIGNING_ALLOWED=NO CODE_SIGNING_REQUIRED=NO
```

Check the version, the privacy manifest, and the default server URL in the archive. This proves
packaging only. It does not prove Apple signing, App Store review, or camera behavior.

## Extraction eval

`make eval` (from `server/`) runs the configured extraction provider on the fictional badge images.
It uses AI credits when `EXTRACTION_PROVIDER=claude`. Run it again after you change the model or
the prompt. Put real, consented examples only in the ignored `server/eval/real/` folder, and follow
your organization's data rules. See the [eval guide](../server/eval/README.md).

## Hosted acceptance (disposable deployment)

Use a disposable deployment with HTTPS, private S3-compatible storage, Redis, Postgres, a running
worker, and an Anthropic key. Sign in once as an owner and once as a member. Give the tokens to the
terminal through your environment or a secret manager. Do not paste them into scripts.

```sh
cd server
export SCANME_E2E_URL=https://your-test-api.example.com
export SCANME_E2E_CONFIRM=synthetic-data-only
# Set SCANME_E2E_OWNER_TOKEN and SCANME_E2E_MEMBER_TOKEN privately.
uv run python eval/live_smoke.py
```

The script creates a QA event. It processes the 12 committed fictional images and one repeat badge.
It checks private uploads, extraction and review routing, idempotent replay, member limits, shared
edits, explicit clears, duplicate totals, CSV and JSON exports, formula neutralization, and event
metadata. It also checks that teammates can fetch byte-identical original photos through the API.

The script deletes its manual lead and its repeat capture. The other synthetic leads stay for
native review. Archive the QA event afterward. Then check on your own that the originals of the
other leads still exist, and that the deleted capture's object is gone after its upload URL
expires plus five minutes. An anonymous `403` proves privacy, not deletion.

### Native app against the hosted backend

`LiveBackendUITests` uses the real app, Keychain, disk store, HTTPS API, and browser OIDC flow.
Its login automation targets a disposable Dex identity provider, not a production Okta page.

```sh
cd ios
# Use a dedicated Simulator: this test signs out its account and removes local data.
export TEST_RUNNER_SCANME_E2E_CONFIRM=synthetic-data-only
# Also export TEST_RUNNER_SCANME_E2E_URL, TEST_RUNNER_SCANME_E2E_EMAIL, and
# TEST_RUNNER_SCANME_E2E_PASSWORD privately, for your synthetic Dex account.
xcodebuild test -project Scanme.xcodeproj -scheme Scanme \
  -destination 'id=<UDID>' -parallel-testing-enabled NO \
  -only-testing:ScanmeUITests/LiveBackendUITests \
  CODE_SIGNING_ALLOWED=YES CODE_SIGN_IDENTITY=- \
  CODE_SIGN_ENTITLEMENTS="$PWD/Config/SimulatorTesting.entitlements"
```

The entitlements let the test check Keychain persistence without an Apple account. Never use them
for a device or distribution build. The Simulator camera button uses a bundled photo. The upload
and extraction are real.

UI automation can write typed test credentials to the Xcode logs, so treat logs and result bundles
as secrets. Rotate the disposable credentials when you finish. Never use a personal or company
password.

Finish with the device checklist in [iOS release](ios-release.md#device-qa-before-the-first-external-release).
Test the minimum supported iOS version and the version your marketers use.
