"""Marketo health (spec MKT-5 amendment), the edges test_marketo_health leaves open: duration
boundaries, the alert's partial failures (a refused resolved message, a dedupe that cannot be
written, a redirecting webhook), the Retry-all scope and its concurrency, a demoted session,
hostile event names and query strings on /admin/marketo, and the banner's own link.

As in test_marketo_health, nothing reaches Marketo or a real webhook: the provider is the stub,
the webhook is an httpx.MockTransport, and Redis is the in-memory fake.
"""

import asyncio
import json
import re
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import func, select, update

from app.config import Settings, settings
from app.core import guardrails, marketo_alert, marketo_sync
from app.core.security import now
from app.database import SessionLocal
from app.deps import CurrentUser
from app.models import AdminActivity, User
from app.worker import sweep_marketo_eligibility
from tests.test_marketo_health import (
    HOOK,
    FakeRedis,
    Hook,
    _banner,
    _health,
    _signed_in,
    _text,
    _unhealthy,
)
from tests.test_marketo_health import hook as hook  # noqa: PLC0414 — reused fixture
from tests.test_marketo_health import logs as logs  # noqa: PLC0414 — reused fixture
from tests.test_marketo_health import marketo_on as marketo_on  # noqa: PLC0414
from tests.test_marketo_sync import _event, _lead, _owner, _row, _sql, _synced
from tests.test_web_auth import ORIGIN, csrf, web_login
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture

# --- message text ---------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "delta,shown",
    [
        (timedelta(seconds=-30), "0 min"),  # clock skew never shows a negative wait
        (timedelta(0), "0 min"),
        (timedelta(seconds=59), "0 min"),
        (timedelta(minutes=59, seconds=59), "59 min"),
        (timedelta(hours=1), "1 h"),
        (timedelta(hours=1, minutes=1), "1 h 1 min"),
        (timedelta(hours=47, minutes=59), "47 h 59 min"),
        (timedelta(hours=48), "2 days"),
        (timedelta(days=400), "400 days"),
    ],
)
def test_duration_rounds_down_and_switches_units_at_60_min_and_48_h(delta, shown):
    assert marketo_alert.duration(delta) == shown


def test_the_message_uses_the_singular_and_skips_the_oldest_when_unknown():
    at = now()
    h = marketo_sync.Health(
        at=at,
        max_age=timedelta(minutes=90),
        events=(
            marketo_sync.EventHealth(
                event_id=None, name="x", enabled=True, failed=1, retrying=0, paused=0,
                held={}, late=0, unswept=1, oldest=None,
            ),
        ),
    )
    assert marketo_alert.unhealthy_text(h) == (
        "scanme: the Marketo sync needs attention. 1 lead failed; 1 lead not picked up by the "
        "Marketo worker for over 1 h 30 min. Open Marketo sync in the scanme portal."
    )


# --- the alert's partial failures ------------------------------------------------------------ #


class SetFails(FakeRedis):
    """Redis answers `exists` but refuses every write."""

    async def set(self, key, value, ex=None):
        raise ConnectionError("read-only replica")

    async def delete(self, *keys):
        raise ConnectionError("read-only replica")


async def test_a_refused_resolved_message_keeps_the_alert_open_and_is_sent_next_run(
    marketo_on, monkeypatch
):
    monkeypatch.setattr(settings, "alert_webhook_url", HOOK)
    hook = Hook()
    lead_id = await _unhealthy(marketo_on)
    redis = FakeRedis()
    assert await marketo_alert.run(redis, send=hook.send) == "alerted"
    await _synced(lead_id)
    hook.status = 503
    assert await marketo_alert.run(redis, send=hook.send) == "not_sent"
    assert marketo_alert.OPEN_KEY in redis.keys  # still owes a resolved message
    hook.status = 200
    assert await marketo_alert.run(redis, send=hook.send) == "resolved"
    assert hook.texts[-1] == marketo_alert.RESOLVED_TEXT
    assert redis.keys == {}


