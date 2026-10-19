"""`make demo-teammates`: fictional teammates keep capturing at the demo booth, live.

Each tick one random teammate either captures a lead (mostly a badge photo through the real
presigned-upload flow, so the worker's extraction runs; otherwise a manual entry) or follows up
on one of their own leads (marks it hot or adds a note). Badge photos are used once per event:
a reused badge would fold into its first capture as a duplicate and vanish from the lead list.
"""

import asyncio
import random
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from app.config import settings
from app.demo import data
from app.demo.api import DemoAPI, DemoError, new_client_uuid, put_upload
from app.demo.seed import answers, fake_attendee, find_demo_event
from app.seed import SEED_EMAIL

BADGES_DIR = Path(__file__).resolve().parent / "badges"
# A blip (an API restart, a slow extraction poll) skips one action; this many in a row stops.
MAX_FAILURES_IN_A_ROW = 5

Upload = Callable[[str, bytes, str], Awaitable[None]]

# A photo lead's client_uuid is derived from its event and badge, so a restarted simulator
# still knows which badges it spent while their extraction was pending or failed.
_BADGE_NS = uuid.UUID("0b6d3f4e-8a51-4f7c-b2e9-5c1d7a9e3f20")


def badge_client_uuid(event_id: str, file: str) -> str:
    return str(uuid.uuid5(_BADGE_NS, f"{event_id}/{file}"))


@dataclass
class Teammate:
    email: str
    name: str
    token: str
    user_id: str
    signed_in_at: float = 0.0


@dataclass
class Badge:
    file: str
    first: str
    last: str
    email: str | None

    @property
    def name(self) -> str:
        return f"{self.first} {self.last}"


