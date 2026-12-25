# Architecture

scanme has two parts: a native iOS app and a FastAPI backend. The app captures leads offline and
sends them to the backend. The backend reads the badge photos, stores the leads, and exports them.

One backend deployment serves one company. There is no tenant ID in the database.

```mermaid
flowchart LR
    subgraph phone["iPhone app (SwiftUI)"]
        capture["Capture: photo, QR import, manual"] --> queue[("SwiftData queue")]
        queue --> sync["SyncService"]
    end

    browser["Admin browser"]

    subgraph backend["Backend (FastAPI)"]
        api["API at /v1"]
        portal["Portal at /admin"]
        worker["Worker (ARQ)"]
        mworker["Marketo worker (ARQ)"]
    end

    db[("Postgres")]
    redis[("Redis")]
    s3[("S3-compatible storage")]
    claude["Anthropic Claude"]
    marketo["Marketo (optional)"]

    sync -->|"HTTPS, bearer token"| api
    sync -->|"photo upload (presigned PUT)"| s3
    browser --> portal
    api --> db
    portal --> db
    api -->|"queue jobs"| redis
    worker --> redis
    worker --> db
    worker -->|"read photos"| s3
    worker -->|"read badge"| claude
    mworker --> db
    mworker -->|"push leads"| marketo
```

## iOS app (`ios/`)

- **UI.** SwiftUI. The minimum version is iOS 18. The app builds against the iOS 26 SDK and uses
  Liquid Glass where available. XcodeGen creates the Xcode project from `project.yml`. The
  `.xcodeproj` is not in git.
- **ScanmeKit** (`ios/ScanmeKit/`). A Swift package that uses only Apple frameworks. It holds the
  API models, the `APIClient`, the sync rules, and an in-memory `FakeAPI` for tests. It builds
  without Xcode.
- **Offline first.** The app writes every capture to a local SwiftData store at once.
  `SyncService` sends the queue while the app is open, with retries and an idempotency key for
  each lead. While the app is online and open, it retries every 15 seconds. iOS can pause the app in
  the background. Sync then waits until you open the app again.
- **Data on the phone.** The phone keeps team data only while its owner is signed in.
  - Sign-out asks for confirmation and states how many unsynced leads the phone will lose. It then
    removes all leads, photos, and the cached event list.
  - If the server reports a deactivated account (`401 account_disabled`), the app does the same
    and shows the reason.
  - An expired token keeps the data. The rep signs in again, and sync continues.
  - A different account on the same phone starts with an empty store.
  - The app caches the event list and the questions of opened events, so they work offline.
  - The data is excluded from device backups and uses iOS file protection. Local deletion is not
    secure erasure.
- **Tests.** With `UITEST=1` (Debug builds only), the app uses `FakeAPI` and a seeded session.
  UI tests then run without a backend. In the Simulator, the camera uses a bundled sample image.

## Backend (`server/`)

- **Stack.** FastAPI, SQLAlchemy 2.0 (async, asyncpg), Postgres 19, and Alembic migrations.
- **Worker.** An ARQ worker with Redis reads the photos. The `ExtractionJob` table row is the
  durable record, so a lost queue message does not lose work.
- **Badge reading.** The worker sends the photo to Claude and gets structured fields back.
  `EXTRACTION_PROVIDER` selects `claude`, `stub` (fixed answers for tests), or `disabled`.
  A lead goes to **Needs review** when the provider is off, confidence is low, or required
  details are missing.
- **Photo storage.** Phones upload photos straight to S3-compatible storage with a presigned PUT
  URL. RustFS runs locally, and any S3 store works in production. Photos stay with their lead for
  review. The API serves them to signed-in teammates from a `no-store` endpoint. There are no
  public photo URLs. The worker deletes the photos of deleted leads and abandoned uploads.
- **Event dates.** `starts_at` and `ends_at` are calendar dates, despite their names. A missing
  end date means a one-day event, and an end date is inclusive. Reports use the event's time zone.
