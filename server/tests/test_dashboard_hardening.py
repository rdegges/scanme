"""Event dashboard hardening (DASH-1): the caps, the CSV's agreement with the JSON, the
snapshot's effect on pooled connections, and data the capture API accepts.

`test_dashboard.py` pins the hand-computed fixture; these tests cover what it leaves out:
more than 100 hot leads, more than 10 companies, non-ASCII text, duplicates that carry
answers, edited option lists, and the production connection pool.
"""

import os
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import AsyncAdaptedQueuePool

from app.core import stats
from app.database import SessionLocal
from app.models import AdminActivity, Lead, LeadCustomValue
from tests.helpers import auth, create_event, otp_login
from tests.test_dashboard import (
    _add_field,
    _buckets,
    _create_event,
    _csv,
    _cv,
    _dashboard,
    _me_id,
    _post_lead,
)

UTC = ZoneInfo("UTC")
T0 = datetime(2026, 5, 5, 12, 0, tzinfo=UTC)  # inside the helper event's 05-04..05-07 range


def _lead(eid, uid, **kw) -> Lead:
    base = dict(
        event_id=uuid.UUID(eid), captured_by=uuid.UUID(uid), client_uuid=uuid.uuid4(),
        scorable=True, dedup_state="primary", consent_basis="consent", captured_at=T0,
    )
    return Lead(**(base | kw))


async def _owner(client):
    tok = (await otp_login(client, "owner@example.com"))["access_token"]
    return tok, await _me_id(client, tok)


async def _export(client, tok, eid, query="?format=csv"):
    r = await client.get(f"/v1/events/{eid}/dashboard/export{query}", headers=auth(tok))
    assert r.status_code == 200, r.text
    return r


# --------------------------------------------------------------------------- #
# Caps
# --------------------------------------------------------------------------- #
async def test_hot_leads_list_caps_at_100_newest_first_while_the_count_stays_exact(
    client, db_session
):
    tok, uid = await _owner(client)
    eid = (await create_event(client, tok))["id"]
    # 101 hot leads one minute apart, plus two sharing the newest instant (tie on captured_at)
    # and cold leads that must never appear.
    for i in range(101):
        db_session.add(_lead(eid, uid, email=f"h{i:03}@ex.com", hot_flag=True,
                             captured_at=T0 + timedelta(minutes=i)))
    tie = [uuid.UUID(int=1), uuid.UUID(int=2)]
    for lid in tie:
        db_session.add(_lead(eid, uid, id=lid, email=f"tie{lid.int}@ex.com", hot_flag=True,
                             captured_at=T0 + timedelta(hours=5)))
    for i in range(5):
        db_session.add(_lead(eid, uid, email=f"cold{i}@ex.com", captured_at=T0 + timedelta(
            hours=6)))
    await db_session.commit()

    d = await _dashboard(client, tok, eid)
    assert d["hot_leads"] == 103 and d["total_leads"] == 108
    hot = [h["email"] for h in d["recent_hot_leads"]]
    assert len(hot) == stats.HOT_LEAD_LIMIT == 100
    # Equal instants break on lead id, descending, so the list is stable between reads.
    assert hot[:2] == ["tie2@ex.com", "tie1@ex.com"]
    assert hot[2:] == [f"h{i:03}@ex.com" for i in range(100, 2, -1)]
    assert not any(e.startswith("cold") for e in hot)

    body = _csv((await _export(client, tok, eid)).text)[1:]
    assert sum(1 for row in body if row[0] == "hot_lead") == 100
    assert ["summary", "hot_leads", "103", ""] in body


async def test_top_companies_cap_at_ten_by_count_then_case_folded_name(client, db_session):
    tok, uid = await _owner(client)
    eid = (await create_event(client, tok))["id"]
    spellings = {
        # company spellings -> lead count; ties on count order by the folded name, bytewise.
        ("zeta", "Zeta"): 3, ("Beta",): 3, ("alpha", " ALPHA "): 3,
        ("Kappa",): 2, ("iota",): 2,
        ("C1",): 1, ("C2",): 1, ("C3",): 1, ("C4",): 1, ("C5",): 1, ("C6",): 1, ("C7",): 1,
    }
    for names, n in spellings.items():
        for i in range(n):
            db_session.add(_lead(eid, uid, company=names[i % len(names)]))
    for blank in (None, "", "   "):
        db_session.add(_lead(eid, uid, company=blank))
    await db_session.commit()

    d = await _dashboard(client, tok, eid)
    assert [(c["company"], c["leads"]) for c in d["top_companies"]] == [
        ("ALPHA", 3), ("Beta", 3), ("Zeta", 3),
        ("iota", 2), ("Kappa", 2),
        ("C1", 1), ("C2", 1), ("C3", 1), ("C4", 1), ("C5", 1),
    ]
    assert len(d["top_companies"]) == stats.TOP_COMPANY_LIMIT == 10
    assert d["total_leads"] == 23  # blank companies still count as leads