async def test_a_dedupe_that_cannot_be_written_still_counts_as_alerted_and_repeats(
    marketo_on, hook, logs
):
    """A duplicate beats a missed stall: the post went out, so the run says alerted, and the
    next run, which finds no dedupe key, posts again."""
    await _unhealthy(marketo_on)
    redis = SetFails()
    assert await marketo_alert.run(redis, send=hook.send) == "alerted"
    assert await marketo_alert.run(redis, send=hook.send) == "alerted"
    assert len(hook.requests) == 2
    assert "dedupe not recorded (ConnectionError)" in logs.text


async def test_a_resolved_message_whose_keys_cannot_be_cleared_is_resent(marketo_on, hook, logs):
    lead_id = await _unhealthy(marketo_on)
    redis = FakeRedis()
    assert await marketo_alert.run(redis, send=hook.send) == "alerted"
    await _synced(lead_id)

    async def refuse(*keys):
        raise ConnectionError("redis went away")

    redis.delete = refuse
    assert await marketo_alert.run(redis, send=hook.send) == "resolved"
    assert "dedupe not cleared (ConnectionError)" in logs.text
    assert await marketo_alert.run(redis, send=hook.send) == "resolved"  # OPEN_KEY still set
    assert hook.texts[1:] == [marketo_alert.RESOLVED_TEXT, marketo_alert.RESOLVED_TEXT]


async def test_a_redirecting_webhook_is_not_followed_and_not_deduped(marketo_on, hook, logs):
    """follow_redirects=False: a 3xx is a refusal, and the credential URL is never re-sent to
    another host."""
    seen = []

    def redirect(request):
        seen.append(str(request.url))
        return httpx.Response(302, headers={"Location": "https://elsewhere.example/steal"})

    async def send(url, body):
        await marketo_alert.post(url, body, transport=httpx.MockTransport(redirect))

    await _unhealthy(marketo_on)
    redis = FakeRedis()
    assert await marketo_alert.run(redis, send=send) == "not_sent"
    assert seen == [HOOK]
    assert redis.keys == {}
    assert "webhook post failed (HTTP 302)" in logs.text
    assert "elsewhere.example" not in logs.text and "sentinel-hook-secret" not in logs.text


@pytest.mark.parametrize("status", [200, 201, 204])
async def test_any_2xx_counts_as_sent(marketo_on, hook, status):
    hook.status = status
    await _unhealthy(marketo_on)
    assert await marketo_alert.run(FakeRedis(), send=hook.send) == "alerted"


async def test_a_padded_webhook_url_is_posted_stripped_and_passes_the_boot_check(
    marketo_on, monkeypatch
):
    monkeypatch.setattr(settings, "alert_webhook_url", f"  {HOOK}\n")
    hook = Hook()
    await _unhealthy(marketo_on)
    assert await marketo_alert.run(FakeRedis(), send=hook.send) == "alerted"
    assert [str(r.url) for r in hook.requests] == [HOOK]
    assert json.loads(hook.requests[0].content)["text"].startswith("scanme: the Marketo sync")
    padded = Settings(_env_file=None, alert_webhook_url=f"  {HOOK}\n")
    assert guardrails.integration_violations(padded) == []


@pytest.mark.parametrize("url", ["   ", "\n"])
def test_a_blank_webhook_url_is_off_not_invalid(url):
    s = Settings(_env_file=None, alert_webhook_url=url, marketo_provider="live")
    assert all("ALERT_WEBHOOK_URL" not in p for p in guardrails.integration_violations(s))
    assert marketo_alert.no_alert_target(s) is True


# --- Retry all failed: scope and concurrency ------------------------------------------------- #


async def _retry_all(owner_id, request_id="req-1") -> int:
    async with SessionLocal() as db, db.begin():
        return await marketo_sync.retry_failed(
            db,
            actor=CurrentUser(id=owner_id, role="owner"),
            request_id=request_id,
            event_id=None,
        )


async def _snapshot(lead_id):
    row = await _row(lead_id)
    return (row.state, row.hold_reason, row.attempts, row.last_error)


