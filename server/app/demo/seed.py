"""`make demo-seed`: fictional teammates, the demo event, and a lived-in backlog of leads.

Idempotent: teammates that exist are kept, and an existing active demo event is left exactly as
it is (no new leads). `fresh=True` archives the active demo event (never deletes it) and builds a
new one. Only the owner is ensured directly in the database, as `make seed` does; everything else
goes through the /v1 API.
"""

import random
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from app.database import SessionLocal
from app.demo import data
from app.demo.api import DemoAPI, DemoError
from app.seed import SEED_EMAIL, ensure_owner

# Deterministic client_uuids per event, so a backlog post retried by hand is a replay.
_BACKLOG_NS = uuid.UUID("6f1c2a52-3c1e-4c55-9d6b-2f3e7d4b9a10")


@dataclass
class SeedResult:
    event_id: str
    created_event: bool = False
    teammates_created: int = 0
    leads_created: int = 0
    archived: list[str] = field(default_factory=list)


async def find_demo_event(api: DemoAPI, token: str) -> dict | None:
    events = (await api.call("GET", "/v1/events?status=active", token)).json()
    matches = [e for e in events if e["name"] == data.EVENT_NAME]
    return max(matches, key=lambda e: e["created_at"]) if matches else None


async def ensure_teammates(api: DemoAPI, owner_token: str, out=print) -> int:
    created = 0
    for email, name, role in data.TEAMMATES:
        r = await api.call(
            "POST",
            "/v1/users",
            owner_token,
            json={"email": email, "full_name": name, "role": role},
            ok=(201, 409),
        )
        if r.status_code == 201:
            created += 1
            out(f"demo-seed: created teammate {name} <{email}> ({role})")
    if not created:
        out(f"demo-seed: all {len(data.TEAMMATES)} teammates already present")
    return created


def backlog_window(now: datetime) -> tuple[datetime, datetime]:
    """The earlier hours of today in the event's timezone: from 09:00 (or two hours back when
    seeding early) to five minutes ago, never before local midnight."""
    local = now.astimezone(ZoneInfo(data.EVENT_TIMEZONE))
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    end = local - timedelta(minutes=5)
    start = max(midnight, min(local.replace(hour=9, minute=0, second=0, microsecond=0),
                              end - timedelta(hours=2)))
    if end <= start:
        start, end = midnight, local
    return start, end


def answers(rng: random.Random, fields: dict[str, str], *, answer_timeline: bool = True) -> list:
    """Booth answers for one lead. `fields` maps question key -> field id."""
    values = []
    if rng.random() < 0.85:
        picks = rng.sample(data.PRODUCTS, rng.choice([1, 1, 2, 2, 3]))
        # The phone's multi-select encoding: selections joined with commas.
        values.append(("product_interest", ",".join(p for p in data.PRODUCTS if p in picks)))
    if answer_timeline:
        values.append(("buying_timeline", rng.choice(data.TIMELINES)))
    if rng.random() < 0.8:
        values.append(("decision_role", rng.choice(data.DECISION_ROLES)))
    if rng.random() < 0.75:
        values.append(("follow_up", rng.choice(data.FOLLOW_UPS)))
    return [{"field_id": fields[k], "key": k, "value": v} for k, v in values]


def fake_attendee(rng: random.Random, taken: set[str]) -> dict:
    """A fictional attendee whose email is not in `taken` (lowercased); adds it to `taken`.

    After 50 taken draws (a long run can use up the pool) the last draw gets a numbered
    address, so this always returns and never blocks the event loop."""
    for _ in range(50):
        first, last = rng.choice(data.FIRST_NAMES), rng.choice(data.LAST_NAMES)
        company, domain = rng.choice(data.COMPANIES)
        email = f"{first}.{last}@{domain}".lower()
        if email not in taken:
            break
    else:
        n = 2
        while (email := f"{first}.{last}{n}@{domain}".lower()) in taken:
            n += 1
    taken.add(email)
    return {
        "first_name": first,
        "last_name": last,
        "company": company,
        "job_title": rng.choice(data.TITLES),
        "email": email,
    }


async def create_event(api: DemoAPI, owner_token: str, now: datetime) -> tuple[dict, dict]:
    today = now.astimezone(ZoneInfo(data.EVENT_TIMEZONE)).date()
    event = (
        await api.call(
            "POST",
            "/v1/events",
            owner_token,
            json={
                "name": data.EVENT_NAME,
                "timezone": data.EVENT_TIMEZONE,
                "starts_at": today.isoformat(),
                "ends_at": (today + timedelta(days=1)).isoformat(),
                **data.EVENT,
            },
        )
    ).json()
    fields = {}
    for q in data.QUESTIONS:
        f = (
            await api.call("POST", f"/v1/events/{event['id']}/custom-fields", owner_token, json=q)
        ).json()
        fields[f["key"]] = f["id"]
    return event, fields


