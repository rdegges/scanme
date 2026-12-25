"""Demo kit edges the first suite does not reach: the CLI wiring end to end, argument bounds,
the presigned-upload rewrite, badge exhaustion, extraction reporting, the run loop, and the
fictional-data invariants (nothing deliverable, nothing that fires a Marketo stub trigger).

In-process app only; photo uploads go to an injected recorder or a mock transport.
"""

import argparse
import random
import re
import subprocess
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy import func, select, update

from app.config import settings
from app.demo import api as demo_api
from app.demo import cli, data
from app.demo.api import DemoAPI, DemoError, put_upload
from app.demo.seed import backlog_window, fake_attendee, seed_demo
from app.demo.simulator import BADGES_DIR, Simulator, badge_client_uuid, run
from app.models import Event, Lead, User
from app.seed import SEED_EMAIL

NOW = datetime(2026, 10, 19, 18, 30, tzinfo=UTC)
BACKLOG = sum(data.BACKLOG_SHARES)
LA = ZoneInfo(data.EVENT_TIMEZONE)
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def api(client, monkeypatch):
    monkeypatch.setattr(settings, "auth_dev_bypass", True)
    return DemoAPI(client)


async def _lead_count(db) -> int:
    n = (await db.execute(select(func.count()).select_from(Lead))).scalar_one()
    await db.rollback()
    return n


async def _noop_upload(url, body, content_type):
    pass


async def _simulator(api, lines=None, **kwargs) -> Simulator:
    await seed_demo(api, now=NOW, rng=random.Random(4), out=lambda _: None)
    kwargs.setdefault("follow_up_share", 0.0)
    kwargs.setdefault("upload", _noop_upload)
    return await Simulator.connect(
        api,
        rng=random.Random(5),
        clock=lambda: NOW,
        out=(lines.append if lines is not None else (lambda _: None)),
        **kwargs,
    )


# --- fictional data invariants ---------------------------------------------------------- #

_EMAIL_DOMAIN = re.compile(r"@([^@]+)$")
_STUB_TRIGGER = re.compile(r"^(skip-\d{3,4}|unsubscribed|suspended)\.example$")


def _all_demo_emails() -> list[str]:
    emails = [e for e, _, _ in data.TEAMMATES]
    emails += [b[5] for b in data.BADGES if b[5]]
    return emails


def test_every_demo_domain_is_reserved_and_fires_no_marketo_stub_trigger():
    # MARKETO_PROVIDER=stub is allowed for the demo; a demo address on a stub trigger domain
    # would make the demo's sync fail or flag people on purpose.
    domains = {d for _, d in data.COMPANIES}
    domains |= {_EMAIL_DOMAIN.search(e).group(1) for e in _all_demo_emails()}
    for domain in domains:
        assert domain.endswith(".example"), domain
        assert not _STUB_TRIGGER.match(domain), domain


def test_badge_people_never_collide_with_the_manual_pools():
    # A badge whose person or email a manual lead could also produce would fold into it as a
    # duplicate (the simulator docstring's reason for keeping them apart).
    pool_domains = {d for _, d in data.COMPANIES}
    for file, first, last, _title, _company, email, role in data.BADGES:
        assert (BADGES_DIR / file).is_file(), file
        assert first not in data.FIRST_NAMES and last not in data.LAST_NAMES, file
        if email:
            assert _EMAIL_DOMAIN.search(email).group(1) not in pool_domains, file
        assert role in {"ATTENDEE", "SPEAKER", "VIP", "PRESS"}
    assert len({b[0] for b in data.BADGES}) == len(data.BADGES)
    assert len(data.BACKLOG_SHARES) == len(data.TEAMMATES)


def test_badge_files_are_real_jpegs():
    for file, *_ in data.BADGES:
        head = (BADGES_DIR / file).read_bytes()[:3]
        assert head == b"\xff\xd8\xff", file


