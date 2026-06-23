# scanme design overview

> **Status:** This is the short design overview of scanme: what it is for, how it is built, and
> why. It replaces the original long build plan. Code comments cite its section numbers, for
> example "BUILD_PLAN §6.3". For the details of the current code, read
> [architecture.md](./architecture.md), [api.md](./api.md), and [self-hosting.md](./self-hosting.md).
> The [lead pipeline specification](LEAD_PIPELINE_SPEC.md) and the
> [management portal specification](MANAGEMENT_PORTAL_SPEC.md) hold the detailed designs of the
> later features.

## Contents

1. [What scanme is](#1-what-scanme-is)
2. [Who it is for](#2-who-it-is-for)
3. [Goals](#3-goals)
4. [Non-goals](#4-non-goals)
5. [Architecture at a glance](#5-architecture-at-a-glance)
6. [Design decisions](#6-design-decisions)
7. [Milestones and status](#7-milestones-and-status)
8. [Related documents](#8-related-documents)

## 1. What scanme is

scanme is an open-source iPhone app and a self-hosted backend for capturing leads at event
booths. A rep photographs a badge or a business card, or types the details. The backend reads
the photo with an AI model, stores the lead, and shares it with the rest of the team. After the
event, an admin exports the leads for follow-up in a CRM.

Commercial lead-capture apps often bundle capture with metered enrichment, CRM connectors, and
digital business cards. scanme does only the capture part, and does it well. You host it, so you
control the cost, the data, and the integrations. There are no seat or per-lead fees.

## 2. Who it is for

- **A field marketer at a booth.** They stand on a busy show floor, often with one hand free and
  a weak or no connection. They need to capture a lead in a few seconds, add a short note while
  the conversation is fresh, flag the hot leads, and never lose a lead. They care about speed and
  reliability, not configuration.
- **An event admin.** They prepare each event and its questions, review uncertain leads, and
  export the leads after the event.
- **A deployment's operator.** A developer or marketing-operations engineer who runs the backend,
  connects single sign-on and storage, and ships the iOS app to their team. They care about an
  easy deploy, owning the data, and a clean export into their own CRM import tooling.

## 3. Goals

- **Capture a lead in seconds.** A badge or business-card photo is the main path. QR codes that
  carry a contact and manual entry are the alternatives. The rep can edit any field after any
  capture.
- **Work offline first.** Every capture is written to the phone at once and syncs later, with
  retries that never create a duplicate.
- **Produce clean but raw leads.** The lead fields match the common CRM lead fields (email, name,
  company, title, country). scanme does only light, lossless cleanup and always keeps the raw
  value.
- **Be easy to self-host.** One Docker Compose deployment runs the whole backend.
- **Make booth work measurable.** Event and personal stats, and an optional leaderboard that
  rewards good leads, not raw scan counts.
- **Feel native.** SwiftUI, Liquid Glass on iOS 26, and accessibility as a release gate.
- **Record consent and provenance.** Each lead keeps its consent record and its original capture,
  so its use downstream can be audited.

## 4. Non-goals

- **No CRM other than Marketo.** The CSV export and the optional Marketo push are the only
  handoffs. Normalization to CRM dropdown values, deduplication across events, and lead loading
  belong to your CRM import tooling.
- **No general enrichment or lead scoring.** The only lookup is the optional work-email lookup.
  The leaderboard score is a team game, not a CRM lead score.
- **No digital business cards, NFC badges, or Wallet passes.**
- **No organizer lead-retrieval integrations.** Reading the printed badge lets scanme work at any
  event without the organizer's scanner kit.
- **No Android client yet.** The `/v1` API has nothing iOS-specific, so an Android client could
  use it unchanged.
- **One organization per deployment.** scanme is not a multi-tenant service.

## 5. Architecture at a glance

| Part | Technology | Role |
| --- | --- | --- |
| iOS app | SwiftUI, SwiftData, iOS 18 minimum, built with the iOS 26 SDK | Capture, offline queue, sync, review, stats |
| ScanmeKit | Swift package with Apple frameworks only | API models, `APIClient`, sync rules, normalization, test fakes |
| API | Python, FastAPI, SQLAlchemy 2.0 (async), Alembic | `/v1` API for the app |
| Portal | Server-rendered FastAPI sub-app at `/admin` | Events, questions, team, leads, exports, storage, Marketo |
| Workers | ARQ on Redis | Badge reading, photo cleanup, the Marketo push, email lookup |
| Database | Postgres 18 | Users, events, leads, jobs, activity |
| Photo storage | Any S3-compatible store (RustFS locally) | Badge photos, uploaded by presigned PUT |
| AI | Anthropic Claude, server-side | Reads badge and card photos |

The [architecture overview](architecture.md) has the diagram and the life of one lead.

## 6. Design decisions

### 6.1 Capture: photo first

- Most badge QR codes hold an opaque attendee ID, not a contact. So the main capture path is a
  photo of the printed badge or card, read on the server. This works at any event.
- Badge capture is a continuous loop: shoot, get a success flash and haptic, and the shutter
  re-arms at once. A strip of recent captures fills in as the server reads each photo.
- A QR code that holds a vCard or MECARD contact fills the lead directly. The app keeps the raw
  payload of any code it reads.
- Manual entry is always available, and it needs no network. Save writes the lead to the phone
  and returns at once.
- Each lead can have notes, a one-tap hot-lead flag, and answers to the event's questions.
- Every capture path ends in the same editable lead.

### 6.2 Badge reading on the server

- The app uploads the photo. The worker sends it to Claude and gets structured fields with
  confidence scores back. The API key never ships in the app.
- `EXTRACTION_PROVIDER` selects `claude`, `stub` (fixed answers for tests), or `disabled`.
  Without a key, photo leads still sync and go to **Needs review**.
- A lead goes to **Needs review** when the confidence is below the threshold or required details
  are missing. A person corrects it.
- The model ids are configuration. The confidence threshold is calibrated with the labeled eval
  corpus in `server/eval/`. Run the eval again when you change the model id.
- Provider rate limits and outages are retried before a lead goes to review.

### 6.3 Offline first and sync

- The local SwiftData store is the source of truth on the phone. Every capture is written there
  first.
- `SyncService` drains the queue to the API. Every lead carries a client UUID that is also its
  idempotency key, so a retry never creates a second lead.
- Each lead shows its sync state, and a non-blocking banner shows when the phone is offline and
  how many captures are waiting.
- The app pulls the event's shared lead list and merges it by server ID. Edits go up as a
  `PATCH` of the changed fields only, so two reps who edit different fields do not overwrite
  each other.

### 6.4 Sign-in and sessions

- People sign in with OpenID Connect single sign-on (with PKCE), an email code, or both. There
  are no passwords.
- The API issues a short-lived JWT access token and a revocable refresh token.
- The app keeps the tokens in the iOS Keychain with `kSecAttrAccessibleAfterFirstUnlock`, so
  sync can read them while the phone is locked. Tokens never go in `UserDefaults`.
- `ALLOWED_EMAIL_DOMAINS` limits who can sign in.

### 6.5 One organization per deployment

- One deployment serves one organization. The database has no tenant ID. To isolate two
  organizations, run two deployments.
- The roles are `owner`, `admin`, and `member`. Every active teammate can read and edit the
  organization's leads. Roles restrict administration, exports, and deletion.
- The first user to sign in becomes the `owner`.

### 6.6 Events and questions

- The events list is the home screen after sign-in. Teammates create, open, and refresh events
  there.
- An event has a name, a time zone, and calendar dates. Admins add per-event questions, which
  reps answer on each lead.
- The app caches the event list and the questions of opened events, so capture works offline.

### 6.7 Stats and leaderboard

- Stats are read-only views over the captured leads, computed on the server. The phone shows the
  latest server numbers.
- The leaderboard ranks on a quality-weighted score, not on the raw scan count:
  `score = scorable_leads + 2·leads_with_notes + 3·hot_leads + 2·leads_with_custom_fields`.
  The weights are configuration.
- A lead is scorable when it has an email, or a name and a company.
- Only the first capture of a person in an event counts. Duplicates do not score.
- **Best Notes** needs a minimum number of leads, so one lead with a good note cannot win.
- The leaderboard can be turned off per event. Stats are always on.
- Streaks, "Most Improved", and badges need day-by-day history and are not built.

[M2_STATS.md](M2_STATS.md) has the exact rules.

### 6.8 Light, lossless normalization

- scanme trims, collapses whitespace, and tidies obvious casing. It keeps the raw value next to
  each cleaned value.
- It does not strip company legal suffixes, expand job titles, map countries to CRM dropdown
  values, dedupe across events, or set a Campaign Member Status. Those rules differ between
  organizations, so they belong to the CRM import tooling after the export.

### 6.9 Lead schema and export

- The CSV export follows a fixed, Marketo-shaped column order. Email is the export gate. Campaign
  Member Status is always blank.
- The JSON export is the lossless record: raw and cleaned fields, answers, the capture artifact,
  extraction signals, and the consent record.
- Exports are for owners and admins only, because a bulk export is a large personal-data
  extract.

[M4_EXPORT.md](M4_EXPORT.md) has the columns and the rules.

### 6.10 Optional integrations

Both integrations are off by default.

- **Marketo push.** An admin checks the event's Marketo program and member status, then turns on
  the push. The worker sends the same raw values as the CSV. scanme never deletes or
  unsubscribes anyone in Marketo. See [MKT-1 to MKT-6](LEAD_PIPELINE_SPEC.md#5-marketo).
- **Work-email lookup.** For a lead without an email, the worker can ask Sumble and Claude. It
  writes an address only when both return the same one. Hosted deployments refuse it for now.
  See [ENR-1 to ENR-5](LEAD_PIPELINE_SPEC.md#6-enrichment-planned-code-with-the-first-adapter).

### 6.11 Security and privacy

- Every lead is third-party personal data, so security is part of the design, not a later step.
- Data is encrypted in transit. Photos go to a private bucket by short-lived signed URLs, and
  the API serves them only to signed-in teammates. There are no public photo URLs.
- On the phone, the data uses iOS file protection and is excluded from device backups.
  Sign-out removes it.
- Consent is recorded per lead, with the notice version the attendee saw. A lead without a
  valid basis is held downstream, never silently sent.
- Secrets come from the environment. None are in the repository.

[SECURITY.md](../SECURITY.md) lists where attendee data goes.

### 6.12 Design system and accessibility

- One Swift file (`Theme.swift`) holds the semantic design tokens. To rebrand, change the values
  there.
- The app uses Liquid Glass on iOS 26 and material fallbacks on iOS 18 to 25.
- The capture screens are built for one-handed use. Empty, loading, error, and offline states are
  always visible and honest.
- Accessibility is a release gate: VoiceOver labels, Dynamic Type, contrast, and Reduce Motion.
  An automated accessibility audit runs in the UI tests.

## 7. Milestones and status

| Milestone | Scope | Status |
| --- | --- | --- |
| M0 Foundations | Sign-in, events, manual capture, offline sync, backend | Done |
| M1 Scanning | Photo capture, server-side Claude reading, QR contacts | Done |
| M2 Stats and leaderboard | Event and personal stats, the quality-weighted leaderboard | Done |
| M3 Polish and beta | Liquid Glass UI, offline hardening, accessibility, TestFlight | Done |
| M4 Open-source hardening | Self-hosting, documentation, the CSV and JSON exports | Done |
| Management portal | The browser portal at `/admin` | Done |
| Lead pipeline | Attendee consent, the Marketo push, the work-email lookup | Done, off by default |
| Later | Gamification history, Android | Not started |

scanme is a release candidate. It is not in the App Store. Before you use it with real
attendees, complete the [go-live checklist](operations.md#release-gate).

## 8. Related documents

- [Architecture](architecture.md): the parts and the life of one lead.
- [API reference](api.md): every endpoint.
- [Self-hosting](self-hosting.md) and [Operations](operations.md): deploy and run it.
- [Testing](testing.md): every test command.
- [Lead pipeline specification](LEAD_PIPELINE_SPEC.md) and
  [management portal specification](MANAGEMENT_PORTAL_SPEC.md): the detailed design records.
