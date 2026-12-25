"""The API contract with the iOS app: each response body that ScanmeKit decodes, as the server
builds it, equals its golden file in contracts/api/ (docs/testing.md, "API contract").

One scenario with fixed fictional data runs through the real app. Each response is normalized
(server-made IDs, tokens, server-clock timestamps, and the presigned upload signature become
fixed values) and compared with its fixture. ScanmeKitChecks decodes the same files with the
real ScanmeKit models, so a change that the app cannot decode fails one side or the other.

The fixtures are literals: there is no regenerate switch, and a change to one is a contract
change for a reviewer to read. The checkout must hold contracts/: CI runs pytest from a
checkout; in Docker, mount it and set SCANME_REPO_ROOT, as for test_toolchain_pins.py. Without
it the test skips and says so, except under CI, where a missing directory fails.
"""

import difflib
import json
import os
import re
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest
from sqlalchemy import text

from app.config import settings
from app.core import enrichment_jobs
from app.core.email import get_email_provider
from app.database import SessionLocal
from tests.helpers import auth
from tests.test_auth_oidc import VERIFIER
from tests.test_extraction import _patch_storage, _run_worker, _use_stub

SERVER = Path(__file__).resolve().parents[1]
REPO = Path(os.environ.get("SCANME_REPO_ROOT") or SERVER.parent)  # as test_toolchain_pins
CONTRACTS = REPO / "contracts" / "api"
needs_repo = pytest.mark.skipif(
    os.environ.get("CI") != "true" and not CONTRACTS.is_dir(),
    reason=f"{CONTRACTS} is not mounted (set SCANME_REPO_ROOT)",
)

# Every ID in a fixture. Server-made IDs are mapped to these by name; client-made IDs are sent
# as these values. A UUID in a response that is not registered fails the test.
IDS = {
    "owner": "00000000-0000-4000-8000-000000000001",
    "member": "00000000-0000-4000-8000-000000000002",
    "dev_user": "00000000-0000-4000-8000-000000000003",
    "auth_request": "00000000-0000-4000-8000-000000000011",
    "event": "00000000-0000-4000-8000-000000000021",
    "field": "00000000-0000-4000-8000-000000000031",
    "lead_manual": "00000000-0000-4000-8000-000000000041",
    "lead_lookup": "00000000-0000-4000-8000-000000000042",
    "lead_photo": "00000000-0000-4000-8000-000000000043",
    "client_manual": "00000000-0000-4000-8000-000000000051",
    "client_lookup": "00000000-0000-4000-8000-000000000052",
    "client_photo": "00000000-0000-4000-8000-000000000053",
    "client_expired": "00000000-0000-4000-8000-000000000054",
    "extraction_job": "00000000-0000-4000-8000-000000000061",
    "upload_photo": "00000000-0000-4000-8000-000000000071",
    "upload_expired": "00000000-0000-4000-8000-000000000072",
}
# Set by the server clock. The value is replaced, but its format (ISO 8601, with its offset
# written the same way) is part of the contract. The app's opt-in toggle sends no decision
# time, so the server stamps the consent decision too.
SERVER_CLOCK = {
    "created_at", "updated_at", "computed_at", "disabled_at", "finished_at", "synced_at",
    "consent_decided_at", "consent_recorded_at", "consent_timestamp", "decided_at",
    "recorded_at", "pipeline_updated_at", "marketo_last_attempt_at", "as_of",
}
SERVER_TIME = "2026-05-04T18:00:00"
TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(Z|[+-]\d{2}:\d{2})")
UUID_IN_TEXT = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
SECRETS = {"access_token": "access-token", "refresh_token": "refresh-token"}


class Normalizer:
    def __init__(self) -> None:
        self.ids = {value: value for value in IDS.values()}

    def register(self, name: str, value: str) -> str:
        assert value.lower() not in self.ids, f"{name}: {value} is already registered"
        self.ids[value.lower()] = IDS[name]
        return value

    def __call__(self, body, path: str = "$"):
        if isinstance(body, dict):
            return {key: self._field(key, value, f"{path}.{key}") for key, value in body.items()}
        if isinstance(body, list):
            return [self(value, f"{path}[{n}]") for n, value in enumerate(body)]
        if isinstance(body, str):
            return self._ids(body, path)
        return body

    def _field(self, key: str, value, path: str):
        if value is not None and key in SECRETS:
            assert isinstance(value, str) and value, f"{path}: not a token"
            return SECRETS[key]
        if value is not None and key in SERVER_CLOCK:
            match = TIMESTAMP.fullmatch(value) if isinstance(value, str) else None
            assert match, f"{path}: {value!r} is not an ISO 8601 timestamp with an offset"
            return SERVER_TIME + match.group(1)
        if key == "upload_url":
            # The signature changes every call; the query names show that it is presigned.
            url = urlsplit(value)
            names = "&".join(f"{name}=signed" for name, _ in parse_qsl(url.query))
            return self._ids(f"{url.scheme}://{url.netloc}{url.path}?{names}", path)
        return self(value, path)

    def _ids(self, value: str, path: str) -> str:
        def swap(match: re.Match) -> str:
            found = match.group(0).lower()
            assert found in self.ids, f"{path}: unregistered id {found} in {value!r}"
            return self.ids[found]

        return UUID_IN_TEXT.sub(swap, value)


