"""Stats + leaderboard read layer (M2, BUILD_PLAN §6.7).

Stats are a pure read over leads — no separate store. Everything here is a SQLAlchemy 2.0
aggregate; the worker/API own writes. The design invariant from the build plan: the
per-teammate rollup is the *single source of truth* that both `/stats` (`by_teammate`) and
`/leaderboard` project, and the four-term score expression (`_score_expr`) is defined once
so the two surfaces can never drift. Every query filters `dedup_state='primary'` so a
deduped second capture of the same person is counted once (BUILD_PLAN §6.7).
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import (
    Text,
    and_,
    any_,
    case,
    cast,
    exists,
    func,
    literal,
    literal_column,
    or_,
    select,
    tuple_,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.security import now as _now
from app.core.users import display_name
from app.models import CONSENT_BASES, Event, EventCustomField, Lead, LeadCustomValue, User
from app.schemas import (
    DashboardBucket,
    DashboardCompany,
    DashboardConsent,
    DashboardDay,
    DashboardDays,
    DashboardHotLead,
    DashboardQuestion,
    DashboardRep,
    EventDashboard,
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
    return exists().where(LeadCustomValue.lead_id == Lead.id, _meaningful(LeadCustomValue.value))


def _meaningful(v):
    """The answered-or-not test shared by the score and the dashboard's `unanswered` bucket."""
    jtype = func.jsonb_typeof(v)
    # A string scalar's JSONB text form is quoted (`" "` -> `" "`), so a value that is only
    # quotes-around-whitespace — literal (" ") or escaped (\n \t \r \f) — is empty; anything
    # with real content is not. (A pathological all-empty array/object isn't producible once
    # custom-field ids are validated against the event, so a non-empty container counts.)
    return or_(
        jtype.in_(["number", "boolean"]),  # 0 / false are deliberate answers
        and_(jtype == "string", cast(v, Text).op("!~")(r'^"(\s|\\[ntrf])*"$')),
        and_(jtype == "array", func.jsonb_array_length(v) > 0),
        and_(jtype == "object", cast(v, Text) != "{}"),
    )


