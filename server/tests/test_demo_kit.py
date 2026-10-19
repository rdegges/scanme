"""The local demo kit (app.demo): guards, an idempotent seed, and one simulator tick.

Everything runs against the in-process test app; no network, no paid extraction, fictional
people only. Photo uploads go to an injected recorder instead of object storage.
"""

import random
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import func, select

from app.config import settings
from app.demo import cli, data
from app.demo.api import DemoAPI, DemoError
from app.demo.seed import backlog_window, seed_demo
from app.demo.simulator import Simulator, run
from app.models import Event, ExtractionJob, Lead, User
from app.seed import SEED_EMAIL
from tests.helpers import auth

# 18:30 UTC on the demo day is 11:30 in Los Angeles: a booth morning behind it.
NOW = datetime(2026, 10, 19, 18, 30, tzinfo=UTC)
BACKLOG = sum(data.BACKLOG_SHARES)


@pytest.fixture
def api(client, monkeypatch):
    monkeypatch.setattr(settings, "auth_dev_bypass", True)
    return DemoAPI(client)


async def _counts(db) -> tuple[int, int, int]:
    users = (await db.execute(select(func.count()).select_from(User))).scalar_one()
    events = (await db.execute(select(func.count()).select_from(Event))).scalar_one()
    leads = (await db.execute(select(func.count()).select_from(Lead))).scalar_one()
    await db.rollback()  # end the snapshot so the next count sees later commits
    return users, events, leads


@pytest.mark.parametrize("environment", ["staging", "production"])
@pytest.mark.parametrize("command", [["seed"], ["teammates", "--duration", "1"]])
def test_refuses_outside_development_and_test(monkeypatch, capsys, environment, command):
    monkeypatch.setattr(settings, "environment", environment)
    assert cli.main(command) == 2
    assert "refused: ENVIRONMENT" in capsys.readouterr().err


@pytest.mark.parametrize("command", [["seed", "--fresh"], ["teammates"]])
def test_refuses_with_live_marketo(monkeypatch, capsys, command):
    monkeypatch.setattr(settings, "marketo_provider", "live")
    assert cli.main(command) == 2
    assert "refused: MARKETO_PROVIDER is 'live'" in capsys.readouterr().err


@pytest.mark.parametrize("environment", ["development", "test"])
@pytest.mark.parametrize("provider", ["disabled", "stub"])
def test_allows_development_and_test(monkeypatch, environment, provider):
    monkeypatch.setattr(settings, "environment", environment)
    monkeypatch.setattr(settings, "marketo_provider", provider)
    assert cli.refusal() is None


def test_refused_run_touches_nothing(monkeypatch):
    # The guard runs before the client is built: no API call and no database write can happen.
    monkeypatch.setattr(settings, "environment", "production")

    def boom(*a, **k):
        raise AssertionError("the demo must not reach the API when refused")

    monkeypatch.setattr(cli.httpx, "AsyncClient", boom)
    assert cli.main(["seed"]) == 2


def test_backlog_window_is_earlier_today_in_event_time():
    start, end = backlog_window(NOW)
    assert (start.hour, start.minute) == (9, 0)
    assert (end.hour, end.minute) == (11, 25)
    early = backlog_window(datetime(2026, 10, 19, 7, 10, tzinfo=UTC))  # 00:10 local
    assert early[0].hour == 0 and early[0] < early[1]


async def test_seed_is_idempotent(api, db_session):
    first = await seed_demo(api, now=NOW, rng=random.Random(1))
    assert first.created_event
    assert first.teammates_created == len(data.TEAMMATES)
    assert first.leads_created == BACKLOG
    after_first = await _counts(db_session)
    assert after_first == (1 + len(data.TEAMMATES), 1, BACKLOG)

    lines: list[str] = []
    second = await seed_demo(api, now=NOW, rng=random.Random(2), out=lines.append)
    assert second.event_id == first.event_id
    assert not second.created_event
    assert (second.teammates_created, second.leads_created) == (0, 0)
    assert await _counts(db_session) == after_first
    assert any("leaving it as is" in line for line in lines)


async def test_fresh_archives_and_never_deletes(api, client, db_session):
    first = await seed_demo(api, now=NOW, rng=random.Random(1))
    second = await seed_demo(api, fresh=True, now=NOW, rng=random.Random(1))
    assert second.created_event and second.archived == [first.event_id]
    old = await db_session.get(Event, uuid.UUID(first.event_id))
    assert old.status == "archived"
    assert await _counts(db_session) == (1 + len(data.TEAMMATES), 2, 2 * BACKLOG)


