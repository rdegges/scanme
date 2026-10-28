"""Invariants of the Conference Notes cap (AI-4178), hammered over generated inputs, plus the
end-to-end pins the main suite leaves open: a record that the old size guard failed now syncs
cut at the default limit, a full request of cut records fits Marketo's request bounds, and the
event page asks for the custom values once however many rows it shows.

`test_conference_notes_cap.py` pins chosen examples; this file checks properties that must hold
for every input, so a refactor of `cap_conference_notes` cannot pass on the examples alone.
No test here reaches Marketo: pushes go to the stub.
"""

import json
import random
import time

import pytest
from sqlalchemy import event as sa_event

from app.config import settings
from app.core import marketo_sync
from app.core.export import NOTES_TRUNCATED, cap_conference_notes, conference_note_segments
from app.core.marketo import MAX_BATCH_BYTES, MAX_BATCH_RECORDS, chunk_records
from app.database import SessionLocal, engine
from app.models import Lead
from app.worker import sweep_marketo_eligibility
from tests.test_marketo_sync import _event, _lead, _owner, _row
from tests.test_marketo_worker import _assert_synced, _run

FIELD = "conferenceNotes"
HOT = "Hot lead: yes"
# 1-, 2-, 3- and 4-byte characters, a combining mark, a ZWJ, and the separator itself.
ALPHABET = ["a", "Z", " ", ";", "é", "ß", "会", "語", "\U0001f680", "\U0001f9d1", "́",
            "‍", "; "]


def _size(text: str) -> int:
    return len(text.encode())


def _text(rng: random.Random, n: int) -> str:
    return "".join(rng.choice(ALPHABET) for _ in range(n))


def _segments(rng: random.Random) -> list[str]:
    """A segment list shaped like `conference_note_segments` builds: optional notes first,
    optional LinkedIn and answers, optional hot flag last."""
    segments: list[str] = []
    if rng.random() < 0.8:
        segments.append("Notes: " + _text(rng, rng.choice([0, 1, 5, 40, 400, 3000])))
    if rng.random() < 0.5:
        segments.append("LinkedIn: https://www.linkedin.com/in/" + _text(rng, 8))
    for i in range(rng.choice([0, 0, 1, 3])):
        segments.append(f"q{i}: " + _text(rng, rng.choice([1, 10, 200, 2000])))
    if rng.random() < 0.5:
        segments.append(HOT)
    return segments


def _cases(count: int, seed: int):
    rng = random.Random(seed)
    for _ in range(count):
        segments = _segments(rng)
        whole = _size("; ".join(segments))
        limits = {1, 2, 3, 4, 7, 40, 60, 100, 300, 30000, max(whole - 1, 1), whole, whole + 1}
        limits.add(rng.randint(1, max(whole, 1)))
        for max_bytes in sorted(limits):
            yield segments, max_bytes


# --- properties of the cap ------------------------------------------------------------------- #


@pytest.mark.parametrize("seed", range(8))
def test_the_cap_never_exceeds_the_limit_and_always_yields_valid_whole_characters(seed):
    for segments, max_bytes in _cases(150, seed):
        out = cap_conference_notes(segments, max_bytes)
        encoded = out.encode()  # raises on a lone surrogate
        assert len(encoded) <= max_bytes, (segments, max_bytes)
        assert encoded.decode() == out and "�" not in out


@pytest.mark.parametrize("seed", range(8))
def test_text_that_fits_is_returned_byte_for_byte_and_text_that_does_not_is_marked(seed):
    marker_room = _size(NOTES_TRUNCATED)
    for segments, max_bytes in _cases(150, seed):
        joined = "; ".join(segments)
        out = cap_conference_notes(segments, max_bytes)
        if _size(joined) <= max_bytes:
            assert out == joined
        elif max_bytes > marker_room + (len(f"; {HOT}") if segments[-1:] == [HOT] else 0):
            # Room for the marker (and the hot flag): a cut value always says it was cut.
            assert NOTES_TRUNCATED in out, (segments, max_bytes)
        else:
            # Too small even for the marker: a bare prefix of the joined text.
            assert joined.startswith(out), (segments, max_bytes)


@pytest.mark.parametrize("seed", range(8))
def test_a_hot_lead_keeps_hot_lead_yes_whenever_the_marker_and_flag_fit(seed):
    floor = _size(f"{NOTES_TRUNCATED}; {HOT}")
    for segments, max_bytes in _cases(150, seed):
        if segments[-1:] != [HOT] or len(segments) < 2 or max_bytes <= floor:
            continue
        out = cap_conference_notes(segments, max_bytes)
        assert out.endswith(HOT), (segments, max_bytes)


@pytest.mark.parametrize("seed", range(8))
def test_when_the_notes_can_absorb_the_cut_only_the_notes_change(seed):
    for segments, max_bytes in _cases(150, seed):
        joined = "; ".join(segments)
        if _size(joined) <= max_bytes or not segments or not segments[0].startswith("Notes: "):
            continue
        rest = "".join(f"; {s}" for s in segments[1:])
        if max_bytes - _size(NOTES_TRUNCATED + rest) < len("Notes: "):
            continue  # the fallback path, covered by the main suite's examples
        out = cap_conference_notes(segments, max_bytes)
        assert out.endswith(NOTES_TRUNCATED + rest), (segments, max_bytes)
        cut = out[: len(out) - len(NOTES_TRUNCATED + rest)]
        assert cut.startswith("Notes: ") and segments[0].startswith(cut)
        # As long as fits: the next character of the notes would overflow the limit.
        assert _size(cut + segments[0][len(cut)]) + _size(NOTES_TRUNCATED + rest) > max_bytes


