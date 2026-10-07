"""M2 stats + leaderboard control set.

Every assertion is checked against hand-computed truth (the M2 acceptance bar: numbers
match a hand-computed control set). The default leaderboard weights are
scorable=1, notes=2, hot=3, custom=2, so:

    score = scorable_leads + 2*leads_with_notes + 3*hot_leads + 2*leads_with_custom_fields
"""

import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from tests.helpers import auth, create_event, otp_login

TZ = "America/Los_Angeles"  # the create_event helper's event timezone (PDT = UTC-7 in May)


async def _me_id(client, token: str) -> str:
    r = await client.get("/v1/me", headers=auth(token))
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def _post_lead(client, token: str, event_id: str, *, captured_at: str, **fields) -> dict:
    """Ingest one lead; client_uuid doubles as the Idempotency-Key (per the leads contract)."""
    cu = str(uuid.uuid4())
    body = {"client_uuid": cu, "captured_at": captured_at, "source_type": "manual", **fields}
    r = await client.post(
        f"/v1/events/{event_id}/leads",
        json=body,
        headers={**auth(token), "Idempotency-Key": cu},
    )
    assert r.status_code in (200, 201), r.text
    return r.json()


async def _add_field(client, token: str, event_id: str, key: str = "campaign") -> dict:
    r = await client.post(
        f"/v1/events/{event_id}/custom-fields",
        json={"key": key, "label": key.title(), "field_type": "text"},
        headers=auth(token),
    )
    assert r.status_code == 201, r.text
    return r.json()


def _by_user(rows: list[dict]) -> dict[str, dict]:
    return {r["user_id"]: r for r in rows}


# --------------------------------------------------------------------------- #
# A shared, hand-computed control set: 3 reps, 8 leads, one event.
# --------------------------------------------------------------------------- #
async def _control_set(client):
    """Build the canonical 8-lead control set and return (tokens, ids, event_id).

    Alice (4 leads): A1 email+notes+hot+custom, A2 email+notes, A3 email-only,
                     A4 empty (not scorable).
    Bob   (3 leads): B1 email+notes+hot, B2 email+notes+hot+custom,
                     B3 emailless name+company (scorable, no notes/hot/custom).
    Owner (1 lead):  O1 email+notes.
    """
    owner = (await otp_login(client, "owner@example.com"))["access_token"]  # first user -> owner
    alice = (await otp_login(client, "alice@example.com"))["access_token"]
    bob = (await otp_login(client, "bob@example.com"))["access_token"]
    owner_id, alice_id, bob_id = (
        await _me_id(client, owner),
        await _me_id(client, alice),
        await _me_id(client, bob),
    )
    event = await create_event(client, owner)
    eid = event["id"]
    field = await _add_field(client, owner, eid)
    cv = [{"field_id": field["id"], "key": field["key"], "value": "Q3-Booth"}]

    # Alice — captured across two event-local hours (10:00 and 11:00 PDT).
    await _post_lead(client, alice, eid, captured_at="2026-05-04T10:15:00-07:00",
                     email="a1@ex.com", notes="great chat", hot_flag=True, custom_values=cv)
    await _post_lead(client, alice, eid, captured_at="2026-05-04T10:45:00-07:00",
                     email="a2@ex.com", notes="follow up")
    await _post_lead(client, alice, eid, captured_at="2026-05-04T11:05:00-07:00",
                     email="a3@ex.com")
    # A4 is empty (no email, no name, no company) -> not scorable.
    await _post_lead(client, alice, eid, captured_at="2026-05-04T11:30:00-07:00")

    # Bob + Owner — all in the 12:00 PDT hour.
    await _post_lead(client, bob, eid, captured_at="2026-05-04T12:00:00-07:00",
                     email="b1@ex.com", notes="hot prospect", hot_flag=True)
    await _post_lead(client, bob, eid, captured_at="2026-05-04T12:10:00-07:00",
                     email="b2@ex.com", notes="demo next qtr", hot_flag=True, custom_values=cv)
    await _post_lead(client, bob, eid, captured_at="2026-05-04T12:20:00-07:00",
                     first_name="Grace", last_name="Hopper", company="USN")  # emailless, scorable
    await _post_lead(client, owner, eid, captured_at="2026-05-04T12:30:00-07:00",
                     email="o1@ex.com", notes="quick note")

    return (
        {"owner": owner, "alice": alice, "bob": bob},
        {"owner": owner_id, "alice": alice_id, "bob": bob_id},
        eid,
    )


