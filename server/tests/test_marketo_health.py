"""Marketo health (spec MKT-5 amendment, BDFL M7): `marketo_sync.health` from Postgres only,
the portal banner and the cross-event Marketo sync page, and the alert that the extraction
worker posts to ALERT_WEBHOOK_URL.

No test reaches Marketo or a real webhook: Marketo is the stub, the webhook is an
`httpx.MockTransport` or an injected sender, and Redis is an in-memory fake. Rows the worker
would write are seeded with SQL, as in test_marketo_sync.
"""

import json
import logging
import re
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select, text

from app import worker
from app.config import Settings, settings
from app.core import guardrails, marketo_alert, marketo_sync
from app.core.marketo import MarketoError, StubMarketoClient, connection_fingerprint
from app.core.security import now
from app.database import SessionLocal, engine
from app.models import AdminActivity
from app.worker import sweep_marketo_eligibility
from tests.test_marketo_sync import _edit, _event, _lead, _owner, _row, _sql, _synced
from tests.test_web_auth import ORIGIN, csrf, web_login
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture

HOOK = "https://hooks.example/services/T0SENTINEL/B0SENTINEL/sentinel-hook-secret"
# Sentinels: none of these may reach the webhook body.
NAME, EMAIL, COMPANY, EVENT = "Zebulon", "zebulon.sentinel@example.com", "Sentinel Co", "QX Expo"
MAX_AGE = timedelta(minutes=15)
LATER = MAX_AGE + timedelta(minutes=1)


@pytest.fixture
def marketo_on(monkeypatch):
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    monkeypatch.setattr(settings, "marketo_client_id", "scanme-tests")
    return connection_fingerprint(settings)


async def _health(**kwargs) -> marketo_sync.Health:
    async with SessionLocal() as db:
        return await marketo_sync.health(db, **kwargs)


async def _queued_lead(fp, *, owner=None, event_id=None, **lead):
    owner = owner or await _owner()
    event_id = event_id or await _event(owner, fp)
    lead_id = await _lead(event_id, owner, **lead)
    await sweep_marketo_eligibility({})
    assert (await _row(lead_id)).state == "queued"
    return owner, event_id, lead_id


# --- the health rules ------------------------------------------------------------------------ #


async def test_no_marketo_event_is_healthy():
    h = await _health()
    assert h.healthy and h.events == () and h.oldest is None


async def test_every_lead_synced_is_healthy_however_old(marketo_on):
    _, event_id, lead_id = await _queued_lead(marketo_on)
    await _synced(lead_id)
    h = await _health(at=now() + timedelta(days=3))
    assert h.healthy
    (e,) = h.events
    assert (e.event_id, e.failed, e.late, e.unswept, e.oldest) == (event_id, 0, 0, 0, None)


async def test_a_queued_lead_is_unhealthy_only_after_the_max_age(marketo_on, monkeypatch):
    _, _, lead_id = await _queued_lead(marketo_on)
    assert (await _health()).healthy
    assert (await _health(at=now() + MAX_AGE - timedelta(minutes=1))).healthy
    h = await _health(at=now() + LATER)
    assert not h.healthy and (h.late, h.failed, h.unswept) == (1, 0, 0)
    monkeypatch.setattr(settings, "marketo_health_max_age_minutes", 60)
    assert (await _health(at=now() + LATER)).healthy


async def test_a_failed_lead_is_unhealthy_at_once(marketo_on):
    _, _, lead_id = await _queued_lead(marketo_on)
    await _sql("UPDATE marketo_sync SET state = 'failed' WHERE lead_id = :id", id=lead_id)
    h = await _health()
    assert not h.healthy and (h.failed, h.late) == (1, 0)


