# API reference

The backend serves a JSON API under `/v1`. Every endpoint needs a bearer access token, except
the auth endpoints and `/health`.

The base URL is your deployment's origin, for example `https://scanme.example.com`. When the API
runs, it serves interactive Swagger docs at `/docs`.

## Auth

Two passwordless methods, both optional per deployment: an email one-time code, and single sign-on
through any OpenID Connect provider. Both return a short-lived access token + a revocable refresh
token (store both; send `Authorization: Bearer <access>` on every other call).

| Method | Path | Body | Notes |
|---|---|---|---|
| `GET`  | `/v1/auth/config` | — | Public. `{org_name, privacy_policy_url, email_otp, dev_bypass, oidc}`: which sign-in methods this deployment offers. The app renders its sign-in screen from this. |
| `POST` | `/v1/auth/email/start` | `{email}` | Sends a one-time code (gated by `ALLOWED_EMAIL_DOMAINS`). 404 when `EMAIL_PROVIDER=disabled`. 503 `{"detail": "could not send the sign-in code; try again later, or ask your administrator to check the mail server settings"}` when the mail server cannot be reached or refuses the message (for example, the api does not trust its TLS certificate). Then no code is stored, and a retry for the address is not refused with 429. |
| `POST` | `/v1/auth/email/verify` | `{auth_request_id, code, device_id?}` | → `{access_token, refresh_token, …}` |
| `POST` | `/v1/auth/dev` | `{email, device_id?}` | Local development only (`AUTH_DEV_BYPASS` in a development/test environment): signs the email in with no code. 404 otherwise and absent from the OpenAPI schema. |
| `POST` | `/v1/auth/oidc` | `{code, code_verifier, device_id?}` | Finishes an OIDC authorization-code + PKCE flow started from the `oidc` block of `/v1/auth/config`. The server exchanges the code, checks the id_token, reads `/userinfo`, and issues the same tokens as the email path. 404 when SSO is not configured, 503 when the identity provider is unreachable, 401 on a rejected code or token, 403 when the email domain is not allowed, 409 when the email belongs to a user linked to a different SSO identity. |
| `POST` | `/v1/auth/refresh` | `{refresh_token}` | Mints a new access token. The refresh token is stable until it expires or is revoked (no per-use rotation). |
| `POST` | `/v1/auth/logout` | `{refresh_token?, all_devices?}` | Revokes tokens. |
| `GET`  | `/v1/me` | — | Current user + role + `org_name`. |

The first user to authenticate becomes `owner`; everyone else is `member` (an owner can promote to
`admin`). Role gates write/admin actions below.

The [management portal](portal-auth.md) uses separate opaque cookies
under `/admin`. Those cookies never authorize `/v1`. Account-wide logout and deactivation also
revoke browser sessions. Native authentication response shapes remain unchanged.

**Shared lead list.** Every authenticated user sees and can edit every lead in every event.
`PATCH /v1/leads/{id}` is a field-level merge: only the fields present in the body change, and an
explicit `null` clears a field. A client that sends only the fields it changed never clobbers another rep's edits to other
fields; two reps editing the same field is last write wins. `custom_values` counts as one field:
sending it replaces the whole set. The iOS app sends only the fields that the rep changed. Each lead carries `captured_by` /
`captured_by_name` and `updated_by` / `updated_by_name` / `updated_at` so the app can show who
did what. Deleting a lead stays with its capturer and admins.

## Company

| Method | Path | Auth | Notes |
|---|---|---|---|
| `GET` | `/v1/company` | any user | Effective company settings: `display_name`, `privacy_policy_url`, `support_email`, `default_timezone`, `default_leaderboard_enabled`, `revision`, `updated_at`. `revision: 0` means nothing has been saved yet and the values come from `ORGANIZATION_NAME` / `PRIVACY_POLICY_URL` plus defaults (UTC, leaderboard on). |
| `PATCH` | `/v1/company` | admin/owner | Body: `expected_revision` (required) plus any of the fields above. Only submitted fields change; an explicit `null` clears `privacy_policy_url` or `support_email`. The first save stores every effective value and becomes revision 1; afterwards the database wins over the environment. A stale `expected_revision` returns `409 {"detail": "company_changed", "current_revision": n}` and changes nothing. `display_name` 1–200 chars; `privacy_policy_url` https, ≤2048 chars; `default_timezone` a valid IANA zone. |

`/v1/auth/config`, `/v1/me`, and the portal pages read the same effective values, so a saved name
or privacy link shows everywhere on the next request. Event defaults feed the portal's new-event
form only; they never rewrite existing events, leads, or consent records.