async def test_seeded_day_shows_in_stats_and_leaderboard(api, client):
    result = await seed_demo(api, now=NOW, rng=random.Random(3))
    eid = result.event_id
    token = await api.sign_in(data.TEAMMATES[0][0])

    stats = (await client.get(f"/v1/events/{eid}/stats", headers=auth(token))).json()
    assert stats["total_leads"] == BACKLOG
    assert stats["unique_reps"] == len(data.TEAMMATES)
    assert 0 < stats["hot_leads"] < BACKLOG
    assert 0 < stats["leads_with_notes"] < BACKLOG
    assert sorted(t["total_leads"] for t in stats["by_teammate"]) == sorted(data.BACKLOG_SHARES)
    assert {t["display_name"] for t in stats["by_teammate"]} == {n for _, n, _ in data.TEAMMATES}
    assert len(stats["leads_over_time"]) >= 2  # spread over the morning, not one burst

    board = (await client.get(f"/v1/events/{eid}/leaderboard", headers=auth(token))).json()
    assert board["enabled"] and len(board["most_leads"]) == len(data.TEAMMATES)
    assert board["my_rank"] is not None

    for (email, _, _), share in zip(data.TEAMMATES, data.BACKLOG_SHARES, strict=True):
        mate = await api.sign_in(email)
        me = (await client.get(f"/v1/events/{eid}/stats/me", headers=auth(mate))).json()
        assert me["my_leads"] == share

    review = await client.get(f"/v1/events/{eid}/leads?needs_review=true", headers=auth(token))
    assert review.json()["count"] >= 2
    leads = (await client.get(f"/v1/events/{eid}/leads", headers=auth(token))).json()["leads"]
    assert all(lead["source_type"] == "manual" for lead in leads)
    assert all(lead["email"].endswith(".example") for lead in leads)


async def _simulator(api, **kwargs) -> Simulator:
    await seed_demo(api, now=NOW, rng=random.Random(4))
    return await Simulator.connect(
        api, rng=random.Random(5), clock=lambda: NOW, follow_up_share=0.0, out=lambda _: None,
        **kwargs,
    )


async def test_simulator_tick_creates_one_manual_lead(api, db_session):
    sim = await _simulator(api, photo_share=0.0)
    before = await _counts(db_session)
    await sim.tick()
    assert await _counts(db_session) == (before[0], before[1], before[2] + 1)

    lead = (
        await db_session.execute(select(Lead).order_by(Lead.created_at.desc()).limit(1))
    ).scalar_one()
    teammate_ids = {uuid.UUID(t.user_id) for t in sim.teammates}
    assert lead.captured_by in teammate_ids
    assert lead.source_type == "manual" and lead.captured_at == NOW
    assert lead.email.endswith(".example")


async def test_simulator_tick_uploads_a_badge_photo(api, db_session):
    uploads: list[tuple[str, int, str]] = []

    async def record(url, body, content_type):
        uploads.append((url, len(body), content_type))

    sim = await _simulator(api, photo_share=1.0, no_email_share=0.0, upload=record)
    before = await _counts(db_session)
    await sim.tick()
    assert await _counts(db_session) == (before[0], before[1], before[2] + 1)
    assert len(uploads) == 1 and uploads[0][1] > 10_000 and uploads[0][2] == "image/jpeg"

    lead = (
        await db_session.execute(select(Lead).order_by(Lead.created_at.desc()).limit(1))
    ).scalar_one()
    assert lead.captured_by in {uuid.UUID(t.user_id) for t in sim.teammates}
    assert lead.source_type == "photo" and lead.extraction_state == "pending"
    assert lead.image_object_key.startswith(f"{lead.captured_by}/")
    jobs = (await db_session.execute(select(ExtractionJob).where(ExtractionJob.lead_id == lead.id)))
    assert len(jobs.scalars().all()) == 1
    # The badge is spent: with no-email share 0 it was an emailed badge, never picked again.
    (badge,) = sim.used_badges
    assert next(b for b in data.BADGES if b[0] == badge)[5] is not None


async def test_simulator_follow_up_marks_own_lead(api, db_session):
    sim = await _simulator(api)
    sim.follow_up_share = 1.0
    before = {i: (lead["hot_flag"], lead["notes"]) for i, lead in sim.leads.items()}
    counts = await _counts(db_session)
    await sim.tick()
    # Every backlog lead was loaded, so a follow-up always finds one of the teammate's own.
    changed = [
        lead for i, lead in sim.leads.items() if (lead["hot_flag"], lead["notes"]) != before[i]
    ]
    assert len(changed) == 1
    assert changed[0]["updated_by"] == changed[0]["captured_by"]
    assert await _counts(db_session) == counts  # a follow-up captures nothing


