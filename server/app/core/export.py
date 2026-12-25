"""Lead export — CSV (Marketo template order) + JSON (lossless). See docs/M4_EXPORT.md.

Pure functions over Lead rows + a `{key: value}` custom-value map per lead; the API layer owns
the DB query and the HTTP response. The CSV column order is a hard contract: downstream CRM import
tooling consumes it with zero connector code, so a reorder must fail tests.
scanme exports clean-but-raw values and never invents Campaign Member Status — canonicalization
and dedup are downstream concerns. List Upload Opt-In follows `core.consent.processing_holds`:
blank for any held lead, so the existing downstream HOLD on a blank cell covers the new consent
states too, while leads in the states from before attendee consent keep their exact bytes.
"""

from __future__ import annotations

import csv
import io
import json
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core import activity, consent, stats
from app.core.events import campaign_for
from app.core.lead_views import custom_values_by_lead
from app.core.security import now
from app.deps import CurrentUser
from app.models import ConsentNotice, Event, Lead
from app.schemas import DashboardHotLead, EventDashboard

# The live-event Marketo template column order (docs/M4_EXPORT.md). Order is contractual.
MARKETO_COLUMNS = [
    "First Name", "Last Name", "Email", "Job Title", "Company", "Phone", "Mobile",
    "Country", "State", "Campaign Member Status", "List Upload Opt-In", "Conference Notes",
]


# Leading chars that spreadsheets (Excel/Sheets) interpret as a formula. Attendee-controlled,
# OCR'd values land in this CSV, and it's a downloadable attachment a human may open in Excel.
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _csv_safe(value: str) -> str:
    """Neutralize CSV/formula injection by prefixing a single quote so spreadsheets treat the
    cell as text. Downstream CRM import tooling reads cells as text and canonicalizes,
    so this only guards the human-opens-in-a-spreadsheet path."""
    return "'" + value if value and value[0] in _FORMULA_PREFIXES else value


def _opt_in(hold: str | None) -> str:
    # Processable -> opted in; any consent hold -> blank so downstream HOLDs the row
    # (docs/M4_EXPORT.md). For
    # an event-default lead with no decision this is the old basis rule (none -> blank).
    return "Yes" if hold is None else ""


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


_NOTES_LABEL = "Notes: "
_HOT_SEGMENT = "Hot lead: yes"
NOTES_TRUNCATED = "… (truncated, full notes in scanme)"


def conference_note_segments(lead: Lead, custom: dict[str, Any]) -> list[str]:
    """The keyed parts of the Conference Notes cell, in order: notes, LinkedIn, custom fields,
    the hot flag."""
    segments: list[str] = []
    if lead.notes and lead.notes.strip():
        segments.append(f"{_NOTES_LABEL}{lead.notes.strip()}")
    if lead.linkedin_url and lead.linkedin_url.strip():
        segments.append(f"LinkedIn: {lead.linkedin_url.strip()}")
    for key in sorted(custom):  # deterministic order
        rendered = _render_value(custom[key])
        if rendered:
            segments.append(f"{key}: {rendered}")
    if lead.hot_flag:
        segments.append(_HOT_SEGMENT)
    return segments


def conference_notes(lead: Lead, custom: dict[str, Any]) -> str:
    """Fold booth notes, LinkedIn, custom fields, and the hot flag into one keyed cell:
    `Notes: ...; LinkedIn: ...; <field>: <value>; Hot lead: yes`."""
    return "; ".join(conference_note_segments(lead, custom))


def _utf8_prefix(text: str, max_bytes: int) -> str:
    # Cutting the encoded bytes can split only the last character; dropping that partial
    # sequence leaves the longest prefix that ends on a codepoint boundary.
    return text.encode()[: max(max_bytes, 0)].decode(errors="ignore")