def test_questions_answer_with_their_own_options():
    from app.demo.seed import answers

    by_key = {q["key"]: q for q in data.QUESTIONS}
    fields = {k: f"id-{k}" for k in by_key}
    rng = random.Random(0)
    for _ in range(300):
        for cv in answers(rng, fields):
            q = by_key[cv["key"]]
            assert cv["field_id"] == fields[cv["key"]]
            parts = cv["value"].split(",") if q["field_type"] == "multi_select" else [cv["value"]]
            assert parts and all(p in q["options"] for p in parts), cv
            assert len(parts) == len(set(parts))
    # The required timeline is always answered unless the caller opts out.
    for _ in range(50):
        assert any(cv["key"] == "buying_timeline" for cv in answers(rng, fields))
    assert not any(
        cv["key"] == "buying_timeline" for cv in answers(rng, fields, answer_timeline=False)
    )


# --- fake attendees ---------------------------------------------------------------------- #


def test_fake_attendee_never_repeats_an_email_case_insensitively():
    taken = {"avery.abernathy@bluefin-logistics.example"}
    rng = random.Random(7)
    seen = set(taken)
    for _ in range(500):
        person = fake_attendee(rng, taken)
        assert person["email"] == person["email"].lower()
        assert person["email"] not in seen
        seen.add(person["email"])
    assert taken == seen


def test_fake_attendee_terminates_when_the_name_pool_is_exhausted():
    # Defect proof (finite output): the pool holds 20 x 20 x 15 = 6000 addresses. With all of
    # them taken (a long simulator run in one event), `while True` never returns, and because the
    # loop never awaits it also freezes the simulator's event loop. Any finite outcome passes:
    # a fallback address, None, or an exception. A subprocess so a spinning loop can be killed.
    probe = (
        "import random\n"
        "from app.demo import data\n"
        "from app.demo.seed import fake_attendee\n"
        "taken = {f'{f}.{l}@{d}'.lower() for f in data.FIRST_NAMES for l in data.LAST_NAMES "
        "for _, d in data.COMPANIES}\n"
        "try:\n"
        "    fake_attendee(random.Random(1), taken)\n"
        "except Exception:\n"
        "    pass\n"
    )
    try:
        subprocess.run(
            [sys.executable, "-c", probe], cwd=ROOT, timeout=20, check=True, capture_output=True
        )
    except subprocess.TimeoutExpired:
        pytest.fail("fake_attendee spins forever once every pool address is taken")


# --- backlog window ---------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "local_time",
    [
        (0, 0),
        (0, 4),
        (0, 5),
        (0, 6),
        (2, 0),
        (9, 0),
        (9, 30),
        (11, 25),
        (13, 0),
        (23, 59),
    ],
)
def test_backlog_window_stays_inside_today_and_before_now(local_time):
    local = datetime(2026, 10, 19, *local_time, tzinfo=LA)
    start, end = backlog_window(local.astimezone(UTC))
    midnight = local.replace(hour=0, minute=0)
    assert midnight <= start <= end <= local
    assert start.date() == end.date() == local.date()


def test_backlog_window_on_daylight_saving_days():
    for day in (datetime(2026, 3, 8, 15, 0, tzinfo=LA), datetime(2026, 11, 1, 15, 0, tzinfo=LA)):
        start, end = backlog_window(day.astimezone(UTC))
        assert start.date() == day.date() and start < end <= day


async def test_backlog_leads_fall_inside_the_window_and_are_unique(api, client, db_session):
    result = await seed_demo(api, now=NOW, rng=random.Random(11), out=lambda _: None)
    start, end = backlog_window(NOW)
    rows = (
        (await db_session.execute(select(Lead).where(Lead.event_id == uuid.UUID(result.event_id))))
        .scalars()
        .all()
    )
    assert len(rows) == BACKLOG
    assert all(start <= r.captured_at <= end for r in rows)
    emails = [r.email for r in rows]
    assert len(set(emails)) == len(emails)
    assert sum(r.company is None for r in rows) == 1
    event = await db_session.get(Event, uuid.UUID(result.event_id))
    assert event.timezone == data.EVENT_TIMEZONE
    assert event.name == data.EVENT_NAME


