"""Conference Notes capped at a UTF-8 byte limit in the Marketo push (AI-4178).

The push cuts the notes to `MARKETO_CONFERENCE_NOTES_MAX_BYTES` (default 30000): the free-text
Notes segment first, so the short answers and `Hot lead: yes` after it survive whole, on a
codepoint boundary, with a marker. Text within the limit is sent byte for byte as before, so
no synced lead is pushed again. The CSV keeps the notes whole. "Notes cut to fit" is derived
from the payload and never stored. No test here reaches Marketo: pushes go to the stub.
"""

import uuid

import pytest

from app.config import Settings, settings
from app.core import export, marketo, marketo_sync
from app.core.export import NOTES_TRUNCATED, cap_conference_notes
from app.core.marketo import StubMarketoClient, chunk_records, connection_fingerprint
from app.database import SessionLocal
from app.models import Lead
from app.worker import sweep_marketo_backstop, sweep_marketo_eligibility
from tests.test_marketo_opt_in import _push, _sent
from tests.test_marketo_sync import _digest, _event, _lead, _owner, _row, _state, _synced
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture
from tests.test_web_marketo import _signed_in

FIELD = "conferenceNotes"
HOT = "Hot lead: yes"
ROCKET, KANJI = "\U0001f680", "会"  # 4 and 3 bytes of UTF-8
# The digest of the lead in `_golden_lead`, computed by the code before the cap existed.
GOLDEN_DIGEST = "c665f62f0f55f252ff1d187064c93242d2ee75bceea06bcb9f8977be80154205"


@pytest.fixture
def marketo_on(monkeypatch):
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    monkeypatch.setattr(settings, "marketo_client_id", "scanme-tests")
    monkeypatch.setattr(settings, "marketo_field_conference_notes", FIELD)
    return connection_fingerprint(settings)


def _size(text: str) -> int:
    return len(text.encode())


def _notes_part(out: str, rest: str) -> str:
    """The cut Notes segment of a capped value whose other segments are `rest`."""
    assert out.endswith(NOTES_TRUNCATED + rest), out[-200:]
    return out[: len(out) - len(NOTES_TRUNCATED + rest)]


# --- the cap itself -------------------------------------------------------------------------- #


def test_text_within_the_limit_is_returned_unchanged():
    segments = [f"Notes: {KANJI}{ROCKET} met at the booth", "booth_zone: B", HOT]
    joined = "; ".join(segments)
    assert cap_conference_notes(segments, _size(joined)) == joined
    assert cap_conference_notes(segments, 30000) == joined
    assert cap_conference_notes([], 1) == ""


@pytest.mark.parametrize("max_bytes", [*range(140, 400, 13), 30000])
def test_an_over_limit_note_fits_in_at_most_n_bytes(max_bytes):
    notes = "Notes: " + "lantern demo, twice. " * 2000  # about 42 KB
    rest = "; LinkedIn: https://www.linkedin.com/in/ada-example; booth_zone: B; " + HOT
    segments = [notes, *rest.removeprefix("; ").split("; ")]
    out = cap_conference_notes(segments, max_bytes)
    assert _size(out) <= max_bytes
    cut = _notes_part(out, rest)
    assert cut.startswith("Notes: ") and notes.startswith(cut)
    # The longest cut that fits: one more byte of notes would not.
    assert _size(cut) == max_bytes - _size(NOTES_TRUNCATED + rest)


@pytest.mark.parametrize("unit", [ROCKET, KANJI, f"a{ROCKET}{KANJI}"])
def test_a_multibyte_character_at_the_boundary_is_never_split(unit):
    notes = "Notes: " + unit * 400
    for max_bytes in range(60, 160):  # every byte offset inside the characters
        out = cap_conference_notes([notes, HOT], max_bytes)
        assert _size(out) <= max_bytes and "�" not in out
        cut = _notes_part(out, f"; {HOT}")
        assert notes.startswith(cut)
        # Whole characters only, and as many as fit.
        room = max_bytes - _size(f"{NOTES_TRUNCATED}; {HOT}")
        assert _size(cut) <= room < _size(notes[: len(cut) + 1])


def test_the_answers_and_the_hot_flag_stay_whole():
    answers = ["LinkedIn: https://www.linkedin.com/in/ada-example", "budget: Q3", "interest: wicks"]
    out = cap_conference_notes(["Notes: " + "x" * 5000, *answers, HOT], 300)
    assert _size(out) <= 300
    assert out.endswith(f"{NOTES_TRUNCATED}; " + "; ".join(answers) + f"; {HOT}")