async def test_event_stats_match_hand_computed_control_set(client):
    tokens, ids, eid = await _control_set(client)
    r = await client.get(f"/v1/events/{eid}/stats", headers=auth(tokens["owner"]))
    assert r.status_code == 200, r.text
    s = r.json()

    # Event-level totals (all 8 primary leads).
    assert s["total_leads"] == 8
    assert s["unique_reps"] == 3
    assert s["hot_leads"] == 3  # A1, B1, B2
    assert s["leads_with_notes"] == 5  # A1, A2, B1, B2, O1
    assert s["note_rate"] == pytest.approx(5 / 8)
    assert "computed_at" in s

    # Leads over time, bucketed by event-LOCAL hour (proves AT TIME ZONE, not UTC).
    buckets = {b["hour"][:13]: b["count"] for b in s["leads_over_time"]}
    assert buckets == {"2026-05-04T10": 2, "2026-05-04T11": 2, "2026-05-04T12": 4}

    # Per-teammate rollup + score.
    bt = _by_user(s["by_teammate"])
    alice, bob, owner = bt[ids["alice"]], bt[ids["bob"]], bt[ids["owner"]]

    assert (alice["total_leads"], alice["scorable_leads"], alice["leads_with_notes"],
            alice["hot_leads"], alice["leads_with_custom_fields"]) == (4, 3, 2, 1, 1)
    assert alice["score"] == 3 + 2 * 2 + 3 * 1 + 2 * 1  # 12
    assert alice["note_rate"] == pytest.approx(2 / 4)

    assert (bob["total_leads"], bob["scorable_leads"], bob["leads_with_notes"],
            bob["hot_leads"], bob["leads_with_custom_fields"]) == (3, 3, 2, 2, 1)
    assert bob["score"] == 3 + 2 * 2 + 3 * 2 + 2 * 1  # 15

    assert (owner["scorable_leads"], owner["leads_with_notes"], owner["hot_leads"]) == (1, 1, 0)
    assert owner["score"] == 1 + 2 * 1  # 3


async def test_personal_stats_match_control_set(client):
    tokens, ids, eid = await _control_set(client)
    r = await client.get(f"/v1/events/{eid}/stats/me", headers=auth(tokens["alice"]))
    assert r.status_code == 200, r.text
    me = r.json()
    assert me["my_leads"] == 4
    assert me["my_notes"] == 2
    assert me["my_hot_leads"] == 1
    assert me["note_rate"] == pytest.approx(2 / 4)

    # Owner sees only their own single lead.
    r = await client.get(f"/v1/events/{eid}/stats/me", headers=auth(tokens["owner"]))
    o = r.json()
    assert (o["my_leads"], o["my_notes"], o["my_hot_leads"]) == (1, 1, 0)
    assert o["note_rate"] == pytest.approx(1.0)


async def test_personal_stats_today_is_event_local_and_by_capture_day(client, db_session):
    """`my_leads_today` buckets on captured_at in the event's timezone, so an offline lead
    captured yesterday (local) but synced today belongs to yesterday."""
    from app.core import stats
    from app.models import Event

    token = (await otp_login(client, "rep@example.com"))["access_token"]
    uid = uuid.UUID(await _me_id(client, token))
    event = await create_event(client, token)
    eid = event["id"]

    # Two leads on event-local 2026-05-05, one on 2026-05-04 (incl. a late-night capture).
    await _post_lead(client, token, eid, captured_at="2026-05-05T09:00:00-07:00", email="t1@ex.com")
    await _post_lead(client, token, eid, captured_at="2026-05-05T20:00:00-07:00", email="t2@ex.com")
    await _post_lead(client, token, eid, captured_at="2026-05-04T23:30:00-07:00", email="t3@ex.com")

    ev = await db_session.get(Event, uuid.UUID(eid))
    ref = datetime(2026, 5, 5, 12, 0, tzinfo=ZoneInfo(TZ))  # "now" = midday May 5, event-local
    ps = await stats.personal_stats(db_session, ev, uid, now=ref)
    assert ps.my_leads == 3
    assert ps.my_leads_today == 2  # only the two captured on May 5 (local)


async def test_leaderboard_ranks_categories_and_my_rank(client):
    tokens, ids, eid = await _control_set(client)
    r = await client.get(f"/v1/events/{eid}/leaderboard", headers=auth(tokens["bob"]))
    assert r.status_code == 200, r.text
    lb = r.json()
    assert lb["enabled"] is True
    assert lb["weights"] == {"scorable": 1, "notes": 2, "hot": 3, "custom": 2}

    # Most leads (by score): Bob 15 > Alice 12 > Owner 3.
    ml = lb["most_leads"]
    assert [(row["user_id"], row["rank"], row["score"]) for row in ml] == [
        (ids["bob"], 1, 15),
        (ids["alice"], 2, 12),
        (ids["owner"], 3, 3),
    ]
    # Bob is the caller -> his own rank.
    assert lb["my_rank"] == 1

    # Best notes (note rate, min-leads gate excludes Owner's 1-lead 100%): Bob 0.667 > Alice 0.5.
    bn = lb["best_notes"]
    assert [row["user_id"] for row in bn] == [ids["bob"], ids["alice"]]
    assert bn[0]["note_rate"] == pytest.approx(2 / 3)
    assert ids["owner"] not in {row["user_id"] for row in bn}

    # Most hot: Bob 2 > Alice 1; Owner (0 hot) is not on this board.
    mh = lb["most_hot"]
    assert [(row["user_id"], row["hot_leads"]) for row in mh] == [
        (ids["bob"], 2),
        (ids["alice"], 1),
    ]

    # Single source of truth: leaderboard rows == /stats by_teammate for the same user.
    s = (await client.get(f"/v1/events/{eid}/stats", headers=auth(tokens["bob"]))).json()
    bt = _by_user(s["by_teammate"])
    for row in ml:
        assert row["score"] == bt[row["user_id"]]["score"]
        assert row["scorable_leads"] == bt[row["user_id"]]["scorable_leads"]


