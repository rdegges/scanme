# Lead export (CSV and JSON)

`GET /v1/events/{id}/export?format=csv|json` — the downstream handoff ([BUILD_PLAN §6.9](BUILD_PLAN.md#69-lead-schema-and-export)).
scanme's job ends at producing a clean-but-raw lead and exporting it in a format that
CRM import tooling can consume, with zero connector code.

- **Admin/owner only.** A bulk PII extract is the event owner's Marketo-handoff action.
- **Primary leads only** (`dedup_state='primary'`); duplicates are provenance, never exported.
- `format` defaults to `csv`; an unknown value is `400`.

## CSV (`format=csv`)

Columns, in the **exact** live-event Marketo template order (a hard contract — a reorder fails
`test_csv_column_order_is_exact_marketo_template`):

```
First Name, Last Name, Email, Job Title, Company, Phone, Mobile, Country, State,
Campaign Member Status, List Upload Opt-In, Conference Notes
```

- **Email is the export gate**: only leads with an email appear in the CSV (Marketo upserts on
  email). Email-less captures stay in the JSON and the DB — never dropped.
- **List Upload Opt-In**: `Yes` when the lead has no consent hold, blank when it has one (so
  downstream HOLDs the row). The hold comes from `core.consent.processing_holds`, with one
  grouped query for each export. A lead is held when:
  - its own decision is `declined` or `pending`.
  - it has no decision (`not_asked`) on an `attendee_opt_in` event.
  - another lead in the same event with the same email (case-insensitive, primary or
    duplicate) is `declined`.
  - it has no decision on an `event_default` event and its basis is `none` (the rule from
    before attendee consent).

  Leads in the states from before attendee consent keep their exact bytes
  (`test_export_golden.py`). **Campaign Member Status** is always blank — scanme never invents it.
- **Conference Notes** folds booth notes, LinkedIn, custom fields, and the hot flag into one
  keyed cell: `Notes: …; LinkedIn: …; <field>: <value>; Hot lead: yes`.
- **Formula-injection safe**: any cell beginning with `=`/`+`/`-`/`@` (or a control char) is
  quote-prefixed, since OCR'd attendee text is user-controlled and the file may be opened in
  Excel. The programmatic consumer reads cells as text, so this only guards the human path.

### The CSV as the Marketo fallback

The optional Marketo push (lead pipeline spec MKT-2) sends the same values as this CSV, raw,
under Marketo's REST field names. It does not replace the CSV. Use the CSV and your CRM import
tooling for an event whose push is off, for a deployment with
`MARKETO_PROVIDER=disabled`, and as the manual path when the push holds or fails a lead. The CSV
columns and bytes do not change when an event's push is on. Conference Notes holds one value
per person in Marketo, so the last write wins, from either path.

## JSON (`format=json`)

The lossless source of truth: `{event_id, count, leads: [...]}` with **every primary lead**
(including email-less ones). Each lead carries raw + cleaned fields, `phone`/`mobile` objects,
`custom_fields`, `scan_artifact`, lead-level `extraction` signals, and the full `consent` record
(incl. `consent_timestamp` for audit). Normalization scanme doesn't do (phone E.164, ISO country)
is left to downstream CRM import tooling, so those reflect raw capture rather than invented values.

The `consent` object has these keys:

| Key | Value |
|---|---|
| `consent_basis`, `consent_method`, `consent_timestamp` | As stored on the lead |
| `notice_version` | The version of the attendee notice when the lead names one; otherwise the event notice label stored at capture, as before |
| `decision`, `method` | The effective decision and method. A row that a build from before migration 0019 wrote as `explicit_toggle` reads as `granted` / `legacy_toggle` |
| `notice_id`, `notice_region`, `privacy_notice_version`, `privacy_url` | From the notice the lead names, also when that notice is retired; `null` without a notice |
| `decided_at`, `recorded_at`, `decided_by` | Device decision time, server recording time, and the user who recorded the decision |
| `effective_processable`, `hold_reason` | `true` and `null` when the lead has no hold; otherwise `false` and the hold value |

The hold values are `consent`, `consent_pending`, `consent_not_asked`, `consent_declined`, and
`consent_declined_group`.

## Intentional scope notes

- `extraction.model_used` is job-level audit (in `/leads/{id}/extraction`), not in the export
  contract (the export holds raw and normalized fields, consent, and custom fields).
- Rows are materialized in memory — fine at booth scale (thousands/event); revisit with
  streaming only if a very large event makes it hot.
- Custom values collapse to `{key: value}` losslessly because `event_custom_field` enforces
  `UNIQUE(event_id, key)`.

## Tests

`server/tests/test_export_golden.py` pins the CSV bytes for the states from before attendee
consent. `server/tests/test_consent_export.py` covers the held states and the JSON consent
object. `server/tests/test_export.py` — exact column order, email gate, Conference Notes fold, consent
mapping, CSV quoting + formula-injection neutralization, JSON completeness + email-less inclusion,
duplicate exclusion, format default/validation, admin/owner gate, and auth/404.