def cap_conference_notes(segments: list[str], max_bytes: int) -> str:
    """The joined segments in at most `max_bytes` of UTF-8, for a Marketo field that holds only
    so much. Text that fits is returned unchanged. Otherwise the free-text Notes segment is
    shortened first, so the short answers and `Hot lead: yes` after it stay whole, and the
    marker says where the rest is. Only when cutting Notes cannot make room is the joined text
    cut instead, still keeping `Hot lead: yes`; a limit too small even for the marker cuts the
    text bare."""
    text = "; ".join(segments)
    if len(text.encode()) <= max_bytes:
        return text
    hot = segments[-1:] == [_HOT_SEGMENT]
    body = segments[:-1] if hot else segments
    tail = f"; {_HOT_SEGMENT}" if hot else ""
    if body and body[0].startswith(_NOTES_LABEL):
        rest = "".join(f"; {segment}" for segment in body[1:]) + tail
        room = max_bytes - len(f"{NOTES_TRUNCATED}{rest}".encode())
        if room >= len(_NOTES_LABEL):
            return _utf8_prefix(body[0], room) + NOTES_TRUNCATED + rest
    room = max_bytes - len(f"{NOTES_TRUNCATED}{tail}".encode())
    if body and room > 0:
        return _utf8_prefix("; ".join(body), room) + NOTES_TRUNCATED + tail
    return _utf8_prefix(text, max_bytes)


def marketo_values(lead: Lead, custom: dict[str, Any], opt_in: str) -> dict[str, str]:
    """One lead in the template's columns, values as captured (spec MKT-2). The CSV neutralizes
    these for spreadsheets; the Marketo push sends them raw."""
    return {
        "First Name": lead.first_name or "",
        "Last Name": lead.last_name or "",
        "Email": lead.email or "",
        "Job Title": lead.job_title or "",
        "Company": lead.company or "",
        "Phone": lead.phone_e164 or lead.phone_raw or "",
        "Mobile": lead.mobile_e164 or "",
        "Country": lead.country or "",
        "State": lead.state or "",
        "Campaign Member Status": "",  # scanme never invents it (docs/M4_EXPORT.md)
        "List Upload Opt-In": opt_in,
        "Conference Notes": conference_notes(lead, custom),
    }


def csv_row(lead: Lead, custom: dict[str, Any], hold: str | None) -> dict[str, str]:
    return {k: _csv_safe(v) for k, v in marketo_values(lead, custom, _opt_in(hold)).items()}


def exportable(lead: Lead) -> bool:
    """Email is the hard exportability gate for the Marketo CSV (docs/M4_EXPORT.md)."""
    return bool(lead.email and lead.email.strip())


def to_csv(
    leads: list[Lead],
    custom_by_lead: dict,
    holds: dict[uuid.UUID, str | None],
    *,
    only_with_email: bool = True,
) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=MARKETO_COLUMNS, extrasaction="ignore")
    writer.writeheader()
    for lead in leads:
        if only_with_email and not exportable(lead):
            continue
        writer.writerow(csv_row(lead, custom_by_lead.get(lead.id, {}), holds[lead.id]))
    return buf.getvalue()


def _iso(value) -> str | None:
    return value.isoformat() if value else None


def consent_block(lead: Lead, notice: ConsentNotice | None, hold: str | None) -> dict:
    """The JSON consent record (spec CON-6). The first four keys keep their stored values;
    `decision`/`method` are the effective pair (a pre-0019 `explicit_toggle` row reads as
    legacy_toggle/granted). `notice_version` is the attendee notice's version when the lead
    names one, otherwise the event notice label stored at capture, as before."""
    method, decision = consent.effective(lead.consent_method, lead.consent_decision)
    return {
        "consent_basis": lead.consent_basis,
        "consent_method": lead.consent_method,
        "notice_version": notice.version if notice is not None else lead.notice_version,
        "consent_timestamp": _iso(lead.consent_timestamp),  # audit completeness
        "decision": decision,
        "method": method,
        "notice_id": str(notice.id) if notice is not None else None,
        "notice_region": notice.region_key if notice is not None else None,
        "privacy_notice_version": notice.privacy_notice_version if notice is not None else None,
        "privacy_url": notice.privacy_url if notice is not None else None,
        "decided_at": _iso(lead.consent_timestamp),
        "recorded_at": _iso(lead.consent_recorded_at),
        "decided_by": str(lead.consent_decided_by) if lead.consent_decided_by else None,
        "effective_processable": hold is None,
        "hold_reason": hold,
    }


