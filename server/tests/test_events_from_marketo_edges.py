"""New from Marketo (AI-4177, P16): the edges tests/test_events_from_marketo.py leaves open.

No test reaches Marketo (the `listed` fixture refuses to build a client). What a pass proves:
the pick page needs a portal session; its search treats LIKE wildcards as text, trims and caps
the query, and finds a program by id; a hostile or over-long program name is escaped on every
page and cut to the 200-character event name; a create the event rules refuse (no start date)
keeps the program on the re-rendered form, creates nothing, and saves once fixed; the program id
bounds refuse a prefill at 2**31; and a refusal by the unique index whose holder cannot be read
back says "another event" without a dead link.
"""

import re

import pytest
from sqlalchemy import func, select

from app.core import marketo_sync
from app.core.marketo import STUB_PROGRAM_NO_SFDC
from app.database import SessionLocal
from app.models import MarketoProgram
from tests.test_events_from_marketo import (
    DATES,
    MEETUP,
    _create,
    _create_links,
    _event_count,
    _events_with,
    _form,
)
from tests.test_events_from_marketo import listed as listed  # noqa: PLC0414 — fixture
from tests.test_events_from_marketo import no_client as no_client  # noqa: PLC0414 — fixture
from tests.test_marketo_controls import _settings
from tests.test_marketo_picker import _get, _named_event, _web_owner
from tests.test_marketo_picker import marketo_on as marketo_on  # noqa: PLC0414
from tests.test_web_auth import HiddenInputs, web_login
from tests.test_web_auth import browser as browser  # noqa: PLC0414 — reused fixture

HOSTILE_ID = 4300
# Quotes, markup, an ampersand, non-Latin text and an emoji, then padding past 200 characters.
HOSTILE = 'Q&A "Summit" <script>x</script> Zürich 東京 🎉 ' + "é" * 230


async def _add_listed(program_id: int, name: str) -> None:
    """A program the last complete refresh listed, as if Browse had sent it."""
    async with SessionLocal() as db, db.begin():
        connection = (await db.execute(select(MarketoProgram.connection_id))).scalars().first()
        db.add(
            MarketoProgram(
                connection_id=connection, program_id=program_id, name=name, type="Event",
                channel="Tradeshow", folder_id=9104, fetched_at=func.now(), listed_at=func.now(),
            )
        )


async def test_the_pick_page_needs_a_portal_session(browser, listed):
    r = await browser.get("/admin/events/new/marketo")
    assert r.status_code == 303 and r.headers["location"] == "/admin/auth/sign-in"


async def test_search_treats_wildcards_as_text_trims_caps_and_finds_by_id(browser, listed):
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/events/new/marketo", params={"q": "%"})
    assert page.status_code == 200 and _create_links(page) == []
    assert "No program without an event matches." in page.text
    # Every stub name has an underscore; a literal "_" matches them, not "any one character".
    assert _create_links(await browser.get("/admin/events/new/marketo", params={"q": "_"}))
    assert _create_links(
        await browser.get("/admin/events/new/marketo", params={"q": "  partner  "})
    ) == [STUB_PROGRAM_NO_SFDC]
    by_id = await browser.get("/admin/events/new/marketo", params={"q": str(STUB_PROGRAM_NO_SFDC)})
    assert _create_links(by_id) == [STUB_PROGRAM_NO_SFDC]
    long_q = await browser.get("/admin/events/new/marketo", params={"q": "partner" + "x" * 500})
    assert long_q.status_code == 200
    value = re.search(r'id="q" name="q"[^>]*value="([^"]*)"', long_q.text)[1]
    assert len(value) == 100

    # A program an event takes stops being found by its id.
    actor = await _web_owner()
    await _settings(actor, await _named_event(actor.id, listed, "Meetup"),
                    program_id=STUB_PROGRAM_NO_SFDC)
    by_id = await browser.get("/admin/events/new/marketo", params={"q": str(STUB_PROGRAM_NO_SFDC)})
    assert _create_links(by_id) == []