async def test_best_notes_excludes_reps_with_no_notes(client, db_session):
    """A rep with 0 notes never wins Best Notes, even when they meet the min-leads gate.

    The owner has 3 leads with no notes; the teammate has 2 leads, both with notes, so the
    default gate (3 leads) keeps them off the board. Nobody qualifies, so the board is empty.
    """
    from app.core import stats
    from app.models import Event

    owner = (await otp_login(client, "owner@example.com"))["access_token"]
    mate = (await otp_login(client, "mate@example.com"))["access_token"]
    owner_id, mate_id = await _me_id(client, owner), await _me_id(client, mate)
    eid = (await create_event(client, owner))["id"]
    ts = "2026-05-04T10:00:00-07:00"

    await _post_lead(client, owner, eid, captured_at=ts, email="o1@ex.com", hot_flag=True)
    await _post_lead(client, owner, eid, captured_at=ts, email="o2@ex.com", hot_flag=True)
    await _post_lead(client, owner, eid, captured_at=ts, email="o3@ex.com")
    await _post_lead(client, mate, eid, captured_at=ts, email="m1@ex.com", notes="wants a demo")
    await _post_lead(client, mate, eid, captured_at=ts, email="m2@ex.com", notes="call in Q3")

    lb = (await client.get(f"/v1/events/{eid}/leaderboard", headers=auth(owner))).json()
    assert lb["best_notes"] == []
    assert owner_id in {row["user_id"] for row in lb["most_leads"]}  # still on the main board

    # With a lower gate the teammate qualifies; the 0-note owner still does not.
    ev = await db_session.get(Event, uuid.UUID(eid))
    low = await stats.leaderboard(
        db_session, ev, stats.weights_from_settings(), best_notes_min_leads=1
    )
    assert [(str(s.user_id), s.rank) for s in low.best_notes] == [(mate_id, 1)]

    # A third lead (no note) lifts the teammate over the default gate at a 2/3 note rate.
    await _post_lead(client, mate, eid, captured_at=ts, email="m3@ex.com")
    lb = (await client.get(f"/v1/events/{eid}/leaderboard", headers=auth(owner))).json()
    assert [(row["user_id"], row["rank"]) for row in lb["best_notes"]] == [(mate_id, 1)]
    assert lb["best_notes"][0]["note_rate"] == pytest.approx(2 / 3)


async def test_best_notes_drops_zero_note_rep_without_consuming_a_rank(client):
    """With qualifying reps present, a 0-note rep (the most leads on the event) is absent from
    Best Notes, the remaining reps rank 1..n with no gap, and the rep keeps their main-board
    rank and my_rank."""
    owner = (await otp_login(client, "owner@example.com"))["access_token"]
    a = (await otp_login(client, "a@example.com"))["access_token"]
    b = (await otp_login(client, "b@example.com"))["access_token"]
    owner_id, a_id, b_id = (
        await _me_id(client, owner), await _me_id(client, a), await _me_id(client, b)
    )
    eid = (await create_event(client, owner))["id"]
    ts = "2026-05-04T10:00:00-07:00"

    for i in range(6):  # owner: 6 hot leads, no notes -> tops the main board
        await _post_lead(client, owner, eid, captured_at=ts, email=f"o{i}@ex.com", hot_flag=True)
    # a: 3/3 notes; b: exactly one note in three leads (the smallest rate that qualifies).
    for i in range(3):
        await _post_lead(client, a, eid, captured_at=ts, email=f"a{i}@ex.com", notes=f"note {i}")
    await _post_lead(client, b, eid, captured_at=ts, email="b0@ex.com", notes="one note")
    await _post_lead(client, b, eid, captured_at=ts, email="b1@ex.com")
    await _post_lead(client, b, eid, captured_at=ts, email="b2@ex.com")

    lb = (await client.get(f"/v1/events/{eid}/leaderboard", headers=auth(owner))).json()
    assert [(r["user_id"], r["rank"], r["leads_with_notes"]) for r in lb["best_notes"]] == [
        (a_id, 1, 3),
        (b_id, 2, 1),
    ]
    assert lb["best_notes"][1]["note_rate"] == pytest.approx(1 / 3)
    assert lb["most_leads"][0]["user_id"] == owner_id
    assert lb["my_rank"] == 1