## Users (team management)

| Method | Path | Auth | Notes |
|---|---|---|---|
| `GET`  | `/v1/users` | admin/owner | Every teammate with role and `disabled_at`. |
| `POST` | `/v1/users` | admin/owner | `{email, full_name?, role?: "member"\|"admin"}` → `201`. Pre-creates a teammate with a name and role ahead of their first sign-in. Mints no credentials and sends nothing; the person still signs in through SSO or an email code, and the existing domain policy applies (`403`). An existing address, active or disabled, is `409 {"detail": "user_exists", "user_id": …}` and is never reactivated. `role: "owner"` is `422`. |
| `PATCH`| `/v1/users/{id}` | admin/owner | `{role?: "admin"\|"member"\|"owner", disabled?: bool, full_name?: string}`. Admins manage members and admins; only the owner may change the owner. `role: "owner"` transfers ownership and makes the previous owner an admin. `full_name` renames a non-owner teammate (1–200 characters). Removing access (`disabled: true`) revokes the user's refresh tokens and browser sessions and ends every access token already issued; restoring access does not bring them back. You cannot change yourself (400); the owner cannot be demoted, deactivated, or renamed here (400); one request cannot both transfer ownership and remove access (400). |

Authorization is read from the database on every request, so a role change or a deactivation
applies to the very next call. A deactivated user gets `401 {"detail": "account_disabled"}` on
every endpoint, including `/v1/auth/refresh`, which is how the app tells "removed" from "signed out".

Access tokens carry the account's `gen` (auth generation). Removing access and signing out of all
devices increment it, so a token minted earlier is refused with `401` on its next request even after
access is restored. A token issued before this field existed has no claim and counts as generation 0.

## Events

`starts_at` and optional `ends_at` are **calendar dates** (`YYYY-MM-DD`), despite their historical
names. A null/omitted end is a single-day event; a supplied end is inclusive and cannot precede
the start. `timezone` is still required for event-local reporting. Legacy timezone-aware timestamp
inputs are accepted and converted to dates in the event's zone; responses always contain dates.
Migration `0009` converts existing instants using each event's own zone and removes equal end dates.
It intentionally discards time-of-day; downgrading cannot recover those old times.

Every event carries a `configuration_revision` that moves on each metadata or question write.
`PATCH /v1/events/{id}` and `POST /v1/events/{id}/custom-fields` accept an optional
`expected_revision` in the body; `DELETE …/custom-fields/{field_id}` accepts it as a query
parameter. A mismatch is `409 {"detail": "configuration_changed", "current_revision": n}` and
changes nothing. Callers that omit it (the current iOS app) keep working; their writes still move
the revision, so an open portal form notices.

| Method | Path | Auth | Notes |
|---|---|---|---|
| `PATCH` | `/v1/events/{id}/custom-fields/{field_id}` | admin/owner | `{label?, required?, options?, expected_revision?}`. Key, type, and scope are immutable; options may be appended or reordered, never removed or renamed (multi-select options cannot contain commas). |
| `PUT` | `/v1/events/{id}/custom-fields/order` | admin/owner | `{expected_revision, field_ids}`: the complete order of active questions, saved atomically. |
| `GET` | `/v1/events/{id}/custom-fields?include_retired=true` | admin/owner | Also returns retired questions with `deleted_at`. Without the flag (any user) the response is unchanged. |
| `POST` | `/v1/events/{id}/duplicate` | admin/owner | `{source_revision, name, starts_at, ends_at?, timezone?, campaign_name?}` → `201` with the new event and its questions. Copies location, description, time zone, leaderboard switch, and active questions (new IDs, same keys). Does not copy leads, photos, retired questions, status, capture attribution, or the campaign name; consent settings are the server defaults. All-or-nothing; a stale `source_revision` is `409 configuration_changed`. Send a UUID `Idempotency-Key` header to make a retry or double submit return the first result instead of a second event (same key with a different body is `422`). |

Both create and edit accept optional `description` (up to 4,000 characters) and `campaign_name`
(up to 200). PATCH omission preserves a field; explicit null clears the end date, location,
description, or campaign name. Deploy the updated backend/migrations before the updated client.

With Marketo on, an event whose Marketo program has passed a Check takes its campaign from the
program: every event response and the JSON export give the program's name as `campaign_name`.
Until a Check passes for the program, and whenever `MARKETO_PROVIDER=disabled`, the stored text
is the campaign. While the program names the campaign, a PATCH `campaign_name` equal to it
changes nothing, and any other value is `422` "The campaign comes from the Marketo program."