async def seed_backlog(
    api: DemoAPI,
    event_id: str,
    fields: dict[str, str],
    tokens: list[str],
    *,
    now: datetime,
    rng: random.Random,
) -> int:
    start, end = backlog_window(now)
    total = sum(data.BACKLOG_SHARES)
    span = (end - start).total_seconds()
    times = sorted(start + timedelta(seconds=rng.uniform(0, span)) for _ in range(total))
    owners = [i for i, n in enumerate(data.BACKLOG_SHARES) for _ in range(n)]
    rng.shuffle(owners)
    # A couple of leads need review: two skip the required timeline, one has no company.
    no_timeline = set(rng.sample(range(total), 2))
    no_company = rng.choice([i for i in range(total) if i not in no_timeline])
    taken: set[str] = set()
    created = 0
    for i, (captured_at, who) in enumerate(zip(times, owners, strict=True)):
        person = fake_attendee(rng, taken)
        if i == no_company:
            person["company"] = None
        body = {
            "client_uuid": str(uuid.uuid5(_BACKLOG_NS, f"{event_id}/{i}")),
            "captured_at": captured_at.astimezone(UTC).isoformat(),
            "source_type": "manual",
            **person,
            "hot_flag": rng.random() < 0.25,
            "notes": rng.choice(data.NOTES) if rng.random() < 0.65 else None,
            "custom_values": answers(rng, fields, answer_timeline=i not in no_timeline),
        }
        r = await api.create_lead(tokens[who], event_id, body)
        created += r.status_code == 201
    return created


async def check_complete(api: DemoAPI, owner_token: str, event_id: str) -> None:
    """Refuse to leave a half-built demo event (a seed that stopped partway) as it is."""
    detail = (await api.call("GET", f"/v1/events/{event_id}", owner_token)).json()
    leads = (await api.call("GET", f"/v1/events/{event_id}/leads", owner_token)).json()["leads"]
    total = sum(data.BACKLOG_SHARES)
    backlog = {str(uuid.uuid5(_BACKLOG_NS, f"{event_id}/{i}")) for i in range(total)}
    n = sum(str(lead["client_uuid"]) in backlog for lead in leads)
    keys = {f["key"] for f in detail["custom_fields"]}
    want = {q["key"] for q in data.QUESTIONS}
    if n < total or keys != want:
        raise DemoError(
            f"the demo event {event_id} is incomplete ({n}/{total} backlog leads, "
            f"{len(keys & want)}/{len(want)} questions); run `make demo-seed ARGS=--fresh`"
        )


async def seed_demo(
    api: DemoAPI,
    *,
    fresh: bool = False,
    now: datetime | None = None,
    rng: random.Random | None = None,
    out=print,
) -> SeedResult:
    now = now or datetime.now(UTC)
    rng = rng or random.Random()
    async with SessionLocal() as db, db.begin():
        await ensure_owner(db, label="demo-seed")
    owner_token = await api.sign_in(SEED_EMAIL)
    teammates_created = await ensure_teammates(api, owner_token, out)

    existing = await find_demo_event(api, owner_token)
    archived = []
    if existing is not None and not fresh:
        await check_complete(api, owner_token, existing["id"])
        out(
            f"demo-seed: {data.EVENT_NAME!r} already exists ({existing['id']}); leaving it as is. "
            "Pass --fresh to archive it and start a new one."
        )
        return SeedResult(existing["id"], teammates_created=teammates_created)
    if existing is not None:
        await api.call(
            "PATCH", f"/v1/events/{existing['id']}", owner_token, json={"status": "archived"}
        )
        archived.append(existing["id"])
        out(f"demo-seed: archived the previous demo event {existing['id']}")

    event, fields = await create_event(api, owner_token, now)
    out(f"demo-seed: created event {event['name']!r} ({event['id']}) with {len(fields)} questions")
    tokens = [await api.sign_in(email) for email, _, _ in data.TEAMMATES]
    created = await seed_backlog(api, event["id"], fields, tokens, now=now, rng=rng)
    if created != sum(data.BACKLOG_SHARES):
        raise DemoError(f"expected {sum(data.BACKLOG_SHARES)} new backlog leads, got {created}")
    out(f"demo-seed: captured {created} backlog leads across {len(tokens)} teammates")
    return SeedResult(
        event["id"],
        created_event=True,
        teammates_created=teammates_created,
        leads_created=created,
        archived=archived,
    )
