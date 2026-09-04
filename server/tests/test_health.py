from contextlib import asynccontextmanager

from app.api import health as health_module


async def test_health_ok(client):
    r = await client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["db"] == "ok"


async def test_health_is_503_when_database_is_unreachable(client, monkeypatch):
    # The probe gates deploys and `make dev`, so a lost database must not read as healthy.
    class DeadEngine:
        @asynccontextmanager
        async def connect(self):
            raise ConnectionRefusedError("db down")
            yield  # pragma: no cover

    monkeypatch.setattr(health_module, "engine", DeadEngine())
    r = await client.get("/health")
    assert r.status_code == 503
    assert r.json() == {"status": "degraded", "db": "down"}