# --------------------------------------------------------------------------- #
# Text that is not ASCII
# --------------------------------------------------------------------------- #
async def test_non_ascii_companies_merge_and_the_csv_is_utf8(client):
    owner, _ = await _owner(client)
    rep = (await otp_login(client, "zoe@example.com"))["access_token"]
    r = await client.patch(f"/v1/users/{await _me_id(client, rep)}",
                           json={"full_name": "Zoë Ångström"}, headers=auth(owner))
    assert r.status_code == 200, r.text
    eid = (await create_event(client, owner))["id"]
    pick = await _add_field(client, owner, eid, "lang", "single_select", ["日本語", "Français"],
                            label="Langue préférée")
    for company, choice in (("Müller GmbH", "日本語"), (" MÜLLER GMBH ", "Français"),
                            ("東京株式会社", "日本語")):
        await _post_lead(client, rep, eid, captured_at="2026-05-04T10:00:00-07:00",
                         first_name="Jürgen", last_name="Groß", company=company, hot_flag=True,
                         custom_values=[_cv(pick, choice)])

    d = await _dashboard(client, owner, eid)
    companies = {c["company"]: c["leads"] for c in d["top_companies"]}
    # One company however its reps typed it; the label is the bytewise-smallest spelling.
    assert companies == {"MÜLLER GMBH": 2, "東京株式会社": 1}
    assert _buckets(d["questions"][0])[:2] == [("option", "日本語", 2), ("option", "Français", 1)]

    r = await _export(client, owner, eid)
    body = _csv(r.content.decode("utf-8"))[1:]
    assert ["rep", "Zoë Ångström", "3", "total_leads"] in body
    assert ["hot_lead", "Jürgen Groß", "東京株式会社", "Zoë Ångström"] in body
    assert ["question", "日本語", "2", "Langue préférée"] in body


# --------------------------------------------------------------------------- #
# CSV: labels, headers, and agreement with the JSON
# --------------------------------------------------------------------------- #
async def test_csv_hot_lead_label_falls_back_from_name_to_email_to_blank(client, db_session):
    tok, uid = await _owner(client)
    eid = (await create_event(client, tok))["id"]
    for i, (first, last, email) in enumerate((
        ("  Ada ", None, "ada@ex.com"),          # trimmed, single part
        (None, "Two", "two@ex.com"),             # last name only
        ("  ", "\t", "blank@ex.com"),            # whitespace-only name -> email
        (None, None, None),                      # nothing to show -> blank label
    )):
        db_session.add(_lead(eid, uid, first_name=first, last_name=last, email=email,
                             company=f"Co{i}", hot_flag=True,
                             captured_at=T0 + timedelta(minutes=i)))
    await db_session.commit()

    body = _csv((await _export(client, tok, eid)).text)[1:]
    hot = [row for row in body if row[0] == "hot_lead"]
    assert [(label, company) for _, label, company, _ in hot] == [
        ("", "Co3"), ("blank@ex.com", "Co2"), ("Two", "Co1"), ("Ada", "Co0"),
    ]


async def test_csv_headers_count_its_rows_and_format_defaults_to_csv(client, db_session):
    owner, owner_id = await _owner(client)
    admin = (await otp_login(client, "admin@example.com"))["access_token"]
    admin_id = await _me_id(client, admin)
    r = await client.patch(f"/v1/users/{admin_id}", json={"role": "admin"}, headers=auth(owner))
    assert r.status_code == 200, r.text
    eid = (await create_event(client, owner))["id"]
    await _add_field(client, owner, eid, "follow_up", "boolean")
    for i in range(3):
        db_session.add(_lead(eid, owner_id, email=f"l{i}@ex.com", company="Acme",
                             hot_flag=i == 0))
    await db_session.commit()

    r = await client.get(f"/v1/events/{eid}/dashboard/export", headers=auth(admin))
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/csv")
    assert f"scanme-{eid}-dashboard.csv" in r.headers["content-disposition"]
    assert "no-store" in r.headers["cache-control"]
    body = _csv(r.text)[1:]
    assert int(r.headers["x-export-rows"]) == len(body)
    assert int(r.headers["x-export-leads"]) == 3

    async with SessionLocal() as db:
        act = (await db.execute(select(AdminActivity).where(
            AdminActivity.action == "export.dashboard_csv_generated"))).scalar_one()
    assert act.actor_id == uuid.UUID(admin_id)  # the caller, not the event's owner
    assert act.counts == {"leads": 3, "rows": len(body)}


