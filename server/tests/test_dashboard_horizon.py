"""The read horizon on `/stats` and the dashboard (DASH-1 rework).

The hourly buckets stop a day after the read, so a capture from a phone with a wrong clock can
never be decoded into a local hour Python cannot represent. `test_dashboard.py` covers the far
end (years 2999 and 9999). These tests pin the horizon itself at its one-day edge, the mirror
case at the start of the calendar, and the in-range case the horizon still mislabels.
"""

import uuid
from datetime import UTC, date, datetime, timedelta

import pytest

from tests.helpers import auth, otp_login
from tests.test_dashboard import _create_event, _dashboard, _day_sum, _post_lead


async def _owner(client) -> str:
    return (await otp_login(client, "owner@example.com"))["access_token"]


async def _stats(client, tok, eid) -> dict:
    r = await client.get(f"/v1/events/{eid}/stats", headers=auth(tok))
    assert r.status_code == 200, r.text
    return r.json()


async def test_captures_inside_the_one_day_horizon_are_bucketed_and_later_ones_only_counted(
    client,
):
    """The edge of the rework: 22 hours ahead is still a local hour and a local day; 26 hours
    ahead is counted in the totals and in `after_event` only. An off-by-a-day horizon (or none)
    fails here, not only for year-9999 data."""
    tok = await _owner(client)
    today = datetime.now(UTC).date()
    eid = await _create_event(client, tok, starts=str(today - timedelta(days=1)), ends=None,
                              tz="UTC")
    soon = datetime.now(UTC) + timedelta(hours=22)
    late = datetime.now(UTC) + timedelta(hours=26)
    await _post_lead(client, tok, eid, captured_at=soon.isoformat())
    await _post_lead(client, tok, eid, captured_at=late.isoformat())

    s = await _stats(client, tok, eid)
    assert s["total_leads"] == 2
    assert [b["count"] for b in s["leads_over_time"]] == [1]
    assert s["leads_over_time"][0]["hour"].startswith(soon.strftime("%Y-%m-%dT%H"))

    d = await _dashboard(client, tok, eid)
    days = {x["date"]: x["count"] for x in d["days"]["days"]}
    assert days[soon.date().isoformat()] == 1
    assert date.fromisoformat(max(days)) <= today + timedelta(days=1)
    assert (d["days"]["before_event"], d["days"]["after_event"]) == (0, 1)
    assert _day_sum(d["days"]) == d["total_leads"] == 2


async def test_a_year_one_capture_answers_on_every_stats_surface(client):
    """The mirror of the year-10000 case: 0001-01-01 00:00 UTC is 1 BC in Los Angeles. The
    horizon bounds only the far end, so this pins that the near end decodes too. Like the far
    end, it is counted, and the buckets still reconcile."""
    tok = await _owner(client)
    eid = await _create_event(client, tok, starts="2026-05-04", ends="2026-05-05",
                              tz="America/Los_Angeles")
    await _post_lead(client, tok, eid, captured_at="2026-05-04T10:00:00-07:00")
    cu = str(uuid.uuid4())
    r = await client.post(f"/v1/events/{eid}/leads", json={
        "client_uuid": cu, "captured_at": "0001-01-01T00:00:00Z", "source_type": "manual"},
        headers={**auth(tok), "Idempotency-Key": cu})
    if r.status_code != 201:
        return  # refusing the timestamp at capture is an equally valid fix
    for path in ("stats", "leaderboard", "dashboard", "dashboard/export?format=csv"):
        r = await client.get(f"/v1/events/{eid}/{path}", headers=auth(tok))
        assert r.status_code == 200, (path, r.text)
    d = await _dashboard(client, tok, eid)
    assert d["days"]["before_event"] == 1
    assert d["days"]["days"] == [{"date": "2026-05-04", "count": 1},
                                 {"date": "2026-05-05", "count": 0}]
    assert _day_sum(d["days"]) == d["total_leads"] == 2


@pytest.mark.xfail(
    reason="PROPOSED CONTRACT: `_days` derives every day from the horizon-bounded hourly "
    "buckets, so a capture dated inside a running event's range but more than a day after the "
    "read counts as after_event while its own day shows 0. DASH-1 documents the horizon only "
    "for events without an end date.",
    strict=False,
)
async def test_proposed_contract_an_in_range_capture_past_the_horizon_is_not_after_event(
    client,
):
    """PROPOSED CONTRACT: a phone whose clock runs three days fast, during a six-day event,
    syncs a capture dated inside the event. `after_event` means after the event's last day, so
    the capture belongs to its day (or to no day bucket at all, if the maker prefers a separate
    "future" bucket) but not to `after_event`."""
    tok = await _owner(client)
    today = datetime.now(UTC).date()
    eid = await _create_event(client, tok, starts=str(today - timedelta(days=1)),
                              ends=str(today + timedelta(days=4)), tz="UTC")
    ahead = datetime.now(UTC) + timedelta(days=3)
    await _post_lead(client, tok, eid, captured_at=ahead.isoformat())
    d = await _dashboard(client, tok, eid)
    assert d["total_leads"] == 1
    assert d["days"]["after_event"] == 0, d["days"]
