"""The native request transaction commits before the response is sent (spec §14, PR 2 gap).

A phone treats a 200 on a queued lead edit as "synced". If the commit ran after the response,
a commit-time failure would silently drop the edit while the phone deleted its copy."""

import uuid

import httpx
import pytest
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models import Lead
from tests.helpers import auth, create_event, otp_login


@pytest.fixture
async def quiet_client():
    from app.main import app

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def _lead():
    return {
        "client_uuid": str(uuid.uuid4()),
        "captured_at": "2026-05-04T10:15:00-07:00",
        "source_type": "manual",
        "email": "ada@example.com",
        "first_name": "Ada",
        "last_name": "Lovelace",
        "company": "Analytical Engines",
    }


async def test_a_failed_commit_on_a_lead_edit_is_a_500_and_changes_nothing(quiet_client):
    owner = await otp_login(quiet_client, "owner@example.com")
    tok = auth(owner["access_token"])
    ev = await create_event(quiet_client, owner["access_token"])
    body = _lead()
    r = await quiet_client.post(
        f"/v1/events/{ev['id']}/leads", json=body,
        headers={**tok, "Idempotency-Key": body["client_uuid"]},
    )
    assert r.status_code == 201, r.text
    lead_id = r.json()["id"]

    def fail_commit(session):
        raise RuntimeError("PRIVATE simulated commit failure")

    event.listen(Session, "before_commit", fail_commit)
    try:
        r = await quiet_client.patch(f"/v1/leads/{lead_id}", json={"notes": "lost"}, headers=tok)
    finally:
        event.remove(Session, "before_commit", fail_commit)
    assert r.status_code == 500, r.text
    assert "PRIVATE" not in r.text and r.json() == {"detail": "internal server error"}
    async with SessionLocal() as db:
        lead = (await db.execute(select(Lead).where(Lead.id == uuid.UUID(lead_id)))).scalar_one()
    assert lead.notes is None
    # The connection is healthy afterwards and the same edit then succeeds.
    r = await quiet_client.patch(f"/v1/leads/{lead_id}", json={"notes": "kept"}, headers=tok)
    assert r.status_code == 200 and r.json()["notes"] == "kept"


def _walk_routes(routes, prefix: str = ""):
    from fastapi.routing import APIRoute
    from starlette.routing import Mount

    for route in routes:
        if isinstance(route, APIRoute):
            yield prefix + route.path, route
        elif hasattr(route, "original_router"):
            yield from _walk_routes(route.original_router.routes, prefix)
        elif isinstance(route, Mount) and hasattr(route.app, "routes"):
            yield from _walk_routes(route.app.routes, prefix + route.path)


def _walk_dependants(dependant):
    for dep in dependant.dependencies:
        yield dep
        yield from _walk_dependants(dep)


def _check_route_db_dependants(routes) -> tuple[int, list[str]]:
    from app.database import get_db

    checked = 0
    offenders: list[str] = []
    for full_path, route in _walk_routes(routes):
        for dep in _walk_dependants(route.dependant):
            if dep.call is get_db:
                checked += 1
                if dep.scope != "function" or not dep.use_cache:
                    offenders.append(
                        f"{full_path} ({route.name}): scope={dep.scope!r}, "
                        f"use_cache={dep.use_cache!r} — use `db: DbSession` from app.database"
                    )
    return checked, offenders


