"""The consent API (spec CON-3, CON-4, CON-6 warnings, §7 event and lead contracts).

Lead create and PATCH carry `consent {decision, notice_id, decided_at, origin}`; LeadOut adds the
evidence and timestamped warnings; event PATCH sets the consent mode and notices (admins only),
and event detail lists the notices. Every notice uses made-up wording that is not legal text.
Two-transaction races on the dedup paths live in test_consent_dedup_races.py.
"""

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import event as sa_event
from sqlalchemy import select, update

from app.core import consent
from app.database import SessionLocal, engine
from app.deps import CurrentUser
from app.models import AdminActivity, Event, Lead
from tests.helpers import auth, create_event, otp_login

FICTIONAL = {
    "title": "Fictional booth notice",
    "body": "Made-up wording for automated tests.\nNot legal text.",
    "agree_label": "Sounds fine",
    "privacy_url": "https://privacy.example.test/fictional",
    "privacy_notice_version": "pn-test-1",
}
DECIDED = "2026-05-04T17:05:00Z"
DECIDED_AT = datetime(2026, 5, 4, 17, 5, tzinfo=UTC)
ADDED_KEYS = {
    "consent_decision", "consent_notice_id", "consent_decided_at", "consent_recorded_at",
    "consent_decided_by", "warnings",
}


async def _owner(client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    me = uuid.UUID((await client.get("/v1/me", headers=auth(tok))).json()["id"])
    ev = (await create_event(client, tok))["id"]
    return tok, CurrentUser(id=me, role="owner"), ev


async def _member(client):
    tok = (await otp_login(client, "member@example.com"))["access_token"]
    me = uuid.UUID((await client.get("/v1/me", headers=auth(tok))).json()["id"])
    return tok, CurrentUser(id=me, role="member")


async def _notice(actor, region="eu", version="test-1"):
    async with SessionLocal() as db, db.begin():
        return await consent.create_notice(
            db, actor=actor, request_id="t", region_key=region, version=version, **FICTIONAL
        )


def _decision(decision, notice=None, *, origin="capture_screen", decided_at=DECIDED):
    return {
        "decision": decision, "origin": origin, "decided_at": decided_at,
        "notice_id": str(notice) if notice is not None else None,
    }


async def _post(client, tok, ev, *, expect=201, **fields):
    cu = str(uuid.uuid4())
    body = {
        "client_uuid": cu, "captured_at": "2026-05-04T10:00:00-07:00", "source_type": "manual",
        "email": f"{cu[:8]}@example.com", "last_name": "Fictional", "company": "Test Co",
        **fields,
    }
    r = await client.post(
        f"/v1/events/{ev}/leads", json=body, headers={**auth(tok), "Idempotency-Key": cu}
    )
    assert r.status_code == expect, r.text
    return r.json()


async def _patch(client, tok, lead_id, body, *, expect=200):
    r = await client.patch(f"/v1/leads/{lead_id}", json=body, headers=auth(tok))
    assert r.status_code == expect, r.text
    return r.json()


async def _row(lead_id) -> Lead:
    async with SessionLocal() as db:
        return (await db.execute(select(Lead).where(Lead.id == uuid.UUID(str(lead_id))))
                ).scalar_one()


def _evidence(lead: Lead) -> tuple:
    return (
        lead.consent_decision, lead.consent_method, lead.consent_basis, lead.consent_notice_id,
        lead.consent_timestamp, lead.consent_decided_by, lead.consent_recorded_at,
        lead.updated_at,
    )


def _codes(out: dict) -> list[str]:
    return [w["code"] for w in out["warnings"]]


# --- LeadOut additions ---------------------------------------------------------------------- #


async def test_lead_out_adds_only_the_consent_evidence_and_warnings(client):
    tok, _, ev = await _owner(client)
    out = await _post(client, tok, ev)
    from tests.test_consent_api_compat import EXISTING_KEYS

    # The Marketo pipeline fields (spec MKT-5) and the email lookup (spec ENR-2) are the only
    # other additions; null here.
    marketo = {
        "marketo_state", "marketo_hold_reason", "marketo_last_attempt_at", "pipeline_updated_at",
        "enrichment",
    }
    assert set(out) - set(EXISTING_KEYS) == ADDED_KEYS | marketo
    assert {key: out[key] for key in ADDED_KEYS} == {
        "consent_decision": "not_asked", "consent_notice_id": None, "consent_decided_at": None,
        "consent_recorded_at": None, "consent_decided_by": None, "warnings": [],
    }
    assert {key: out[key] for key in marketo} == dict.fromkeys(marketo)


async def test_a_pre_0019_toggle_row_reads_as_a_legacy_grant(client):
    tok, _, ev = await _owner(client)
    out = await _post(client, tok, ev)
    async with SessionLocal() as db, db.begin():
        await db.execute(
            update(Lead).where(Lead.id == uuid.UUID(out["id"]))
            .values(consent_method="explicit_toggle", consent_basis="consent")
        )
    got = (await client.get(f"/v1/leads/{out['id']}", headers=auth(tok))).json()
    assert (got["consent_method"], got["consent_decision"]) == ("explicit_toggle", "granted")


# --- ingest (CON-3) ------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("origin", "method"),
    [("capture_screen", "attendee_screen"), ("later_screen", "attendee_screen_later")],
)
async def test_ingest_records_a_screen_grant_with_full_evidence(client, origin, method):
    tok, owner, ev = await _owner(client)
    member_tok, member = await _member(client)
    notice = await _notice(owner)
    out = await _post(
        client, member_tok, ev, consent=_decision("granted", notice.id, origin=origin)
    )
    assert (out["consent_decision"], out["consent_method"], out["consent_basis"]) == (
        "granted", method, "consent",
    )
    assert out["consent_notice_id"] == str(notice.id)
    assert out["consent_decided_at"] == DECIDED
    # The teammate who sent it, not the event's creator; the server's own time.
    assert out["consent_decided_by"] == str(member.id)
    assert out["consent_recorded_at"] is not None and out["consent_recorded_at"] != DECIDED
    assert out["warnings"] == []
    lead = await _row(out["id"])
    assert (lead.consent_timestamp, lead.consent_decided_by) == (DECIDED_AT, member.id)