class Simulator:
    def __init__(
        self,
        api: DemoAPI,
        event: dict,
        fields: dict[str, str],
        teammates: list[Teammate],
        leads: list[dict],
        *,
        rng: random.Random,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        upload: Upload = put_upload,
        photo_share: float = 0.7,
        no_email_share: float = 0.2,
        follow_up_share: float = 0.15,
        badges_dir: Path = BADGES_DIR,
        monotonic: Callable[[], float] = time.monotonic,
        out=print,
    ):
        self.api, self.event, self.fields, self.teammates = api, event, fields, teammates
        self.rng, self.clock, self.upload, self.out = rng, clock, upload, out
        self.photo_share, self.no_email_share = photo_share, no_email_share
        self.follow_up_share, self.badges_dir = follow_up_share, badges_dir
        self.monotonic = monotonic
        # Access tokens expire; sign in again at half their lifetime so a long run keeps going.
        self.renew_after = settings.access_token_ttl_seconds / 2
        for mate in teammates:
            mate.signed_in_at = monotonic()
        self.tz = ZoneInfo(event["timezone"])
        self.badges = [Badge(b[0], b[1], b[2], b[5]) for b in data.BADGES]
        self.leads = {lead["id"]: lead for lead in leads}
        self.taken = {lead["email"].lower() for lead in leads if lead["email"]}
        names = {(lead["first_name"], lead["last_name"]) for lead in leads}
        uuids = {str(lead["client_uuid"]) for lead in leads}
        self.used_badges = {
            b.file
            for b in self.badges
            if b.email in self.taken
            or (b.first, b.last) in names
            or badge_client_uuid(event["id"], b.file) in uuids
        }
        self.pending: dict[str, str] = {}  # photo lead id -> badge file, until extraction ends
        self.captured = 0
        self.badges_exhausted_said = False

    @classmethod
    async def connect(cls, api: DemoAPI, **kwargs) -> "Simulator":
        """Find the demo event, sign every teammate in, and load what is already captured."""
        owner_token = await api.sign_in(SEED_EMAIL)
        event = await find_demo_event(api, owner_token)
        if event is None:
            raise DemoError(f"no active {data.EVENT_NAME!r} event; run `make demo-seed` first")
        detail = (await api.call("GET", f"/v1/events/{event['id']}", owner_token)).json()
        fields = {f["key"]: f["id"] for f in detail["custom_fields"]}
        teammates = []
        for email, name, _ in data.TEAMMATES:
            token = await api.sign_in(email)
            me = (await api.call("GET", "/v1/me", token)).json()
            teammates.append(Teammate(email, name, token, me["id"]))
        leads = (await api.call("GET", f"/v1/events/{event['id']}/leads", owner_token)).json()
        return cls(api, detail, fields, teammates, leads["leads"], **kwargs)

    def say(self, who: str, message: str) -> None:
        stamp = self.clock().astimezone(self.tz).strftime("%H:%M:%S")
        self.out(f"[{stamp}] {who:<15} {message}")

    async def signed_in(self, mate: Teammate) -> Teammate:
        if self.monotonic() - mate.signed_in_at >= self.renew_after:
            mate.token = await self.api.sign_in(mate.email)
            mate.signed_in_at = self.monotonic()
        return mate

    async def tick(self) -> None:
        """One action by one random teammate."""
        mate = await self.signed_in(self.rng.choice(self.teammates))
        if self.rng.random() < self.follow_up_share and await self.follow_up(mate):
            return
        badge = self.pick_badge() if self.rng.random() < self.photo_share else None
        if badge is not None:
            await self.capture_photo(mate, badge)
        else:
            await self.capture_manual(mate)

    def pick_badge(self) -> Badge | None:
        free = [b for b in self.badges if b.file not in self.used_badges]
        if not free:
            if not self.badges_exhausted_said:
                self.badges_exhausted_said = True
                self.say("demo", "every demo badge is captured in this event; manual entries "
                         "from now on (`make demo-seed ARGS=--fresh` starts a new event)")
            return None
        want_email = self.rng.random() >= self.no_email_share
        pool = [b for b in free if (b.email is not None) == want_email] or free
        return self.rng.choice(pool)

    def _base_body(self) -> dict:
        return {
            "client_uuid": new_client_uuid(),
            "captured_at": self.clock().astimezone(UTC).isoformat(),
            "hot_flag": self.rng.random() < 0.2,
            "notes": self.rng.choice(data.NOTES) if self.rng.random() < 0.5 else None,
            "custom_values": answers(self.rng, self.fields),
        }

    async def capture_photo(self, mate: Teammate, badge: Badge) -> None:
        ticket = (
            await self.api.call(
                "POST", "/v1/uploads", mate.token, json={"content_type": "image/jpeg", "ext": "jpg"}
            )
        ).json()
        await self.upload(
            ticket["upload_url"], (self.badges_dir / badge.file).read_bytes(), "image/jpeg"
        )
        body = {
            **self._base_body(),
            "client_uuid": badge_client_uuid(self.event["id"], badge.file),
            "source_type": "photo",
            "image_object_key": ticket["object_key"],
        }
        lead = (await self.api.create_lead(mate.token, self.event["id"], body)).json()
        self.used_badges.add(badge.file)
        self.leads[lead["id"]] = lead
        self.pending[lead["id"]] = badge.file
        self.captured += 1
        email = "email on badge" if badge.email else "no email on badge"
        self.say(mate.name, f"photo  {badge.file} ({email}) -> lead {lead['id'][:8]}, extracting")

    async def capture_manual(self, mate: Teammate) -> None:
        person = fake_attendee(self.rng, self.taken)
        body = {**self._base_body(), "source_type": "manual", **person}
        lead = (await self.api.create_lead(mate.token, self.event["id"], body)).json()
        self.leads[lead["id"]] = lead
        self.captured += 1
        hot = ", hot" if lead["hot_flag"] else ""
        self.say(
            mate.name,
            f"manual {person['first_name']} {person['last_name']}, {person['company']}{hot} "
            f"-> lead {lead['id'][:8]}",
        )

    async def follow_up(self, mate: Teammate) -> bool:
        """Mark one of the teammate's leads hot, or add a note. False when nothing qualifies."""
        mine = [lead for lead in self.leads.values() if lead["captured_by"] == mate.user_id]
        options = [("hot", lead) for lead in mine if not lead["hot_flag"]]
        options += [("note", lead) for lead in mine if not lead["notes"]]
        if not options:
            return False
        kind, lead = self.rng.choice(options)
        change = {"hot_flag": True} if kind == "hot" else {"notes": self.rng.choice(data.NOTES)}
        r = await self.api.call(
            "PATCH", f"/v1/leads/{lead['id']}", mate.token, json=change, ok=(200, 404)
        )
        if r.status_code == 404:
            # Someone deleted it (the phone or the portal); capture instead.
            del self.leads[lead["id"]]
            return False
        updated = r.json()
        self.leads[lead["id"]] = updated
        who = " ".join(filter(None, [updated["first_name"], updated["last_name"]])) or "a lead"
        what = "marked hot" if kind == "hot" else "added a note to"
        self.say(mate.name, f"{what} {who} (lead {lead['id'][:8]})")
        return True

    async def report_extractions(self) -> None:
        """Print each photo lead whose extraction finished since the last check."""
        any_token = (await self.signed_in(self.teammates[0])).token
        for lead_id in list(self.pending):
            r = await self.api.call("GET", f"/v1/leads/{lead_id}", any_token, ok=(200, 404))
            if r.status_code == 404:
                del self.pending[lead_id]
                self.leads.pop(lead_id, None)
                self.say("extraction", f"lead {lead_id[:8]} was deleted before extraction ended")
                continue
            lead = r.json()
            if lead["extraction_state"] == "pending":
                continue
            del self.pending[lead_id]
            self.leads[lead_id] = lead
            who = " ".join(filter(None, [lead["first_name"], lead["last_name"]])) or "no name"
            review = ", needs review" if lead["needs_review"] else ""
            self.say(
                "extraction",
                f"{lead['extraction_state']}: lead {lead_id[:8]} -> {who}, "
                f"{lead['company'] or 'no company'}, {lead['email'] or 'no email'}{review}",
            )


async def run(sim: Simulator, *, interval: float = 20.0, duration: float | None = None) -> None:
    """Tick every ~`interval` seconds (with jitter) until `duration` passes or Ctrl-C."""
    deadline = None if duration is None else time.monotonic() + duration
    sim.say("demo", f"teammates capturing at {sim.event['name']!r}; Ctrl-C to stop")
    failures = 0
    try:
        while True:
            try:
                await sim.report_extractions()
                await sim.tick()
            except (DemoError, httpx.HTTPError) as exc:
                failures += 1
                sim.say("demo", f"error, skipping this action: {exc}")
                if failures >= MAX_FAILURES_IN_A_ROW:
                    raise
            else:
                failures = 0
            wait = interval * sim.rng.uniform(0.6, 1.4)
            if deadline is not None:
                wait = min(wait, deadline - time.monotonic())
                if wait <= 0:
                    break
            await asyncio.sleep(wait)
    finally:
        # A last look at in-flight extractions, so the closing lines are current.
        try:
            await sim.report_extractions()
        finally:
            sim.say(
                "demo",
                f"stopped after {sim.captured} new lead{'' if sim.captured == 1 else 's'}; "
                f"{len(sim.pending)} photo(s) still extracting",
            )