- **Sign-in.** OIDC with PKCE, an email code, or both. The API issues a JWT access token and
  a revocable refresh token. The first user to sign in becomes the `owner`.
  `ALLOWED_EMAIL_DOMAINS` limits who can sign in.

### Management portal (`server/app/web/`)

The portal is a server-rendered FastAPI sub-app at `/admin`. It uses Jinja2 templates in
`app/templates/admin/` and a few small scripts in `app/static/admin/`. It has no JavaScript
framework.

The portal and the `/v1` API call the same functions in `app/core/`, so both follow the same
rules. Browser sessions are separate from the app's tokens. Forms use CSRF tokens. A revision
check turns two conflicting edits into a visible conflict. The `admin_activity` table records
each admin action with IDs and counts only. See [Portal authentication](portal-auth.md).

### Marketo (optional)

`MARKETO_PROVIDER` is `disabled` by default. The `stub` value is a test fake and is refused on
hosted deployments. The `live` value needs a base URL, a client ID, and a secret.

- An admin sets the Marketo program and member status on the event, runs **Check**, and then
  turns on the push for that event.
- One Marketo program belongs to at most one event. A partial unique index on
  `event.marketo_program_id` enforces this, archived events included. **New from Marketo** on the
  Events page creates an event from a cached program that no event has. It reads only the cache.
- The Marketo worker (`marketo-worker`) runs every `MARKETO_SYNC_INTERVAL_SECONDS`.
  It decides which leads are queued or held, then sends the queued leads. It sends the same raw
  values as the CSV export.
- `core/marketo.py` is the client. `core/marketo_sync.py` keeps the sync rows.
- scanme never deletes or unsubscribes anyone in Marketo.
- Tests use mock responses based on Adobe's documentation. Nobody has run the live client against
  a real Marketo instance. The CSV export remains the fallback.

For worker jobs, limits, and alerts, see [Operations](operations.md#marketo-worker).

### Email lookup (optional)

For a lead captured without an email, the worker can look one up. `ENRICHMENT_PROVIDER` is
`disabled` by default, and an admin must also turn it on for each event. The worker sends the
name and company to Sumble and Claude. It writes an address only when both return the same one.
Hosted deployments refuse any provider for now. See [Security](../SECURITY.md) for the data that
leaves scanme.

## What happens to one lead

1. The rep captures a lead. The app saves it in SwiftData and queues it.
2. `SyncService` uploads the photo with a presigned PUT. It then sends
   `POST /v1/events/{id}/leads` with an `Idempotency-Key`.
3. The API stores the lead once, even if the app retries. It treats a second lead with the same
   email in the same event as a duplicate. It queues a reading job.
4. The worker sends the photo to Claude and saves the fields and a confidence score.
   - Low confidence, an incomplete contact, or a missing required answer sets `needs_review`.
   - A repeat photo that shows an existing email becomes a duplicate. It keeps its own notes.
   - Provider rate limits and outages are retried before the lead goes to review.
5. The app polls for the result and merges the fields. The rep's own edits win.
6. The lead list is shared. When a rep opens the event or refreshes the list, the app pulls the
   event's leads and merges them by server ID (`LeadReconciler` in ScanmeKit).
   - Teammates' leads appear. Their edits replace fields that this rep has not changed.
   - A lead deleted on the server disappears after a complete pull.
   - Edits go up as a `PATCH` of the changed fields only. A cleared field is sent as an explicit
     `null`. Two reps who edit different fields of one lead do not overwrite each other.
7. The server computes stats and the leaderboard. An owner or admin exports CSV or JSON.

## Scope

scanme captures leads and exports them in a clean but raw form. It does not normalize values to
CRM dropdowns, score leads, or fill other fields. Other tools do that after the export.
The only CRM connection is the optional Marketo push.

See the [API reference](api.md) for the endpoints and [Self-hosting](self-hosting.md) to run your
own instance. The [design overview](BUILD_PLAN.md) explains the main design decisions.