@pytest.mark.parametrize("missing", ["notice", "unknown_notice", "decided_at"])
async def test_ingest_never_rejects_a_grant_with_incomplete_evidence(client, missing):
    tok, owner, ev = await _owner(client)
    notice = await _notice(owner)
    notice_id = {"notice": None, "unknown_notice": uuid.uuid4()}.get(missing, notice.id)
    decided_at = None if missing == "decided_at" else DECIDED
    out = await _post(
        client, tok, ev, consent=_decision("granted", notice_id, decided_at=decided_at)
    )
    assert (out["consent_decision"], out["consent_basis"]) == ("pending", "none")
    [warning] = out["warnings"]
    assert warning == {
        "code": "consent_evidence_incomplete", "as_of": out["consent_recorded_at"],
    }
    async with SessionLocal() as db:
        assert await consent.processing_hold(db, await _row(out["id"])) == "consent_pending"


@pytest.mark.parametrize("missing", ["notice", "unknown_notice", "decided_at"])
async def test_ingest_honors_a_decline_with_incomplete_evidence(client, missing):
    tok, owner, ev = await _owner(client)
    notice = await _notice(owner)
    notice_id = {"notice": None, "unknown_notice": uuid.uuid4()}.get(missing, notice.id)
    decided_at = None if missing == "decided_at" else DECIDED
    out = await _post(
        client, tok, ev, consent=_decision("declined", notice_id, decided_at=decided_at)
    )
    assert (out["consent_decision"], out["consent_method"]) == ("declined", "attendee_screen")
    assert _codes(out) == ["consent_evidence_incomplete"]


async def test_ingest_accepts_a_retired_unassigned_notice_and_a_pending_decision(client):
    tok, owner, ev = await _owner(client)
    notice = await _notice(owner)
    async with SessionLocal() as db, db.begin():
        await consent.retire_notice(db, actor=owner, request_id="t", notice_id=notice.id)
    granted = await _post(client, tok, ev, consent=_decision("granted", notice.id))
    assert (granted["consent_decision"], granted["warnings"]) == ("granted", [])
    later = await _post(client, tok, ev, consent=_decision("pending", notice.id))
    assert (later["consent_decision"], later["consent_basis"], later["warnings"]) == (
        "pending", "none", [],
    )


