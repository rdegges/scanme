"""Golden bytes for the Marketo CSV export (docs/M4_EXPORT.md) and the JSON export's event
fields (docs/api.md).

The consent model widens what a lead can record, but leads in the states that existed before it
must export exactly the bytes they did. The rows are written directly, the way the code before
the consent model stored them (`explicit_toggle` included), so this file pins the output
independently of how ingest maps a capture today. The expected bytes are a literal: there is
no regenerate switch, and a change here is a contract change to review, not a refresh.
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import text

from app.config import settings
from app.models import Lead, LeadCustomValue
from tests.helpers import auth, create_event, otp_login

GOLDEN_CSV = (
    b"First Name,Last Name,Email,Job Title,Company,Phone,Mobile,Country,State,"
    b"Campaign Member Status,List Upload Opt-In,Conference Notes\r\n"
    b"Ada,Quill,ada.quill@example.com,Chief Lantern Officer,\"Quill & Wick, Ltd.\","
    b"'+15550100001,'+15550100002,Freedonia,North Province,,Yes,"
    b"\"Notes: Asked about the \"\"lantern\"\" demo, twice; "
    b"LinkedIn: https://www.linkedin.com/in/ada-quill-example; booth_zone: B; "
    b"interest: [\"\"lanterns\"\",\"\"wicks\"\"]; Hot lead: yes\"\r\n"
    b"Bram,Tollen,bram.tollen@example.com,Archivist,Tollen Maps,(555) 010-0003,,,,,Yes,\r\n"
    b"Cora,Vane,cora.vane@example.com,,Vane Weather,,,,,,,Notes: No lawful basis set\r\n"
    b"\"'=HYPERLINK(\"\"http://attacker.example\"\")\",Doe,hostile@example.com,'-2+3,"
    b"'+SUM(1),'@cmd,,'\tTab,\"'\rCarriage\",,Yes,\"Notes: =2+2 inside notes\nline two\"\r\n"
)


async def _seed(client, db_session) -> tuple[str, str]:
    token = (await otp_login(client, "owner@example.com"))["access_token"]
    eid = (await create_event(client, token, name="Golden Booth"))["id"]
    me = uuid.UUID((await client.get("/v1/me", headers=auth(token))).json()["id"])
    fields = {}
    for key in ("booth_zone", "interest"):
        r = await client.post(
            f"/v1/events/{eid}/custom-fields",
            json={"key": key, "label": key.replace("_", " ").title(), "field_type": "text"},
            headers=auth(token),
        )
        assert r.status_code == 201, r.text
        fields[key] = uuid.UUID(r.json()["id"])
    event_id = uuid.UUID(eid)

    def at(minute: int) -> datetime:
        return datetime(2026, 5, 4, 17, minute, tzinfo=UTC)

    # Every column, opted in with the toggle the way the pre-consent-model code stored it.
    ada = Lead(
        event_id=event_id, captured_by=me, client_uuid=uuid.uuid4(),
        email="ada.quill@example.com", first_name="Ada", last_name="Quill",
        job_title="Chief Lantern Officer", company="Quill & Wick, Ltd.",
        phone_e164="+15550100001", phone_raw="555 0100 001", mobile_e164="+15550100002",
        country="Freedonia", state="North Province",
        linkedin_url="https://www.linkedin.com/in/ada-quill-example",
        notes='Asked about the "lantern" demo, twice', hot_flag=True, scorable=True,
        consent_basis="consent", consent_method="explicit_toggle", notice_version="v1",
        consent_timestamp=at(1), captured_at=at(1),
    )
    # Event default, legitimate interest; a raw phone only.
    bram = Lead(
        event_id=event_id, captured_by=me, client_uuid=uuid.uuid4(),
        email="bram.tollen@example.com", first_name="Bram", last_name="Tollen",
        job_title="Archivist", company="Tollen Maps", phone_raw="(555) 010-0003",
        scorable=True, consent_basis="legitimate_interest", consent_method="event_default",
        notice_version="v1", captured_at=at(2),
    )
    # Event default with no lawful basis: the opt-in cell stays blank.
    cora = Lead(
        event_id=event_id, captured_by=me, client_uuid=uuid.uuid4(),
        email="cora.vane@example.com", first_name="Cora", last_name="Vane",
        company="Vane Weather", notes="No lawful basis set", scorable=True,
        consent_basis="none", consent_method="event_default", notice_version="v1",
        captured_at=at(3),
    )
    # Attendee-controlled text that a spreadsheet would execute or split.
    hostile = Lead(
        event_id=event_id, captured_by=me, client_uuid=uuid.uuid4(),
        email="hostile@example.com", first_name='=HYPERLINK("http://attacker.example")',
        last_name="Doe", job_title="-2+3", company="+SUM(1)", phone_raw="@cmd",
        country="\tTab", state="\rCarriage", notes="=2+2 inside notes\nline two",
        scorable=True, consent_basis="legitimate_interest", consent_method="event_default",
        notice_version="v1", captured_at=at(4),
    )
    # Neither of these reaches the CSV: no email, and a duplicate record.
    emailless = Lead(
        event_id=event_id, captured_by=me, client_uuid=uuid.uuid4(), first_name="Dov",
        last_name="Emailless", company="Nowhere Co", scorable=True,
        consent_basis="consent", consent_method="explicit_toggle", captured_at=at(5),
    )
    duplicate = Lead(
        event_id=event_id, captured_by=me, client_uuid=uuid.uuid4(),
        email="bram.tollen@example.com", first_name="Bram", last_name="Again",
        company="Tollen Maps", scorable=True, dedup_state="duplicate", captured_at=at(6),
    )
    db_session.add_all([ada, bram, cora, hostile, emailless, duplicate])
    await db_session.flush()
    db_session.add_all(
        [
            LeadCustomValue(
                lead_id=ada.id, event_custom_field_id=fields["booth_zone"], key="booth_zone",
                value="B",
            ),
            LeadCustomValue(
                lead_id=ada.id, event_custom_field_id=fields["interest"], key="interest",
                value=["lanterns", "wicks"],
            ),
        ]
    )
    await db_session.commit()
    return token, eid


async def test_csv_export_bytes_match_the_golden_literal(client, db_session):
    token, eid = await _seed(client, db_session)
    r = await client.get(f"/v1/events/{eid}/export?format=csv", headers=auth(token))
    assert r.status_code == 200, r.text
    assert r.headers["x-export-rows"] == "4"
    assert r.content == GOLDEN_CSV


# Everything before the leads. With Marketo off the stored campaign (none here) and no program;
# with a Checked program its name is the campaign (AI-4170).
GOLDEN_JSON_HEAD = (
    '{{"event_id":"{eid}","event_name":"Golden Booth","campaign_name":null,'
    '"event_description":null,"marketo_program_id":null,"marketo_program_name":null,'
    '"sfdc_campaign_id":null,"count":5,"leads":['
)
GOLDEN_JSON_HEAD_PROGRAM = (
    '{{"event_id":"{eid}","event_name":"Golden Booth","campaign_name":"evt_261118_example_summit",'
    '"event_description":null,"marketo_program_id":4821,'
    '"marketo_program_name":"evt_261118_example_summit","sfdc_campaign_id":"701000000000004821",'
    '"count":5,"leads":['
)


async def _json_head(client, token, eid) -> str:
    r = await client.get(f"/v1/events/{eid}/export?format=json", headers=auth(token))
    assert r.status_code == 200, r.text
    return r.content.decode()[: r.content.decode().index('"leads":[') + len('"leads":[')]


async def test_json_export_event_fields_match_the_golden_literal(client, db_session, monkeypatch):
    token, eid = await _seed(client, db_session)
    assert await _json_head(client, token, eid) == GOLDEN_JSON_HEAD.format(eid=eid)
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    await db_session.execute(
        text(
            "UPDATE event SET campaign_name = 'Free text', marketo_program_id = 4821, "
            "marketo_program_name = 'evt_261118_example_summit', "
            "marketo_sfdc_campaign_id = '701000000000004821', "
            "marketo_sfdc_campaign_name = '261118 evt_example_summit' WHERE id = :id"
        ),
        {"id": uuid.UUID(eid)},
    )
    await db_session.commit()
    assert await _json_head(client, token, eid) == GOLDEN_JSON_HEAD_PROGRAM.format(eid=eid)
    # The CSV carries no campaign, so its bytes stay the golden ones.
    r = await client.get(f"/v1/events/{eid}/export?format=csv", headers=auth(token))
    assert r.content == GOLDEN_CSV
