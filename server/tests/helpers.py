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
