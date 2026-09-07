# Go-live and operations

## Release gate

Treat a working QA preview as a rehearsal, not a production tenant. Do not reuse a synthetic test
identity provider, example.com allowlist, or disposable object store for real attendees.

- [ ] Use a dedicated production database, Redis, private bucket, and HTTPS API hostname.
- [ ] Set the organization, company email-domain allowlist, and a unique generated JWT secret.
- [ ] Configure real SSO (or verified SMTP), disable developer bypass, and verify sign-in with two company accounts.
- [ ] Have the intended owner sign in first, then confirm member/admin permissions and offboarding.
- [ ] Verify API and worker run the same release and share the database, Redis, bucket, endpoint, and extraction model. Stop the old purge-on-extraction worker before upgrading photo retention.
- [ ] Scan a synthetic badge; verify extraction, original-photo review from both phones, then lead/photo deletion.
- [ ] Remove blanket current-object expiration from the capture bucket. Verify the cleanup worker, database backups, failure alerts, and a tested restore procedure.
- [ ] Publish the organization's privacy/support pages and review AI processing and attendee retention with the appropriate internal owners.
- [ ] Complete the physical-device, signing, and TestFlight checks in [iOS release](ios-release.md).
- [ ] Run the automated checks on the release commit, restore any unavailable CI/security services, and review their findings.
- [ ] Get an event marketer to complete the [field guide](field-guide.md) without developer help.

Before publishing an open-source release, also review repository history and artifacts for secrets,
enable private vulnerability reporting, make the intended source repository publicly accessible,
and verify that a fresh fork can run the quickstart. Changing repository visibility is an explicit
release decision; running acceptance tests does not publish it automatically.

## Synthetic data only

This rule is a written policy, not a gate: no code or check enforces it. Until every item below
is true, capture only badges of your own staff and fictional badges. Do not capture real attendees.