async def test_csv_states_exactly_the_facts_the_json_returns(client, db_session):
    """The CSV is the dashboard in another shape: every JSON fact is one row and no row is
    invented. Benign text only, so `_csv_safe` changes nothing here."""
    owner, owner_id = await _owner(client)
    bob = (await otp_login(client, "bob@example.com"))["access_token"]
    bob_id = await _me_id(client, bob)
    eid = (await create_event(client, owner))["id"]
    yn = await _add_field(client, owner, eid, "yn", "boolean")
    size = await _add_field(client, owner, eid, "size", "number")
    picks = await _add_field(client, owner, eid, "picks", "multi_select", ["A", "B"])
    for n, (who, tok, company, hot, vals) in enumerate((
        (owner_id, owner, "Acme", True, [_cv(yn, True), _cv(size, 3), _cv(picks, ["A", "B"])]),
        (bob_id, bob, "Globex", True, [_cv(yn, "false"), _cv(size, 3)]),
        (bob_id, bob, "Acme", False, [_cv(picks, "B")]),
    )):
        await _post_lead(client, tok, eid, captured_at="2026-05-05T10:00:00-07:00",
                         first_name="F", last_name=company, email=f"{n}.{who}@ex.com",
                         company=company, hot_flag=hot, notes="n", custom_values=vals)
    db_session.add(_lead(eid, bob_id, captured_at=datetime(2026, 5, 1, tzinfo=UTC)))
    await db_session.commit()

    d = await _dashboard(client, owner, eid)
    r = await _export(client, owner, eid)
    expected = [
        ["summary", k, str(d[k]), ""]
        for k in ("total_leads", "unique_reps", "hot_leads", "leads_with_notes")
    ]
    for rep in d["reps"]:
        for m in ("total_leads", "hot_leads", "leads_with_notes", "review_open", "score"):
            expected.append(["rep", rep["display_name"], str(rep[m]), m])
    expected.append(["day", "before_event", str(d["days"]["before_event"]), ""])
    expected += [["day", x["date"], str(x["count"]), ""] for x in d["days"]["days"]]
    expected.append(["day", "after_event", str(d["days"]["after_event"]), ""])
    expected += [["hot_lead", f"F {h['company']}", h["company"], h["captured_by_name"]]
                 for h in d["recent_hot_leads"]]
    expected += [["company", c["company"], str(c["leads"]), ""] for c in d["top_companies"]]
    expected += [["consent", c["consent_basis"], str(c["leads"]), ""] for c in d["consent"]]
    expected += [["question", b["label"], str(b["leads"]), q["label"]]
                 for q in d["questions"] for b in q["buckets"]]

    body = [row for row in _csv(r.text)[1:] if row[:2] != ["summary", "computed_at"]]
    assert sorted(body) == sorted(expected)
    assert len(d["reps"]) == 2 and len(d["questions"]) == 3 and d["days"]["before_event"] == 1


# --------------------------------------------------------------------------- #
# Populations
# --------------------------------------------------------------------------- #
async def test_a_duplicates_answers_and_review_flag_count_nowhere(client, db_session):
    tok, uid = await _owner(client)
    eid = (await create_event(client, tok))["id"]
    yn = await _add_field(client, tok, eid, "yn", "boolean")
    await _post_lead(client, tok, eid, captured_at="2026-05-05T10:00:00-07:00",
                     email="p@ex.com", first_name="Pat", last_name="Primary",
                     company="Primary Co", custom_values=[_cv(yn, False)])
    dup = _lead(eid, uid, email="p@ex.com", dedup_state="duplicate", needs_review=True,
                hot_flag=True, company="Dup Co")
    db_session.add(dup)
    await db_session.flush()
    db_session.add(LeadCustomValue(lead_id=dup.id, event_custom_field_id=uuid.UUID(yn["id"]),
                                   key="yn", value=True))
    await db_session.commit()

    d = await _dashboard(client, tok, eid)
    assert d["total_leads"] == 1 and d["hot_leads"] == 0
    assert d["top_companies"] == [{"company": "Primary Co", "leads": 1}]
    assert [r["review_open"] for r in d["reps"]] == [0]
    assert _buckets(d["questions"][0]) == [
        ("option", "Yes", 0), ("option", "No", 1), ("other", "other", 0),
        ("unanswered", "unanswered", 0),
    ]