def test_when_cutting_notes_cannot_make_room_the_text_is_cut_and_hot_lead_kept():
    # A long answer: dropping every note character still does not fit.
    for segments in (
        ["Notes: short", "essay: " + "y" * 2000, HOT],
        ["essay: " + "y" * 2000, HOT],  # no Notes segment at all
    ):
        out = cap_conference_notes(segments, 500)
        assert _size(out) <= 500
        assert out.endswith(f"{NOTES_TRUNCATED}; {HOT}")
        assert "; ".join(segments[:-1]).startswith(out.removesuffix(f"{NOTES_TRUNCATED}; {HOT}"))
    out = cap_conference_notes(["essay: " + "y" * 2000], 500)
    assert _size(out) <= 500 and out.endswith(NOTES_TRUNCATED)


@pytest.mark.parametrize(
    "segments",
    [
        ["Notes: " + ROCKET * 50, "booth_zone: B", HOT],
        ["Notes: " + KANJI * 50],
        ["essay: " + ROCKET * 50, HOT],
        [HOT],
    ],
)
def test_every_limit_down_to_one_byte_is_honoured(segments):
    for max_bytes in range(1, _size("; ".join(segments)) + 2):
        out = cap_conference_notes(segments, max_bytes)
        assert _size(out) <= max_bytes and "�" not in out


# --- the setting ----------------------------------------------------------------------------- #


def test_the_default_is_30000_bytes(monkeypatch):
    monkeypatch.delenv("MARKETO_CONFERENCE_NOTES_MAX_BYTES", raising=False)
    assert Settings(_env_file=None).marketo_conference_notes_max_bytes == 30000
    assert settings.marketo_conference_notes_max_bytes == 30000


def test_the_limit_is_read_from_its_environment_variable(monkeypatch):
    monkeypatch.setenv("MARKETO_CONFERENCE_NOTES_MAX_BYTES", "4000")
    assert Settings(_env_file=None).marketo_conference_notes_max_bytes == 4000


@pytest.mark.parametrize("value", [0, -1, 30001, 65535])
def test_a_limit_outside_1_to_30000_is_refused(value):
    with pytest.raises(ValueError, match="MARKETO_CONFERENCE_NOTES_MAX_BYTES must be at least 1"):
        Settings(_env_file=None, marketo_conference_notes_max_bytes=value)


@pytest.mark.parametrize("value", [1, 30000])
def test_the_bounds_themselves_are_allowed(value):
    s = Settings(_env_file=None, marketo_conference_notes_max_bytes=value)
    assert s.marketo_conference_notes_max_bytes == value


# --- the payload ----------------------------------------------------------------------------- #


def _golden_lead() -> Lead:
    return Lead(
        id=uuid.UUID(int=1), email="mei.tanaka@example.com", first_name="Mei",
        last_name="Tanaka", company="Kumo Labs", country="Japan",
        linkedin_url="https://www.linkedin.com/in/mei-example",
        notes=f"会場で話した {ROCKET} demo", hot_flag=True,
        consent_basis="consent", consent_method="attendee_screen", consent_decision="granted",
    )


@pytest.mark.parametrize("limit", ["default", "exact", "one_more"])
def test_the_payload_digest_is_byte_identical_under_the_limit(limit, monkeypatch):
    monkeypatch.setattr(settings, "marketo_field_conference_notes", FIELD)
    monkeypatch.setattr(settings, "marketo_field_list_upload_opt_in", "listUploadOptIn")
    lead, custom = _golden_lead(), {"booth_zone": "B"}
    whole = export.conference_notes(lead, custom)
    max_bytes = {"default": 30000, "exact": _size(whole), "one_more": _size(whole) + 1}[limit]
    monkeypatch.setattr(settings, "marketo_conference_notes_max_bytes", max_bytes)
    payload = marketo_sync.marketo_payload(lead, custom)
    assert payload[FIELD] == whole
    assert marketo_sync.payload_digest(payload) == GOLDEN_DIGEST
    assert not marketo_sync.notes_cut(lead, custom, payload)
    # One byte less and the digest moves: the golden value pins the uncut payload.
    monkeypatch.setattr(settings, "marketo_conference_notes_max_bytes", _size(whole) - 1)
    payload = marketo_sync.marketo_payload(lead, custom)
    assert marketo_sync.payload_digest(payload) != GOLDEN_DIGEST
    assert marketo_sync.notes_cut(lead, custom, payload)


async def test_an_over_30_kb_hot_lead_keeps_hot_lead_yes_and_the_csv_keeps_it_all(marketo_on):
    owner = await _owner()
    notes = (f"Wants the {KANJI} roadmap {ROCKET} " * 2000).strip()  # about 50 KB
    lead_id = await _lead(await _event(owner, marketo_on), owner, notes=notes, hot_flag=True)
    async with SessionLocal() as db:
        lead = await db.get(Lead, lead_id)
    custom = {"booth_zone": "B"}
    payload = marketo_sync.marketo_payload(lead, custom)
    assert _size(payload[FIELD]) <= 30000
    assert payload[FIELD].endswith(f"{NOTES_TRUNCATED}; booth_zone: B; {HOT}")
    assert marketo_sync.notes_cut(lead, custom, payload)
    chunk_records([payload])  # fits a Marketo request
    # The CSV is not capped (a non-goal): the whole notes, as before.
    assert export.csv_row(lead, custom, None)["Conference Notes"] == (
        f"Notes: {notes}; booth_zone: B; {HOT}"
    )