async def test_the_consent_object_wins_over_the_legacy_toggle(client):
    tok, owner, ev = await _owner(client)
    notice = await _notice(owner)
    declined = await _post(client, tok, ev, opted_in=True, consent=_decision("declined", notice.id))
    assert (declined["consent_decision"], declined["consent_method"]) == (
        "declined", "attendee_screen",
    )
    pending = await _post(client, tok, ev, opted_in=True, consent=_decision("pending", notice.id))
    assert (pending["consent_decision"], pending["consent_basis"]) == ("pending", "none")
    # Without the object the toggle still means what it meant.
    toggle = await _post(client, tok, ev, opted_in=True)
    assert (toggle["consent_decision"], toggle["consent_method"]) == ("granted", "legacy_toggle")


async def test_ingest_refuses_an_unknown_decision_or_origin(client):
    tok, owner, ev = await _owner(client)
    for bad in ({"decision": "not_asked"}, {"decision": "maybe"}, {"origin": "phone"}):
        await _post(client, tok, ev, expect=422, consent={**_decision("granted"), **bad})


async def test_an_ingest_decline_marks_its_group_for_re_evaluation(client, monkeypatch):
    calls = []

    async def spy(db, event_id, email_lower):
        calls.append((event_id, email_lower))

    monkeypatch.setattr(consent, "mark_group_reevaluate", spy)
    tok, _, ev = await _owner(client)
    await _post(client, tok, ev, email="Quinn@example.com", consent=_decision("granted"))
    assert calls == []
    await _post(client, tok, ev, email="Rory@Example.com", consent=_decision("declined"))
    assert calls == [(uuid.UUID(ev), "rory@example.com")]


# --- duplicates at ingest (CON-4) ----------------------------------------------------------- #


async def test_a_duplicate_capture_decline_lands_on_the_primary(client):
    tok, owner, ev = await _owner(client)
    member_tok, member = await _member(client)
    notice = await _notice(owner)
    primary = await _post(
        client, tok, ev, email="sam@example.com", consent=_decision("granted", notice.id)
    )
    # A grant on a duplicate never upgrades, and never downgrades, the primary.
    again = await _post(
        client, member_tok, ev, expect=200, email="SAM@example.com",
        consent=_decision("pending", notice.id),
    )
    assert again["id"] == primary["id"] and again["consent_decision"] == "granted"
    out = await _post(
        client, member_tok, ev, expect=200, email="Sam@Example.com",
        consent=_decision("declined", notice.id, origin="later_screen"),
    )
    assert out["id"] == primary["id"]
    assert (out["consent_decision"], out["consent_method"], out["consent_decided_by"]) == (
        "declined", "duplicate_capture_declined", str(member.id),
    )
    assert (await _row(primary["id"])).consent_decision == "declined"


async def test_a_duplicate_without_consent_leaves_the_primary_alone(client):
    tok, owner, ev = await _owner(client)
    notice = await _notice(owner)
    primary = await _post(client, tok, ev, email="kim@example.com",
                          consent=_decision("pending", notice.id))
    before = _evidence(await _row(primary["id"]))
    out = await _post(client, tok, ev, expect=200, email="kim@example.com", opted_in=True)
    assert out["consent_decision"] == "pending"
    assert _evidence(await _row(primary["id"])) == before


async def test_a_photo_duplicate_keeps_its_own_decision(client):
    tok, owner, ev = await _owner(client)
    notice = await _notice(owner)
    primary = await _post(client, tok, ev, email="lee@example.com",
                          consent=_decision("granted", notice.id))
    me = (await client.get("/v1/me", headers=auth(tok))).json()["id"]
    photo = await _post(
        client, tok, ev, email="lee@example.com", source_type="photo",
        image_object_key=f"{me}/{uuid.uuid4()}.jpg", consent=_decision("declined", notice.id),
    )
    assert photo["dedup_state"] == "duplicate" and photo["id"] != primary["id"]
    assert (photo["consent_decision"], photo["consent_method"]) == ("declined", "attendee_screen")
    kept = await _row(primary["id"])
    assert (kept.consent_decision, kept.consent_method) == ("granted", "attendee_screen")
    async with SessionLocal() as db:
        assert await consent.processing_hold(db, kept) == "consent_declined_group"


