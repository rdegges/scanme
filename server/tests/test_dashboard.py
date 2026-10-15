"""Event dashboard read model, API, and CSV (portal spec DASH-1, lead pipeline PR 12).

Every number is checked against a hand-computed fixture. The populations reconcile: the day
buckets (with `before_event`/`after_event`) and the consent breakdown each sum to
`total_leads`, and a question's buckets sum to its denominator (multi-select options excepted:
one lead may pick several). No fixture writes the legacy `explicit_toggle` consent method.
"""

import csv
import io
import os
import uuid
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import asyncpg
import pytest
from sqlalchemy import event as sa_event
from sqlalchemy import select, text
from sqlalchemy.exc import SAWarning
from sqlalchemy.util import await_only

from app.core import stats
from app.database import SessionLocal, engine
from app.models import AdminActivity, Event, Lead
from tests.helpers import auth, create_event, otp_login

CSV_HEADER = ["section", "label", "value", "detail"]
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


async def _me_id(client, token: str) -> str:
    r = await client.get("/v1/me", headers=auth(token))
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def _post_lead(client, token: str, event_id: str, *, captured_at: str, **fields) -> dict:
    cu = str(uuid.uuid4())
    body = {"client_uuid": cu, "captured_at": captured_at, "source_type": "manual", **fields}
    assert "opted_in" not in body  # the legacy toggle writes explicit_toggle; never here
    r = await client.post(
        f"/v1/events/{event_id}/leads",
        json=body,
        headers={**auth(token), "Idempotency-Key": cu},
    )
    assert r.status_code == 201, r.text
    return r.json()


async def _add_field(client, token, event_id, key, field_type, options=None, scope="lead",
                     label=None):
    body = {"key": key, "label": label or key.replace("_", " ").title(),
            "field_type": field_type, "scope": scope}
    if options is not None:
        body["options"] = options
    r = await client.post(f"/v1/events/{event_id}/custom-fields", json=body, headers=auth(token))
    assert r.status_code == 201, r.text
    return r.json()