async def test_best_notes_ignores_whitespace_and_duplicate_only_notes(client, db_session):
    """Eligibility uses the same note definition as the score: a rep whose only "notes" are
    whitespace-only, or sit on a dedup_state='duplicate' lead, has 0 notes and is not ranked."""
    from app.models import Lead

    ws = (await otp_login(client, "ws@example.com"))["access_token"]
    dup = (await otp_login(client, "dup@example.com"))["access_token"]
    ws_id, dup_id = await _me_id(client, ws), await _me_id(client, dup)
    eid = (await create_event(client, ws))["id"]
    ts = "2026-05-04T10:00:00-07:00"

    for i, note in enumerate(["   ", "\t\n", ""]):
        await _post_lead(client, ws, eid, captured_at=ts, email=f"w{i}@ex.com", notes=note)
    for i in range(3):
        await _post_lead(client, dup, eid, captured_at=ts, email=f"d{i}@ex.com")
    db_session.add(Lead(
        event_id=uuid.UUID(eid), captured_by=uuid.UUID(dup_id), client_uuid=uuid.uuid4(),
        email="d0@ex.com", notes="noted on the duplicate", scorable=True,
        dedup_state="duplicate", captured_at=datetime(2026, 5, 4, 17, 5, tzinfo=ZoneInfo("UTC")),
    ))
    await db_session.commit()

    lb = (await client.get(f"/v1/events/{eid}/leaderboard", headers=auth(ws))).json()
    assert {r["user_id"] for r in lb["most_leads"]} == {ws_id, dup_id}
    assert lb["best_notes"] == []


@pytest.mark.xfail(
    reason="PROPOSED CONTRACT: _notes_nonempty uses Postgres `~ '\\S'`, which treats U+00A0 "
    "(a Unicode White_Space char) as content, so an NBSP-only note earns Best Notes credit.",
    strict=False,
)
async def test_proposed_contract_nbsp_only_notes_do_not_count(client):
    """PROPOSED CONTRACT: a note made only of Unicode whitespace (NBSP, as pasted from a
    rich-text source) is as empty as "   " and must not put a rep on Best Notes."""
    t = (await otp_login(client, "nbsp@example.com"))["access_token"]
    eid = (await create_event(client, t))["id"]
    for i in range(3):
        await _post_lead(client, t, eid, captured_at="2026-05-04T10:00:00-07:00",
                         email=f"nb{i}@ex.com", notes="  ")
    lb = (await client.get(f"/v1/events/{eid}/leaderboard", headers=auth(t))).json()
    assert lb["best_notes"] == []


async def test_best_notes_settings_gate_still_requires_a_note(client, db_session, monkeypatch):
    """The settings-driven gate (no explicit best_notes_min_leads) is read, and even at 0 a rep
    with leads but no notes stays off while a 1-lead noted rep qualifies."""
    from app.config import settings
    from app.core import stats
    from app.models import Event

    monkeypatch.setattr(settings, "leaderboard_best_notes_min_leads", 0)
    quiet = (await otp_login(client, "quiet@example.com"))["access_token"]
    noted = (await otp_login(client, "noted@example.com"))["access_token"]
    noted_id = await _me_id(client, noted)
    eid = (await create_event(client, quiet))["id"]
    ts = "2026-05-04T10:00:00-07:00"
    await _post_lead(client, quiet, eid, captured_at=ts, email="q@ex.com")
    await _post_lead(client, noted, eid, captured_at=ts, email="n@ex.com", notes="demo")

    ev = await db_session.get(Event, uuid.UUID(eid))
    lb = await stats.leaderboard(db_session, ev, stats.weights_from_settings())
    assert [(str(s.user_id), s.rank, s.note_rate) for s in lb.best_notes] == [(noted_id, 1, 1.0)]


async def test_best_notes_rate_ties_break_on_note_count_then_share_rank(client, db_session):
    """Equal note rates rank the rep with more notes first; an exact (rate, notes) tie shares a
    rank and the next rep skips (1,2,2,4). 1/3 and 2/6 must compare as the same rate."""
    from app.core import stats
    from app.models import Event

    tok = {}
    for name in ("six", "three_a", "three_b", "half"):
        tok[name] = (await otp_login(client, f"{name}@example.com"))["access_token"]
    ids = {name: await _me_id(client, t) for name, t in tok.items()}
    eid = (await create_event(client, tok["six"]))["id"]
    ts = "2026-05-04T10:00:00-07:00"

    async def leads(name: str, total: int, noted: int) -> None:
        for i in range(total):
            note = f"n{i}" if i < noted else None
            await _post_lead(client, tok[name], eid, captured_at=ts,
                             email=f"{name}{i}@ex.com", notes=note)

    await leads("six", 6, 2)      # 2/6 = 1/3, 2 notes
    await leads("three_a", 3, 1)  # 1/3, 1 note
    await leads("three_b", 3, 1)  # 1/3, 1 note (exact tie with three_a)
    await leads("half", 4, 1)     # 1/4 — lower rate, ranks after the tie block

    ev = await db_session.get(Event, uuid.UUID(eid))
    lb = await stats.leaderboard(db_session, ev, stats.weights_from_settings())
    got = [(str(s.user_id), s.rank) for s in lb.best_notes]
    assert got[0] == (ids["six"], 1)
    assert set(got[1:3]) == {(ids["three_a"], 2), (ids["three_b"], 2)}
    assert got[3] == (ids["half"], 4)