# --- PATCH (CON-4) -------------------------------------------------------------------------- #


async def test_patch_records_a_later_decision_and_declines_after_a_grant(client):
    tok, owner, ev = await _owner(client)
    member_tok, member = await _member(client)
    notice = await _notice(owner)
    lead = await _post(client, tok, ev)
    out = await _patch(client, member_tok, lead["id"],
                       {"consent": _decision("granted", notice.id, origin="later_screen")})
    assert (out["consent_decision"], out["consent_method"], out["consent_decided_by"]) == (
        "granted", "attendee_screen_later", str(member.id),
    )
    assert out["updated_at"] > lead["updated_at"]
    # A lost-response replay of the same grant succeeds and changes nothing.
    replay = await _patch(client, member_tok, lead["id"],
                          {"consent": _decision("granted", notice.id, origin="later_screen")})
    assert replay == out
    declined = await _patch(client, tok, lead["id"],
                            {"consent": _decision("declined", notice.id, origin="later_screen")})
    assert (declined["consent_decision"], declined["consent_basis"]) == ("declined", "none")
    assert declined["consent_decided_by"] == str(owner.id)
    # declined -> declined is a no-op 200.
    assert await _patch(client, tok, lead["id"], {"consent": _decision("declined")}) == declined


@pytest.mark.parametrize("decision", ["granted", "pending"])
async def test_patch_after_a_decline_is_409_consent_declined_with_the_current_lead(
    client, decision
):
    tok, owner, ev = await _owner(client)
    notice = await _notice(owner)
    lead = await _post(client, tok, ev, notes="before",
                       consent=_decision("declined", notice.id))
    before = _evidence(await _row(lead["id"]))
    body = await _patch(
        client, tok, lead["id"],
        {"consent": _decision(decision, notice.id, origin="later_screen"), "notes": "after"},
        expect=409,
    )
    current = (await client.get(f"/v1/leads/{lead['id']}", headers=auth(tok))).json()
    assert body == {"detail": "consent_declined", "lead": current}
    assert current["consent_decision"] == "declined" and current["notes"] == "before"
    assert _evidence(await _row(lead["id"])) == before


async def test_patch_consent_checks_the_precondition_before_recording(client):
    tok, owner, ev = await _owner(client)
    notice = await _notice(owner)
    lead = await _post(client, tok, ev)
    await _patch(client, tok, lead["id"], {"notes": "someone else saved"})
    body = await _patch(
        client, tok, lead["id"],
        {"consent": _decision("granted", notice.id), "expected_updated_at": lead["updated_at"]},
        expect=409,
    )
    assert body["detail"] == "lead_changed"
    assert (await _row(lead["id"])).consent_decision == "not_asked"
    fresh = (await client.get(f"/v1/leads/{lead['id']}", headers=auth(tok))).json()
    out = await _patch(
        client, tok, lead["id"],
        {"consent": _decision("granted", notice.id), "expected_updated_at": fresh["updated_at"],
         "notes": "agreed"},
    )
    assert (out["consent_decision"], out["notes"]) == ("granted", "agreed")


async def test_a_refused_field_change_does_not_record_the_decision(client):
    tok, owner, ev = await _owner(client)
    notice = await _notice(owner)
    lead = await _post(client, tok, ev)
    await _patch(
        client, tok, lead["id"],
        {"consent": _decision("declined", notice.id), "company": "x" * 201}, expect=422,
    )
    assert (await _row(lead["id"])).consent_decision == "not_asked"


