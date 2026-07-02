"""CORS posture (B8): a native bearer-token API ships no browser CORS policy by default, and
never `allow_origins=["*"]` with credentials."""


async def test_no_cors_headers_by_default(client):
    # With cors_origins empty (the default), the CORS middleware isn't mounted, so a cross-origin
    # request gets no Access-Control-Allow-Origin header (and certainly no "*" + credentials).
    r = await client.get("/health", headers={"Origin": "https://evil.example"})
    assert r.status_code == 200
    lowered = {k.lower() for k in r.headers}
    assert "access-control-allow-origin" not in lowered
    assert "access-control-allow-credentials" not in lowered


def test_default_cors_origins_is_empty():
    from app.config import settings

    assert settings.cors_origins == []