async def test_simulator_signs_in_again_before_tokens_expire(api, db_session):
    now = [0.0]
    sim = await _simulator(api, photo_share=0.0, monotonic=lambda: now[0])
    for mate in sim.teammates:
        mate.token = "expired"  # what every token is after ACCESS_TOKEN_TTL_SECONDS
    now[0] = sim.renew_after
    before = await _counts(db_session)
    await sim.tick()
    await sim.report_extractions()
    assert await _counts(db_session) == (before[0], before[1], before[2] + 1)
    assert sum(mate.token != "expired" for mate in sim.teammates) >= 1


async def test_restarted_simulator_keeps_badges_spent_while_extracting(api):
    async def record(url, body, content_type):
        pass

    sim = await _simulator(api, photo_share=1.0, upload=record)
    await sim.tick()
    (spent,) = sim.used_badges
    # Extraction has not run, so the photo lead has no name or email yet.
    again = await Simulator.connect(api, rng=random.Random(6), out=lambda _: None)
    assert again.used_badges == {spent}


async def test_run_skips_a_failed_action_and_keeps_going(api, db_session):
    lines: list[str] = []
    sim = await _simulator(api, photo_share=0.0)
    sim.out = lines.append
    real_tick, calls = sim.tick, []

    async def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise DemoError("POST /v1/events/x/leads -> 503: down")
        await real_tick()

    sim.tick = flaky
    before = await _counts(db_session)
    await run(sim, interval=0.05, duration=0.5)  # returns normally at the deadline
    assert len(calls) >= 2
    assert any("error, skipping this action: POST /v1/events/x/leads -> 503" in line
               for line in lines)
    made = (await _counts(db_session))[2] - before[2]
    assert made == sim.captured == len(calls) - 1
    assert f"stopped after {made} new lead" in lines[-1]


async def _delete_as_owner(api, client, lead_id: str) -> None:
    owner = await api.sign_in(SEED_EMAIL)
    r = await client.delete(f"/v1/leads/{lead_id}", headers=auth(owner))
    assert r.status_code == 204


async def test_report_extractions_drops_a_lead_deleted_while_extracting(api, client):
    lines: list[str] = []

    async def record(url, body, content_type):
        pass

    sim = await _simulator(api, photo_share=1.0, upload=record)
    sim.out = lines.append
    await sim.tick()
    ((lead_id, _),) = sim.pending.items()
    await _delete_as_owner(api, client, lead_id)
    await sim.report_extractions()
    assert sim.pending == {} and lead_id not in sim.leads
    assert any(f"lead {lead_id[:8]} was deleted" in line for line in lines)


async def test_follow_up_on_a_deleted_lead_falls_through_to_a_capture(api, client, db_session):
    sim = await _simulator(api, photo_share=0.0)
    sim.follow_up_share = 1.0
    mate = sim.teammates[0]
    sim.teammates = [mate]
    lead = next(
        lead for lead in sim.leads.values()
        if lead["captured_by"] == mate.user_id and not lead["hot_flag"]
    )
    sim.leads = {lead["id"]: lead}
    await _delete_as_owner(api, client, lead["id"])
    before = await _counts(db_session)
    await sim.tick()
    assert await _counts(db_session) == (before[0], before[1], before[2] + 1)
    assert lead["id"] not in sim.leads and len(sim.leads) == 1  # only the new capture


async def test_rerun_refuses_a_demo_event_left_half_seeded(api, monkeypatch):
    real_create, calls = api.create_lead, []

    async def fails_partway(token, event_id, body):
        calls.append(1)
        if len(calls) == 10:
            raise DemoError("POST /v1/events/x/leads -> 503: down")
        return await real_create(token, event_id, body)

    monkeypatch.setattr(api, "create_lead", fails_partway)
    with pytest.raises(DemoError, match="503"):
        await seed_demo(api, now=NOW, rng=random.Random(1), out=lambda _: None)
    monkeypatch.setattr(api, "create_lead", real_create)

    with pytest.raises(DemoError, match=r"is incomplete \(9/40 backlog leads, 4/4 questions\); "
                       r"run `make demo-seed ARGS=--fresh`"):
        await seed_demo(api, now=NOW, rng=random.Random(2), out=lambda _: None)
    # --fresh is the way out: it archives the half-built event and seeds a complete one.
    again = await seed_demo(api, fresh=True, now=NOW, rng=random.Random(3), out=lambda _: None)
    assert again.leads_created == BACKLOG
    await seed_demo(api, now=NOW, rng=random.Random(4), out=lambda _: None)


@pytest.mark.parametrize("interval", ["0", "-5"])
def test_interval_below_one_second_exits_2(capsys, interval):
    with pytest.raises(SystemExit) as exc:
        cli.parser().parse_args(["teammates", "--interval", interval])
    assert exc.value.code == 2
    assert "must be at least 1 second" in capsys.readouterr().err
