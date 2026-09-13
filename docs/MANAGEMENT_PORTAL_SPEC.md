# Management portal specification

> **Current state.** This is a design record. The portal described in sections 1 to 14 is
> implemented. The "planned extension" below is only partly built: the code has the event
> dashboard API (DASH-1) but no company-wide questions (FORM-3). For setup, read
> [Portal authentication](portal-auth.md) and [Self-hosting](self-hosting.md#use-the-management-portal).

Status: implementation specification. PR 1 (browser authentication), PR 2 (administration
activity), PR 3 (company settings), PR 4 (Company page and iOS display), PR 5 (team
management and auth generations), PR 6 (event configuration revisions and duplication), PR 7
(event list, overview, settings, and duplicate pages), PR 8 (question editing, ordering,
and queued-edit compatibility), PR 9 (the Questions editor and preview), PR 10 (lead
review, correction, photo download, and export), PR 11 (measured photo storage), PR 12 (confirmed
archived-event photo cleanup), and PR 13 (the complete portal enabled by default, with the
Activity page and the documentation) are implemented.
Date: 2026-09-07. Baseline: `42e36ec`.

Planned extension (2026-09-20; baseline `3893a4e`): company questions (FORM-3), the event
overview dashboard (DASH-1), and the consent/Marketo controls in the
[lead pipeline specification](LEAD_PIPELINE_SPEC.md). These additions are not implemented by
the documentation PR. The original release exclusions below describe the shipped portal;
the pipeline specification deliberately widens only the named boundaries. Enrichment code
waits for the first provider adapter.

## 1. Outcome and scope

An owner or administrator can prepare an event, configure the questions reps see on their
iPhones, maintain company details and teammate access, inspect and export leads, and understand
and reduce stored photo data through a browser. Routine administration should not require
editing the database, changing deployment variables, or borrowing a rep's phone.

This extends scanme's existing single-company deployment. The iPhone remains the capture tool;
the portal becomes the place to prepare and administer that workflow. Both use the same users,
events, leads, permission rules, and storage lifecycle.

The first release includes:

- Company name, privacy/support details, and defaults for new events.
- Event creation, editing, duplication, archive, and restore.
- Custom lead-question creation, editing, ordering, retirement, and restoration.
- Teammate creation, display-name edits, role changes, deactivation, and reactivation.
- Lead browsing, correction, original-photo download, and existing CSV/JSON exports.
- Photo usage reporting and explicit cleanup of eligible photos in an archived event.
- Browser authentication, conflict handling, and a small administration activity log.

Excluded: multiple companies per deployment, event-specific access groups, billing, CRM
connectors, enrichment, arbitrary form logic, configurable CSV mappings, password management,
IdP provisioning, bucket/credential configuration, automatic retention schedules, hard event
deletion, bulk lead purges, logo uploads, and arbitrary visual themes. Core contact fields keep
their existing names and capture behavior; configurable fields in this release mean the
per-event custom questions. A more general form builder would be a separate product decision.

## 2. Existing behavior and required additions

Current code takes precedence over historical plans. In particular, the original build plan
contained superseded identity and organization designs. The short-lived-photo wording in `operations.md`
also predates the current retained-originals implementation.

| Area | Exists today | Portal addition |
|---|---|---|
| Company | Name/privacy URL from deployment settings; no company table | Singleton settings, edit screen, consistent API/mobile refresh |
| Events | Create/edit, dates, location, description, campaign name, leaderboard, active/archived | Browser flows, atomic duplication, configuration conflict detection |
| Questions | Five field types, add/restore, ordering attribute, soft retirement | Edit/reorder UI and API; queued-edit compatibility |
| Users | Automatic creation at first login, roles, disable/reactivate, owner transfer | Explicit pre-creation and display-name editing |
| Leads | Shared reads/edits, individual deletion, original downloads | Paged browser review and bounded correction workflows |
| Export | Per-event Marketo CSV and full-primary-lead JSON | Browser download, inclusion counts, activity record |
| Storage | Durable image registry, orphan cleanup, deletion after lead removal | Measured usage and explicit photo-only cleanup |
| Authentication | Native OIDC/PKCE and optional email OTP; bearer tokens | Separate browser callback and revocable browser session |

Repository anchors: [models](../server/app/models.py), [events API](../server/app/api/events.py),
[users API](../server/app/api/users.py), [lead API](../server/app/api/leads.py),
[auth API](../server/app/api/auth.py), [image lifecycle](../server/app/core/capture_images.py),
[worker](../server/app/worker.py), [export contract](M4_EXPORT.md), and
[mobile question controls](../ios/App/Features/CustomFieldInput.swift).

## 3. People and permissions

There is one owner. Owners and admins use the portal; members retain the existing iOS access
to all company events and leads. The portal does not imply that members can only see their own
leads. All permissions are enforced on the server, including direct requests and downloads.

| Action | Owner | Admin | Member |
|---|---|---|---|
| Enter management portal | Yes | Yes | Access-denied page |
| Edit company details/defaults | Yes | Yes | No |
| Manage events and questions | Yes | Yes | No |
| Read/edit all company leads through existing API/iOS | Yes | Yes | Yes |
| Export event leads | Yes | Yes | No |
| Create member/admin accounts; edit other non-owner accounts | Yes | Yes | No |
| Deactivate/reactivate other non-owner accounts | Yes | Yes | No |
| Transfer ownership to an active teammate | Yes | No | No |
| Change own role or deactivate own account | No | No | No |
| View storage, confirm photo cleanup, view activity | Yes | Yes | No |

User administration preserves the existing ban on changing one's own account through
`/v1/users/{id}`. Add `full_name` for other non-owner accounts; changing the owner's display name
and self-service profile editing are outside this release. A future profile endpoint must not
weaken the role/deactivation rules. The owner transfers ownership before being deactivated.

## 4. Navigation and common behavior

```text
/admin
  Events                         default landing page
    Event
      Overview                   event details, team totals, review count
      Leads                      search/filter, detail, correction, export
      Questions                  question list, editor, form preview
      Settings                   metadata, duplicate, archive/restore
  Company                        company details and new-event defaults
  Team                           people, roles, create/edit, remove access
  Storage                        usage by event, cleanup, operation status
  Activity                       administration actions
```

Use ordinary links, accessible tables and forms, explicit Save/Cancel, and successful-save
feedback. Navigation warns about unsaved changes. Destructive actions show the actual event or
teammate and their consequences. Event lists link directly into outstanding review work;
there is no separate analytics dashboard in v1.

Destructive or irreversible actions confirm on a page rendered in response to the action's
POST, after the permission check; the page names the target and is itself a POST carrying
`confirm=1`, so no GET performs a change. List pages have loading, empty, error, and retry
states. Permission loss replaces management content with an access-denied state. Expiry requests sign-in again; it must not silently submit
the previous form after authentication. Server-backed search and filters retain their values
in navigation. Lead lists default to 50 rows, cap at 100, and use stable cursor pagination with
`captured_at` plus ID as the tie-breaker. Search terms are submitted in a POST body and held
only in the short-lived server session, not placed in URLs or access logs.

Support desktop and narrow browser layouts, keyboard-only use, visible focus, accessible
names/errors, 200% zoom, and light/dark appearance. Reordering questions needs Move up/Move down
controls even if drag-and-drop is provided. A narrow table may scroll within its own region;
the page and primary actions must remain usable at 375 px width.

## 5. Company settings

### COMP-1: supported details

| Setting | Validation/default | Used by |
|---|---|---|
| Company display name | Required, trimmed, 1–200 characters; existing `ORGANIZATION_NAME` fallback | Sign-in, portal, `/v1/me`, iOS company label |
| Privacy policy URL | Optional HTTPS URL, maximum 2,048 characters; existing environment fallback | Public sign-in link and authenticated Settings |
| Support email | Optional validated email; unset by default | Authenticated portal and iOS Settings |
| Default event time zone | Valid IANA zone; UTC until explicitly set | New-event form only |
| Default leaderboard enabled | Boolean, initially true | New-event form only |

The screen identifies the display name and privacy URL as public before saving. Support email
and event defaults require authentication. URL validation does not fetch a supplied URL.
The company name never overwrites a lead's attendee-company field.

### COMP-2: persistence and propagation

Add one `company_settings` row, constrained to singleton ID `1`, with these values, integer
`revision`, `updated_at`, and `updated_by`. Until a row exists, resolve the effective values
from existing environment settings plus the defaults above. The first save stores all effective
values atomically; later saves patch only submitted fields. Once persisted, database values
take precedence over environment fallbacks. Clearing an optional value stores null, rather
than unexpectedly restoring the old environment value. Read responses identify the effective
revision; revision zero means the environment/default fallback.

All name/privacy readers share this resolver, including `/v1/auth/config` and `/v1/me`.
`GET /v1/company` returns the authenticated public-to-teammates projection. Updated iOS Settings
fetches it on sign-in, foreground refresh, and opening Settings; cached offline data is allowed.
The UI says changes appear when devices reconnect. Existing iOS builds still receive the
supported name/privacy fields through their existing endpoints.

Defaults are copied into new events and then belong to those events. Editing a company default
never rewrites existing events, queued captures, leads, or consent information. Identity methods,
allowed email domains, provider keys, and storage credentials remain operator configuration.

## 6. Event management

### EVT-1: create and edit

Expose the existing event fields: name, start date, optional inclusive end date, time zone,
location, description, campaign name, and leaderboard switch. Keep the current limits:
name/location/campaign 200 characters; description 4,000. Dates stay `YYYY-MM-DD` under the
existing wire names `starts_at` and `ends_at`; a missing end means one day. The end cannot
precede the start. Changing time zone changes reporting boundaries, not the stored calendar days.

Show consent basis and notice version as read-only information. This release does not add
editable consent defaults: ingestion currently assigns the event's notice version, which does
not prove which notice an offline rep showed. Changing the privacy link must not rewrite those
records or claim that attendees consented to a new notice.

Planned consent extension: [CON-1–CON-6](LEAD_PIPELINE_SPEC.md#4-consent) supersedes the
read-only-consent restriction when PRs 2–3 land. Admins choose event-default or attendee-opt-in
mode and assign immutable regional notice versions. Changing those settings never rewrites
lead evidence. The attendee sees the versioned text and resolved privacy URL; a company URL
edit cannot change the notice an offline phone is resuming.

### EVT-2: lifecycle and duplication

Retain `active` and `archived`. Archive moves an event out of the active booth list. Restore
returns it to active. Neither operation deletes leads or photos, and neither blocks late initial
ingest or queued edits. An archived event is not a sealed or immutable dataset.

Duplicate opens a new-event form with copied location, description, time zone, leaderboard,
and active custom-question definitions. Require a new name and explicit date review; clear
the campaign name by default. Show the source event. Saving creates the event and its fields
in one transaction with new event/field UUIDs, while retaining field keys within the new event.
Use existing server consent defaults for the new event and show them before creation; do not
silently copy potentially old notice settings. Do not copy leads, photos, retired fields, status,
capture attribution, or activity history. Assign the creating admin as `created_by`.

Planned EVT-2 exception for FORM-3: event-hidden linked company definitions are copied with
both `deleted_at` and `hidden_at`, preserving the event's deliberate hide. Other retired
definitions remain excluded. Linked copies reconcile against current company state; a retired
company question is never revived. Duplicate validates the full destination for key collisions
and the 40-active-question limit before inserting anything, including company questions that
the source event lacks. The operation refuses conflicts rather than silently omitting questions.

No hard-delete-event button. A mistaken empty event can be archived. Permanent deletion needs
a separate specification for offline captures and all dependent data.

### EVT-3: conflicting setup edits

Add `Event.configuration_revision`, initially `1`. Every metadata or question mutation,
including existing iOS create/restore/retire routes, locks the event row and increments it.
Portal saves supply `expected_revision`. A mismatch returns `409 configuration_changed` with
the current revision and performs no mutation. Keep the entered form available for explicit
comparison/reload; never automatically overwrite another admin's changes. Legacy API callers
may omit the precondition, but their successful writes still increment the revision.

### DASH-1: event overview dashboard (planned)

Pipeline PRs 12–14 extend the existing Overview page. Admins see the event's lead totals,
per-rep progress, day buckets, hot leads, top companies, consent/Marketo breakdowns, and
question distributions together. Use headings, compact summaries, and accessible tables;
empty/error states keep the same navigation and clear recovery actions. Label the computation
time and explain that captures still waiting on a phone are excluded. Enrichment metrics arrive
only in E2. Members retain their current iOS stats screen.

- Read model in `core/stats.py`: `event_dashboard(db, event, weights) -> EventDashboard` calls
  `event_stats` once (3 statements; reuses `EventStats.by_teammate` for per-rep, and sums its
  event-local hourly buckets into the day buckets, so day buckets cost no statement) and adds:
  per-rep review-open counts (1), hot leads cap 100 (1), top companies cap 10 (1), consent
  breakdown on `consent_basis` (1), question definitions (1), answer distributions (1). That is 9
  statements. Budget: <= 11 statements inside `event_dashboard()`. Two of the 11 are reserved:
  one for the consent-decision buckets, owned by the consent API part of lead pipeline PR 2, and
  one for the Marketo breakdown with per-rep synced counts, owned by lead pipeline PR 10. A
  statement-counter test holds the read model to 9 until those sections land. The HTTP
  request's auth, event load, isolation check, and activity insert are outside the budget.
  Both endpoints start their request transaction as REPEATABLE READ before the auth query, so
  a capture that syncs during the read is in every section or in none. `event_dashboard()`
  refuses to run in a transaction that did not start this way.
- Populations reconcile: day buckets are event-local calendar dates `(captured_at AT TIME ZONE
  tz)::date` with exclusive next-local-midnight boundaries over the event's date range, plus
  `before_event` and `after_event` buckets so the sum of buckets equals `total_leads`; tests cover
  spring-forward, fall-back, device time zones, and out-of-range captures. Captures dated 24
  hours or more after the read are never put in an hourly or day bucket, for any event, including
  captures that fall inside the event's date range; they count as `after_event`. An event without
  an end date runs through its last bucketed day.
- Answer distributions (active lead-scope questions only; hidden/retired excluded): boolean = JSON
  true/false or the strings "true"/"false" (case-insensitive) -> Yes/No; single_select = trimmed
  string; multi_select = JSON array or comma-split string, each option counted once per lead; number
  = the value as text. Buckets per question: each current option (or observed value), `other` (not
  in current options), `unanswered` (no meaningful value by `_custom_filled` semantics). Denominator
  = primary leads in the event; per-option counts are shown with that denominator. Tests use both
  wire representations and false/zero. A meaningful answer that names no current option, or has
  the wrong shape for its type, is `other`. Multi-select option counts can add up to more than the
  denominator; the other types' buckets add up to it exactly. Text questions have no
  distribution. Observed number values are ordered by count, then by value. Observed number
  values are grouped by their text form, so `1` and `1.0` are separate values. Until FORM-3 adds
  hidden company questions, "active" means not retired.
- API: `GET /v1/events/{id}/dashboard` admin/owner (PII sections). `GET
  /v1/events/{id}/dashboard/export?format=csv` admin/owner: one flat file
  `section,label,value,detail`, every textual cell through `_csv_safe`, `no-store`,
  `X-Export-Generated-At`, activity `export.dashboard_csv_generated`. Member requests to both
  endpoints are tested for 403 directly. Lead export contract untouched. The row layout is in
  [api.md](api.md#event-dashboard).
- Portal: no new route. `event_overview.html` becomes the dashboard; `@media print` rules hide nav
  and forms, add a header (company name, event name, `computed_at`), break pages between sections,
  and force light colors. Export page gains a "Dashboard CSV" button.
- iOS: `EventStatsView` gains admin/owner-only sections from the dashboard endpoint; members see
  today's screen. `ScanmeAPI.exportDashboardCSV(eventId:)` and a separate "Event summary (CSV)" row
  in `ExportSheet` reusing `ExportFiles.write`; `ExportFormat` untouched.
- Verification: statement-count gate on `event_dashboard()`; the primary-lead predicate is retained
  on every query so the `0002` partial indexes remain usable. Performance is recorded, not CI-gated:
  PR 15 runs `event_dashboard()` 20 times against the 10,000-lead reference fixture and records
  p50/p95 wall clock plus `EXPLAIN (ANALYZE)` for the day-bucket and per-rep queries in the spec's
  review record; a soft threshold of p95 > 2 s flags the result and opens an issue before the
  dashboard PRs are called done. Browser gate under `page.emulate_media(media="print")`: nav and
  forms `display: none`, header text present, `break-before: page` on each section; artifacts for
  human review: print-media full-page screenshot and an actual `page.pdf()` file, including a
  long-table fixture and dark-mode-origin printing.
- Green means: "generated" = the file/page was produced with counts as of `computed_at`; unsynced
  phone captures are excluded and the page says so; the browser gate proves the print rules applied
  in Chromium; pagination fidelity is judged from the PDF artifact by eye.

Acceptance includes keyboard navigation, desktop/375 px layouts, light/dark appearance, and
print artifacts reviewed by a person. This adds no new portal dashboard route and no new
native statistics screen. U2 explicitly accepts browser Print / Save as PDF.

## 7. App form and question configuration

### FORM-1: editor and preview

The question page manages lead-scoped custom fields for the selected event. Support the five
current types: text, number, single select, multi-select, and boolean. Admins can add a question,
edit its label/required status/options within the rules below, reorder, retire, and restore it.
Expose an active/retired filter. A simple preview shows question labels, controls, order, and
required markers as the mobile form will render them; label it a preview, not a live iPhone.

Core contact fields, notes, and the hot-lead flag remain fixed. Event description/campaign/location
are the supported event metadata. Although `scope="event"` exists in the database, it has no
event-value workflow and is not offered by this editor.

| Definition change | Contract |
|---|---|
| Label | Editable, 1–120 trimmed characters; explanatory text only, no HTML |
| Key | 1–80 characters, unique within event including retired fields; immutable after creation |
| Type/scope | Immutable after creation; use a new key for a different meaning/type |
| Required | Editable; never a reason to reject a previously saved offline capture at ingest |
| Order | Save an ordered list of all active IDs atomically under the event revision |
| Select options | Nonempty, distinct trimmed strings; append or reorder, never remove/rename existing values |
| Retire | Hide from future refreshed forms, retain definition and answers |
| Restore | Same UUID/key/type/scope; preserve all old select values |

New keys use the existing mobile-compatible slug convention. Retired keys remain reserved.
Do not require old stored keys to match a newly invented regex. Reject new multi-select options
containing commas because the current iOS multi-select encoding uses commas as separators.
Preserve preexisting options and answers exactly; incompatible legacy definitions get a visible
explanation and require a new question for further changes.

### FORM-2: offline and historical data

Existing iOS clients send custom answers as strings, including `"true"`, `"false"`, numeric text,
and comma-joined multi-select selections. Keep those representations supported. Do not convert
the stored dataset or impose a strict JSON-typed-only request contract as part of the portal.
Unknown/cross-event field IDs remain invalid; the server derives the stored key from the field
definition rather than trusting a submitted key.

Initial ingest already accepts known retired fields. Preserve that behavior without using a
phone timestamp as proof that an answer predates retirement. Extend PATCH for queued edits:
known same-event retired values explicitly supplied may be updated; omitted retired values
remain untouched. Active values retain the existing whole-active-set replacement contract.
Retirement is a display/configuration action, not a write-authorization boundary. Update the
current test that expects all retired-field PATCH requests to fail.

Newly required questions missing from a queued capture cause `needs_review`, not lost data or a
permanent sync error. This also applies to queued PATCH requests that contain `needs_review=false`:
save their otherwise-valid edits and return the actual lead with `needs_review=true` when current
required answers are missing, instead of rejecting the whole PATCH with the existing `422` rule.
The browser and updated iOS app must show that the changes saved but review remains incomplete;
do not interpret a successful save as successful review completion. Update existing contract
tests for this deliberate change. Evaluate current required questions during ingest and lead saves;
changing a definition does not bulk rewrite or immediately reclassify old leads. A subsequent
save may mark an old lead for review. Completing review still requires the current required answers.
False and zero are answers; blank text and null are not.

Updated iOS clients refresh event definitions on opening the event and continue to use the
existing cache offline. Hold the form definition stable while a capture form is being edited;
refresh for the next capture. A disconnected phone may keep displaying a retired question.
Existing answers remain accessible in lead detail and exports under their stable keys even if
the current label changes. There is no historical-label reconstruction or schema-version engine.

### FORM-3: company questions (planned)

Pipeline PRs 6–7 add company-wide definitions and linked copies in each active event. Admins
manage them at `/admin/company/questions`, linked from Company. Event Questions groups
Company questions (Hide/Show, wording/required override, Use company setting, Move) separately
from Event questions. The preview identifies company questions. Core contact fields stay fixed.
Phones continue consuming materialized event definitions and their existing offline cache.

- Tables: `company_question` (id, key, label, field_type, options, required, sort_order, deleted_at,
  created_at; key unique company-wide incl. retired; `core.events.slug`; key/type immutable; options
  append-only; multi_select options refuse commas; at most 40 active company questions).
  `company_questions_state` (id INT PK CHECK (id = 1), revision INT NOT NULL DEFAULT 0; one row
  seeded by the migration): the singleton lock and the optimistic-concurrency counter for company
  questions. It is not `company_settings`, so locking never materializes settings or freezes
  environment fallbacks (COMP-2 revision-0 semantics untouched; test: with `ORGANIZATION_NAME` from
  the environment and no company-settings save, create an event and a company question, change the
  environment value, and `company.effective()` still follows the environment at revision 0).
  `event_custom_field` + `company_question_id UUID NULL REFERENCES company_question(id)`, `pinned
  JSONB NOT NULL DEFAULT '[]'` (subset of `label`,`required`), `hidden_at TIMESTAMPTZ NULL`.
  `sort_order` stays event-owned.
- Optimistic concurrency (the `core.company.save` pattern): every company-question write (create,
  update, retire, restore, reorder) takes `expected_revision`, locks `company_questions_state` FOR
  UPDATE, compares, and refuses a mismatch with `409 company_questions_changed {current_revision}`
  before touching anything; a material change bumps `revision` by one (a no-op edit or reorder bumps
  nothing and records nothing). The portal Company questions page sends the revision it rendered
  and, on 409, re-renders with the admin's draft preserved and the current values marked (the
  Company page conflict pattern). Event-side pin/unpin/hide/unhide operate under the event's
  `configuration_revision` as today. Tests: stale edit and stale reorder refused with draft
  preserved; no-op leaves the revision alone.
- Lock protocol (one order everywhere: `company_questions_state` row FOR UPDATE, then event rows by
  id ascending): every question-mutating core function takes the singleton lock first, event-only
  fields included (`add_field`, `update_field`, `retire_field`, `restore_field`, `reorder_fields`,
  `create`, `duplicate`, and all `core/company_questions.py` operations). The portal Questions POST
  handler, which today calls `lock_event` before core, calls `company_questions.lock(db)` before
  that pre-lock; `/v1` custom-field routes need no change because they enter core directly.
  Concurrency tests: propagation vs. per-event override/unhide in both orderings, no deadlock, and
  the loser sees 409 or a refusal sentence.
- One reactivation path: `reactivate_field(db, event, field)` is the only code that clears
  `deleted_at`; `restore_field`, `add_field`-by-key (the legacy `/v1 POST custom-fields` restore),
  company restore, event unhide, and duplicate's copy step all call it. It enforces: (a) cap: active
  count + 1 <= `MAX_ACTIVE_QUESTIONS` (40) or refuse naming the event; (b) linked rows: refused when
  the company question is retired ("Retired for the whole company; restore it on the Company
  questions page"); on success clears `deleted_at` and `hidden_at`, keeps company
  label/options/required except pinned attributes, and ignores any label/options/required in a
  legacy add-by-key body (the response carries the effective definition). Legacy `/v1 DELETE` on a
  linked copy = hide. Every restoration path has a test, including a queued FORM-2 answer arriving
  for a hidden linked copy (accepted, as retired answers are today).
- Hide = `deleted_at` AND `hidden_at` set (phones/`active_fields` unchanged). Company retire sets
  `deleted_at` on linked copies in active events where `hidden_at IS NULL`; company restore
  preflights the cap for every affected active event under the locks and refuses the whole operation
  naming the events that would exceed 40, then reactivates. Company create: refused if >= 40 active
  company questions, or if any active event already holds an unlinked field with that key or is at
  40 (sentence names the events).
- Propagation: create -> linked copy appended (`next_sort_order`) in every active event. Edit ->
  linked copies in active events updated except `pinned` attributes (options always mirror).
  Archived events are never touched; no catch-up on restore. `configuration_revision` bumps only on
  events whose copy materially changed; test: pinned/no-op propagation leaves revision unchanged,
  real propagation gives an open Questions form the existing 409 with the draft preserved.
- Duplicate builds the full destination set in memory before inserting: source event-only active
  rows; source linked rows reconciled against current company state (company-retired -> not copied;
  label/options/required from the company question unless pinned; event-hidden stays hidden, so
  `deleted_at`+`hidden_at` copy together, an explicit EVT-2 exception recorded in the portal spec);
  then linked copies for every active company question the source lacks. Validate `UNIQUE(event_id,
  key)` (`event_field_key`) and the 40 cap on the destination set; any collision refuses the whole
  duplicate with a sentence naming the key; nothing is silently skipped. Lock order: singleton,
  source, new event. Tests: archived source holding an unlinked key later used by a company
  question; 40-field source plus catch-up; company-retired linked copy on an archived source is not
  revived.
- Per-event overrides are core kwargs (pin implicit on editing a linked copy's label/required;
  `unpin`; hide/unhide); options on a linked copy refused. Portal-only CRUD via
  `core/company_questions.py`; `/v1` gains only additive `CustomFieldOut.company_question_id` and
  `pinned`.
- Lead-type flags and "why are you scanning" are company questions.
- Green means: the edit reached every active event's copy except pinned attributes; phones show it
  on next event open; it does not mean archived events changed.

FORM-2 still applies: hiding or retiring a linked copy never deletes answers or rejects a
queued answer for a known same-event definition. Draft conflict handling and direct API
permission checks use the existing portal conventions. Tests and validation commands are
listed under pipeline PRs 6–7 in the [implementation
sequence](LEAD_PIPELINE_SPEC.md#9-implementation-sequence-and-checks).

## 8. Team and account management

### USER-1: create and edit

Create an account with normalized email, optional display name (maximum 200 characters), and
member/admin role. Require the existing allowed-domain policy. Return `409 user_exists` for an
existing active or disabled address and link to that account; never silently reactivate it.
Serialize creation and all sign-in account creation/linking for the same email to avoid races.
Creation cannot assign owner, mint credentials, or create a user in the external IdP.

The person subsequently proves identity through the configured SSO or email-code flow. Reuse
the existing verified-email linking and issuer/subject conflict rules. A supplied display name
must survive later SSO login; do not repurpose display-name editing as an identity change.
Email and linked SSO identity are read-only after creation in v1. State when an email fails the
domain restriction and when no usable authentication method is configured.

Keep existing allowed-domain automatic member creation on first sign-in. Pre-creating users
is convenient administration, not an invite-only access policy. The Team screen explains this
and displays the configured sign-in/domain policy read-only. Switching to invite-only access
would be a separate operator choice and implementation scope.

### USER-2: remove access and ownership

Use the label **Remove access**, with a confirmation naming the teammate. Deactivation preserves
the user row and lead attribution, revokes refresh tokens and browser sessions, and rejects
the next online request using the existing `401 account_disabled` contract. Retain the current
iOS local-data response to confirmed deactivation. Explain that disconnected devices and
previously downloaded files cannot be remotely erased by this action.

Reactivation restores eligibility to sign in; it does not revive revoked sessions. Add an integer
`User.auth_generation`, initially zero, to native access-token issuance and verification.
Deactivation and account-wide logout increment it under the user lock while revoking refresh
tokens and web sessions. Compare the JWT generation with the current user on every native request.
For rollout, a legacy token with no generation claim means zero; newly issued tokens carry the
current value. Reactivation never decrements the generation. This closes the current gap where
an unexpired native token can become usable again when `disabled_at` is cleared. Serialize token
issuance/refresh against the same user row, reading its current generation under lock.
After acquiring that lock, re-read refresh-token revocation/expiry from the database before
issuing anything; an ORM object loaded before a concurrent logout is not sufficient evidence.

Ownership transfer requires the current owner, an active target, and explicit confirmation. Reuse
transactional owner guards so concurrent transfers cannot produce zero or multiple owners.
Disallow a request that both transfers ownership to and disables the same target.

## 9. Lead review and export

### LEAD-1: inspect and correct

Browse an event's leads with search across name/email/company and filters for review status,
capturer, hot flag, source, and capture-date range interpreted in the event's time zone.
Default to primary leads and expose a duplicates filter for inspection. Show totals and filter
counts with their server refresh time. Event-wide export remains distinct from the filtered view.

Detail shows contact data, notes, qualifiers, capture source, capturer/last editor, timestamps,
extraction/review state, and whether an original is attached. Allow the same field-level
corrections and review completion as the existing API. Preserve explicit-null clears and send
only changed core fields. Retired answers are visible separately from active question controls.

Portal edits include the last-read `expected_updated_at`; compare it while locking the lead.
Every material lead or custom-answer mutation must explicitly advance the parent's `updated_at`
to a strictly later timestamp under that lock, including answer-only changes by the same editor,
worker writebacks, and photo detachment. Do not rely only on SQLAlchemy scalar-column `onupdate`:
child-row answer changes may otherwise leave the parent unchanged. Preserve full timestamp
precision in the precondition and handle equal clock values by advancing at least one microsecond.
A mismatch returns `409 lead_changed` and preserves the unsaved form for reload/comparison.
This protects the whole custom-values replacement from stale browser saves. Existing clients
may omit this optional precondition; their existing last-writer behavior remains documented.

Provide **Download original photo** through the existing bounded authenticated image reader.
Keep attachment/octet-stream and no-store behavior. Inline browser photo rendering and browser
badge capture are deferred; the iOS app retains its full-screen photo-review workflow.
Missing/deleted originals, provider errors, and oversized objects have distinct user messages.
Individual lead deletion reuses the existing authorized delete operation and confirmation;
bulk deletion is excluded.

### EXP-1: exact handoff contract

Download one event at a time using the current serializers and inclusion rules:

| Format | Included | Excluded / caveat |
|---|---|---|
| Marketo CSV | Primary leads with an email; fixed 12-column contract | Email-less and duplicate records; custom answers fold into Conference Notes |
| Full JSON | Every primary lead, including incomplete/email-less records; raw fields, custom values, extraction and consent records | Duplicate records, image bytes, unsynced device captures; not a database backup |

Before download, show total primary leads, email-eligible rows, email-less exclusions, duplicates,
and outstanding review count. Say **Export entire event**, regardless of list filters. Review
status alone does not exclude a row. A preview is informational and may become stale while
teammates sync; include the actual row count and generation time with the generated response
metadata and record them in activity. Keep the CSV bytes/column order and JSON envelope compatible.

Preserve [the exact export contract](M4_EXPORT.md), including formula neutralization, primary-only
selection, email gate, historical custom values, and consent mapping. Company settings cannot
change that mapping or populate Campaign Member Status. Use one consistent database snapshot
for event metadata, leads, and answers during generation so row data and actual counts agree.
Existing per-event export can remain synchronous for the verified event size. Do not store
server-side export files, email downloads, or produce shareable links.

Downloads require current owner/admin access and no-store responses. A recorded export means
the server generated a file, not that the browser saved it or a CRM imported it. Data awaiting
sync on phones is unavailable; a completed download is not proof an event is fully synced.

## 10. Storage management

### STORE-1: measured usage

Show managed photo counts and measured bytes for the company and each event, including
duplicates, attached photos, abandoned uploads, and pending deletion. Count shared object keys
once in company totals; identify shared references so per-event values are not falsely additive.
Show the last measurement time, unmeasured-object count, and sanitized last reconciliation or
deletion error. Unknown size is **Unknown**, never zero. No storage-cost estimate or hard quota.

Extend `capture_image` with nullable `byte_size`, `size_checked_at`, and bounded measurement/deletion
status metadata. Measure server-side against configured storage, including a bounded backfill
for legacy attachments. Use the existing ARQ worker for reconciliation. A failed provider call
must preserve the last measurement as stale and surface degraded status. Do not scan arbitrary
bucket prefixes or expose object keys/credentials in the portal. The metric describes
application-managed current photos; it excludes unrelated bucket data, database/Redis storage,
provider versions, backups, and local copies on phones.

### STORE-2: explicit archived-event photo cleanup

An admin selects one archived event and requests a preview. Eligible photos are those whose
referencing leads are not currently flagged for review (`needs_review=false`) and have no extraction job that can run
again. In the first implementation, allow only references with no job or jobs in `done` state;
skip failed/refused/pending/running/retryable work. Skip any object referenced outside the selected
event or by an ineligible lead. Retain all lead records, answers, metadata, and exports.
This predicate does not prove that a human inspected the lead; successful extraction can clear
the review flag automatically. Explain that meaning in the cleanup preview.

Preview shows eligible photo count/known bytes and skipped counts by reason. It states:
**This permanently removes these server originals. Leads and exports remain. Copies on phones
and in backups may remain.** Confirmation requires the event name and an explicit Remove photos
action. There is no default expiry of attached photos and no scheduled event-wide purge.

The preview produces a short-lived operation ID, a server cutoff, event revision, and a digest
of the exact eligible object set; no attendee data or photo bytes are copied into the operation.
Apply that cutoff to server-recorded attachment/creation times in both preview and confirmation,
never to the phone's capture timestamp, so late arrivals stay outside the selection.
At confirmation, recheck actor/role, archived status, references, extraction states, and target
set under a consistent lock order. Any changed eligible set or event revision requires a new
preview (`409 cleanup_changed`); expiration also requires a new preview. The operation must never
expand to include a late upload that the admin did not see. Expire unconfirmed previews after
10 minutes. Multiple confirmations of the same operation are idempotent.

In the successful confirmation transaction, record the authorized operation, detach the exact
eligible references, advance the affected leads' `updated_at`, and mark their existing
image-registry entries for deletion. Extend this
registry with an operation reference and a deletion fence that prevents any future attachment.
Keep network calls outside the transaction. Browser/iOS API reads then report no server original;
the actual object may still await deletion. Durable cleanup continues after actor logout or
deactivation because that destructive operation was already committed while authorized.

Use the existing worker's deletion/retry path. Final deletion must wait until
`upload_expires_at + five minutes` (or later), so an outstanding signed PUT cannot recreate the
object after cleanup. Recheck references when claiming deletion. Coordinate extraction claims,
success, failure, finalization, and retries with the same fence; a late worker result must never
reattach a photo or schedule extraction of a deliberately detached object. Keep lock ordering
consistent across upload attachment, extraction, individual lead deletion, and cleanup.

Operation status distinguishes previewed, pending, deleting, complete, and retrying/failed,
with detached/deleted/pending/skipped counts and sanitized errors. Claim complete only after
the storage adapter confirms deletion or absence for every selected object. A failed worker,
missing queue, or provider outage leaves pending/error status and retries from durable records.
An empty eligible set reports **No eligible photos** and performs no destructive operation.

Late captures continue syncing into archived events and may add photos after cleanup. Existing
local originals are not forcibly wiped. Provider versioning/backups can retain bytes after a
successful current-object delete; completion never claims universal erasure.

## 11. Browser architecture and API contracts

### ARCH-1: one application, shared domain behavior

Serve `/admin` from the existing FastAPI process using Jinja2 templates, locally served CSS,
and small progressive-enhancement JavaScript. Use ordinary server-rendered forms and redirects;
do not add a Node server, SPA state framework, new database, or second domain backend.
Add template/form-parsing dependencies only where required, resolving maintained compatible
versions into the existing lockfile during implementation.

Place HTML routes in `server/app/web/`, templates in `server/app/templates/admin/`, and assets
in `server/app/static/admin/`. Extract only the shared identity, event, question, user, lead,
export, and storage operations actually used by both transports into `server/app/core/`.
Web handlers invoke these operations directly with the database transaction and authorized user;
they do not make loopback HTTP calls or replicate `/v1` business rules.

Preserve JSON names, UUIDs, explicit-null semantics, error conventions, and the existing bearer
surface. New API capabilities are additive; no existing list changes from an array to an envelope.
Browser paging/search uses shared query helpers. `/v1` continues accepting bearer credentials
only; adding browser cookies must not silently authorize native API routes.

| Surface | New or extended contract |
|---|---|
| `GET /v1/company` | Active account; effective company details/defaults and revision |
| `PATCH /v1/company` | Admin/owner; allowed fields plus required `expected_revision` |
| `POST /v1/users` | Admin/owner; email, full_name, role member/admin; `201`, duplicate `409` |
| `PATCH /v1/users/{id}` | Existing guards plus optional full_name; revoke browser sessions on disable |
| `POST /v1/events/{id}/duplicate` | Admin/owner; source revision plus reviewed create overrides; atomic `201` |
| Existing event/field writes | Optional `expected_revision`; all successes increment event revision |
| `PATCH /v1/events/{id}/custom-fields/{field_id}` | Admin/owner; label, required, options within immutable-definition rules |
| `PUT /v1/events/{id}/custom-fields/order` | Admin/owner; complete ordered active IDs, required expected_revision |
| `GET /v1/events/{id}/custom-fields?include_retired=true` | Admin/owner only for retired definitions; default response unchanged |
| `PATCH /v1/leads/{id}` | Optional expected_updated_at; preserve queued retired answers as in FORM-2 |
| `GET /v1/storage` | Not shipped: portal-only, served by `core.storage_usage` (see the PR 11 decisions) |
| `POST /v1/storage/cleanups` | Not shipped: portal-only, served by `core.photo_cleanup.preview` (see the PR 12 decisions) |
| `POST /v1/storage/cleanups/{id}/confirm` | Not shipped: portal-only, served by `core.photo_cleanup.confirm` (see the PR 12 decisions) |
| `GET /v1/storage/cleanups/{id}` | Not shipped: portal-only, the operation history on the Remove photos page (see the PR 12 decisions) |
| `GET /v1/admin-activity` | Admin/owner; cursor-paged, sanitized administration activity |

Register literal paths such as `custom-fields/order` ahead of parameterized field paths where
their HTTP methods overlap. Invalid payloads use `422`; denied roles `403`; unavailable objects
`404`; stale edits `409`. The HTML transport renders these as actionable pages/form errors.
All state-changing HTML forms use POST; read-only GET navigation never mutates domain data.

### AUTH-1: browser identity and sessions

Keep the native `scanme://` callback and existing `/v1/auth/*` token responses unchanged.
Configure an explicit web OIDC client/callback at the deployment's HTTPS
`/admin/auth/oidc/callback`; require exact registered redirect matching. A separate IdP client
registration is the default; an existing client may be reused only if the provider supports
both native and web callbacks with the required security properties. Parameterize identity
helpers with explicit client ID, redirect URI, audience, and any required server credential;
never change global native settings per request. Browser auth uses the
existing issuer and identity/domain policies. Provide email-code sign-in only when the same
deployment has enabled it. Local development bypass stays disabled in production and cannot
be enabled from the portal.

The server owns authorization-code/PKCE, state, and nonce generation and validation. Bind the
single-use authentication transaction to the initiating browser, expire it after 10 minutes,
validate issuer/audience/nonce and identity using shared helpers, and consume it before creating
a session. Session creation locks the user row and rechecks role/deactivation, serialized with
offboarding, so a concurrent sign-in cannot survive deactivation and revive on reactivation.
Use a short-lived HttpOnly transaction cookie to bind the callback; never accept an
arbitrary post-login return URL. A member may authenticate, but receives no management session.

Store only a hash of the opaque session secret in a `web_session` row with user ID, creation,
idle/absolute expiry, and revocation. Default to 30 minutes idle and 12 hours absolute lifetime.
Set a host-only `Secure; HttpOnly; SameSite=Lax; Path=/admin` cookie in production; rotate the secret
after authentication. Do not put scanme access/refresh tokens in JavaScript storage or URLs.
Session storage and auth-transaction storage must not contain provider access/refresh tokens
beyond the exchange; protect and expire any short-lived PKCE transaction secret.

Every HTML action/download checks current database role and deactivation as well as session
validity. Use a per-session CSRF token and validate Origin on unsafe requests, including logout
and email-code forms. Authentication-start forms have a separate pre-authentication CSRF context.
Logout revokes the browser session and clears the cookie. Account-wide logout/deactivation
revokes browser sessions as well as native refresh tokens. Re-authentication does not revive
them. Clear session-only search state on logout/expiry.

Extend existing no-store/no-sniff headers to private HTML, errors, image downloads, and exports.
Escape all names/notes/options, use no third-party scripts, disallow framing, apply a restrictive
content security policy, and suppress secrets/authorization codes/form contents in logs. Public
static CSS/JS may be cached. Same-origin production needs no expanded CORS policy.

### DATA-1: minimum additions

Add new Alembic migrations after `0010`; never rewrite released migrations. The proposed schema
additions are `company_settings`, `web_session`, a short-lived web-auth-transaction store,
`admin_activity`, `storage_cleanup`, user authentication generations, event configuration revisions, and image measurement/
cleanup metadata. A web-auth transaction can use the existing Redis with explicit expiry;
Redis failure must fail that sign-in clearly, without consuming identity proof into a partial
login. Persist browser sessions and cleanup operations in Postgres.

Add no tenant columns, duplicated lead table, per-lead form snapshots, invitation-secret table,
export-file archive, or new event-state machine. Existing users/leads/fields migrate without
changing identities or values. Legacy image size remains unknown until measured.

### AUDIT-1: small administration history

Record actor ID, action, target ID/type, time, request ID, changed field names, outcome, and
relevant counts for company/event/form/user mutations, ownership transfer, lead corrections/
deletion, generated exports, and cleanup lifecycle. Successful mutation records commit in the
same transaction as the change; a failed audit insert fails that mutation. Never store tokens,
notes, custom answers, email addresses, raw image keys, before/after contact snapshots, or export
bodies in this log. Resolve display names through authorized current-user lookups when needed.

Use an operator-configured retention period, initially 90 days, and the existing worker for
bounded expiry. Image tombstones and required cleanup records have their own correctness
lifecycle and must not expire with activity history. The log helps explain operations; it is
not a tamper-proof compliance ledger. Application operators maintain sessions, measurements,
and activity retention. Stale measurements mean unknown current usage; absent activity after
expiry means no retained record, not proof no action occurred.

## 12. Implementation sequence and verification

Each item is a focused PR, leaves existing behavior usable, and includes its relevant tests.
Size estimates describe review size, not elapsed time. Keep incomplete portal features behind
a deployment flag until their dependencies and checks land. No PR requires access to real
attendee data or production identity credentials.

| PR | Purpose and files/areas | Depends on | Size | Binary verification |
|---|---|---|---|---|
| 1 | Prove web OIDC/session/CSRF with minimal sign-in/access-denied pages; web auth/core auth, migrations, config, templates | — | M | Synthetic IdP/OTP tests: admin succeeds, member denied, state/nonce/replay/CSRF fail, native auth unchanged |
| 2 | Add bounded activity records and shared mutation helpers only where needed; core/models/migrations | 1 | S | Mutation and activity both commit or both roll back; no forbidden payload content |
| 3 | Add effective company settings and API/mobile DTO compatibility; config resolver, me/auth/company APIs, migration | 2 | S | First-save race, precedence/nulls, revision conflicts, public/authenticated projections |
| 4 | Add Company page and iOS refresh/display support; web templates and iOS Settings/ScanmeKit | 3 | S | Saved name/privacy consistent across clients; offline fallback; existing events unchanged |
| 5 | Add user pre-creation/name edits and session offboarding; users/core auth/Team page, auth-generation migration | 2 | M | Duplicate/create-login race, domain gate, SSO linking, owner-transfer concurrency, old-token rejection after reactivation |
| 6 | Add event configuration revisions and atomic duplication; models/events/core/migration | 2, 3 | S | Concurrent metadata/field write gets conflict; duplication all-or-nothing with new IDs/no leads |
| 7 | Add event list/overview/settings browser flows; web event queries/templates | 6 | S | Create/date validation/archive/restore/duplicate browser flows; legacy offline archive ingest passes |
| 8 | Add question edit/order/offline-PATCH compatibility; events/leads/core and regression tests | 6 | M | Retired answers and queued review-clear edits survive; missing new requirements retain review; foreign IDs rejected |
| 9 | Add Questions editor/preview and mobile cache behavior checks; web forms/iOS tests | 7, 8 | S | Keyboard order/save/conflict; cold offline form; next capture refresh; required-answer review |
| 10 | Add paged browser lead review/download/export and reliable edit precondition; shared query/export helpers, templates | 7, 8 | M | Answer-only same-editor stale conflict, search/filter paging, null clears, download auth, exact CSV/JSON fixtures |
| 11 | Add image measurements and Storage view; registry/storage adapter/worker/migration | 2, 7 | S | Unknown/stale sizes distinguish from zero; shared-key totals; provider failure visible |
| 12 | Add confirmed photo cleanup and operation status; image lifecycle/worker/web/storage tests | 11 | M | Exact preview set, all worker races, PUT grace, restart/retry, no referenced-image deletion |
| 13 | Enable complete portal and finish docs/CI/browser acceptance; workflows, testing/operations/API/architecture guides | 4, 5, 9, 10, 12 | S | All contract/browser/mobile checks pass; documented install works on a disposable deployment |

Use the project's existing verification commands for affected backend and native changes:

```sh
cd server
make test
cd ../ios/ScanmeKit
swift run ScanmeKitChecks
```

Maintain the documented `make test-web` target as browser workflows land. It must start an
isolated synthetic test application and run real-browser assertions for the scenarios below,
including screenshots at desktop and 375 px widths. Missing browser dependencies, an unavailable
test app, or skipped required scenarios must return failure. The first authentication slice adds
the target and CI wiring; full workflow coverage remains part of the portal work. Existing iOS simulator commands
and security/dependency checks remain as documented in [testing.md](testing.md).

Before release, measure against 100 events, 100 users, 10,000 leads in one event, and 10 concurrent
admin sessions on a documented disposable reference environment. Proposed acceptance budgets:
p95 server response under 1 second for paged lists and ordinary saves, excluding identity/storage
providers; full 10,000-lead export under 30 seconds without exceeding the configured request or
memory limit. Record fixture sizes, machine limits, and results. These are targets, not measured
claims. If exports miss the budget, implement bounded generation/streaming while preserving the
snapshot/format contract before release; do not add an export archive as a workaround.

## 13. Acceptance scenarios

1. An admin signs in through the browser; a member authenticates but cannot access pages,
   downloads, storage operations, or direct admin endpoints. Native member lead access still works.
2. A copied/replayed OIDC callback, incorrect state/nonce, external return URL, forged POST,
   expired session, and revoked session cannot perform an action or leak form contents.
3. Saving company settings updates supported mobile reads after refresh, preserves offline
   cached operation, and leaves attendee-company fields and existing event defaults untouched.
4. Two admins editing company/event/questions receive a conflict instead of silent overwrite;
   an intervening legacy mobile settings write also invalidates the portal revision.
5. An event's date range survives time-zone changes and DST. Duplication creates new identities,
   requires reviewed dates, copies only setup, and rolls back completely on a field-copy failure.
6. A lead captured before archive and synced after archive succeeds. Restoring the event never
   duplicates its leads or restores deliberately removed server photos.
7. A queued initial capture and a queued edit containing a retired field both retain their
   answers; omitted retired values survive other edits. Cross-event IDs still fail.
8. Append-only option changes preserve old answers; type/key changes require a new field.
    String booleans, zero/numeric text, old multi-select values, and empty required answers have
    explicit compatibility fixtures. Missing new required answers produce review, not ingest loss;
    a queued PATCH containing `needs_review=false` saves its other edits and returns review still true.
9. An offline cold launch uses cached questions; a current draft does not change underneath
   the rep, and the next refreshed capture uses the latest definitions.
10. Pre-creating a user concurrently with first login yields one account. Duplicate disabled
    addresses are not reactivated. Unverified/disallowed identities receive no access.
11. Deactivation blocks a previously valid native token and browser session on their next
    requests, including a race with session creation. Reactivation requires new sign-in; an old
    unexpired native JWT cannot revive, including a pre-migration token without a generation claim.
    Concurrent transfers leave exactly one owner.
12. Lead search/filter paging has no duplicate rows across a stable dataset, handles equal
    timestamps, and never places attendee search strings in URLs/logs. A stale correction fails
    without losing the user's unsaved input, including two answer-only edits by the same admin;
    explicit clears and retired answers are preserved.
13. Browser exports match the current fixed CSV and JSON fixtures. Counts explain email-less
    and duplicate exclusions; custom values remain in their established locations. Spreadsheet
    formula payloads stay neutralized; concurrent edits cannot produce mixed-snapshot counts.
14. Original-photo download requires current access, remains bounded/no-store, and distinguishes
    missing original from a temporary provider failure.
15. Storage reports unknown legacy sizes and stale failures honestly. Shared references do not
    inflate company totals or become independently deletable from another event.
16. Cleanup preview/confirmation handles changed target sets, restored events, revoked actors,
    expired previews, and zero eligible photos without deleting anything unexpectedly.
17. Cleanup leaves leads/answers/export rows intact, skips review-flagged or retryable captures,
    waits out signed PUTs, and cannot race extraction success/failure/retry into resurrection.
18. Restart after detach, before deletion, and after provider deletion but before status commit
    recovers idempotently. Provider outages leave visible pending/retry status. Late captures
    after preview or completion retain their new photos.
19. Activity contains IDs/action/counts but no attendee payloads or credentials. Expiry does not
    remove image fences needed for safe retry, and an audit failure rolls back its mutation.
20. Every main flow works with keyboard navigation, narrow/desktop layouts, light/dark themes,
    zoom, long names, empty datasets, and visible validation/error states.

## 14. Rollout, decisions, and review record

### Lead pipeline PR 0 specification decisions (2026-09-20)

- FORM-3 and DASH-1 below are planned additions, not claims of shipped functionality. Their
  implementation order, permissions, acceptance gates, and user decisions are recorded in the
  [lead pipeline specification](LEAD_PIPELINE_SPEC.md#9-implementation-sequence-and-checks).
- The previous "editable consent defaults" cut is deliberately reversed by CON-1–CON-6:
  immutable notice versions and lead-level evidence replace the planned rep-attestation gate.
  Event settings edits never retroactively change consent evidence.
- EVT-2 gains exactly one retirement exception: hidden linked company definitions survive
  duplication with both retirement/hide markers. FORM-2's queued-answer preservation applies
  to these definitions, including an answer arriving after a question was hidden.
- The company-question lock/revision singleton is separate from company settings; creating
  events/questions must not materialize settings or freeze environment fallback values.
- The dashboard extends event Overview and the existing iOS stats screen. Browser Print / Save
  as PDF is accepted; server-side and iOS PDFs remain out of scope. Marketo and enrichment
  exclusions in the original review record remain historical, with the new scope owned by
  the pipeline specification.
- The prior implementation and review records below retain their original scope. They are
  not evidence that the lead pipeline or these new portal workflows passed review or testing.

### PR 1 implementation decisions (2026-09-08)

- Browser authentication is implemented behind `ADMIN_PORTAL_ENABLED=false`; the authenticated
  landing page deliberately precedes event-management workflows. See [setup](portal-auth.md).
- Short-lived transactions use Postgres with encrypted payloads and bounded worker expiry.
  Sessions store only credential hashes; provider tokens remain in memory during exchange.
- Browser-session revocation on existing offboarding/account-wide logout moved into PR 1 so
  its sessions are safe independently. Native authentication generations remain in PR 5.
- Shared OTP verification now persists rejected-attempt counts; the former exception path
  rolled them back. Native response shapes and existing identity/domain policies are preserved.
- Forms use bounded standard-library URL-encoded parsing; no multipart package is required.
  SSO uses a local handoff page with a normal link and optional local navigation script to
  preserve restrictive CSP during cross-origin identity-provider redirects.
- `make test-web` and initial CI wiring moved forward from PR 13 to verify real browser
  authentication now. The full acceptance/performance/rollout checks still belong to PR 13.
- Review fixes (2026-09-10): a configured `CORS_ORIGINS` never applies to `/admin`; signing in
  over another account's cookie revokes that session too; unsafe forms require exactly one
  Origin header; each new sign-in transaction purges expired ones; the browser suite runs in
  Docker. The hardening suite (`tests/test_web_auth_hardening.py`) pins these contracts.

### PR 2 implementation decisions (2026-09-10)

- `admin_activity` (migration 0012) is written by one shared writer, `app/core/activity.py`,
  from the existing API handlers: event create/update, question add/restore/retire, teammate
  role change/ownership transfer/deactivation/reactivation, lead correction/deletion, and CSV/JSON
  export. Lead correction and deletion are recorded only when the actor is an owner or admin:
  rep capture, rep booth edits, and a rep deleting their own capture are capture, not
  administration, so a member's offline sync gains no new failure dependency from the log. An
  owner or admin's own booth edits and deletions are recorded like any other correction; the
  insert shares their request transaction.
- The writer flushes into the caller's request transaction, so the row commits or rolls back
  with the mutation and a refused insert fails the request. Content exclusion is enforced by
  shape: fixed action/target sets, identifier-only changed-field names and count keys,
  non-negative integer counts, a bounded opaque request ID, and no free-text column.
- `GET /v1/admin-activity` is cursor-paged on `(occurred_at, id)` descending; this is the first
  shared paging helper and the pattern later lead paging follows.
- A request-ID middleware accepts a safe caller-supplied `X-Request-ID` or generates one, echoes
  it, and stores it on activity rows. No payload, cookie, or header logging was added.
- Retention is `ADMIN_ACTIVITY_RETENTION_DAYS` (default 90); the hourly worker run expires up to
  25 batches of 200 rows, each in its own transaction, stopping when caught up, so retention
  converges after a busy day. Only `admin_activity` expires; image and cleanup records are untouched.
- `occurred_at` uses the statement clock (`clock_timestamp()`), so several rows from one request
  order as recorded and a slow mutation is stamped when it took effect. A PATCH that changes
  nothing (empty body) records nothing, for events and leads alike.
- Unhandled errors are answered by an application-level handler so the 500 still carries
  `X-Request-ID` and `Cache-Control: no-store`; the exception is still re-raised to the server log.
- Follow-up landed (2026-09-11): every native `/v1` database dependency is now
  `Depends(get_db, scope="function")`, so the request transaction commits before the response is
  sent and a commit-time failure is a 500 with the request ID, never a 200 for a change that was
  rolled back. `tests/test_commit_before_response.py` pins the behavior and the convention.
- `outcome` is stored now (`succeeded` only) so durable multi-step operations in PR 12 can record
  `failed`/`rejected` without a schema change. No other mutation helper was extracted yet; the
  browser transport will call these same handlers' core operations when its pages land.

### PR 3 implementation decisions (2026-09-11)

- `company_settings` (migration 0013) is a singleton row (`id = 1`). `app/core/company.py` is the
  one resolver: environment values plus fixed defaults at revision 0 until the first save, then
  database values, including explicit NULLs for cleared optional fields.
- The first save materializes the row with `INSERT … ON CONFLICT DO NOTHING` at revision 0, then
  locks it and checks `expected_revision`; a racing first save therefore loses with
  `409 company_changed` instead of overwriting. Every successful save bumps the revision, even a
  no-op resubmission.
- `GET /v1/company` is readable by every teammate (the iOS Settings screen shows support email
  and defaults); `PATCH` is owner/admin. `/v1/auth/config` and `/v1/me` now read the resolver;
  their shapes are unchanged.
- Every portal page, including error pages for paths no route matches, shows the effective
  company: the boundary middleware resolves it once per request (static assets excepted) and the
  templates fall back to the environment only if the database is unreachable.
- A stale `expected_revision` against an unsaved deployment is refused before anything is
  written, so the deployment keeps following the environment at revision 0.
- Company defaults are not applied by the `/v1/events` API; they feed the portal's new-event
  form (PR 7). Existing iOS event creation is unchanged.

### PR 4 implementation decisions (2026-09-11)

- `/admin/company` is the first management page. It submits the whole form each time with the
  revision the admin saw; the API and the page call one shared `core.company.save`, so the
  409 conflict, validation, and activity recording are identical on both transports. The
  conflict page keeps the admin's entries and shows the colleague's current values; saving again
  replaces them deliberately.
- The masthead gains a navigation strip (Home, Company) rendered only for a management session.
- Staleness is reported before validation on both transports, and a 422 re-render keeps the
  revision the admin submitted, so a form that is both out of date and mistyped shows the
  conflict when corrected instead of overwriting a colleague. The saved flash names the revision
  it saved and shows only when it matches. A small local script warns before leaving a form
  with unsaved edits, and a form re-rendered after a conflict or a validation error counts as
  unsaved from the start; without JavaScript the form still works.
- iOS reads `GET /v1/company` on sign-in, on returning to the foreground (with the existing `/me`
  refresh), and when Settings opens, and keeps the last copy in a local cache for offline use.
  Settings shows the company name, a mailto support link when set, and prefers the company's
  privacy link over the public sign-in config. The saved company name also replaces the `/me`
  `org_name` in the Events header. The sign-in screen (pre-auth) keeps reading `/v1/auth/config`.
- No iOS write path exists: company details are edited in the portal only.

### PR 5 implementation decisions (2026-09-11)

- Team rules moved into `app/core/users.py` (`create_user`, `update_user`, `UserError`), which
  both `/v1/users` and the portal Team page call. The API maps `UserError` to its status and
  detail; the page renders it as a page error.
- `POST /v1/users` pre-creates with the same per-email advisory lock as sign-in, so a race with
  the person's own first sign-in yields one account either way. A pre-created name survives
  email-code and SSO sign-in (SSO fills a name only when none is set).
- `User.auth_generation` (migration 0014, default 0). Access tokens carry `gen`; a token without
  the claim means 0, so no one is signed out by the upgrade. Removing access and account-wide
  logout increment it under the user lock while revoking refresh tokens and browser sessions;
  restoring access never lowers it. `/v1/auth/refresh` now locks the user row and re-reads the
  refresh token under that lock before minting.
- The Team page uses the label **Remove access**. Removal and ownership transfer confirm first on
  a page that names the teammate; the confirmation is itself a POST, so no GET performs them.
  The page shows the sign-in/domain policy read-only and says pre-creation is not invite-only.
- Renaming the owner and self-service profile editing stay out of scope; one request cannot
  both transfer ownership and remove access.
- Locked re-reads of a user row use `populate_existing`, so a row already loaded in the session
  (the portal loads the target for its confirmation page) is refreshed to the state that committed
  while the caller waited for the lock. Known limitation: the browser transport holds the actor's
  row lock for the whole request (PR 1) and `update_user` then locks the target, so two portal
  admins changing each other at the same instant, or one admin acting on the same teammate from
  the phone and the browser at once, can deadlock; Postgres aborts one transaction, that request
  sees a 500 error page and nothing is applied, and a retry succeeds. Rare and recoverable;
  revisit if it shows up in activity or logs.
- `update_user` and the portal share one static permission table (`refusal`); the locked
  re-read runs it again, so the confirmation page and the enforcement can never disagree.

### PR 6 implementation decisions (2026-09-11)

- `Event.configuration_revision` (migration 0015, default 1). `app/core/events.py` owns the
  lock-and-check (`lock_event`), the bump, and duplication; every metadata and question writer in
  `/v1/events` goes through it, including legacy callers without a precondition. The 409 body is
  `configuration_changed` with `current_revision`, matching the company contract.
- An empty PATCH changes nothing, moves nothing, and records nothing (the same rule as PR 2).
  Every other successful write moves the revision, even one that sets a field to its current value.
- `POST /v1/events/{id}/duplicate` locks the source at the reviewed `source_revision`, creates
  the event and its active questions in one transaction with new UUIDs and the same keys, clears
  the campaign name unless supplied, and takes consent settings from the server defaults. Retired
  questions, leads, photos, status, attribution, and activity are not copied. The portal form for
  this (PR 7) shows the source event and requires the name and dates to be reviewed.
- `EventOut` gains `configuration_revision` additively; existing iOS builds ignore the key.
- Review additions: duplication honors an optional UUID `Idempotency-Key` through the shared
  `idempotency_key` table (`app/core/idempotency.py`), so a double-submitted portal form or a
  retried POST returns the first event instead of creating a second; the 409 body is declared in
  the OpenAPI schema (`ConfigurationChanged`); question readers order by `(sort_order, key)` so
  the capture form and a duplicate agree when sort orders tie; the model's revision column
  carries a server default matching the migration. A refused duplicate (returned 409) releases
  its idempotency claim so the corrected retry under the same key succeeds; lead ingest now
  uses the same shared idempotency module; the server consent defaults are named once in
  `core/events.py`.

### PR 7 implementation decisions (2026-09-11)

- Event create and metadata update moved into `app/core/events.py` (`create`, `update`,
  `EventInvalid`), which `/v1/events` and the portal both call; the API's error mapping and
  success shapes are unchanged.
- Pages: `/admin/events` (active and archived, with outstanding-review counts linking into the
  event), `/admin/events/new` (prefilled from the company defaults; consent defaults shown
  read-only), `/admin/events/{id}` (overview: totals, by-teammate rollup from the existing stats
  code, current questions read-only, consent read-only), `/admin/events/{id}/settings` (the
  metadata form with the revision precondition, the same conflict pattern as the Company page,
  and archive/restore), and `/admin/events/{id}/duplicate` (shows the source, requires the name
  and dates, clears the campaign name, uses server consent defaults).
- Archive and restore are reversible, so they act on one click with a plain explanation; there
  is no delete. Questions editing is deferred to PR 9 and the overview says so.
- The list and team tables share one `data-table` style that stacks into cards on phones.
- Review follow-ups (2026-09-12): duplication validates its own time zone and date order inside
  `core/events.duplicate`, so neither transport repeats the rules; every `EventInvalid` message
  is a sentence about the form ("The end date cannot be before the start date.") and both
  transports show the same one; the list gets its review counts from one grouped query
  (`review_counts`); create and duplicate carry a one-shot `form_token` through the shared
  idempotency table so a double submit returns the first event; a stale save with a typo in it
  reports the conflict before the typo; the conflict panel marks the values that differ from
  the admin's entries; a signed-out browser asking for any event page is sent to sign-in;
  `lock_event` refreshes the instance it locks (`populate_existing`) so a colleague's write
  between the handler's first read and the lock is still a conflict.

### PR 8 implementation decisions (2026-09-12)

- `PATCH /v1/events/{id}/custom-fields/{field_id}` and `PUT …/custom-fields/order` live in
  `app/core/events.py` (`add_field` with restore, `update_field`, `retire_field`, `reorder_fields`)
  under the event lock and revision; the
  order route is registered before the parameterized field routes. Options may be appended or
  reordered only; multi-select options refuse commas (the iOS encoding); key, type, and scope are
  immutable. A no-op edit moves nothing.
- `GET …/custom-fields?include_retired=true` is owner/admin only; the default response and
  `EventDetail.custom_fields` are unchanged. `CustomFieldOut` gains `deleted_at` additively.
- Lead PATCH accepts explicitly supplied retired same-event answers and leaves omitted ones
  alone; the active set is still replaced wholesale. Clearing review with missing required answers
  saves the other edits and returns `needs_review: true` instead of `422`; the two contract tests
  that pinned the old behavior were updated deliberately.

### PR 9 implementation decisions (2026-09-12)

- `/admin/events/{id}/questions` edits each active question inline (label, options, required),
  reorders with Move up / Move down (each a POST that saves the complete order under the event
  revision), retires, and restores; the add form derives the key with the same slug rule as the
  iPhone (`core.events.slug` mirrors `CustomFieldKey.slug`; both sides assert the same
  `SLUG_EXAMPLES` table, NFD folding plus case folding so ß becomes ss). The page calls the
  shared `add_field`, `update_field`, `retire_field`, and `reorder_fields` from PR 8.
- The preview is a labelled static rendering of labels, controls, order, and required markers,
  not a live iPhone. Every mutation checks the event revision; a conflict re-renders the current
  list and says nothing was saved.
- FORM-1's "active/retired filter" is delivered as two always-present sections, Active questions
  and Retired, rather than a filter control: the lists are short (at most a few dozen questions
  per event), both are useful at once when deciding whether to add or restore, and a filter
  would hide the restore action behind a click.
- Restore by id is a core operation (`restore_field`, beside `retire_field`), so the portal's
  Restore button is one call like the other actions; `next_sort_order` lives in core with it.
  Question error messages are sentences about the form and name the derived key, and both
  transports show the same ones.
- iOS: no code changed. The ScanmeKit checks prove only that `EventDetail` decodes with and
  without `deleted_at`, that option order survives the cache round trip, and that the slug
  table agrees with the portal. The FORM-2 hold-until-next-capture behavior (the capture model
  snapshots `questions.fields` in `CaptureView.swift`; `EventQuestionsModel` refreshes from the
  server on open) was verified by reading the code, not by an automated test.
- Review follow-ups (2026-09-12): every action locks the event under the submitted revision
  before anything else, so a stale "Move up" on a question that a colleague retired, or that is
  now first, shows the conflict instead of a 404 or a "Saved"; a move that changes nothing
  redirects without a flash; a new or restored question is appended after the highest existing
  sort order (phones leave gaps); an add whose key matches a retired question restores it and the
  flash says so; a refused edit re-fills its own row, not the Add form, and the Add form warns
  about unsaved entries; options typed for a non-choice type are ignored; legacy select rows
  without options render.

### PR 10 implementation decisions (2026-09-12)

- Lead correction, deletion, and listing live in `app/core/leads.py` and export generation in
  `app/core/export.py`; `/v1/leads`, `/v1/events/{id}/export`, and the portal call the same
  `correct`, `remove`, `list_page`, `export_counts`, and `generate_export`. `correct` locks
  the row (`populate_existing`, so a handler's earlier read cannot mask a colleague's write),
  compares `expected_updated_at` at full precision when the caller sends one, applies the change,
  and calls `touch`, which flushes, re-reads `updated_at`, and sets it to `max(now, current + 1µs)`.
  The worker's writebacks (`_apply_result`, `_finalize`) call `touch` too. Phones omit the
  precondition and keep last-writer behavior. Column widths are enforced in core so a long value
  is a `422`/form error on both transports, never a database error.
- `/admin/events/{id}/leads`: filters (review state, capturer, hot, source, capture-date range in
  the event's zone, primary/duplicates, page size) are query parameters because they name no
  attendee; the search term is POSTed to `…/leads/search`, stored per event in
  `web_session.filters` (migration 0016, bounded to 200 characters), and rendered back into the
  form. Paging is keyset on `(captured_at desc, id desc)` with an opaque cursor; 50 rows by
  default, 100 at most; the counts (matching, total primary, refreshed time) come from the same
  filter in the same transaction as the rows. A bad cursor or date is a form error that still
  renders the first page.
- `/admin/leads/{id}`: one form for contact fields, flags, and the active questions, typed like
  the phone stores them (number, yes/no, single choice, multiple choice as a checkbox group);
  retired answers are read-only in their own section. The handler sends only the core fields
  whose value differs from the row (a blanked field is an explicit clear) and the complete active
  answer set. A stale save re-renders with the current values marked and the entries kept; the
  re-rendered form carries the current `updated_at` so the retry can succeed. Refusal pages are
  raised out of the transaction (`Refused`) so nothing partial commits; a refused answer keeps
  every other typed answer on the page. This form may hold 512 entries and a 16 KiB body
  (`checked_form(multi=True)`); a save over either limit is refused (422 or 413) and nothing is
  written, and an event's 40 active questions with realistic answers stay well under both.
  Every other form keeps the 12-field cap. Only lead-scope questions are shown and replaced; event-scope answers
  are left alone by both transports unless supplied explicitly.
- Deletion confirms on a POST-rendered page naming the lead and reuses the API's delete
  operation and photo fence. The original photo downloads through the same bounded storage
  reader as `/v1/leads/{id}/image`, as an attachment with no-store and nosniff, and a missing
  original, a deleted object, an oversized object, and a storage failure each have their own
  page and status.
- `/admin/events/{id}/export` shows total primary leads, CSV rows (leads with an email), email-less
  exclusions, duplicates, and outstanding review with their refresh time, says "Export entire
  event", and POSTs a format. The file bytes are those of `/v1/events/{id}/export`; both carry
  `X-Export-Rows`, `X-Export-Leads`, and `X-Export-Generated-At`, and the activity row records the
  same counts. The JSON body is serialized once in core (the form Starlette would emit) and both
  transports return that byte stream. Rows and counts are derived from one lead query, so they
  agree by construction; answers are loaded in a second query for the same lead ids. Search terms
  are matched literally (`%` and `_` are escaped); capture-date filters and cursors are bounded to
  1970–2100 so no input reaches the database as an out-of-range timestamp.
- Not in this PR: inline photo rendering, bulk deletion, a Leads tab in the top navigation (the
  page is reached from the event overview and its breadcrumb), and per-column sorting.

### PR 11 implementation decisions (2026-09-12)

- `capture_image` gains `byte_size`, `size_checked_at`, `last_error` (200 characters, class name
  plus provider code, never the message), and `error_at` (migration 0017). The worker's
  `sweep_storage_measurements` runs every 10 minutes: it registers legacy attachments that
  predate the registry (bounded, no deletion schedule), picks 50 unmeasured-then-stalest keys,
  HEADs each outside any transaction, and records the size, an absence (size 0 flagged
  `not_found`), or a failure that keeps the previous size and time as a stale measurement.
  Measurements older than 7 days are refreshed; a key whose measurement failed waits an hour
  before it is picked again, so failing keys cannot starve the batch; each HEAD is bounded (45 s,
  with connect/read timeouts on the storage client) so a hanging provider is recorded as a
  failure; the run may still be cancelled at the worker job timeout, and the timeouts already
  recorded stay visible. Deletion failures in the existing sweep are
  recorded on the same row, so the page's "Last storage failure" covers both.
- `/admin/storage` (a top-level nav item) reports company totals with each object key counted
  once (attached photos, abandoned uploads, pending deletion, shared objects, missing from
  storage, unmeasured, last successful measurement, last storage failure) and a per-event table of attached photos,
  duplicate-record photos, and pending deletions with known bytes. Unknown is shown as Unknown;
  a bucket with unmeasured objects shows its known bytes plus the unmeasured count, never a
  false total. Shared keys are flagged per event and the page says the columns are not additive.
- No cost estimate, no quota, no bucket scans, no object keys or credentials on the page, and
  no "measure now" button: the worker's schedule is the refresh, and the page shows the last
  successful per-object measurement (not the last run). Cleanup (STORE-2) is PR 12 and the page
  says so.

### PR 12 implementation decisions (2026-09-12)

- `photo_cleanup` (migration 0018) is the operation: event, requester, server cutoff, event
  revision, sha256 digest of the sorted eligible object keys, state (`previewed`, `pending`,
  `deleting`, `retrying`, `complete`), counts (eligible, known bytes, unknown, skipped by reason,
  detached, deleted, pending), sanitized last error. `capture_image` gains `cleanup_id` and
  `detached_at`: the fence. `lock_image` refuses a fenced key, so no ingest can attach it again,
  and `extract_vision` checks the lead still references its object before fetching; a job for a
  detached photo ends `failed: photo_detached` without touching the lead.
- Eligibility (`core.photo_cleanup.eligible`) is one function used by preview and confirmation
  with the stored cutoff applied to server-recorded times (`lead.created_at`,
  `capture_image.created_at`), never the phone's capture time. A photo is eligible when every
  referencing lead is in the event, recorded at or before the cutoff, not flagged for review,
  and has no extraction job outside `done`. Skips are counted by reason (review, extraction
  pending, shared outside the event, shared with an ineligible lead, after cutoff, already
  scheduled). An empty set records no operation and shows "No eligible photos".
- Confirmation rechecks actor role, that the preview is unexpired (10 minutes), the event
  revision (`lock_event`), archived status, the typed event name, and the digest, then locks
  leads by id and registry rows by key (the order individual deletion and attachment use),
  detaches the references, advances each lead's `updated_at` through `touch`, sets
  `cleanup_id`/`detached_at`, and schedules `delete_after = max(now, upload_expires_at + 5 min)`.
  Any change is `409 cleanup_changed` with a sentence saying what moved; confirming a confirmed
  operation again is a no-op. Activity records `photo_cleanup.previewed`, `.confirmed`, and
  `.completed` (the last by the worker, actor none) with counts only.
- The existing deletion sweep does the removal: it still claims only unreferenced, due rows,
  waits out the signed-PUT window, keeps network calls outside transactions, and now updates the
  operation after each confirmed deletion (`refresh`) or failure (`note_failure`). Complete is
  claimed only when every selected object is deleted; a failure shows as retrying with its reason.
- `/admin/events/{id}/cleanup` (linked from the Storage page for archived events) shows the
  preview, the confirmation form (typed event name + Remove photos), and the operation history.
- Review follow-ups (2026-09-12): a legacy attachment with no registry row gets one at
  confirmation, so it is fenced, scheduled, deleted, and counted like every other selected
  object, and complete is never claimed while it is outstanding; the eligibility recheck runs
  a second time after the lead and registry locks are held, so a lead re-flagged or a job
  re-queued in the round trip between the first recheck and the locks is `cleanup_changed`;
  `detached_at` is a fence in its own right, so the fence survives even if an operation row is
  ever removed; the worker's writeback (`_apply_result`) checks under the lead lock that the
  lead still references the job's object and otherwise fails the job as `photo_detached` without
  writing; a restored event is named as such before the revision check; a typo in the typed name
  keeps the preview's form on the page instead of discarding the operation; the activity row
  counts detached objects and detached leads separately. The `/v1/storage/cleanups` endpoints
  listed in §11 are not shipped: the portal is the only client, both steps go through
  `core.photo_cleanup`, and an API can wrap the same functions when a client for it exists.

### PR 13 implementation decisions (2026-09-12)

- `ADMIN_PORTAL_ENABLED` defaults to `true`; `false` still returns 404 for every `/admin` path. The
  Render blueprint prompts for `ADMIN_BASE_URL` and the `WEB_OIDC_*` browser client; the existing
  production boot check refuses a non-HTTPS origin or a missing browser sign-in method with the
  portal on, so a hosted deployment upgrading from a release without the portal must add those
  settings or turn the portal off first (documented in self-hosting.md, "Upgrading from a
  release without the portal"). A test pins the default.
- Events is the landing page: `/admin/` renders the events list in place (so bookmarks, the
  sign-in redirect, and the session probes the tests use all land on one page); the Home page is
  gone; the masthead carries the signed-in name, role, and a Sign out form on every page (every
  page derives the session-bound CSRF token), and gains Activity.
- `/admin/activity` lists `admin_activity` newest first with cursor paging (50, at most 100),
  actor display names, plain-language action labels, the record by name with a link while it
  still exists (an event, a lead, a teammate on the Team page, or a question on its event's
  Questions page), changed field names, and counts. It shows nothing else, by construction of
  the table.
- Not done here, recorded honestly: the §12 load measurement (100 events, 100 users, 10,000
  leads, 10 concurrent admins) and the install on a disposable Render deployment need the
  deployment inputs the owner holds (identity-provider client, bucket, workspace); they are release
  checks, not blockers for this stack. Inline photo rendering and drag-and-drop stay out.

The review record below applies to the specification. It is not an independent review of
this implementation or evidence that the remaining portal workflows have been built.

Backend migrations and additive contracts land before updated mobile features and portal enablement.
Old mobile builds must continue capturing and syncing throughout rollout. First validate against
a disposable deployment and synthetic users. Enable the portal only after its browser callback
is registered and the acceptance checks pass. Disable the portal flag to withdraw the web UI;
leave additive tables and native contracts intact. Do not use a schema downgrade as routine
rollback after settings or deletion operations have been written. Photo deletion cannot be
undone by rolling application code back.

The remaining deployment-specific input is the web identity registration. The literal request
to its operator is: "Register scanme's browser OIDC client with the exact HTTPS callback
`https://<your-scanme-host>/admin/auth/oidc/callback`, restrict it to the intended company users,
and provide the issuer, client ID, and any required client credential through deployment secrets."
An OTP-only deployment needs no OIDC registration. This is a rollout prerequisite, not a request
to send credentials into this specification or a blocker on writing it.

Defaults chosen: one company per deployment; owners/admins manage company settings and cleanup;
deactivation is user removal; existing domain-based autojoin remains; five custom question types;
predefined event metadata; no logo/theme upload; active/archived lifecycle; explicit photo-only
cleanup; fixed per-event exports; server-rendered portal. These are proposed product decisions
grounded in current scanme behavior, not claims of additional user approval.

The specification was written from a planner's perspective and reviewed from architect, BDFL,
and red-team perspectives. The planner assembles the deliverable; architect and BDFL provide
independent reviews; fresh-context adversarial review challenges technical recommendations
and the completed document. Runtime testing is planned here, not reported as completed.

### Review dispositions

| Perspective | Disposition and changes |
|---|---|
| Planner | Consolidated the request into seven workflows, dependency-ordered PRs, and 20 acceptance scenarios; kept implementation and deployment outside this documentation change |
| Architect | Required explicit browser identity/session boundaries, shared domain logic, old/mobile question compatibility, effective company settings, durable photo cleanup, and conditional-write tests; final review returned zero required changes, with fresh refresh-token reads and precise multi-select validation incorporated |
| Architect's adversarial challenge | Added browser-bound callbacks, locked session issuance, private HTML no-store, signed-PUT expiry protection, and fences across every worker completion/retry path |
| BDFL | Approved each of the nine mechanisms: portal, accounts, company, events, forms, storage, leads/exports, browser auth, activity/concurrency; final verdict APPROVE after the storage flag clarification and subsequent fixes |
| Final fresh-context red team | Initially found three contract gaps: native token revival after reactivation, queued review-clear rejection after question changes, and unchanged parent timestamps after answer-only edits; all three corrected and re-reviewed with final verdict to ship the specification |

Concrete cuts from review: logo/theme assets, multi-company tenancy, arbitrary event metadata,
conditional/core-field form customization, historical form snapshots, a separate invitation
credential, editable consent defaults, hard event deletion, scheduled retention, configurable/
cross-event exports, server export archives, and a separate frontend service. The initial BDFL
read overstated retired-field initial-ingest rejection; source verification corrected it to the
actual queued-PATCH gap before the final review. Storage eligibility was clarified to mean no
current review flag, rather than human verification.

These reviews evaluated a proposed specification against source code. They did not run the
future portal, certify deployment security, or measure its performance.

### External references checked on 2026-09-07

- [FastAPI template integration](https://fastapi.tiangolo.com/advanced/templates/) documents
  Jinja2 integration and static assets; it supports the proposed rendering approach. The choice
  to use it here is an architectural judgment based on this repository's existing FastAPI server.
- [Starlette session middleware](https://starlette.dev/middleware/#sessionmiddleware) uses signed
  cookie-contained session data. That default alone does not provide this spec's opaque,
  centrally revocable browser sessions.
- [OWASP session management](https://cheatsheetseries.owasp.org/cheatsheets/Session_Management_Cheat_Sheet.html)
  supports opaque session identifiers, cookie protections, expiry, and server-side invalidation.
  The 30-minute/12-hour values above are proposed scanme defaults, not a claim of mandated values.
- [OWASP CSRF prevention](https://cheatsheetseries.owasp.org/cheatsheets/Cross-Site_Request_Forgery_Prevention_Cheat_Sheet.html)
  informs the per-session token and request-origin checks for browser mutations.
- [OAuth security best current practice, RFC 9700](https://www.rfc-editor.org/rfc/rfc9700.html)
  informs authorization-code/PKCE, redirect validation, and protection of browser authorization
  responses. Native and web identity settings must remain explicit and separate in code.

Resolve and audit compatible dependency versions during implementation; this specification does
not prescribe an unrelated upgrade of the backend's current lockfile.

### PR 14 implementation decisions (2026-09-12)

- A repeat code request inside the resend window sends nothing new. The browser that asked for
  the code is sent back to enter it: the sign-in page moves the encrypted proof id into the
  rotated transaction (never for an SSO transaction), so "start again" and reloads keep it, and
  the start form accepts a transaction already on the code step so a double submit cannot
  orphan the code. Any other browser sees the wait message and gets no path to the code; the
  proof id stays a capability of the requesting browser, not a lookup by address.
- `make otp` prints only the newest console code, with the address and UTC time, and exits 1
  with guidance when the api log has none. The eight-line tail let a stale code be typed.