def lead_to_json(
    lead: Lead, custom: dict[str, Any], notice: ConsentNotice | None, hold: str | None
) -> dict:
    """The lossless record (the canonical JSON in docs/M4_EXPORT.md), faithful to what's stored.
    Normalization scanme does NOT do (phone E.164, ISO country) is left to downstream CRM import
    tooling, so those reflect raw capture here rather than inventing values."""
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
        "consent": consent_block(lead, notice, hold),
        "dedup_state": lead.dedup_state,
        "captured_at": _iso(lead.captured_at),
        "synced_at": _iso(lead.synced_at),
        "created_at": _iso(lead.created_at),
        "updated_at": _iso(lead.updated_at),
    }


# --- export (spec EXP-1) -------------------------------------------------------------------- #


class ExportInvalid(ValueError):
    """An unknown export format (both transports check before calling)."""


@dataclass
class ExportCounts:
    total_primary: int
    email_eligible: int
    email_less: int
    duplicates: int
    outstanding_review: int
    refreshed_at: datetime


async def export_counts(db: AsyncSession, event: Event) -> ExportCounts:
    """The preview numbers shown before a download. Informational: teammates may sync while the
    admin reads them, so the generated file carries its own actual counts."""
    row = (
        await db.execute(
            select(
                func.count().filter(Lead.dedup_state == "primary"),
                func.count().filter(
                    Lead.dedup_state == "primary", Lead.email.is_not(None), Lead.email != ""
                ),
                func.count().filter(Lead.dedup_state == "duplicate"),
                func.count().filter(Lead.dedup_state == "primary", Lead.needs_review.is_(True)),
            ).where(Lead.event_id == event.id)
        )
    ).one()
    total, eligible, duplicates, review = row
    return ExportCounts(
        total_primary=total,
        email_eligible=eligible,
        email_less=total - eligible,
        duplicates=duplicates,
        outstanding_review=review,
        refreshed_at=now(),
    )


@dataclass
class Export:
    body: bytes
    media_type: str
    filename: str
    rows: int
    leads: int
    generated_at: datetime
    envelope: dict | None = None


async def generate_export(
    db: AsyncSession, event: Event, fmt: str, *, actor: CurrentUser, request_id: str
) -> Export:
    """Generate one event's export with the fixed contract (docs/M4_EXPORT.md). The rows and the
    recorded counts come from one lead query in one transaction, so they agree by construction;
    the activity row records what was generated, not what a browser saved."""
    if fmt not in ("csv", "json"):
        raise ExportInvalid("format must be 'csv' or 'json'")
    leads = list(
        (
            await db.execute(
                select(Lead)
                .where(Lead.event_id == event.id, Lead.dedup_state == "primary")
                .order_by(Lead.captured_at.asc())
            )
        )
        .scalars()
        .all()
    )
    # Collapsing to {key: value} is lossless: event_custom_field has UNIQUE(event_id, key).
    custom = {
        lead_id: {cv.key: cv.value for cv in cvs}
        for lead_id, cvs in (await custom_values_by_lead(db, (lead.id for lead in leads))).items()
    }
    holds = await consent.processing_holds(db, leads)
    generated_at = now()
    if fmt == "json":
        # Retired notices resolve too: a lead names the version it was shown, forever.
        notice_ids = {lead.consent_notice_id for lead in leads if lead.consent_notice_id}
        notices = (
            {
                n.id: n
                for n in (
                    await db.execute(select(ConsentNotice).where(ConsentNotice.id.in_(notice_ids)))
                ).scalars()
            }
            if notice_ids
            else {}
        )
        marketo_off = settings.marketo_provider == "disabled"
        envelope = {
            "event_id": str(event.id),
            "event_name": event.name,
            "campaign_name": campaign_for(event),
            "event_description": event.description,
            # The program as the last passing Check read it; the SFDC id is null until Marketo
            # links a campaign to the program. With Marketo disabled all three are null, so a
            # program left from an earlier setup is not reported.
            "marketo_program_id": None if marketo_off else event.marketo_program_id,
            "marketo_program_name": None if marketo_off else event.marketo_program_name,
            "sfdc_campaign_id": None if marketo_off else event.marketo_sfdc_campaign_id,
            "count": len(leads),
            "leads": [
                lead_to_json(
                    lead,
                    custom.get(lead.id, {}),
                    notices.get(lead.consent_notice_id),
                    holds[lead.id],
                )
                for lead in leads
            ],
        }
        # Exactly what Starlette's JSONResponse emits, so both transports return one byte stream.
        body = json.dumps(
            envelope, ensure_ascii=False, allow_nan=False, indent=None, separators=(",", ":")
        ).encode("utf-8")
        rows = len(leads)
        counts = {"leads": len(leads)}
        media, ext = "application/json", "json"
    else:
        rows = sum(1 for lead in leads if exportable(lead))
        body = to_csv(leads, custom, holds, only_with_email=True).encode()
        counts = {"leads": len(leads), "rows": rows}
        media, ext = "text/csv", "csv"
        envelope = None
    # A bulk PII extract is worth a line in the activity history: counts only, never rows.
    await activity.record(
        db,
        actor_id=actor.id,
        action=f"export.{fmt}_generated",
        target_type="event",
        target_id=event.id,
        request_id=request_id,
        counts=counts,
    )
    return Export(
        body=body,
        media_type=media,
        filename=f"scanme-{event.id}.{ext}",
        rows=rows,
        leads=len(leads),
        generated_at=generated_at,
        envelope=envelope,
    )


