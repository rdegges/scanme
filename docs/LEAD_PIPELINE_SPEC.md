# Lead pipeline specification

> **Current state.** This is a design record. Parts of the text below still say "planned". The
> code now includes attendee consent (migration `0019`), the Marketo push (`0020` and later), and
> email lookup (`0021`). The event dashboard exists as the API endpoints
> `/v1/events/{id}/dashboard` and `/v1/events/{id}/dashboard/export`. The code has no company-wide
> questions (FORM-3). For shipped behavior, read [architecture](architecture.md), [API](api.md),
> and [operations](operations.md). `eval/marketo_smoke.py` does not exist yet.

Status: accepted implementation specification; PR 0 publishes the contracts and documentation
gate only. Consent, company questions, Marketo sync, and dashboard additions below are planned,
not shipped. Enrichment implementation is deferred until the first provider adapter.
Date: 2026-09-20. Baseline: `3893a4e`. Source: the reviewed lead pipeline plan v6 (not in this repository).

## 1. Outcome and scope

Widen scanme's documented boundary for exactly two integrations (Marketo push, provider-agnostic
enrichment) and give admins the controls that make them safe: (1) an EMEA/Brazil booth captures a
lead with an attendee-facing, versioned, region-specific consent record whose evidence (notice id +
version, device decision time, server recording time, deciding user, origin) is stored and exported,
and whose absence HOLDs downstream; (2) leads with a valid email, cleared review, and a valid basis
reach the event's Marketo program automatically with per-lead phase, outcome, hold reason, error
code, attempts, retry, dry run, and a live Check visible in the portal; (3) admins define questions
once company-wide and hide/relabel/re-require/reorder them per event, phones unchanged; (4) an admin
sees the whole event in the portal overview and the iOS stats screen, with a flat CSV export and a
print-styled PDF from the browser; (5) enrichment's typed contract is written now and its code lands
with the first provider adapter. Every gate states what green proves and what it does not.

