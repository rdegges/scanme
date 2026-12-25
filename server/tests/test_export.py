"""Lead export: CSV (Marketo template order) + JSON (lossless) — docs/M4_EXPORT.md.

The CSV is the booth handoff to downstream CRM import tooling (zero connector code), so its column
order is a hard contract; the JSON is the lossless source of truth. Email is the export gate for
the CSV (Marketo upserts on email); the JSON keeps every primary lead.
"""

import csv
import io
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

from tests.helpers import auth, create_event, otp_login

# The exact live-event Marketo template order (docs/M4_EXPORT.md). Pinned here so a column
# reorder fails loudly.
MARKETO_COLUMNS = [
    "First Name", "Last Name", "Email", "Job Title", "Company", "Phone", "Mobile",
    "Country", "State", "Campaign Member Status", "List Upload Opt-In", "Conference Notes",
]


async def _add_field(client, token, event_id, key="campaign"):
    r = await client.post(
        f"/v1/events/{event_id}/custom-fields",
        json={"key": key, "label": key.title(), "field_type": "text"},
        headers=auth(token),
    )
    assert r.status_code == 201, r.text
    return r.json()


async def _post_lead(client, token, event_id, **fields):
    cu = str(uuid.uuid4())
    body = {"client_uuid": cu, "captured_at": "2026-05-04T10:00:00-07:00",
            "source_type": "manual", **fields}
    r = await client.post(f"/v1/events/{event_id}/leads", json=body,
                          headers={**auth(token), "Idempotency-Key": cu})
    assert r.status_code in (200, 201), r.text
    return r.json()


async def _corpus(client):
    """Three primary leads: two with email (exportable to CSV) + one emailless (JSON-only)."""
    token = (await otp_login(client, "owner@example.com"))["access_token"]
    eid = (await create_event(client, token))["id"]  # default consent_basis legitimate_interest
    field = await _add_field(client, token, eid)
    cv = [{"field_id": field["id"], "key": field["key"], "value": "RSAC"}]
    await _post_lead(client, token, eid, email="jane@acme.com", first_name="Jane", last_name="Doe",
                     company="Acme, Inc.", job_title="Senior Engineer", phone_raw="(415) 555-0100",
                     country="United States", linkedin_url="https://linkedin.com/in/janedoe",
                     notes="Wants demo, follow up", hot_flag=True, opted_in=True, custom_values=cv)
    await _post_lead(client, token, eid, email="bob@globex.com", first_name="Bob",
                     last_name="Stone", company="Globex")
    await _post_lead(client, token, eid, first_name="Grace", last_name="Hopper",
                     company="USN")  # emailless -> not CSV-exportable, but in JSON
    return token, eid


def _csv_rows(text: str) -> list[dict]:
    return list(csv.DictReader(io.StringIO(text)))


async def test_csv_column_order_is_exact_marketo_template(client):
    token, eid = await _corpus(client)
    r = await client.get(f"/v1/events/{eid}/export?format=csv", headers=auth(token))
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/csv")
    assert "attachment" in r.headers.get("content-disposition", "")
    reader = csv.DictReader(io.StringIO(r.text))
    assert reader.fieldnames == MARKETO_COLUMNS  # column ORDER is the contract


async def test_csv_excludes_emailless_leads_but_maps_fields(client):
    token, eid = await _corpus(client)
    r = await client.get(f"/v1/events/{eid}/export?format=csv", headers=auth(token))
    rows = _csv_rows(r.text)
    emails = {row["Email"] for row in rows}
    assert emails == {"jane@acme.com", "bob@globex.com"}  # Grace (no email) is gated out

    jane = next(row for row in rows if row["Email"] == "jane@acme.com")
    assert jane["First Name"] == "Jane"
    assert jane["Last Name"] == "Doe"
    assert jane["Job Title"] == "Senior Engineer"
    assert jane["Company"] == "Acme, Inc."
    assert jane["Phone"] == "(415) 555-0100"
    assert jane["Mobile"] == ""
    assert jane["Country"] == "United States"
    assert jane["Campaign Member Status"] == ""  # scanme never invents it
    assert jane["List Upload Opt-In"] == "Yes"  # opted_in -> consent


async def test_conference_notes_folds_notes_linkedin_custom_and_hot(client):
    token, eid = await _corpus(client)
    rows = _csv_rows((await client.get(f"/v1/events/{eid}/export?format=csv",
                                       headers=auth(token))).text)
    notes = next(row for row in rows if row["Email"] == "jane@acme.com")["Conference Notes"]
    assert "Notes: Wants demo, follow up" in notes  # comma survives CSV quoting
    assert "LinkedIn: https://linkedin.com/in/janedoe" in notes
    assert "campaign: RSAC" in notes
    assert "Hot lead: yes" in notes
    # A bare lead with none of those has an empty Conference Notes cell.
    bob = next(row for row in rows if row["Email"] == "bob@globex.com")
    assert bob["Conference Notes"] == ""