async def test_retry_all_touches_only_failed_rows_and_records_one_activity_per_event(marketo_on):
    owner = await _owner()
    first, second = await _event(owner, marketo_on), await _event(owner, marketo_on)
    failed = [
        await _lead(first, owner, email="f1@example.com"),
        await _lead(first, owner, email="f2@example.com"),
        await _lead(second, owner, email="f3@example.com"),
    ]
    queued = await _lead(second, owner, email="q@example.com")
    held = await _lead(second, owner, email="h@example.com", needs_review=True)
    synced = await _lead(first, owner, email="s@example.com")
    await sweep_marketo_eligibility({})
    await _synced(synced)
    await _sql(
        "UPDATE marketo_sync SET state = 'failed', attempts = 5, last_error = 'x' "
        "WHERE lead_id IN (:a, :b, :c)",
        a=failed[0], b=failed[1], c=failed[2],
    )
    await _sql("UPDATE marketo_sync SET attempts = 2 WHERE lead_id = :id", id=queued)
    before = {lead: await _snapshot(lead) for lead in (queued, held, synced)}

    assert await _retry_all(owner) == 3
    for lead in failed:
        assert ((await _row(lead)).state, (await _row(lead)).attempts) == ("queued", 0)
    assert {lead: await _snapshot(lead) for lead in (queued, held, synced)} == before
    async with SessionLocal() as db:
        activity = (
            await db.execute(
                select(AdminActivity.target_id, AdminActivity.counts).where(
                    AdminActivity.action == "marketo.retry_requested"
                )
            )
        ).all()
    assert sorted(activity) == sorted([(first, {"rows": 2}), (second, {"rows": 1})])
    assert await _retry_all(owner) == 0  # zero records nothing
    async with SessionLocal() as db:
        total = (
            await db.execute(
                select(func.count()).where(AdminActivity.action == "marketo.retry_requested")
            )
        ).scalar_one()
    assert total == 2


async def test_two_retry_alls_at_once_retry_each_row_once(marketo_on):
    """Two admins press Retry all failed together. The FOR UPDATE claim serializes them: the
    rows are retried once in total and no event gets a second activity row."""
    owner = await _owner()
    events = [await _event(owner, marketo_on) for _ in range(3)]
    leads = [
        await _lead(event_id, owner, email=f"r{i}.{n}@example.com")
        for i, event_id in enumerate(events)
        for n in range(4)
    ]
    await sweep_marketo_eligibility({})
    await _sql("UPDATE marketo_sync SET state = 'failed', attempts = 5")
    counts = await asyncio.gather(_retry_all(owner, "req-a"), _retry_all(owner, "req-b"))
    assert sorted(counts) == [0, len(leads)]
    async with SessionLocal() as db:
        activity = (
            await db.execute(
                select(AdminActivity.target_id).where(
                    AdminActivity.action == "marketo.retry_requested"
                )
            )
        ).scalars().all()
    assert sorted(activity) == sorted(events)


# --- disabling an event, and held rows ------------------------------------------------------- #


async def test_switching_off_an_event_with_a_failed_lead_clears_the_alarm_but_lists_it(
    browser, marketo_on
):
    owner, event_id = await _signed_in(browser, marketo_on)
    lead_id = await _lead(event_id, owner)
    await sweep_marketo_eligibility({})
    await _sql("UPDATE marketo_sync SET state = 'failed', attempts = 5 WHERE lead_id = :id",
               id=lead_id)
    assert (await _health()).failed == 1
    await _sql("UPDATE event SET marketo_enabled = false WHERE id = :id", id=event_id)
    await sweep_marketo_eligibility({})
    assert ((await _row(lead_id)).state, (await _row(lead_id)).hold_reason) == ("held", "disabled")
    h = await _health(at=now() + timedelta(days=1))
    assert h.healthy
    (e,) = h.events  # still listed: it has a sync row
    assert (e.event_id, e.enabled, e.failed, e.held, e.oldest) == (
        event_id, False, 0, {"disabled": 1}, None,
    )
    page = await browser.get("/admin/marketo")
    assert _banner(page) is None
    rows = re.findall(r"<tr>(.*?)</tr>", page.text, re.S)
    cells = [[_text(c) for c in re.findall(r"<td[^>]*>(.*?)</td>", r, re.S)] for r in rows]
    assert [c for c in cells if c] == [
        ["Sync Booth Push off", "0", "0", "0", "Push off or not checked: 1", "—"]
    ]
    assert "Retry all failed" not in page.text


