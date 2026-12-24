"""Consent model hardening (spec CON-1, CON-2, CON-6): edges the main consent tests leave open.

- Group holds for emails whose lowercase form differs between Python and Postgres. The group is
  `lower(email)` equality in the database (CON-6), so a decline must hold every lead in it
  whatever the characters are.
- Email corrections moving a lead into and out of a declined group.
- Notice input at the boundaries, and that a notice the database refuses is never an unhandled
  database error (the caller maps ConsentInvalid to 422; anything else is a 500).
- Event settings: reorder-only and clear-only changes.

Every notice here uses made-up wording that is not legal text; every person is fictional.
"""

import asyncio
import csv
import io
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from app.core import consent
from app.database import SessionLocal
from app.deps import CurrentUser
from app.models import AdminActivity, Lead
from tests.helpers import auth, create_event, otp_login

FICTIONAL = {
    "title": "Fictional booth notice",
    "body": "Made-up wording for automated tests.\nNot legal text.",
    "agree_label": "Sounds fine",
    "privacy_url": "https://privacy.example.test/fictional",
    "privacy_notice_version": "pn-hard-1",
}
DECIDED_AT = datetime(2026, 5, 4, 17, 5, tzinfo=UTC)


async def _setup(client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    me = uuid.UUID((await client.get("/v1/me", headers=auth(tok))).json()["id"])
    ev = uuid.UUID((await create_event(client, tok))["id"])
    return tok, CurrentUser(id=me, role="owner"), ev


async def _lead(client, tok, ev, email, **fields) -> uuid.UUID:
    cu = str(uuid.uuid4())
    r = await client.post(
        f"/v1/events/{ev}/leads",
        json={"client_uuid": cu, "captured_at": "2026-05-04T10:00:00-07:00",
              "source_type": "manual", "email": email, "last_name": "Fictional",
              "company": "Test Co", **fields},
        headers={**auth(tok), "Idempotency-Key": cu},
    )
    assert r.status_code == 201, r.text
    return uuid.UUID(r.json()["id"])


async def _row(lead_id) -> Lead:
    async with SessionLocal() as db:
        return (await db.execute(select(Lead).where(Lead.id == lead_id))).scalar_one()


async def _declined_duplicate_of(primary: Lead, user_id) -> uuid.UUID:
    """A photo-duplicate record of the same person with the byte-identical stored email,
    declined on the attendee screen: the shape `seed_declined_group` uses."""
    async with SessionLocal() as db, db.begin():
        dup = Lead(
            event_id=primary.event_id, captured_by=user_id, client_uuid=uuid.uuid4(),
            email=primary.email, last_name="Duplicate", company="Test Co", scorable=True,
            dedup_state="duplicate", consent_decision="declined",
            consent_method="attendee_screen", consent_basis="none",
            captured_at=datetime(2026, 5, 4, 17, 9, tzinfo=UTC),
        )
        db.add(dup)
    return dup.id


async def _holds(ids) -> dict:
    async with SessionLocal() as db:
        rows = (await db.execute(select(Lead).where(Lead.id.in_(ids)))).scalars().all()
        return await consent.processing_holds(db, rows)


async def _csv_opt_ins(client, tok, ev) -> dict[str, str]:
    r = await client.get(f"/v1/events/{ev}/export?format=csv", headers=auth(tok))
    assert r.status_code == 200, r.text
    return {row["Email"]: row["List Upload Opt-In"] for row in csv.DictReader(io.StringIO(r.text))}


# --- group holds across case-folding rules (CON-6) ------------------------------------------ #

# ASCII is the control: Python and Postgres agree, so this case proves the setup is right.
# The others are real addresses an internationalized EmailStr accepts, where Python's
# str.lower() and Postgres lower() (libc, en_US.UTF-8 here and in the postgres image) disagree:
# - final sigma: Python lowers a word-final 'Σ' to 'ς', Postgres to 'σ'.
# - dotted capital I: Python lowers 'İ' to 'i' + U+0307 (two code points), Postgres to 'i'.
GROUP_EMAILS = {
    "ascii": "Sam.Group@example.com",
    "final_sigma": "ΚΩΣΤΑΣ@example.com",
    "dotted_capital_i": "İLKER@example.com",
}


async def _raw_primary(ev, user_id, email) -> Lead:
    """A primary stored with its email exactly as given. Every current write path lowercases
    with Python first, but the column holds whatever older builds, imports, or direct writes put
    there; `seed_declined_group` stores a mixed-case address the same way."""
    async with SessionLocal() as db, db.begin():
        lead = Lead(
            event_id=ev, captured_by=user_id, client_uuid=uuid.uuid4(), email=email,
            last_name="Primary", company="Test Co", scorable=True,
            consent_basis="legitimate_interest", notice_version="v1",
            captured_at=datetime(2026, 5, 4, 17, 1, tzinfo=UTC),
        )
        db.add(lead)
    return lead


@pytest.mark.parametrize("email", list(GROUP_EMAILS.values()), ids=list(GROUP_EMAILS))
async def test_a_declined_duplicate_with_the_identical_email_holds_the_primary(client, email):
    """Two records of one person, byte-identical stored email, same event: the duplicate's
    decline must hold the primary (spec CON-6 'a declined anywhere in the group holds the
    primary'). Identical strings are in one group under any case-folding rule, so this does not
    depend on how the maker chooses to fold."""
    tok, owner, ev = await _setup(client)
    primary = await _raw_primary(ev, owner.id, email)
    declined = await _declined_duplicate_of(primary, owner.id)

    holds = await _holds([primary.id, declined])
    assert holds[declined] == "consent_declined"
    assert holds[primary.id] is not None, (
        f"the primary {email!r} is processable although a lead with the identical email in its "
        "event declined"
    )
    assert await _csv_opt_ins(client, tok, ev) == {email: ""}


@pytest.mark.parametrize("email", list(GROUP_EMAILS.values()), ids=list(GROUP_EMAILS))
async def test_an_ingested_unicode_email_is_stored_folded_so_its_group_holds(client, email):
    """Regression for the path the app writes today: ingest lowercases with Python, so the
    stored value is already folded and Postgres lower() leaves it unchanged."""
    tok, owner, ev = await _setup(client)
    primary = await _row(await _lead(client, tok, ev, email))
    assert primary.email == primary.email.lower()
    declined = await _declined_duplicate_of(primary, owner.id)
    holds = await _holds([primary.id, declined])
    assert holds == {primary.id: "consent_declined_group", declined: "consent_declined"}


async def test_an_emailless_lead_is_never_held_by_someone_elses_decline(client):
    tok, owner, ev = await _setup(client)
    primary = await _row(await _lead(client, tok, ev, "pat.decline@example.com"))
    await _declined_duplicate_of(primary, owner.id)
    cu = str(uuid.uuid4())
    r = await client.post(
        f"/v1/events/{ev}/leads",
        json={"client_uuid": cu, "captured_at": "2026-05-04T10:00:00-07:00",
              "source_type": "manual", "last_name": "Nomail", "company": "Test Co"},
        headers={**auth(tok), "Idempotency-Key": cu},
    )
    assert r.status_code == 201, r.text
    nomail = uuid.UUID(r.json()["id"])
    holds = await _holds([nomail, primary.id])
    assert holds == {nomail: None, primary.id: "consent_declined_group"}


async def test_one_batch_across_events_keeps_each_events_mode_and_groups(client):
    tok, owner, ev = await _setup(client)
    other = uuid.UUID((await create_event(client, tok, name="Attendee Booth"))["id"])
    notice = await _create(owner)  # an attendee consent event needs an active notice
    async with SessionLocal() as db, db.begin():
        await consent.set_event_consent(
            db, actor=owner, request_id="t", event_id=other, mode="attendee_opt_in",
            notice_ids=[notice.id],
        )
    here = await _row(await _lead(client, tok, ev, "same.person@example.com"))
    there = await _lead(client, tok, other, "same.person@example.com")
    await _declined_duplicate_of(here, owner.id)
    # The decline is in `ev` only; `other` holds its lead for its own reason (its mode).
    assert await _holds([here.id, there]) == {
        here.id: "consent_declined_group",
        there: "consent_not_asked",
    }


async def test_an_email_correction_moves_the_lead_into_and_out_of_a_declined_group(client):
    """correct() changes the email; the hold must follow the group the lead is in now. This
    needs no Marketo table: holds are computed at read time."""
    tok, owner, ev = await _setup(client)
    # The decline sits on a photo-duplicate record whose primary was later corrected away, so
    # no primary owns the address and correct() lets another lead take it.
    owner_of_address = await _row(await _lead(client, tok, ev, "said.no@example.com"))
    declined = await _declined_duplicate_of(owner_of_address, owner.id)
    r = await client.patch(f"/v1/leads/{owner_of_address.id}",
                           json={"email": "real.address@example.com"}, headers=auth(tok))
    assert r.status_code == 200, r.text
    mover = await _lead(client, tok, ev, "fresh.start@example.com")
    assert await _holds([mover, owner_of_address.id]) == {
        mover: None, owner_of_address.id: None,
    }

    # Case differs from the declined record's; the group is case-insensitive.
    r = await client.patch(f"/v1/leads/{mover}", json={"email": "Said.No@example.com"},
                           headers=auth(tok))
    assert r.status_code == 200, r.text
    assert await _holds([mover]) == {mover: "consent_declined_group"}

    r = await client.patch(f"/v1/leads/{mover}", json={"email": "elsewhere@example.com"},
                           headers=auth(tok))
    assert r.status_code == 200, r.text
    assert await _holds([mover]) == {mover: None}
    # The declined record itself is untouched by the other lead's moves.
    assert (await _row(declined)).consent_decision == "declined"


async def test_a_refused_grant_after_a_decline_writes_nothing(client):
    tok, owner, ev = await _setup(client)
    lead_id = await _lead(client, tok, ev, "firm.no@example.com")
    async with SessionLocal() as db, db.begin():
        await consent.record_decision(
            db, actor=owner, request_id="t", lead_id=lead_id, decision="declined",
            method="admin_declined", notice_id=None, decided_at=None,
        )
    before = await _row(lead_id)
    async with SessionLocal() as db:
        activity_before = len((await db.execute(select(AdminActivity))).scalars().all())
    async with SessionLocal() as db:
        await db.begin()
        with pytest.raises(consent.ConsentDeclined) as refused:
            await consent.record_decision(
                db, actor=owner, request_id="t", lead_id=lead_id, decision="granted",
                method="attendee_screen_later", notice_id=None, decided_at=DECIDED_AT,
            )
        # The docstring's contract: the locked row is readable before the transaction ends.
        assert (refused.value.lead.id, refused.value.lead.consent_decision) == (
            lead_id, "declined",
        )
        await db.rollback()
    after = await _row(lead_id)
    assert (after.consent_decision, after.consent_method, after.updated_at) == (
        before.consent_decision, before.consent_method, before.updated_at,
    )
    async with SessionLocal() as db:
        assert len((await db.execute(select(AdminActivity))).scalars().all()) == activity_before


# --- notices at the boundaries (CON-1) ------------------------------------------------------ #


async def _create(owner, **over):
    values = {"region_key": "eu", "version": f"v-{uuid.uuid4().hex[:8]}", **FICTIONAL, **over}
    async with SessionLocal() as db, db.begin():
        return await consent.create_notice(db, actor=owner, request_id="t", **values)


async def test_notice_limits_are_inclusive_and_count_characters_not_bytes(client):
    _, owner, _ = await _setup(client)
    notice = await _create(
        owner, region_key="a" * 24, title="é" * 120, body="ü" * 4000, agree_label="ß" * 200,
        version="ν" * 40, privacy_notice_version="π" * 40,
        privacy_url="https://privacy.example.test/" + "x" * (2048 - 29),
    )
    assert len(notice.title) == 120 and len(notice.body) == 4000
    assert len(notice.privacy_url) == 2048
    with pytest.raises(consent.ConsentInvalid, match="at most 2048"):
        await _create(owner, privacy_url="https://privacy.example.test/" + "x" * (2049 - 29))
    with pytest.raises(consent.ConsentInvalid, match="at most 200"):
        await _create(owner, agree_label="ß" * 201)


async def test_notice_body_keeps_newlines_and_refuses_other_control_or_format_characters(client):
    _, owner, _ = await _setup(client)
    notice = await _create(owner, body="  first line\r\nsecond line 🙂\n  ")
    assert notice.body == "first line\nsecond line 🙂"  # CRLF normalized, ends stripped
    for hostile in ("lone\rcarriage", "tab\tinside", "zero​width", "bidi‮flip"):
        with pytest.raises(consent.ConsentInvalid, match="control characters"):
            await _create(owner, body=hostile)
    with pytest.raises(consent.ConsentInvalid, match="Enter the notice text"):
        await _create(owner, body="\r\n  \n")


@pytest.mark.parametrize(
    "url",
    [
        "HTTPS://privacy.example.test/fictional",
        "Https://privacy.example.test/fictional",
    ],
)
async def test_a_notice_url_is_accepted_or_refused_never_an_unhandled_database_error(
    client, url
):
    """`urlsplit` lowercases the scheme, so the Python check passes an upper-case `HTTPS://`;
    the table's CHECK (privacy_url LIKE 'https://%') is case-sensitive. Whichever way the maker
    resolves it (accept and store, normalize, or refuse with a sentence), create_notice must not
    leak the CHECK violation: the portal route would answer it with a 500."""
    _, owner, _ = await _setup(client)
    try:
        notice = await _create(owner, privacy_url=url)
    except consent.ConsentInvalid:
        return
    except DBAPIError as exc:  # IntegrityError is a DBAPIError
        pytest.fail(f"create_notice leaked a database error for {url!r}: {exc.orig!r}")
    assert notice.privacy_url.lower().startswith("https://")


async def test_region_key_is_trimmed_and_unicode_lookalikes_are_refused(client):
    _, owner, _ = await _setup(client)
    assert (await _create(owner, region_key="  us-ca ")).region_key == "us-ca"
    for bad in ("eu-", "-eu", "eu_west", "ëu", "eu west", ""):
        with pytest.raises(consent.ConsentInvalid, match="region key"):
            await _create(owner, region_key=bad)


async def test_two_concurrent_creates_of_one_region_version_leave_one_and_refuse_the_other(
    client,
):
    """Both pass the pre-check before either commits; the unique constraint decides. The loser
    must get the same user-facing refusal as the sequential case, not a database error."""
    _, owner, _ = await _setup(client)
    values = {"region_key": "eu", "version": "race-1", **FICTIONAL}

    async def second():
        async with SessionLocal() as db, db.begin():
            return await consent.create_notice(db, actor=owner, request_id="t", **values)

    db = SessionLocal()
    try:
        await db.begin()
        await consent.create_notice(db, actor=owner, request_id="t", **values)
        blocked = asyncio.create_task(second())
        for _ in range(200):
            async with SessionLocal() as probe:
                waiting = (
                    await probe.execute(
                        text(
                            "SELECT count(*) FROM pg_stat_activity "
                            "WHERE datname = current_database() "
                            "AND wait_event_type = 'Lock' AND state = 'active'"
                        )
                    )
                ).scalar_one()
            if waiting or blocked.done():
                break
            await asyncio.sleep(0.05)
        assert not blocked.done(), "the second create did not wait on the first's unique key"
        await db.commit()
    finally:
        await db.close()
    [outcome] = await asyncio.wait_for(asyncio.gather(blocked, return_exceptions=True), 20)
    assert isinstance(outcome, consent.ConsentInvalid), repr(outcome)
    assert "already has a notice with that version" in str(outcome)
    async with SessionLocal() as db:
        count = (
            await db.execute(
                text("SELECT count(*) FROM consent_notice WHERE region_key = 'eu' "
                     "AND version = 'race-1'")
            )
        ).scalar_one()
    assert count == 1


# --- event settings (CON-2) ----------------------------------------------------------------- #


async def test_reordering_or_clearing_notices_is_a_change_and_bumps_the_revision(client):
    _, owner, ev = await _setup(client)
    eu, uk = await _create(owner, region_key="eu"), await _create(owner, region_key="uk")

    async def set_(ids, mode="attendee_opt_in"):
        async with SessionLocal() as db, db.begin():
            event = await consent.set_event_consent(
                db, actor=owner, request_id="t", event_id=ev, mode=mode, notice_ids=ids,
            )
            return event.configuration_revision, [
                n.id for n in await consent.event_notices(db, ev)
            ]

    first_revision, order = await set_([eu.id, uk.id])
    assert order == [eu.id, uk.id]
    revision, order = await set_([uk.id, eu.id])  # same set, new default region
    assert (revision, order) == (first_revision + 1, [uk.id, eu.id])
    # Clearing needs the event-default mode: an attendee event needs an active notice.
    revision, order = await set_([], "event_default")
    assert (revision, order) == (first_revision + 2, [])
    async with SessionLocal() as db:
        rows = (
            await db.execute(
                select(AdminActivity)
                .where(AdminActivity.action == "event.consent_changed")
                .order_by(AdminActivity.occurred_at)
            )
        ).scalars().all()
    assert [row.changed_fields for row in rows] == [
        ["consent_mode", "consent_notices"], ["consent_notices"],
        ["consent_mode", "consent_notices"],
    ]
    assert [row.counts for row in rows] == [{"notices": 2}, {"notices": 2}, {"notices": 0}]