async def test_patch_consent_incomplete_evidence_and_null(client):
    tok, _, ev = await _owner(client)
    lead = await _post(client, tok, ev)
    out = await _patch(client, tok, lead["id"], {"consent": _decision("granted")})
    assert out["consent_decision"] == "pending"
    assert _codes(out) == ["consent_evidence_incomplete"]
    await _patch(client, tok, lead["id"], {"consent": None}, expect=422)
    await _patch(client, tok, lead["id"], {"consent": {"decision": "granted"}}, expect=422)


async def test_a_member_decline_is_not_administration_history(client):
    tok, owner, ev = await _owner(client)
    member_tok, _ = await _member(client)
    lead = await _post(client, tok, ev)
    await _patch(client, member_tok, lead["id"],
                 {"consent": _decision("declined", origin="later_screen")})
    async with SessionLocal() as db:
        rows = (await db.execute(select(AdminActivity.action))).scalars().all()
    assert "lead.consent_declined" not in rows


# --- warnings (CON-6) ----------------------------------------------------------------------- #


async def test_prior_decline_comes_from_retained_declined_leads_with_the_same_email(client):
    tok, owner, ev = await _owner(client)
    other = (await create_event(client, tok, name="Earlier Booth"))["id"]
    notice = await _notice(owner)
    declined = await _post(client, tok, other, email="Avery@Example.com",
                           consent=_decision("declined", notice.id))
    lead = await _post(client, tok, ev, email="avery@example.com")
    [warning] = lead["warnings"]
    assert warning == {"code": "prior_decline", "as_of": declined["consent_recorded_at"]}
    assert declined["warnings"] == []  # its own decline is its decision, not a warning
    unrelated = await _post(client, tok, ev, email="blake@example.com")
    assert unrelated["warnings"] == []
    # Deleting the declined lead removes the warning: scanme keeps no suppression list.
    r = await client.delete(f"/v1/leads/{declined['id']}", headers=auth(tok))
    assert r.status_code == 204, r.text
    got = (await client.get(f"/v1/leads/{lead['id']}", headers=auth(tok))).json()
    assert got["warnings"] == []


def _stored_pairs():
    """(primary email, declined email) as stored, for each case-folding case: byte-identical,
    and the declined copy folded by Python's str.lower(). For final sigma and dotted capital I,
    Postgres lower() puts the second pair in different groups and Python puts it in one."""
    from tests.test_consent_hardening import GROUP_EMAILS

    for name, email in GROUP_EMAILS.items():
        yield pytest.param(email, email, True, id=f"{name}-identical")
        yield pytest.param(email, email.lower(), name == "ascii", id=f"{name}-python_folded")


@pytest.mark.parametrize(("primary_email", "declined_email", "same_group"), list(_stored_pairs()))
async def test_prior_decline_folds_emails_like_the_group_hold(
    client, primary_email, declined_email, same_group
):
    tok, owner, ev = await _owner(client)

    async def stored(email, **extra) -> Lead:
        async with SessionLocal() as db, db.begin():
            lead = Lead(**{
                "event_id": uuid.UUID(ev), "captured_by": owner.id, "client_uuid": uuid.uuid4(),
                "email": email, "last_name": "Fictional", "company": "Test Co",
                "scorable": True, "consent_basis": "legitimate_interest",
                "notice_version": "v1", "captured_at": DECIDED_AT, **extra,
            })
            db.add(lead)
        return lead

    primary = await stored(primary_email)
    await stored(
        declined_email, dedup_state="duplicate", consent_decision="declined",
        consent_method="attendee_screen", consent_basis="none",
    )
    async with SessionLocal() as db:
        hold = await consent.processing_hold(db, primary)
    got = (await client.get(f"/v1/leads/{primary.id}", headers=auth(tok))).json()
    assert (hold == "consent_declined_group") is same_group
    assert (_codes(got) == ["prior_decline"]) is same_group