async def test_two_hours_of_5xx_with_retry_forever_is_unhealthy(marketo_on):
    """BDFL M5: two hours of 5xx under the retry forever rule (MKT-4 amendment). Every run
    refunds the attempt and queues the row again with a later due time; the claim moves
    `updated_at` and the requeue moves `next_attempt_at` on every try, and nothing moves
    `queued_at`, so the age rule sees the backlog. The clock is the `at` of the read; each
    run's backoff is passed by making the row due."""
    stub = StubMarketoClient()
    _, _, lead_id = await _queued_lead(marketo_on)
    start = now()
    seen = []
    for n, minute in enumerate(range(0, 121, 5), start=1):
        stub.fail_next("lookup", MarketoError("http_5xx"))
        async with SessionLocal() as db, db.begin():
            connection = await marketo_sync.register_connection(db)
        await marketo_sync.sync_marketo_leads(stub, connection)
        row = await _row(lead_id)
        assert row.last_error == str(MarketoError("http_5xx"))
        assert (row.state, row.attempts, row.retries) == ("queued", 0, n)
        await _sql(
            "UPDATE marketo_sync SET next_attempt_at = now() WHERE lead_id = :id", id=lead_id
        )
        h = await _health(at=start + timedelta(minutes=minute))
        seen.append((minute, h.healthy))
        assert h.events[0].retrying == 1
    assert all(healthy for minute, healthy in seen if minute < 15)
    assert not any(healthy for minute, healthy in seen if minute > 15)
    assert (await _row(lead_id)).state == "queued"  # never failed: the age rule is the signal


async def test_a_dead_sweep_leaves_leads_without_rows_and_is_unhealthy(marketo_on):
    owner = await _owner()
    event_id = await _event(owner, marketo_on)
    for n in range(3):
        await _lead(event_id, owner, email=f"lead{n}@example.com")
    assert (await _health()).healthy  # the sweep has a few seconds
    h = await _health(at=now() + LATER)
    assert not h.healthy and (h.unswept, h.late, h.failed) == (3, 0, 0)
    assert h.oldest is not None
    await sweep_marketo_eligibility({})  # the sweep comes back: now they are queued rows
    h = await _health(at=now() + LATER)
    assert (h.unswept, h.late) == (0, 3)


async def test_a_row_older_than_its_leads_last_change_is_unswept(marketo_on):
    _, _, lead_id = await _queued_lead(marketo_on)
    await _synced(lead_id)
    await _edit(lead_id)  # a change the sweep has not looked at
    h = await _health(at=now() + LATER)
    assert (h.unswept, h.healthy) == (1, False)
    await sweep_marketo_eligibility({})  # same payload: synced again, and looked at
    assert (await _row(lead_id)).state == "synced"
    assert (await _health(at=now() + LATER)).healthy


async def test_leads_of_disabled_events_and_duplicates_need_no_row(marketo_on):
    owner = await _owner()
    off = await _event(owner, marketo_on, enabled=False)
    await _lead(off, owner)
    on = await _event(owner, marketo_on)
    await _lead(on, owner, dedup_state="duplicate")
    assert (await _health(at=now() + timedelta(days=1))).healthy


async def test_a_lead_held_for_a_person_is_healthy_until_its_hold_is_a_paused_one(
    marketo_on, monkeypatch
):
    owner = await _owner()
    event_id = await _event(owner, marketo_on)
    lead_id = await _lead(event_id, owner, needs_review=True)
    await sweep_marketo_eligibility({})
    assert (await _row(lead_id)).hold_reason == "review"
    h = await _health(at=now() + timedelta(days=1))
    assert h.healthy and h.events[0].held == {"review": 1} and h.events[0].paused == 0
    # Adding a hold reason to PAUSED_HOLDS is the one line that makes it count.
    monkeypatch.setattr(marketo_sync, "PAUSED_HOLDS", ("review",))
    h = await _health(at=now() + timedelta(days=1))
    assert not h.healthy and (h.late, h.events[0].paused) == (1, 1)


async def test_a_push_lock_held_elsewhere_stalls_silently_and_turns_unhealthy(marketo_on):
    """P5: while another session holds the push lock, every tick returns 0 and logs nothing.
    The rows stay queued, and the age rule reports them."""
    _, _, lead_id = await _queued_lead(marketo_on)
    async with engine.connect() as holder:
        key = {"key": marketo_sync.PUSH_LOCK_KEY}
        assert (await holder.execute(text("SELECT pg_try_advisory_lock(:key)"), key)).scalar()
        await holder.commit()
        try:
            for _ in range(3):
                assert await worker.marketo_tick({"marketo": StubMarketoClient()}) == 0
        finally:
            await holder.execute(text("SELECT pg_advisory_unlock(:key)"), key)
            await holder.commit()
    assert (await _row(lead_id)).state == "queued"
    assert (await _health()).healthy
    assert not (await _health(at=now() + LATER)).healthy


def test_the_max_age_must_be_positive():
    with pytest.raises(ValueError, match="MARKETO_HEALTH_MAX_AGE_MINUTES must be at least 1"):
        Settings(_env_file=None, marketo_health_max_age_minutes=0)
    assert Settings(_env_file=None).marketo_health_max_age_minutes == 15