def export_headers(result: Export) -> dict[str, str]:
    """Response metadata both transports attach: the actual row count and the generation time."""
    return {
        "Content-Disposition": f'attachment; filename="{result.filename}"',
        "Cache-Control": "private, no-store",
        "X-Export-Rows": str(result.rows),
        "X-Export-Leads": str(result.leads),
        "X-Export-Generated-At": result.generated_at.isoformat(),
    }


# --- dashboard CSV (spec DASH-1) ------------------------------------------------------------ #

DASHBOARD_COLUMNS = ["section", "label", "value", "detail"]
_REP_METRICS = ("total_leads", "hot_leads", "leads_with_notes", "review_open", "score")


def _lead_name(lead: DashboardHotLead) -> str:
    name = " ".join(p.strip() for p in (lead.first_name, lead.last_name) if p and p.strip())
    return name or (lead.email or "")


def dashboard_rows(d: EventDashboard) -> list[tuple[str, str, str, str]]:
    """The dashboard as `section,label,value,detail` rows, one fact per row (docs/api.md)."""
    rows = [
        ("summary", "total_leads", str(d.total_leads), ""),
        ("summary", "unique_reps", str(d.unique_reps), ""),
        ("summary", "hot_leads", str(d.hot_leads), ""),
        ("summary", "leads_with_notes", str(d.leads_with_notes), ""),
        ("summary", "computed_at", d.computed_at.isoformat(), ""),
    ]
    for rep in d.reps:
        rows += [("rep", rep.display_name, str(getattr(rep, m)), m) for m in _REP_METRICS]
    rows.append(("day", "before_event", str(d.days.before_event), ""))
    rows += [("day", day.date.isoformat(), str(day.count), "") for day in d.days.days]
    rows.append(("day", "after_event", str(d.days.after_event), ""))
    rows += [
        ("hot_lead", _lead_name(h), h.company or "", h.captured_by_name)
        for h in d.recent_hot_leads
    ]
    rows += [("company", c.company, str(c.leads), "") for c in d.top_companies]
    rows += [("consent", c.consent_basis, str(c.leads), "") for c in d.consent]
    rows += [
        ("question", b.label, str(b.leads), q.label) for q in d.questions for b in q.buckets
    ]
    return rows


async def generate_dashboard_csv(
    db: AsyncSession, event: Event, *, actor: CurrentUser, request_id: str
) -> Export:
    """One flat file of the event dashboard, read in the caller's `stats.begin_snapshot`
    transaction. Every cell goes through `_csv_safe`: attendee, rep, and question text all reach
    it, and it is meant to be opened in a spreadsheet."""
    d = await stats.event_dashboard(db, event, stats.weights_from_settings())
    rows = dashboard_rows(d)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(DASHBOARD_COLUMNS)
    writer.writerows([_csv_safe(cell) for cell in row] for row in rows)
    await activity.record(
        db,
        actor_id=actor.id,
        action="export.dashboard_csv_generated",
        target_type="event",
        target_id=event.id,
        request_id=request_id,
        counts={"leads": d.total_leads, "rows": len(rows)},
    )
    return Export(
        body=buf.getvalue().encode(),
        media_type="text/csv",
        filename=f"scanme-{event.id}-dashboard.csv",
        rows=len(rows),
        leads=d.total_leads,
        generated_at=d.computed_at,
    )
