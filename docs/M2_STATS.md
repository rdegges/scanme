# Stats and leaderboard

Read-only views over the leads already captured in M0/M1. No new write path, no separate
store: every number is a SQLAlchemy 2.0 aggregate (`app/core/stats.py`), exposed by three
endpoints (`app/api/stats.py`). Design: [BUILD_PLAN §6.7](BUILD_PLAN.md#67-stats-and-leaderboard).

## Endpoints

| Method | Path | Returns |
|---|---|---|
| `GET` | `/v1/events/{id}/stats` | Event totals + `leads_over_time` (event-local hourly) + `by_teammate` rollup |
| `GET` | `/v1/events/{id}/stats/me` | Personal stats for the caller (incl. `my_leads_today`, event-local) |
| `GET` | `/v1/events/{id}/leaderboard` | Ranked standings + `most_leads` / `best_notes` / `most_hot` categories + `my_rank` |

All require a bearer token; all return `404` for an unknown event.

## The score (one expression, two surfaces)

```
score = scorable_leads + 2·leads_with_notes + 3·hot_leads + 2·leads_with_custom_fields
```

Weights are config (`leaderboard_weight_*`, default 1/2/3/2). The expression lives in exactly
one place — `_score_expr` — projected by both `/stats` `by_teammate` and `/leaderboard`, so the
two can never drift. A lead counts toward `scorable_leads` via the
materialized `scorable` boolean (`email present OR name+company present`), never an email-only
gate, so an emailless name+company lead still scores.

## Correctness decisions

- **Single source of truth.** The per-teammate rollup CTE feeds both surfaces; `unique_reps` is
  `len(by_teammate)` (derived from the rollup) so event totals and the rollup can't disagree.
- **Event-local time.** `leads_over_time` buckets on `captured_at AT TIME ZONE event.timezone`;
  `my_leads_today` is the event-local calendar day (clock injectable for deterministic tests).
  Bucketing by `captured_at` (not receive time) keeps an offline batch in the hour it was captured.
- **Dedup before scoring.** Every query filters `dedup_state = 'primary'`; the `0002`
  composite indexes are partial on the same predicate.
- **`RANK()` semantics.** Ties share a rank and skip (1,1,3); notes break score ties.
- **Best Notes eligibility.** `best_notes` ranks by note rate, and the note count breaks ties.
  A rep qualifies only with at least `leaderboard_best_notes_min_leads` leads (default 3) and
  at least one lead with notes. A rep with 0 notes is never on this board. When no rep
  qualifies, `best_notes` is an empty list.
- **Most Hot eligibility.** `most_hot` ranks by hot-lead count, and the score breaks ties. A
  rep with 0 hot leads is never on this board. When no rep has a hot lead, `most_hot` is an
  empty list.
- **Custom-field credit is real.** `leads_with_custom_fields` counts a lead only if it has a
  non-empty JSONB value (null / empty / whitespace-only / escaped-whitespace strings, `[]`, `{}`
  don't count; a deliberate `0` / `false` does). Custom-value `field_id`s are validated against
  the event on ingest+patch, so a bogus field can't earn the term. Leaderboard inputs (notes, hot
  flag, custom values) are team-editable; scoring trusts the team.
- **Per-event toggle.** `event.leaderboard_enabled` (default on) gates `/leaderboard`; `/stats`
  is always on.

## Known limits

- **DST fall-back hour.** On a fall-back day the two real local 1 AM hours collapse into one
  `leads_over_time` bucket. This is inherent to local-wall-clock bucketing (what humans read on
  the chart) and acceptable for a booth app; not worth UTC-offset bucket identity in v1.
- **No membership/role gate on reads.** Any authenticated user reads any event's stats +
  leaderboard. This matches the existing `/events` and `/leads` read endpoints and the
  single-tenant shared-booth model. If event-scoped visibility is ever wanted, it's a
  cross-cutting change for all read endpoints, not part of this feature.

## Not built yet

Streaks, "Most Improved," and badges need day-over-day history v1 doesn't materialize.
The per-event lead goal / progress ring is a UI feature, not a stats computation.

## Tests

`server/tests/test_stats.py` — a hand-computed control set (event/personal/leaderboard numbers),
plus the scorable gate, dedup-primary filter, JSONB emptiness corners (incl. whitespace/escaped),
event-local hour buckets, event-local "today", best-notes min-leads and no-notes gates, the
most-hot no-hot-leads gate, tie/skip ranking, toggle-off, empty event, auth/404, and the
unknown-`field_id` integrity guard. Run:

```sh
cd server
make test
```
