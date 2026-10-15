"""Shared async helpers for the API test suite."""

import contextlib


def auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def otp_login(client, email: str) -> dict:
    """Run the OTP flow end-to-end; returns the TokenResponse JSON."""
    from app.core.email import get_email_provider

    r = await client.post("/v1/auth/email/start", json={"email": email})
    assert r.status_code == 200, r.text
    auth_request_id = r.json()["auth_request_id"]
    code = get_email_provider().sent[email.lower()]
    r = await client.post(
        "/v1/auth/email/verify", json={"auth_request_id": auth_request_id, "code": code}
    )
    assert r.status_code == 200, r.text
    return r.json()


async def create_event(client, token: str, name: str = "RSAC 2026") -> dict:
    r = await client.post(
        "/v1/events",
        json={
            "name": name,
            "timezone": "America/Los_Angeles",
            "starts_at": "2026-05-04T09:00:00-07:00",
            "ends_at": "2026-05-07T17:00:00-07:00",
        },
        headers=auth(token),
    )
    assert r.status_code == 201, r.text
    return r.json()


@contextlib.contextmanager
def commit_fails():
    """Make the next real COMMIT on the app engine raise, and count the ones intercepted.

    Patches the dialect's `do_commit`, so every statement of the request transaction has
    already reached Postgres and only the COMMIT fails — the failure mode that the
    function-scoped `get_db` exists to answer with a 500 instead of a lying 200.
    """
    from app.database import engine

    dialect = engine.sync_engine.dialect
    original = dialect.do_commit
    intercepted: list[int] = []

    def boom(dbapi_connection):
        intercepted.append(1)
        raise RuntimeError("PRIVATE simulated COMMIT failure")

    dialect.do_commit = boom
    try:
        yield intercepted
    finally:
        dialect.do_commit = original


def assert_opaque_500(response) -> None:
    """A commit-time failure is answered by the app-level handler: no internals, correlatable,
    never cached (docs/api.md Conventions)."""
    assert response.status_code == 500, response.text
    assert response.json() == {"detail": "internal server error"}
    assert "PRIVATE" not in response.text
    assert response.headers["cache-control"] == "no-store"
    assert len(response.headers["x-request-id"]) == 32


async def seed_declined_group(db, event_id, user_id) -> dict:
    """A same-event email group with one declined member, shared by the export and (later)
    Marketo eligibility tests (spec CON-6). Fictional people only.

    - `primary`: event default, legitimate interest, never asked; held only by the group.
    - `declined`: a duplicate photo record of the same person (mixed-case email) whose
      attendee declined on the screen.
    - `control`: another person in the same event; processable.
    - `elsewhere`: the same email in a different event; a decline does not cross events."""
    import uuid
    from datetime import UTC, datetime

    from app.models import Event, Lead

    other = Event(
        name="Elsewhere Booth", timezone="UTC", starts_at=datetime(2026, 5, 4).date(),
        created_by=user_id,
    )
    db.add(other)
    await db.flush()

    def lead(event, email, minute, **extra):
        values = {
            "event_id": event, "captured_by": user_id, "client_uuid": uuid.uuid4(),
            "email": email, "first_name": "Group", "last_name": f"Member{minute}",
            "company": "Fictional Co", "scorable": True, "consent_basis": "legitimate_interest",
            "notice_version": "v1", "captured_at": datetime(2026, 5, 4, 17, minute, tzinfo=UTC),
        }
        return Lead(**(values | extra))

    leads = {
        "primary": lead(event_id, "sam.group@example.com", 1),
        "declined": lead(
            event_id, "Sam.Group@Example.com", 2, dedup_state="duplicate",
            consent_decision="declined", consent_method="attendee_screen",
            consent_basis="none",
        ),
        "control": lead(event_id, "lee.solo@example.com", 3),
        "elsewhere": lead(other.id, "sam.group@example.com", 4),
    }
    db.add_all(leads.values())
    await db.commit()
    return leads
