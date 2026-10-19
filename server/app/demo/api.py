"""A thin client for the real /v1 API, so the demo exercises the same paths the app does."""

import uuid
from urllib.parse import urlsplit, urlunsplit

import httpx

from app.config import settings


class DemoError(Exception):
    """The API answered something the demo cannot continue from."""


class DemoAPI:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    async def call(
        self,
        method: str,
        path: str,
        token: str | None = None,
        *,
        json=None,
        ok: tuple[int, ...] = (200, 201),
        headers: dict | None = None,
    ) -> httpx.Response:
        all_headers = dict(headers or {})
        if token:
            all_headers["Authorization"] = f"Bearer {token}"
        r = await self.client.request(method, path, json=json, headers=all_headers)
        if r.status_code not in ok:
            raise DemoError(f"{method} {path} -> {r.status_code}: {r.text[:300]}")
        return r

    async def sign_in(self, email: str) -> str:
        """The developer bypass (POST /v1/auth/dev): exists only in development/test."""
        r = await self.client.post("/v1/auth/dev", json={"email": email, "device_id": "demo-kit"})
        if r.status_code == 404:
            raise DemoError(
                "developer sign-in is off on the API (it needs AUTH_DEV_BYPASS=true and "
                "ENVIRONMENT development or test)"
            )
        if r.status_code != 200:
            raise DemoError(f"sign-in for {email} -> {r.status_code}: {r.text[:300]}")
        return r.json()["access_token"]

    async def create_lead(self, token: str, event_id: str, body: dict) -> httpx.Response:
        # The client_uuid doubles as the idempotency key, like the phone's offline flush.
        return await self.call(
            "POST",
            f"/v1/events/{event_id}/leads",
            token,
            json=body,
            headers={"Idempotency-Key": body["client_uuid"]},
        )


def new_client_uuid() -> str:
    return str(uuid.uuid4())


async def put_upload(url: str, data: bytes, content_type: str) -> None:
    """PUT a badge photo to its presigned URL, as the phone does.

    The URL is signed for the public endpoint (localhost:9000 in the compose stack), which a
    container cannot reach. Send the bytes to the internal endpoint with the signed Host header
    kept, so the signature still matches."""
    parts = urlsplit(url)
    target, headers = url, {"Content-Type": content_type}
    internal = settings.s3_internal_endpoint
    if internal and settings.s3_public_endpoint != internal:
        inner = urlsplit(internal)
        target = urlunsplit((inner.scheme, inner.netloc, parts.path, parts.query, ""))
        headers["Host"] = parts.netloc
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.put(target, content=data, headers=headers)
    if r.status_code not in (200, 204):
        raise DemoError(f"photo upload -> {r.status_code}: {r.text[:300]}")