# --- the alert ------------------------------------------------------------------------------- #


class FakeRedis:
    """The calls the alert makes; `fail` makes each raise, `fail_get` only GET. GET answers
    bytes, as the worker's arq pool does."""

    def __init__(self, fail: bool = False, fail_get: bool = False):
        self.keys: dict[str, tuple[str, int | None]] = {}
        self.fail, self.fail_get = fail, fail_get

    def _check(self):
        if self.fail:
            raise ConnectionError("redis is down")

    async def exists(self, key):
        self._check()
        return int(key in self.keys)

    async def get(self, key):
        self._check()
        if self.fail_get:
            raise ConnectionError("redis GET failed")
        return self.keys[key][0].encode() if key in self.keys else None

    async def set(self, key, value, ex=None):
        self._check()
        self.keys[key] = (value, ex)

    async def delete(self, *keys):
        self._check()
        for key in keys:
            self.keys.pop(key, None)


class Hook:
    """A webhook behind httpx.MockTransport: records each request, answers `status`."""

    def __init__(self, status: int = 200):
        self.requests: list[httpx.Request] = []
        self.status = status

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.status, text="ok")

    async def send(self, url, body):
        await marketo_alert.post(url, body, transport=httpx.MockTransport(self.handler))

    @property
    def texts(self) -> list[str]:
        return [json.loads(r.content)["text"] for r in self.requests]


@pytest.fixture
def hook(monkeypatch):
    monkeypatch.setattr(settings, "alert_webhook_url", HOOK)
    return Hook()


@pytest.fixture
def logs(monkeypatch, caplog):
    # The test session's alembic upgrade (fileConfig) disables loggers that already exist.
    monkeypatch.setattr(marketo_alert.logger, "disabled", False)
    caplog.set_level(logging.INFO)
    return caplog


async def _unhealthy(fp) -> str:
    """A failed lead carrying the sentinel name, email, company, and event name."""
    owner = await _owner()
    event_id = await _event(owner, fp)
    await _sql("UPDATE event SET name = :n WHERE id = :id", n=EVENT, id=event_id)
    _, _, lead_id = await _queued_lead(
        fp, owner=owner, event_id=event_id, email=EMAIL, first_name=NAME, company=COMPANY
    )
    await _sql("UPDATE marketo_sync SET state = 'failed' WHERE lead_id = :id", id=lead_id)
    return lead_id


async def test_without_a_webhook_the_cron_does_nothing(monkeypatch):
    assert settings.alert_webhook_url == ""

    def no_session():
        raise AssertionError("opened a session")

    monkeypatch.setattr(marketo_alert, "SessionLocal", no_session)
    assert await worker.alert_marketo_health({}) == "off"  # not even ctx["redis"] is read


def test_the_alert_runs_every_5_minutes_on_the_extraction_worker_only():
    def jobs(settings_class):
        return [j for j in settings_class.cron_jobs if j.coroutine is worker.alert_marketo_health]

    (job,) = jobs(worker.WorkerSettings)
    assert job.minute == set(range(1, 60, 5)) and job.max_tries == 1
    assert jobs(worker.MarketoWorkerSettings) == []


async def test_an_unhealthy_sync_posts_counts_only_and_never_pii(marketo_on, hook, logs):
    await _unhealthy(marketo_on)
    redis = FakeRedis()
    assert await marketo_alert.run(redis, send=hook.send) == "alerted"
    (request,) = hook.requests
    assert request.method == "POST" and str(request.url) == HOOK
    assert request.headers["content-type"] == "application/json"
    body = json.loads(request.content)
    assert list(body) == ["text"]
    assert body["text"].startswith("scanme: the Marketo sync needs attention. 1 lead failed.")
    for sentinel in (NAME, EMAIL, COMPANY, EVENT, "zebulon", "example.com"):
        assert sentinel.lower() not in request.content.decode().lower(), sentinel
    assert redis.keys[marketo_alert.SENT_KEY] == ("unhealthy", marketo_alert.DEDUPE_SECONDS)
    assert marketo_alert.OPEN_KEY in redis.keys
    assert "sentinel-hook-secret" not in logs.text and "hooks.example" not in logs.text