async def _call(client, method: str, url: str, token: str | None = None, want: int = 200,
                **kwargs):
    headers = kwargs.pop("headers", {}) | (auth(token) if token else {})
    r = await client.request(method, url, headers=headers, **kwargs)
    assert r.status_code == want, f"{method} {url}: {r.status_code} {r.text}"
    return r.json()


async def _ingest(client, token, event_id, body, want=201):
    key = body["client_uuid"]
    return await _call(client, "POST", f"/v1/events/{event_id}/leads", token, want,
                       json=body, headers={"Idempotency-Key": key})


async def _my_id(client, token) -> str:
    return (await _call(client, "GET", "/v1/me", token))["id"]


async def _responses(client, monkeypatch) -> dict:
    """Every response ScanmeKit decodes, keyed by its fixture name, normalized."""
    monkeypatch.setattr(settings, "auth_dev_bypass", True)
    monkeypatch.setattr(settings, "s3_public_endpoint_url", "https://storage.example")
    monkeypatch.setattr(settings, "s3_bucket", "scanme-uploads")
    monkeypatch.setattr(settings, "enrichment_provider", "stub")
    monkeypatch.setattr(settings, "enrichment_daily_cap", 100)
    _use_stub(monkeypatch)
    _patch_storage(monkeypatch, b"not a script: the stub reads its canned card")
    norm = Normalizer()
    out = {}

    # The first account is the owner: email code sign-in.
    start = await _call(client, "POST", "/v1/auth/email/start",
                        json={"email": "owner@example.com"})
    norm.register("auth_request", start["auth_request_id"])
    out["auth_email_start"] = start
    code = get_email_provider().sent["owner@example.com"]
    owner = await _call(client, "POST", "/v1/auth/email/verify",
                        json={"auth_request_id": start["auth_request_id"], "code": code})
    out["auth_email_verify"] = owner
    token = owner["access_token"]
    norm.register("owner", await _my_id(client, token))
    out["auth_refresh"] = await _call(client, "POST", "/v1/auth/refresh",
                                      json={"refresh_token": owner["refresh_token"]})

    await _call(client, "PATCH", "/v1/company", token, json={
        "expected_revision": 0, "display_name": "Example Expo Team",
        "privacy_policy_url": "https://example.com/privacy", "support_email": "help@example.com",
        "default_timezone": "America/Los_Angeles",
    })
    out["company"] = await _call(client, "GET", "/v1/company", token)
    out["me"] = await _call(client, "GET", "/v1/me", token)
    out["auth_config"] = await _call(client, "GET", "/v1/auth/config")

    # A member through single sign-on (the fake identity provider), and one through the
    # developer sign-in.
    member = await _call(client, "POST", "/v1/auth/oidc",
                         json={"code": "good-code", "code_verifier": VERIFIER})
    out["auth_oidc"] = member
    member_token = member["access_token"]
    member_id = norm.register("member", await _my_id(client, member_token))
    dev = await _call(client, "POST", "/v1/auth/dev", json={"email": "dev.rep@example.com"})
    out["auth_dev"] = dev
    dev_id = norm.register("dev_user", await _my_id(client, dev["access_token"]))

    event = await _call(client, "POST", "/v1/events", token, 201, json={
        "name": "Example Expo 2026", "timezone": "America/Los_Angeles",
        "starts_at": "2026-05-04", "ends_at": "2026-05-06",
        "location": "Hall A, Example Convention Center",
        "description": "Booth 12, next to the lantern demo.", "campaign_name": "expo-2026",
    })
    norm.register("event", event["id"])
    out["event_create"] = event
    eid = event["id"]
    field = await _call(client, "POST", f"/v1/events/{eid}/custom-fields", token, 201, json={
        "key": "booth_zone", "label": "Booth zone", "field_type": "single_select",
        "options": ["A", "B"], "required": False,
    })
    norm.register("field", field["id"])
    out["custom_field_create"] = field
    out["event_patch"] = await _call(client, "PATCH", f"/v1/events/{eid}", token, json={
        "location": "Hall B, Example Convention Center", "auto_enrich": True,
    })
    out["events_list"] = await _call(client, "GET", "/v1/events", token)
    out["event_detail"] = await _call(client, "GET", f"/v1/events/{eid}", token)

    out["users_list"] = await _call(client, "GET", "/v1/users", token)
    out["user_patch"] = await _call(client, "PATCH", f"/v1/users/{member_id}", token,
                                    json={"role": "admin"})

    # A manual capture with every field, by the owner.
    manual = await _ingest(client, token, eid, {
        "client_uuid": IDS["client_manual"], "captured_at": "2026-05-04T10:15:00-07:00",
        "source_type": "manual", "email": "ada.quill@example.com", "first_name": "Ada",
        "last_name": "Quill", "company": "Quill & Wick", "job_title": "Chief Lantern Officer",
        "phone_raw": "+1 555 0100", "country": "Freedonia",
        "linkedin_url": "https://linkedin.example/in/ada-quill",
        "notes": "Asked about the lantern demo", "hot_flag": True, "opted_in": True,
        "custom_values": [{"field_id": field["id"], "key": "booth_zone", "value": "B"}],
    })
    norm.register("lead_manual", manual["id"])
    out["lead_create"] = manual

    # A capture with no email, by the member: the email lookup (stub provider) writes one.
    lookup = await _ingest(client, member_token, eid, {
        "client_uuid": IDS["client_lookup"], "captured_at": "2026-05-04T11:30:00-07:00",
        "source_type": "manual", "first_name": "Bram", "last_name": "Tollen",
        "company": "Tollen Maps",
    })
    norm.register("lead_lookup", lookup["id"])
    await enrichment_jobs.run_due()

    # A badge photo, by the owner: presigned upload, ingest, then the stub extraction.
    upload = await _call(client, "POST", "/v1/uploads", token, json={})
    norm.register("upload_photo", UUID_IN_TEXT.findall(upload["object_key"])[-1])
    out["upload_create"] = upload
    photo = await _ingest(client, token, eid, {
        "client_uuid": IDS["client_photo"], "captured_at": "2026-05-04T12:05:00-07:00",
        "source_type": "photo", "image_object_key": upload["object_key"],
    })
    norm.register("lead_photo", photo["id"])
    pid = photo["id"]
    poll = await _run_worker(client, token, pid, upload["object_key"])
    norm.register("extraction_job", poll["job_id"])
    out["lead_extraction"] = poll

    # The member corrects the owner's lead.
    mid = manual["id"]
    out["lead_patch"] = await _call(client, "PATCH", f"/v1/leads/{mid}", member_token,
                                    json={"notes": "Asked about the lantern demo, twice"})
    out["lead_get"] = await _call(client, "GET", f"/v1/leads/{mid}", token)
    out["leads_list"] = await _call(client, "GET", f"/v1/events/{eid}/leads", token)
    out["event_stats"] = await _call(client, "GET", f"/v1/events/{eid}/stats", token)
    out["my_stats"] = await _call(client, "GET", f"/v1/events/{eid}/stats/me", token)
    out["leaderboard"] = await _call(client, "GET", f"/v1/events/{eid}/leaderboard", token)
    out["export_json"] = await _call(client, "GET", f"/v1/events/{eid}/export?format=json",
                                     token)

    # The two error bodies the app tells apart: a photo whose upload expired, and a removed
    # account.
    expired = await _call(client, "POST", "/v1/uploads", token, json={})
    norm.register("upload_expired", UUID_IN_TEXT.findall(expired["object_key"])[-1])
    async with SessionLocal() as db:
        await db.execute(
            text("UPDATE capture_image SET detached_at = now() WHERE object_key = :key"),
            {"key": expired["object_key"]},
        )
        await db.commit()
    out["error_capture_image_expired"] = await _ingest(client, token, eid, {
        "client_uuid": IDS["client_expired"], "captured_at": "2026-05-04T12:30:00-07:00",
        "source_type": "photo", "image_object_key": expired["object_key"],
    }, want=422)
    await _call(client, "PATCH", f"/v1/users/{dev_id}", token, json={"disabled": True})
    out["error_account_disabled"] = await _call(client, "GET", "/v1/me", dev["access_token"],
                                                401)
    return {name: norm(body, name) for name, body in out.items()}