# --- seed edges -------------------------------------------------------------------------- #


async def test_seed_promotes_an_existing_member_owner(api, db_session):
    db_session.add(User(email=SEED_EMAIL, full_name="Was a member", role="member"))
    await db_session.commit()
    lines: list[str] = []
    await seed_demo(api, now=NOW, rng=random.Random(1), out=lines.append)
    user = (await db_session.execute(select(User).where(User.email == SEED_EMAIL))).scalar_one()
    assert user.role == "owner"


async def test_fresh_with_no_existing_event_archives_nothing(api):
    result = await seed_demo(api, fresh=True, now=NOW, rng=random.Random(1), out=lambda _: None)
    assert result.created_event and result.archived == []
    assert result.leads_created == BACKLOG


async def test_fresh_reuses_existing_teammates_and_keeps_one_active_demo_event(api, client):
    first = await seed_demo(api, now=NOW, rng=random.Random(1), out=lambda _: None)
    lines: list[str] = []
    again = await seed_demo(api, fresh=True, now=NOW, rng=random.Random(2), out=lines.append)
    assert again.teammates_created == 0
    assert any("teammates already present" in line for line in lines)
    assert again.event_id != first.event_id
    token = await api.sign_in(SEED_EMAIL)
    active = (
        await client.get("/v1/events?status=active", headers={"Authorization": f"Bearer {token}"})
    ).json()
    assert [e["id"] for e in active if e["name"] == data.EVENT_NAME] == [again.event_id]


async def test_seed_fails_loudly_when_developer_sign_in_is_off(client, monkeypatch):
    monkeypatch.setattr(settings, "auth_dev_bypass", False)
    with pytest.raises(DemoError, match="developer sign-in is off"):
        await seed_demo(DemoAPI(client), now=NOW, rng=random.Random(1), out=lambda _: None)


# --- CLI wiring -------------------------------------------------------------------------- #


def _in_process_client(monkeypatch):
    """Point the CLI's httpx client at the in-process app instead of http://api:8000."""
    from app.main import app

    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.ASGITransport(app=app)
        kwargs["base_url"] = "http://test"
        return real(*args, **kwargs)

    monkeypatch.setattr(cli.httpx, "AsyncClient", factory)


def test_cli_seed_then_teammates_end_to_end(monkeypatch, capsys):
    monkeypatch.setattr(settings, "auth_dev_bypass", True)
    _in_process_client(monkeypatch)
    assert cli.main(["seed"]) == 0
    out = capsys.readouterr().out
    assert "demo-seed: done. Event" in out
    assert f"captured {BACKLOG} backlog leads" in out

    assert cli.main(["seed"]) == 0
    assert "leaving it as is" in capsys.readouterr().out

    code = cli.main(
        [
            "teammates",
            "--duration",
            "0.3",
            "--interval",
            "1",  # the minimum; --duration still ends the run after ~0.3 s
            "--photo-share",
            "0",
            "--seed",
            "3",
        ]
    )
    assert code == 0
    out = capsys.readouterr().out
    assert "teammates capturing at 'Acme Cloud at HarborConf 2026'" in out
    assert re.search(r"stopped after [1-9]\d* new lead", out), out


def test_cli_teammates_without_a_seeded_event_exits_1(monkeypatch, capsys):
    monkeypatch.setattr(settings, "auth_dev_bypass", True)
    _in_process_client(monkeypatch)
    # The owner must exist to sign in; without `demo-seed` there is no demo event either.
    assert cli.main(["teammates", "--duration", "0.1"]) == 1
    assert "demo:" in capsys.readouterr().err


