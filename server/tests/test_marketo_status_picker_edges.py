"""Edges of picking the member and hot-lead statuses from the channel (AI-4171, P13), beyond
tests/test_marketo_status_picker.py.

No test reaches Marketo: Check calls `StubMarketoClient.check()`. What a pass proves: status
names with quotes, markup, and non-ASCII text render escaped in the lists and save exactly as
Marketo names them; a saved member status that the cached channel hides stays chosen, and a
save of another field through the page keeps it and keeps the stored Check; a whitespace-only
edit of the hot status is not a retarget; a refused save and a conflict show the posted hot
status; `program_statuses` lists nothing for a program the current connection's cache does not
hold; and a lead row names the status sent in every wording that uses it.
"""

import json
from html.parser import HTMLParser

import pytest
from sqlalchemy import select

from app.config import settings
from app.core import marketo_assets, marketo_sync
from app.database import SessionLocal
from app.models import MarketoChannel
from app.worker import sweep_marketo_eligibility
from tests.test_marketo_hot_status import HOT
from tests.test_marketo_hot_status import stub as stub  # noqa: PLC0414 — reused fixture
from tests.test_marketo_status_picker import (
    SAME,
    _check,
    _get,
    _post,
    _save,
    _signed_in,
)
from tests.test_marketo_status_picker import portal_stub as portal_stub  # noqa: PLC0414
from tests.test_marketo_sync import PROGRAM, STATUS, _event, _lead, _owner, _sql
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture

QUOTED = 'Booth "VIP" <b>bold</b> & co'
UNICODE = "Café – Stand ☕ 展位"
UNLISTED = " (not in the channel’s list)"


class _Selects(HTMLParser):
    """Each select's options as (value, label, selected), with entities decoded the way a
    browser decodes them."""

    def __init__(self, html: str):
        super().__init__(convert_charrefs=True)
        self.selects: dict[str, list[tuple[str, str, bool]]] = {}
        self._select: str | None = None
        self._option: list | None = None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "select":
            self._select = attrs.get("name")
            self.selects[self._select] = []
        elif tag == "option" and self._select is not None:
            self._option = [attrs.get("value", ""), "", "selected" in attrs]

    def handle_data(self, data):
        if self._option is not None:
            self._option[1] += data

    def handle_endtag(self, tag):
        if tag == "option" and self._option is not None:
            self.selects[self._select].append(tuple(self._option))
            self._option = None
        elif tag == "select":
            self._select = None


def _chosen(page, name) -> tuple[str, str, bool]:
    [chosen] = [o for o in _Selects(page.text).selects[name] if o[2]]
    return chosen


async def _cache_statuses(statuses: list[dict]) -> None:
    await _sql(
        "UPDATE marketo_channel SET statuses = CAST(:s AS jsonb)", s=json.dumps(statuses)
    )


# --- hostile and non-ASCII names ----------------------------------------------------------- #


async def test_quoted_markup_and_unicode_names_render_escaped_and_save_exactly(
    browser, portal_stub
):
    owner, event_id = await _signed_in(browser, portal_stub.fingerprint, enabled=False)
    await _sql("UPDATE event SET marketo_program_id = :p, marketo_member_status = :m "
               "WHERE id = :id", id=event_id, p=PROGRAM, m=STATUS)
    await _check(portal_stub, owner, event_id)  # caches the program and its channel
    await _cache_statuses([
        {"name": STATUS, "step": 30, "success": False, "hidden": False},
        {"name": UNICODE, "step": 30, "success": True, "hidden": False},
        {"name": QUOTED, "step": 40, "success": False, "hidden": None},
    ])
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert "<b>bold</b>" not in page.text  # escaped, never markup
    hot = _Selects(page.text).selects["hot_member_status"]
    assert (UNICODE, f"{UNICODE} (step 30, success)", False) in hot
    assert (QUOTED, f"{QUOTED} (step 40)", False) in hot

    r = await _post(browser, event_id, page, member_status=UNICODE, hot_member_status=QUOTED)
    assert r.status_code == 303, r.text
    event = await _get(event_id)
    assert (event.marketo_member_status, event.marketo_hot_member_status) == (UNICODE, QUOTED)
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert _chosen(page, "member_status")[0] == UNICODE
    assert _chosen(page, "hot_member_status")[0] == QUOTED