async def test_the_dedupe_holds_for_6_hours_then_reminds(marketo_on, hook):
    await _unhealthy(marketo_on)
    redis = FakeRedis()
    assert await marketo_alert.run(redis, send=hook.send) == "alerted"
    assert await marketo_alert.run(redis, send=hook.send) == "deduped"
    assert await marketo_alert.run(redis, send=hook.send) == "deduped"
    assert len(hook.requests) == 1
    assert marketo_alert.DEDUPE_SECONDS == 6 * 60 * 60
    del redis.keys[marketo_alert.SENT_KEY]  # the TTL ran out; still unhealthy
    assert await marketo_alert.run(redis, send=hook.send) == "alerted"
    assert len(hook.requests) == 2


async def test_a_dedupe_error_still_sends(marketo_on, hook, logs):
    await _unhealthy(marketo_on)
    redis = FakeRedis(fail=True)
    assert await marketo_alert.run(redis, send=hook.send) == "alerted"
    assert await marketo_alert.run(redis, send=hook.send) == "alerted"  # every run, while down
    assert len(hook.requests) == 2
    assert "dedupe check failed (ConnectionError)" in logs.text


async def test_an_unreadable_alert_does_not_dedupe_the_counts_that_follow(marketo_on, hook):
    """(a) The dedupe is per message kind: once the database reads again, the counts go out."""
    def broken():
        raise OSError("database is down")

    redis = FakeRedis()
    assert await marketo_alert.run(redis, sessions=broken, send=hook.send) == "alerted"
    assert redis.keys[marketo_alert.SENT_KEY] == ("unreadable", marketo_alert.DEDUPE_SECONDS)
    await _unhealthy(marketo_on)
    assert await marketo_alert.run(redis, send=hook.send) == "alerted"
    assert hook.texts[0] == marketo_alert.UNREADABLE_TEXT
    assert hook.texts[1].startswith("scanme: the Marketo sync needs attention. 1 lead failed.")
    assert redis.keys[marketo_alert.SENT_KEY] == ("unhealthy", marketo_alert.DEDUPE_SECONDS)


async def test_the_same_kind_twice_is_deduped(marketo_on, hook):
    """(b) unhealthy then unhealthy, and (c) unreadable then unreadable."""
    def broken():
        raise OSError("database is down")

    redis = FakeRedis()
    assert await marketo_alert.run(redis, sessions=broken, send=hook.send) == "alerted"
    assert await marketo_alert.run(redis, sessions=broken, send=hook.send) == "deduped"
    await _unhealthy(marketo_on)
    redis = FakeRedis()
    assert await marketo_alert.run(redis, send=hook.send) == "alerted"
    assert await marketo_alert.run(redis, send=hook.send) == "deduped"
    assert len(hook.requests) == 2


async def test_a_dedupe_get_error_still_sends(marketo_on, hook, logs):
    """(d) Only the GET fails: every run sends, and records its kind."""
    await _unhealthy(marketo_on)
    redis = FakeRedis(fail_get=True)
    assert await marketo_alert.run(redis, send=hook.send) == "alerted"
    assert await marketo_alert.run(redis, send=hook.send) == "alerted"
    assert len(hook.requests) == 2
    assert redis.keys[marketo_alert.SENT_KEY] == ("unhealthy", marketo_alert.DEDUPE_SECONDS)
    assert "dedupe check failed (ConnectionError)" in logs.text


async def test_healthy_again_sends_one_resolved_message_then_alerts_again(marketo_on, hook):
    """A -> B -> A: unhealthy, healthy, unhealthy again."""
    redis = FakeRedis()
    assert await marketo_alert.run(redis, send=hook.send) == "healthy"
    lead_id = await _unhealthy(marketo_on)
    assert await marketo_alert.run(redis, send=hook.send) == "alerted"
    await _synced(lead_id)
    assert await marketo_alert.run(redis, send=hook.send) == "resolved"
    assert await marketo_alert.run(redis, send=hook.send) == "healthy"
    assert redis.keys == {}
    await _sql("UPDATE marketo_sync SET state = 'failed' WHERE lead_id = :id", id=lead_id)
    assert await marketo_alert.run(redis, send=hook.send) == "alerted"
    assert hook.texts[1] == marketo_alert.RESOLVED_TEXT
    assert [t.startswith("scanme: the Marketo sync needs attention.") for t in hook.texts] == [
        True, False, True,
    ]


async def test_a_dedupe_error_on_a_healthy_run_sends_nothing(hook):
    assert await marketo_alert.run(FakeRedis(fail=True), send=hook.send) == "healthy"
    assert hook.requests == []