Company questions and the event dashboard are specified in the
[management portal specification](MANAGEMENT_PORTAL_SPEC.md#form-3-company-questions-planned).
This document owns consent (CON), Marketo (MKT), enrichment (ENR), additive contracts, and
rollout. Mechanism references retained from the reviewed plan map as follows:

| Mechanism | Owning contract |
|---|---|
| M1 | Portal FORM-3, company questions |
| M2 | CON-1–CON-6 below |
| M3 | MKT-1–MKT-6 below |
| M4 | ENR-1–ENR-5 below |
| M5 | Portal DASH-1, event overview |
| M6 | Standalone native keyboard/dictation checks; outside this pipeline sequence |
| M7 | Documentation gate and staged documentation updates |

Out of scope: other CRMs, AI qualification, Slack reports, meeting booking, Android, custom
speech code, CRM normalization tables, a stored marketing-suppression list, deletion or
unsubscription in Marketo, server-side PDF generation, iOS PDFs, multilingual notices, and
an additional event-level statistics surface. Existing consent states retain their CSV bytes;
new consent states deliberately change opt-in output under CON-6.

## 2. Existing behavior and additions

| Area | Baseline behavior | Planned addition |
|---|---|---|
| Capture | Offline manual, QR, and photo capture; durable retry and shared edits | Attendee-facing consent and replay-safe offline decisions |
| Consent | Event default or rep opt-in toggle; no attendee notice evidence | Immutable regional notices, explicit decisions, group holds, evidence export |
| Questions | Event-owned definitions and offline-compatible answers | Company definitions with linked event copies and explicit overrides |
| Handoff | Fixed Marketo-shaped CSV and full JSON export | Off-by-default Marketo push with visible outcomes and recovery |
| Statistics | Event/team totals and the existing iOS stats screen | Admin sections in portal overview and iOS stats, summary CSV and browser print |
| Enrichment | No provider integration | Typed contract now; code and policy with the first adapter |

The existing [architecture](architecture.md), [API](api.md), [export contract](M4_EXPORT.md),
README, and CONTRIBUTING describe shipped behavior. Their integration boundaries change only
when the corresponding feature ships (Marketo in PR 10, enrichment in E3). The
[build plan](BUILD_PLAN.md) was later replaced by a short design overview.

Use the existing server-rendered portal, core domain functions, and native screens. Keep
marketer-facing language plain: what happened, what needs attention, and the available action.
Preserve drafts on conflicts, distinguish saved from processed, and retain capture during outages.

## 3. People and permissions

| Action | Owner/admin | Member |
|---|---|---|
| Capture, read, and edit shared company leads through iOS/API | Yes | Yes, existing permissions |
| Record attendee consent at capture or later | Yes | Yes |
| Submit a decline on a lead | Yes | Yes; decline precedence applies |
| Manage notices, consent event settings, company questions, and event overrides | Yes | No |
| Configure/check/preview/retry Marketo or resolve person collisions | Yes, portal | No |
| Read lead consent evidence and pipeline warnings in iOS/API | Yes | Yes |
| Read/export dashboard PII sections or export leads | Yes | No; direct endpoints return 403 |
| Enable/request/revert enrichment once implemented | Yes | No |

Portal writes use existing session, CSRF, conflict, and audit conventions. Secrets remain
operator configuration. The Company page reports connection configuration without exposing
client IDs, secrets, or tokens. No new tenant, event-membership, or authentication model is added.

## 4. Consent

### CON-1: immutable regional notices

- `consent_notice`: id, region_key (slug 1-24), title (<=120), body (<=4000 plain text), agree_label
  (<=200), privacy_url (NOT NULL, https; the portal pre-fills the company URL and stores the
  resolved value so a company-settings edit can never change what a version displayed), version
  (<=40, consent-language version, unique per region), privacy_notice_version (<=40), created_at,
  created_by, retired_at. Immutable after creation except retire; Edit = new version pre-filled +
  retire old; rows are never deleted (leads and exports resolve retired notices forever). Tests:
  editing the company privacy URL after a notice exists leaves the notice row byte-identical
  (server); a company URL edit and an event-cache refresh during an unfinished presentation leave
  the resumed screen showing the cached notice text and URL (iOS, PR 5).

### CON-2: event modes and assignments

- `event_consent_notice(event_id, notice_id, sort_order)`; `event.consent_mode VARCHAR(20) CHECK IN
  ('event_default','attendee_opt_in') DEFAULT 'event_default'`; `event.consent_basis` is ignored in
  attendee mode. Changing mode/notices never rewrites leads. Recorded as a deliberate reversal of
  the portal spec's "editable consent defaults" cut.

- The original build plan's rep attestation: superseded, never built.

### CON-3: stored evidence, migration, and ingest

- Lead evidence columns (migration 0019, raw SQL; precedent for constraint replacement is
  `0009_event_calendar_dates.py`'s `DROP CONSTRAINT event_date_order`): `consent_method` widened to
  VARCHAR(32) with `lead_consent_method_check` dropped and re-added for {`event_default`,
  `legacy_toggle`, `attendee_screen`, `attendee_screen_later`, `duplicate_capture_declined`,
  `admin_declined`}; `consent_decision VARCHAR(12) CHECK IN
  ('not_asked','pending','granted','declined') DEFAULT 'not_asked'`; `consent_notice_id` FK null;
  `consent_decided_by` FK app_user null; `consent_recorded_at TIMESTAMPTZ` (server);
  `consent_timestamp` = device decision time. Backfill in the same migration without inventing
  evidence: rows with `consent_method='explicit_toggle'` -> decision `granted`, method
  `legacy_toggle`; all other rows -> `not_asked`. Indexes: `lead(event_id, lower(email))`; partial
  `lead(lower(email)) WHERE consent_decision='declined'`. Tests upgrade a populated 0018 fixture (a
  test that stamps the schema at 0018, inserts leads in every legacy state, upgrades, asserts the
  mapping and that a `attendee_screen_later` write succeeds).

- Evidence invariants (fail closed, never reject a capture): a screen grant requires an existing
  `notice_id` and a `decided_at`; a grant missing either (or naming a nonexistent notice) is
  recorded as `pending` with `warnings[] += consent_evidence_incomplete` and hold `consent_pending`.
  A decline is always honored: a screen decline with missing or unknown evidence is stored as
  terminal `declined` (method as given) with the same warning, so decline precedence holds even when
  the phone lost the notice reference. Legacy `opted_in=true` on an `event_default` event ->
  `granted`/`legacy_toggle` (no notice; its green claim is only "the rep attested at capture"); on
  an `attendee_opt_in` event -> `pending`/`legacy_toggle`/basis none (held). Ingest accepts any
  existing notice id even if unassigned (offline phones).

- Origin is data, not transport: `LeadCreate.consent` and `LeadPatch.consent` carry `{decision,
  notice_id, decided_at, origin}` with `origin` in {`capture_screen`, `later_screen`}; the server
  maps origin -> `attendee_screen` / `attendee_screen_later`, stamps `consent_decided_by` = the
  authenticated user and `consent_recorded_at` = now. A later decision recorded offline before first
  ingest and sent in the POST is therefore still labeled `_later`; a decision recorded by another
  teammate carries that teammate's id.

- Basis derivation: granted -> `consent`; declined/pending -> `none`; not_asked on attendee_opt_in
  -> `none`; not_asked on event_default -> today's rule.

### CON-4: decisions, replay, and decline precedence

- Transition table (server, `core.consent.record_decision`, under `lock_lead`; the only writer of
  these columns besides ingest): not_asked -> pending | granted | declined; pending -> granted |
  declined | pending (no-op); granted -> granted (no-op when the same notice+decided_at, otherwise
  keep the first evidence and return current state; 200 either way so a lost-response replay
  succeeds) | declined; declined -> declined (no-op, 200) ; declined -> granted | pending refused
  `409 consent_declined` (terminal for the client: it adopts server state and clears its dirty
  consent). Decline precedence: a decline is accepted from any authenticated user at any time (an
  attendee's "no" is always honored); concurrent grant/decline ends `declined` in both orderings,
  including a decline with incomplete evidence racing a valid grant (tested as real two-transaction
  races in both orders). `admin_declined` is the method when the actor is an admin acting from the
  portal; a member's later-screen decline is `attendee_screen_later`.

- Duplicates: both business-dedup return paths in `api/leads.py` (the pre-check that returns the
  primary and the concurrent-insert winner path) call `consent.apply_duplicate_submission(db,
  primary, submission, actor)` under a refreshed `lock_lead(primary)`: a `declined` submission
  records `declined` on the primary with method `duplicate_capture_declined` and the submitter as
  `consent_decided_by`; a grant on a duplicate never upgrades the primary. Photo duplicates keep
  their own row and decision.

### CON-5: attendee screen, durable gate, and frozen ingest

- iOS gate and evidence (attendee_opt_in events): `LeadRecord` gains `consentGate` (`none` |
  `presenting` | `resolved`), `consentDecision`, `consentNoticeID`, `consentNoticeVersion`,
  `consentDecidedAt`, `consentOrigin`, plus `ingestEnvelopeJSON` and `ingestDispatched` (bool).
  Consent dirtiness has one source of truth: `LeadField.consent` in `dirtyFields`; the consent
  setters call `markDirty(.consent)`, which already sets `pendingEditSync`, so the existing edit
  drain (`syncPending` -> `syncEdit`) carries the decision with no second flag. Relaunch tests cover
  every combination of gate x dirty consent x server id present. The capture flow persists the
  record with `consentGate = presenting` before showing the attendee-facing `ConsentScreen` (large
  type; title/body; region segmented picker when >1 notice, first default; "I agree"; "No thanks";
  small rep-only "Ask later" -> `pending`). `SyncService.send`, `syncPending`, `syncEdit`, and
  `retry` skip any record whose gate is `presenting` (the gate is enforced in the shared send path,
  not by moving a view's call); imported QR captures pass through the same gate. On relaunch or
  foreground with a `presenting` record, the event screen shows "Consent screen not finished" with
  Resume (reopens the screen from the per-notice cache) and Ask later; sync stays gated until
  resolved. Notices are cached per notice id (`ConsentNoticeCache`, immutable rows so entries never
  invalidate) in addition to the event cache, so an unfinished presentation resumes with the
  identical text after restart. `ExtractionState`-style pills: "Consent needed" filter covers
  `pending` and unfinished.

- Envelope freezing (idempotency-safe, rebuild-safe): `APIClient.ingestLead` gains a raw-body
  variant (`ingestLead(eventId:, body: Data)`; the typed variant encodes once with a deterministic
  encoder and delegates), so a retry can send identical bytes. At the moment the first ingest
  request is actually dispatched (after any image upload succeeded), `send` stores the encoded body
  in `ingestEnvelopeJSON` and sets `ingestDispatched`; every retry with an uncertain outcome
  (timeout, connection loss, 5xx, 409 in-flight) re-sends exactly those bytes under the same client
  UUID. The envelope is discarded and rebuilt from current state only when the server has
  definitively refused the transaction before committing, so no receipt can exist: `422` validation,
  `422 capture_image_expired` (the existing path that clears `imageObjectKey` and re-uploads keeps
  working), or a manual Retry after a non-retryable 4xx (the existing rep-fixes-then-retries path).
  The envelope is cleared when the record reaches `synced` (a frozen PII body never outlives the
  record's need for it). The manual-retry rebuild rule reads `nonRetryable` before `retry()` clears
  it (today `retry()` zeroes the flag before syncing), so a rep-fixed body is rebuilt while an
  uncertain-outcome retry is not. A consent decision never modifies the envelope; it travels as
  `PATCH /v1/leads/{id} {consent}` through the dirty-field drain once a server id exists. FakeAPI is
  changed to return 422 on a reused key with a different body, matching the server. Tests (PR 4):
  commit-then-disconnect replays identical bytes and the decision follows as a PATCH; expired upload
  rebuilds and succeeds; corrected manual retry after 422 rebuilds; a 5xx retry never rebuilds.

- Later decisions from lead detail ("Record consent") use `origin = later_screen`; the legacy toggle
  appears only on event_default events.

### CON-6: processing holds, warnings, and exports

- Group semantics and invalidation: `core.consent.processing_holds(db, leads) -> dict[lead_id, str |
  None]` is the batched, DB-backed evaluator (per-lead `processing_hold(db, lead)` wraps it); the
  same-event group is `lower(email)` equality across all dedup states; a `declined` anywhere in the
  group holds the primary (`consent_declined_group`). `core.consent.mark_group_reevaluate(db,
  event_id, email_lower)` sets `marketo_sync.reevaluate_at = now()` for every row in the group; it
  is called by `record_decision`, by `correct()` on an email change (old and new groups), by the
  worker's OCR writeback when email or dedup state changes, by enrichment writeback/revert, and by
  `remove()` on deletion.

- CSV and JSON exports change with the semantics (same PR): `List Upload Opt-In` is blank when the
  primary's effective consent is not processable (its own decision declined/pending, not_asked on an
  attendee event, or any declined lead in its email group), computed from one grouped query per
  export; bytes for leads in today's states are unchanged (the test pins the old fixture and a new
  declined-group fixture shared with Marketo eligibility). The JSON `consent` block gains
  `decision`, `method`, `notice_id`, `notice_region`, `notice_version`, `privacy_notice_version`,
  `privacy_url`, `decided_at`, `recorded_at`, `decided_by`, `effective_processable` (bool) and
  `hold_reason`; retired notices resolve.

- Warnings on `LeadOut.warnings[]`: `prior_decline` (retained declined leads with the same email,
  batched in `lead_views.lead_outs`), `consent_evidence_incomplete`, and `marketo_suppressed` (from
  the M3 hold) each with an `as_of` timestamp. Honesty: the prior-decline warning derives from
  retained declined leads (deleting one removes it); scanme keeps no suppression list; the Marketo
  suppression warning is a per-lead hold observed at the last attempt and appears only for
  Marketo-enabled events.

- Green means: `granted` with method `attendee_screen` = the capturing phone reported an attendee
  tapped agree on notice id/version X at device time T, recorded by user U at server time R;
  `attendee_screen_later` = the same evidence recorded after capture (possibly by another teammate,
  possibly on another phone); `legacy_toggle` = a rep flipped the opt-in toggle, no notice shown.
  None is identity verification.

## 5. Marketo

All Adobe behaviors marked (V) below are verification requirements for PR 1, not claims
already verified by this specification. That PR must cite the official page and check date,
then pin the observed/documented behavior in transport tests.

### MKT-1: client, boot guards, and outbound privacy

- Boot guards split: `guardrails.integration_violations(s)` covers `MARKETO_PROVIDER` in PR 1
  (production refuses `stub`; `live` requires base URL, client id, secret); the
  `ENRICHMENT_PROVIDER` and cap clauses join it in E1, when a consumer exists;
  `check_production_runtime` (API) appends it; new `check_worker_runtime(s)` (worker `on_startup`)
  runs only the integration checks plus the hosted-environment detection, never the JWT/auth checks,
  because `render.yaml` gives the worker no JWT secret. Tests: the worker starts under the exact
  Render worker env (no JWT, no auth) and refuses under stub/live-without-credentials.

- Client `core/marketo.py` (one httpx `AsyncClient` per worker via
  `WorkerSettings.on_startup/on_shutdown`; the API uses a short-lived client for Check/Preview).
  Every item marked (V) is verified against Adobe docs in PR 1 and pinned by the client tests:
  - Token: `POST {base}/identity/oauth/token` with credentials in the body if accepted, else the
    documented GET with query parameters (V); TTL ~3600 s; cache with 60 s skew; refetch on 601/602;
    Bearer header only.
  - Outbound redaction (both processes): an httpx event hook plus a logging filter on
    `httpx`/`httpcore` (set to WARNING) redact `client_secret`, `access_token`, `filterValues`, and
    any `@` token from URLs and messages; exceptions are wrapped so their chains carry class name +
    Marketo code only (`storage_usage.sanitize_error` pattern). Tests plant sentinel secrets/emails
    and grep captured logs and persisted `last_error` for dry run, preview, and worker paths.
  - Lookup: `POST /rest/v1/leads.json?_method=GET` with form-encoded body `filterType`,
    `filterValues` (<=300), `fields=id,email,unsubscribed,marketingSuspended`, `batchSize`,
    `nextPageToken`; paginate until no token (V). No email-in-URL fallback exists.
  - Upsert: `POST /rest/v1/leads.json` with `action` and `lookupField` per request; two partitions
    per event batch: unbound rows -> `createOrUpdate` + `lookupField=email` without `id`; bound rows
    -> `updateOnly` + `lookupField=id` with `id` (V). <=300 records and <=900 KB encoded per request
    (Adobe's limit is 1 MB) (V). Result parsing in three layers: HTTP status; envelope
    `success`/`errors[]` (600-series incl. 1002/1003; unknown codes non-retryable with the code
    recorded); per-record `status` created|updated|skipped with `reasons[]` (Adobe reports failed
    records as `skipped` with reasons; scanme normalizes skipped-with-reason to internal `failed`
    with the code) (V). 1004 on `updateOnly` clears the person's `marketo_lead_id` and requeues the
    row as unbound.
  - Membership: `POST /rest/v1/programs/{id}/members/status.json` `{statusName, input:[{leadId}]}`,
    <=300, results by `seq`; 1037 = already at or past the requested status (recorded
    `already_at_or_past`, not `applied`); other skipped = failure with code (V).
  - Check: `GET /rest/asset/v1/program/{id}.json` then `GET /rest/asset/v1/channel/byName.json`
    (Read-Only Asset role) (V); 15 s timeout; no DB writes while waiting.
  - Error classes: 601/602 token; 606 (100 calls/20 s), 615 (10 concurrent), 607 (daily quota) ->
    backoff via `next_attempt_at`; 5xx/connection retryable; 1001-1007 and unknown -> non-retryable
    per record (V). Jittered backoff; a per-process budget of MARKETO_CALLS_PER_20S calls in any
    20 s, an optional daily budget, and a 20-minute run deadline; each call bounded by a 30 s
    timeout.
    `last_error` = code + fixed message from a code table; Marketo free text never stored or logged.

- Config (both processes; render.yaml `fromService`, compose worker block; added in PR 9):
  `MARKETO_PROVIDER` disabled|stub|live, `MARKETO_BASE_URL`, `MARKETO_CLIENT_ID`,
  `MARKETO_CLIENT_SECRET`, `MARKETO_FIELD_CONFERENCE_NOTES`, `MARKETO_FIELD_LIST_UPLOAD_OPT_IN`
  (empty = not sent), `MARKETO_MAX_TRIES`, `MARKETO_LEASE_SECONDS` (default 120). Standard REST
  names: firstName, lastName, email, title, company, phone, mobilePhone, country, state.

- Live smoke `server/eval/marketo_smoke.py` (exits 1 without credentials): token -> check -> lookup
  -> upsert one clearly named synthetic lead -> membership -> lookup again, against a QA program on
  the same instance; leaves one synthetic lead (the Marketo admin removes it). `MARKETO_PROVIDER=live`
  in production is a checklist gate; the enforced gates are the per-event Check digest and the boot
  guards.

- Read-only check `server/eval/marketo_live_readonly.py` (`make marketo-live`) reads a token,
  Describe Lead, an empty lookup, and Check through a hook that refuses every other request, and
  `marketo_smoke.py` stays the only write check.

### MKT-2: eligibility and raw payload

- Eligibility (evaluated by the sweep and re-evaluated before every network call, membership
  included): primary; valid email; `processing_holds` is None; `needs_review=false`;
  `extraction_state IS NULL OR IN (done, needs_review)` and no non-terminal extraction job; event
  enabled and Check digest current; `connection_id` is the current connection (else
  `connection_changed`). Eligibility, payload version, target generation, mode, and phase are
  separate facts on the row.

- Payload: `core/export.py` gains `marketo_values(lead, custom, opt_in)`; `csv_row` = `_csv_safe`
  over it. Campaign Member Status is the membership call. Conference Notes is single-valued in
  Marketo: each event's upsert overwrites it with that event's notes (last write wins, matching
  today's list uploads); prefixing with the event name is open question Q10 (default: no prefix).

- Push raw, keep CSV: values as captured; no CRM dropdown tables; dedupe = `marketo_person` binding
  + Marketo upsert; the CSV and downstream CRM import tooling stay the path where Marketo is off,
  and the manual fallback.

### MKT-2 amendment (2026-10-27): List Upload Opt-In in the push

The Marketo admin accepted the plan's default for the push on 2026-10-27: only an explicit grant on a
consent basis sends List Upload Opt-In. Legal's Q7 stays open. Writing List Upload Opt-In runs
Marketo's opt-in logic, so the push no longer sends it for every eligible lead. Where MKT-2 above or the
PR 8 part a note ("It sends the opt-in as `Yes`") conflicts with this list, this list wins:

- `consent.marketing_opt_in(lead)` is the one rule: the effective decision
  (`consent.effective`) is `granted` and `lead.consent_basis` is `consent`. A grant from an
  attendee screen meets it. So does a rep's legacy toggle on an event-default event, because it
  is stored as `legacy_toggle`/`granted`/`consent`. Whether the toggle should count is still open
  for the Marketo admin (plan Q1(a)). If the answer is no, this rule and
  `test_the_legacy_toggle_is_a_grant_on_a_consent_basis_and_sends_yes` change.
- `marketo_payload` sends the configured opt-in field as `Yes` only when that rule is true.
  For every other eligible lead it omits the field. It never sends `No` and never sends a blank.
- Eligibility does not change. A lead on legitimate interest, or one that was never asked,
  still syncs, without the field.
- The lead preview renders from the same payload, so it shows the opt-in only when a push sends
  it.
- No migration. A row synced with the old `Yes` has a different payload digest now. The hourly
  backstop finds it, and the worker pushes it once without the field. That push does not
  remove the `Yes` that Marketo already holds.
- The CSV export does not change. `export._opt_in` still writes `Yes` for every processable
  lead, because a blank cell means HOLD downstream. That rule waits for the Marketo admin and legal (Q7).

### MKT-3: connections, identities, and leases

- Connection registry `marketo_connection`: id UUID PK, `connection_fp VARCHAR(64) UNIQUE` (=
  sha256(base_url, client_id) computed from settings), `first_seen_at`, `retired_at NULL`. On
  worker/API start or first use, the current fingerprint is upserted and any other row without
  `retired_at` gets `retired_at = now()` (the registry records when a connection stopped being
  current). Every remote fact carries `connection_id`.

- `marketo_person`: id UUID PK; `connection_id` FK marketo_connection; `email_lower` (UNIQUE with
  connection_id; the email as last sent for this person); `marketo_lead_id INTEGER NULL`;
  `lease_token UUID NULL`; `lease_expires_at`; `created_at`; `updated_at`. Binding plus lease only;
  no suppression flags anywhere (suppression is evaluated live before every push and recorded only
  as the per-lead hold `marketo_suppressed` with `last_attempt_at` as its as-of). Identity survives
  email corrections: `marketo_sync.person_id` FK marketo_person is the lead's binding; a corrected
  email keeps the same person, the next run sends `updateOnly` by id with the new email, and on
  success `email_lower` moves to the new value. Collisions: if another person under the same
  connection already owns the new email, the row holds `marketo_person_collision`; the two
  resolutions are "Use existing person" (rebinds `person_id` to the owner of that email) or
  correcting the lead's email; scanme never proceeds by id with an email another person owns (that
  would create the duplicate this table exists to prevent). If two leads bound to one person carry
  different emails, both rows hold `marketo_email_conflict` until an admin corrects one (the same
  human with two emails is the data problem, not a sync problem). Test: two events share the old
  email through one person; one lead is corrected; that row updates by id, the other holds
  `marketo_email_conflict`, no second Marketo person is created.

- Creation lease (first-time writes only): acquiring = `UPDATE marketo_person SET lease_token =
  gen_random_uuid(), lease_expires_at = now() + :lease WHERE id = :id AND (lease_token IS NULL OR
  lease_expires_at < now()) RETURNING lease_token` (or insert-then-acquire); `MARKETO_LEASE_SECONDS`
  (120) bounds three 30 s calls plus slack. Before each network call the worker renews with `...
  WHERE id AND lease_token = :token RETURNING`; zero rows means the lease was lost and the worker
  aborts before the call and requeues its row. Every person checkpoint (`marketo_lead_id`,
  `email_lower`) and every release is `WHERE lease_token = :token`; a release happens on every
  pre-upsert exit (failed revalidation, lookup error/ambiguity/suppression, request error) and
  immediately after the upsert checkpoint, and a deferred row is scheduled `next_attempt_at =
  least(lease_expires_at, now() + 15 s)` so a release is picked up promptly. Tests: lease expires
  during a slow call, the second worker acquires and binds, the first worker's late checkpoint is
  refused and its row requeues and re-resolves by lookup; failed revalidation after acquisition
  releases within the same run and a waiting row proceeds on the next run.

- Connection change adoption: the registry update that makes a new connection current disables every event (MKT-5 ruling, §13), so rows whose `connection_id` is not current hold `disabled`; `connection_changed` remains only as a defensive hold for a row still on an earlier connection while its event is enabled.
  After a successful Check for an event under the current connection, `adopt_connection(event)`
  atomically resets that event's rows: `person_id = NULL`, `phase = NULL`, sent facts and outcomes
  cleared, `target_generation = NULL`, `connection_id = current`, state per fresh eligibility
  (queued -> fresh lookup -> full run). Persons of retired connections are purged by the sweep once
  `marketo_connection.retired_at < now() - 30 days` (tests on both sides of the boundary); nothing
  is left in place. Scenario test: old instance synced -> fingerprint changes -> rows hold -> new
  Check -> adoption -> Enable -> fresh lookup -> synced under the new connection, with no reuse
  of old ids.

- Liability answers: `marketo_sync` mirrors per-lead outcomes, `marketo_person` holds id bindings,
  `marketo_connection` records when a connection was current; they exist because Marketo is
  rate-limited, duplicates on concurrent creation, and admins need offline transparency; the worker
  maintains all three; every fact carries `connection_id` and a timestamp; a retired connection's
  persons are purged 30 days after `retired_at`; deletion of the last lead deletes the binding. What
  `marketo_person` enumerates: every email pushed under the current connection until its last lead
  is deleted.

### MKT-4: sync rows, lock order, phases, and sweep

- `marketo_sync` (one row per primary lead of an enabled event; lead_id unique FK cascade):
  event_id, `person_id` FK marketo_person NULL, `connection_id` FK, state CHECK IN (held, queued,
  running, synced, failed, dry_run), hold_reason VARCHAR(32) (no_email, consent, consent_pending,
  consent_not_asked, consent_declined, consent_declined_group, review, extraction_pending,
  duplicate, marketo_suppressed, marketo_ambiguous, marketo_person_collision,
  marketo_email_conflict, connection_changed, marketo_config, disabled), attempts, claim_token
  UUID NULL, claim_at,
  started_at, next_attempt_at, reevaluate_at, phase VARCHAR(12) NULL (NULL | upserted | complete),
  snapshot_lead_updated_at, snapshot_payload_digest VARCHAR(64), sent_lead_updated_at,
  sent_payload_digest, upsert_outcome VARCHAR(16) (created|updated|failed), upsert_code INTEGER
  NULL, membership_outcome VARCHAR(20) (applied|already_at_or_past|failed), membership_code INTEGER
  NULL, target_generation INTEGER, sent_mode VARCHAR(8) (live|dry_run), last_error VARCHAR(200),
  last_attempt_at, synced_at, created_at, updated_at.

- Total lock order everywhere: lead row (`lock_lead`) -> `capture_image` row (`lock_image`) ->
  `marketo_sync` row -> `marketo_person` row. `core.leads.remove()` re-acquires the lead FOR UPDATE
  at its top (the API's `_load_lead_for_delete` keeps only the permission check), then `lock_image`
  as today, then the sync row, then the person row; it deletes the sync row with the lead and the
  person row when no other sync row references it. PR 8 audits every `lock_image` caller (ingest
  attachment, the OCR writeback in `_apply_result`, photo cleanup) and makes each take the lead lock
  first where it also touches the lead. Tests: delete racing lease acquisition, racing a worker
  checkpoint, and racing the OCR writeback, both orderings.

- Tick `marketo_tick` (the Marketo worker's cron: `cron(marketo_tick, second=set(range(0, 60,
  MARKETO_SYNC_INTERVAL_SECONDS)), timeout=25 min, max_tries=1)`; the interval is 5, 10, 15, 20,
  30 or 60 seconds, default 10): the sweep below (stopped after 120 s), then one sync run. A lead
  that becomes eligible is queued and sent by the next tick, so it reaches Marketo within one
  interval plus the run. No API write enqueues anything: Postgres is the queue, and there is no
  Redis kick. One tick at a time (BDFL M3): the tick takes a session-level
  `pg_try_advisory_lock` on one connection that it checks out for the whole tick, outside any
  transaction, and unlocks it in `finally`. If the unlock fails, the tick invalidates that
  connection, so the pool never gives a session that can still hold the lock to another user.
  arq starts a tick at each scheduled time even while the last one runs (each time is its own
  job id). That tick finds the lock held and returns 0, with no sweep and no claim. A sweep that
  fails or runs out of time is logged by class, and the sync run still sends the rows already
  queued. With `MARKETO_PROVIDER=disabled` the tick opens no session. An idle tick makes no
  Marketo call and logs no INFO line: the Marketo worker drops arq's start and finish lines for
  the tick, and keeps its failure lines.

- Sweep `sweep_marketo_eligibility` (run by the tick, no network) for enabled events: creates rows for new
  leads (queued or held with reason); re-evaluates rows with `reevaluate_at` set or `lead.updated_at
  > sent_lead_updated_at`; requeues when (a) never synced (`phase IS NULL`) and eligible; (b)
  current payload digest != `sent_payload_digest` (full run); (c) `event.marketo_config_generation
  != target_generation` (membership-only run when `person_id` is bound and phase is at least
  `upserted`; full run when mode changed dry_run -> live, treating `sent_mode='dry_run'` rows as
  never synced); (d) eligibility regained with digest and generation current: phase `complete` ->
  `synced` restored without a call, phase `upserted` -> queued for membership only. Live -> dry-run:
  rows already `synced` stay synced (the facts remain true); new or changed rows run dry and record
  `sent_mode='dry_run'`. Backstop: once an hour the sweep re-evaluates every `synced` and `held` row
  of every enabled event regardless of `reevaluate_at`, so a missed `mark_group_reevaluate` call
  site degrades to a delayed hold, never a permanent stale green. Disabled or unconfigured events ->
  `held/disabled`; rows exhausting `attempts >= MARKETO_MAX_TRIES` -> `failed` until an admin Retry
  resets attempts (activity `marketo.retry_requested`).

- Worker `sync_marketo_leads` (run by the tick, `max_tries=1`; the durable budget is the row's
  `attempts`, enforced in the claim SQL, never ARQ's): claim = `UPDATE marketo_sync SET state='running', claim_token=gen_random_uuid(),
  claim_at=now(), started_at=now(), attempts=attempts+1, snapshot_lead_updated_at=lead.updated_at,
  snapshot_payload_digest=... WHERE state='queued' AND next_attempt_at <= now() AND attempts < :max
  RETURNING ...` plus stale reclaim only where `state='running' AND started_at < now() - stale`.
  Every later write is `WHERE lead_id = :id AND claim_token = :token`; a reclaimed worker returning
  late writes nothing.
  Per event batch: (1) re-validate in a short read transaction: event enabled, mode,
  `marketo_config_generation` unchanged since claim, full eligibility incl. group holds; failing
  rows are released before any disclosure. (2) Resolve persons: rows with `person_id` bound ->
  lookup by `filterType=id`; unbound -> email lookup (paged); ambiguous -> `held/marketo_ambiguous`;
  suppressed -> `held/marketo_suppressed`; email collision/conflict holds as defined; acquire leases
  for unbound rows. (3) Re-validate full eligibility again and renew leases; upsert partitions
  (createOrUpdate/email for unbound, updateOnly/id for bound); checkpoint per record under lead ->
  sync -> person locks: `marketo_person.marketo_lead_id` (lease-conditioned), `email_lower`,
  `phase='upserted'`, `upsert_outcome`/`code`, `sent_lead_updated_at = snapshot_lead_updated_at`,
  `sent_payload_digest = snapshot_payload_digest`, `sent_mode`; release the lease. (4) Re-validate
  full eligibility incl. group holds and event/generation; a row that is no longer eligible stays at
  `phase='upserted'` and holds (membership is never applied for a lead that lost its basis); for
  eligible rows run the membership call; checkpoint `membership_outcome`/`code`; `phase='complete'`
  and `state='synced'` only when the outcome is `applied` or `already_at_or_past`; a membership
  failure keeps `phase='upserted'` with `state='failed'`, so Retry resumes membership only and never
  repeats the upsert; `target_generation` is written at `complete`; `reevaluate_at` cleared only
  where `reevaluate_at <= claim_at`. Tests: every eligibility change between the upsert checkpoint
  and membership (decline, reopened review, extraction hold, disable, dry-run switch); retry after a
  returned membership error resumes membership only; mixed 1037/error results in one batch.
  A hold that appears during an in-flight call is recorded truthfully
  (`last_error='changed_during_send'`) and the row holds on the next sweep; scanme cannot unsend,
  and says so. Dry run: step (1) and the payload build only; records `dry_run` with field names,
  sizes, and partition (no values), no network.

### MKT-4 amendment (2026-10-28): Marketo-side transient errors are retried forever

- Retried forever: `http_5xx`, `timeout`, `connection`, `601`, `602`. Any other status from the
  token endpoint that is not 2xx or 5xx stays `http_status`; the next amendment pauses the
  connection on it. After one of these, the worker writes `state='queued'` and
  `attempts = greatest(attempts - 1, 0)`, so the attempt is refunded and the row never reaches
  `failed` for this error. It also writes `retries = retries + 1`, `last_error`, and
  `last_attempt_at`, and keeps `claim_at`. This is not `release_claim`, because Marketo saw the
  request. A `failed` upsert or membership outcome of an earlier try goes back to NULL with its
  code, as at a finished dry run. Thus a hold that comes and goes cannot restore that failure.
- Backoff: `next_attempt_at = now() + uniform(0, min(MARKETO_MAX_BACKOFF_SECONDS, 30 * 2^r))`,
  where `r` is the number of these errors in a row before this one (full jitter).
  `MARKETO_MAX_BACKOFF_SECONDS` defaults to 3600 and must be 30 to 86400. The tick does not
  shorten the wait: the claim takes only rows with `next_attempt_at <= now()`.
- `retries` (new column, `marketo_sync.retries INTEGER NOT NULL DEFAULT 0`) goes back to 0 at
  the upsert checkpoint and at the membership checkpoint. It also goes back to 0 at every other
  end of a claim except a give-back (`release_claim`), for example a non-retryable failure or
  `unexpected_error`. The same occurs at a stale claim that fails, on admin Retry (one event or
  every event), at a finished dry run, and at adoption. A membership error
  after this run's upsert checkpoint therefore waits the first wait, and the next run resumes at
  membership only.
- Not changed: the throttles (606, 607, 615, the call budgets) stay refunded and leave `retries`
  as it is. Per-record errors (1001-1007 and unknown codes), a REST call's `http_status`, and
  `malformed` still fail the row. `603`, the token endpoint's `http_status`, and the config codes
  pause instead (next amendment). `unexpected_error` and a stale claim still spend an attempt, so a fault of scanme
  itself ends in `failed` after `MARKETO_MAX_TRIES`.
- Migration 0025 adds `retries` and `queued_at` and queues again, once, every `failed` row whose
  `last_error` is exactly `str(MarketoError(c))` for `c` in `http_5xx`, `connection`,
  `timeout`, `601`, `602`: `attempts=0`, `retries=0`, `next_attempt_at=now()`,
  `queued_at=now()`, `state='queued'`, and a `failed` upsert or membership outcome goes back to
  NULL with its code. The next tick claims these rows.
- `queued_at` (new column, NULL until set) is the time when the sweep, adoption, Retry,
  "Use existing person", or the migration queued a row again from another state. A transient retry does not move it. The
  health check (MKT-5 amendment) ages from it.
- Green means: a Marketo outage does not strand rows in `failed`. It does not mean that the rows
  drain. A long outage shows through the health check's age rule (BDFL M5).

### MKT-4 amendment (2026-10-28): connection and event config errors pause, not fail

BDFL M6: one bad credential or one wrong status must not fail every lead. Two states:

- Connection-wide: `603`, and `http_status` from the token endpoint (`MarketoError.operation ==
  "token"`; a REST call's `http_status` still fails its rows). The run stops. Every row it holds,
  the rows of the call and of the events not reached, goes back through `release_claim`: the
  attempt refunded, `retries = retries + 1`, and one wait for all of them,
  `next_attempt_at = now() + uniform(0, min(MARKETO_MAX_BACKOFF_SECONDS, 30 * 2^r))`, where `r`
  is the most errors in a row of a row the run claimed. `last_error` is the 603 message or
  `token_refused: ...` (`CONNECTION_ERRORS`). While a queued row of the current connection
  carries one of these and is not due, a run claims nothing and makes no call, so a stopped
  connection costs one request per wait, not one per tick or per lead. Retried forever; the
  health check's age rule shows it.
- Event-level config: `program_not_found`, `status_not_found`, `channel_not_found`,
  `unsupported_channel_name`, and `1025` (program status not found, new in `_CODES` as config,
  not retryable), for the whole call or for one membership record. The worker sets
  `event.marketo_config_failed_at` (new column) when the event's `marketo_config_generation` is
  still the claimed one and no Check passed after the claim, and the call's rows hold `marketo_config` (new hold reason): attempt
  refunded, a failed outcome of an earlier try retired. That is not `failed`. `marketo_config`
  is a gate hold: `_gate` gives it to every row of the event after `disabled` and
  `connection_changed`, so the re-validation before each later call holds the event's other rows
  with no call, the sweep holds the rest and every new row, and other events go on. A passing
  Check clears the column, and the sweep queues the rows again (`queued_at` set). The same Check
  queues again the event's rows that a config error failed before this amendment (`last_error`
  is a config code's message, or `membership_code = 1025`): `attempts = 0`, `retries = 0`,
  `claim_at` cleared, a failed outcome retired, `queued_at = now()`. Such a row that a hold took
  meanwhile keeps its hold, loses the failed outcome, and is marked for the sweep.
- Per-record errors (1001-1007 and unknown codes) still fail only their row, and a lead edit
  queues it again.
- A Marketo-side transient error (previous amendment) also ends the run now: the call's rows are
  queued again as before, and the rows not sent go back with `release_claim` as they were (no
  error, the same due time), so the next tick resumes them. An outage costs about one failing
  request per tick, not one per event.
- `PAUSED_HOLDS = (connection_changed, marketo_config)`: the health check counts these rows as
  paused and unsynced, so they go late after `MARKETO_HEALTH_MAX_AGE_MINUTES`.
- Migration 0026 adds `marketo_config` to the hold reason CHECK and adds
  `event.marketo_config_failed_at`. It changes no row; its downgrade fails the held rows.
- Green means: a refused credential or a wrong program or status fails no lead and does not spend
  a call per lead. It does not mean that Marketo will take the rows when they go again.

### MKT-4 amendment (2026-10-28): each lead at its own member status

BDFL M11 and the Marketo admin's rule: a hot lead gets the hot status, and scanme never lowers a status.

- `event.marketo_hot_member_status` (new column, NULL by default). A lead's target status is the
  hot status when `lead.hot_flag` is true and the event has one. Otherwise it is
  `marketo_member_status`. With NULL, every lead gets `marketo_member_status`, as before.
- `marketo_sync.sent_program_id` and `sent_member_status` (new columns) record the program and
  the status of the row's last membership call. Only a live membership checkpoint writes them,
  for `applied` and for `already_at_or_past`. NULL means only that no call is on record.
- `marketo_sync.kept_member_status` (new column) is the status that the row never goes below.
  Only a live membership checkpoint writes it, and only when Marketo answers `applied` to a call
  that carried the claim's hot status. A 1037 answer never sets it. A call to another program
  sets it again (an applied hot status) or clears it. Adoption and "Use existing person" clear
  it with the two `sent_*` columns. A hot status equal to the event's member status never sets
  it.
- Kept: the target is not the event's current hot status, `kept_member_status` is set, and
  `sent_program_id` is the event's program. A kept row's membership call carries
  `kept_member_status`, never the default status. Thus a renamed or cleared hot status lowers no
  lead, and a new default status moves only the leads with no status kept.
- A membership-only run of a completed live row compares the target with the status sent, in
  the event's program. A different target needs a membership call. The same target, or a kept
  row, needs none: the worker writes `synced` and the event's generation with no Marketo call,
  and the outcome `kept` for a kept row. The portal shows "Kept at <kept status> in Marketo".
- A config-generation change alone, for example the push turned off and on again, no longer
  sends membership again. An edit to the lead does, and so does every full run.
- Every run that upserts (`full`), or that resumes after an upsert (`phase` is not
  `complete`), sends a membership call. For a kept row, Marketo answers 1037 and the outcome is
  `kept`. If Marketo applies it (for example, a new Marketo person), the outcome is `applied`.
- Statuses are compared by name, never by step. Two statuses can share a step, as "Visited
  Booth" and "Visited Booth - Hot Lead" do on a real instance. scanme sends a move between them
  once. If Marketo answers 1037, the row records that answer and the status it sent, and scanme
  does not send that status again. The row keeps no status from that answer.
- Membership calls are grouped by status, at most 300 rows each, the default status first.
  Before each call, the re-validation also makes sure that the lead's status is the one that
  the call carries. A hot flag that changes after the claim gives the row back, and the next
  run claims it again.
- Decision (1025): a 1025 for some records of a call holds only those records
  `marketo_config` and pauses the event, as in the previous amendment. The records that Marketo
  applied in the same answer are `synced`. The pause covers the whole event, also for a refused
  hot status: the Check proved that the default status, the hot status, and every status kept
  in the event's program were in the channel, so a later 1025 means
  that the channel changed, and that is an event-level config error (BDFL M6). There is no hold
  for one status only.
- `check_digest` adds the hot status only when it is set, so a Check stored before this
  amendment stays valid while the hot status is NULL. A Check binds the hot status that it read.
  The Check fails with `status_not_found` when the hot status is not a status of the channel
  that the client read. This needs no other call. The Check also fails with
  `status_not_found` when a status kept by a row in the event's program is not in the channel.
  Rows of an earlier connection do not count: the Check adopts them, and they forget the status
  they kept.
- In the portal, when a kept row's later update failed, the failure sentence comes first, then
  ", kept at <kept status> in Marketo".
- Migration 0027 adds the columns and `kept`. It sets `sent_program_id` and
  `sent_member_status` from the event only where `phase='complete'`, `sent_mode='live'`, and
  `target_generation = marketo_config_generation`. Other rows stay NULL, and their next run
  makes the membership call. `kept_member_status` stays NULL. The downgrade turns `kept` into
  `applied`.
- Green means: a membership-only run calls Marketo only when the lead's status differs from the
  one sent, and, while the event stays on one program and one Marketo connection, no call
  lowers a status that Marketo applied. Moving the event to another program (and back),
  adopting a new connection, and "Use existing person" forget the kept status, and the next
  call sends the lead's target. It does not mean that Marketo accepts a move between two
  statuses at one step.

### MKT-5: admin controls and truthful status

- Per-event controls: `marketo_enabled` (settable true only when `marketo_checked_at` is set and
  `marketo_check_digest = sha256(connection_fp, program_id, member_status, hot_member_status if set, the two custom field names)`
  matches; any change to connection, program, or status clears both and disables), `marketo_program_id INTEGER`,
  `marketo_member_status VARCHAR(80)`, `marketo_dry_run`, `marketo_config_generation INTEGER`
  (bumped on every Marketo setting change). Activity `event.marketo_settings_changed`,
  `event.marketo_checked` (counts only).

- Surfaces: portal `/admin/events/{id}/marketo` (settings, Check with adoption, counts by state/hold
  reason, per-lead table with phase, outcomes, codes, attempts, Retry, Retry all failed, collision
  resolution ("Use existing person") and conflict display, Preview payload rendered live and never
  stored); Company page connection section shows configured yes/no, the two field API names, and the
  current connection's `first_seen_at` (never client id/secret/token). `/v1`: additive
  `LeadOut.marketo_state`, `marketo_hold_reason`, `marketo_last_attempt_at`, `pipeline_updated_at`
  (= `marketo_sync.updated_at`), and `warnings[]` entries with `as_of`. Admin operations portal-only
  via `core/marketo_sync.py`.

- Green means: `synced` = for this lead, Marketo accepted the upsert (`upsert_outcome`
  created/updated at `sent_*`) and reports the person at or past the requested program status
  (`membership_outcome` applied or already_at_or_past) under the current connection and
  configuration generation; it does not mean a smart list picked it up, that the person is mailable
  (suppression was true only as of `last_attempt_at`), or that anything was sent after
  `sent_lead_updated_at`. `failed` at phase `upserted` = the person exists in Marketo but the
  program status was not applied; Retry resumes there. Check green = at `marketo_checked_at` these
  credentials worked against this base URL and the program/status existed, and each lead field
  scanme writes was in Marketo, updateable, and of a text type (Describe; BDFL M15). It does not
  prove that the API user's role may write them.

### MKT-5 amendment (2026-10-27): Marketo health

- `marketo_sync.health(db)` reads Postgres only. Unhealthy when (1) a row is `failed`; (2) an
  unsynced row (`queued`, `running`, `failed`, or `held` for a reason in `PAUSED_HOLDS`:
  `connection_changed` and `marketo_config`) waited longer than `MARKETO_HEALTH_MAX_AGE_MINUTES` (default 15), aged from
  `greatest(lead.updated_at, marketo_sync.created_at, marketo_sync.queued_at)`, never from
  `next_attempt_at` or `updated_at`, which every retry moves; (3) a lead of a `marketo_enabled` event waited that long
  for the sweep: a primary with no row, or a row whose `snapshot_lead_updated_at` predates
  `lead.updated_at`, aged from `lead.updated_at` (BDFL M7).
- Surfaces: a banner on every portal page for owners and admins; `/admin/marketo` with each
  event's failed, retrying, paused, held-by-reason counts and oldest unsynced age, and a
  cross-event Retry all failed (one `marketo.retry_requested` activity row per event). No
  `/health/marketo` endpoint.
- Alert: `scanme-worker`, not the Marketo worker, checks every 5 minutes and posts a counts-only
  `{"text": ...}` to `ALERT_WEBHOOK_URL`. A Redis key with a 6-hour TTL dedupes it, an error of
  that check sends anyway, and a healthy run after an alert posts one resolved message. With
  `MARKETO_PROVIDER=live` and no URL, the API logs a startup warning and the banner says "No alert
  target is configured".
- Green means: no failed row, and no lead waited longer than the max age, as of the read. It does
  not mean that Marketo has the leads' latest values, and no alert means nothing while
  `scanme-worker` or Redis is down.

### MKT-5 amendment (2026-10-28): statuses from the program's channel

BDFL M12, ruled again on 2026-10-28 with the live channel: two statuses can share a step.

- The event Marketo page has two fields, "Member status" and "Hot-lead status". When the
  program cache has the channel of the program in the form, both fields are lists of the
  channel's statuses in Marketo's order, for example `Visited Booth - Hot Lead (step 30,
  success)`. A status is left out only when Marketo marks it `hidden: true`. When `hidden` is
  false or absent, the status is listed. The hot-lead list starts with "No hot-lead status",
  which stores NULL. A saved status that the list does not have stays in the list as the
  chosen value, so a save of another field does not change it. When the cache has no channel
  for the program (for example, a typed program id), both fields are text, and Check decides.
- The save refuses a hot status that is equal to the member status, after either field
  changes. Check does not repeat this rule.
- A new hot status, a changed one, or a cleared one is a retarget, as a new program or member
  status is. The save clears the stored Check, disables the event, bumps
  `marketo_config_generation`, and marks every sync row of the event, in one transaction. A row
  with no status on record (`sent_member_status` NULL) gets its target on the next run.
- Check reads the program and its channel as before. Then `_check_statuses` applies one rule
  to the member status and the hot status. Each must be in the channel, must not be marked
  hidden, and must have an integer step. The hot status's step must be equal to or later than
  the member status's step. The rule applies when the hot status is NULL too. Steps are
  compared only in Check. The worker and the kept rule compare names (MKT-4 amendment). A
  status that a row keeps needs only its name in the channel.
- Check codes, all config and not retryable. The Check stores nothing when it fails:
  - `channel_not_found`: the channel answer is empty. The live client sent
    `status_not_found` for this before.
  - `channel_unreadable` (new): the channel answer does not parse in full, or a picked status
    has no integer step.
  - `status_not_found`: a picked status, or a status that a row keeps, is not in the channel.
  - `status_hidden` (new): a picked status is marked hidden.
  - `status_order` (new): the hot status's step is lower than the member status's step.
- A Check can now fail where it passed before, for example for a hidden member status. A
  stored Check stays valid, because `check_digest` did not change.
- The page and the Check sentence show the hot status when it is set. A lead row names the
  status of its last membership call: "added to the program as <status>" and "Marketo skipped
  <status>: it says this person is already at that step or later". A kept row still shows
  "Kept at <kept status> in Marketo".
- Green means: at Check time, with a fresh channel read, the member status and the hot status
  are in the program's channel, neither is marked hidden, both have a step, and the hot
  status's step is the same as or later than the member status's step. It does not mean that
  Marketo moves a person between two statuses at one step. A lead synced at "Visited Booth"
  and marked hot later can get a 1037 and stay at "Visited Booth", and its row says so. It does
  not mean that the channel stays this way after the Check, or that Marketo accepts every
  change.

### MKT-6: actions scanme never takes

- Never: delete or unsubscribe in Marketo; flip `unsubscribed`; resend after a late decline (held;
  legal Q2).

## 6. Enrichment (planned; code with the first adapter)

The user accepted U1 on 2026-09-20: specify the contract now; do not add a seam, stub,
migration, guard, or worker until Milestone E has a chosen provider.

### U4 amendment (2026-10-18)

Randall Degges decided U4 on 2026-10-18. It supersedes U1: enrichment is implemented now with
Sumble people search and Claude web research, for local, non-production deployments only (a
process with ENVIRONMENT=production or staging, or RENDER set, refuses it). Every hosted process refuses an `ENRICHMENT_PROVIDER` other than `disabled` at boot until Q4 (provider
terms) and Q8 (EMEA lawful basis) close; both stay open. Enrichment runs only on the server. The
iOS app receives results through the existing lead sync. Where ENR-1 to ENR-5 below conflict with
this list, this list wins:

- ENR-1 query: `EnrichmentQuery(first_name, last_name, company)`, all three required; otherwise
  the job is `skipped` with reason `insufficient_input` and no provider call. U4a below adds
  optional badge details. `full_name_raw` is not sent.
- ENR-1 result: `EnrichmentResult(decision, email, confidence, candidates, reason,
  provider_version, not_found, error, retryable)`. `decision` is `agreed`, `single`,
  `conflict`, or `none` (`none` = no candidate). `candidates` holds at most 3 ranked
  `Candidate(email, confidence, providers, method, gate)`, where `method` is
  `vendor|found|inferred` and `gate` is `known_domain|consumer_mail|unconfirmed`. Invalid
  addresses are never stored. Source URLs are used in memory for the decision and never stored.
  `per_field_confidence`, `provider_ref`, and the phone, LinkedIn, and location fields are
  removed.
- ENR-1 provider selection: `ENRICHMENT_PROVIDER` = `disabled` (default), `stub`, `waterfall`
  (Sumble and Claude), or `sumble` (Sumble alone). The stub is scripted by a word in the company
  name, not by `full_name_raw`.
- ENR-1 boot rule for keys: in every environment, the API and the worker refuse to start with
  `ENRICHMENT_PROVIDER=waterfall` when `SUMBLE_API_KEY` or `ANTHROPIC_API_KEY` is blank, and with
  `ENRICHMENT_PROVIDER=sumble` when `SUMBLE_API_KEY` is blank. The message is
  `ENRICHMENT_PROVIDER=<value> needs <MISSING_KEYS>`. A pass proves only that the keys are set.
- ENR-1 gate: code only. An invalid or IP-literal domain is dropped, consumer mail is labeled
  `consumer_mail`, and a domain passes as `known_domain` only when the other provider tied it to
  the company. The domain of Sumble's reveal (a person matched at the badge employer) vouches for
  Claude's address; Claude's company research vouches for Sumble's. A provider never vouches for
  itself, so Claude alone is `unconfirmed`.
- ENR-1 writes: agreed-only. An email is written only when `decision == agreed`, the confidence
  is at least `ENRICHMENT_CONFIDENCE_THRESHOLD`, and the gate is not `consumer_mail`. Agreed
  confidence is the higher member confidence, raised to 0.90 when the two answers cite at least
  two independent sites. `single` and `conflict` results become review candidates and are never
  written. In `sumble` mode a lone reveal is a review candidate at 0.80.
- ENR-1 threshold: `ENRICHMENT_CONFIDENCE_THRESHOLD` defaults to 0.90, not 0.8.
- ENR-1 writeback: email only. The six-field mapping, `rejected`, and the per-field fixtures are
  removed. The email is written only when the lead has none and `email` is not in
  `edited_fields`.
- ENR-1 collision: an email that another same-event primary already holds is not written. The job
  ends `no_change` with reason `email_in_use`; the lead is not marked duplicate.
- ENR-2 lead columns: none. `lead.enrichment_state` and `lead.enriched_fields` are not added; the
  job row holds the state, the decision, and the candidates.
- ENR-2 and ENR-4 revert: removed. There is no revert, no `reverted_at`, no `reverted` state, no
  `enrichment.reverted` activity, and no ownership tracking in `correct()`.
- ENR-3 manual and bulk enrichment: removed. Only `event.auto_enrich` queues a job.
- §7 lead output: `LeadOut.enrichment` (nullable) carries the latest job's state, decision, best
  candidate, confidence, providers, reason, and whether it wrote. It hides the address of a
  `consumer_mail` candidate. Enrichment data stays out of the CSV and JSON exports and the
  Marketo payload.
- Step 0(c), the zero-call replay of the benchmark checkpoint under this gate, moves to the
  hosted-enablement checklist. Until it runs, no accuracy figure is claimed for this gate.

Owner ruling U4a (Randall Degges, 2026-10-18) adds optional badge details to the query to help
pick the right person. `EnrichmentQuery` gains `job_title`, `city`, `state`, `country`, and
`linkedin_url`, each `None` when the lead has no value. They are hints only: the gate and
decision code never read them; they only shape Claude's research prompt, so they can change
Claude's answer and its confidence. These fields
leave the deployment, and only to these providers:

| Field | Sumble | Anthropic (Claude) |
|---|---|---|
| `first_name`, `last_name`, `company` | Yes (people search) | Yes (company and person research) |
| `job_title`, `city`, `state`, `country`, `linkedin_url` | No | Yes, when present (person research only) |

Sumble gets no hints: the benchmark dropped job-title searches because they added cost and found
nobody new, and its search returns no title or location to break a tie on. Phone, email, notes,
custom-field answers, and other rep-entered context never leave the deployment.

### ENR-1: typed provider contract and writeback

- Typed contract in the spec now: `EnrichmentQuery(first_name, last_name, full_name_raw, company,
  job_title, country, linkedin_url)` requires company and (first+last or full_name_raw); otherwise
  the job is `skipped` (`skip_reason=insufficient_input`) without a provider call.
  `EnrichmentResult(email, phone, linkedin_url, country, state, city, per_field_confidence:
  dict[str, float in [0,1]] (absent = 0.0), provider_ref, provider_version, not_found: bool, error:
  str | None, retryable: bool)`. Adapters: `EnrichmentProvider` Protocol (`name`, blocking
  `enrich(query)`), `StubEnrichmentProvider` scripted through `full_name_raw`,
  `get_enrichment_provider()` from `ENRICHMENT_PROVIDER` = disabled|stub|<adapter>. The spec names
  provider shapes that would change the contract (ranked candidates; org-centric providers).

- Normative writeback mapping (provider field -> lead column; validation; never any other column):
  `email` -> `email` (lowercased; `valid_email`; <=320; same-event primary collision marks the lead
  duplicate); `phone` -> `phone_raw` (<=64; `phone_e164` is never written); `linkedin_url` ->
  `linkedin_url` (https URL, <=300); `country` -> `country` (<=80); `state` -> `state` (<=80);
  `city` -> `city` (<=120). Any other provider field is ignored and recorded in `rejected` as
  `unmapped`. A field is written iff it maps, passes its validation, the lead's column is empty, the
  column is not in `edited_fields`, and confidence >= `ENRICHMENT_CONFIDENCE_THRESHOLD` (default
  0.8); otherwise `rejected[field] = invalid | occupied | rep_edited | low_confidence | unmapped`.
  Precedence: `error` first, then `not_found`, then fields. Fixtures: field-by-field writeback and
  revert for all six mappings, plus all-invalid, all-occupied, all-edited, low-confidence, timeout,
  error-with-fields, not_found-with-fields.

### ENR-2: jobs, ownership, and derived state

- Job states (`enrichment_job.state` CHECK): `queued` (initial, and every retry wait: a retryable
  error records `error`, sets `next_attempt_at`, and returns the job to `queued`), `running`, and
  terminal `done` (`written_count >= 1`), `no_change` (provider answered, nothing written;
  `rejected` explains), `not_found`, `failed` (only after `attempts >= ENRICHMENT_MAX_TRIES` or a
  non-retryable error), `skipped` (insufficient input or hold at claim). Columns: attempts, error,
  `skip_reason`, `written JSONB`, `written_count INTEGER`, `rejected JSONB`, `confidence JSONB`,
  `provider`, `provider_ref`, `provider_version`, `requested_by`, `claim_token`, `claim_at`,
  `started_at`, `next_attempt_at`, `finished_at`, `reverted_at`, `created_at`.
  `lead.enrichment_state VARCHAR(16)` CHECK IN (pending, done, no_change, not_found, failed,
  skipped, reverted), NULL when never enriched; `lead.enriched_fields JSONB NOT NULL DEFAULT '[]'`.
  Both CHECKs ship in E1's migration with a fresh-DB test. Transition tests: timeout -> queued with
  next_attempt_at -> exhaustion -> failed; restart mid-run reclaim; re-enrichment after revert
  creates a new job and the old job keeps `reverted_at`.

- Ownership: `correct()` removes a field from `enriched_fields` when the rep changes it (it already
  adds it to `edited_fields`); revert clears only fields still in `enriched_fields`, stamps
  `reverted_at` on the owning job (the latest `done` job), sets lead state `reverted`, activity
  `enrichment.reverted`. Tests: edit-away-and-back; concurrent correction/revert.

- Derived-state repair on writeback and revert, in the same transaction under the lead lock:
  recompute `scorable`; re-derive review reasons for missing fields without reopening a
  human-cleared lead; dedup: a written email colliding with a same-event primary marks the lead
  duplicate, and reverting that email restores `primary` when no other primary holds it;
  `mark_group_reevaluate`; `touch`. Test matrix: collision -> duplicate; revert -> primary restored
  / not restored when another primary exists; scorable flips both ways; review re-derived with and
  without a prior human clear; group reevaluate observed on the Marketo row.

- Worker `enrich_lead` uses the same claim-token pattern as M3 (every write conditional on
  `claim_token`); `arq.worker.func`-registered with its own timeout; `sweep_enrichment_jobs` for
  stale/queued rows. Boot guard refuses `stub` in production in both processes.

### ENR-3: policy and durable quota accounting

- Policy: `event.auto_enrich BOOLEAN NOT NULL DEFAULT false` enqueues after ingest (manual/QR
  without email) and after extraction reaches done/needs_review (photo without email) when the query
  is complete and `processing_hold` is None. Manual "Enrich now" and bulk "Enrich eligible leads"
  (confirm POST with counts) are admin actions whenever a provider is configured; both pass
  `processing_hold`.

- Daily cap as durable accounting: `enrichment_quota(day DATE PK, used INTEGER NOT NULL)`; before
  every provider call the worker reserves atomically (`INSERT ... ON CONFLICT (day) DO UPDATE SET
  used = used + 1 WHERE used < :cap RETURNING used`); no row returned -> the job stays `queued` with
  `error=daily_cap_reached` and `next_attempt_at` = next UTC midnight. A reservation is consumed
  whether the call succeeds, fails, or times out. `ENRICHMENT_DAILY_CAP` is a required non-negative
  integer whenever `ENRICHMENT_PROVIDER` is not `disabled`: missing or negative refuses boot in both
  processes (`integration_violations`, clauses added in E1); `0` means the worker makes no calls
  (jobs wait with `daily_cap_reached`); there is no unlimited setting. Tests (E1): overlapping
  workers, retry exhaustion, restart mid-call, UTC rollover, and boot with missing/negative/zero
  values in both guards.

### ENR-4: transparency and revert

- Green means: `done` = at least one mapped field passed validation and was written (`written_count
  >= 1`); `no_change` = the provider answered and nothing qualified; `email_written` = a valid email
  was written; none proves deliverability. The cap's green = no provider call was made after the
  day's `used` reached the cap; a cap of 0 means no calls at all.

### ENR-5: privacy and delivery

- Privacy: docs state what leaves the deployment (name, company, title, country, LinkedIn URL); job
  rows cascade with the lead; provider-side deletion is filed by the operator through the provider's
  DSAR process; no retention artifact.

- Milestone E after the provider decision: E0 adapter spike (client + recorded fixtures, no DB; validates
  the contract); E1 seam + migration (`enrichment_job`, `enrichment_quota`, lead columns with
  CHECKs, `event.auto_enrich`) + worker + gate + cap + boot guard; E2 revert + derived-state repair
  + JSON export `enrichment {state, provider, enriched_fields, written_count, enriched_at}` +
  `LeadOut.enrichment_state`/`enriched_fields` + the dashboard enrichment section with
  `email_written` as its own bucket; E3 portal + README/architecture/CONTRIBUTING enrichment flip +
  SECURITY.md data flow + iOS provenance badge.

## 7. Contracts and migrations

### Additive API and export contracts

| Surface | Addition and compatibility |
|---|---|
| Event detail | Consent mode and assigned notice definitions; old clients continue using existing fields and caches |
| Lead create/PATCH | Optional `consent {decision, notice_id, decided_at, origin}`; legacy `opted_in` retained under CON-3 |
| Lead output | Consent evidence, timestamped warnings, `marketo_state`, `marketo_hold_reason`, `marketo_last_attempt_at`, `pipeline_updated_at`; nullable `enrichment` (U4) |
| Custom field output | Nullable `company_question_id` and `pinned`; active-field visibility and existing answer encoding remain compatible |
| Event PATCH | Admin-only consent mode/notice settings; changing configuration never rewrites lead evidence |
| Dashboard | Admin-only `GET /v1/events/{id}/dashboard` and `/dashboard/export?format=csv`; portal DASH-1 defines populations |
| Lead CSV | Existing fixture bytes retained; consent-held primaries have blank `List Upload Opt-In` beginning in PR 2 |
| Lead JSON | Expanded consent object in PR 2; no enrichment data (U4) |

Company-question management and Marketo admin operations stay portal-only. The native dashboard
CSV uses `exportDashboardCSV(eventId:)` and a separate ExportSheet row; `ExportFormat` is unchanged.
See [DASH-1](MANAGEMENT_PORTAL_SPEC.md#dash-1-event-overview-dashboard-planned) for query limits,
answer distributions, CSV safety, and print acceptance.

Consent and pipeline fields in SwiftData are optional or defaulted for existing stores. Native
decoders accept absent new server fields. Pipeline updates are merged by `pipeline_updated_at`,
independently of lead `updated_at`. A previous-release on-disk store fixture must open and sync.

### Migration sequence

| Planned revision | Contents | Required evidence |
|---|---|---|
| 0019 (PR 2) | Consent notices/assignments, event mode, lead evidence, replacement CHECK, backfill, indexes | Fresh database and populated-0018 upgrade; no invented consent evidence |
| Assigned at PR 6 merge | Company questions/state singleton and linked event-field columns | Singleton seeded, concurrency/cap/restore/duplicate scenarios |
| 0020 (PR 8) | Marketo connections, persons, sync rows, event controls | Fenced ownership, phase recovery, adoption, binding retention and deletion races |
| Assigned at E1 merge | Enrichment jobs/quota, lead provenance, event policy, both state CHECKs | Fresh schema, retry transitions, quota and boot guards |

Revision numbers are assigned at merge. Never rewrite an applied migration. CON-6's consent
evaluation and group invalidation call sites land before Marketo; actual sync-row invalidation
becomes active with the table in PR 8. PR 2 must remain usable without a future table.

### Activity

Retain the existing payload-free activity contract: action, actor, target identifiers, changed
field names, and counts only. Never record attendee values, consent text, credentials, provider
free text, or preview payloads.

| Actions/targets | Delivery |
|---|---|
| `consent_notice.created`, `consent_notice.retired`; target `consent_notice` | PR 2 |
| `event.consent_changed`, `lead.consent_declined` | PR 2 |
| Company-question create/update/retire/restore/reorder and linked event changes | PR 6; exact action names registered with the core functions |
| `event.marketo_settings_changed`, `event.marketo_checked`, `marketo.retry_requested` | PRs 8–10 |
| `export.dashboard_csv_generated` | PR 12 |
| `enrichment.reverted` and enrichment administration | Milestone E |

## 8. What green means

| Signal | Proves | Does not prove |
|---|---|---|
| Attendee grant | The phone reported agreement to the stored notice, with device/user/server evidence | Identity verification or legal approval of the notice |
| Legacy grant | The rep attested using the toggle | An attendee saw a specific notice |
| Company-question save | Material changes reached active event copies except pinned attributes | Archived events or disconnected phones updated |
| Marketo Check | Credentials/program/status worked at the recorded time for the bound connection | Every field mapping works or a future push will succeed |
| Marketo synced | Upsert accepted; person at or past target status under the recorded connection/generation | Mailability now, smart-list inclusion, or later edits sent |
| Marketo dry run | Local eligibility and payload construction succeeded | Any remote lookup or write occurred |
| Enrichment done | At least one valid, eligible field was written | Deliverability; `no_change` means nothing was written |
| Enrichment quota | No provider call started after the day's reservation count reached the cap | Only successful calls consumed quota |
| Dashboard generated | Server counts as of `computed_at`; bucket populations reconcile | Unsynced phone captures are included |
| Print browser gate | Chromium applied print rules; a PDF artifact exists | Pagination fidelity without human inspection |
| Documentation gate | Local link/image paths and Markdown heading fragments resolve | External URLs work or product behavior is implemented |

## 9. Implementation sequence and checks

Implement one focused part at a time with failing behavioral tests, the smallest passing
implementation, then refactoring and the relevant regression suite. Each part appends evidence
and decisions to its owning specification. Required adversarial, tester, and BDFL reviews must
be recorded truthfully; previous plan reviews do not count as reviews of new implementation.

Sequence: PR 0, PR 1, PRs 2–5, PRs 6–7, PRs 8–11, PRs 12–14, PR 15. Enrichment
E0–E3 waits for the provider decision. Dictation/keyboard visibility is a separate native PR.


PR 0 -- Specs and docs runner (S). Files: docs/LEAD_PIPELINE_SPEC.md (new),
docs/MANAGEMENT_PORTAL_SPEC.md (header, FORM-3 + EVT-2 exception, overview section, §14 reversal),
docs/BUILD_PLAN.md callouts, docs/testing.md command matrix, server/Makefile `docs-check`
(`$(CURDIR)/..`), server/tools/docs_links.py, tests/test_docs_links.py, the development parser
dependency and lock, .github/workflows/backend.yml (step +
`README.md`/`docs/**` path filters). Verification: `make test` green; `make docs-check` green and
exits 1 when run without the mount (shell case in CI); a docs-only commit on the PR branch triggers
the workflow and runs the step (cited in the decision record).

PR 1 -- Marketo client, guard split, live smoke (M). Files: server/app/core/marketo.py,
app/config.py MARKETO_*, app/core/guardrails.py (`integration_violations`, `check_worker_runtime`),
app/worker.py `on_startup` guard, app/main.py + worker logging redaction filter,
tests/test_marketo_client.py (httpx MockTransport: token transport and 601/602 refresh; lookup
`_method=GET` body encoding and pagination and ambiguity; partitions createOrUpdate/email vs
updateOnly/id; size split at 900 KB; envelope and record parsing incl. skipped-with-reasons ->
failed, absent ids, malformed envelopes, unknown codes; 1004 rebinds; 1037 vs other membership
skips; 606/615/607 classes; Check flow; redaction of sentinel secret/emails in logs and error
chains), tests/test_guardrails_worker.py (Render worker env starts; Marketo stub/live-without-creds
refuse), eval/marketo_smoke.py, docs/testing.md. Every (V) item cites the Adobe page checked and its
date in the PR's decision record. Verification: `make test`.

PR 2 -- Consent model, transitions, exports (M). Adds the incomplete-decline rule and
notice-immutability-after-company-edit test. Migration 0019 (consent_notice with NOT NULL
privacy_url, event_consent_notice, event.consent_mode + CHECK, lead columns + widened consent_method +
replaced CHECK, backfill, indexes). Files: core/consent.py (notices, assignment, `record_decision`
transition table, `apply_duplicate_submission`, `processing_holds`, `mark_group_reevaluate`),
models.py, schemas.py (consent objects with origin; LeadOut evidence fields + warnings with as_of),
api/events.py (PATCH consent settings), api/leads.py (ingest evidence invariants; both dedup paths
call `apply_duplicate_submission`; PATCH consent -> record_decision; 409 consent_declined),
core/leads.py (`correct` email change -> group reevaluate), core/lead_views.py (batched warnings),
core/export.py (group-aware `List Upload Opt-In`; JSON consent block), docs/M4_EXPORT.md (the new
consent-driven opt-in cases and JSON consent fields, in this PR because the contract changes here),
core/activity.py (actions `lead.consent_declined`, `consent_notice.created|retired`,
`event.consent_changed`; target `consent_notice`), tests/test_consent*.py, tests/test_export.py
additions, tests/test_migration_0019_populated.py. Tests: full transition matrix incl. both
concurrent orderings and lost-response replays; incomplete-evidence decline racing a valid grant in
both orders ends declined; evidence invariants (missing/nonexistent notice, missing timestamp,
conflicting legacy/new inputs; company URL edit leaves notice rows byte-identical); origin labeling
independent of transport and actor stamping; duplicate decline under a real two-transaction race on
a granted primary in both dedup paths; group holds and every invalidation path; CSV old fixture
unchanged + declined-group fixture blanked; JSON block for pending/declined/legacy/later; populated
0018 upgrade and a `attendee_screen_later` write. Verification: `make test`.

PR 3 -- Consent portal (M). Files: web/app.py routes /admin/company/consent (list, new version with
pre-filled privacy URL, retire, attendee preview), event settings consent section, leads filter
`consent` (incl. unfinished/pending), lead detail consent evidence section + Decline confirm POST;
templates; portal.css; Activity labels. Tests: tests/test_web_consent*.py,
tests/browser/test_consent_pages.py (desktop/375, keyboard, dark). Verification: `make test`, `make
test-web`.

PR 4 -- iOS consent data layer (M). Files: ScanmeKit Models.swift
(EventDetail.consentMode/consentNotices; LeadCreate/LeadPatch consent with origin; LeadOut evidence,
warnings with asOf, marketo fields, pipelineUpdatedAt), ScanmeAPI (`ingestLead(eventId:, body:
Data)` raw-body variant; deterministic encoder), FakeAPI (422 on reused key with different body),
LeadRecord.swift (consentGate, decision, noticeID, noticeVersion, decidedAt, origin,
ingestEnvelopeJSON, ingestDispatched, pipeline fields; all optional/defaulted), LeadField `.consent`
(the only dirty marker; setters call `markDirty(.consent)`), `apply()` and SyncService refresh/merge
paths extended (pipeline fields applied by `pipelineUpdatedAt`, independent of `updatedAt`
ordering), SyncService gate in `send`/`syncPending`/`syncEdit`/`retry`, envelope freeze/rebuild
rules, consent PATCH via the dirty drain, ConsentNoticeCache, EventDetailCache. Tests:
ScanmeKitChecks decode with/without; SyncRecoveryTests: gate blocks drain; envelope identical across
uncertain-outcome retries; commit-then-disconnect replay + PATCH follows; expired-upload rebuild
succeeds; corrected manual retry after 422 rebuilds (flag read before reset); 5xx never rebuilds;
envelope cleared on synced; relaunch matrix of gate x dirty consent x server id; a previous-release
on-disk SwiftData store fixture (Tests/Fixtures/) with pending captures and dirty edits opens and
syncs. Verification: `swift run ScanmeKitChecks`; simulator command.

PR 5 -- iOS consent screen (M). Files: Features/ConsentScreen.swift, BadgeCaptureView.swift and
CaptureView.swift (persist with gate `presenting` -> screen -> resolve), imported-QR path,
EventDetailView "Consent screen not finished" Resume/Ask later, LeadDetailView "Record consent"
(origin later_screen) + evidence pill, LeadListView filter, legacy toggle only for event_default.
UITests: agree/decline/ask-later; region picker; offline cached notices survive restart
mid-presentation; a company privacy-URL edit and an event-cache refresh during an unfinished
presentation leave the resumed screen unchanged; foreground/reconnect/restart while the screen is
open never syncs; later consent recorded before first ingest is labeled later; 409 consent_declined
adopts server state; VoiceOver; large text. Verification: simulator command; screenshot attachments.

PR 6 -- Company questions core (M). A migration (company_question, company_questions_state seeded
row, event_custom_field columns). Files: core/company_questions.py (`expected_revision` on every
write, 409 `company_questions_changed`, material-change bump), core/events.py (`lock` first in every
field function; `reactivate_field`; create/duplicate destination-set validation; `add_field` linked
invariants), web/app.py Questions POST pre-lock order, schemas CustomFieldOut additive, activity
actions/target, ScanmeKitChecks. Tests: stale edit/reorder refused with draft preserved and no-op
leaves the revision alone; environment fallback still followed after event/question creation; lock
protocol both orderings (no deadlock); every restoration path incl. legacy add-by-key and queued
FORM-2 answers on hidden copies; cap on create/restore/unhide/duplicate; company create refusals;
duplicate destination validation (archived-source key collision, 40+catch-up, company-retired copy
not revived); material-change-only revision bumps with 409 draft preservation;
export/leaderboard/FORM-2 suites unchanged. Verification: `make test`, `swift run ScanmeKitChecks`.

PR 7 -- Questions portal (M). Files: web/app.py /admin/company/questions (+ Company page link),
event Questions page grouped (Company questions: Hide/Show, wording/required override + "Use company
setting", Move; Event questions as today), preview marks company questions; templates. Tests:
tests/test_web_company_questions*.py, browser/test_company_questions_pages.py. Verification: `make
test`, `make test-web`.

PR 8 -- Marketo sync rows, connection registry, person bindings, dry run (M, no network). Migration
0020 (marketo_connection, marketo_person with surrogate id, marketo_sync with
person_id/connection_id, event marketo columns + config generation + check digest). Files:
core/export.py (`marketo_values`), core/marketo_sync.py (eligibility facts, hold reasons incl.
collision/conflict, payload snapshot + digest, `sweep_marketo_eligibility` transitions incl.
live<->dry-run rules and the hourly backstop, `adopt_connection`, retired-connection purge, dry
run), core/leads.py (`remove` re-locks the lead, then sync, then person; `correct` email change
keeps `person_id` and marks reevaluate), worker.py cron, models, schemas (LeadOut marketo fields).
Tests: every hold reason; CSV bytes unchanged while payload raw; each requeue rule (never synced,
digest, generation membership-only vs full, regained eligibility for phase complete vs upserted,
dry_run rows treated as never synced on dry->live, live->dry leaves synced rows); attempts
exhaustion and Retry reset; dry run stores no values; connection change -> event disabled, rows
hold `disabled` -> Check -> adoption resets rows unbound, still held `disabled` -> Enable -> queued
unbound; purge on both sides of the 30-day boundary;
`marketo_enabled` refused without matching digest; delete racing lease and checkpoint in both
orders. Verification: `make test`.

PR 9 -- Marketo sync worker (M). Files: worker.py (`cron(... timeout, max_tries=1)`, on_startup
client + `check_worker_runtime` + connection registry upsert), core/marketo_sync.py (claim SQL with
token and attempts bound; phases with lease-conditioned checkpoints; full re-validation before
lookup, upsert, and membership; lease acquire/renew/release; partition dispatch; total lock order),
render.yaml + docker-compose.yml env for api and worker, docs/self-hosting.md env table. Tests with
StubMarketoClient: reclaimed worker returning late writes nothing; crash between upsert and
membership resumes membership only; returned membership error keeps phase upserted and Retry resumes
membership only; mixed 1037/error results; each eligibility change between upsert checkpoint and
membership holds without a membership call; partial batch failures per record; 606 sets
next_attempt_at without sleeping; lease defers a second event's first-time write and both events end
bound to one person; lease expiry during a slow call with the first worker late; failed revalidation
releases the lease within the run; two events share the old email, one lead corrected -> update by
id and `marketo_email_conflict` on the other, no second person; person collision hold, "Use existing
person" resolution, and refusal to proceed by id; ambiguous lookup holds; config change during each
await releases the row before the call; a rep edit during transmission leaves `sent_lead_updated_at`
at the snapshot and the sweep requeues; decline during send recorded truthfully; two stub instances
with different people under the same id never cross; a row synced MARKETO_MAX_TRIES times and then
edited is queued, not failed. Constraints: (a) a checkpoint transaction locks one lead and its own
sync row and person, never several leads, so it cannot deadlock with `mark_group_reevaluate`, which
goes from lead A to the sync rows of lead A's group; (b) the checkpoint takes the person lock in the
total order, and the MKT-4 test 'delete racing a worker checkpoint' covers `forget_lead` deleting
the person while a worker binds a row to it; (c) the pre-disclosure re-validation covers a sync
row created at the same time as a group mark on another lead of the same group (the mark cannot
see the uncommitted row). Verification: `make test`.

PR 10 -- Marketo portal + boundary docs (M). Files: web/app.py /admin/events/{id}/marketo (incl.
adoption on Check, the "Use existing person" collision resolution, and conflict display), Company
page connection section, lead detail Marketo pill/warnings with as-of, activity labels; templates;
README.md, docs/architecture.md, CONTRIBUTING.md, docs/M4_EXPORT.md (fallback paragraph),
SECURITY.md (data flow + binding deletion), docs/api.md additive fields. Tests:
tests/test_web_marketo*.py, browser/test_marketo_pages.py (Check success/failure,
disabled-until-checked, retry resets attempts, 375 px). Verification: `make test`, `make test-web`.

PR 11 -- iOS pipeline status (S). Files: LeadDetailView.swift (Marketo state pill; suppression and
prior-decline warnings rendered from the persisted LeadRecord with their as-of), LeadListView
badges. UITests: pills/warnings from FakeAPI; warnings clear when the event is disabled;
out-of-order responses where only pipeline state changed apply. Verification: `swift run
ScanmeKitChecks`, simulator command.

PR 12 -- Dashboard read model, API, CSV (M). Files: core/stats.py (`event_dashboard`), schemas
(EventDashboard), api (dashboard + csv export), core/activity.py. Tests: hand-computed fixture per
section; bucket sums equal totals incl. before/after buckets; DST and device-zone cases;
distribution normalization for both wire representations, false/zero, other/unanswered; hostile CSV
cells neutralized; member 403 on both endpoints; statement count <= 11 inside `event_dashboard()`.
Verification: `make test`.

PR 13 -- Dashboard in the portal overview (M). Files: templates/admin/event_overview.html,
portal.css (`@media print`), export page button, web/app.py. Tests: sections at desktop/375;
print-media DOM gate; screenshot + `page.pdf()` artifacts incl. long-table fixture. Verification:
`make test-web`.

PR 14 -- Dashboard in iOS stats (M). Files: ScanmeKit (EventDashboardOut, `eventDashboard`,
`exportDashboardCSV(eventId:)`), EventStatsView.swift admin/owner sections, ExportSheet "Event
summary (CSV)" row. UITests: member unchanged; admin sections; summary CSV share. Verification:
`swift run ScanmeKitChecks`, simulator command.

PR 15 -- Rollout docs and gates (S). Files: docs/operations.md checklist (consent notices loaded and
legally approved; Marketo smoke green on a QA program with the synthetic lead noted; per-event Check
before enabling; worker and api boot guards verified in the deployed environment;
reference-environment measurements recorded: `event_dashboard()` p50/p95 over 20 runs at 10k leads
with the p95 > 2 s soft flag, and `EXPLAIN (ANALYZE)` for the day-bucket and per-rep queries),
docs/api.md final table, docs/self-hosting.md, docs/field-guide.md, this spec's §13 review record,
`make validate`. Verification: `make test`, `make docs-check`, `make validate` (host, signed-in
Render CLI).

Milestone E (deferred; after the provider decision): E0 adapter spike; E1 seam + migration
(enrichment_job with state CHECK incl. no_change, enrichment_quota, lead columns with CHECK,
event.auto_enrich) + mapping table + worker with claim token + retry-as-queued + gate + cap + boot
guard; E2 revert + derived-state repair + JSON export block + LeadOut fields + activity + dashboard
enrichment section (`email_written`); E3 portal + README/architecture/CONTRIBUTING enrichment flip +
SECURITY.md + iOS provenance badge.

Standalone now: Dictation PR (S): CaptureView.swift (`capture.saveBar` identifier, lineLimit),
LeadDetailView.swift, CustomFieldInput.swift, UITests (three cases x two sizes, screenshots),
docs/field-guide.md one sentence.

### Command matrix

The [testing guide](testing.md#all-test-commands) is the executable command reference.
Backend/browser/docs commands run in Docker. Swift/Xcode run on macOS, as accepted in U3.
Render validation also runs on its signed-in host CLI, as the plan's command matrix specifies.
Marketo smoke creates a synthetic lead only after the operator provides the required inputs;
missing credentials are a failure, never a passing or skipped live check.

## 10. Acceptance scenarios

These are required future gates; PR 0 does not report them as executed.

1. A legacy build captures on an attendee-opt-in event; capture succeeds and processing holds.
2. The attendee screen survives foreground/restart with identical notice text and URL. Every
   sync entry point remains gated until Agree, No thanks, or Ask later resolves the presentation.
3. A commit-then-disconnect replays the exact frozen ingest body and sends later consent as PATCH.
   Expired uploads and definitive validation refusals rebuild; uncertain-outcome retries do not.
4. Concurrent grant/decline in either order ends declined, including incomplete decline evidence.
   Duplicate capture declines update the primary through both business-dedup paths.
5. A declined email-group member blanks the primary's CSV opt-in and holds Marketo; retired
   notice evidence remains exportable. Existing consent-state fixtures retain their CSV bytes.
6. An edit during transmission leaves the sent snapshot unchanged and triggers one subsequent
   payload update. Consent or configuration changes are revalidated before each remote call.
7. An email correction updates the bound Marketo person by ID. Conflicting emails and collisions
   hold for an admin; two events creating the same person end with one Marketo binding.
8. A connection change prevents reuse of old IDs. Re-Check adopts the new connection; retired
   persons purge only after the 30-day boundary, and last-lead deletion removes its binding.
9. A reclaimed worker cannot checkpoint. A crash or failure after upsert resumes membership only.
   Decline/review/extraction/configuration changes before membership prevent the call.
10. Dry run stores field names, sizes, and partition only and makes no network call. Logs and
    persisted errors contain no sentinel secret, attendee email, or Marketo free-text response.
11. Company edits propagate around pins with only material revision bumps. Stale edits/reorders
    return 409 with drafts preserved. Every restore path enforces retirement and capacity.
12. Duplicate events reconcile current company state, preserve hidden linked rows, and refuse
    collisions/cap excess atomically. Queued answers for hidden definitions still save.
13. Dashboard day buckets sum to primary totals across DST and out-of-range captures. Boolean
    false/number zero remain answers; distributions support both native wire representations.
14. Admin CSV exports neutralize every textual cell; both dashboard endpoints reject members.
    The read model uses at most 11 statements; print review includes long tables and dark origin.
15. Enrichment later tests all six mappings, result precedence, ownership-safe revert, derived-state
    repair, bounded retries/leases, and durable quota accounting including zero calls at cap zero.

## 11. Rollout and provisioning

Ship backend migrations/additive contracts before the native consent UI. Configure regional
notices only with approved text. Validate consent and group holds before enabling an event's
Marketo push. Run the synthetic smoke in a QA program, then Check each program/status against
the current connection. Keep integrations disabled until operator configuration and stakeholder
decisions are ready. Preserve CSV as a manual fallback.

Disabling an event stops future sends; it cannot retract an in-flight disclosure. After a late
decline scanme holds and never writes to Marketo to delete or unsubscribe. Enrichment is not
enabled by this sequence. Rollback withdraws feature use while retaining additive schemas and
stored evidence; a schema downgrade is not the routine rollback path.

PR 15 records actual deployed boot checks, authenticated Render validation, and 20 dashboard
runs on the 10,000-lead reference fixture: p50/p95 wall time and EXPLAIN ANALYZE for day buckets
and per-rep queries. A p95 over two seconds opens an issue before the dashboard is called done.

### Provisioning requests (not sent by this change)

- To the privacy owner: "Please provide, per region you need (EU, UK, Brazil, US, and a default), the exact
  attendee-facing consent title, body text, agree-button label, privacy notice URL, a
  consent-language version label, and the privacy-notice version in force; these are pasted into the
  portal as configuration, never into code, and each lead records the notice version it saw."
- To the Marketo admin: "Please create a Marketo REST API custom service (client id/secret) with a role
  granting Read-Write Lead and Read-Only Assets (some role screens name the lead permissions
  'Person', for example Read-Write Person); send the instance base URL, the API names of the 'Conference Notes' and 'List Upload Opt-In' fields, the program IDs and
  exact member status names for the first event, whether a QA program exists on the same
  instance for a one-lead smoke test (scanme never deletes, so that lead stays for you to remove),
  whether Country/State/Phone reject free-text values through REST, whether people flagged
  unsubscribed or marketing-suspended should still be added to the event program, and whether
  Conference Notes should be prefixed with the event name when the same person is captured at two
  events (Marketo keeps one value). Footprint: up to 40 REST calls per minute-run, about 4 per event
  per run, against your shared daily quota."
- To the enrichment decision owner: "Please confirm the enrichment provider, the fields it returns for a name +
  company + title query with per-field confidence, and whether its terms permit lookups on EMEA
  attendees under legitimate interest or only after explicit consent; the adapter is written against
  scanme's typed provider contract once you decide, and enrichment stays disabled until then."

Received values from the first Marketo instance (2026-10-15): the API name of Conference Notes is `Conference_Notes__c`, and
the API name of List Upload Opt-In is `listUploadOptIn`.

## 12. Decisions and unresolved stakeholder questions

| User decision | Accepted on 2026-09-20 |
|---|---|
| U1 | Specify enrichment now; implement with the first provider adapter (superseded by U4) |
| U2 | Print-styled browser PDF; no server PDF stack or iOS PDF |
| U3 | Swift/Xcode gates on the macOS host; backend/browser gates in Docker |
| U4 | 2026-10-18, Randall Degges: implement enrichment now with Sumble and Claude, local, non-production deployments only (a process with ENVIRONMENT=production or staging, or RENDER set, refuses it); see the [U4 amendment](#u4-amendment-2026-10-18) |
| U4a | 2026-10-18, Randall Degges: send optional badge details (title, city, state, country, LinkedIn URL) to Claude as hints; see the [U4 amendment](#u4-amendment-2026-10-18) |

The following decisions remain with the named stakeholders. User acceptance of U1–U3 does
not settle legal approval, Marketo provisioning, or provider terms.

- Q1 Legal: event offers N regional notices, attendee picks region (default first). Acceptable,
  given the home-region rule? `event_default` mode is retained for events legal clears without a
  screen.
- Q2 Legal: consent declined after a lead was synced -> scanme holds and never resends, writes
  nothing to Marketo. Acceptable?
- Q3 Marketo admin: items in the provisioning ask above.
- Q4 Enrichment decision owner: provider decision and terms (Milestone E). Open; U4 runs Sumble and Claude in
  local, non-production deployments only (a process with ENVIRONMENT=production or staging, or
  RENDER set, refuses it) until it closes.
- Q5 closed (admin-only sections in the existing stats view). Q6 default approved (hold
  review-flagged leads).
- Q7 Legal: may LI leads on event_default events be pushed automatically with List Upload Opt-In =
  Yes, as the CSV does today?
- Q8 Legal: may name/company/title of an EMEA attendee go to an enrichment provider under LI, or
  only after explicit consent? Open; under U4 and U4a the query is the name, company, and
  optional badge details, and hosted processes refuse enrichment until it closes.
- Q9 Marketo admin: suppressed or ambiguous people: hold (default) or still add to the program?
- Q10 Marketo admin: Conference Notes across events: overwrite (default) or prefix with event name?

### Operational defaults pending those decisions

Review-flagged leads hold until reviewed; LI parity with today's CSV on event_default events pending
legal; suppressed or ambiguous people hold and warn; Conference Notes last-write-wins across events
with no prefix (Q10); dashboard admin/owner only; first assigned notice is the default region;
company-question order is per event; Preview payload never stored; call budget 40/run with 30 s per
call; lease 120 s; enrichment confidence threshold 0.90 (U4; was 0.8); cap reservations consumed on every call; person
collision and email conflict hold for an admin decision.

## 13. Review and implementation record

### PR 0: specification and documentation gate (2026-09-20)

- U1–U3 were explicitly accepted by the user. The normative v6 mechanisms are preserved here
  and in portal FORM-3/DASH-1, including the four final conditions: clear frozen envelopes on
  sync; inspect non-retryable status before clearing it; include capture images in lock order;
  defer enrichment boot guards until E1.
- The historical rep-attestation gate is superseded. The editable-consent-defaults cut is
  deliberately reversed by immutable attendee evidence, not by rewriting old leads.
- No product behavior or public integration claims ship in PR 0. README/architecture/CONTRIBUTING
  boundary changes remain scheduled for PR 10/E3. PR 2 owns the consent-driven export change.
- The docs checker uses the development-only `markdown-it-py` parser and the standard-library
  HTML parser. This avoids maintaining a second Markdown grammar. Its behavior follows the
  [parser's token API](https://markdown-it-py.readthedocs.io/en/latest/using.html) and
  [GitHub section-link
  rules](https://docs.github.com/en/get-started/writing-on-github/getting-started-with-writing-and-formatting-on-github/basic-writing-and-formatting-syntax),
  checked on 2026-09-20. It does not fetch external URLs.
- Validation results and the docs-only hosted CI run are recorded below when executed. Missing
  hosted evidence must remain visible; inspecting workflow paths is not proof of a CI run.

Implementation validation (local Docker, 2026-09-20):

- Test-first: the 32 behavioral checker cases failed while the checker was absent, then passed.
- `make test`: lint passed; **1,171 tests passed**, including all 32 checker cases.
- `make docs-check`: passed against the complete repository with a read-only mount.
- The same container command without `/repo` exited **1** and named both missing required files.
- Whitespace-normalized comparison confirmed every normative M1–M5 paragraph from the approved
  plan appears in its owning tracked specification. `git diff --check` passed.
- Local tests used a separate Docker Compose project with unexposed database/Redis ports because
  the host's PostgreSQL port was occupied. The existing unrelated database was not used.

Hosted CI evidence: [draft PR #78](https://github.com/rdegges/scanme/pull/78), documentation-only
commit `52b0757` (only `docs/testing.md` changed), triggered
[Backend CI run 35526016587](https://github.com/rdegges/scanme/actions/runs/35526016587).
GitHub refused to start its job because of an account-level Actions limit. The runner name is
empty and the step list is empty; the other job reports the same account blocker. This proves the workflow was triggered by the
update, **not** that the documentation step or any hosted check executed. PR filtering uses the
cumulative PR diff, so this run alone is not an isolated test of the added docs-only path filter.

Remaining PR 0 gate: after the account-level Actions limit is resolved, rerun
Backend CI and record a successful documentation step and missing-mount step. Keep the PR in
draft until the outstanding hosted and review gates are satisfied. Local passing results above
do not substitute for that hosted evidence.

Independent implementation reviews: pending; the inherited v6 review history evaluates the plan.

### PR 2 part a: consent model, transitions, and exports (2026-10-14)

Scope: migration 0019, `core/consent.py`, the legacy `opted_in` mapping at ingest, the group
re-check call in `correct()`, and the consent-aware CSV and JSON exports. The consent API
fields, the PATCH route, the dedup wiring, and the warnings on `LeadOut` are PR 2 part b.

Amendments and decisions:

- §7 migration sequence: revision 0019 is this PR.
- CON-3 (expand/contract): the replacement `lead_consent_method_check` still accepts
  `explicit_toggle`. A build from before 0019 can serve during a deploy and still writes it.
  New code never writes it. Read paths treat (`explicit_toggle`, `not_asked`) like
  (`legacy_toggle`, `granted`). A later revision removes the value.
- CON-3: the legacy `opted_in` mapping moves into this PR, because new code never writes
  `explicit_toggle`. A legacy grant stores the capturing user as `consent_decided_by` and the server time as
  `consent_recorded_at`.
- CON-1: a database trigger refuses every update of a `consent_notice` row except the first
  `retired_at`, and refuses every delete.
- CON-4: the table does not list granted -> pending. `record_decision` treats it like
  granted -> granted: it keeps the first evidence and returns the current state.
- CON-6: `mark_group_reevaluate` is a documented no-op until the Marketo sync table exists.
  Its call sites in `record_decision` and in `correct()` (after `touch()`) exist now.
- CON-6 JSON: the existing `consent.notice_version` key holds the attendee notice version
  when the lead names a notice. Otherwise it holds the event label, as before.

Verification is recorded in the pull request. Independent implementation reviews: pending.

### PR 1 part 1: Marketo seam, boot guards, redaction, and stub (2026-10-14)

PR 1 is split in two. Part 1 ships the `MarketoClient` interface, the settings, the boot checks,
the log redaction, and `StubMarketoClient`. Part 2 ships the live client, its transport tests,
and the Adobe citations for each (V) item. No item marked (V) is claimed as verified by part 1.

- `MARKETO_PROVIDER` is `disabled` by default. `stub` is refused in production, in staging, and
  on Render, both by `integration_violations` and by the stub constructor. `live` refuses to
  boot in every environment with "live client not yet available" until part 2.
- `check_worker_runtime` runs in arq `on_startup`. It runs only `integration_violations`, with
  the same hosted detection as the API (`is_hosted`). `check_production_runtime` appends the
  same checks.
- The redaction filter is attached to handlers, not loggers, because a logger filter does not
  see records from child loggers such as `httpcore.http11`. Its scope is `httpx`, `httpcore`,
  `app.core.marketo*`, and `arq`. The arq logger is in scope because its job-failure line
  repeats the exception text, and its records do not reach the root handler. The worker adds the
  filter to the arq handler at startup, after the arq CLI configures that handler. Email
  redaction is not global, so `make otp` still reads the console sign-in line.
- `MarketoError` holds a code, a kind, and a retry flag. Its message comes from a fixed code
  table. A value in the code slot that is not a code becomes `unknown`. The error suppresses
  only its implicit context. `raise MarketoError(...) from exc` still prints the cause, so code
  that raises it inside an `except` block must use `from None`. The live client's
  `__cause__`/`__context__` walk test (part 2) enforces this.
- The stub fingerprint is `sha256("stub:" + base URL (stripped, trailing slash removed,
  lowercased) + "\n" + client id (stripped))`. A person bound through the
  stub therefore never matches a real connection with the same settings (MKT-3).
- `MARKETO_MAX_TRIES` defaults to 5. The specification gives no value. PR 8 can change
  it when the sync rows exist.
- `render.yaml` and the compose files get no Marketo settings in this part. They come with PR 9.

### PR 2 part b: consent API (2026-10-15)

Scope: the `consent` object on lead create and `PATCH`, the evidence fields and warnings on
`LeadOut`, `409 consent_declined`, the dedup wiring, and the consent settings on event `PATCH`
and event detail. It adds no migration, no portal page, and no iOS change.

Decisions:

- §7 Event detail: every event response has `consent_mode`. Event detail lists
  `consent_notices`: the assigned notices in display order, without retired ones. A retired
  notice stays assigned until an admin changes the list, but no phone shows it. A settings
  change can keep that assignment. Only a newly added retired notice is refused.
- §7 Lead output: the evidence fields are flat, next to `consent_basis` and `consent_method`:
  `consent_decision`, `consent_notice_id`, `consent_decided_at` (the device time),
  `consent_recorded_at`, and `consent_decided_by`. `consent_decision` applies the
  `explicit_toggle` read rule. `consent_method` stays the stored value, as in part a.
- CON-6 warnings are `{code, as_of}`. `prior_decline` comes from every other retained declined
  lead with the same email, in any event. Its `as_of` is the latest of those decisions.
  Postgres `lower()` folds both sides of that match, as in `processing_holds`.
  `consent_evidence_incomplete` is read from the stored row: a screen method with no notice or
  no decision time. A pending decision without that evidence carries it too, so phones send the
  notice and the time with "Ask later".
- CON-3 conflicting inputs: when a create has `consent`, `consent` decides and `opted_in` is
  ignored. A decision time without a zone is read as UTC, so it never rejects a capture.
- CON-4 PATCH order: the `expected_updated_at` check, then the decision, then the field changes.
  `409 consent_declined` returns `{"detail": "consent_declined", "lead": {…}}`, the existing
  shape of a 409 code with the current state, and applies nothing else in the request.
  A PATCH is one transaction: a refused field change (422, or 409 email taken) records no
  decision, including a decline. To keep decline precedence, phones send `consent` in its own
  PATCH, before the other dirty fields; the iOS CON-5 drain PR must do this.
- CON-2: an `attendee_opt_in` event needs at least one active notice. Event settings without one
  are refused, and so is retiring the last active notice of such an event.
- CON-4 Duplicates: if the primary is deleted while a duplicate's decline waits for its lock, the
  capture runs once more and becomes the new primary with its own decline. A second miss is
  `409 request already in flight`, which the phone retries with the same bytes.
- CON-4 Duplicates: both dedup return paths fold the capture into the primary only when the
  primary's `client_uuid` differs from the capture's. A capture that loses the insert to itself is
  a replay. An ingest decline also calls `mark_group_reevaluate` for its email group.
- Idempotency: a body without `consent` hashes as it did before the field existed. A test pins
  the digest of such a body, computed on the build before this change.
- Event `PATCH` applies the consent settings first and then the metadata change, so it locks
  notices before the event, as notice retirement does. A request with both moves the revision
  twice. A refusal of either one rolls back both.

### PR 1 part 2: live Marketo client (2026-10-14)

Part 2 ships `LiveMarketoClient`. `MARKETO_PROVIDER=live` is now valid when `MARKETO_BASE_URL`
(an `https://` URL with a host and no credentials, query, or fragment), `MARKETO_CLIENT_ID`,
and `MARKETO_CLIENT_SECRET` are set. Without them, the
API and the worker refuse to boot. Hosted environments still refuse `stub`. No test reaches
Marketo, and no live smoke ran: nothing in this part proves that a real instance accepts these
requests. `eval/marketo_smoke.py` comes in a later part.

Citations. Every (V) item below was checked on 2026-10-14. `server/tests/marketo_contract.py`
holds one row per route with the same URLs and date, and the transport tests build their
expectations from those rows only.

| (V) item | Source |
|---|---|
| Token: `<Identity URL>/oauth/token`, "HTTP GET or POST", 3600-second lifetime | [Authentication](https://experienceleague.adobe.com/en/docs/marketo-developer/marketo/rest/authentication) |
| Token in the `Authorization` header only: the `access_token` query parameter stopped on 2026-08-31 | [Authentication](https://experienceleague.adobe.com/en/docs/marketo-developer/marketo/rest/authentication), [May 2026 release notes](https://experienceleague.adobe.com/en/docs/marketo/using/release-notes/previous-releases/2026/release-notes-may-26) |
| Credentials in a form body | [RFC 6749 §4.4](https://datatracker.ietf.org/doc/html/rfc6749#section-4.4), [§2.3.1](https://datatracker.ietf.org/doc/html/rfc6749#section-2.3.1) |
| Lookup: `filterValues` up to 300, `batchSize` 300, `nextPageToken`, POST with `_method=GET`, 1003 for more than 1000 matches | [Leads](https://experienceleague.adobe.com/en/docs/marketo-developer/marketo/rest/lead-database/leads), [Swagger copy](https://raw.githubusercontent.com/AdobeDocs/marketo-apis/main/static/swagger-mapi.json) |
| Upsert: `action`, `lookupField`, 300 records, `skipped` with `reasons[]` | [Leads](https://experienceleague.adobe.com/en/docs/marketo-developer/marketo/rest/lead-database/leads) |
| 1 MB request body | [REST API overview](https://experienceleague.adobe.com/en/docs/marketo-developer/marketo/rest/rest-api) |
| Membership: `{statusName, input:[{leadId}]}`, up to 300, `seq`, 1037 | [Program members](https://experienceleague.adobe.com/en/docs/marketo-developer/marketo/rest/lead-database/program-members) |
| Check: program by id | [Programs](https://experienceleague.adobe.com/en/docs/marketo-developer/marketo/rest/assets/programs), [Swagger copy](https://raw.githubusercontent.com/AdobeDocs/marketo-apis/main/static/swagger-asset.json) |
| Check: channel by name, query parameter `Name` | [Swagger copy](https://raw.githubusercontent.com/AdobeDocs/marketo-apis/main/static/swagger-asset.json) only |
| Codes 601-615 and 1001-1037 | [Error codes](https://experienceleague.adobe.com/en/docs/marketo-developer/marketo/rest/error-codes) |
| `unsubscribed` is a standard field | [Standard fields](https://experienceleague.adobe.com/en/docs/marketo-developer/marketo/rest/assets/list-of-standard-fields) |
| Permission names | [Programs](https://experienceleague.adobe.com/en/docs/marketo-developer/marketo/rest/assets/programs), [AEP Marketo authentication](https://experienceleague.adobe.com/en/docs/experience-platform/sources/connectors/adobe-applications/marketo/marketo-auth) |

The Swagger copies are the AdobeDocs GitHub files, not official Adobe pages. The
developer.adobe.com copies and the Experience League channels page returned 404 on the check date.

Amendments to MKT-1:

- Token. scanme sends `POST {base}/identity/oauth/token` with `grant_type=client_credentials`,
  `client_id`, and `client_secret` in an `application/x-www-form-urlencoded` body. Adobe allows
  GET or POST, but its only example is a GET with the credentials in the query. scanme never
  sends that GET, because it puts the secret in a URL. The body form is not shown by Adobe's
  example: confirm it in the first approved live smoke. The request hook raises on
  `client_secret` in any URL.
- `marketingSuspended` is UNCITED: it is not on the standard fields page. The lookup keeps it
  in `fields`, because that fails closed. An unknown field fails the lookup, and the lead holds.
  Without the field, scanme can push a suspended person. Verify the field with Describe Lead
  on the real instance.
- Update by id. Bound rows send `action=updateOnly` with `id` in each record and no
  `lookupField`. Adobe documents `id` in the record with updateOnly. It does not document
  `lookupField=id`, which MKT-1 named.
- Codes 1002 and 1003 are parsed in the envelope and in each record's reasons. Adobe lists
  them as record reasons, but lookup returns 1003 ("Too many results") in the envelope.
- Code 603 (access denied) is in the code table. It is not retryable. The permission names are
  "Read-Write Lead" (lookup, sync, membership) and "Read-Only Assets" (Check). Some role screens
  and the AEP page use "Person" in place of "Lead". The provisioning ask in §11 uses these names.
- The channel lookup uses the query parameter `Name`, with a capital N. Its only source is the
  GitHub Swagger copy.

Other uncited items. Each one fails closed:

- Check reads the program's `channel` field and the channel's `progressionStatuses[].name`. If
  Marketo uses other names, Check fails, so no event passes Check.
- `filterType=email`, and a form body for the `_method=GET` lookup. Adobe states neither
  directly. If Marketo refuses them, the lookup fails and the lead holds.
- A result `seq` on upserts is used when Marketo sends it. Without it, results are read in
  request order, and a count that does not match the request is `malformed`.

Uncited, not fail-closed:

- updateOnly with id and no lookupField matches on id, not on the default lookupField email (a
  changed email could otherwise update a different person). The client reports a result whose
  `id` differs from the sent `id` as `malformed`, but that check runs after Marketo has
  written. The first approved live smoke must confirm this matching before any job sends
  `email` in an updateOnly record.

Decisions in the client:

- The client does not split a batch. A request over 300 records or 900 KB raises `ValueError`
  before anything is sent, and the caller splits with `chunk_records`. If the client split the
  batch and a later request failed, the outcomes of the earlier requests would be lost.
- A lookup result without a boolean `unsubscribed` and `marketingSuspended` is `malformed`. A
  missing flag is never read as false.
- A lookup follows `nextPageToken` for at most five pages, because more than 1000 matches is a
  1003. A repeated or extra page token is `malformed`.
- The client refetches the token once on 601 or 602. It retries nothing else and never sleeps.
  606, 607, and 615 go to the caller at once for backoff through `next_attempt_at`.
- `calls` has one entry for each request, token requests included (`token`). A Check makes two
  `check` requests. Each request has a 30-second deadline, and Check as a whole has 15 seconds.
- The client catches only httpx errors, its deadline, and parse errors. It raises each
  `MarketoError` after the `except` block ends, so the error has no cause and no context.
- New codes: `603`, `1037`, `http_status` (an HTTP status that is not 2xx or 5xx),
  `program_not_found`, and `status_not_found`. The last two are scanme codes for a Check that
  cannot find the program or the status.
- 1004 on `update_by_id` comes back as a failed record with code 1004. Clearing the binding and
  requeuing the row belong to the sync worker (PR 8).
- `unsupported_channel_name`: Check stops before the channel request when the program's
  channel name holds text that the URL hook refuses (`@`, `%40`, `access_token`,
  `client_secret`). The code is not retryable, and its message does not include the name.

Redaction and error chains (conditions from the part 1 review):

- The URL hook also refuses the percent-encoded names `client%5Fsecret` and `access%5Ftoken`.
  A value such as `access_token%3D...` inside another parameter is refused too.
- `redact` covers a percent-encoded separator (`%3D`, `%3A`) and values with spaces. A quoted
  value is redacted to its closing quote, or to the end when it has none. An unquoted value is
  redacted through the following words, up to the next `key=`. The match stays linear.
- `uvicorn.error` is in the filter scope, and the API adds the filter to the `uvicorn` handler.
  uvicorn logs an unhandled request exception there, and that handler is not the root one. The
  API's Check will be the first API code that reaches Marketo. `uvicorn.access` is not covered:
  it logs the API's own request lines, not Marketo traffic.
- `MarketoError` suppresses only its implicit context. The client raises every `MarketoError`
  after its `except` block ends. A test reads the module source and fails on any `raise` of a
  `MarketoError` inside an `except` block without `from None`.

### PR 8 part a: Marketo sync rows and the eligibility sweep (2026-10-15)

PR 8 is split in two. Part a ships migration 0020 with the whole Marketo schema, the connection
registry, `marketo_values`, the eligibility sweep, the real `mark_group_reevaluate`, and the
deletion lock order. Part b ships adoption, the retired-connection purge, the enable gate, Retry,
the claim, and the dry run, as code on this schema. Nothing in part a calls Marketo.

Amendments and decisions:

- §7 migration sequence: 0019 is PR 2 and 0020 is PR 8. PR 6 gets its number at its merge.
- The schema adds CHECK constraints. A sync row is `held` exactly when it has a hold reason.
  `marketo_enabled` needs the program, the status, `marketo_checked_at`, and the check digest.
  `marketo_person.email_lower` must be lowercase. `marketo_sync.person_id` refuses to point at a
  deleted person, so the purge in part b clears bindings before it deletes persons.
- `marketo_sync.lead_id` is the primary key. `updated_at` (the future `pipeline_updated_at`) moves
  only when the state or the hold reason changes.
- The check digest is `sha256` of the connection fingerprint, the program id, and the status,
  separated by newlines. An event is live when it is enabled and its stored digest matches the
  current connection.
- Holds that the sweep derives, first match wins: `disabled`, `connection_changed`,
  `marketo_config` (MKT-4 amendment of 2026-10-28), `duplicate`,
  `no_email`, the consent holds, `review`, `extraction_pending`. A disabled event takes
  precedence over a connection change. The worker decides `marketo_suppressed`,
  `marketo_ambiguous`, `marketo_person_collision`, and `marketo_email_conflict`, because they need
  a lookup or the person bindings (MKT-4 step 2). The sweep keeps these holds until the lead
  changes or its group is marked. A local hold replaces them.
- MKT-2 is applied as written: a lead with `extraction_state = failed` holds
  `extraction_pending`, also after a rep clears review.
- The sweep also writes `snapshot_lead_updated_at` when it evaluates a row. The trigger
  "`lead.updated_at > sent_lead_updated_at`" uses this value, so a held row that was never sent
  is not evaluated again on every run. The claim still overwrites it.
- A `failed` row stays failed until an admin Retry, or until its lead changes after the failed
  claim (`lead.updated_at > claim_at`, with attempts left). A hold that comes and goes does not
  clear it: a held row whose upsert or membership outcome is `failed` returns to `failed`.
- The payload omits empty values and fields with no configured API name, so a push never blanks
  a field that Marketo holds. It sends the opt-in as `Yes` only for a lead that
  `consent.marketing_opt_in` accepts, and omits it otherwise (MKT-2 amendment).
- A dry run must record `phase = complete`, `sent_mode = dry_run`, and its payload digest.
  Otherwise rule (a) queues the row again on each run.
- The spec lists no column for the dry-run field names and sizes. Part b must render them from
  the payload when shown, or add a column with a spec amendment.
- The sweep never waits on a lock. It takes event key-share locks, then lead share locks, then
  sync row locks, each with SKIP LOCKED. A locked row waits for the next run.
  `mark_group_reevaluate` locks its rows in lead id order and stamps `clock_timestamp()`. It
  takes several emails, and an email change marks the old and new groups in one call, so the
  rows of both groups are locked in one order. Postgres `lower()` folds the case of the column
  and of each email, and callers pass emails as stored.
- CON-6 call sites: a change of an event's consent mode also marks every sync row of the event,
  because the mode decides the hold of each lead that was never asked.
- `remove()` locks the lead again, then the photo, then the sync rows of the group and the
  person. A delete that loses a race to another delete returns 404. The OCR writeback marks the
  old and new groups when it changes the email or the dedup state. Photo cleanup already locks
  leads before images. Ingest locks the image of a lead that does not exist yet.
- The per-minute sweep evaluates at most 25 batches of 200 rows. The hourly backstop (minute 37)
  walks every synced and held row with no batch cap, under a 30-minute job timeout.
- Owner ruling: `attempts` counts the tries since the row's last successful run. The run that
  reaches `phase = complete` (the PR 9 checkpoint) resets `attempts` to 0, and so does the admin
  Retry (part b). The sweep's `attempts >= MARKETO_MAX_TRIES` check therefore only ever sees
  unsuccessful tries, and a lead edited many times never shows a false failure.
- Owner ruling: A gate hold (`disabled`, `connection_changed`), a consent-mode change, or a group
  mark lifts a worker hold (`marketo_suppressed`, `marketo_ambiguous`,
  `marketo_person_collision`, `marketo_email_conflict`). When the row is queued again the worker
  repeats the lookup, and PR 9 step 2 holds it again before any upsert. Failures differ: they
  survive holds because only a Retry or a lead change may spend more of the attempt budget.

Verification is recorded in the pull request. Independent implementation reviews: pending.

### PR 8 part b: adoption, the enable gate, Retry, the claim, and the dry run (2026-10-15)

Part b adds code on the 0020 schema in `core/marketo_sync.py`. It adds no migration and no
worker loop. The claim and the dry run move here from PR 9, as functions that the PR 9 worker
will call. Only Check calls Marketo, through the client that it gets (the stub in tests).

Amendments and decisions:

- Dry run: the row records only the facts that the schema has: `state = dry_run`,
  `phase = complete`, `sent_mode = dry_run`, the payload digest, the lead version, and the
  target generation. The field names, sizes, and partition of MKT-4 are not stored.
  `dry_run_preview()` calculates them from the payload when the portal shows them, and the dry
  run returns them to its caller. They never contain a value. The dry run gets no client, so it
  cannot make a call.
- A finished run sets `attempts = 0`. Otherwise a lead that a rep edits more than
  `MARKETO_MAX_TRIES` times fails, although each run was a success. A finished dry run also
  clears a `failed` upsert or membership outcome (and its code) of an earlier live run.
  Otherwise the part a rule "a failure survives a hold" would bring that failure back after a
  hold. PR 9 does the same at `phase = complete`.
- A release before any disclosure gives the attempt back and clears `claim_at`, because
  Marketo saw nothing. For the same reason, a hold after a release does not bring back an
  earlier failure. A row is released when its re-validation fails or when the settings
  changed after the claim.
- Claim: a claim that is older than 30 minutes is stale, because a run starts no call after its
  20-minute deadline, and each call takes at most 30 s. The stale reclaim also obeys the attempts bound. A stale claim with no attempts
  left becomes `failed` with `last_error = stale_claim: the worker did not finish`. Otherwise
  no process would ever move it. The claim locks leads (share), then sync rows, with SKIP
  LOCKED, and it calculates the payload digest under the lead lock.
- Enable gate: `marketo_enabled` can become true only with a stored Check whose digest matches
  the current connection, the program, and the status. A new program or status clears the Check
  and disables the event, also when the form asks to stay enabled.
- Connection change (owner ruling, MKT-5): the registry update that makes a new connection
  current disables every event and clears its Check. It increments the generation and the
  configuration revision, marks the rows, and records `event.marketo_settings_changed` with no
  actor. The first registration ever, and a repeat of the same connection, change nothing. The
  Check under the new connection adopts the rows, and an explicit Enable is then necessary. The
  reason: a new instance is a new destination for attendee data, and Check only tests the
  credentials. Until that Enable, the adopted rows hold `disabled`.
- Each settings write increments `marketo_config_generation` and the event configuration
  revision, and marks each sync row of the event. A save that changes nothing writes nothing.
- Check is not a settings write and does not increment the generation. It reads the settings in
  one transaction and commits. Then it calls Marketo with no transaction open. Then it stores
  the result in a second transaction. If the program, the status, or the connection changed
  during the call, it stores nothing. A failed Check stores nothing and records no activity.
  The portal (PR 10) must call it outside its request transaction.
- Adoption resets only the rows of the event that have an earlier connection. It includes
  running rows: it clears their claim token, so a worker that still talks to the old instance
  writes nothing. It also clears the attempts, the claim times, and `last_error`. The sweep's
  own rules then decide the state of each row.
- Purge: the hourly backstop runs it after the registry update and before the sweep, in
  batches of 500, also when Marketo is disabled. A purge error is logged and does not stop the
  re-evaluation of the backstop. It clears the bindings first and then deletes
  the persons. The sync rows and the connection rows stay. It never purges the configured
  connection: a switch back to a connection that was retired long ago makes it current again,
  with its bindings.
- Retry applies to `failed` rows only: `attempts = 0`, `state = queued`, and a mark for the
  sweep. It also clears `claim_at`, so a hold that starts and stops after the Retry does not
  bring back the old failure. It clears `last_error`, because that error no longer describes
  the row.
- Activity: `event.marketo_settings_changed` records the names of the changed fields.
  `event.marketo_checked` records the number of adopted rows. `marketo.retry_requested`
  records the number of rows. None of them records a program id, a status, or an attendee value.
- Accepted cost: Enable, Disable, and dry-run changes increment the generation. As a result,
  when an event is enabled again, its synced rows run membership again (with no upsert).
- PR 9 constraint: `claim_rows` selects its candidates without a lock. If the first `limit`
  candidates are locked, a second claimer at the same time gets no row in that minute. PR 9
  must correct this before it runs more than one worker, for example with SKIP LOCKED
  candidate selection after a review of the lock order.

Verification is recorded in the pull request. Independent implementation reviews: pending.

### PR 10: the Marketo portal and the boundary docs (2026-10-15)

PR 10 ships the event Marketo page, the Company page connection section, the lead detail
Marketo section, the activity labels, the additive `LeadOut` fields (moved here from PR 8), and
the boundary documents. It stacks on PR 8 part b and uses its core functions. It adds no
migration. The sync worker (PR 9) is not part of it, so no lead is sent yet. The live client
has not been run against a real Marketo instance.

Amendments and decisions:

- `/admin/events/{id}/marketo` holds the settings form, Check, counts by state and hold
  reason, the per-lead table (phase, outcomes, codes, attempts, last error, last attempt),
  Retry, and Retry all failed. The table shows 100 rows, failures first, and filters by state.
  The preview is `/admin/events/{id}/marketo/leads/{lead_id}`. It shows the partition, each
  field's name, value, and size, and the record size. It is rendered on each request and
  never stored or recorded in the activity history.
- Check runs outside any request transaction. Its handler takes no request session. It checks
  the browser session and the form in a transaction that commits before the call.
  `check_event` then reads and stores in its own transactions, and a refusal page is rendered
  in another. `check_event` gains an optional `expected_revision`, compared in the same read
  as the program and the status, so a stale form is refused with 409 before any call. That
  read comes before the registry update: when the connection has just changed, the update
  turns the event off and moves its revision, and the admin's Check must still run. A Marketo
  error is a 502 page with the fixed message from the code table.
- The push checkbox is disabled until a Check for the current connection, program, and status
  has passed, or while the push is on (so that it can be turned off). The server gate in
  `set_marketo_settings` still decides.
- Check never turns the push on. The page says "Marketo connection changed — run Check, then
  turn the push on." when some of the event's rows belong to an earlier connection, or when
  the registry turned the event off (its latest `event.marketo_settings_changed` has no actor)
  and no Check has passed since. After the Check, the admin turns the push on with a separate
  save. The Activity page shows the registry's change with the actor "System".
- With `MARKETO_PROVIDER=stub`, every Marketo surface (the event page, the preview, the lead
  detail section, the Company section) shows "Simulated Marketo — nothing is sent to
  Marketo." With `disabled`, the event page says that Marketo is off and Check is disabled.
- "Use existing person" is not in this PR. The schema allows the `marketo_person_collision`
  and `marketo_email_conflict` holds, but nothing writes them before the PR 9 worker. The
  resolution rebinds a row that the worker leases and checkpoints, so it must follow the
  worker's lease and lock rules. The page shows both holds and says that correcting the email
  resolves them. PR 9 ships `use_existing_person()`; the portal action and its activity record
  are [#191](https://github.com/rdegges/scanme/issues/191).
- `LeadOut` gains `marketo_state`, `marketo_hold_reason`, `marketo_last_attempt_at`,
  `pipeline_updated_at` (the sync row's `updated_at`), and `warnings[]` (`{code, as_of}`). All
  are null or empty for a lead with no sync row. One batched query covers a list. The
  `marketo_suppressed` warning is reported only while the event's `marketo_enabled` is true,
  because an event that is off makes no attempt that could clear it. Its `as_of` is
  `last_attempt_at`, or the row's `updated_at` if no attempt time is stored. The list is the
  one that PR 2 part b added: consent warnings first, then the Marketo warning.

### PR 9: the Marketo sync worker (2026-10-15)

PR 9 adds the worker loop `sync_marketo_leads` to `core/marketo_sync.py` and its cron, and the
`MARKETO_*` settings to `render.yaml`, the compose file, and the self-hosting guide. It adds no
migration. It uses only the `MarketoClient` interface; the tests use `StubMarketoClient`.

Amendments and decisions:

- Cron: `cron(sync_marketo_leads, minute=set(range(60)), timeout=25 min, max_tries=1)`. A run
  starts no call after its 20-minute deadline, and each call takes at most 30 s, so 25 minutes is
  longer than a run and shorter
  than the 30-minute stale claim. Startup records the configured connection. With
  `MARKETO_PROVIDER=disabled` (or empty) the worker has no client, and the cron opens no session.
- Lookup by id (MKT-4 step 2; BDFL ruling at the PR 9 gate): the client interface looks up by
  email only. A bound row is confirmed when its Marketo id comes back for the person's email or
  the lead's email; a result of another row never confirms it. An id that does not come back
  holds the row `marketo_ambiguous`: nothing is written to Marketo, and the binding is kept.
  Only a 1004 from `update_by_id` forgets an id. A `filterType=id` lookup in the
  `MarketoClient` interface is the follow-up that replaces this hold:
  [#190](https://github.com/rdegges/scanme/issues/190).
- The lease is taken before the lookup, so it covers the lookup, the upsert, and the
  checkpoint. A write to a bound person takes the lease too (MKT-3 says first-time writes
  only), so two runs never write one person at once: otherwise one run could send the email
  that the other had just corrected. An existing person is leased only while it is as step (2)
  read it. A row waits when another worker holds the lease, or when another row of the same
  batch uses the same person. A membership-only run takes no lease. A record that fails with
  no binding deletes the new person, so no email is kept that Marketo did not take.
- Every Marketo call of a run goes through one path. It re-validates the rows that the call
  carries (event, generation, mode, eligibility with group holds), renews their leases, and
  builds the request from the rows still eligible. So no call carries a row whose basis was
  lost during an earlier call or a lease wait. The lease renewal comes first and never waits
  (a person locked by someone else sends the row back), and the eligibility check comes last,
  so nothing waits between the check and the call. Because the check itself can wait on a
  lock, a plain read after it makes sure that each lease is still the run's own and outlives
  the call (by the current clock, plus the 30 s call bound). So `MARKETO_LEASE_SECONDS` must be
  at least 60 (two calls): a shorter lease leaves the check no real time, and the settings
  refuse it.
- The payload must be the one claimed at each re-validation before a send. If the lead changed,
  the row is given back and claimed again, so `sent_*` always describes what was sent. A change
  during the upsert call keeps `sent_lead_updated_at` at the snapshot, and the sweep requeues.
- Email moves: `marketo_person.updated_at` changes only when `email_lower` changes. The first
  correction of a person sends by id with the new email. After a move, a lead bound to that
  person with a different email holds `marketo_email_conflict`, and so does a lead that agrees
  with the person while another bound lead does not. The run that moves a person holds every
  other lead bound to it with another email at once, so none of them stays `synced`; it waits
  for a locked row instead of skipping it. A row that holds no lease on its person (a
  membership-only run, or after its upsert) checks before each call, and at each checkpoint
  under the person lock, that the person is still as it was resolved; a person moved to
  another email holds it with `marketo_email_conflict`. A
  successful push with every bound lead in agreement marks the other conflict holds for the
  sweep.
- Collision: another person under the connection owns the new email, or the lookup shows another
  Marketo id for it. `use_existing_person()` binds the row to the owner (recorded first when only
  Marketo knows it) and resets the row for a full run. Its portal action and activity record
  are [#191](https://github.com/rdegges/scanme/issues/191).
- Call budget: the run counts the client's `calls` and starts no operation once 40 are spent.
  One operation of the live client can make more than one request (a token fetch, a 601/602
  retry, more lookup pages), so a run can end a few requests above 40. An exact limit needs a
  budget check inside the client, before each request: open, for a follow-up change.
- A lead email with a comma passes scanme's email check, but a lookup sends its emails
  comma-separated, so the live client refuses it. Such a row fails before any call, with
  `last_error` `email_not_lookup_safe`, and the rest of the batch goes on. A correction of the
  email queues it again.
- Invariant (owner-approved design at the third PR 9 gate: "a refund is an exact undo, and the
  order reads only values a refund cannot change"): the claim never writes `next_attempt_at`,
  so a claimed row keeps the due time it had before the claim. A refund is an exact undo: it
  gives the attempt back and leaves `next_attempt_at` as it was. Only a throttle's refund (its
  backoff) and a wait on another worker's lease set a new due time.
- An unexpected exception (not a Marketo error) ends the run, and the exception is raised
  (BDFL ruling at the second PR 9 gate). The unsent rows of the event whose processing raised
  spend their attempt: each goes back queued with `last_error='unexpected_error'` (fixed text,
  never the exception's) and the backoff of a transient error, and its lease is released, so a
  fault that repeats ends in `failed` after `MARKETO_MAX_TRIES`. Only the rows of events the
  run never reached get the attempt back. A row whose upsert checkpoint committed stays
  claimed, and the stale reclaim resumes it at membership; a checkpoint that rolled back
  leaves the row unsent, with its lease, for the requeue above. A dry-run event's rows stay claimed, and the
  stale reclaim retries them, spending the attempt. A stale-reclaimed row keeps its due time,
  so it goes first. A dry-run fault that repeats is therefore bounded: it ends in `failed`
  after at most `MARKETO_MAX_TRIES` times the stale window (30 minutes). The run takes its events oldest due first;
  a refund keeps the due time. The key is the smallest due time of the event's claimed rows as
  read at claim time, then the event id. A faulting event falls behind by its own backoff, and
  a refunded row keeps its place, so a fresher event never overtakes it.
- Errors: 606, 615, and 607 end the run. Every row that the run still holds goes back with its
  attempt refunded and `next_attempt_at` after Marketo's window (about 20 s, 5 s, and 1 h, with
  jitter). A transient error (5xx, connection, timeout) spends the attempt and backs off
  exponentially (superseded: the MKT-4 amendment of 2026-10-28 refunds the attempt and retries
  forever). Any other code fails the row. `last_error` is the code and its fixed message.
  A failed lookup (and an email that a lookup cannot carry) ends the row before the step it was
  for, so it is recorded as that step's failure with the code: `upsert_outcome='failed'` for a
  full run, `membership_outcome='failed'` for a membership resume, whose upsert stands. The
  failure then survives a hold, as part a requires, until Retry or a change of the lead.
- Between the upsert checkpoint and membership, a hold makes the row `held` at `phase='upserted'`
  with no membership call. A settings change (including a switch to dry run) queues it again,
  because no hold reason describes it. A hold found at either checkpoint, which came during the
  call, records `last_error='changed_during_send'`.
- Each checkpoint transaction locks one lead, then its own sync row, then its person (BDFL ruling
  at the PR 8 part a gate). The re-validations lock the batch's leads and then its rows, each in
  id order. A person deleted with its last lead during a send makes the checkpoint bind nothing;
  the row resolves again by email.
- Claim candidates (the PR 8 part b constraint): `claim_rows` now locks its candidate rows with
  SKIP LOCKED as it picks them, so a second claimer at the same time takes the next due rows.
  The claim takes sync rows before leads, the reverse of the total order, but every lock in
  the claim is SKIP LOCKED: it never waits, so it cannot be part of a deadlock.
- A person that a worker recorded and never bound (no Marketo id, no row) is deleted: by the
  run itself when it gives the row up, also when its checkpoint finds the lead gone, and else
  by the next run once the lease has lapsed. So a lead deleted, or edited and deleted, during
  its first upsert leaves no email behind, and neither does a worker that died mid-call.
- The run that reaches `phase='complete'` sets `attempts = 0`. A lifted worker hold is decided
  again by the next lookup, before any upsert.
- `MARKETO_PROVIDER` empty is `disabled`. The blueprint sets `disabled` on the API, and the worker
  copies every `MARKETO_*` value from the API. No hosted service sets `stub`.

Verification is recorded in the pull request. Independent implementation reviews: pending.

### PR 1 part 3: live read-only contract check (2026-10-15)

No Marketo sandbox exists. On 2026-10-15 an approved one-off probe made only reads against one
production Marketo instance: a token, Describe Lead, two lookups, a list of one program, that
program by id, and its channel by name. It made no write. The results:

| Item | Result on 2026-10-15 |
|---|---|
| Token: `POST` with the credentials in a form body | 200; `access_token`, `expires_in` 3599, `token_type`, and `scope`; every later call accepted the bearer header |
| Standard fields `email`, `unsubscribed`, `firstName`, `lastName`, `title`, `company`, `phone`, `mobilePhone`, `country`, `state` | present in Describe Lead |
| `marketingSuspended` | present in Describe Lead; accepted in the lookup's `fields` |
| Conference Notes | `Conference_Notes__c`, text, updateable |
| List Upload Opt-In | `listUploadOptIn`, string (255), updateable |
| Lookup: `POST` with `_method=GET`, form body, `filterType=email` | 200, success, no result for the `.invalid` probe address, no `nextPageToken` |
| Lookup with `filterType=id` (the client does not use it) | 200, success |
| Program by id has `channel` | yes |
| Channel by name has `progressionStatuses[].name` | yes; each status also has `hidden`, `step`, `success`, and `type` |
| Channel query parameter | `Name` and `name` both accepted |
| Program by an id that does not exist | no result; the client records `program_not_found` (from `make marketo-live`) |
| updateOnly with `id` and no `lookupField` matches on id | not verified: it needs a write |

`server/tests/marketo_contract.py` now has `observed_live` items and the date `OBSERVED_LIVE`.
An `observed_live` item was seen on one instance on that date, read-only; it is not an Adobe
citation. These moved out of `uncited`: the token's form body, the three lookup items
(`filterType=email`, the form encoding, and `marketingSuspended`), the program's `channel`, and
the channel's `progressionStatuses[].name`, and, after `make marketo-live` showed
`program_not_found` on the instance, no result for an unknown program id. A row with
`observed_live` items fails at import when `OBSERVED_LIVE` is not a date. These stay uncited:
updateOnly matching on id, the membership result's `leadId`, and the upsert result's `seq`.

`server/eval/marketo_live_readonly.py` (`make marketo-live`) repeats the client's own reads
through `LiveMarketoClient`. A request hook allows only the token request, Describe Lead, the
`_method=GET` lookup with a form body, a program by integer id, and a channel by name. It
refuses every other request before it is sent. The script checks that each field scanme writes
is present and updateable, that the lookup fields are present, and that `unsubscribed` and
`marketingSuspended` are boolean. It looks up only `scanme-readonly-probe@example.invalid`, runs
Check on the operator's program and status, and requires `program_not_found` for an id that
does not exist. It makes at most 10 calls, because the daily quota is shared. Missing inputs
exit 1. `tests/test_marketo_live_readonly_guard.py` runs the hook over `httpx.MockTransport`:
each client write and each contract route other than the four reads is refused, and the
transport sees no request.

Verification, including the script's live run, is recorded in the pull request. Independent
implementation reviews: pending.