async def test_warnings_for_a_list_cost_a_fixed_number_of_statements(client):
    tok, owner, ev = await _owner(client)
    notice = await _notice(owner)

    async def statements_for_list():
        seen = []

        def count(conn, cursor, statement, *args):
            seen.append(statement)

        sa_event.listen(engine.sync_engine, "before_cursor_execute", count)
        try:
            r = await client.get(f"/v1/events/{ev}/leads", headers=auth(tok))
        finally:
            sa_event.remove(engine.sync_engine, "before_cursor_execute", count)
        assert r.status_code == 200, r.text
        return len(seen), r.json()["leads"]

    await _post(client, tok, ev, email="one@example.com")
    few, _ = await statements_for_list()
    other = (await create_event(client, tok, name="Other"))["id"]
    for n in range(6):
        await _post(client, tok, ev, email=f"many{n}@example.com")
        await _post(client, tok, other, email=f"many{n}@example.com",
                    consent=_decision("declined", notice.id))
    many, leads = await statements_for_list()
    assert many == few
    assert sum(_codes(lead) == ["prior_decline"] for lead in leads) == 6


# --- event consent settings (CON-2, §7) ----------------------------------------------------- #


async def test_admins_set_the_event_consent_mode_and_notices_without_touching_leads(client):
    tok, owner, ev = await _owner(client)
    eu, uk = await _notice(owner, "eu"), await _notice(owner, "uk")
    lead = await _post(client, tok, ev, opted_in=True)
    before = _evidence(await _row(lead["id"]))
    detail = (await client.get(f"/v1/events/{ev}", headers=auth(tok))).json()
    assert (detail["consent_mode"], detail["consent_notices"]) == ("event_default", [])
    r = await client.patch(
        f"/v1/events/{ev}",
        json={"consent_mode": "attendee_opt_in", "consent_notice_ids": [str(uk.id), str(eu.id)],
              "expected_revision": detail["configuration_revision"]},
        headers=auth(tok),
    )
    assert r.status_code == 200, r.text
    assert r.json()["consent_mode"] == "attendee_opt_in"
    assert r.json()["configuration_revision"] == detail["configuration_revision"] + 1
    detail = (await client.get(f"/v1/events/{ev}", headers=auth(tok))).json()
    assert [n["id"] for n in detail["consent_notices"]] == [str(uk.id), str(eu.id)]
    assert detail["consent_notices"][1] == {
        "id": str(eu.id), "region_key": "eu", "version": "test-1", **FICTIONAL,
    }
    assert _evidence(await _row(lead["id"])) == before  # configuration never rewrites evidence
    listed = (await client.get("/v1/events", headers=auth(tok))).json()
    assert listed[0]["consent_mode"] == "attendee_opt_in"
    # Notices alone keep the mode; a retired assigned notice leaves the phone's list.
    r = await client.patch(
        f"/v1/events/{ev}", json={"consent_notice_ids": [str(eu.id), str(uk.id)]},
        headers=auth(tok),
    )
    assert r.status_code == 200 and r.json()["consent_mode"] == "attendee_opt_in"
    async with SessionLocal() as db, db.begin():
        await consent.retire_notice(db, actor=owner, request_id="t", notice_id=eu.id)
    detail = (await client.get(f"/v1/events/{ev}", headers=auth(tok))).json()
    assert [n["id"] for n in detail["consent_notices"]] == [str(uk.id)]
    # A mode change keeps the retired assignment instead of refusing it.
    r = await client.patch(f"/v1/events/{ev}", json={"consent_mode": "event_default"},
                           headers=auth(tok))
    assert r.status_code == 200 and r.json()["consent_mode"] == "event_default", r.text
    async with SessionLocal() as db:
        assert [n.id for n in await consent.event_notices(db, uuid.UUID(ev))] == [eu.id, uk.id]
        actions = (await db.execute(select(AdminActivity.action))).scalars().all()
    assert actions.count("event.consent_changed") == 3


async def test_event_consent_settings_are_admin_only(client):
    tok, owner, ev = await _owner(client)
    member_tok, _ = await _member(client)
    r = await client.patch(f"/v1/events/{ev}", json={"consent_mode": "attendee_opt_in"},
                           headers=auth(member_tok))
    assert r.status_code == 403, r.text
    async with SessionLocal() as db:
        mode = (await db.execute(select(Event.consent_mode).where(Event.id == uuid.UUID(ev)))
                ).scalar_one()
    assert mode == "event_default"