async def test_list_upload_opt_in_blank_when_consent_basis_none(client):
    token = (await otp_login(client, "owner@example.com"))["access_token"]
    r = await client.post("/v1/events", json={
        "name": "No-Consent Booth", "timezone": "America/Los_Angeles",
        "starts_at": "2026-05-04T09:00:00-07:00", "consent_basis": "none",
    }, headers=auth(token))
    assert r.status_code == 201, r.text
    eid = r.json()["id"]
    await _post_lead(client, token, eid, email="x@ex.com", first_name="X", last_name="Y",
                     company="Z")  # not opted in -> inherits event consent_basis 'none'
    rows = _csv_rows((await client.get(f"/v1/events/{eid}/export?format=csv",
                                       headers=auth(token))).text)
    assert rows[0]["List Upload Opt-In"] == ""  # none -> blank so downstream HOLDs the row


async def test_csv_quotes_embedded_commas_and_quotes(client):
    token = (await otp_login(client, "owner@example.com"))["access_token"]
    eid = (await create_event(client, token))["id"]
    await _post_lead(client, token, eid, email="q@ex.com", first_name="Quote",
                     last_name="Test", company='Acme, "The Best", Inc.',
                     notes='He said "hello", then left')
    text = (await client.get(f"/v1/events/{eid}/export?format=csv", headers=auth(token))).text
    rows = _csv_rows(text)  # round-trips cleanly only if quoting is correct
    assert rows[0]["Company"] == 'Acme, "The Best", Inc.'
    assert '"hello"' in rows[0]["Conference Notes"]


async def test_json_export_is_complete_and_keeps_emailless(client):
    token, eid = await _corpus(client)
    body = (await client.get(f"/v1/events/{eid}/export?format=json", headers=auth(token))).json()
    assert body["count"] == 3  # ALL primary leads, incl. the emailless one
    assert body["event_id"] == eid
    emails = {lead["email"] for lead in body["leads"]}
    assert emails == {"jane@acme.com", "bob@globex.com", None}

    jane = next(lead for lead in body["leads"] if lead["email"] == "jane@acme.com")
    assert jane["first_name"] == "Jane"
    assert jane["phone"]["raw"] == "(415) 555-0100"
    assert jane["mobile"]["raw"] is None
    assert jane["consent"]["consent_basis"] == "consent"
    assert jane["consent"]["consent_method"] == "legacy_toggle"
    assert jane["consent"]["consent_timestamp"] is not None  # opt-in stamps consent time (audit)
    assert jane["custom_fields"]["campaign"] == "RSAC"
    assert jane["hot_flag"] is True
    assert jane["extraction"]["needs_review"] is False
    assert "scan_artifact" in jane and "captured_at" in jane


async def test_duplicate_leads_excluded_from_both_formats(client, db_session):
    from app.models import Lead

    token, eid = await _corpus(client)
    me = (await client.get("/v1/me", headers=auth(token))).json()
    db_session.add(Lead(
        event_id=uuid.UUID(eid), captured_by=uuid.UUID(me["id"]),
        client_uuid=uuid.uuid4(), email="dupe@ex.com", first_name="Dup", last_name="Licate",
        company="Dup Co", scorable=True, dedup_state="duplicate",
        captured_at=datetime(2026, 5, 4, 17, 0, tzinfo=ZoneInfo("UTC")),
    ))
    await db_session.commit()
    csv_rows = _csv_rows((await client.get(f"/v1/events/{eid}/export?format=csv",
                                           headers=auth(token))).text)
    assert "dupe@ex.com" not in {row["Email"] for row in csv_rows}
    body = (await client.get(f"/v1/events/{eid}/export?format=json", headers=auth(token))).json()
    assert body["count"] == 3  # the duplicate is excluded


async def test_format_defaults_to_csv_and_rejects_unknown(client):
    token, eid = await _corpus(client)
    default = await client.get(f"/v1/events/{eid}/export", headers=auth(token))
    assert default.headers["content-type"].startswith("text/csv")
    bad = await client.get(f"/v1/events/{eid}/export?format=xml", headers=auth(token))
    assert bad.status_code == 400


async def test_csv_neutralizes_formula_injection(client):
    """OCR'd attendee text can start with =,+,-,@; the CSV must neutralize it so a downloaded
    file doesn't execute formulas when opened in Excel/Sheets."""
    token = (await otp_login(client, "owner@example.com"))["access_token"]
    eid = (await create_event(client, token))["id"]
    await _post_lead(client, token, eid, email="evil@x.com", first_name="=cmd('calc')",
                     last_name="Doe", company="+2+5")
    rows = _csv_rows((await client.get(f"/v1/events/{eid}/export?format=csv",
                                       headers=auth(token))).text)
    assert rows[0]["First Name"] == "'=cmd('calc')"  # quote-prefixed -> treated as text
    assert rows[0]["Company"] == "'+2+5"


async def test_export_forbidden_for_non_owner(client):
    """Bulk PII export is the event owner's handoff action; a plain member is forbidden
    (BUILD_PLAN §6.9)."""
    owner = (await otp_login(client, "owner@example.com"))["access_token"]  # first user -> owner
    eid = (await create_event(client, owner))["id"]
    member = (await otp_login(client, "member@example.com"))["access_token"]  # later user -> member
    r = await client.get(f"/v1/events/{eid}/export", headers=auth(member))
    assert r.status_code == 403


async def test_export_requires_auth_and_event_exists(client):
    r = await client.get(f"/v1/events/{uuid.uuid4()}/export")
    assert r.status_code in (401, 403)
    token = (await otp_login(client, "owner@example.com"))["access_token"]
    r = await client.get(f"/v1/events/{uuid.uuid4()}/export", headers=auth(token))
    assert r.status_code == 404
