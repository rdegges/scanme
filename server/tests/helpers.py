"""Shared async helpers for the API test suite."""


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


async def create_team(client, access_token: str, name: str = "Acme") -> dict:
    """Create a team; returns {team, role, access_token (tenant-scoped), expires_in}."""
    r = await client.post("/v1/teams", json={"name": name}, headers=auth(access_token))
    assert r.status_code == 201, r.text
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
