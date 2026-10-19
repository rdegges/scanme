"""Where enrichment data may not go (spec ENR-2): a candidate the providers returned but scanme
did not write never reaches the CSV or JSON export, the Marketo payload, the logs, or the
activity history, and a lookup leaves the exports byte for byte as they were. The stub provider
only; the sentinel people and companies are fictional."""

import logging

import pytest
from sqlalchemy import select

from app.config import settings
from app.core import marketo_sync
from app.core.lead_views import custom_values_by_lead
from app.database import SessionLocal
from app.models import AdminActivity, EnrichmentJob, Lead
from app.worker import enrich_leads
from tests.helpers import auth
from tests.test_enrichment_api import _body, _ingest, _setup

# The stub's candidates for these leads: a review candidate on the company's .example domain,
# and an agreed consumer-mail address. Neither is ever written.
REVIEW = ("Zq", "Sentinel", "Sentinelqz Review Corp", "zq.sentinel@sentinelqzreviewcorp.example")
PERSONAL = ("Qz", "Sentinel", "Sentinelqz Personal Corp", "qz.sentinel@gmail.com")


@pytest.fixture
def enrich_on(monkeypatch):
    monkeypatch.setattr(settings, "enrichment_provider", "stub")
    monkeypatch.setattr(settings, "enrichment_daily_cap", 100)


async def _exports(client, token, event_id) -> tuple[bytes, bytes]:
    out = []
    for fmt in ("csv", "json"):
        r = await client.get(f"/v1/events/{event_id}/export?format={fmt}", headers=auth(token))
        assert r.status_code == 200, r.text
        out.append(r.content)
    return out[0], out[1]


async def test_an_unwritten_candidate_reaches_no_export_payload_log_or_activity(
    client, caplog, monkeypatch, enrich_on
):
    token, event_id = await _setup(client)
    # One lead with an email, so the CSV has a row to compare.
    await _ingest(client, token, event_id, _body(email="pat@fictional.example"))
    ids = []
    for first, last, company, _ in (REVIEW, PERSONAL):
        out = await _ingest(
            client, token, event_id, _body(first_name=first, last_name=last, company=company)
        )
        ids.append(out["id"])
    before = await _exports(client, token, event_id)

    # Alembic's logging setup disables the loggers that existed before the suite migrated;
    # turn every app logger back on so the log check sees what a deployment would print.
    for name, logger in logging.root.manager.loggerDict.items():
        if name.startswith("app") and isinstance(logger, logging.Logger):
            monkeypatch.setattr(logger, "disabled", False)
    caplog.set_level(logging.DEBUG)
    assert await enrich_leads({}) == 0
    assert "enrichment: 2 job(s) claimed" in caplog.text  # the log check below has content
    async with SessionLocal() as db:
        stored = {
            job.email
            for job in (await db.execute(select(EnrichmentJob))).scalars()
            if job.state == "done"
        }
    # The sentinels exist where they belong: on the job rows only.
    assert stored == {REVIEW[3], PERSONAL[3]}

    after = await _exports(client, token, event_id)
    assert after == before
    async with SessionLocal() as db:
        leads = list(
            (await db.execute(select(Lead).where(Lead.event_id == event_id))).scalars()
        )
        custom = await custom_values_by_lead(db, [lead.id for lead in leads])
        payloads = [
            marketo_sync.marketo_payload(
                lead, {cv.key: cv.value for cv in custom.get(lead.id, [])}
            )
            for lead in leads
        ]
        activity = [
            (row.action, row.changed_fields, row.counts)
            for row in (await db.execute(select(AdminActivity))).scalars()
        ]
    leaked = {
        "export": b"".join(after).decode(),
        "marketo payload": repr(payloads),
        "logs": caplog.text,
        "activity": repr(activity),
    }
    for where, text in leaked.items():
        assert REVIEW[3] not in text and "sentinelqzreviewcorp.example" not in text, where
        assert PERSONAL[3] not in text, where
    # A phone sees the review candidate (a rep may use it), never the consumer address.
    views = [
        (await client.get(f"/v1/leads/{lead_id}", headers=auth(token))).json()["enrichment"]
        for lead_id in ids
    ]
    assert [v["email"] for v in views] == [REVIEW[3], None]