async def _create_event(client, token, *, starts: str, ends: str | None, tz: str) -> str:
    r = await client.post(
        "/v1/events",
        json={"name": "DST event", "timezone": tz, "starts_at": starts, "ends_at": ends},
        headers=auth(token),
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _cv(field: dict, value) -> dict:
    return {"field_id": field["id"], "key": field["key"], "value": value}


async def _dashboard(client, token, eid) -> dict:
    r = await client.get(f"/v1/events/{eid}/dashboard", headers=auth(token))
    assert r.status_code == 200, r.text
    return r.json()


def _csv(text: str) -> list[list[str]]:
    return list(csv.reader(io.StringIO(text)))


def _buckets(question: dict) -> list[tuple[str, str, int]]:
    return [(b["kind"], b["label"], b["leads"]) for b in question["buckets"]]


def _day_sum(days: dict) -> int:
    return days["before_event"] + sum(d["count"] for d in days["days"]) + days["after_event"]


# --------------------------------------------------------------------------- #
# The hand-computed fixture: 3 reps, 7 primary leads, 1 duplicate, 1 other event.
# --------------------------------------------------------------------------- #
async def _fixture(client, db_session):
    """Event: America/Los_Angeles, 2026-05-04 .. 2026-05-07 (PDT, UTC-7).

    L1 alice 05-04 10:15  Acme      hot, notes      legit.   follow_up=true   role=Engineer
                                                             interests=[SCA,SAST] size=0
    L2 alice 05-04 23:59  " acme "                  legit.   follow_up="FALSE" role=" Manager "
                                                             interests="SCA, Containers" size="0"
    L3 alice 05-05 00:00  (none)    review open     none     follow_up=false  role=Director
                                                             interests=[SCA,SCA,Kubernetes] size=12
    L4 bob   05-03 20:00  Globex    hot (before)    consent  follow_up="yes"  role=""
                                                             interests=[] size=null
    L5 bob   05-08 00:30  Globex    hot (after)     legit.   follow_up=true   interests=",,"
    L6 bob   Tokyo 05-06 09:00 = 05-05 17:00 local  Initech  legit.  (no answers)
    L7 owner 05-07 12:00  ACME                      legit.   (no answers)
    """
    owner = (await otp_login(client, "owner@example.com"))["access_token"]
    alice = (await otp_login(client, "alice@example.com"))["access_token"]
    bob = (await otp_login(client, "bob@example.com"))["access_token"]
    ids = {
        "owner": await _me_id(client, owner),
        "alice": await _me_id(client, alice),
        "bob": await _me_id(client, bob),
    }
    eid = (await create_event(client, owner))["id"]
    fq = {
        "follow_up": await _add_field(client, owner, eid, "follow_up", "boolean"),
        "role": await _add_field(client, owner, eid, "role", "single_select",
                                 ["Engineer", "Manager", "Exec"]),
        "interests": await _add_field(client, owner, eid, "interests", "multi_select",
                                      ["SCA", "SAST", "Containers"]),
        "team_size": await _add_field(client, owner, eid, "team_size", "number"),
        "comments": await _add_field(client, owner, eid, "comments", "text"),
    }
    retired = await _add_field(client, owner, eid, "old_question", "single_select", ["A"])
    event_scope = await _add_field(client, owner, eid, "booth_wifi", "boolean", scope="event")

    await _post_lead(client, alice, eid, captured_at="2026-05-04T10:15:00-07:00",
                     email="a1@ex.com", first_name="Ada", last_name="Lovelace", company="Acme",
                     job_title="CTO", hot_flag=True, notes="wants a demo",
                     custom_values=[_cv(fq["follow_up"], True), _cv(fq["role"], "Engineer"),
                                    _cv(fq["interests"], ["SCA", "SAST"]),
                                    _cv(fq["team_size"], 0), _cv(fq["comments"], "free text"),
                                    _cv(retired, "A")])
    await _post_lead(client, alice, eid, captured_at="2026-05-04T23:59:59-07:00",
                     email="a2@ex.com", last_name="Two", company=" acme ",
                     custom_values=[_cv(fq["follow_up"], "FALSE"), _cv(fq["role"], " Manager "),
                                    _cv(fq["interests"], "SCA, Containers"),
                                    _cv(fq["team_size"], "0"), _cv(event_scope, True)])
    await _post_lead(client, alice, eid, captured_at="2026-05-05T00:00:00-07:00",
                     email="a3@ex.com", last_name="Three", consent_basis="none",
                     custom_values=[_cv(fq["follow_up"], False), _cv(fq["role"], "Director"),
                                    _cv(fq["interests"], ["SCA", "SCA", "Kubernetes"]),
                                    _cv(fq["team_size"], 12)])
    await _post_lead(client, bob, eid, captured_at="2026-05-03T20:00:00-07:00",
                     email="b1@ex.com", first_name="Bea", last_name="Early", company="Globex",
                     hot_flag=True, consent_basis="consent",
                     custom_values=[_cv(fq["follow_up"], "yes"), _cv(fq["role"], ""),
                                    _cv(fq["interests"], []), _cv(fq["team_size"], None)])
    await _post_lead(client, bob, eid, captured_at="2026-05-08T00:30:00-07:00",
                     email="b2@ex.com", first_name="Lou", last_name="Late", company="Globex",
                     hot_flag=True,
                     custom_values=[_cv(fq["follow_up"], True), _cv(fq["interests"], ",,")])
    await _post_lead(client, bob, eid, captured_at="2026-05-06T09:00:00+09:00",
                     email="b3@ex.com", last_name="Tokyo", company="Initech")
    await _post_lead(client, owner, eid, captured_at="2026-05-07T12:00:00-07:00",
                     email="o1@ex.com", last_name="Owner", company="ACME")
    # Retired after its answer was saved: the answer stays, the question leaves the dashboard.
    r = await client.delete(f"/v1/events/{eid}/custom-fields/{retired['id']}",
                            headers=auth(owner))
    assert r.status_code == 204, r.text

    # A duplicate record is provenance only: it must not appear in any section.
    db_session.add(Lead(
        event_id=uuid.UUID(eid), captured_by=uuid.UUID(ids["alice"]), client_uuid=uuid.uuid4(),
        email="a1@ex.com", company="Duplicate Co", hot_flag=True, needs_review=True,
        scorable=True, dedup_state="duplicate", consent_basis="none",
        captured_at=datetime(2026, 5, 6, 12, 0, tzinfo=ZoneInfo("UTC")),
    ))
    await db_session.commit()
    # Another event's lead must not leak in either.
    other = (await create_event(client, owner, name="Other event"))["id"]
    await _post_lead(client, owner, other, captured_at="2026-05-04T10:00:00-07:00",
                     email="x@ex.com", company="Acme", hot_flag=True)

    return {"owner": owner, "alice": alice, "bob": bob}, ids, eid, fq


async def test_dashboard_matches_the_hand_computed_fixture(client, db_session):
    tokens, ids, eid, fq = await _fixture(client, db_session)
    d = await _dashboard(client, tokens["owner"], eid)

    assert d["event_id"] == eid
    assert "computed_at" in d
    assert (d["total_leads"], d["unique_reps"], d["hot_leads"], d["leads_with_notes"]) == (
        7, 3, 3, 1
    )

    # Per rep: the shared rollup plus open-review counts (L3 has no company).
    reps = {r["user_id"]: r for r in d["reps"]}
    assert set(reps) == set(ids.values())
    assert (reps[ids["alice"]]["total_leads"], reps[ids["alice"]]["review_open"]) == (3, 1)
    assert (reps[ids["bob"]]["total_leads"], reps[ids["bob"]]["review_open"]) == (3, 0)
    assert (reps[ids["owner"]]["total_leads"], reps[ids["owner"]]["review_open"]) == (1, 0)
    assert reps[ids["bob"]]["hot_leads"] == 2 and reps[ids["alice"]]["leads_with_notes"] == 1

    # Event-local days over the whole date range, zero days included.
    assert d["days"] == {
        "before_event": 1,
        "days": [
            {"date": "2026-05-04", "count": 2},
            {"date": "2026-05-05", "count": 2},  # L3 at local midnight + L6 from Tokyo
            {"date": "2026-05-06", "count": 0},
            {"date": "2026-05-07", "count": 1},
        ],
        "after_event": 1,
    }
    assert _day_sum(d["days"]) == d["total_leads"]

    # Hot leads, newest first; the duplicate and the other event's lead are absent.
    hot = d["recent_hot_leads"]
    assert [h["email"] for h in hot] == ["b2@ex.com", "a1@ex.com", "b1@ex.com"]
    assert hot[1] | {"lead_id": None, "captured_at": None} == {
        "lead_id": None, "first_name": "Ada", "last_name": "Lovelace", "email": "a1@ex.com",
        "company": "Acme", "job_title": "CTO", "captured_by": ids["alice"],
        "captured_by_name": "alice", "captured_at": None,
    }

    # Companies merge on trimmed, case-folded text; blank companies are left out.
    assert d["top_companies"] == [
        {"company": "ACME", "leads": 3},
        {"company": "Globex", "leads": 2},
        {"company": "Initech", "leads": 1},
    ]

    # Consent groups on consent_basis only, every basis listed.
    assert d["consent"] == [
        {"consent_basis": "legitimate_interest", "leads": 5},
        {"consent_basis": "consent", "leads": 1},
        {"consent_basis": "none", "leads": 1},
    ]
    assert sum(c["leads"] for c in d["consent"]) == d["total_leads"]

    # Only active lead-scope questions with a distribution, in form order (sort_order, key):
    # text, retired, and event-scope questions are left out.
    qs = {q["key"]: q for q in d["questions"]}
    assert list(qs) == ["follow_up", "interests", "role", "team_size"]
    assert all(q["denominator"] == 7 for q in qs.values())
    assert qs["follow_up"]["field_id"] == fq["follow_up"]["id"]
    assert _buckets(qs["follow_up"]) == [
        ("option", "Yes", 2), ("option", "No", 2), ("other", "other", 1),
        ("unanswered", "unanswered", 2),
    ]
    assert _buckets(qs["role"]) == [
        ("option", "Engineer", 1), ("option", "Manager", 1), ("option", "Exec", 0),
        ("other", "other", 1), ("unanswered", "unanswered", 4),
    ]
    assert _buckets(qs["interests"]) == [
        ("option", "SCA", 3), ("option", "SAST", 1), ("option", "Containers", 1),
        ("other", "other", 2), ("unanswered", "unanswered", 3),
    ]
    assert _buckets(qs["team_size"]) == [
        ("value", "0", 2), ("value", "12", 1), ("other", "other", 0),
        ("unanswered", "unanswered", 4),
    ]
    for key in ("follow_up", "role", "team_size"):
        assert sum(b["leads"] for b in qs[key]["buckets"]) == 7


async def test_day_buckets_reconcile_across_spring_forward_and_device_zones(client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    eid = await _create_event(client, tok, starts="2026-03-07", ends="2026-03-08",
                              tz="America/Los_Angeles")
    for ts in (
        "2026-03-06T23:59:00-08:00",  # before_event
        "2026-03-07T01:00:00+01:00",  # Paris device: 03-06 16:00 PST -> before_event
        "2026-03-07T23:59:59-08:00",  # 03-07
        "2026-03-08T00:00:00-08:00",  # next local midnight -> 03-08
        "2026-03-08T01:59:00-08:00",  # last minute before the gap -> 03-08
        "2026-03-08T03:00:00-07:00",  # first minute after the gap -> 03-08
        "2026-03-08T23:59:00-07:00",  # 03-08
        "2026-03-09T15:30:00+09:00",  # Tokyo device says 03-09; local 03-08 23:30 PDT
        "2026-03-09T00:00:00-07:00",  # after_event
    ):
        await _post_lead(client, tok, eid, captured_at=ts)
    d = await _dashboard(client, tok, eid)
    assert d["days"] == {
        "before_event": 2,
        "days": [{"date": "2026-03-07", "count": 1}, {"date": "2026-03-08", "count": 5}],
        "after_event": 1,
    }
    assert _day_sum(d["days"]) == d["total_leads"] == 9


async def test_day_buckets_reconcile_across_fall_back(client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    # 2025, not 2026: hourly buckets stop a day after the read, and the 2026 change is ahead.
    eid = await _create_event(client, tok, starts="2025-11-01", ends="2025-11-02",
                              tz="America/Los_Angeles")
    for ts in (
        "2025-10-31T23:59:59-07:00",  # before_event
        "2025-11-01T00:00:00-07:00",  # 11-01
        "2025-11-02T01:30:00-07:00",  # first 01:30 (PDT) -> 11-02
        "2025-11-02T01:30:00-08:00",  # repeated 01:30 (PST) -> 11-02
        "2025-11-02T08:30:00+00:00",  # UTC device = 01:30 PDT -> 11-02
        "2025-11-03T05:00:00+05:30",  # India device says 11-03; local 11-02 15:30 PST
        "2025-11-02T23:59:59-08:00",  # 11-02
        "2025-11-03T00:00:00-08:00",  # after_event
    ):
        await _post_lead(client, tok, eid, captured_at=ts)
    d = await _dashboard(client, tok, eid)
    assert d["days"] == {
        "before_event": 1,
        "days": [{"date": "2025-11-01", "count": 1}, {"date": "2025-11-02", "count": 5}],
        "after_event": 1,
    }
    assert _day_sum(d["days"]) == d["total_leads"] == 8


async def test_open_ended_event_lists_days_through_the_last_capture(client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    eid = await _create_event(client, tok, starts="2026-05-04", ends=None, tz="Europe/Berlin")
    await _post_lead(client, tok, eid, captured_at="2026-05-03T23:00:00+02:00")  # before
    await _post_lead(client, tok, eid, captured_at="2026-05-06T10:00:00+02:00")
    d = await _dashboard(client, tok, eid)
    assert d["days"] == {
        "before_event": 1,
        "days": [{"date": "2026-05-04", "count": 0}, {"date": "2026-05-05", "count": 0},
                 {"date": "2026-05-06", "count": 1}],
        "after_event": 0,
    }


async def test_far_future_captures_count_as_after_event_and_never_stretch_the_day_list(client):
    """A phone with a wrong clock can sync any `captured_at`. The day list of an open-ended
    event ends no later than tomorrow, event-local; later captures count as `after_event`."""
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    tz = "America/Los_Angeles"
    eid = await _create_event(client, tok, starts="2026-05-04", ends=None, tz=tz)
    await _post_lead(client, tok, eid, captured_at="2026-05-05T10:00:00-07:00")
    await _post_lead(client, tok, eid, captured_at="2999-05-04T10:00:00Z")
    d = await _dashboard(client, tok, eid)
    tomorrow = datetime.now(ZoneInfo(tz)).date() + timedelta(days=1)
    assert date.fromisoformat(d["days"]["days"][-1]["date"]) <= tomorrow
    assert d["days"]["days"] == [{"date": "2026-05-04", "count": 0},
                                 {"date": "2026-05-05", "count": 1}]
    assert (d["days"]["before_event"], d["days"]["after_event"]) == (0, 1)
    assert _day_sum(d["days"]) == d["total_leads"] == 2


async def test_a_year_10000_local_capture_answers_on_every_stats_surface(client):
    """9999-12-31 23:00 UTC is year 10000 in Tokyo, which Python cannot decode. The hourly
    buckets stop a day after the read, so the capture is counted but never decoded."""
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    eid = await _create_event(client, tok, starts="2026-05-04", ends="2026-05-05",
                              tz="Asia/Tokyo")
    await _post_lead(client, tok, eid, captured_at="2026-05-04T10:00:00+09:00")
    await _post_lead(client, tok, eid, captured_at="9999-12-31T23:00:00Z")
    for path in ("stats", "dashboard", "dashboard/export?format=csv"):
        r = await client.get(f"/v1/events/{eid}/{path}", headers=auth(tok))
        assert r.status_code == 200, (path, r.text)
    s = (await client.get(f"/v1/events/{eid}/stats", headers=auth(tok))).json()
    assert s["total_leads"] == 2 and sum(b["count"] for b in s["leads_over_time"]) == 1
    d = await _dashboard(client, tok, eid)
    assert d["days"]["after_event"] == 1 and _day_sum(d["days"]) == d["total_leads"] == 2


async def test_empty_event_has_zero_buckets_and_unanswered_questions(client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    eid = (await create_event(client, tok))["id"]
    await _add_field(client, tok, eid, "follow_up", "boolean")
    d = await _dashboard(client, tok, eid)
    assert d["total_leads"] == 0 and d["reps"] == [] and d["recent_hot_leads"] == []
    assert _day_sum(d["days"]) == 0 and len(d["days"]["days"]) == 4
    assert d["top_companies"] == []
    assert [c["leads"] for c in d["consent"]] == [0, 0, 0]
    assert _buckets(d["questions"][0]) == [
        ("option", "Yes", 0), ("option", "No", 0), ("other", "other", 0),
        ("unanswered", "unanswered", 0),
    ]


async def test_distributions_accept_both_wire_forms_and_keep_false_and_zero(client):
    """Native clients send JSON booleans/numbers/arrays; older ones send strings. Both forms of
    the same answer land in one bucket, and `false`/`0` are answers, not blanks."""
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    eid = (await create_event(client, tok))["id"]
    yes_no = await _add_field(client, tok, eid, "yes_no", "boolean")
    count = await _add_field(client, tok, eid, "count", "number")
    picks = await _add_field(client, tok, eid, "picks", "multi_select", ["A", "B"])
    one = await _add_field(client, tok, eid, "one", "single_select", ["A", "B"])
    rows = [
        (True, 0, ["A"], "A"),
        ("true", "0", "A", " A "),
        ("True", 0.5, " A , B ", "a"),       # "a" is not the option "A": other
        (False, -3, ["B", "B"], "B"),
        ("false", "  ", "  ", "   "),         # whitespace-only answers are unanswered
        (" FALSE ", None, [], None),
        (1, {"n": 1}, [""], ["A"]),           # wrong shapes are other, not dropped
        (None, True, None, None),             # a boolean is not a number
    ]
    for b, n, m, s in rows:
        await _post_lead(client, tok, eid, captured_at="2026-05-04T10:00:00-07:00",
                         custom_values=[_cv(yes_no, b), _cv(count, n), _cv(picks, m),
                                        _cv(one, s)])
    qs = {q["key"]: q for q in (await _dashboard(client, tok, eid))["questions"]}
    assert _buckets(qs["yes_no"]) == [
        ("option", "Yes", 3), ("option", "No", 3), ("other", "other", 1),
        ("unanswered", "unanswered", 1),
    ]
    assert _buckets(qs["count"]) == [
        ("value", "0", 2), ("value", "-3", 1), ("value", "0.5", 1), ("other", "other", 2),
        ("unanswered", "unanswered", 2),
    ]
    # [""] is a non-empty array: answered, but it names no option.
    assert _buckets(qs["picks"]) == [
        ("option", "A", 3), ("option", "B", 2), ("other", "other", 1),
        ("unanswered", "unanswered", 3),
    ]
    assert _buckets(qs["one"]) == [
        ("option", "A", 2), ("option", "B", 1), ("other", "other", 2),
        ("unanswered", "unanswered", 3),
    ]


async def test_number_buckets_take_numbers_and_numeric_strings_only(client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    eid = (await create_event(client, tok))["id"]
    size = await _add_field(client, tok, eid, "size", "number")
    for value in (1, "1", " 1 ", "abc", "1.0", "-2e3", ".5", "1.2.3", "", False, [1]):
        await _post_lead(client, tok, eid, captured_at="2026-05-04T10:00:00-07:00",
                         custom_values=[_cv(size, value)])
    q = (await _dashboard(client, tok, eid))["questions"][0]
    # Grouped by text form: 1 and 1.0 stay separate values.
    assert _buckets(q) == [
        ("value", "1", 3), ("value", "-2e3", 1), ("value", ".5", 1), ("value", "1.0", 1),
        ("other", "other", 4), ("unanswered", "unanswered", 1),
    ]


# --------------------------------------------------------------------------- #
# CSV
# --------------------------------------------------------------------------- #
async def test_dashboard_csv_is_one_flat_file_with_every_section(client, db_session):
    tokens, ids, eid, _ = await _fixture(client, db_session)
    r = await client.get(f"/v1/events/{eid}/dashboard/export?format=csv",
                         headers=auth(tokens["owner"]))
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/csv")
    assert "attachment" in r.headers["content-disposition"]
    assert "no-store" in r.headers["cache-control"]
    rows = _csv(r.text)
    assert rows[0] == CSV_HEADER
    body = rows[1:]
    assert all(len(row) == 4 for row in body)

    generated_at = r.headers["x-export-generated-at"]
    assert ["summary", "computed_at", generated_at, ""] in body
    for row in (
        ["summary", "total_leads", "7", ""],
        ["summary", "unique_reps", "3", ""],
        ["summary", "hot_leads", "3", ""],
        ["summary", "leads_with_notes", "1", ""],
        ["rep", "alice", "3", "total_leads"],
        ["rep", "alice", "1", "review_open"],
        ["day", "before_event", "1", ""],
        ["day", "2026-05-06", "0", ""],
        ["day", "after_event", "1", ""],
        ["hot_lead", "Ada Lovelace", "Acme", "alice"],
        ["company", "ACME", "3", ""],
        ["consent", "none", "1", ""],
        ["question", "Yes", "2", "Follow Up"],
        ["question", "unanswered", "4", "Team Size"],
    ):
        assert row in body, row
    assert sum(int(v) for s, _, v, _ in body if s == "day") == 7
    assert sum(int(v) for s, _, v, _ in body if s == "consent") == 7

    # One payload-free activity row: counts only.
    async with SessionLocal() as db:
        acts = list((await db.execute(select(AdminActivity).where(
            AdminActivity.action == "export.dashboard_csv_generated"))).scalars())
    assert len(acts) == 1
    assert str(acts[0].target_id) == eid and acts[0].target_type == "event"
    assert acts[0].changed_fields == [] and acts[0].counts == {"leads": 7, "rows": len(body)}


async def test_dashboard_csv_neutralizes_hostile_cells(client):
    owner = (await otp_login(client, "owner@example.com"))["access_token"]
    rep = (await otp_login(client, "rep@example.com"))["access_token"]
    rep_id = await _me_id(client, rep)
    r = await client.patch(f"/v1/users/{rep_id}", json={"full_name": "@SUM(1+1)"},
                           headers=auth(owner))
    assert r.status_code == 200, r.text
    eid = (await create_event(client, owner))["id"]
    pick = await _add_field(client, owner, eid, "pick", "single_select", ["=1+1", "ok"],
                            label="-2+3 pick")
    num = await _add_field(client, owner, eid, "num", "number")
    await _post_lead(client, rep, eid, captured_at="2026-05-04T10:00:00-07:00",
                     email="evil@ex.com", first_name="=HYPERLINK(\"http://x\")",
                     last_name="Doe", company="+cmd|' /C calc'!A0", hot_flag=True,
                     custom_values=[_cv(pick, "=1+1"), _cv(num, "-5")])
    await _post_lead(client, rep, eid, captured_at="2026-05-04T11:00:00-07:00",
                     email="tab@ex.com", last_name="Tab", company="\t=1+2", hot_flag=True,
                     first_name="\rCR")
    r = await client.get(f"/v1/events/{eid}/dashboard/export?format=csv", headers=auth(owner))
    assert r.status_code == 200, r.text
    rows = _csv(r.text)
    for row in rows:
        for cell in row:
            assert not cell.startswith(FORMULA_PREFIXES), (row, cell)
    body = rows[1:]
    assert ["rep", "'@SUM(1+1)", "2", "total_leads"] in body
    assert ["company", "'+cmd|' /C calc'!A0", "1", ""] in body
    assert ["hot_lead", "'=HYPERLINK(\"http://x\") Doe", "'+cmd|' /C calc'!A0",
            "'@SUM(1+1)"] in body
    assert ["question", "'=1+1", "1", "'-2+3 pick"] in body
    assert ["question", "'-5", "1", "Num"] in body
    # The JSON keeps the values as stored; only the spreadsheet file is neutralized.
    d = await _dashboard(client, owner, eid)
    assert {c["company"] for c in d["top_companies"]} == {"+cmd|' /C calc'!A0", "\t=1+2"}


async def test_dashboard_csv_rejects_other_formats(client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    eid = (await create_event(client, tok))["id"]
    for fmt in ("json", "xlsx"):
        r = await client.get(f"/v1/events/{eid}/dashboard/export?format={fmt}",
                             headers=auth(tok))
        assert r.status_code == 400, r.text
    async with SessionLocal() as db:
        assert (await db.execute(select(AdminActivity).where(
            AdminActivity.action == "export.dashboard_csv_generated"))).first() is None


# --------------------------------------------------------------------------- #
# Access
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("path", ["dashboard", "dashboard/export?format=csv"])
async def test_members_are_refused_and_admins_allowed_on_both_endpoints(client, path):
    owner = (await otp_login(client, "owner@example.com"))["access_token"]
    member = (await otp_login(client, "member@example.com"))["access_token"]
    admin = (await otp_login(client, "admin@example.com"))["access_token"]
    r = await client.patch(f"/v1/users/{await _me_id(client, admin)}", json={"role": "admin"},
                           headers=auth(owner))
    assert r.status_code == 200, r.text
    eid = (await create_event(client, owner))["id"]
    await _post_lead(client, member, eid, captured_at="2026-05-04T10:00:00-07:00",
                     email="m1@ex.com", hot_flag=True)

    r = await client.get(f"/v1/events/{eid}/{path}", headers=auth(member))
    assert r.status_code == 403, r.text
    assert "m1@ex.com" not in r.text
    for tok in (owner, admin):
        assert (await client.get(f"/v1/events/{eid}/{path}", headers=auth(tok))).status_code == 200
    assert (await client.get(f"/v1/events/{eid}/{path}")).status_code in (401, 403)
    r = await client.get(f"/v1/events/{uuid.uuid4()}/{path}", headers=auth(owner))
    assert r.status_code == 404


# --------------------------------------------------------------------------- #
# Statement budget (DASH-1: <= 11 inside event_dashboard(); 2 reserved, so <= 9 here)
# --------------------------------------------------------------------------- #
async def _count_statements(eid: str) -> int:
    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    async with SessionLocal() as db:
        await stats.begin_snapshot(db)
        event = await db.get(Event, uuid.UUID(eid))
        sa_event.listen(engine.sync_engine, "before_cursor_execute", record)
        try:
            dashboard = await stats.event_dashboard(db, event, stats.weights_from_settings())
        finally:
            sa_event.remove(engine.sync_engine, "before_cursor_execute", record)
    assert dashboard.total_leads > 0 and dashboard.questions
    return len(statements)


async def test_event_dashboard_stays_within_its_statement_budget(client, db_session):
    tokens, _, eid, _ = await _fixture(client, db_session)
    first = await _count_statements(eid)
    assert first <= 9, f"event_dashboard() issued {first} statements; the budget is 9"

    # More reps, leads, and questions must not add statements (no per-row or per-question query).
    for i in range(3):
        rep = (await otp_login(client, f"extra{i}@example.com"))["access_token"]
        q = await _add_field(client, tokens["owner"], eid, f"extra_{i}", "single_select", ["x"])
        for j in range(3):
            await _post_lead(client, rep, eid, captured_at="2026-05-05T10:00:00-07:00",
                             email=f"e{i}{j}@ex.com", company=f"Co {j}", hot_flag=True,
                             custom_values=[_cv(q, "x")])
    assert await _count_statements(eid) == first


@pytest.mark.parametrize("path", ["dashboard", "dashboard/export?format=csv"])
async def test_a_capture_committed_mid_read_does_not_split_the_populations(
    client, db_session, path
):
    """Phones sync while an admin reads the dashboard. The request runs in one snapshot, so a
    lead committed between two of its statements is in no section rather than in some."""
    tokens, ids, eid, fq = await _fixture(client, db_session)
    dsn = os.environ["DATABASE_URL"].replace("+asyncpg", "")
    inserted: list[int] = []

    async def commit_a_lead() -> None:
        conn = await asyncpg.connect(dsn)
        try:
            async with conn.transaction():
                lead_id = uuid.uuid4()
                await conn.execute(
                    "INSERT INTO lead (id, event_id, captured_by, client_uuid, email, company,"
                    " hot_flag, scorable, source_type, needs_review, edited_fields, consent_basis,"
                    " consent_method, dedup_state, captured_at) VALUES ($1, $2, $3, $4,"
                    " 'mid@ex.com', 'Midway', true, true, 'manual', true, '[]', 'consent',"
                    " 'event_default', 'primary', '2026-05-06T10:00:00-07:00')",
                    lead_id, uuid.UUID(eid), uuid.UUID(ids["bob"]), uuid.uuid4(),
                )
                await conn.execute(
                    "INSERT INTO lead_custom_value (id, lead_id, event_custom_field_id, key, value)"
                    " VALUES ($1, $2, $3, 'follow_up', 'true')",
                    uuid.uuid4(), lead_id, uuid.UUID(fq["follow_up"]["id"]),
                )
        finally:
            await conn.close()

    def after_first_lead_query(conn, cursor, statement, parameters, context, executemany):
        if not inserted and "FROM lead" in statement:
            inserted.append(1)
            await_only(commit_a_lead())

    sa_event.listen(engine.sync_engine, "after_cursor_execute", after_first_lead_query)
    try:
        r = await client.get(f"/v1/events/{eid}/{path}", headers=auth(tokens["owner"]))
    finally:
        sa_event.remove(engine.sync_engine, "after_cursor_execute", after_first_lead_query)
    assert r.status_code == 200, r.text
    assert inserted

    if path == "dashboard":
        d = r.json()
        assert d["total_leads"] == 7
        assert _day_sum(d["days"]) == 7
        assert sum(c["leads"] for c in d["consent"]) == 7
        assert sum(rep["review_open"] for rep in d["reps"]) == 1
        assert len(d["recent_hot_leads"]) == d["hot_leads"] == 3
        follow_up = next(q for q in d["questions"] if q["key"] == "follow_up")
        assert sum(b["leads"] for b in follow_up["buckets"]) == follow_up["denominator"] == 7
    else:
        body = _csv(r.text)[1:]
        assert ["summary", "total_leads", "7", ""] in body
        assert sum(int(v) for s, _, v, _ in body if s == "day") == 7
        assert sum(int(v) for s, _, v, _ in body if s == "consent") == 7
        assert "Midway" not in r.text
    # The next read sees the new lead in every section.
    after = await _dashboard(client, tokens["owner"], eid)
    assert after["total_leads"] == sum(c["leads"] for c in after["consent"]) == 8
    assert _day_sum(after["days"]) == 8


async def test_the_snapshot_fails_closed():
    """The guarantee holds only if the snapshot starts the transaction, so both halves refuse
    to run without it rather than return numbers that may not reconcile."""
    async with SessionLocal() as db:
        await db.execute(text("SELECT 1"))  # the transaction began at READ COMMITTED
        with pytest.warns(SAWarning, match="execution_options ignored"):
            with pytest.raises(RuntimeError):
                await stats.begin_snapshot(db)
    async with SessionLocal() as db:
        with pytest.raises(RuntimeError):
            await stats.event_dashboard(db, None, stats.weights_from_settings())