def test_the_cap_is_deterministic_so_the_payload_digest_is_stable():
    rng = random.Random(4178)
    for _ in range(200):
        segments = _segments(rng)
        max_bytes = rng.randint(1, 4000)
        assert cap_conference_notes(list(segments), max_bytes) == cap_conference_notes(
            list(segments), max_bytes
        )


def test_the_cap_does_not_mutate_its_input():
    segments = ["Notes: " + "x" * 500, "q: a", HOT]
    before = list(segments)
    cap_conference_notes(segments, 100)
    assert segments == before


@pytest.mark.parametrize("n", [1_000, 10_000, 100_000])
def test_the_cap_runs_in_one_pass_over_the_input(n):
    """A linear cap: a megabyte of notes is cut with a few encodes, not one per byte."""
    segments = ["Notes: " + "会" * n, HOT]
    start = time.perf_counter()
    for _ in range(20):
        cap_conference_notes(segments, 30000)
    assert time.perf_counter() - start < 2.0


# --- the payload, over real Lead rows -------------------------------------------------------- #


def test_payload_notes_for_any_lead_fit_the_limit(monkeypatch):
    monkeypatch.setattr(settings, "marketo_field_conference_notes", FIELD)
    rng = random.Random(52)
    for _ in range(300):
        max_bytes = rng.choice([1, 50, 120, 1000, 30000])
        monkeypatch.setattr(settings, "marketo_conference_notes_max_bytes", max_bytes)
        lead = Lead(
            email="a@example.com",
            notes=_text(rng, rng.choice([0, 10, 5000, 12000])),
            linkedin_url=rng.choice([None, "https://www.linkedin.com/in/x"]),
            hot_flag=rng.random() < 0.5,
        )
        custom = {f"q{i}": _text(rng, rng.choice([1, 300])) for i in range(rng.randint(0, 3))}
        payload = marketo_sync.marketo_payload(lead, custom)
        assert _size(payload.get(FIELD, "")) <= max_bytes
        whole = "; ".join(conference_note_segments(lead, custom))
        assert marketo_sync.notes_cut(lead, custom, payload) == (
            payload.get(FIELD, "") != whole
        )


# --- what reaches Marketo -------------------------------------------------------------------- #


@pytest.fixture
def stub(monkeypatch):
    from app.core.marketo import StubMarketoClient

    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    monkeypatch.setattr(settings, "marketo_client_id", "scanme-tests")
    monkeypatch.setattr(settings, "marketo_field_conference_notes", FIELD)
    return StubMarketoClient()


async def test_a_record_the_size_guard_used_to_fail_now_syncs_cut_at_the_default(stub):
    """Before the cap, a 950 KB note failed the lead with RECORD_TOO_LARGE. At the default
    limit the same lead now syncs, with at most 30000 bytes of notes and the hot flag."""
    assert settings.marketo_conference_notes_max_bytes == 30000
    owner = await _owner()
    event_id = await _event(owner, stub.fingerprint)
    big = await _lead(
        event_id, owner, email="big@example.com", notes="x" * (950 * 1024), hot_flag=True
    )
    await sweep_marketo_eligibility({})
    await _run(stub)
    _assert_synced(await _row(big))
    [person] = [p for p in stub.people.values() if p.get("email") == "big@example.com"]
    sent = person[FIELD]
    assert _size(sent) <= 30000 and sent.endswith(f"{NOTES_TRUNCATED}; {HOT}")


def test_a_full_request_of_cut_records_stays_within_the_request_bounds():
    """300 records whose notes sit at the cap, in the widest characters, still chunk into
    requests Marketo accepts, and none raises the size guard."""
    notes = cap_conference_notes(["Notes: " + "\U0001f680" * 20000, HOT], 30000)
    records = [
        {"email": f"lead{i}@example.com", "firstName": "Ada", FIELD: notes}
        for i in range(MAX_BATCH_RECORDS)
    ]
    chunks = chunk_records(records)
    assert sum(len(c) for c in chunks) == MAX_BATCH_RECORDS
    for chunk in chunks:
        assert len(chunk) <= MAX_BATCH_RECORDS
        encoded = json.dumps(chunk, separators=(",", ":"), ensure_ascii=False).encode()
        assert len(encoded) <= MAX_BATCH_BYTES


# --- the event page -------------------------------------------------------------------------- #


async def test_the_event_page_label_reads_custom_values_in_one_query_for_many_leads(stub):
    """`leads_with_notes_cut` runs on every event-page load over up to ROWS_SHOWN leads: one
    query for their custom values, not one per lead."""
    owner = await _owner()
    event_id = await _event(owner, stub.fingerprint)
    ids = [
        await _lead(
            event_id, owner, email=f"l{i}@example.com", notes="n" * (40000 if i % 2 else 10)
        )
        for i in range(30)
    ]
    statements: list[str] = []

    def count(conn, cursor, statement, *args):
        statements.append(statement)

    async with SessionLocal() as db:
        leads = [await db.get(Lead, i) for i in ids]
        sa_event.listen(engine.sync_engine, "before_cursor_execute", count)
        try:
            cut = await marketo_sync.leads_with_notes_cut(db, leads)
        finally:
            sa_event.remove(engine.sync_engine, "before_cursor_execute", count)
    assert cut == {ids[i] for i in range(30) if i % 2}
    assert len(statements) == 1, statements  # the custom values, once