async def test_event_consent_settings_refusals_change_nothing(client):
    tok, owner, ev = await _owner(client)
    notice = await _notice(owner)
    start = (await client.get(f"/v1/events/{ev}", headers=auth(tok))).json()
    for body, status_code in (
        ({"consent_mode": "screen_maybe"}, 422),
        ({"consent_mode": None}, 422),
        ({"consent_notice_ids": None}, 422),
        ({"consent_notice_ids": [str(uuid.uuid4())], "name": "Renamed"}, 422),
        ({"consent_mode": "attendee_opt_in", "expected_revision": 99}, 409),
    ):
        r = await client.patch(f"/v1/events/{ev}", json=body, headers=auth(tok))
        assert r.status_code == status_code, (body, r.text)
    async with SessionLocal() as db, db.begin():
        await consent.retire_notice(db, actor=owner, request_id="t", notice_id=notice.id)
    r = await client.patch(f"/v1/events/{ev}", json={"consent_notice_ids": [str(notice.id)]},
                           headers=auth(tok))
    assert r.status_code == 422 and "retired" in r.json()["detail"]
    after = (await client.get(f"/v1/events/{ev}", headers=auth(tok))).json()
    assert after == start


async def test_an_attendee_consent_event_needs_an_active_notice(client):
    tok, owner, ev = await _owner(client)
    start = (await client.get(f"/v1/events/{ev}", headers=auth(tok))).json()
    for body in (
        {"consent_mode": "attendee_opt_in", "consent_notice_ids": []},
        {"consent_mode": "attendee_opt_in"},  # mode only: the event has no notices
    ):
        r = await client.patch(f"/v1/events/{ev}", json=body, headers=auth(tok))
        assert r.status_code == 422, (body, r.text)
        assert r.json()["detail"] == "An attendee consent event needs at least one active notice."
    after = (await client.get(f"/v1/events/{ev}", headers=auth(tok))).json()
    assert after == start
    assert after["configuration_revision"] == start["configuration_revision"]


async def test_the_last_active_notice_of_an_attendee_consent_event_cannot_be_retired(client):
    tok, owner, ev = await _owner(client)
    only, spare = await _notice(owner, "eu"), await _notice(owner, "uk")
    r = await client.patch(
        f"/v1/events/{ev}",
        json={"consent_mode": "attendee_opt_in", "consent_notice_ids": [str(only.id)]},
        headers=auth(tok),
    )
    assert r.status_code == 200, r.text
    with pytest.raises(consent.ConsentInvalid, match="last active notice"):
        async with SessionLocal() as db, db.begin():
            await consent.retire_notice(db, actor=owner, request_id="t", notice_id=only.id)
    async with SessionLocal() as db:
        assert (await db.get(consent.ConsentNotice, only.id)).retired_at is None
    # A notice no attendee event depends on still retires.
    async with SessionLocal() as db, db.begin():
        retired = await consent.retire_notice(db, actor=owner, request_id="t", notice_id=spare.id)
    assert retired.retired_at is not None


async def test_admin_declined_is_refused_for_a_member_and_recorded_for_an_admin(client):
    tok, owner, ev = await _owner(client)
    _, member = await _member(client)
    lead = await _post(client, tok, ev)
    before = _evidence(await _row(lead["id"]))

    async def admin_decline(actor):
        async with SessionLocal() as db, db.begin():
            return await consent.record_decision(
                db, actor=actor, request_id="t", lead_id=uuid.UUID(lead["id"]),
                decision="declined", method="admin_declined", notice_id=None, decided_at=None,
            )

    with pytest.raises(ValueError, match="admin only"):
        await admin_decline(member)
    assert _evidence(await _row(lead["id"])) == before
    result = await admin_decline(owner)
    assert result.changed
    after = await _row(lead["id"])
    assert (after.consent_decision, after.consent_method, after.consent_decided_by) == (
        "declined", "admin_declined", owner.id,
    )
    async with SessionLocal() as db:
        rows = (
            await db.execute(
                select(AdminActivity).where(AdminActivity.action == "lead.consent_declined")
            )
        ).scalars().all()
    assert [(row.target_id, row.actor_id) for row in rows] == [(after.id, owner.id)]