# --- deviation (1): a saved status the list does not offer --------------------------------- #


async def test_a_hidden_saved_member_status_survives_a_save_of_another_field(
    browser, portal_stub
):
    """Marketo hid the member status after the Check. The page still shows it chosen, and a
    save that toggles only dry run (posting what the page shows) changes no status, is no
    retarget, and keeps the push on."""
    owner, event_id = await _signed_in(browser, portal_stub.fingerprint)
    await _check(portal_stub, owner, event_id)
    before = await _get(event_id)
    assert before.marketo_enabled and marketo_sync.check_current(before)
    await _cache_statuses([
        {"name": STATUS, "step": 30, "success": False, "hidden": True},
        {"name": HOT, "step": 30, "success": True, "hidden": False},
    ])
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert _chosen(page, "member_status") == (STATUS, f"{STATUS}{UNLISTED}", True)
    assert "Choose a status" not in page.text
    assert _chosen(page, "hot_member_status") == ("", "No hot-lead status", True)

    r = await _post(
        browser, event_id, page,
        member_status=_chosen(page, "member_status")[0],
        hot_member_status=_chosen(page, "hot_member_status")[0],
        dry_run="on", enabled="on",
    )
    assert r.status_code == 303, r.text
    after = await _get(event_id)
    assert (after.marketo_member_status, after.marketo_hot_member_status) == (STATUS, None)
    assert after.marketo_dry_run is True and after.marketo_enabled is True
    assert after.marketo_check_digest == before.marketo_check_digest
    assert marketo_sync.check_current(after)


async def test_a_whitespace_only_hot_status_edit_is_not_a_retarget(stub):
    owner = await _owner()
    event_id = await _event(owner, stub.fingerprint)
    await _save(owner, event_id, hot_member_status=HOT)
    await _check(stub, owner, event_id)
    await _save(owner, event_id, enabled=True)
    before = await _get(event_id)
    assert before.marketo_enabled
    await _save(owner, event_id, hot_member_status=f"  {HOT}\t")
    after = await _get(event_id)
    assert after.marketo_hot_member_status == HOT
    assert (after.marketo_enabled, after.marketo_check_digest) == (
        True, before.marketo_check_digest,
    )


# --- re-rendered forms keep what was posted ------------------------------------------------ #


async def test_a_refused_save_shows_the_posted_hot_status_chosen(browser, portal_stub):
    owner, event_id = await _signed_in(browser, portal_stub.fingerprint)
    await _check(portal_stub, owner, event_id)
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    r = await _post(browser, event_id, page, hot_member_status=STATUS)
    assert r.status_code == 422 and SAME in r.text
    assert _chosen(r, "hot_member_status")[0] == STATUS
    assert _chosen(r, "member_status")[0] == STATUS


async def test_a_conflict_flags_the_hot_status_a_colleague_saved(browser, portal_stub):
    owner, event_id = await _signed_in(browser, portal_stub.fingerprint)
    await _check(portal_stub, owner, event_id)
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    await _save(owner, event_id, hot_member_status=HOT)  # a colleague, first
    r = await _post(browser, event_id, page, hot_member_status="")
    assert r.status_code == 409, r.text
    assert f'<div class="differs"><dt>Hot-lead status</dt><dd>{HOT}</dd></div>' in r.text
    assert '<div class=""><dt>Member status</dt>' in r.text  # unchanged: not flagged
    assert (await _get(event_id)).marketo_hot_member_status == HOT


# --- program_statuses ---------------------------------------------------------------------- #


async def _cached(portal_stub) -> None:
    """A passing Check of program 1001, which fills the cache for the stub's connection."""
    owner = await _owner()
    event_id = await _event(owner, portal_stub.fingerprint)
    await _check(portal_stub, owner, event_id)


async def _statuses(program_id):
    async with SessionLocal() as db:
        return await marketo_assets.program_statuses(db, program_id)


async def test_program_statuses_maps_the_cache_in_marketo_order(portal_stub):
    await _cached(portal_stub)
    await _cache_statuses([
        {"name": "Later", "step": 60, "success": True, "hidden": False},
        {"name": "Earlier", "step": 10, "success": None, "hidden": None},
        {"name": "Gone", "step": 20, "success": False, "hidden": True},
        {"name": "Stepless", "step": None, "success": False, "hidden": False},
    ])
    assert [(s.name, s.step, s.success) for s in await _statuses(PROGRAM)] == [
        ("Later", 60, True), ("Earlier", 10, False), ("Stepless", None, False),
    ]
    await _cache_statuses([{"name": "Gone", "step": 20, "hidden": True}])
    assert await _statuses(PROGRAM) == []