# --- the portal ------------------------------------------------------------------------------ #


async def test_the_banner_link_shows_on_other_pages_and_not_on_the_marketo_page(
    browser, marketo_on
):
    """test_marketo_health checks `href="/admin/marketo"` in the page, which the nav link always
    satisfies; this checks the banner's own link."""
    owner, event_id = await _signed_in(browser, marketo_on)
    lead_id = await _lead(event_id, owner)
    await sweep_marketo_eligibility({})
    await _sql("UPDATE marketo_sync SET state = 'failed' WHERE lead_id = :id", id=lead_id)
    for path in ("/admin/events", "/admin/team"):
        assert _banner(await browser.get(path)).endswith("Open Marketo sync"), path
    banner = _banner(await browser.get("/admin/marketo"))
    assert banner.startswith("The Marketo sync needs attention.")
    assert "Open Marketo sync" not in banner


async def test_a_demoted_session_gets_no_page_no_banner_and_no_retry(browser, marketo_on,
                                                                    monkeypatch):
    owner, event_id = await _signed_in(browser, marketo_on)
    lead_id = await _lead(event_id, owner)
    await sweep_marketo_eligibility({})
    await _sql("UPDATE marketo_sync SET state = 'failed', attempts = 5 WHERE lead_id = :id",
               id=lead_id)
    token = csrf(await browser.get("/admin/marketo"))
    async with SessionLocal.begin() as db:
        await db.execute(update(User).values(role="member"))
    reads = []
    real = marketo_sync.health

    async def counted(db, **kwargs):
        reads.append(1)
        return await real(db, **kwargs)

    monkeypatch.setattr(marketo_sync, "health", counted)
    page = await browser.get("/admin/marketo")
    assert page.status_code == 403
    assert "health-banner" not in page.text and "Retry all failed" not in page.text
    r = await browser.post(
        "/admin/marketo/retry", headers={"Origin": ORIGIN}, data={"csrf_token": token}
    )
    assert r.status_code == 403
    assert reads == []
    assert ((await _row(lead_id)).state, (await _row(lead_id)).attempts) == ("failed", 5)
    async with SessionLocal() as db:
        assert (
            await db.execute(
                select(func.count()).where(AdminActivity.action == "marketo.retry_requested")
            )
        ).scalar_one() == 0


async def test_hostile_and_unicode_event_names_are_escaped_on_the_marketo_page(
    browser, marketo_on
):
    owner, event_id = await _signed_in(browser, marketo_on)
    name = 'Café 東京 <script>alert("x")</script> 🎪'
    await _sql("UPDATE event SET name = :n WHERE id = :id", n=name, id=event_id)
    await _lead(event_id, owner)
    await sweep_marketo_eligibility({})
    await _sql("UPDATE marketo_sync SET state = 'failed'")
    page = await browser.get("/admin/marketo")
    assert page.status_code == 200
    assert "<script>alert" not in page.text
    assert "Café 東京 &lt;script&gt;" in page.text and "🎪" in page.text
    # The banner never names the event either.
    assert "Café" not in _banner(page)


@pytest.mark.parametrize(
    "raw", ["-1", "1e3", "１２", "9999999999", "<b>3</b>", "3%0A4", ""]
)
async def test_a_hostile_retried_query_shows_no_notice(browser, marketo_on, raw):
    await _signed_in(browser, marketo_on)
    page = await browser.get(f"/admin/marketo?retried={raw}")
    assert page.status_code == 200
    assert 'role="status"' not in page.text
    assert "<b>3</b>" not in page.text


async def test_the_marketo_page_with_marketo_off_says_so_and_has_no_nav_link(browser):
    assert settings.marketo_provider == "disabled"
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/marketo")
    assert page.status_code == 200
    assert "Marketo is off in this deployment" in page.text
    assert 'href="/admin/marketo"' not in page.text  # no nav link, no banner link
    assert _banner(page) is None
