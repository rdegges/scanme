"""Local dev seed: an owner user + a demo event with a couple of custom fields.

Run with `make seed` (or `docker compose run --rm api uv run python -m app.seed`) so a fresh
`docker compose up` gives you an app that's immediately exercisable — capture, review, stats, and
the leaderboard all have something to show without hand-creating an event first.

It's idempotent (safe to re-run) and dev-only. Two things it deliberately does:

- **Ensures an `owner` user** for `SEED_EMAIL` (default ``demo@scanme.local``). The first user to
  sign in becomes owner automatically, but event/custom-field creation is owner/admin-gated — so a
  *second* teammate signs in as a `member` and lands on an empty screen with no way to create an
  event. Signing in as `SEED_EMAIL` (its OTP prints to the api logs in console mode — `make otp`)
  drops you straight into an owner session that already has an event.
- **Creates one active demo event** with custom fields, only if none exists.

Nothing here runs in production paths; it's invoked explicitly.
"""

import asyncio
import os
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.api.events import _join_code
from app.database import SessionLocal
from app.models import Event, EventCustomField, EventMembership, User

# NOTE: a real, RFC-valid domain — the OTP validator rejects reserved TLDs like `.local`, so a
# `demo@scanme.local` account could be seeded but never signed into. `.app` is a real TLD; sign-in
# works locally regardless of deliverability (dev uses console email + an open domain allowlist).
SEED_EMAIL = os.environ.get("SEED_EMAIL", "demo@scanme.app")
SEED_EVENT_NAME = os.environ.get("SEED_EVENT_NAME", "Demo Conference 2026")

# A realistic booth qualifier so the review screen + export have something to qualify on. Kept to a
# single single-select example on purpose: free-form conversation notes belong in the lead's
# built-in Notes field (every lead has one), so a "conversation summary" custom field duplicated it.
# Custom fields are per-event server-side config — self-hosters define whatever qualifiers they want
# via POST /v1/events/{id}/custom-fields; this is only the demo seed's starter set.
_CUSTOM_FIELDS = [
    {
        "key": "product_interest",
        "label": "Product interest",
        "field_type": "single_select",
        "options": ["Platform", "Integrations", "Pricing", "Support", "Not sure yet"],
        "sort_order": 0,
    },
]


async def seed() -> None:
    async with SessionLocal() as db, db.begin():
        # 1) Ensure an owner user for SEED_EMAIL (create, or promote an existing member).
        user = (
            await db.execute(select(User).where(User.email == SEED_EMAIL))
        ).scalar_one_or_none()
        if user is None:
            user = User(email=SEED_EMAIL, full_name="Demo Owner", role="owner")
            db.add(user)
            await db.flush()
            print(f"seed: created owner user {SEED_EMAIL}")
        elif user.role != "owner":
            user.role = "owner"
            print(f"seed: promoted {SEED_EMAIL} to owner")
        else:
            print(f"seed: owner user {SEED_EMAIL} already present")

        # 2) Create one active demo event if none exists.
        existing = (
            await db.execute(select(Event).where(Event.status == "active").limit(1))
        ).scalar_one_or_none()
        if existing is not None:
            print(f"seed: an active event already exists ({existing.name!r}); leaving it.")
            return

        starts = datetime.now(UTC) + timedelta(days=1)
        event = Event(
            name=SEED_EVENT_NAME,
            timezone="America/Los_Angeles",
            starts_at=starts,
            ends_at=starts + timedelta(days=2),
            location="Moscone Center, San Francisco",
            join_code=_join_code(),
            created_by=user.id,
        )
        db.add(event)
        await db.flush()
        db.add(EventMembership(event_id=event.id, user_id=user.id))
        for spec in _CUSTOM_FIELDS:
            db.add(EventCustomField(event_id=event.id, required=False, scope="lead", **spec))
        print(f"seed: created event {event.name!r} (join code {event.join_code}) "
              f"with {len(_CUSTOM_FIELDS)} custom fields")


if __name__ == "__main__":
    asyncio.run(seed())
    print("seed: done. Sign in as", SEED_EMAIL, "(the OTP is in the api log: `make otp`).")