async def test_most_hot_excludes_reps_with_no_hot_leads(client):
    """A rep with 0 hot leads never ranks in Most Hot, even with more leads (and a higher
    score) than the rep who has the only hot lead. They keep their main-board rank."""
    owner = (await otp_login(client, "owner@example.com"))["access_token"]
    mate = (await otp_login(client, "mate@example.com"))["access_token"]
    owner_id, mate_id = await _me_id(client, owner), await _me_id(client, mate)
    eid = (await create_event(client, owner))["id"]
    ts = "2026-05-04T10:00:00-07:00"

    for i in range(3):  # owner: 3 leads with notes, none hot -> score 9, tops the main board
        await _post_lead(client, owner, eid, captured_at=ts, email=f"o{i}@ex.com", notes="n")
    await _post_lead(client, mate, eid, captured_at=ts, email="m1@ex.com", hot_flag=True)

    lb = (await client.get(f"/v1/events/{eid}/leaderboard", headers=auth(owner))).json()
    assert [(r["user_id"], r["rank"], r["hot_leads"]) for r in lb["most_hot"]] == [
        (mate_id, 1, 1)
    ]
    assert lb["most_leads"][0]["user_id"] == owner_id
    assert lb["my_rank"] == 1


async def test_most_hot_is_empty_when_no_rep_has_a_hot_lead(client):
    """When nobody has a hot lead, Most Hot is an empty list, not every rep tied at 0."""
    owner = (await otp_login(client, "owner@example.com"))["access_token"]
    mate = (await otp_login(client, "mate@example.com"))["access_token"]
    eid = (await create_event(client, owner))["id"]
    ts = "2026-05-04T10:00:00-07:00"

    for i in range(3):
        await _post_lead(client, owner, eid, captured_at=ts, email=f"o{i}@ex.com")
    await _post_lead(client, mate, eid, captured_at=ts, email="m1@ex.com", notes="demo")

    lb = (await client.get(f"/v1/events/{eid}/leaderboard", headers=auth(owner))).json()
    assert len(lb["most_leads"]) == 2
    assert lb["most_hot"] == []


async def test_most_hot_ties_break_on_score_then_share_rank_without_zero_hot_gaps(client):
    """Among reps who qualify, equal hot counts rank the higher score first and an exact
    (hot, score) tie shares a rank with a skip (1,2,3,3). The 0-hot rep with the top score
    is not on the board and does not consume a rank slot."""
    tok = {}
    for name in ("two", "one_noted", "one_a", "one_b", "cold"):
        tok[name] = (await otp_login(client, f"{name}@example.com"))["access_token"]
    ids = {name: await _me_id(client, t) for name, t in tok.items()}
    eid = (await create_event(client, tok["two"]))["id"]
    ts = "2026-05-04T10:00:00-07:00"

    async def lead(name: str, i: int, **fields) -> None:
        await _post_lead(client, tok[name], eid, captured_at=ts, email=f"{name}{i}@ex.com",
                         **fields)

    await lead("two", 0, hot_flag=True)                 # 2 hot, score 2 + 6 = 8
    await lead("two", 1, hot_flag=True)
    await lead("one_noted", 0, hot_flag=True, notes="n")  # 1 hot, score 1 + 2 + 3 = 6
    await lead("one_a", 0, hot_flag=True)               # 1 hot, score 4
    await lead("one_b", 0, hot_flag=True)               # 1 hot, score 4 (exact tie with one_a)
    for i in range(5):                                  # 0 hot, score 5 + 10 = 15
        await lead("cold", i, notes="n")

    lb = (await client.get(f"/v1/events/{eid}/leaderboard", headers=auth(tok["two"]))).json()
    got = [(r["user_id"], r["rank"], r["hot_leads"], r["score"]) for r in lb["most_hot"]]
    assert got[:2] == [(ids["two"], 1, 2, 8), (ids["one_noted"], 2, 1, 6)]
    assert set(got[2:]) == {(ids["one_a"], 3, 1, 4), (ids["one_b"], 3, 1, 4)}
    assert len(got) == 4
    assert lb["most_leads"][0]["user_id"] == ids["cold"]