async def test_a_hostile_long_program_name_is_escaped_and_cut_to_the_event_name_limit(
    browser, listed
):
    await _add_listed(HOSTILE_ID, HOSTILE)
    await web_login(browser, "owner@example.com")
    page = await browser.get("/admin/events/new/marketo", params={"q": "Zürich 東京"})
    assert _create_links(page) == [HOSTILE_ID]
    assert "<script>x</script>" not in page.text and "&lt;script&gt;" in page.text

    form = await _form(browser, HOSTILE_ID)
    assert form.status_code == 200
    assert "<script>x</script>" not in form.text
    name = re.search(r'id="name" name="name"[^>]*value="([^"]*)"', form.text)[1]
    campaign = re.search(r'name="campaign_name" type="text" value="([^"]*)" readonly', form.text)
    assert campaign is not None, "the campaign is not read-only on the prefilled form"
    assert name == campaign[1]
    assert name.startswith("Q&amp;A &#34;Summit&#34; &lt;script&gt;") or name.startswith(
        "Q&amp;A &quot;Summit&quot; &lt;script&gt;"
    )

    # _create posts the name as the HTML has it; a browser sends the unescaped text.
    created = await _create(browser, form, name=HOSTILE[:200], campaign_name=HOSTILE[:200])
    assert created.status_code == 303, created.text
    [event_id] = await _events_with(HOSTILE_ID)
    event = await _get(event_id)
    assert event.name == HOSTILE[:200] and len(event.name) == 200
    assert event.campaign_name == HOSTILE[:200]


async def test_a_create_the_event_rules_refuse_keeps_the_program_and_creates_nothing(
    browser, listed
):
    await web_login(browser, "owner@example.com")
    form = await _form(browser, STUB_PROGRAM_NO_SFDC)
    before = await _event_count()
    refused = await _create(browser, form, starts_at="", campaign_name=MEETUP)
    assert refused.status_code == 422
    assert "Enter a start date." in refused.text
    assert HiddenInputs(refused.text).values["marketo_program_id"] == str(STUB_PROGRAM_NO_SFDC)
    assert f"{MEETUP} ({STUB_PROGRAM_NO_SFDC}) · Events" in refused.text
    assert f'name="campaign_name" type="text" value="{MEETUP}" readonly' in refused.text
    assert await _event_count() == before and await _events_with(STUB_PROGRAM_NO_SFDC) == []

    # The re-rendered form saves once the date is in, with its program.
    fixed = await _create(browser, refused, campaign_name=MEETUP, **DATES)
    assert fixed.status_code == 303, fixed.text
    assert fixed.headers["location"].endswith("/marketo?created=1")
    assert len(await _events_with(STUB_PROGRAM_NO_SFDC)) == 1


@pytest.mark.parametrize(
    ("raw", "status"), [("2147483647", 404), ("2147483648", 404), (" 4242 ", 200)]
)
async def test_the_prefill_program_id_bounds(browser, listed, raw, status):
    await web_login(browser, "owner@example.com")
    form = await browser.get("/admin/events/new", params={"program": raw})
    assert form.status_code == status


async def test_an_index_refusal_whose_holder_is_gone_says_another_event(
    browser, listed, monkeypatch
):
    """The read before the write and the read after the index refused both find no holder
    (it cleared its program in between): the page says "another event", with no event link."""
    await web_login(browser, "owner@example.com")
    form = await _form(browser, STUB_PROGRAM_NO_SFDC)
    actor = await _web_owner()
    other = await _named_event(actor.id, listed, "Holder")
    await _settings(actor, other, program_id=STUB_PROGRAM_NO_SFDC)

    async def nobody(db, program_id, *, other_than=None):
        return None

    monkeypatch.setattr(marketo_sync, "linked_event", nobody)
    before = await _event_count()
    refused = await _create(browser, form)
    assert refused.status_code == 409, refused.text
    assert f"Program {STUB_PROGRAM_NO_SFDC} is already linked to another event." in refused.text
    assert f'href="/admin/events/{other}"' not in refused.text
    assert 'href="/admin/events/None"' not in refused.text
    assert await _event_count() == before
    assert await _events_with(STUB_PROGRAM_NO_SFDC) == [other]
