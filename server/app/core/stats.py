"""Stats + leaderboard read layer (M2, §12/§13).

Stats are a pure read over leads — no separate store. Everything here is a SQLAlchemy 2.0
aggregate; the worker/API own writes. The design invariant from the build plan: the
per-teammate rollup is the *single source of truth* that both `/stats` (`by_teammate`) and
`/leaderboard` project, and the four-term score expression (`_score_expr`) is defined once
so the two surfaces can never drift. Every query filters `dedup_state='primary'` so a
deduped second capture of the same person is counted once (§13.4).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import Text, and_, cast, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.security import now as _now
from app.core.users import display_name
from app.models import Event, Lead, LeadCustomValue, User
from app.schemas import (
    EventStats,
    LeaderboardResponse,
    LeaderboardStanding,
    LeaderboardWeightsOut,
    LeadsOverTimeBucket,
    PersonalStats,
    TeammateStat,
)


@dataclass(frozen=True)
class Weights:
    scorable: int
    notes: int
    hot: int
    custom: int


def weights_from_settings() -> Weights:
    return Weights(
        scorable=settings.leaderboard_weight_scorable,
        notes=settings.leaderboard_weight_notes,
        hot=settings.leaderboard_weight_hot,
        custom=settings.leaderboard_weight_custom,
    )


def _notes_nonempty():
    # `~ '\S'` is true iff notes contains at least one non-whitespace char; null-safe, and a
    # whitespace-only note ("  ") doesn't count toward the notes score term (leaderboard integrity).
    return Lead.notes.op("~")(r"\S")


def _custom_filled():
    """Correlated EXISTS: the lead has ≥1 *meaningfully* filled custom value (JSONB-aware).

    Empty = null / whitespace-only string / empty array / empty object. A deliberate numeric 0
    or boolean false DOES count (the rep answered the qualifier). A multi_select clears to `[]`;
    nothing a typed client emits is an array/object of only-empty elements, so a non-empty
    container counts as filled.
    """
    v = LeadCustomValue.value
    jtype = func.jsonb_typeof(v)
    # A string scalar's JSONB text form is quoted (`" "` -> `" "`), so a value that is only
    # quotes-around-whitespace — literal (" ") or escaped (\n \t \r \f) — is empty; anything
    # with real content is not. (A pathological all-empty array/object isn't producible once
    # custom-field ids are validated against the event, so a non-empty container counts.)
    meaningful = or_(
        jtype.in_(["number", "boolean"]),  # 0 / false are deliberate answers
        and_(jtype == "string", cast(v, Text).op("!~")(r'^"(\s|\\[ntrf])*"$')),
        and_(jtype == "array", func.jsonb_array_length(v) > 0),
        and_(jtype == "object", cast(v, Text) != "{}"),
    )
    return exists().where(LeadCustomValue.lead_id == Lead.id, meaningful)


def _score_expr(scorable_col, notes_col, hot_col, custom_col, w: Weights):
    """The canonical four-term score — the ONLY place it's written (§12.3/§13/§18)."""
    return (
        w.scorable * scorable_col
        + w.notes * notes_col
        + w.hot * hot_col
        + w.custom * custom_col
    )


def _rollup_subquery(event_id: uuid.UUID):
    """Per-teammate counts of the four scoring inputs, keyed by captured_by (primary only)."""
    return (
        select(
            Lead.captured_by.label("user_id"),
            func.count().label("total_leads"),
            func.count().filter(Lead.scorable).label("scorable_leads"),
            func.count().filter(_notes_nonempty()).label("leads_with_notes"),
            func.count().filter(Lead.hot_flag).label("hot_leads"),
            func.count().filter(_custom_filled()).label("leads_with_custom_fields"),
        )
        .where(Lead.event_id == event_id, Lead.dedup_state == "primary")
        .group_by(Lead.captured_by)
        .subquery()
    )


def _note_rate(notes: int, total: int) -> float | None:
    return (notes / total) if total else None


def _teammate(row) -> TeammateStat:
    return TeammateStat(
        user_id=row.user_id,
        display_name=display_name(row.full_name, row.email),
        total_leads=row.total_leads,
        scorable_leads=row.scorable_leads,
        leads_with_notes=row.leads_with_notes,
        hot_leads=row.hot_leads,
        leads_with_custom_fields=row.leads_with_custom_fields,
        score=row.score,
        note_rate=_note_rate(row.leads_with_notes, row.total_leads),
    )


async def event_user_rollup(
    db: AsyncSession, event_id: uuid.UUID, w: Weights
) -> list[TeammateStat]:
    r = _rollup_subquery(event_id)
    score = _score_expr(
        r.c.scorable_leads, r.c.leads_with_notes, r.c.hot_leads, r.c.leads_with_custom_fields, w
    )
    q = (
        select(
            r.c.user_id,
            r.c.total_leads,
            r.c.scorable_leads,
            r.c.leads_with_notes,
            r.c.hot_leads,
            r.c.leads_with_custom_fields,
            score.label("score"),
            User.full_name,
            User.email,
        )
        .join(User, User.id == r.c.user_id)
        .order_by(score.desc(), r.c.leads_with_notes.desc())
    )
    return [_teammate(row) for row in (await db.execute(q)).all()]