@pytest.mark.parametrize("program_id", [None, 0, -1, 2**31, PROGRAM + 999])
async def test_program_statuses_is_none_for_a_program_the_cache_does_not_hold(
    portal_stub, program_id
):
    await _cached(portal_stub)
    assert await _statuses(program_id) is None


async def test_program_statuses_is_none_without_the_channel_or_the_connection(
    portal_stub, monkeypatch
):
    await _cached(portal_stub)
    assert await _statuses(PROGRAM)
    # Another Marketo connection: the old connection's cache is not shown.
    monkeypatch.setattr(settings, "marketo_client_id", "another-client")
    assert await _statuses(PROGRAM) is None
    monkeypatch.setattr(settings, "marketo_provider", "disabled")
    assert await _statuses(PROGRAM) is None
    monkeypatch.undo()
    monkeypatch.setattr(settings, "marketo_provider", "stub")
    monkeypatch.setattr(settings, "marketo_base_url", "https://mkto.example")
    monkeypatch.setattr(settings, "marketo_client_id", "scanme-status-tests")
    async with SessionLocal() as db, db.begin():
        for channel in (await db.execute(select(MarketoChannel))).scalars():
            await db.delete(channel)
    assert await _statuses(PROGRAM) is None


# --- lead rows ----------------------------------------------------------------------------- #


async def _rows(event_id, owner, *specs):
    leads = [await _lead(event_id, owner, email=f"row{i}@example.com") for i in range(len(specs))]
    await sweep_marketo_eligibility({})
    for lead_id, (upsert, membership, sent, mode) in zip(leads, specs, strict=True):
        await _sql(
            "UPDATE marketo_sync SET state = 'synced', phase = 'complete', sent_mode = :mode, "
            "upsert_outcome = :u, membership_outcome = :m, sent_member_status = :s, "
            "sent_program_id = :p, last_attempt_at = now() WHERE lead_id = :id",
            id=lead_id, u=upsert, m=membership, s=sent, p=PROGRAM, mode=mode,
        )


async def test_lead_rows_name_the_sent_status_in_every_wording(browser, portal_stub):
    owner, event_id = await _signed_in(browser, portal_stub.fingerprint)
    await _rows(
        event_id, owner,
        ("created", "applied", HOT, "live"),
        ("updated", "applied", None, "live"),  # synced before per-lead statuses
        ("updated", "applied", QUOTED, "dry_run"),
        ("updated", "already_at_or_past", None, "live"),
    )
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert f"Added to Marketo and to the program as {HOT}" in page.text
    assert "Updated in Marketo, added to the program<" in page.text
    assert (
        "Dry run, nothing sent. Before that: Updated in Marketo, added to the program as "
        "Booth &#34;VIP&#34; &lt;b&gt;bold&lt;/b&gt; &amp; co" in page.text
    )
    assert "<b>bold</b>" not in page.text
    assert "Updated in Marketo, already at this program status or further" in page.text


# --- the Check, with a hot status equal to the member status written around the save -------- #


async def test_check_does_not_repeat_the_equal_status_rule(stub):
    """The spec: the save refuses a hot status equal to the member status, and Check does not
    repeat the rule. A row written around the save (SQL) still checks."""
    owner = await _owner()
    event_id = await _event(owner, stub.fingerprint)
    await _sql("UPDATE event SET marketo_hot_member_status = :h, marketo_checked_at = NULL, "
               "marketo_check_digest = NULL, marketo_enabled = false WHERE id = :id",
               id=event_id, h=STATUS)
    await _check(stub, owner, event_id)
    assert marketo_sync.check_current(await _get(event_id))


async def test_a_listed_status_shows_the_step_the_cache_has_now(browser, portal_stub):
    owner, event_id = await _signed_in(browser, portal_stub.fingerprint)
    await _check(portal_stub, owner, event_id)
    await _cache_statuses([{"name": STATUS, "step": 35, "success": True}])
    page = await browser.get(f"/admin/events/{event_id}/marketo")
    assert _chosen(page, "member_status") == (STATUS, f"{STATUS} (step 35, success)", True)