- Legal approved the attendee consent notice, and the app shows it.
- The data owners approved AI processing of badge photos and the retention periods.
- A ruling covers data residency for the region of the database and the bucket.
- A restore drill passed (see [Backup and restore](#backup-and-restore)).
- A failed worker cron job sends an alert to an owned channel.

Most cron failures do not send an alert. A failed worker sweep only writes a log line, and the
worker runs it again on the next schedule. Docker restarts a crashed service, but it sends no
notification, and nothing reports errors in the log. The Marketo sync is the exception. When it stalls or
fails, the portal shows a banner, and the worker posts an alert to `ALERT_WEBHOOK_URL` if you set
it. See [Marketo health](#marketo-health).

## Stand-in identity and storage

A stand-in deployment runs the production stack (`deploy/`) before the real identity provider
and bucket are ready. Two stand-ins take their place:

- The identity stand-in: Dex with example.com test users and a native PKCE client only, on a host
  name of its own.
- The storage stand-in: the bundled object store of `deploy/compose.storage.yaml`, with a private
  bucket on a volume that you delete at the swap.

The stand-in phase permits synthetic data only. A green boot proves that the configuration is
filled in. It does not prove that the deployment is ready for attendee data.

Never give stand-in users a real company domain. Sign-in matches an account by subject, then by
email. A stand-in user on the real domain can collide with the same person's later SSO identity.

To configure the stand-in:

- Keep `COMPOSE_FILE=compose.yaml:compose.storage.yaml` in `deploy/.env`. The overlay sets
  `S3_ENDPOINT_URL` and `S3_PUBLIC_ENDPOINT_URL` on the API and on the worker.
- Set `OIDC_ISSUER` and `OIDC_CLIENT_ID` in `deploy/.env` to the Dex issuer and client.
- Set `ADMIN_PORTAL_ENABLED=false` in `deploy/.env` before the first start. The identity stand-in
  has no browser client, so the management portal cannot run.

A verification pass holds only for the release that you checked. Check again after each upgrade
(`git pull && docker compose up -d --build`).

Run the [live smoke test](testing.md) (`eval/live_smoke.py`) only in the stand-in phase. Its
docstring forbids production tenants, and it leaves test events behind. This is one more reason
for the wipe below.

### Swap to the real identity provider and bucket

The swap must wipe the stand-in data. Identities are stored as `<issuer>#<sub>`, so without a
wipe the stand-in rows are orphaned and a stand-in user stays the owner.

1. In `deploy/`, stop the stack: `docker compose down`. It keeps the volumes.
2. Wipe Postgres and Redis, so that no queued jobs point at old leads:
   `docker volume rm scanme-prod_db_data scanme-prod_redis_data`. The next start creates the
   roles again and runs the migrations.
3. Rotate `JWT_SECRET` in `deploy/.env`.
4. Set the new `OIDC_ISSUER`, `OIDC_CLIENT_ID`, `ALLOWED_EMAIL_DOMAINS`, and `S3_*` values in
   `deploy/.env`. For an external bucket, set `COMPOSE_FILE=compose.yaml`. For AWS S3, leave
   `S3_ENDPOINT_URL` and `S3_PUBLIC_ENDPOINT_URL` empty. For any other S3-compatible store, set
   both to the real provider's endpoints.
5. Start the stack: `docker compose up -d`.
6. Have the intended owner sign in first, so that they become the owner.
7. Delete both stand-ins: stop Dex, and delete the `scanme-prod_s3_data` volume if you no longer
   use the bundled store. No further decision is necessary.
8. Run the real verification list ([Release gate](#release-gate)), without the live smoke test.

## Deploy safely

Run backend tests, Swift checks, simulator tests, and an unsigned Release archive first. Check
`deploy/` with `make deploy-check` in `server/`. Keep API/worker changes and migrations backward
compatible: during `docker compose up -d --build`, old and new containers can run against the same
database. For a coordinated schema change, deploy the migration and the API first
(`docker compose up -d --build migrate api`), verify health, and then update the workers
(`docker compose up -d --build worker marketo-worker`). Do not downgrade a database automatically
during rollback.

Migration 0028 adds the one-program-one-event index. If the database already has a Marketo
program on more than one event (archived events count), the migration stops, names the program
and the event ids, and changes nothing. Before you deploy it, run this read-only query:
`SELECT marketo_program_id, array_agg(id) FROM event WHERE marketo_program_id IS NOT NULL GROUP BY 1 HAVING count(*) > 1`.
If it returns rows, clear the program on all but one event of each row on that event's Marketo
page, then deploy.

`GET /health` verifies the API and database; it does not prove Redis, S3, SSO, email delivery, or
AI extraction. The [live smoke test](testing.md) checks the business flow on a disposable deployment.
Use a small synthetic capture after a production deployment rather than running a full QA corpus
in the production tenant.

## Marketo worker

`marketo-worker` runs the Marketo jobs on its own arq queue (`arq:marketo`). Extraction
work on `worker` cannot delay them. The `marketo_sync` rows in Postgres are the queue.
Redis only starts the runs, so a lost Redis job loses no work. The worker runs these jobs:

- The tick, every `MARKETO_SYNC_INTERVAL_SECONDS` (default 10): the eligibility sweep, then one
  sync run. A lead that becomes eligible goes to Marketo at the next tick.
- The hourly backstop at minute 37: the purge of retired connections, then a sweep of every synced
  and held row.
- The program list refresh: a full run every night at 07:23 UTC, a resume at minute 53 of each
  hour, and **Refresh list** on the Company page. It takes neither the push lock nor any sync row,
  so it runs alongside the ticks. See the program list notes below.

One tick runs at a time. A sync run can take up to 20 minutes. A tick that starts during that time
finds the push lock held and does nothing. New leads then wait until the run ends. The push lock
is a session-level Postgres advisory lock. Thus the worker must connect to Postgres directly, not
through a pgbouncer in transaction mode.

If the connection of the lock drops in the middle of a run, Postgres frees the lock, and the next
tick can run alongside that run. The claim SQL (`state='queued'`) still stops any row from being
sent twice. If another session holds the push lock, every tick returns 0 and logs nothing. The
sync then stops silently until the [Marketo health](#marketo-health) rules report the backlog.

A tick with nothing to do sends no Marketo request and writes no log line. A tick that sweeps or
sends rows logs `marketo sweep: ...` and `marketo sync: ...` lines.

- Run one instance only. `deploy/compose.yaml` sets `replicas: 1`. Do not scale it.
- With `MARKETO_PROVIDER=disabled`, the worker stays up. Its only work is the hourly purge of the
  persons of retired Marketo connections, 30 days after the retirement. A connection is retired
  when you change the Marketo instance or API user. A stopped worker does not purge.
- Before you stop the worker (`docker compose stop marketo-worker`), make sure that the count from this query is 0. If it is more
  than 0, keep the worker running until 30 days after the latest `retired_at`, plus one hourly run.

  ```sql
  SELECT count(*), max(c.retired_at)
  FROM marketo_person p JOIN marketo_connection c ON c.id = p.connection_id
  WHERE c.retired_at IS NOT NULL;
  ```
- At startup, with Marketo on, the worker waits until the database is at its migration head. It
  logs `marketo worker: waiting for migrations (...)` every 5 seconds and never exits. If the
  database has a revision that the worker does not know, the database is newer than the code. The
  worker then logs a warning and starts.
- On shutdown or a run timeout, the sync gives back the rows that it did not send: they are queued
  again with the attempt refunded. A row in a Marketo request at that time, or one already
  upserted, stays claimed. The next run resumes it after the 30-minute stale-claim age.
- The worker also keeps a copy of the Marketo program list and the statuses of their channels
  (`marketo_program`, `marketo_channel`; program metadata only). A full refresh runs every night
  at 07:23 UTC, after Marketo's daily quota resets. An admin can start one with **Refresh list**
  on the Company page, at most once in 5 minutes. A real instance with about 6,000 programs costs
  about 60 calls: 200 programs per page, the folder trees, and one call per channel.
- A refresh stops at 50 pages (10,000 programs), at the 20-minute deadline of a sync run, or on a
  Marketo error such as a spent call budget, 606, 607, or a folder tree past 5,000 nodes. It
  keeps its place, and the run at minute 53 of each hour continues it. If the stop was on the
  folder setting (a folder that is not found, or a tree past 5,000 nodes), the hourly run does not
  try again: only the nightly run and **Refresh list** do. After you change
  `MARKETO_PROGRAM_FOLDER_IDS`, the hourly run starts a new list for the new folders.
- A refresh deletes programs that Marketo no longer has only after it has read every page. It
  also deletes a program that only a Check stored and that Browse did not list. The Company page shows when the list was last complete, the programs outside
  the folders in `MARKETO_PROGRAM_FOLDER_IDS`, and why the last run stopped, with the number of
  runs in a row that stopped on an error. The worker logs `marketo programs: refresh stopped
  (...)`.

### Marketo health

scanme reads the health of the Marketo sync from its own database, not from Marketo. The sync is
unhealthy when one of these is true:

- A lead failed (state `failed`).
- A lead that is not in Marketo yet (queued, running, or failed) waited longer than
  `MARKETO_HEALTH_MAX_AGE_MINUTES` (default 15). The wait starts at the last change to the lead,
  when its sync row was made, or when the row was queued again, whichever is latest. A retry does
  not start the wait again.
- A lead of an enabled event waited that long for the Marketo worker. It has no sync row, or its
  row is older than the last change to the lead. The wait starts at the last change to the lead.
  This rule finds a stopped sweep, for example a dead Marketo worker or a push lock held elsewhere.

Leads that wait for a person (a review, consent, a duplicate) do not make the sync unhealthy.
Leads that wait for a Check do, after the same maximum age: the Marketo connection changed, or
Marketo refused the event's program or status. The **Marketo sync** page counts them as paused.

The portal shows the health in three places:

- A banner on every page for owners and admins, while the sync is unhealthy.
- The **Marketo sync** page (`/admin/marketo`). It shows each event's failed, retrying, paused, and
  held leads, and how long its oldest unsynced lead has waited. **Retry all failed** sends the
  failed leads of every event again.
- The banner "No alert target is configured", while `MARKETO_PROVIDER=live` and
  `ALERT_WEBHOOK_URL` is empty. The API also logs a warning at startup.

A lead in an event that an admin turns on just now has no sync row for up to one tick. If its last
change is older than the maximum age, the banner can show for those seconds.

#### The alert

`worker` checks the health every 5 minutes. It runs the check, not
`marketo-worker`, because the check must still run when the Marketo worker stops. With
`ALERT_WEBHOOK_URL` empty, the check does nothing.

- When the sync is unhealthy, the worker posts one message with counts only. The message contains
  no event name, lead name, or email.
- A Redis key with a 6-hour expiry stops a repeat of the message. While the sync stays unhealthy,
  the message comes again every 6 hours.
- If the Redis check of that key fails, the worker posts the message anyway.
- When the sync is healthy again, the worker posts one resolved message.
- If the worker cannot read the health from the database, it posts an alert that says so.
- If the webhook refuses the message, the worker logs the HTTP status and tries again 5 minutes
  later.

The body is Slack-compatible JSON: `{"text": "..."}`. The webhook URL is a credential. scanme
never logs it.

To turn on the alert:

1. Make an incoming webhook for a channel that your team owns, for example in Slack.
2. Set the webhook URL as `ALERT_WEBHOOK_URL` in `deploy/.env`. The URL must start with
   `https://`. Compose gives it to `worker`, which posts the alert, and to `api`, which uses it
   only to know that an alert target exists.
3. Run `docker compose up -d` to restart both services with the value.

A sent alert proves that the database showed a failed lead or a late lead at that time. No alert
proves nothing if `worker` or Redis is down. Then extraction also stops, so users see the
problem quickly.

If you change `MARKETO_HEALTH_MAX_AGE_MINUTES`, set the same value on `api` and `worker`.
`deploy/compose.yaml` keeps the default of 15; to change it, add the variable to both services
in an extra compose file that you add to `COMPOSE_FILE`.

With MARKETO_PROVIDER=disabled the portal shows no health, but `worker` cannot see the
provider and still alerts while any event has Marketo push on or any failed sync row remains;
when you turn Marketo off, also clear ALERT_WEBHOOK_URL in `deploy/.env`. A row queued again
without a lead change (Retry, a consent release, a program or status change) is aged from the
time when it was queued again (`queued_at`). A row that was never queued again is aged from
when it was made.

#### A long Marketo outage

scanme retries a Marketo-side transient error forever: a Marketo server error (5xx), a timeout,
a lost connection, or an expired or invalid access token (601, 602). Such an error does not use one of the `MARKETO_MAX_TRIES` tries, and the lead does
not go to failed. The lead waits a random time before the next try. The longest possible wait
starts at 30 seconds and doubles after each error in a row, up to `MARKETO_MAX_BACKOFF_SECONDS`
(default 3600). After the first success, the wait starts at 30 seconds again.

During an outage, an admin sees this:

- For the first 15 minutes (`MARKETO_HEALTH_MAX_AGE_MINUTES`), the affected leads show as
  retrying on the **Marketo sync** page. Their last error is, for example,
  `Marketo http_5xx: Marketo server error`. The sync is still healthy.
- After that time, the banner shows on every portal page, and the alert goes to
  `ALERT_WEBHOOK_URL`. The **Marketo sync** page shows how long the oldest lead has waited.
- No lead shows as failed because of the outage, so **Retry all failed** has nothing to do for
  these leads.
- When Marketo answers again, each lead goes at its next try. After a long outage, that try can
  be up to `MARKETO_MAX_BACKOFF_SECONDS` later. Then the banner goes and a resolved message comes.

A run stops at the first such error. The leads that it did not send wait for the next tick, so an
outage costs about one failed request per tick. These requests count against scanme's call
budgets for as long as the outage lasts. On an instance that other integrations share, `MARKETO_DAILY_CALL_BUDGET`
is what limits that spend. If the daily budget runs out during the outage, the sync waits for the
next budget day after Marketo recovers. See [Marketo call budgets](#marketo-call-budgets).

A lead's own error (for example 1003 or 1007) still makes the lead fail. A fault in scanme itself
(`unexpected_error`) also still uses a try, so a fault that repeats ends in failed.

#### Refused credentials and a wrong program or status

Some errors are not about one lead. scanme pauses on them and fails no lead:

- **The connection.** Marketo denied access (603), or the token endpoint refused the client id,
  the secret, or the base URL. The run stops. Each lead that the run held goes back to queued
  with no try used. All of them wait the same random time, with the same limit as a transient
  error. Until that time passes, no run sends a request. The last error of the leads is
  `Marketo 603: ...` or `token_refused: ...`. After the maximum age, the banner and the alert
  show.
- **The event.** Marketo refused the member status for the program's channel (1025). The leads
  of that event wait with the reason "Marketo refused the program or status". New leads of the
  event wait too, and scanme sends nothing for the event. Other events continue. A program that
  Marketo cannot find during a push is not yet a pause: those leads fail, and need Retry after you
  correct the program and run Check.

To clear a connection pause, correct the credentials or the API role in Marketo. The leads go at
their next try, which can be up to `MARKETO_MAX_BACKOFF_SECONDS` later.

To clear an event pause:

1. Correct the program or the member status, in Marketo or on the event's Marketo page.
2. Run **Check** on the event's Marketo page.

If you changed the program or the status on the event's Marketo page, saving turned the push
off: turn it on again after the Check passes.

When the Check passes and the push is on, the waiting leads go at the next tick. The Check also sends again the
leads that a config error failed before this pause existed. Turning the push off and on again
does not clear the pause: only a passing Check does.

### Marketo lead fields

Check also reads the lead fields of the instance from Marketo (Describe Lead). Each field that
scanme writes must be in Marketo, must be writable, and must take text. Text fields have the type
string, text, or textarea. The standard email and phone fields can also have their own Marketo
type. When a field fails, Check fails and names the API name of the field. A field setting that
is empty is not sent, and Check does not check it.

A passing Check records the two field names that it checked. If you change
`MARKETO_FIELD_CONFERENCE_NOTES` or `MARKETO_FIELD_LIST_UPLOAD_OPT_IN`, every stored Check becomes
stale. Then the leads of each event wait with the reason "Push off or not checked" until a new
Check passes. The Company page shows the time of the last Check that still applies to the
current field names.

A pass does not prove that the role of the API user can write every field. A Check proves only
that Describe gave this result at that time.

To set the field names:

1. In `deploy/.env`, set `MARKETO_FIELD_CONFERENCE_NOTES` to the API name of the Conference Notes
   field, for example `Conference_Notes__c`.
2. Set `MARKETO_FIELD_LIST_UPLOAD_OPT_IN` to the API name of the List Upload Opt-In field, for
   example `listUploadOptIn`.
3. Run `docker compose up -d`. Compose gives the same values to `api` and `marketo-worker` and
   restarts both.
4. On the Marketo page of each event whose push is on, run **Check**.

Do step 4 also after the first deploy of the release that added this field check, whether or not the field
names are set. No Check from before that release checked the fields, so every one of them is
stale.

Marketo gives the length of a field in characters. `MARKETO_CONFERENCE_NOTES_MAX_BYTES` is a
limit in bytes. If the Conference Notes field holds fewer characters than this limit, the Check
result shows a warning with the length. To make every note fit, set
`MARKETO_CONFERENCE_NOTES_MAX_BYTES` to that length or less, in `deploy/.env`. One
character uses one to four bytes, so a byte limit at or below the length always fits. When Marketo gives no
length (a text field often has none), Check shows no warning.

### Marketo call budgets

Marketo limits each instance to 100 calls in any 20 seconds (error 606) and to a daily quota
(error 607). Every integration on the instance shares both limits. scanme counts each request
that it sends, token requests included, against two budgets of its own:

- `MARKETO_CALLS_PER_20S` (default 80) limits the requests of one process in any 20 seconds.
  When the window is full, the sync run stops and gives back its unsent rows with the attempt
  refunded. The next run continues. The API and the worker each have one window for all their
  requests. A Check usually sends four requests, so 80 leaves room under the limit of 100. The
  value must be 10 or more, because one event's push must fit in one window.
- The program list refresh on the Marketo worker shares the worker's window with the sync runs.
  It waits 1 second between its requests, so it sends at most 21 requests in any 20 seconds. The
  rest of the window stays for the sync runs. When the window or the daily budget refuses one of
  its requests, the refresh stops as a sync run does, and the hourly run continues it.
- `MARKETO_DAILY_CALL_BUDGET` (empty by default) limits the requests of all scanme processes in
  one budget day. The budget day starts at 00:00 UTC-06:00, because Adobe gives "12:00 AM CST"
  as the reset time of the daily quota. Before each request, the worker and Check reserve one
  unit in `marketo_call_usage`. When the budget is spent, the sync run stops as it does on a
  607. Its rows wait until the next budget day, with the last error
  `Marketo daily_budget: scanme's daily call budget is spent`. A Check fails with the same
  error.

The daily call budget is a self-imposed cap. It limits only the requests that scanme sends. It
does not show that the instance has quota left. A shared instance can already spend most of its
daily quota on other integrations before scanme sends a request. Thus a 607 from Marketo stays
the real signal that the quota is spent. While `MARKETO_DAILY_CALL_BUDGET` is empty, scanme has
no daily cap, writes no rows to `marketo_call_usage`, and protects nothing: the 607 is the only
stop.

The operator tools `make marketo-live` (at most 10 calls) and `make marketo-live-probe` (at most
25 calls) build their own client with their own hard cap. They do not use the 20-second window or
`marketo_call_usage`, so their calls do not count against either budget. Do not run them against
a production instance while the worker is busy.

Before go-live, do these steps:

1. Agree a daily number with the marketing operations team that owns the Marketo instance.
2. Set this number as `MARKETO_DAILY_CALL_BUDGET` in `deploy/.env`.
3. Run `docker compose up -d`. Compose gives the value to `api` and `marketo-worker` and restarts
   both.

This query shows the requests that scanme reserved on the last seven budget days:

```sql
SELECT day, used FROM marketo_call_usage ORDER BY day DESC LIMIT 7;
```

## Observe and respond

| Symptom | Check | Safe response |
| --- | --- | --- |
| API fails startup | `docker compose logs api` and its boot-check errors | Correct configuration; do not disable safety checks. |
| Captures stay on a phone | Connectivity, server URL, pending/failed indicator | Keep app open online, retry, or reauthenticate with the same account. Do not sign out to troubleshoot unsynced work. |
| Photos stay pending on the server | Worker deploy, Redis, job state from `/v1/leads/{id}/extraction` | Restore worker/queue access. The sweep recovers stale jobs within its configured window. |
| Provider unavailable | API key and worker extraction configuration | Set the key/restart the worker. Missing-provider jobs are retried automatically; attached photos stay available for review. |
| Repeated AI rate limits/outages | Provider usage limits and sanitized job errors | Restore capacity. Transient calls retry up to `EXTRACTION_MAX_TRIES`; exhausted jobs require review. |
| One person cannot sign in | IdP assignment, email domain, Team status | Confirm intended access before reactivation or relinking an identity. |
| Email lookups fail or stop | Worker log `enrichment: N job(s) failed, T timed out, M held by ENRICHMENT_DAILY_CAP`, and the lead's `enrichment` state and reason | Restore the provider key or quota. Lookups already skipped as `provider_unavailable` stay skipped. A transient failure retries up to `ENRICHMENT_MAX_TRIES`; a capped lookup waits for room under the cap. See [Email enrichment](#email-enrichment). |
| Marketo sync banner or alert | The portal's Marketo sync page, the Marketo worker log, and `last_error` of the event's leads | Make sure that `marketo-worker` runs (`docker compose ps`). Correct the cause that the lead's error gives, then use Retry. If the leads are retrying after a Marketo server error, a timeout, or a lost connection, Marketo is down: the leads go when it answers again, with no Retry. If the leads wait after a 603 or `token_refused`, correct the credentials. If they wait with "Marketo refused the program or status", correct the program or status and run Check. See [Marketo health](#marketo-health), [A long Marketo outage](#a-long-marketo-outage), and [Refused credentials and a wrong program or status](#refused-credentials-and-a-wrong-program-or-status). |
| Image deletion fails | Worker logs, bucket permissions, overdue `capture_image.delete_after` rows | Restore `DeleteObject` access. The worker retries automatically; verify storage removal after upload-URL expiry. |

Route deploy failures and health alerts to an owned team channel. Review extraction backlog and
costs during an event. Avoid collecting request bodies, attendee images, tokens, or presigned URLs
in logs. Database/job IDs are sufficient for most troubleshooting.

### Overdue photo deletions

The deletion sweep runs each minute. It claims up to 20 rows whose `delete_after` time has passed.
While a delete is in progress, it moves `delete_after` five minutes ahead. A row that stays
overdue shows that the sweep does not run, that the storage delete fails, or that a backlog is
still draining. This query counts
those rows:

```sql
SELECT count(*) AS overdue,
       min(delete_after) AS oldest_delete_after,
       min(deletion_started_at) AS oldest_deletion_started_at,
       count(*) FILTER (WHERE last_error IS NOT NULL AND last_error <> 'not_found') AS with_storage_error
FROM capture_image
WHERE deleted_at IS NULL
  AND (delete_after < now() - interval '15 minutes'
       OR deletion_started_at < now() - interval '15 minutes');
```

The storage measurement sweep also writes `last_error`, so treat `with_storage_error` as a hint.
The worker logs give the cause.

Confirming an event photo cleanup schedules every photo in the event at once, and the sweep
deletes 20 a minute. So a cleanup of N photos can leave rows overdue for about N/20 minutes on a
healthy deployment. Take two readings a few minutes apart. A count that falls is a backlog
draining. A count that holds or grows needs attention: read the worker logs for
`capture image deletion failed; will retry`.

## Email enrichment

With `ENRICHMENT_PROVIDER` set, the worker runs due lookups every 20 seconds, at most
`ENRICHMENT_CONCURRENCY` at once across every worker. Only events with auto-enrich on queue them,
and only for new leads that have no email after capture or extraction. A lead is looked up once.
If you set `ENRICHMENT_PROVIDER` back to `disabled`, queued and running lookups stay where they
are, and the lead keeps showing them as open; they resume when a provider is set again.
Turning auto-enrich off for an event stops new lookups for that event only; lookups it already
queued, including ones held by the daily cap, still run. To stop provider spend at once, set
`ENRICHMENT_PROVIDER` to `disabled`.

The daily cap is the one spending control scanme enforces. A pass means at most
`ENRICHMENT_DAILY_CAP` provider attempts start per UTC day (the day changes at 00:00 UTC). It does
not bound dollars: one attempt can make several paid calls, and the number of Claude web
searches per attempt is bounded by the research leg's own search limit, not by the cap. Size the
cap from the leads you expect plus a margin, and keep demo or test traffic on events with
auto-enrich off.

Failure signals:

- The worker logs one line per run with work (`enrichment: N job(s) claimed, ...`) and a warning
  when a lookup failed or the cap held one back. The lines carry counts only, never a name or an
  address.
- Each lead's `enrichment` object (API) shows the state: `failed` with a reason such as
  `provider_forbidden` or `provider_error`, or `queued` with reason `daily_cap` while the cap
  holds it. `skipped` with `provider_unavailable` means the provider has no key.
  The Work email lookup card on the portal's lead page shows the same lookup in plain words
  ("Couldn't finish", or "Looking up…" while the cap holds it). It shows no card for a
  skipped lookup.
- A lookup cut off at its deadline keeps its slot until its claim is 10 minutes old, then is
  retried; one cut off on its last attempt fails.

## Backup and restore

Back up the database and the photo volume on a schedule (see
[Back up](self-hosting.md#7-back-up)), keep the copies off the VM, and choose retention with your
data owners. A backup is not
verified until restored: restore into a separate isolated database, run the compatible migration
version, sign in with a synthetic test identity, and verify events, custom fields, leads, and exports.
Never connect a restore drill to the production API or worker. Record the recovery time and result.

Redis is transport, not the only record of work: durable extraction-job rows let the worker recover
missed jobs. Badge photos are kept for lead review until the lead is deleted or an admin removes
an archived event's photos from Storage; they are not a lead backup. Do not apply blanket bucket
expiration or run a worker that purges photos after extraction.
Restoring an old database can resurrect deleted contacts; apply your organization's deletion
records and retention procedures before returning a restored system to service.

## Management portal

The portal at `/admin` is on by default (`ADMIN_PORTAL_ENABLED`). Owners and admins sign in with
the company identity; members are denied. Turning it off returns 404 for every `/admin` path
and does not touch native app access. Browser sessions expire on idle and absolutely, and
removing a teammate's access ends their sessions on their next request. Every administration
action appears under Activity for `ADMIN_ACTIVITY_RETENTION_DAYS`.

## Photo storage measurements

The worker measures badge photos against the configured storage every 10 minutes
(`sweep_storage_measurements`): up to `STORAGE_MEASURE_BATCH` objects per run (50 by default),
unmeasured first, then measurements older than seven days. Six runs an hour at 50 objects keep a
seven-day refresh cycle for roughly 50,000 photos; raise the batch for a larger archive, or
accept older measurements. An object last seen absent is checked again on the next run, since a
signed upload may have landed after the first check. Each run is bounded by the worker job
timeout (`EXTRACTION_JOB_TIMEOUT_SECONDS`, 120 s by default), so a slow or hanging provider can
measure fewer objects per run than the batch size; what was recorded before the cut stays. A
"Last successful measurement" older than about eight days on a deployment with photos means the
sweep is not running: check the worker. The Storage page in the portal shows counts, known bytes, the number
still unmeasured, the last successful measurement, and the last measurement or deletion
failure. A failed provider call keeps the previous
size as a stale value and shows the failure; it never shows zero for an unknown size. Legacy
attachments that predate the photo registry are registered by the same sweep. No bucket
prefix is scanned and no object key or credential is shown.

## Removing an archived event's photos

The portal's Remove photos page (Storage, next to an archived event) previews the exact set of
server originals that can go, then asks for the event's name. The confirmation detaches the
photos from their leads and schedules the objects; the deletion sweep removes them after the
signed-upload window and updates the operation until every object is confirmed deleted or
absent. A provider outage shows as retrying with a sanitized reason and retries from the
durable records; a restart resumes from them too. Leads, answers, and exports stay. Photos
that arrive after the preview are never included, and a fenced photo can never be reattached.

## Administration activity retention

`GET /v1/admin-activity` explains who changed events, questions, teammates, and leads, who
exported, and when. Rows hold IDs, action names, changed field names, and counts only. The
worker deletes rows older than `ADMIN_ACTIVITY_RETENTION_DAYS` (default 90) once an hour, up to
5,000 per run in short batches. Choose the period with your data owners. An absent row after expiry means
no retained record, not proof that no action occurred. Photo tombstones and cleanup records
have their own lifecycle and are not affected by this setting.

## Offboard and end an event

Deactivate departing users in scanme as well as the IdP. Server requests are rejected and connected
apps remove their local team data. Offline devices cannot be remotely controlled by this app.

Archive an event to move it out of the active list. Archiving is not deletion and still permits
late offline captures to sync. Export to an approved destination, handle incomplete leads, and
apply your organization's retention/deletion policy to the database, exports, and backups.