async def test_option_buckets_follow_the_current_option_order(client):
    """Options may be reordered or appended (FORM-1). The buckets follow the form as it is
    now, and an appended option shows with zero leads."""
    tok, _ = await _owner(client)
    eid = (await create_event(client, tok))["id"]
    role = await _add_field(client, tok, eid, "role", "single_select", ["Eng", "PM"])
    for v in ("Eng", "PM", "PM"):
        await _post_lead(client, tok, eid, captured_at="2026-05-05T10:00:00-07:00",
                         custom_values=[_cv(role, v)])
    r = await client.patch(f"/v1/events/{eid}/custom-fields/{role['id']}",
                           json={"options": ["PM", "Exec", "Eng"]}, headers=auth(tok))
    assert r.status_code == 200, r.text

    d = await _dashboard(client, tok, eid)
    assert _buckets(d["questions"][0]) == [
        ("option", "PM", 2), ("option", "Exec", 0), ("option", "Eng", 1),
        ("other", "other", 0), ("unanswered", "unanswered", 0),
    ]


async def test_day_buckets_in_a_quarter_hour_zone(client):
    """Nepal is UTC+05:45: local midnight is 18:15 UTC, not on a UTC hour."""
    tok, _ = await _owner(client)
    eid = await _create_event(client, tok, starts="2026-05-04", ends="2026-05-05",
                              tz="Asia/Kathmandu")
    for ts in (
        "2026-05-03T18:14:59Z",  # 05-03 23:59:59 local -> before_event
        "2026-05-03T18:15:00Z",  # 05-04 00:00 local
        "2026-05-04T18:14:59Z",  # 05-04 23:59:59 local
        "2026-05-04T18:15:00Z",  # 05-05 00:00 local
        "2026-05-05T18:15:00Z",  # 05-06 00:00 local -> after_event
    ):
        await _post_lead(client, tok, eid, captured_at=ts)
    d = await _dashboard(client, tok, eid)
    assert d["days"] == {
        "before_event": 1,
        "days": [{"date": "2026-05-04", "count": 2}, {"date": "2026-05-05", "count": 1}],
        "after_event": 1,
    }


async def test_a_capture_the_api_accepted_never_breaks_the_dashboard(client):
    """Any rep can sync a lead whose device clock is wrong. If the capture API accepts the
    timestamp (201), both admin endpoints must still answer. Today a capture at
    9999-12-31 23:00 UTC, which is year 10000 in Tokyo, makes them raise OverflowError while
    decoding the event-local hour, for good: the lead stays in the event."""
    tok, _ = await _owner(client)
    eid = await _create_event(client, tok, starts="2026-05-04", ends="2026-05-05",
                              tz="Asia/Tokyo")
    await _post_lead(client, tok, eid, captured_at="2026-05-04T10:00:00+09:00")
    cu = str(uuid.uuid4())
    r = await client.post(f"/v1/events/{eid}/leads", json={
        "client_uuid": cu, "captured_at": "9999-12-31T23:00:00Z", "source_type": "manual"},
        headers={**auth(tok), "Idempotency-Key": cu})
    if r.status_code != 201:
        return  # refusing the timestamp at capture is an equally valid fix
    for path in ("dashboard", "dashboard/export?format=csv"):
        r = await client.get(f"/v1/events/{eid}/{path}", headers=auth(tok))
        assert r.status_code == 200, (path, r.text)


# --------------------------------------------------------------------------- #
# The snapshot and the production pool
# --------------------------------------------------------------------------- #
async def test_the_snapshot_level_does_not_leak_into_the_next_pooled_session():
    """Tests run on NullPool; production reuses connections. A REPEATABLE READ set for the
    dashboard must not stay on the connection for the next request, or every later write
    on it would risk serialization failures it was never written to retry."""
    pooled = create_async_engine(
        os.environ["DATABASE_URL"], poolclass=AsyncAdaptedQueuePool, pool_size=1,
        max_overflow=0, connect_args={"statement_cache_size": 0},
    )
    Session = async_sessionmaker(pooled, expire_on_commit=False, class_=AsyncSession)
    try:
        pids = []
        async with Session() as db, db.begin():
            await stats.begin_snapshot(db)
            assert (await db.execute(text("SHOW transaction_isolation"))).scalar() == (
                "repeatable read"
            )
            pids.append((await db.execute(text("SELECT pg_backend_pid()"))).scalar())
        # A dashboard request that fails after the snapshot began must not leak it either.
        with pytest.raises(RuntimeError):
            async with Session() as db, db.begin():
                await stats.begin_snapshot(db)
                raise RuntimeError("handler failed")
        async with Session() as db, db.begin():
            pids.append((await db.execute(text("SELECT pg_backend_pid()"))).scalar())
            level = (await db.execute(text("SHOW transaction_isolation"))).scalar()
        assert pids[0] == pids[1], "the pool did not reuse the connection; test proves nothing"
        assert level == "read committed"
    finally:
        await pooled.dispose()