def test_cli_reports_an_unreachable_api_as_exit_1(monkeypatch, capsys):
    real = httpx.AsyncClient

    def unreachable(*args, **kwargs):
        def refuse(request):
            raise httpx.ConnectError("connection refused", request=request)

        kwargs["transport"] = httpx.MockTransport(refuse)
        return real(*args, **kwargs)

    monkeypatch.setattr(cli.httpx, "AsyncClient", unreachable)
    monkeypatch.setattr(settings, "auth_dev_bypass", True)
    # seed_demo ensures the owner in the database first, then hits the (unreachable) API.
    assert cli.main(["seed"]) == 1
    assert "connection refused" in capsys.readouterr().err


def test_cli_ctrl_c_exits_0(monkeypatch):
    def interrupted(coro):
        coro.close()
        raise KeyboardInterrupt

    monkeypatch.setattr(cli.asyncio, "run", interrupted)
    assert cli.main(["teammates"]) == 0


@pytest.mark.parametrize("value", ["0", "1", "0.5", "1.0"])
def test_share_accepts_zero_to_one(value):
    assert cli._share(value) == float(value)


@pytest.mark.parametrize("value", ["-0.01", "1.01", "nan", "inf", "-inf"])
def test_share_rejects_out_of_range(value):
    with pytest.raises(argparse.ArgumentTypeError):
        cli._share(value)


@pytest.mark.parametrize(
    "argv",
    [
        ["teammates", "--photo-share", "abc"],
        ["teammates", "--no-email-share", "2"],
        ["teammates", "--interval", "x"],
        ["seed", "--unknown"],
        [],
    ],
)
def test_bad_arguments_exit_2_before_anything_runs(argv, monkeypatch):
    monkeypatch.setattr(cli.asyncio, "run", lambda c: pytest.fail("must not run"))
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    assert exc.value.code == 2


def test_parser_defaults_match_the_docs():
    args = cli.parser().parse_args(["teammates"])
    assert (args.interval, args.photo_share, args.no_email_share) == (20.0, 0.7, 0.2)
    assert args.duration is None and args.seed is None
    assert cli.parser().parse_args(["seed"]).fresh is False


# --- presigned upload rewrite ------------------------------------------------------------ #


def _capture_put(monkeypatch, status=200):
    seen: list[httpx.Request] = []
    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        def handle(request):
            seen.append(request)
            return httpx.Response(status, text="nope" if status >= 300 else "")

        kwargs["transport"] = httpx.MockTransport(handle)
        return real(*args, **kwargs)

    monkeypatch.setattr(demo_api.httpx, "AsyncClient", factory)
    return seen


async def test_put_upload_sends_to_the_internal_endpoint_with_the_signed_host(monkeypatch):
    monkeypatch.setattr(settings, "s3_endpoint_url", "http://minio:9000")
    monkeypatch.setattr(settings, "s3_public_endpoint_url", "http://localhost:9000")
    seen = _capture_put(monkeypatch)
    url = "http://localhost:9000/scanme-uploads/u/abc.jpg?X-Amz-Signature=deadbeef&X-Amz-Date=1"
    await put_upload(url, b"\xff\xd8\xffjpeg", "image/jpeg")
    (req,) = seen
    assert req.method == "PUT"
    assert req.url.host == "minio" and req.url.port == 9000
    assert req.url.path == "/scanme-uploads/u/abc.jpg"
    assert req.url.query == b"X-Amz-Signature=deadbeef&X-Amz-Date=1"
    assert req.headers["host"] == "localhost:9000"
    assert req.headers["content-type"] == "image/jpeg"
    assert req.content == b"\xff\xd8\xffjpeg"


async def test_put_upload_leaves_the_url_alone_when_public_is_internal(monkeypatch):
    monkeypatch.setattr(settings, "s3_endpoint_url", "http://minio:9000")
    monkeypatch.setattr(settings, "s3_public_endpoint_url", "")
    seen = _capture_put(monkeypatch)
    url = "http://minio:9000/scanme-uploads/k.jpg?sig=1"
    await put_upload(url, b"x", "image/jpeg")
    (req,) = seen
    assert str(req.url) == url
    assert req.headers["host"] == "minio:9000"