@pytest.mark.parametrize("status", [400, 404, 500])
async def test_a_refused_post_is_not_deduped_and_never_logs_the_url(
    marketo_on, logs, monkeypatch, status
):
    monkeypatch.setattr(settings, "alert_webhook_url", HOOK)
    hook = Hook(status)
    await _unhealthy(marketo_on)
    redis = FakeRedis()
    assert await marketo_alert.run(redis, send=hook.send) == "not_sent"
    assert redis.keys == {}  # the next run tries again
    assert f"webhook post failed (HTTP {status})" in logs.text
    assert "sentinel-hook-secret" not in logs.text and "hooks.example" not in logs.text
    hook.status = 200
    assert await marketo_alert.run(redis, send=hook.send) == "alerted"


async def test_a_transport_error_is_logged_by_class_only(marketo_on, logs, monkeypatch):
    monkeypatch.setattr(settings, "alert_webhook_url", HOOK)

    def unreachable(request):
        raise httpx.ConnectError(f"cannot reach {request.url}", request=request)

    async def send(url, body):
        await marketo_alert.post(url, body, transport=httpx.MockTransport(unreachable))

    await _unhealthy(marketo_on)
    assert await marketo_alert.run(FakeRedis(), send=send) == "not_sent"
    assert "webhook post failed (ConnectError)" in logs.text
    assert "sentinel-hook-secret" not in logs.text and "hooks.example" not in logs.text


async def test_a_health_read_error_alerts_instead_of_staying_quiet(hook, logs):
    def broken():
        raise OSError("database is down")

    assert await marketo_alert.run(FakeRedis(), sessions=broken, send=hook.send) == "alerted"
    assert hook.texts == [marketo_alert.UNREADABLE_TEXT]
    assert "health could not be read (OSError)" in logs.text


async def test_the_cron_reads_the_url_and_redis_from_its_context(marketo_on, hook, monkeypatch):
    await _unhealthy(marketo_on)
    sent = []

    async def capture(url, body):
        sent.append((url, body))

    monkeypatch.setattr(marketo_alert, "post", capture)
    redis = FakeRedis()
    assert await worker.alert_marketo_health({"redis": redis}) == "alerted"
    assert [url for url, _ in sent] == [HOOK]
    assert marketo_alert.SENT_KEY in redis.keys


def test_the_message_text_is_counts_and_durations():
    at = now()
    h = marketo_sync.Health(
        at=at,
        max_age=MAX_AGE,
        events=(
            marketo_sync.EventHealth(
                event_id=None, name=EVENT, enabled=True, failed=2, retrying=0, paused=0,
                held={}, late=1, unswept=3, oldest=at - timedelta(hours=2, minutes=5),
            ),
        ),
    )
    assert marketo_alert.unhealthy_text(h) == (
        "scanme: the Marketo sync needs attention. 2 leads failed; 1 lead waiting for Marketo "
        "for over 15 min; 3 leads not picked up by the Marketo worker for over 15 min. The "
        "oldest has waited 2 h 5 min. Open Marketo sync in the scanme portal."
    )
    assert EVENT not in marketo_alert.unhealthy_text(h)


# --- the boot checks and the startup warning -------------------------------------------------- #


@pytest.mark.parametrize(
    "url", ["http://hooks.example/services/x", "hooks.example/services/x", "https://", "::"]
)
def test_a_webhook_url_must_be_https_and_the_refusal_never_repeats_it(monkeypatch, url):
    s = Settings(_env_file=None, alert_webhook_url=url)
    problems = guardrails.integration_violations(s)
    assert problems == ["ALERT_WEBHOOK_URL must be an https:// URL with a host"]  # fixed text
    assert guardrails.integration_violations(Settings(_env_file=None, alert_webhook_url=HOOK)) == []


@pytest.mark.parametrize(
    "provider,url,missing",
    [("live", "", True), ("live", HOOK, False), ("stub", "", False), ("disabled", "", False)],
)
def test_no_alert_target_means_live_marketo_and_no_webhook(provider, url, missing):
    s = Settings(_env_file=None, marketo_provider=provider, alert_webhook_url=url)
    assert marketo_alert.no_alert_target(s) is missing