def _score_expr(scorable_col, notes_col, hot_col, custom_col, w: Weights):
    """The canonical four-term score — the ONLY place it's written (BUILD_PLAN §6.7)."""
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
    # A phone with a wrong clock can sync any captured_at. Captures more than a day ahead are
    # never bucketed, so a local hour in year 10000 is never decoded; the totals still count
    # them.
    bucket = func.date_trunc("hour", func.timezone(event.timezone, Lead.captured_at))
    horizon = _now() + timedelta(days=1)
    rows = (
        await db.execute(
            select(bucket.label("hour"), func.count().label("count"))
            .where(*base, Lead.captured_at < horizon)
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

    # Primary board: score desc, notes break ties (the RANK() rule in docs/M2_STATS.md).
    most_leads = _competition_rank(rollup, key=lambda t: (-t.score, -t.leads_with_notes))
    # Best notes: highest note rate among reps with enough leads to qualify (docs/M2_STATS.md).
    # A rep with no notes never qualifies, so a 0% rate can't top the board when nobody else is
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


# --- event dashboard (portal spec DASH-1) ------------------------------------------------------ #

HOT_LEAD_LIMIT = 100
TOP_COMPANY_LIMIT = 10
# Question types with a distribution. Free text has no buckets worth counting, and its values
# are attendee prose that a summary file should not repeat.
DISTRIBUTED_TYPES = ("boolean", "single_select", "multi_select", "number")
_TRIM = " \t\n\r\f"
SNAPSHOT = "REPEATABLE READ"
# A numeric string: what a number question's text answer must look like to be a value.
_NUMBER = r"^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$"


async def begin_snapshot(db: AsyncSession) -> None:
    """Run `db`'s whole transaction in one REPEATABLE READ snapshot. Phones sync while admins
    read; under READ COMMITTED each dashboard statement would see a different set of leads, and
    the sections would stop adding up to `total_leads`. Call it before the transaction's first
    query: it fails closed when the transaction already started at another level."""
    conn = await db.connection(execution_options={"isolation_level": SNAPSHOT})
    if await conn.get_isolation_level() != SNAPSHOT:
        raise RuntimeError("the event dashboard needs a REPEATABLE READ transaction")


async def event_dashboard(db: AsyncSession, event: Event, w: Weights) -> EventDashboard:
    """The admin overview of one event (DASH-1), in at most 9 statements whatever its size:
    `event_stats` (3), then review counts, hot leads, companies, consent, question definitions,
    and answer distributions (1 each). DASH-1's budget is 11; the other 2 are reserved for the
    consent-decision and Marketo sections. Day buckets cost nothing: they are summed from the
    event-local hourly buckets `event_stats` already returns. Every query keeps the
    primary-lead predicate so the stats indexes stay usable. The caller starts the transaction
    with `begin_snapshot`, so every section counts the same leads."""
    options = (await db.connection()).sync_connection.get_execution_options()
    if options.get("isolation_level") != SNAPSHOT:
        raise RuntimeError("event_dashboard must run inside begin_snapshot")
    base = (Lead.event_id == event.id, Lead.dedup_state == "primary")
    s = await event_stats(db, event, w)

    review = dict(
        (
            await db.execute(
                select(Lead.captured_by, func.count())
                .where(*base, Lead.needs_review.is_(True))
                .group_by(Lead.captured_by)
            )
        ).all()
    )

    hot = (
        await db.execute(
            select(
                Lead.id, Lead.first_name, Lead.last_name, Lead.email, Lead.company,
                Lead.job_title, Lead.captured_by, Lead.captured_at, User.full_name,
                User.email.label("rep_email"),
            )
            .join(User, User.id == Lead.captured_by)
            .where(*base, Lead.hot_flag)
            .order_by(Lead.captured_at.desc(), Lead.id.desc())
            .limit(HOT_LEAD_LIMIT)
        )
    ).all()

    # One company however its reps typed it: trimmed and lower-cased. The label is the
    # byte-wise smallest spelling so it does not depend on the database collation.
    trimmed = func.btrim(Lead.company)
    company_key = func.lower(trimmed)
    companies = (
        await db.execute(
            select(func.min(trimmed.collate("C")), func.count())
            .where(*base, trimmed != "")
            .group_by(company_key)
            .order_by(func.count().desc(), company_key.collate("C"))
            .limit(TOP_COMPANY_LIMIT)
        )
    ).all()

    consent = dict(
        (
            await db.execute(
                select(Lead.consent_basis, func.count()).where(*base).group_by(Lead.consent_basis)
            )
        ).all()
    )
    consent_order = [*CONSENT_BASES, *sorted(set(consent) - set(CONSENT_BASES))]

    fields = list(
        (
            await db.execute(
                select(EventCustomField)
                .where(
                    EventCustomField.event_id == event.id,
                    EventCustomField.scope == "lead",
                    EventCustomField.deleted_at.is_(None),
                    EventCustomField.field_type.in_(DISTRIBUTED_TYPES),
                )
                .order_by(EventCustomField.sort_order.asc(), EventCustomField.key.asc())
            )
        ).scalars()
    )
    counts, answered = (
        await _answer_counts(db, event, [f.id for f in fields]) if fields else ({}, {})
    )

    return EventDashboard(
        event_id=event.id,
        total_leads=s.total_leads,
        unique_reps=s.unique_reps,
        hot_leads=s.hot_leads,
        leads_with_notes=s.leads_with_notes,
        note_rate=s.note_rate,
        reps=[
            DashboardRep(**t.model_dump(), review_open=review.get(t.user_id, 0))
            for t in s.by_teammate
        ],
        days=_days(event, s),
        recent_hot_leads=[
            DashboardHotLead(
                lead_id=r.id, first_name=r.first_name, last_name=r.last_name, email=r.email,
                company=r.company, job_title=r.job_title, captured_by=r.captured_by,
                captured_by_name=display_name(r.full_name, r.rep_email),
                captured_at=r.captured_at,
            )
            for r in hot
        ],
        top_companies=[DashboardCompany(company=c, leads=n) for c, n in companies],
        consent=[DashboardConsent(consent_basis=b, leads=consent.get(b, 0)) for b in consent_order],
        questions=[
            _question(f, counts.get(f.id, {}), answered.get(f.id, 0), s.total_leads)
            for f in fields
        ],
        computed_at=_now(),
    )


def _days(event: Event, s: EventStats) -> DashboardDays:
    """Event-local calendar days from the event-local hourly buckets. A local hour always falls
    on one local date, so DST changes need no special case. An event without an end date runs
    through the last bucketed day, which is no later than tomorrow. `after_event` is the
    remainder of `total_leads`, so it also holds captures past the hourly horizon."""
    per_day = Counter()
    for b in s.leads_over_time:
        per_day[b.hour.date()] += b.count
    start = event.starts_at
    end = event.ends_at or max([start, *per_day])
    before = sum(n for d, n in per_day.items() if d < start)
    days = [
        DashboardDay(date=day, count=per_day.get(day, 0))
        for day in (start + timedelta(days=i) for i in range((end - start).days + 1))
    ]
    return DashboardDays(
        before_event=before,
        days=days,
        after_event=s.total_leads - before - sum(d.count for d in days),
    )


async def _answer_counts(
    db: AsyncSession, event: Event, field_ids: list[uuid.UUID]
) -> tuple[dict[uuid.UUID, dict[str | None, int]], dict[uuid.UUID, int]]:
    """Per question: leads per bucket (None = `other`), and leads with a meaningful answer.

    Both wire forms normalize to the same bucket: a JSON `true` and the string "TRUE" are Yes,
    `0` and "0" are the value "0". A multi-select is a JSON array or a comma-split string, and
    each option counts once per lead. A meaningful answer that names no current option (or has
    the wrong shape) is `other`, so `unanswered` = denominator - answered leads."""
    v = LeadCustomValue.value
    jtype = func.jsonb_typeof(v)
    multi = EventCustomField.field_type == "multi_select"
    root_text = v.op("#>>", return_type=Text)(literal_column("'{}'::text[]"))
    elements = case(
        (and_(multi, jtype == "array"), v),
        (and_(multi, jtype == "string"), func.to_jsonb(func.string_to_array(root_text, ","))),
        (and_(~multi, jtype.in_(["string", "number", "boolean"])), func.jsonb_build_array(v)),
        else_=cast(literal("[]"), JSONB),
    )
    elem = func.jsonb_array_elements_text(elements).table_valued("t").render_derived().lateral()
    t = func.btrim(elem.c.t, _TRIM)
    bucket = case(
        (
            EventCustomField.field_type == "boolean",
            case((func.lower(t) == "true", "Yes"), (func.lower(t) == "false", "No")),
        ),
        (
            EventCustomField.field_type == "number",
            case((or_(jtype == "number", and_(jtype == "string", t.op("~")(_NUMBER))), t)),
        ),
        else_=case((EventCustomField.options.has_key(t), t)),
    )
    # LEFT JOIN: a meaningful answer whose elements are all blank (",,") still yields one row,
    # with a NULL bucket, so it counts as answered and lands in `other`.
    answers = (
        select(
            LeadCustomValue.event_custom_field_id.label("field_id"),
            LeadCustomValue.lead_id.label("lead_id"),
            bucket.label("bucket"),
        )
        .distinct()
        .join(Lead, Lead.id == LeadCustomValue.lead_id)
        .join(EventCustomField, EventCustomField.id == LeadCustomValue.event_custom_field_id)
        .outerjoin(elem, t != "")
        .where(
            Lead.event_id == event.id,
            Lead.dedup_state == "primary",
            LeadCustomValue.event_custom_field_id
            == any_(literal(field_ids, type_=ARRAY(UUID(as_uuid=True)))),
            _meaningful(v),
        )
        .cte("answer")
    )
    a = answers.c
    rows = (
        await db.execute(
            select(
                a.field_id, a.bucket, func.grouping(a.bucket).label("is_total"),
                func.count(a.lead_id.distinct()),
            ).group_by(func.grouping_sets(tuple_(a.field_id, a.bucket), tuple_(a.field_id)))
        )
    ).all()
    counts: dict[uuid.UUID, dict[str | None, int]] = {}
    answered: dict[uuid.UUID, int] = {}
    for field_id, label, is_total, n in rows:
        if is_total:
            answered[field_id] = n
        else:
            counts.setdefault(field_id, {})[label] = n
    return counts, answered


def _question(
    field: EventCustomField, counts: dict[str | None, int], answered: int, denominator: int
) -> DashboardQuestion:
    if field.field_type == "number":
        observed = sorted(
            ((label, n) for label, n in counts.items() if label is not None),
            key=lambda item: (-item[1], item[0]),
        )
        buckets = [DashboardBucket(label=label, kind="value", leads=n) for label, n in observed]
    else:
        options = ["Yes", "No"] if field.field_type == "boolean" else list(field.options or [])
        buckets = [DashboardBucket(label=o, kind="option", leads=counts.get(o, 0)) for o in options]
    buckets.append(DashboardBucket(label="other", kind="other", leads=counts.get(None, 0)))
    buckets.append(
        DashboardBucket(label="unanswered", kind="unanswered", leads=denominator - answered)
    )
    return DashboardQuestion(
        field_id=field.id, key=field.key, label=field.label, field_type=field.field_type,
        denominator=denominator, buckets=buckets,
    )