def _dump(body) -> str:
    return json.dumps(body, indent=2, ensure_ascii=False) + "\n"


@needs_repo
async def test_every_response_scanmekit_decodes_matches_its_fixture(client, idp, monkeypatch):
    assert CONTRACTS.is_dir(), f"{CONTRACTS} is missing: CI must run from a full checkout"
    built = await _responses(client, monkeypatch)
    files = {path.stem: path for path in CONTRACTS.glob("*.json")}
    assert sorted(files) == sorted(built), "contracts/api/ and the scenario name other responses"
    drift = []
    for name, body in built.items():
        want = files[name].read_text()
        if json.loads(want) != body:
            diff = difflib.unified_diff(
                want.splitlines(), _dump(body).splitlines(),
                f"contracts/api/{name}.json", "server response", lineterm="",
            )
            drift.append("\n".join(diff))
    assert not drift, "API contract changed:\n" + "\n\n".join(drift)


@needs_repo
def test_fixtures_use_fictional_data_only():
    assert CONTRACTS.is_dir(), f"{CONTRACTS} is missing: CI must run from a full checkout"
    for path in sorted(CONTRACTS.glob("*.json")):
        body = path.read_text()
        for email in re.findall(r"[\w.+-]+@([\w-]+(?:\.[\w-]+)*)", body):
            assert email == "example.com" or email.endswith(".example"), f"{path.name}: {email}"
        for host in re.findall(r"https?://([^/\"?:]+)", body):
            assert host.endswith(("example.com", ".example")), f"{path.name}: {host}"