async def test_the_api_warns_at_startup_when_live_marketo_has_no_alert_target(
    monkeypatch, caplog
):
    from app import main

    monkeypatch.setattr(settings, "marketo_provider", "live")
    monkeypatch.setattr(settings, "marketo_base_url", "https://123-ABC-456.mktorest.com")
    monkeypatch.setattr(settings, "marketo_client_id", "client")
    monkeypatch.setattr(settings, "marketo_client_secret", "secret")
    monkeypatch.setattr(logging.getLogger(main.__name__), "disabled", False)
    caplog.set_level(logging.WARNING)
    async with main.lifespan(main.app):
        pass
    assert "ALERT_WEBHOOK_URL is not set: nothing alerts" in caplog.text
    caplog.clear()
    monkeypatch.setattr(settings, "alert_webhook_url", HOOK)
    async with main.lifespan(main.app):
        pass
    assert "ALERT_WEBHOOK_URL" not in caplog.text


# --- the portal ------------------------------------------------------------------------------ #


def _text(html: str) -> str:
    return " ".join(re.sub(r"<[^>]+>", " ", html).split())


def _banner(page) -> str | None:
    found = re.search(r'<p class="health-banner" role="note">(.*?)</p>', page.text, re.S)
    return _text(found.group(1)) if found else None


async def _signed_in(browser, fp):
    await web_login(browser, "owner@example.com")
    async with SessionLocal() as db:
        from app.models import User

        owner = (
            await db.execute(select(User.id).where(User.email == "owner@example.com"))
        ).scalar_one()
    return owner, await _event(owner, fp)


async def test_the_banner_shows_on_every_page_while_unhealthy_and_hides_when_healthy(
    browser, marketo_on
):
    owner, event_id = await _signed_in(browser, marketo_on)
    lead_id = await _lead(event_id, owner)
    await sweep_marketo_eligibility({})
    paths = ["/admin/events", f"/admin/events/{event_id}", "/admin/company", "/admin/marketo"]
    for path in paths:
        assert _banner(await browser.get(path)) is None, path
    await _sql("UPDATE marketo_sync SET state = 'failed' WHERE lead_id = :id", id=lead_id)
    for path in paths + ["/admin/team", "/admin/activity", f"/admin/leads/{lead_id}"]:
        page = await browser.get(path)
        assert page.status_code == 200, path
        assert _banner(page).startswith("The Marketo sync needs attention. 1 lead failed."), path
        assert ('href="/admin/marketo"' in page.text), path
    missing = await browser.get("/admin/events/00000000-0000-0000-0000-000000000000")
    assert missing.status_code == 404 and _banner(missing) is not None  # error pages too
    await _synced(lead_id)
    assert _banner(await browser.get("/admin/events")) is None


async def test_the_banner_names_late_and_unswept_leads(browser, marketo_on):
    owner, event_id = await _signed_in(browser, marketo_on)
    await _lead(event_id, owner)
    await _sql("UPDATE lead SET updated_at = now() - interval '1 hour'")
    banner = _banner(await browser.get("/admin/events"))
    assert banner == (
        "The Marketo sync needs attention. 1 lead waited more than 15 minutes for the Marketo "
        "worker to pick it up. Open Marketo sync"
    )
    await sweep_marketo_eligibility({})
    await _sql("UPDATE marketo_sync SET created_at = now() - interval '1 hour'")
    banner = _banner(await browser.get("/admin/events"))
    assert banner == (
        "The Marketo sync needs attention. 1 lead waited more than 15 minutes for Marketo. "
        "Open Marketo sync"
    )


async def test_the_banner_is_off_with_marketo_disabled_and_for_signed_out_pages(browser):
    assert settings.marketo_provider == "disabled"
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/events")
    assert _banner(page) is None and 'href="/admin/marketo"' not in page.text
    browser.cookies.clear()
    assert "health-banner" not in (await browser.get("/admin/auth/sign-in")).text


async def test_a_made_up_or_ended_session_never_reads_the_health(
    browser, marketo_on, monkeypatch
):
    reads = []
    real = marketo_sync.health

    async def counted(db, **kwargs):
        reads.append(1)
        return await real(db, **kwargs)

    monkeypatch.setattr(marketo_sync, "health", counted)
    browser.cookies.set("scanme_admin", "made-up-session", domain="portal.example.com")
    for path in ("/admin/auth/sign-in", "/admin/events", "/admin/nowhere"):
        await browser.get(path)
    assert reads == []
    browser.cookies.clear()
    await _signed_in(browser, marketo_on)
    await browser.get("/admin/events")
    assert reads == [1]