async def test_with_no_notes_field_nothing_is_cut(marketo_on, monkeypatch):
    monkeypatch.setattr(settings, "marketo_field_conference_notes", " ")
    owner = await _owner()
    lead_id = await _lead(await _event(owner, marketo_on), owner, notes="z" * 40000)
    async with SessionLocal() as db:
        lead = await db.get(Lead, lead_id)
        assert await marketo_sync.leads_with_notes_cut(db, [lead]) == set()
    payload = marketo_sync.marketo_payload(lead, {})
    assert FIELD not in payload and not marketo_sync.notes_cut(lead, {}, payload)


# --- what reaches Marketo -------------------------------------------------------------------- #


async def test_changing_the_limit_and_back_pushes_each_version_once(marketo_on, monkeypatch):
    """A -> B -> A: a lower limit cuts a synced lead's notes, so its payload changes and it is
    pushed once, cut; restoring the limit pushes the whole notes once more, then it rests."""
    owner = await _owner()
    notes = "Asked about pricing. " * 100  # about 2 KB
    lead_id = await _lead(await _event(owner, marketo_on), owner, notes=notes, hot_flag=True)
    await sweep_marketo_eligibility({})
    await _synced(lead_id, person=False)
    whole_digest = await _digest(lead_id)
    client = StubMarketoClient()
    sent = _sent(client)

    monkeypatch.setattr(settings, "marketo_conference_notes_max_bytes", 500)  # B
    await sweep_marketo_backstop({})
    assert await _state(lead_id) == ("queued", None)
    assert (await _push(client)).synced == 1
    assert len(sent) == 1 and _size(sent[0][FIELD]) <= 500
    assert sent[0][FIELD].endswith(f"{NOTES_TRUNCATED}; {HOT}")
    await sweep_marketo_backstop({})
    assert await _state(lead_id) == ("synced", None)
    assert (await _push(client)).claimed == 0

    monkeypatch.setattr(settings, "marketo_conference_notes_max_bytes", 30000)  # A again
    await sweep_marketo_backstop({})
    assert await _state(lead_id) == ("queued", None)
    assert (await _push(client)).synced == 1
    assert len(sent) == 2 and sent[1][FIELD] == f"Notes: {notes.strip()}; {HOT}"
    assert (await _row(lead_id)).sent_payload_digest == whole_digest
    await sweep_marketo_backstop({})
    assert await _state(lead_id) == ("synced", None)
    assert (await _push(client)).claimed == 0 and len(sent) == 2


# --- the portal ------------------------------------------------------------------------------ #


async def test_the_preview_and_the_lead_row_say_notes_cut_to_fit(
    browser, marketo_on, monkeypatch
):
    def no_client():
        raise AssertionError("the portal makes no Marketo call here")

    monkeypatch.setattr(marketo, "get_marketo_client", no_client)
    monkeypatch.setattr(settings, "marketo_conference_notes_max_bytes", 1000)
    owner, event_id = await _signed_in(browser, marketo_on)
    long = await _lead(event_id, owner, email="long@example.com", notes="w" * 5000)
    short = await _lead(event_id, owner, email="short@example.com", notes="Short note")
    await sweep_marketo_eligibility({})

    page = await browser.get(f"/admin/events/{event_id}/marketo/leads/{long}")
    assert page.status_code == 200
    assert "Notes cut to fit" in page.text and "1,000-byte limit" in page.text
    plain, technical = page.text.split("<summary>Technical details</summary>")
    assert NOTES_TRUNCATED in plain and "w" * 1000 not in plain
    page = await browser.get(f"/admin/events/{event_id}/marketo/leads/{short}")
    assert page.status_code == 200 and "Notes cut to fit" not in page.text

    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert page.status_code == 200
    rows = {
        email: chunk
        for chunk in page.text.split("<tr>")[2:]
        for email in ("long@example.com", "short@example.com")
        if email in chunk
    }
    assert "Notes cut to fit" in rows["long@example.com"]
    assert "Notes cut to fit" not in rows["short@example.com"]
    # Derived, never stored: raising the limit clears the label with no write.
    monkeypatch.setattr(settings, "marketo_conference_notes_max_bytes", 30000)
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert "Notes cut to fit" not in page.text
