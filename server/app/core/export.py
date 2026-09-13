"""Lead export — CSV (Marketo template order) + JSON (lossless). BUILD_PLAN §19/§20.

Pure functions over Lead rows + a `{key: value}` custom-value map per lead; the API layer owns
the DB query and the HTTP response. The CSV column order is a hard contract: the downstream
`normalize-marketo-list` tool consumes it with zero connector code, so a reorder must fail tests.
scanme exports clean-but-raw values and never invents Campaign Member Status — canonicalization,
dedup, and consent HOLD are downstream concerns.
"""

from __future__ import annotations

import csv
import io
import json
from typing import Any

from app.models import Lead

# The live-event Marketo template column order (§20). Order is contractual.
MARKETO_COLUMNS = [
    "First Name", "Last Name", "Email", "Job Title", "Company", "Phone", "Mobile",
    "Country", "State", "Campaign Member Status", "List Upload Opt-In", "Conference Notes",
]


# Leading chars that spreadsheets (Excel/Sheets) interpret as a formula. Attendee-controlled,
# OCR'd values land in this CSV, and it's a downloadable attachment a human may open in Excel.
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _csv_safe(value: str) -> str:
    """Neutralize CSV/formula injection by prefixing a single quote so spreadsheets treat the
    cell as text. The downstream normalize-marketo-list reads cells as text and canonicalizes,
    so this only guards the human-opens-in-a-spreadsheet path."""
    return "'" + value if value and value[0] in _FORMULA_PREFIXES else value


def _opt_in(consent_basis: str | None) -> str:
    # consent / legitimate_interest -> opted in; none -> blank so downstream HOLDs the row (§20).
    return "Yes" if consent_basis in ("consent", "legitimate_interest") else ""


def _render_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, (int, float)):
        return str(value)
    return json.dumps(value, separators=(",", ":"))


def conference_notes(lead: Lead, custom: dict[str, Any]) -> str:
    """Fold booth notes, LinkedIn, custom fields, and the hot flag into one keyed cell:
    `Notes: ...; LinkedIn: ...; <field>: <value>; Hot lead: yes`."""
    segments: list[str] = []
    if lead.notes and lead.notes.strip():
        segments.append(f"Notes: {lead.notes.strip()}")
    if lead.linkedin_url and lead.linkedin_url.strip():
        segments.append(f"LinkedIn: {lead.linkedin_url.strip()}")
    for key in sorted(custom):  # deterministic order
        rendered = _render_value(custom[key])
        if rendered:
            segments.append(f"{key}: {rendered}")
    if lead.hot_flag:
        segments.append("Hot lead: yes")
    return "; ".join(segments)


def csv_row(lead: Lead, custom: dict[str, Any]) -> dict[str, str]:
    row = {
        "First Name": lead.first_name or "",
        "Last Name": lead.last_name or "",
        "Email": lead.email or "",
        "Job Title": lead.job_title or "",
        "Company": lead.company or "",
        "Phone": lead.phone_e164 or lead.phone_raw or "",
        "Mobile": lead.mobile_e164 or "",
        "Country": lead.country or "",
        "State": lead.state or "",
        "Campaign Member Status": "",  # scanme never invents it (§20)
        "List Upload Opt-In": _opt_in(lead.consent_basis),
        "Conference Notes": conference_notes(lead, custom),
    }
    return {k: _csv_safe(v) for k, v in row.items()}


def exportable(lead: Lead) -> bool:
    """Email is the hard exportability gate for the Marketo CSV (§20)."""
    return bool(lead.email and lead.email.strip())


def to_csv(leads: list[Lead], custom_by_lead: dict, *, only_with_email: bool = True) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=MARKETO_COLUMNS, extrasaction="ignore")
    writer.writeheader()
    for lead in leads:
        if only_with_email and not exportable(lead):
            continue
        writer.writerow(csv_row(lead, custom_by_lead.get(lead.id, {})))
    return buf.getvalue()


def _iso(value) -> str | None:
    return value.isoformat() if value else None


def lead_to_json(lead: Lead, custom: dict[str, Any]) -> dict:
    """The lossless record (§20 canonical JSON), faithful to what's stored. Normalization scanme
    does NOT do (phone E.164, ISO country) is left to normalize-marketo-list, so those reflect
    raw capture here rather than inventing values."""
    return {
        "server_lead_id": str(lead.id),
        "client_uuid": str(lead.client_uuid),
        "event_id": str(lead.event_id),
        "captured_by": str(lead.captured_by),
        "source_type": lead.source_type,
        "email": lead.email,
        "first_name": lead.first_name,
        "last_name": lead.last_name,
        "full_name_raw": lead.full_name_raw,
        "company": lead.company,
        "company_raw": lead.company_raw,
        "job_title": lead.job_title,
        "job_title_raw": lead.job_title_raw,
        "phone": {"e164": lead.phone_e164, "raw": lead.phone_raw},
        "mobile": {"e164": lead.mobile_e164, "raw": None},
        "country": lead.country,
        "state": lead.state,
        "city": lead.city,
        "linkedin_url": lead.linkedin_url,
        "notes": lead.notes,
        "hot_flag": lead.hot_flag,
        "scorable": lead.scorable,
        "custom_fields": custom,
        "scan_artifact": {
            "image_object_key": lead.image_object_key,
            "badge_raw_payload": lead.badge_raw_payload,
            "badge_symbology": lead.badge_symbology,
        },
        # Lead-level extraction signals. `model_used` is job-level audit (in the extraction
        # endpoint), not part of the export contract (M4 = raw + normalized + consent + custom).
        "extraction": {
            "state": lead.extraction_state,
            "overall_confidence": lead.overall_confidence,
            "per_field_confidence": lead.per_field_confidence,
            "needs_review": lead.needs_review,
        },
        "consent": {
            "consent_basis": lead.consent_basis,
            "consent_method": lead.consent_method,
            "notice_version": lead.notice_version,
            "consent_timestamp": _iso(lead.consent_timestamp),  # audit completeness
        },
        "dedup_state": lead.dedup_state,
        "captured_at": _iso(lead.captured_at),
        "synced_at": _iso(lead.synced_at),
        "created_at": _iso(lead.created_at),
        "updated_at": _iso(lead.updated_at),
    }
