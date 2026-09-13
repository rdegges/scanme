"""Contact data and credentials must never be stored by HTTP caches."""

import uuid

from tests.helpers import auth, create_event, otp_login


async def test_private_responses_and_exports_are_not_cacheable(client):
    token = (await otp_login(client, "owner@example.com"))["access_token"]
    headers = auth(token)
    event = await create_event(client, token)
    body = {
        "client_uuid": str(uuid.uuid4()),
        "captured_at": "2026-09-07T10:00:00Z",
        "source_type": "manual",
        "email": "attendee@example.com",
    }
    created = await client.post(
        f"/v1/events/{event['id']}/leads",
        json=body,
        headers={**headers, "Idempotency-Key": body["client_uuid"]},
    )
    assert created.status_code == 201, created.text
    responses = [created]
    for path in (
        "/v1/auth/config",
        "/v1/me",
        "/v1/users",
        f"/v1/events/{event['id']}/leads",
        f"/v1/leads/{created.json()['id']}",
        f"/v1/events/{event['id']}/export?format=json",
        f"/v1/events/{event['id']}/export?format=csv",
    ):
        response = await client.get(path, headers=headers)
        assert response.status_code == 200, (path, response.text)
        responses.append(response)
    responses.append(await client.get("/v1/me"))
    responses.append(await client.post("/v1/auth/email/start", json={"email": "invalid"}))
    assert [r.status_code for r in responses[-2:]] == [401, 422]
    for response in responses:
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-content-type-options"] == "nosniff"