async def test_most_hot_gate_ignores_best_notes_min_leads(client, db_session):
    """The Best Notes min-leads knob does not leak into Most Hot: a 1-lead hot rep ranks and a
    many-lead 0-hot rep stays off at every min_leads value."""
    from app.core import stats
    from app.models import Event

    hot = (await otp_login(client, "hot@example.com"))["access_token"]
    cold = (await otp_login(client, "cold@example.com"))["access_token"]
    hot_id = await _me_id(client, hot)
    eid = (await create_event(client, hot))["id"]
    ts = "2026-05-04T10:00:00-07:00"
    await _post_lead(client, hot, eid, captured_at=ts, email="h0@ex.com", hot_flag=True)
    for i in range(4):
        await _post_lead(client, cold, eid, captured_at=ts, email=f"c{i}@ex.com", notes="n")

    ev = await db_session.get(Event, uuid.UUID(eid))
    for min_leads in (0, 1, 3, 100):
        lb = await stats.leaderboard(
            db_session, ev, stats.weights_from_settings(), best_notes_min_leads=min_leads
        )
        assert [(str(s.user_id), s.rank) for s in lb.most_hot] == [(hot_id, 1)], min_leads


async def test_most_hot_ignores_hot_flag_on_duplicate_leads(client, db_session):
    """A rep whose only hot flag sits on a dedup_state='duplicate' lead has 0 hot leads and is
    not on Most Hot (the gate uses the same primary-only count as the score)."""
    from app.models import Lead

    token = (await otp_login(client, "dup@example.com"))["access_token"]
    uid = uuid.UUID(await _me_id(client, token))
    eid = (await create_event(client, token))["id"]
    await _post_lead(client, token, eid, captured_at="2026-05-04T10:00:00-07:00",
                     email="dupe@ex.com")
    db_session.add(Lead(
        event_id=uuid.UUID(eid), captured_by=uid, client_uuid=uuid.uuid4(),
        email="dupe@ex.com", hot_flag=True, scorable=True, dedup_state="duplicate",
        captured_at=datetime(2026, 5, 4, 17, 5, tzinfo=ZoneInfo("UTC")),
    ))
    await db_session.commit()

    lb = (await client.get(f"/v1/events/{eid}/leaderboard", headers=auth(token))).json()
    assert [r["user_id"] for r in lb["most_leads"]] == [str(uid)]
    assert lb["most_hot"] == []


async def test_clearing_the_last_hot_flag_drops_rep_from_most_hot(client):
    """Integration through the lead edit path: un-flagging a rep's only hot lead takes them off
    Most Hot on the next read, and re-flagging puts them back (no cached standing)."""
    token = (await otp_login(client, "flip@example.com"))["access_token"]
    uid = await _me_id(client, token)
    eid = (await create_event(client, token))["id"]
    lead = await _post_lead(client, token, eid, captured_at="2026-05-04T10:00:00-07:00",
                            email="f0@ex.com", hot_flag=True)

    async def board() -> list[tuple[str, int]]:
        lb = (await client.get(f"/v1/events/{eid}/leaderboard", headers=auth(token))).json()
        return [(r["user_id"], r["hot_leads"]) for r in lb["most_hot"]]

    assert await board() == [(uid, 1)]
    for flag, expected in ((False, []), (True, [(uid, 1)])):
        r = await client.patch(f"/v1/leads/{lead['id']}", json={"hot_flag": flag},
                               headers=auth(token))
        assert r.status_code == 200, r.text
        assert await board() == expected


async def test_rank_ties_share_rank_and_skip(client):
    """RANK() semantics: an exact tie (same score AND same notes) shares a rank, and the
    next distinct score skips the consumed rank slots."""
    owner = (await otp_login(client, "owner@example.com"))["access_token"]
    p = (await otp_login(client, "p@example.com"))["access_token"]
    q = (await otp_login(client, "q@example.com"))["access_token"]
    pid, qid, oid = await _me_id(client, p), await _me_id(client, q), await _me_id(client, owner)
    eid = (await create_event(client, owner))["id"]
    ts = "2026-05-04T10:00:00-07:00"

    # P and Q: identical (1 scorable + 1 note each => score 3, notes 1) -> tie at rank 1.
    await _post_lead(client, p, eid, captured_at=ts, email="p1@ex.com", notes="n")
    await _post_lead(client, q, eid, captured_at=ts, email="q1@ex.com", notes="n")
    # Owner: 1 scorable, no notes => score 1 -> rank 3 (rank 2 is skipped).
    await _post_lead(client, owner, eid, captured_at=ts, email="o@ex.com")

    lb = (await client.get(f"/v1/events/{eid}/leaderboard", headers=auth(owner))).json()
    ranks = {row["user_id"]: row["rank"] for row in lb["most_leads"]}
    assert ranks[pid] == 1 and ranks[qid] == 1
    assert ranks[oid] == 3  # rank 2 consumed by the tie