def _find_direct_get_db_depends(app_root) -> list[str]:
    import ast

    offenders: list[str] = []
    for path in sorted(app_root.rglob("*.py")):
        rel = path.relative_to(app_root)
        if rel.as_posix() == "database.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(rel))
        db_aliases = {"get_db"}
        module_aliases = {"database"}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "app.database":
                for alias in node.names:
                    if alias.name == "get_db":
                        db_aliases.add(alias.asname or alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module == "app":
                for alias in node.names:
                    if alias.name == "database":
                        module_aliases.add(alias.asname or alias.name)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "app.database":
                        module_aliases.add(alias.asname or alias.name)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            is_depends = (isinstance(func, ast.Name) and func.id == "Depends") or (
                isinstance(func, ast.Attribute) and func.attr == "Depends"
            )
            if not is_depends:
                continue
            target = node.args[0] if node.args else next(
                (kw.value for kw in node.keywords if kw.arg == "dependency"), None
            )
            if target is None:
                continue
            refs_get_db = (isinstance(target, ast.Name) and target.id in db_aliases) or (
                isinstance(target, ast.Attribute)
                and target.attr == "get_db"
                and isinstance(target.value, ast.Name)
                and target.value.id in module_aliases
            )
            if refs_get_db:
                offenders.append(f"{rel}:{node.lineno} — use `db: DbSession` from app.database")
    return offenders


def test_every_native_database_dependency_is_function_scoped():
    """Every live route (native API and mounted portal) and every sub-dependency must obtain its
    session via `DbSession` (function-scoped, cached per request) rather than calling
    `Depends(get_db, ...)` directly."""
    from pathlib import Path

    from app.main import app

    checked, runtime_offenders = _check_route_db_dependants(app.routes)
    assert checked > 0, "expected to inspect live get_db dependants on app.main.app"
    assert runtime_offenders == [], "\n".join(runtime_offenders)

    app_root = Path(__file__).resolve().parents[1] / "app"
    ast_offenders = _find_direct_get_db_depends(app_root)
    assert ast_offenders == [], "\n".join(ast_offenders)


class _RecordingPool:
    def __init__(self):
        self.jobs: list[dict] = []

    async def enqueue_job(self, name, **kwargs):
        self.jobs.append({"name": name, **kwargs})


async def _photo_ingest(client, tok_headers, event_id, me_id):
    body = {**_lead(), "source_type": "photo", "image_object_key": f"{me_id}/{uuid.uuid4()}.jpg"}
    body.pop("email"), body.pop("first_name"), body.pop("last_name"), body.pop("company")
    return await client.post(
        f"/v1/events/{event_id}/leads", json=body,
        headers={**tok_headers, "Idempotency-Key": body["client_uuid"]},
    )


async def test_extraction_is_enqueued_only_after_a_successful_commit(quiet_client, monkeypatch):
    """A worker told about an uncommitted job row spins on Retry; one told about a rolled-back
    row chases a ghost. The hand-off therefore happens after the commit, and never on failure."""
    from app.main import app

    pool = _RecordingPool()
    monkeypatch.setattr(app.state, "arq_pool", pool, raising=False)
    owner = await otp_login(quiet_client, "owner@example.com")
    tok = auth(owner["access_token"])
    ev = await create_event(quiet_client, owner["access_token"])
    me_id = (await quiet_client.get("/v1/me", headers=tok)).json()["id"]

    r = await _photo_ingest(quiet_client, tok, ev["id"], me_id)
    assert r.status_code == 201, r.text
    assert len(pool.jobs) == 1 and pool.jobs[0]["name"] == "extract_vision"
    assert str(pool.jobs[0]["lead_id"]) == r.json()["id"]

    def fail_commit(session):
        raise RuntimeError("PRIVATE simulated commit failure")

    event.listen(Session, "before_commit", fail_commit)
    try:
        r = await _photo_ingest(quiet_client, tok, ev["id"], me_id)
    finally:
        event.remove(Session, "before_commit", fail_commit)
    assert r.status_code == 500
    assert len(pool.jobs) == 1  # nothing enqueued for the lead that never existed


async def test_a_failing_post_commit_hook_does_not_fail_the_request(quiet_client, monkeypatch):
    from app.main import app

    class BrokenPool:
        async def enqueue_job(self, *a, **k):
            raise ConnectionError("PRIVATE redis down")

    monkeypatch.setattr(app.state, "arq_pool", BrokenPool(), raising=False)
    owner = await otp_login(quiet_client, "owner@example.com")
    ev = await create_event(quiet_client, owner["access_token"])
    tok = auth(owner["access_token"])
    me_id = (await quiet_client.get("/v1/me", headers=tok)).json()["id"]
    r = await _photo_ingest(quiet_client, tok, ev["id"], me_id)
    assert r.status_code == 201, r.text  # the job row is durable; the sweep will enqueue it
