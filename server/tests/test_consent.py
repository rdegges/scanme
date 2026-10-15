"""Consent model (spec CON-1–CON-4, CON-6 holds): notices, event settings, the legacy toggle at
ingest, the decision transition table, evidence invariants, holds, and the group re-check calls.

Every notice here uses made-up wording that is not, and must not look like, real legal text.
Two-transaction races live in test_consent_races.py; exports in test_consent_export.py.
"""

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import event as sa_event
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError

from app.core import company, consent
from app.core import events as event_ops
from app.core import leads as lead_ops
from app.database import SessionLocal, engine
from app.deps import CurrentUser
from app.models import AdminActivity, ConsentNotice, Event, Lead
from tests.helpers import auth, create_event, otp_login, seed_declined_group

FICTIONAL = {
    "title": "Fictional booth notice",
    "body": "Made-up wording for automated tests.\nNot legal text.",
    "agree_label": "Sounds fine",
    "privacy_url": "https://privacy.example.test/fictional",
    "privacy_notice_version": "pn-test-1",
}
T0 = datetime(2026, 5, 4, 17, 0, tzinfo=UTC)
T1 = datetime(2026, 5, 4, 17, 5, tzinfo=UTC)


async def _setup(client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    me = uuid.UUID((await client.get("/v1/me", headers=auth(tok))).json()["id"])
    ev = uuid.UUID((await create_event(client, tok))["id"])
    return tok, CurrentUser(id=me, role="owner"), ev


async def _member(client):
    tok = (await otp_login(client, "member@example.com"))["access_token"]
    me = uuid.UUID((await client.get("/v1/me", headers=auth(tok))).json()["id"])
    return tok, CurrentUser(id=me, role="member")


async def _notice(actor, region="eu", version="test-1", **over) -> ConsentNotice:
    async with SessionLocal() as db, db.begin():
        return await consent.create_notice(
            db, actor=actor, request_id="t", region_key=region, version=version,
            **{**FICTIONAL, **over},
        )


async def _lead(client, tok, ev, **fields) -> uuid.UUID:
    cu = str(uuid.uuid4())
    body = {
        "client_uuid": cu, "captured_at": "2026-05-04T10:00:00-07:00", "source_type": "manual",
        "email": f"{cu[:8]}@example.com", "last_name": "Fictional", "company": "Test Co",
        **fields,
    }
    r = await client.post(
        f"/v1/events/{ev}/leads", json=body, headers={**auth(tok), "Idempotency-Key": cu}
    )
    assert r.status_code == 201, r.text
    return uuid.UUID(r.json()["id"])


async def _row(lead_id) -> Lead:
    async with SessionLocal() as db:
        return (await db.execute(select(Lead).where(Lead.id == lead_id))).scalar_one()


async def _set(lead_id, **values) -> None:
    async with SessionLocal() as db, db.begin():
        await db.execute(update(Lead).where(Lead.id == lead_id).values(**values))


async def _decide(actor, lead_id, decision, *, method="attendee_screen", notice_id=None,
                  decided_at=T1) -> consent.Decision:
    async with SessionLocal() as db, db.begin():
        return await consent.record_decision(
            db, actor=actor, request_id="t", lead_id=lead_id, decision=decision,
            method=method, notice_id=notice_id, decided_at=decided_at,
        )


async def _set_mode(actor, ev, mode, notice_ids=()):
    async with SessionLocal() as db, db.begin():
        return await consent.set_event_consent(
            db, actor=actor, request_id="t", event_id=ev, mode=mode, notice_ids=list(notice_ids)
        )


async def _holds(leads) -> dict:
    async with SessionLocal() as db:
        rows = (await db.execute(select(Lead).where(Lead.id.in_(leads)))).scalars().all()
        return await consent.processing_holds(db, rows)


def _evidence(lead: Lead) -> tuple:
    return (
        lead.consent_decision, lead.consent_method, lead.consent_basis, lead.consent_notice_id,
        lead.consent_timestamp, lead.consent_decided_by, lead.consent_recorded_at,
        lead.updated_at,
    )


async def _activity(action) -> list[AdminActivity]:
    async with SessionLocal() as db:
        return list(
            (await db.execute(select(AdminActivity).where(AdminActivity.action == action)))
            .scalars()
            .all()
        )


# --- notices (CON-1) ------------------------------------------------------------------------ #


async def test_create_notice_stores_fields_and_records_names_only(client):
    _, owner, _ = await _setup(client)
    notice = await _notice(owner)
    assert (notice.region_key, notice.version, notice.retired_at) == ("eu", "test-1", None)
    assert notice.body == FICTIONAL["body"] and notice.created_by == owner.id
    [row] = await _activity("consent_notice.created")
    assert row.target_type == "consent_notice" and row.target_id == notice.id
    dumped = repr((row.changed_fields, row.counts))
    for value in FICTIONAL.values():
        assert value not in dumped  # payload-free: field names only, never notice text


@pytest.mark.parametrize(
    ("over", "message"),
    [
        ({"region_key": "EU"}, "region key"),
        ({"region_key": "a" * 25}, "region key"),
        ({"region_key": "eu--west"}, "region key"),
        ({"privacy_url": "http://privacy.example.test/x"}, "https URL"),
        ({"privacy_url": "https://"}, "https URL"),
        ({"title": "x" * 121}, "at most 120"),
        ({"body": "x" * 4001}, "at most 4000"),
        ({"agree_label": " "}, "Enter the agree button label"),
        ({"title": "two\nlines"}, "control characters"),
        ({"version": "v" * 41}, "at most 40"),
    ],
)
async def test_create_notice_refuses_invalid_input(client, over, message):
    _, owner, _ = await _setup(client)
    over = dict(over)
    kwargs = {"region": over.pop("region_key", "eu"), **over}
    with pytest.raises(consent.ConsentInvalid, match=message):
        await _notice(owner, **kwargs)


async def test_versions_are_unique_per_region_only(client):
    _, owner, _ = await _setup(client)
    await _notice(owner, region="eu", version="test-1")
    await _notice(owner, region="uk", version="test-1")
    with pytest.raises(consent.ConsentInvalid, match="already has a notice"):
        await _notice(owner, region="eu", version="test-1")


async def test_a_notice_row_cannot_change_or_disappear_except_retirement(client):
    _, owner, _ = await _setup(client)
    notice = await _notice(owner)
    for statement in (
        "UPDATE consent_notice SET title = 'changed' WHERE id = :id",
        "UPDATE consent_notice SET privacy_url = 'https://other.example.test' WHERE id = :id",
        "DELETE FROM consent_notice WHERE id = :id",
    ):
        async with SessionLocal() as db:
            with pytest.raises(DBAPIError, match="consent notices"):
                await db.execute(text(statement), {"id": notice.id})
    async with SessionLocal() as db, db.begin():
        retired = await consent.retire_notice(db, actor=owner, request_id="t", notice_id=notice.id)
        first = retired.retired_at
    assert first is not None
    async with SessionLocal() as db, db.begin():  # retiring again changes nothing
        again = await consent.retire_notice(db, actor=owner, request_id="t", notice_id=notice.id)
    assert again.retired_at == first
    assert len(await _activity("consent_notice.retired")) == 1
    async with SessionLocal() as db:
        with pytest.raises(DBAPIError, match="consent notices"):
            await db.execute(
                text("UPDATE consent_notice SET retired_at = now() WHERE id = :id"),
                {"id": notice.id},
            )
    with pytest.raises(consent.NoticeNotFound):
        async with SessionLocal() as db, db.begin():
            await consent.retire_notice(db, actor=owner, request_id="t", notice_id=uuid.uuid4())


async def test_company_privacy_url_edit_leaves_the_notice_row_byte_identical(client):
    _, owner, _ = await _setup(client)
    async with SessionLocal() as db, db.begin():
        await company.save(
            db, actor_id=owner.id, request_id="t", expected_revision=0,
            changes={"privacy_policy_url": FICTIONAL["privacy_url"]},
        )
    notice = await _notice(owner)  # the portal pre-fills the company URL; the row stores it

    async def row_bytes():
        async with SessionLocal() as db:
            return (
                await db.execute(
                    text("SELECT to_jsonb(n)::text FROM consent_notice n WHERE id = :id"),
                    {"id": notice.id},
                )
            ).scalar_one()

    before = await row_bytes()
    async with SessionLocal() as db, db.begin():
        await company.save(
            db, actor_id=owner.id, request_id="t", expected_revision=1,
            changes={"privacy_policy_url": "https://changed.example.test/new"},
        )
    assert await row_bytes() == before
    assert FICTIONAL["privacy_url"] in before


# --- event settings (CON-2) ----------------------------------------------------------------- #


async def test_event_consent_settings_order_notices_and_never_rewrite_leads(client):
    tok, owner, ev = await _setup(client)
    lead_id = await _lead(client, tok, ev)
    before = _evidence(await _row(lead_id))
    eu, uk = await _notice(owner, "eu"), await _notice(owner, "uk")
    revision = (await _set_mode(owner, ev, "event_default")).configuration_revision
    event = await _set_mode(owner, ev, "attendee_opt_in", [uk.id, eu.id, uk.id])
    assert event.consent_mode == "attendee_opt_in"
    assert event.configuration_revision == revision + 1
    async with SessionLocal() as db:
        assert [n.id for n in await consent.event_notices(db, ev)] == [uk.id, eu.id]
    [row] = await _activity("event.consent_changed")
    assert row.changed_fields == ["consent_mode", "consent_notices"]
    assert row.counts == {"notices": 2}
    assert _evidence(await _row(lead_id)) == before  # configuration never rewrites evidence
    # The same settings again change nothing: no revision, no activity.
    again = await _set_mode(owner, ev, "attendee_opt_in", [uk.id, eu.id])
    assert again.configuration_revision == revision + 1
    assert len(await _activity("event.consent_changed")) == 1


async def test_event_consent_settings_refuse_bad_input(client):
    _, owner, ev = await _setup(client)
    notice = await _notice(owner)
    async with SessionLocal() as db, db.begin():
        await consent.retire_notice(db, actor=owner, request_id="t", notice_id=notice.id)
    with pytest.raises(consent.ConsentInvalid, match="retired"):
        await _set_mode(owner, ev, "attendee_opt_in", [notice.id])
    with pytest.raises(consent.ConsentInvalid, match="does not exist"):
        await _set_mode(owner, ev, "attendee_opt_in", [uuid.uuid4()])
    with pytest.raises(consent.ConsentInvalid, match="consent mode"):
        await _set_mode(owner, ev, "screen_maybe")
    with pytest.raises(event_ops.EventChanged):
        async with SessionLocal() as db, db.begin():
            await consent.set_event_consent(
                db, actor=owner, request_id="t", event_id=ev, mode="attendee_opt_in",
                notice_ids=[], expected_revision=999,
            )


# --- the legacy toggle at ingest (CON-3) ---------------------------------------------------- #


async def test_legacy_toggle_on_an_event_default_event_is_a_rep_attested_grant(client):
    tok, owner, ev = await _setup(client)
    lead = await _row(await _lead(client, tok, ev, opted_in=True))
    assert (lead.consent_decision, lead.consent_method, lead.consent_basis) == (
        "granted", "legacy_toggle", "consent",
    )
    assert lead.consent_notice_id is None  # no notice was shown
    assert lead.consent_decided_by == owner.id and lead.consent_recorded_at is not None
    plain = await _row(await _lead(client, tok, ev))
    assert (plain.consent_decision, plain.consent_method, plain.consent_basis) == (
        "not_asked", "event_default", "legitimate_interest",
    )
    assert plain.consent_decided_by is None and plain.consent_recorded_at is None
    assert await _holds([lead.id, plain.id]) == {lead.id: None, plain.id: None}


async def test_legacy_toggle_on_an_attendee_opt_in_event_is_held(client):
    tok, owner, ev = await _setup(client)
    await _set_mode(owner, ev, "attendee_opt_in", [(await _notice(owner)).id])
    toggled = await _row(await _lead(client, tok, ev, opted_in=True))
    assert (toggled.consent_decision, toggled.consent_method, toggled.consent_basis) == (
        "pending", "legacy_toggle", "none",
    )
    # The event basis and a client-supplied basis do not apply in attendee mode.
    untouched = await _row(await _lead(client, tok, ev, consent_basis="consent"))
    assert (untouched.consent_decision, untouched.consent_method, untouched.consent_basis) == (
        "not_asked", "event_default", "none",
    )
    assert await _holds([toggled.id, untouched.id]) == {
        toggled.id: "consent_pending",
        untouched.id: "consent_not_asked",
    }


# --- the transition table (CON-4) ----------------------------------------------------------- #

_FROM = {
    "not_asked": {},
    "pending": {"consent_decision": "pending", "consent_basis": "none"},
    "granted": {"consent_decision": "granted", "consent_basis": "consent", "consent_timestamp": T0},
    "declined": {"consent_decision": "declined", "consent_basis": "none"},
    # Written by a pre-0019 build during a deploy: read exactly like a legacy grant.
    "explicit_toggle": {"consent_method": "explicit_toggle", "consent_basis": "consent"},
}
_MATRIX = {
    ("not_asked", "pending"): "changed",
    ("not_asked", "granted"): "changed",
    ("not_asked", "declined"): "changed",
    ("pending", "pending"): "noop",
    ("pending", "granted"): "changed",
    ("pending", "declined"): "changed",
    ("granted", "pending"): "noop",
    ("granted", "granted"): "noop",  # keeps the first evidence
    ("granted", "declined"): "changed",
    ("declined", "pending"): "refused",
    ("declined", "granted"): "refused",
    ("declined", "declined"): "noop",
    ("explicit_toggle", "pending"): "noop",
    ("explicit_toggle", "granted"): "noop",
    ("explicit_toggle", "declined"): "changed",
}


@pytest.mark.parametrize(("start", "decision"), list(_MATRIX))
async def test_transition_table(client, start, decision):
    tok, owner, ev = await _setup(client)
    first, second = await _notice(owner, version="test-1"), await _notice(owner, version="test-2")
    lead_id = await _lead(client, tok, ev)
    values = dict(_FROM[start])
    if start in ("pending", "granted", "declined"):
        values.update(consent_method="attendee_screen")
    if start == "granted":
        values.update(consent_notice_id=first.id)
    await _set(lead_id, **values)
    before = await _row(lead_id)
    expected = _MATRIX[(start, decision)]
    if expected == "refused":
        with pytest.raises(consent.ConsentDeclined):
            await _decide(owner, lead_id, decision, notice_id=second.id)
        assert _evidence(await _row(lead_id)) == _evidence(before)
        return
    result = await _decide(owner, lead_id, decision, notice_id=second.id)
    after = await _row(lead_id)
    assert result.changed is (expected == "changed") and result.warnings == ()
    if expected == "noop":
        assert _evidence(after) == _evidence(before)
        return
    assert (after.consent_decision, after.consent_method) == (decision, "attendee_screen")
    assert after.consent_basis == ("consent" if decision == "granted" else "none")
    assert (after.consent_notice_id, after.consent_timestamp) == (second.id, T1)
    assert after.consent_decided_by == owner.id and after.consent_recorded_at is not None
    assert after.updated_at > before.updated_at


async def test_a_lost_response_replay_of_a_grant_succeeds_without_a_change(client):
    tok, owner, ev = await _setup(client)
    notice = await _notice(owner)
    lead_id = await _lead(client, tok, ev)
    assert (await _decide(owner, lead_id, "granted", notice_id=notice.id)).changed
    stored = _evidence(await _row(lead_id))
    replay = await _decide(owner, lead_id, "granted", notice_id=notice.id)
    assert not replay.changed and _evidence(replay.lead) == stored
    assert _evidence(await _row(lead_id)) == stored


async def test_a_later_decision_is_stamped_with_the_teammate_who_recorded_it(client):
    tok, owner, ev = await _setup(client)
    _, member = await _member(client)
    notice = await _notice(owner)
    lead_id = await _lead(client, tok, ev)
    await _decide(member, lead_id, "granted", method="attendee_screen_later", notice_id=notice.id)
    lead = await _row(lead_id)
    assert (lead.consent_method, lead.consent_decided_by) == ("attendee_screen_later", member.id)
    assert lead.consent_timestamp == T1  # the device's decision time, not the server's
    assert lead.consent_recorded_at != T1


async def test_record_decision_refuses_unknown_inputs(client):
    tok, owner, ev = await _setup(client)
    lead_id = await _lead(client, tok, ev)
    for decision, method in (
        ("not_asked", "attendee_screen"),
        ("granted", "legacy_toggle"),
        ("granted", "explicit_toggle"),
        ("granted", "admin_declined"),
        ("pending", "duplicate_capture_declined"),
    ):
        with pytest.raises(ValueError):
            await _decide(owner, lead_id, decision, method=method)
    with pytest.raises(lead_ops.LeadNotFound):
        await _decide(owner, uuid.uuid4(), "declined")


# --- evidence invariants (CON-3) ------------------------------------------------------------ #


@pytest.mark.parametrize("missing", ["notice", "unknown_notice", "decided_at"])
async def test_a_grant_with_incomplete_evidence_is_stored_as_pending(client, missing):
    tok, owner, ev = await _setup(client)
    notice = await _notice(owner)
    lead_id = await _lead(client, tok, ev)
    notice_id = {"notice": None, "unknown_notice": uuid.uuid4()}.get(missing, notice.id)
    decided_at = None if missing == "decided_at" else T1
    result = await _decide(owner, lead_id, "granted", notice_id=notice_id, decided_at=decided_at)
    assert result.changed and result.warnings == (consent.EVIDENCE_INCOMPLETE,)
    lead = await _row(lead_id)
    assert (lead.consent_decision, lead.consent_basis) == ("pending", "none")
    assert lead.consent_notice_id == (notice.id if missing == "decided_at" else None)
    assert await _holds([lead_id]) == {lead_id: "consent_pending"}


@pytest.mark.parametrize("method", ["attendee_screen", "attendee_screen_later"])
async def test_a_decline_with_incomplete_evidence_is_still_terminal(client, method):
    tok, owner, ev = await _setup(client)
    lead_id = await _lead(client, tok, ev)
    result = await _decide(owner, lead_id, "declined", method=method, notice_id=uuid.uuid4(),
                           decided_at=None)
    assert result.changed and result.warnings == (consent.EVIDENCE_INCOMPLETE,)
    lead = await _row(lead_id)
    assert (lead.consent_decision, lead.consent_method, lead.consent_notice_id) == (
        "declined", method, None,
    )
    with pytest.raises(consent.ConsentDeclined):
        await _decide(owner, lead_id, "granted", notice_id=(await _notice(owner)).id)


async def test_ingest_style_evidence_accepts_a_retired_or_unassigned_notice(client):
    tok, owner, ev = await _setup(client)
    notice = await _notice(owner)  # never assigned to the event
    async with SessionLocal() as db, db.begin():
        await consent.retire_notice(db, actor=owner, request_id="t", notice_id=notice.id)
    lead_id = await _lead(client, tok, ev)
    result = await _decide(owner, lead_id, "granted", notice_id=notice.id)
    assert result.warnings == () and (await _row(lead_id)).consent_decision == "granted"


# --- declines, duplicates, and activity ----------------------------------------------------- #


async def test_an_admin_decline_is_recorded_and_a_member_decline_is_not(client):
    tok, owner, ev = await _setup(client)
    _, member = await _member(client)
    first, second = await _lead(client, tok, ev), await _lead(client, tok, ev)
    await _decide(owner, first, "declined", method="admin_declined", notice_id=None,
                  decided_at=None)
    await _decide(member, second, "declined", method="attendee_screen_later",
                  notice_id=None, decided_at=None)
    [row] = await _activity("lead.consent_declined")
    assert (row.target_type, row.target_id, row.actor_id) == ("lead", first, owner.id)
    assert row.changed_fields == [] and row.counts == {}


async def test_a_duplicate_decline_lands_on_the_primary_and_a_grant_never_upgrades(client):
    tok, owner, ev = await _setup(client)
    _, member = await _member(client)
    notice = await _notice(owner)
    primary = await _lead(client, tok, ev)
    before = _evidence(await _row(primary))
    async with SessionLocal() as db, db.begin():
        granted = await consent.apply_duplicate_submission(
            db, actor=member, request_id="t", primary_id=primary, decision="granted",
            notice_id=notice.id, decided_at=T1,
        )
    assert granted is None
    assert _evidence(await _row(primary)) == before
    async with SessionLocal() as db, db.begin():
        result = await consent.apply_duplicate_submission(
            db, actor=member, request_id="t", primary_id=primary, decision="declined"
        )
    assert result.changed
    lead = await _row(primary)
    assert (lead.consent_decision, lead.consent_method, lead.consent_decided_by) == (
        "declined", "duplicate_capture_declined", member.id,
    )


# --- processing holds (CON-6) --------------------------------------------------------------- #


async def test_hold_values_are_exactly_the_documented_set(client, db_session):
    tok, owner, ev = await _setup(client)
    attendee = (await create_event(client, tok, name="Attendee Booth"))["id"]
    await _set_mode(owner, uuid.UUID(attendee), "attendee_opt_in", [(await _notice(owner)).id])
    leads = {
        "li": await _lead(client, tok, ev),
        "none": await _lead(client, tok, ev, consent_basis="none"),
        "pending": await _lead(client, tok, ev),
        "declined": await _lead(client, tok, ev),
        "granted": await _lead(client, tok, ev),
        "not_asked": await _lead(client, tok, attendee),
        "toggle_old": await _lead(client, tok, attendee),
    }
    await _set(leads["pending"], consent_decision="pending", consent_method="attendee_screen")
    await _set(leads["declined"], consent_decision="declined", consent_method="attendee_screen")
    await _set(leads["granted"], consent_decision="granted", consent_method="attendee_screen")
    await _set(leads["toggle_old"], consent_method="explicit_toggle", consent_basis="consent")
    group = await seed_declined_group(db_session, ev, owner.id)
    ids = [*leads.values(), *(lead.id for lead in group.values())]
    holds = await _holds(ids)
    assert {name: holds[lead_id] for name, lead_id in leads.items()} == {
        "li": None,
        "none": "consent",
        "pending": "consent_pending",
        "declined": "consent_declined",
        "granted": None,
        "not_asked": "consent_not_asked",
        "toggle_old": None,  # explicit_toggle/not_asked reads as legacy_toggle/granted
    }
    assert {name: holds[lead.id] for name, lead in group.items()} == {
        "primary": "consent_declined_group",
        "declined": "consent_declined",
        "control": None,
        "elsewhere": None,
    }
    assert set(holds.values()) == set(consent.HOLDS) | {None}
    assert len(consent.HOLDS) == len(set(consent.HOLDS)) == 5


async def test_holds_for_a_batch_cost_one_statement(client, db_session):
    tok, owner, ev = await _setup(client)
    group = await seed_declined_group(db_session, ev, owner.id)
    async with SessionLocal() as db:
        rows = list((await db.execute(select(Lead))).scalars().all())
        statements = []

        def count(conn, cursor, statement, *args):
            statements.append(statement)

        sa_event.listen(engine.sync_engine, "before_cursor_execute", count)
        try:
            holds = await consent.processing_holds(db, rows)
        finally:
            sa_event.remove(engine.sync_engine, "before_cursor_execute", count)
    assert len(statements) == 1
    assert holds[group["primary"].id] == "consent_declined_group"
    async with SessionLocal() as db:
        assert await consent.processing_holds(db, []) == {}
        assert await consent.processing_hold(db, rows[0]) == holds[rows[0].id]


async def test_a_decline_committed_after_the_rows_were_read_still_holds(client):
    """An export reads its leads, then evaluates holds in a later statement. A decline that
    commits in between is visible to the grouped query and must win over the loaded row."""
    tok, owner, ev = await _setup(client)
    lead_id = await _lead(client, tok, ev)
    async with SessionLocal() as db:
        stale = (await db.execute(select(Lead).where(Lead.id == lead_id))).scalar_one()
        await db.commit()  # end the snapshot; the loaded object keeps its old values
        await _decide(owner, lead_id, "declined")
        assert stale.consent_decision == "not_asked"
        assert await consent.processing_holds(db, [stale]) == {lead_id: "consent_declined"}


async def test_changing_the_event_mode_changes_the_hold_not_the_lead(client):
    tok, owner, ev = await _setup(client)
    lead_id = await _lead(client, tok, ev)
    before = _evidence(await _row(lead_id))
    assert await _holds([lead_id]) == {lead_id: None}
    await _set_mode(owner, ev, "attendee_opt_in", [(await _notice(owner)).id])
    assert await _holds([lead_id]) == {lead_id: "consent_not_asked"}
    await _set_mode(owner, ev, "event_default")
    assert await _holds([lead_id]) == {lead_id: None}
    assert _evidence(await _row(lead_id)) == before


# --- group re-check call sites (CON-6) ------------------------------------------------------ #


@pytest.fixture
def reevaluations(monkeypatch):
    calls: list[tuple] = []

    async def spy(db, event_id, *emails):
        calls.append((event_id, *emails))

    monkeypatch.setattr(consent, "mark_group_reevaluate", spy)
    return calls


async def test_record_decision_marks_the_group_for_re_evaluation(client, reevaluations):
    tok, owner, ev = await _setup(client)
    lead_id = await _lead(client, tok, ev, email="Pat.Doe@example.com")
    await _decide(owner, lead_id, "declined")
    assert reevaluations == [(ev, "pat.doe@example.com")]
    await _decide(owner, lead_id, "declined")  # a no-op transition changes nothing downstream
    assert reevaluations == [(ev, "pat.doe@example.com")]


async def test_an_email_correction_marks_old_and_new_groups_after_touch(
    client, reevaluations, monkeypatch
):
    tok, _, ev = await _setup(client)
    lead_id = await _lead(client, tok, ev, email="old.address@example.com")
    order: list[str] = []
    real_touch = lead_ops.touch

    async def touch(db, lead):
        order.append("touch")
        await real_touch(db, lead)

    async def spy(db, event_id, *emails):
        order.append("reevaluate")
        reevaluations.append((event_id, *emails))

    monkeypatch.setattr(lead_ops, "touch", touch)
    monkeypatch.setattr(consent, "mark_group_reevaluate", spy)
    r = await client.patch(
        f"/v1/leads/{lead_id}", json={"email": "New.Address@example.com"}, headers=auth(tok)
    )
    assert r.status_code == 200, r.text
    # One call for both groups, so their rows are locked in one order (no deadlock).
    assert reevaluations == [(ev, "old.address@example.com", "new.address@example.com")]
    assert order == ["touch", "reevaluate"]
    # Other corrections, and an email that does not change, leave the groups alone.
    for change in ({"notes": "booth chat"}, {"email": "new.address@example.com"}):
        r = await client.patch(f"/v1/leads/{lead_id}", json=change, headers=auth(tok))
        assert r.status_code == 200, r.text
    assert len(reevaluations) == 1


async def test_mark_group_reevaluate_never_touches_lead_evidence(client):
    tok, _, ev = await _setup(client)
    lead_id = await _lead(client, tok, ev)
    stored = await _row(lead_id)
    before = _evidence(stored)
    # A real sync row for the lead, so the mark writes something.
    async with SessionLocal() as db, db.begin():
        connection = uuid.uuid4()
        await db.execute(
            text("INSERT INTO marketo_connection (id, connection_fp) VALUES (:id, :fp)"),
            {"id": connection, "fp": "f" * 64},
        )
        await db.execute(
            text(
                "INSERT INTO marketo_sync (lead_id, event_id, connection_id, state) "
                "VALUES (:lead, :event, :connection, 'queued')"
            ),
            {"lead": lead_id, "event": ev, "connection": connection},
        )
    async with SessionLocal() as db, db.begin():
        assert await consent.mark_group_reevaluate(db, ev, stored.email) is None
    async with SessionLocal() as db:
        reevaluate_at = (
            await db.execute(
                text("SELECT reevaluate_at FROM marketo_sync WHERE lead_id = :lead"),
                {"lead": lead_id},
            )
        ).scalar_one()
    assert reevaluate_at is not None
    assert _evidence(await _row(lead_id)) == before
    async with SessionLocal() as db:
        mode = (await db.execute(select(Event.consent_mode).where(Event.id == ev))).scalar_one()
    assert mode == "event_default"