async def test_notes_break_score_ties(client):
    """Equal score, different notes: the rep with more notes ranks higher (notes is the
    tiebreak in `ORDER BY score DESC, leads_with_notes DESC`)."""
    owner = (await otp_login(client, "owner@example.com"))["access_token"]
    hi = (await otp_login(client, "hi@example.com"))["access_token"]
    lo = (await otp_login(client, "lo@example.com"))["access_token"]
    hi_id, lo_id = await _me_id(client, hi), await _me_id(client, lo)
    eid = (await create_event(client, owner))["id"]
    ts = "2026-05-04T10:00:00-07:00"

    # hi: 2 scorable + 2 notes => score 2 + 2*2 = 6, notes = 2.
    await _post_lead(client, hi, eid, captured_at=ts, email="h1@ex.com", notes="a")
    await _post_lead(client, hi, eid, captured_at=ts, email="h2@ex.com", notes="b")
    # lo: 1 scorable + 1 note + 1 hot => score 1 + 2 + 3 = 6, notes = 1.
    await _post_lead(client, lo, eid, captured_at=ts, email="l1@ex.com", notes="x", hot_flag=True)

    lb = (await client.get(f"/v1/events/{eid}/leaderboard", headers=auth(owner))).json()
    scored = {row["user_id"]: row for row in lb["most_leads"]}
    assert scored[hi_id]["score"] == 6 and scored[lo_id]["score"] == 6  # genuine tie
    assert scored[hi_id]["rank"] == 1  # more notes -> wins the tie
    assert scored[lo_id]["rank"] == 2


async def test_custom_field_emptiness_for_jsonb_values(client):
    """leads_with_custom_fields counts a lead iff it has a non-empty JSONB custom value.
    Empty = null / "" / [] / {} (and absent). Deliberate 0 / false DO count."""
    token = (await otp_login(client, "rep@example.com"))["access_token"]
    uid = await _me_id(client, token)
    eid = (await create_event(client, token))["id"]
    field = await _add_field(client, token, eid)
    fid, key = field["id"], field["key"]
    ts = "2026-05-04T10:00:00-07:00"

    def cv(value):
        return [{"field_id": fid, "key": key, "value": value}]

    # Filled (3): a real string, numeric 0, boolean false.
    await _post_lead(client, token, eid, captured_at=ts, email="f1@ex.com",
                     custom_values=cv("ACME"))
    await _post_lead(client, token, eid, captured_at=ts, email="f2@ex.com", custom_values=cv(0))
    await _post_lead(client, token, eid, captured_at=ts, email="f3@ex.com", custom_values=cv(False))
    # Empty (6): empty string, whitespace string, escaped-whitespace, empty list, null, absent.
    await _post_lead(client, token, eid, captured_at=ts, email="e1@ex.com", custom_values=cv(""))
    await _post_lead(client, token, eid, captured_at=ts, email="e2@ex.com", custom_values=cv("   "))
    await _post_lead(client, token, eid, captured_at=ts, email="e3@ex.com",
                     custom_values=cv("\n\t"))
    await _post_lead(client, token, eid, captured_at=ts, email="e4@ex.com", custom_values=cv([]))
    await _post_lead(client, token, eid, captured_at=ts, email="e5@ex.com", custom_values=cv(None))
    await _post_lead(client, token, eid, captured_at=ts, email="e6@ex.com")

    s = (await client.get(f"/v1/events/{eid}/stats", headers=auth(token))).json()
    me = _by_user(s["by_teammate"])[uid]
    assert me["total_leads"] == 9
    assert me["leads_with_custom_fields"] == 3  # only "ACME", 0, False count


async def test_unknown_custom_field_id_is_rejected(client):
    """A rep can't attach a bogus custom field_id to earn the leaderboard custom term —
    ingest and patch both 422, and the failed ingest rolls back (no orphan lead)."""
    token = (await otp_login(client, "rep@example.com"))["access_token"]
    eid = (await create_event(client, token))["id"]
    bogus = [{"field_id": str(uuid.uuid4()), "key": "campaign", "value": "Q3"}]

    cu = str(uuid.uuid4())
    body = {"client_uuid": cu, "captured_at": "2026-05-04T10:00:00-07:00", "source_type": "manual",
            "email": "x@ex.com", "custom_values": bogus}
    r = await client.post(f"/v1/events/{eid}/leads", json=body,
                          headers={**auth(token), "Idempotency-Key": cu})
    assert r.status_code == 422, r.text
    leads = (await client.get(f"/v1/events/{eid}/leads", headers=auth(token))).json()
    assert leads["count"] == 0  # atomic rollback — no lead persisted

    # A clean lead, then a patch that tries to attach a bogus field_id -> 422.
    lead = await _post_lead(client, token, eid, captured_at="2026-05-04T10:00:00-07:00",
                            email="y@ex.com")
    p = await client.patch(f"/v1/leads/{lead['id']}", json={"custom_values": bogus},
                           headers=auth(token))
    assert p.status_code == 422, p.text