async def test_put_upload_raises_on_a_rejected_put(monkeypatch):
    monkeypatch.setattr(settings, "s3_endpoint_url", "http://minio:9000")
    monkeypatch.setattr(settings, "s3_public_endpoint_url", "http://localhost:9000")
    _capture_put(monkeypatch, status=403)
    with pytest.raises(DemoError, match="photo upload -> 403"):
        await put_upload("http://localhost:9000/b/k.jpg?sig=1", b"x", "image/jpeg")


# --- simulator --------------------------------------------------------------------------- #


async def test_badges_run_out_into_manual_entries_and_say_so_once(api, db_session):
    lines: list[str] = []
    sim = await _simulator(api, lines, photo_share=1.0)
    sim.used_badges = {b[0] for b in data.BADGES}
    before = await _lead_count(db_session)
    await sim.tick()
    await sim.tick()
    assert await _lead_count(db_session) == before + 2
    assert sum("every demo badge is captured" in line for line in lines) == 1
    assert sim.pending == {}


async def test_every_badge_is_used_once_then_manual(api, db_session):
    uploads: list[int] = []

    async def record(url, body, content_type):
        uploads.append(len(body))

    sim = await _simulator(api, photo_share=1.0, upload=record)
    for _ in range(len(data.BADGES) + 3):
        await sim.tick()
    assert sim.used_badges == {b[0] for b in data.BADGES}
    assert len(uploads) == len(data.BADGES)
    rows = (
        await db_session.execute(select(Lead.source_type, func.count()).group_by(Lead.source_type))
    ).all()
    await db_session.rollback()
    assert dict(rows) == {"manual": BACKLOG + 3, "photo": len(data.BADGES)}


@pytest.mark.parametrize("share, want_email", [(1.0, False), (0.0, True)])
async def test_no_email_share_picks_the_matching_badge_kind(api, share, want_email):
    sim = await _simulator(api, photo_share=1.0, no_email_share=share)
    picks = {sim.pick_badge().file for _ in range(30)}
    by_file = {b[0]: b[5] for b in data.BADGES}
    assert all((by_file[f] is not None) == want_email for f in picks)


async def test_no_email_share_falls_back_when_that_kind_is_spent(api):
    sim = await _simulator(api, photo_share=1.0, no_email_share=1.0)
    sim.used_badges = {b[0] for b in data.BADGES if b[5] is None}
    badge = sim.pick_badge()
    assert badge is not None and badge.email is not None


async def test_follow_up_with_no_own_leads_falls_through_to_a_capture(api, db_session):
    sim = await _simulator(api, photo_share=0.0, follow_up_share=1.0)
    sim.leads = {}
    before = await _lead_count(db_session)
    await sim.tick()
    assert await _lead_count(db_session) == before + 1


async def test_report_extractions_prints_finished_and_keeps_pending(api, db_session):
    lines: list[str] = []
    sim = await _simulator(api, lines, photo_share=1.0, no_email_share=0.0)
    await sim.tick()
    await sim.tick()
    assert len(sim.pending) == 2
    done_id, still_id = list(sim.pending)
    await sim.report_extractions()
    assert len(sim.pending) == 2  # nothing finished yet: no extraction line
    assert not any(line.split()[1] == "extraction" for line in lines)

    await db_session.execute(
        update(Lead)
        .where(Lead.id == uuid.UUID(done_id))
        .values(
            extraction_state="done",
            first_name="Priya",
            last_name="Raman",
            company="Lattice Freight",
            email=None,
            needs_review=True,
        )
    )
    await db_session.commit()
    await sim.report_extractions()
    assert list(sim.pending) == [still_id]
    (line,) = [line for line in lines if "extraction" in line.split()[1]]
    want = f"done: lead {done_id[:8]} -> Priya Raman, Lattice Freight, no email, needs review"
    assert want in line
    assert sim.leads[done_id]["first_name"] == "Priya"