async def event_stats(db: AsyncSession, event: Event, w: Weights) -> EventStats:
    base = (Lead.event_id == event.id, Lead.dedup_state == "primary")
    by_teammate = await event_user_rollup(db, event.id, w)

    agg = (
        await db.execute(
            select(
                func.count().label("total"),
                func.count().filter(Lead.hot_flag).label("hot"),
                func.count().filter(_notes_nonempty()).label("notes"),
            ).where(*base)
        )
    ).one()

    # Hourly buckets in the event's timezone (captured_at AT TIME ZONE event.tz), so an
    # offline batch lands in the local hour it was captured, not the reconnect spike.
    bucket = func.date_trunc("hour", func.timezone(event.timezone, Lead.captured_at))
    rows = (
        await db.execute(
            select(bucket.label("hour"), func.count().label("count"))
            .where(*base)
            .group_by(bucket)
            .order_by(bucket)
        )
    ).all()

    return EventStats(
        event_id=event.id,
        total_leads=agg.total,
        # Derive from the rollup so event totals and by_teammate can never disagree about
        # who counts as a rep (one source of truth, not a separate COUNT(DISTINCT)).
        unique_reps=len(by_teammate),
        hot_leads=agg.hot,
        leads_with_notes=agg.notes,
        note_rate=_note_rate(agg.notes, agg.total),
        leads_over_time=[LeadsOverTimeBucket(hour=h, count=c) for h, c in rows],
        by_teammate=by_teammate,
        computed_at=_now(),
    )


async def personal_stats(
    db: AsyncSession, event: Event, user_id: uuid.UUID, *, now: datetime | None = None
) -> PersonalStats:
    now = now or _now()
    # Event-local calendar day for "today", as an instant range so the timestamptz column
    # comparison stays correct and the boundary is the event's timezone, not the device's.
    local = now.astimezone(ZoneInfo(event.timezone))
    day_start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = day_start + timedelta(days=1)

    row = (
        await db.execute(
            select(
                func.count().label("leads"),
                func.count().filter(_notes_nonempty()).label("notes"),
                func.count().filter(Lead.hot_flag).label("hot"),
                func.count()
                .filter(and_(Lead.captured_at >= day_start, Lead.captured_at < day_end))
                .label("today"),
            ).where(
                Lead.event_id == event.id,
                Lead.dedup_state == "primary",
                Lead.captured_by == user_id,
            )
        )
    ).one()

    return PersonalStats(
        event_id=event.id,
        user_id=user_id,
        my_leads=row.leads,
        my_leads_today=row.today,
        my_notes=row.notes,
        my_hot_leads=row.hot,
        note_rate=_note_rate(row.notes, row.leads),
        computed_at=now,
    )


def _competition_rank(
    rows: list[TeammateStat], key: Callable[[TeammateStat], tuple]
) -> list[LeaderboardStanding]:
    """Rank with standard competition semantics (1,1,3): equal sort keys share a rank, and
    the next distinct key skips the consumed slots — matching SQL RANK() OVER."""
    ordered = sorted(rows, key=key)
    out: list[LeaderboardStanding] = []
    for i, t in enumerate(ordered):
        rank = out[-1].rank if i and key(t) == key(ordered[i - 1]) else i + 1
        out.append(LeaderboardStanding(rank=rank, **t.model_dump()))
    return out


async def leaderboard(
    db: AsyncSession,
    event: Event,
    w: Weights,
    *,
    caller_id: uuid.UUID | None = None,
    best_notes_min_leads: int | None = None,
) -> LeaderboardResponse:
    weights_out = LeaderboardWeightsOut(
        scorable=w.scorable, notes=w.notes, hot=w.hot, custom=w.custom
    )
    if not event.leaderboard_enabled:
        return LeaderboardResponse(
            event_id=event.id, enabled=False, weights=weights_out, my_rank=None,
            most_leads=[], best_notes=[], most_hot=[], computed_at=_now(),
        )

    rollup = await event_user_rollup(db, event.id, w)
    min_leads = (
        settings.leaderboard_best_notes_min_leads
        if best_notes_min_leads is None
        else best_notes_min_leads
    )

    # Primary board: score desc, notes break ties (matches the §13 RANK() expression).
    most_leads = _competition_rank(rollup, key=lambda t: (-t.score, -t.leads_with_notes))
    # Best notes: highest note rate among reps with enough leads to qualify (§13.2). A rep
    # with no notes never qualifies, so a 0% rate can't top the board when nobody else is
    # eligible; the board is empty instead.
    eligible = [t for t in rollup if t.total_leads >= min_leads and t.leads_with_notes > 0]
    best_notes = _competition_rank(
        eligible, key=lambda t: (-(t.note_rate or 0.0), -t.leads_with_notes)
    )
    # Most hot: a rep with no hot leads never ranks, so the board is empty when nobody has one.
    most_hot = _competition_rank(
        [t for t in rollup if t.hot_leads > 0], key=lambda t: (-t.hot_leads, -t.score)
    )

    my_rank = next((s.rank for s in most_leads if s.user_id == caller_id), None)
    return LeaderboardResponse(
        event_id=event.id,
        enabled=True,
        weights=weights_out,
        my_rank=my_rank,
        most_leads=most_leads,
        best_notes=best_notes,
        most_hot=most_hot,
        computed_at=_now(),
    )