async def test_whitespace_only_notes_do_not_count(client):
    """A whitespace-only note ("  ") isn't real context — it must not earn the notes score term."""
    token = (await otp_login(client, "rep@example.com"))["access_token"]
    uid = await _me_id(client, token)
    eid = (await create_event(client, token))["id"]
    ts = "2026-05-04T10:00:00-07:00"
    await _post_lead(client, token, eid, captured_at=ts, email="n1@ex.com", notes="real note")
    await _post_lead(client, token, eid, captured_at=ts, email="n2@ex.com", notes="   ")
    await _post_lead(client, token, eid, captured_at=ts, email="n3@ex.com", notes="")

    s = (await client.get(f"/v1/events/{eid}/stats", headers=auth(token))).json()
    assert s["leads_with_notes"] == 1
    me = _by_user(s["by_teammate"])[uid]
    assert me["leads_with_notes"] == 1
    ps = (await client.get(f"/v1/events/{eid}/stats/me", headers=auth(token))).json()
    assert ps["my_notes"] == 1


async def test_duplicate_dedup_state_excluded_from_rollup(client, db_session):
    """A dedup_state='duplicate' lead is excluded from stats and score (only 'primary' counts)."""
    from app.models import Lead

    token = (await otp_login(client, "rep@example.com"))["access_token"]
    uid = uuid.UUID(await _me_id(client, token))
    eid = (await create_event(client, token))["id"]
    # One real primary lead with a note.
    await _post_lead(client, token, eid, captured_at="2026-05-04T10:00:00-07:00",
                     email="dupe@ex.com", notes="real")
    # Inject a 'duplicate' of the same person (the partial unique index only covers 'primary').
    db_session.add(Lead(
        event_id=uuid.UUID(eid), captured_by=uid, client_uuid=uuid.uuid4(),
        email="dupe@ex.com", notes="dup", hot_flag=True, scorable=True,
        dedup_state="duplicate", captured_at=datetime(2026, 5, 4, 17, 5, tzinfo=ZoneInfo("UTC")),
    ))
    await db_session.commit()

    s = (await client.get(f"/v1/events/{eid}/stats", headers=auth(token))).json()
    assert s["total_leads"] == 1  # the duplicate is not counted
    me = _by_user(s["by_teammate"])[str(uid)]
    assert (me["total_leads"], me["scorable_leads"], me["hot_leads"]) == (1, 1, 0)


async def test_leaderboard_toggle_off_disables_board_but_not_stats(client, db_session):
    from app.models import Event

    token = (await otp_login(client, "rep@example.com"))["access_token"]
    eid = (await create_event(client, token))["id"]
    await _post_lead(client, token, eid, captured_at="2026-05-04T10:00:00-07:00", email="x@ex.com")

    # Flip the per-event toggle off.
    ev = await db_session.get(Event, uuid.UUID(eid))
    ev.leaderboard_enabled = False
    await db_session.commit()

    lb = (await client.get(f"/v1/events/{eid}/leaderboard", headers=auth(token))).json()
    assert lb["enabled"] is False
    assert (lb["most_leads"], lb["best_notes"], lb["most_hot"], lb["my_rank"]) == ([], [], [], None)
    # Stats remain available regardless of the leaderboard toggle.
    s = await client.get(f"/v1/events/{eid}/stats", headers=auth(token))
    assert s.status_code == 200 and s.json()["total_leads"] == 1


async def test_empty_event_stats_and_leaderboard(client):
    token = (await otp_login(client, "rep@example.com"))["access_token"]
    eid = (await create_event(client, token))["id"]

    s = (await client.get(f"/v1/events/{eid}/stats", headers=auth(token))).json()
    assert (s["total_leads"], s["unique_reps"], s["hot_leads"]) == (0, 0, 0)
    assert s["note_rate"] is None  # undefined on zero leads, not 0
    assert s["leads_over_time"] == [] and s["by_teammate"] == []

    me = (await client.get(f"/v1/events/{eid}/stats/me", headers=auth(token))).json()
    assert (me["my_leads"], me["my_notes"], me["my_hot_leads"]) == (0, 0, 0)
    assert me["note_rate"] is None

    lb = (await client.get(f"/v1/events/{eid}/leaderboard", headers=auth(token))).json()
    assert (lb["most_leads"], lb["best_notes"], lb["most_hot"], lb["my_rank"]) == ([], [], [], None)


@pytest.mark.parametrize("path", ["stats", "stats/me", "leaderboard"])
async def test_stats_endpoints_require_auth(client, path):
    eid = uuid.uuid4()
    r = await client.get(f"/v1/events/{eid}/{path}")
    assert r.status_code in (401, 403)  # HTTPBearer rejects a missing token


@pytest.mark.parametrize("path", ["stats", "stats/me", "leaderboard"])
async def test_stats_unknown_event_is_404(client, path):
    token = (await otp_login(client, "rep@example.com"))["access_token"]
    r = await client.get(f"/v1/events/{uuid.uuid4()}/{path}", headers=auth(token))
    assert r.status_code == 404