async def test_restart_after_extraction_still_treats_the_badge_as_spent(api, db_session):
    sim = await _simulator(api, photo_share=1.0, no_email_share=0.0)
    await sim.tick()
    ((lead_id, file),) = sim.pending.items()
    badge = next(b for b in data.BADGES if b[0] == file)
    await db_session.execute(
        update(Lead)
        .where(Lead.id == uuid.UUID(lead_id))
        .values(extraction_state="done", first_name=badge[1], last_name=badge[2], email=badge[5])
    )
    await db_session.commit()
    again = await Simulator.connect(api, rng=random.Random(9), out=lambda _: None)
    assert again.used_badges == {file}
    assert badge[5] in again.taken


async def test_badge_client_uuid_is_per_event_and_per_badge():
    a = badge_client_uuid("e1", "badge_01.jpg")
    assert a == badge_client_uuid("e1", "badge_01.jpg")
    assert a != badge_client_uuid("e2", "badge_01.jpg")
    assert a != badge_client_uuid("e1", "badge_02.jpg")
    uuid.UUID(a)


async def test_simulator_lines_carry_event_local_time(api):
    lines: list[str] = []
    sim = await _simulator(api, lines, photo_share=0.0)
    await sim.tick()
    local = NOW.astimezone(LA).strftime("%H:%M:%S")
    assert lines and all(line.startswith(f"[{local}] ") for line in lines)


async def test_run_stops_at_duration_and_prints_a_summary(api, db_session):
    lines: list[str] = []
    sim = await _simulator(api, lines, photo_share=0.0)
    before = await _lead_count(db_session)
    started = datetime.now(UTC)
    await run(sim, interval=0.05, duration=0.4)
    elapsed = datetime.now(UTC) - started
    assert elapsed < timedelta(seconds=5)
    made = await _lead_count(db_session) - before
    assert made == sim.captured >= 1
    assert lines[0].endswith(
        "teammates capturing at 'Acme Cloud at HarborConf 2026'; Ctrl-C to stop"
    )
    assert f"stopped after {made} new lead" in lines[-1]


async def test_run_prints_the_summary_even_when_a_tick_fails(api):
    lines: list[str] = []
    sim = await _simulator(api, lines, photo_share=0.0)

    async def broken():
        raise DemoError("POST /v1/events/x/leads -> 503: down")

    sim.tick = broken
    with pytest.raises(DemoError, match="503"):
        await run(sim, interval=0.01, duration=5)
    assert "stopped after 0 new leads" in lines[-1]


# --- API client errors and the shared owner helper ---------------------------------------- #


async def test_call_raises_with_method_path_and_status(api):
    with pytest.raises(DemoError, match=r"GET /v1/me -> 401"):
        await api.call("GET", "/v1/me")


async def test_sign_in_rejects_an_invalid_email_loudly(api):
    with pytest.raises(DemoError, match=r"sign-in for not-an-email -> 422"):
        await api.sign_in("not-an-email")


async def test_make_seed_still_works_after_the_owner_helper_was_extracted(db_session, capsys):
    # Regression for the ensure_owner() extraction from app.seed.seed().
    from app.seed import SEED_EVENT_NAME, seed

    await seed()
    await seed()
    out = capsys.readouterr().out
    assert f"seed: created owner user {SEED_EMAIL}" in out
    assert f"seed: owner user {SEED_EMAIL} already present" in out
    assert "an active event already exists" in out
    owners = (
        (await db_session.execute(select(User).where(User.email == SEED_EMAIL))).scalars().all()
    )
    events = (await db_session.execute(select(Event))).scalars().all()
    assert [u.role for u in owners] == ["owner"]
    assert [e.name for e in events] == [SEED_EVENT_NAME]


async def test_demo_seed_after_make_seed_adds_its_own_event(api, db_session):
    from app.seed import SEED_EVENT_NAME, seed

    await seed()
    result = await seed_demo(api, now=NOW, rng=random.Random(1), out=lambda _: None)
    assert result.created_event
    names = sorted(e.name for e in (await db_session.execute(select(Event))).scalars().all())
    assert names == sorted([SEED_EVENT_NAME, data.EVENT_NAME])