async def test_a_banner_says_so_when_the_health_cannot_be_read(browser, marketo_on, monkeypatch):
    await _signed_in(browser, marketo_on)

    async def broken(db, **kwargs):
        raise OSError("database is down")

    monkeypatch.setattr(marketo_sync, "health", broken)
    page = await browser.get("/admin/events")
    assert page.status_code == 200
    assert _banner(page).startswith("scanme could not check the Marketo sync.")


async def test_live_marketo_without_a_webhook_says_no_alert_target_is_configured(
    browser, marketo_on, monkeypatch
):
    await _signed_in(browser, marketo_on)
    monkeypatch.setattr(settings, "marketo_provider", "live")
    page = await browser.get("/admin/events")
    assert _banner(page).startswith("No alert target is configured.")
    monkeypatch.setattr(settings, "alert_webhook_url", HOOK)
    page = await browser.get("/admin/events")
    assert _banner(page) is None
    assert "sentinel-hook-secret" not in page.text


async def test_the_marketo_page_lists_each_event_and_retries_every_failed_lead(
    browser, marketo_on
):
    owner, first = await _signed_in(browser, marketo_on)
    second = await _event(owner, marketo_on)
    await _sql("UPDATE event SET name = 'Second Booth' WHERE id = :id", id=second)
    failed_a = await _lead(first, owner, email="a@example.com")
    failed_b = await _lead(second, owner, email="b@example.com")
    retrying = await _lead(second, owner, email="c@example.com")
    await _lead(second, owner, email="d@example.com", needs_review=True)
    await sweep_marketo_eligibility({})
    await _sql(
        "UPDATE marketo_sync SET state = 'failed', attempts = 5 WHERE lead_id IN (:a, :b)",
        a=failed_a, b=failed_b,
    )
    await _sql(
        "UPDATE marketo_sync SET last_error = 'Marketo http_5xx: Marketo server error', "
        "created_at = now() - interval '2 hours' WHERE lead_id = :id",
        id=retrying,
    )
    await _sql(
        "UPDATE lead SET updated_at = now() - interval '2 hours' WHERE id = :id", id=retrying
    )
    page = await browser.get("/admin/marketo")
    assert page.status_code == 200
    rows = re.findall(r"<tr>(.*?)</tr>", page.text, re.S)
    cells = [[_text(c) for c in re.findall(r"<td[^>]*>(.*?)</td>", r, re.S)] for r in rows]
    assert [c for c in cells if c] == [
        ["Second Booth Needs attention", "1", "1", "0", "Needs review: 1", "2 h"],
        ["Sync Booth Needs attention", "1", "0", "0", "0", "0 min"],
    ]
    assert "Retry all failed (2)" in page.text
    r = await browser.post(
        "/admin/marketo/retry", headers={"Origin": ORIGIN}, data={"csrf_token": csrf(page)}
    )
    assert r.status_code == 303 and r.headers["location"] == "/admin/marketo?retried=2"
    assert "Queued 2 leads again." in (await browser.get(r.headers["location"])).text
    for lead_id in (failed_a, failed_b):
        assert ((await _row(lead_id)).state, (await _row(lead_id)).attempts) == ("queued", 0)
    async with SessionLocal() as db:
        activity = (
            await db.execute(
                select(AdminActivity.target_id, AdminActivity.counts).where(
                    AdminActivity.action == "marketo.retry_requested"
                )
            )
        ).all()
    assert sorted(activity) == sorted([(first, {"rows": 1}), (second, {"rows": 1})])
    r = await browser.post(
        "/admin/marketo/retry", headers={"Origin": ORIGIN}, data={"csrf_token": csrf(page)}
    )
    assert "Nothing to retry: no lead has failed." in (
        await browser.get(r.headers["location"])
    ).text


async def test_the_marketo_page_needs_a_session_and_a_csrf_token(browser, marketo_on):
    r = await browser.get("/admin/marketo")
    assert r.status_code == 303 and r.headers["location"] == "/admin/auth/sign-in"
    await _signed_in(browser, marketo_on)
    r = await browser.post(
        "/admin/marketo/retry", headers={"Origin": ORIGIN}, data={"csrf_token": "forged"}
    )
    assert r.status_code == 403
    r = await browser.post("/admin/marketo/retry", data={"csrf_token": "forged"})  # no Origin
    assert r.status_code in (400, 403)