| Method | Path | Auth | Notes |
|---|---|---|---|
| `GET`  | `/v1/events` | bearer | List events, newest first. `?status=active` or `?status=archived`. |
| `PATCH`| `/v1/events/{id}` | admin/owner | Edit name, dates, timezone, location, description, campaign name, `leaderboard_enabled`, `auto_enrich`; `status: "archived"` moves the event to Past. Archiving does not block lead sync: leads captured offline before the archive still land. Consent settings: `consent_mode` (`event_default` or `attendee_opt_in`) and `consent_notice_ids` (the complete ordered list; the first notice is the default region). An omitted setting stays. A retired or unknown notice is `422`, and nothing in the request changes. An `attendee_opt_in` event needs at least one active notice (`422` otherwise), and the last active notice of such an event cannot be retired. These settings never change the consent evidence of a lead. |
| `DELETE`| `/v1/events/{id}/custom-fields/{fid}` | admin/owner | Soft-delete a custom field: it leaves the capture form; queued phone edits that still supply its answer are accepted, and leads captured offline before the deletion still sync with their value; existing values and the export column stay. |
| `POST` | `/v1/events` | admin/owner | Create (`name`, `timezone`, `starts_at`, optional `ends_at`/`location`/`description`/`campaign_name`/`leaderboard_enabled`/`auto_enrich`). Every event response includes `auto_enrich` (default `false`): with it on, and a provider configured, new leads captured without an email get a server email lookup ([below](#email-lookup)). |
| `GET`  | `/v1/events/{id}` | bearer | Detail incl. custom-field defs, `consent_mode`, and `consent_notices`: the unretired notices of the event in display order, each with `id`, `region_key`, `title`, `body`, `agree_label`, `privacy_url`, `version`, and `privacy_notice_version`. Notices are immutable, so a phone can cache them by `id`. Every event response includes `consent_mode`. |
| `GET`  | `/v1/events/{id}/custom-fields` | bearer | List custom-field defs. |
| `POST` | `/v1/events/{id}/custom-fields` | admin/owner | Add a custom field. |

## Leads

| Method | Path | Auth | Notes |
|---|---|---|---|
| `POST` | `/v1/events/{id}/leads` | bearer + `Idempotency-Key` | **Ingest** (idempotent on `client_uuid`, deduped on `(event, lower(email))`). Accepts manual fields, `image_object_key`, QR payload, custom values, consent. |
| `POST` | `/v1/events/{id}/leads:batch` | bearer | Batch ingest (offline flush; per-item `client_uuid` is the key). |
| `GET`  | `/v1/events/{id}/leads` | bearer | List primary leads; duplicates are left out, as in stats and export (filter `?needs_review=true`). |
| `GET`  | `/v1/leads/{id}` | bearer | Detail incl. extraction state + confidence. |
| `PATCH`| `/v1/leads/{id}` | bearer (any member) | Field-level edit of fields/notes/hot/custom; explicit `null` clears; sets `updated_by`. Optional `expected_updated_at` (the `updated_at` last read, full precision): a mismatch is `409 {"detail": "lead_changed", "current_updated_at": …}` and nothing changes. Every material change, answer-only edits and worker writebacks included, moves `updated_at` to a strictly later instant. Text fields keep their column widths (`422` past them). Optional `consent` records a later decision; see [Consent](#consent). A `PATCH` is one transaction: a refused field change (`422`, or `409` email taken) records no decision, a decline included, so send `consent` in its own `PATCH` before the other changed fields. |
| `DELETE`| `/v1/leads/{id}` | capturer or admin/owner | Delete. |
| `GET`  | `/v1/leads/{id}/extraction` | bearer | Poll async extraction status. |

Leaderboard inputs (notes, hot flag, custom values) are team-editable; scoring trusts the team.

### Consent

Lead create and `PATCH` accept an optional `consent` object:
`{decision, notice_id, decided_at, origin}`.

- `decision` is `pending` (the rep tapped "Ask later"), `granted`, or `declined`.
- `notice_id` is the notice that the attendee saw. `decided_at` is the device time of the decision.
  Send both with every decision, "Ask later" included.
- `origin` is `capture_screen` or `later_screen`. The server stores it as the method
  `attendee_screen` or `attendee_screen_later`. A decision taken after capture stays
  `later_screen`, also when it travels in the first `POST`.

The server records the authenticated user as `consent_decided_by` and its own time as
`consent_recorded_at`. Missing or unknown evidence never rejects a request. A grant without an
existing notice or a decision time is stored as `pending`. A decline is always stored. Both carry
the warning `consent_evidence_incomplete`. Any existing notice is accepted, also a retired or
unassigned one, because an offline phone can still show it. On create, `consent` decides the
lead's consent, and `opted_in` is ignored.

A decision after a decline is `409 {"detail": "consent_declined", "lead": {…}}`. The lead is the
current server state, and nothing else in the request is applied. The decline is terminal: adopt
the server state and drop the local consent change. Send the other field changes again without
`consent`. A repeated decision returns `200` and changes nothing. After a grant, a different grant
or `pending` also returns `200` and keeps the first evidence.

If business dedup returns an existing lead (the same email in the event), a decline in the new
capture is stored on that lead with the method `duplicate_capture_declined`. A grant in it never
changes that lead. A photo duplicate keeps its own row and its own decision.

Leads gain these fields. Clients that do not know them can ignore them.

| Field | Meaning |
|---|---|
| `consent_decision` | `not_asked`, `pending`, `granted`, or `declined`. A legacy `explicit_toggle` row reads as `granted`. |
| `consent_notice_id`, `consent_decided_at`, `consent_recorded_at`, `consent_decided_by` | The stored evidence. `consent_decided_at` is the device time. |
| `warnings` | A list of `{code, as_of}`. `prior_decline`: another retained lead with the same email (in any event) is declined. `as_of` is the latest of those decisions. If those leads are deleted, the warning goes away, because scanme keeps no suppression list. `consent_evidence_incomplete`: see above. `as_of` is the server time of the decision. |

A capture body without `consent` gives the same idempotency hash as before this field existed.
As a result, a capture that an older server stored still replays after an upgrade.

**Marketo pipeline fields (additive).** Every lead body (detail, list, ingest, PATCH) carries:

| Field | Value |
|---|---|
| `marketo_state` | `held`, `queued`, `running`, `synced`, `failed`, or `dry_run`; `null` when the lead has no Marketo sync row (its event was never enabled, or the lead was a duplicate before its event was enabled; a lead that becomes a duplicate later stays `held` with hold reason `duplicate`) |
| `marketo_hold_reason` | Why a `held` lead waits, for example `review`, `consent_declined`, `marketo_suppressed`, `connection_changed`; otherwise `null` |
| `marketo_last_attempt_at` | When scanme last tried to send the lead, or `null` |
| `pipeline_updated_at` | When the state or the hold last changed. Merge the pipeline fields by this value, not by `updated_at`: they change without a lead edit |
| `warnings` | The same list as in [Consent](#consent), with one more code. `marketo_suppressed`: Marketo reported the person as unsubscribed or suspended, as of `as_of` (the last attempt). Shown only while the event's Marketo push is on |

`synced` means Marketo accepted the lead and reports the person at or past the program status
under the current connection and settings. It does not mean the person is mailable now, or
that edits after the last send reached Marketo. Old clients can ignore these fields. Marketo
settings, Check, Retry, and the preview are portal-only (`/admin/events/{id}/marketo`).

Queued edits and retired questions: `PATCH /v1/leads/{id}` accepts custom values for known
same-event questions, including retired ones when supplied explicitly; omitted retired answers
stay; the active set is replaced as before, so a body that names only retired questions clears
every active answer (send the full active set with each edit); unknown or cross-event ids are
`422`. Clearing
`needs_review` while current required answers are missing saves the other edits and returns the
lead with `needs_review: true` instead of `422`, so an admin's question change never turns a
queued phone edit into a permanent sync error.

### Email lookup

**`enrichment` (additive).** Every lead body (detail, list, ingest, PATCH) carries `enrichment`:
`null` when the lead never had a lookup, else the lookup that wrote the lead's email, or the
latest one. A lead captured without an email on an `auto_enrich` event gets its lookup in the
ingest transaction (a photo lead, once extraction finds no email), so the response already says
`queued`. The server does the lookup; poll the lead until the state is final.

| Field | Value |
|---|---|
| `state` | `queued`, `running`, or final: `done` (a result; see `written`), `no_change` (nothing was written; `reason` says why), `not_found`, `failed`, or `skipped` (nothing was sent) |
| `decision` | `agreed` (both providers returned the address), `single`, `conflict`, or `none`; `null` before a result |
| `email`, `confidence`, `providers` | The best candidate only, with the providers that returned it. `email` is `null` for a consumer-mail address |
| `reason` | A short code, for example `providers_agree`, `unconfirmed_domain`, `consumer_mail`, `email_in_use`, `rep_edited`, `insufficient_input`, `consent_not_asked`, `daily_cap`, `provider_forbidden` |
| `written` | `true` while the lead's `email` is the address this lookup wrote. Only an agreed address at or above the threshold is written, never over an email a rep entered or cleared, and never one another lead in the event holds (`no_change`, `email_in_use`) |
| `simulated` | `true` when the offline stub provider answered |
| `finished_at` | When the lookup reached its final state, or `null` |

A written email moves `updated_at` and can clear `needs_review` when the email was the only
reason for review; a lookup never sets `needs_review`. A written email is the lead's email like any
other. Candidates that were not written never appear in exports, the Marketo payload, or the
activity history. Old clients can ignore the field.

## Uploads (badge images)

`GET /v1/leads/{id}/image` returns the original capture as a bounded binary response. It requires
the same active account as reading a lead, returns `Cache-Control: no-store`, and does not expose
a signed read URL. `404` means no original remains, `413` means the configured size limit was
exceeded, and `503` means storage is temporarily unavailable. Lead responses include
`has_capture_image`; this records an attachment, not a guarantee that a legacy bucket still has it.

Photo captures require `image_object_key`. Attached originals remain until their leads are deleted, or until an owner or admin removes an archived event's server originals through the portal's previewed, confirmed Remove photos action (leads, answers, and exports stay; see [operations.md](operations.md), "Removing an archived event's photos").
An abandoned upload expires after at least 24 hours; trying to attach an already-cleaned upload
returns `422` with `detail: "capture_image_expired"`. Re-upload the saved original and retry the
capture. That rejected transaction does not consume its idempotency key.

| Method | Path | Auth | Notes |
|---|---|---|---|
| `POST` | `/v1/uploads` | bearer | → presigned PUT URL + `object_key`. Client PUTs the JPEG directly to object storage, then references `object_key` on the lead. |

## Stats & leaderboard

| Method | Path | Auth | Notes |
|---|---|---|---|
| `GET` | `/v1/events/{id}/stats` | bearer | Event totals + event-local hourly buckets + per-teammate rollup. The totals count every primary lead. `leads_over_time` leaves out captures dated more than a day after the read. |
| `GET` | `/v1/events/{id}/stats/me` | bearer | The caller's personal stats (incl. event-local "today"). |
| `GET` | `/v1/events/{id}/leaderboard` | bearer | Quality-weighted standings + `most_leads`/`best_notes`/`most_hot` + your rank. Per-event toggle. |

Score (per rep, per event): `scorable_leads + 2·leads_with_notes + 3·hot_leads + 2·leads_with_custom_fields`.
A lead is *scorable* iff it has an email **or** (name **and** company). See [M2_STATS.md](./M2_STATS.md).

## Export

| Method | Path | Auth | Notes |
|---|---|---|---|
| `GET` | `/v1/events/{id}/export?format=csv\|json` | admin/owner | `csv` → Marketo-template CSV (email-gated rows); `json` → lossless full record of every primary lead. Responses are `Cache-Control: private, no-store` and carry `X-Export-Rows`, `X-Export-Leads`, and `X-Export-Generated-At`; the activity history records the same counts. The portal's export buttons generate the same bytes through the same code. |

The CSV is the zero-connector handoff to your CRM import tooling. See [M4_EXPORT.md](./M4_EXPORT.md)
for the exact column order and folding rules.

The JSON envelope also includes `event_name`, `campaign_name`, and `event_description` for
downstream upload workflows, and the event's `marketo_program_id`, `marketo_program_name`, and
`sfdc_campaign_id`. The program name and the SFDC id are what the last passing Check read; the
SFDC id is null while Marketo has no SFDC campaign linked to the program. With
`MARKETO_PROVIDER=disabled` these three keys are null. These do not initiate
a CRM upload or change the CSV column order. The CSV has no campaign column.

## Event dashboard

| Method | Path | Auth | Notes |
|---|---|---|---|
| `GET` | `/v1/events/{id}/dashboard` | admin/owner | Event totals, per-rep progress with open reviews, event-local day buckets, the 100 newest hot leads, the 10 top companies, the consent breakdown, and answer distributions. Members keep `/stats`. |
| `GET` | `/v1/events/{id}/dashboard/export?format=csv` | admin/owner | The same dashboard as one flat CSV. Never cached. Carries `X-Export-Rows`, `X-Export-Leads`, and `X-Export-Generated-At` (equal to the `computed_at` row). The activity history records `export.dashboard_csv_generated` with counts only. |

Counts cover primary leads that reached the server when the read began, all from one database
snapshot. Captures still waiting on a phone are not included. `days.before_event`, every
`days.days[].count`, and `days.after_event` add up to `total_leads`. Each question's buckets
use `total_leads` as the denominator. The `unanswered` bucket uses the same rule as the
leaderboard's custom-field term, so `false` and `0` are answers. See [DASH-1](MANAGEMENT_PORTAL_SPEC.md#dash-1-event-overview-dashboard-planned)
for the population rules.

The CSV columns are `section,label,value,detail`, one fact per row:

| `section` | `label` | `value` | `detail` |
|---|---|---|---|
| `summary` | `total_leads`, `unique_reps`, `hot_leads`, `leads_with_notes`, `computed_at` | the number (or timestamp) | |
| `rep` | rep display name | the number | `total_leads`, `hot_leads`, `leads_with_notes`, `review_open`, or `score` |
| `day` | `before_event`, an event-local `YYYY-MM-DD`, or `after_event` | leads | |
| `hot_lead` | lead name, or email when the name is blank | company | rep display name |
| `company` | company | leads | |
| `consent` | consent basis | leads | |
| `question` | option, observed value, `other`, or `unanswered` | leads | question label |

Every cell that starts with `=`, `+`, `-`, `@`, tab, or carriage return gets a leading `'`, as in
the lead CSV, so a spreadsheet shows it as text. The JSON endpoint returns the stored values.

## Administration activity

| Method | Path | Auth | Notes |
|---|---|---|---|
| `GET` | `/v1/admin-activity?limit=50&cursor=` | admin/owner | Newest first. `limit` 1–100 (default 50). Response `{items, next_cursor}`; pass `next_cursor` back to get the next page (`null` at the end). A cursor the server did not issue is a `422`. |

Each item records who did what to which object, never the object's contents:

```json
{
  "id": "…", "occurred_at": "2026-09-10T18:35:20.432000+00:00",
  "actor_id": "…", "action": "lead.corrected",
  "target_type": "lead", "target_id": "…",
  "request_id": "req-abc.123",
  "changed_fields": ["custom_values", "email", "notes"],
  "outcome": "succeeded",
  "counts": {"custom_values": 1}
}
```

Actions: `event.created|updated`, `custom_field.created|restored|retired`,
`user.role_changed|ownership_transferred|deactivated|reactivated`, `lead.corrected|deleted`,
`export.csv_generated|json_generated|dashboard_csv_generated`,
`event.marketo_settings_changed|marketo_checked` (changed field names; the adopted row count),
`marketo.retry_requested` (the row count). Lead rows are written only for
owner/admin actors: a rep's own booth edits and deletions are capture, not administration. An owner's or admin's booth edits
are recorded like any other correction. `changed_fields` holds field *names* only; `counts` holds
non-negative integers (for example rows exported, sessions revoked). Email addresses, notes,
answers, tokens, image keys, and before/after values are never stored. A row is written in the
same transaction as the change it describes, so a rejected request leaves no row and a failed
row insert fails the request. Rows expire after `ADMIN_ACTIVITY_RETENTION_DAYS` (default 90).

`request_id` is the request's `X-Request-ID`. Send one (1–64 characters of `A-Z a-z 0-9 . _ -`)
to correlate with your own logs; anything else is replaced with a generated ID. Every response
echoes the ID it used in `X-Request-ID`.

## Health

| Method | Path | Auth | Notes |
|---|---|---|---|
| `GET` | `/health` | public | Liveness/readiness (unversioned — infra, not API). |

## Conventions

- **JSON** is snake_case. Timestamps are ISO-8601. IDs are UUIDs.
- **A response means the write is committed.** The request transaction commits before the response
  is sent; a commit-time failure is a `500` (with `X-Request-ID`), never a `200` for a lost change.
- **Idempotency** — ingest requires an `Idempotency-Key` header (the lead's `client_uuid`); replays
  return the original response.
- **Errors** — standard HTTP status + `{"detail": "..."}`. `401` invalid/expired token, `403`
  insufficient role, `404` not found, `409` in-flight idempotent replay, `422` validation.
  An unexpected server error is `500 {"detail": "internal server error"}` with `X-Request-ID`;
  the api log has the traceback under the same ID.
