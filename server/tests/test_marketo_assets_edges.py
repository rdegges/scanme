"""Edges of the asset reads (T-ASSET, P9) that the PR's own tests leave open, offline.

Every request goes to httpx.MockTransport (the strict ledger, or the probe's FakeAssets behind
the probe's own hook). What a pass proves: the client never hands back an asset other than the
one asked for, the new 702 entry only quiets the asset reads, a date with a foreign offset is
not read as UTC, and the probe's guard and tree printer hold on hostile answers.
"""

import pickle
from datetime import UTC, datetime

import httpx
import pytest

from app.core import marketo as client_module
from app.core.marketo import MAX_ASSET_PAGE, MarketoError, StubMarketoClient
from tests.marketo_contract import (
    BROWSE_PROGRAMS,
    CHANNEL,
    DESCRIBE,
    FOLDERS,
    GET_CHANNEL,
    GET_PROGRAM,
    PROGRAM,
    TOKEN,
)
from tests.test_marketo_client import Ledger, build, failed, ok, token
from tests.test_marketo_client_assets import channel_entry, folder_entry, params, program_entry
from tests.test_marketo_live_readonly_guard import (
    BASE,
    PROBE_ENV,
    ROOT_FOLDER,
    FakeAssets,
    Sink,
    probe_client,
    probe_folder,
    probe_program,
    run_probe,
    script,
)


@pytest.fixture
def ledger():
    ledger = Ledger()
    yield ledger
    ledger.verify()


@pytest.fixture
async def client(ledger):
    live, _ = build(ledger)
    yield live
    await live.aclose()


# --- get_program answers for the id it was asked about ------------------------------------- #


async def test_get_program_never_returns_a_program_with_another_id(client, ledger):
    """REGRESSION (fixed in 97a6cc4). Marketo answering Get Program 1001 with program 999 is
    an answer the client does not understand (update_by_id treats the same mismatch as
    `malformed`). Whatever the fix (malformed, program_not_found), the caller must never
    receive program 999 keyed as 1001."""
    ledger.expect(TOKEN, token())
    ledger.expect(GET_PROGRAM, ok([program_entry(999)]), program_id=1001)
    try:
        info = await client.get_program(1001)
    except MarketoError:
        return
    assert info.id == 1001, f"asked for program 1001, got program {info.id}"


# --- 702 is quiet on the asset reads only --------------------------------------------------- #


async def test_a_702_after_a_token_refetch_is_still_an_empty_browse_page(client, ledger):
    ledger.expect(TOKEN, token("tok-1"))
    ledger.expect(BROWSE_PROGRAMS, failed("602", "Access token expired"))
    ledger.expect(TOKEN, token("tok-2"))
    ledger.expect(BROWSE_PROGRAMS, failed("702", "No data found"))
    assert await client.browse_programs() == []
    assert client.calls == ["token", "browse_programs", "token", "browse_programs"]


async def test_a_702_on_check_is_raised_not_swallowed(client, ledger):
    """The new code-table row must not turn Check's own reads into silent empties: a Check on
    a 702 still fails, once, without a retry."""
    ledger.expect(TOKEN, token())
    ledger.expect(PROGRAM, failed("702", "No data found"), program_id=1001)
    with pytest.raises(MarketoError) as raised:
        await client.check(1001, "Registered")
    assert raised.value.code == "702"
    assert (raised.value.kind, raised.value.retryable) == ("not_found", False)
    assert client.calls == ["token", "check"]


async def test_a_702_on_the_checks_channel_read_is_raised(client, ledger):
    ledger.expect(TOKEN, token())
    ledger.expect(PROGRAM, ok([program_entry(1001)]), program_id=1001)
    ledger.expect(CHANNEL, failed("702", "No data found"))
    with pytest.raises(MarketoError) as raised:
        await client.check(1001, "Registered")
    assert raised.value.code == "702"


def test_a_pickled_702_keeps_its_kind():
    """arq stores a failed job's exception; the new row must survive the round trip."""
    copy = pickle.loads(pickle.dumps(MarketoError("702")))
    assert (copy.code, copy.kind, copy.retryable) == ("702", "not_found", False)
    assert str(copy) == "Marketo 702: no data found for the search"


# --- updatedAt ------------------------------------------------------------------------------ #


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2015-05-21T22:45:13Z+0000", datetime(2015, 5, 21, 22, 45, 13, tzinfo=UTC)),
        ("2015-05-21T22:45:13Z+0100", None),  # a Z with another offset: not guessed as UTC
        ("2015-05-21", None),  # a date alone has no offset
        ("", None),
    ],
    ids=["adobe-example", "z-plus-other-offset", "date-only", "empty"],
)
async def test_updated_at_never_guesses_an_offset(client, ledger, value, expected):
    ledger.expect(TOKEN, token())
    ledger.expect(GET_PROGRAM, ok([program_entry(updatedAt=value)]), program_id=1001)
    assert (await client.get_program(1001)).updated_at == expected


# --- the probe's guard and output ----------------------------------------------------------- #


@pytest.mark.parametrize(
    "query",
    ["%5Fmethod=POST", "%5fmethod=POST", "x=1&%5Fmethod=DELETE"],
    ids=["upper-hex", "lower-hex", "second-param"],
)
async def test_the_probe_hook_refuses_a_percent_encoded_method_override(query):
    """REGRESSION (fixed in 97a6cc4). The hook refuses `_method` and `_METHOD` (the PR's own
    cases) because a GET with a method override is not a plain read. A server decodes
    `%5Fmethod` to the same parameter name, so the encoded form must be refused too."""
    fake = Sink()
    request = httpx.Request("GET", f"{BASE}/rest/asset/v1/programs.json?{query}")
    async with probe_client(fake) as http:
        with pytest.raises(script.ReadOnlyRefusal):
            await http.send(request)
    assert fake.requests == []


async def test_a_parent_loop_in_the_folder_answer_ends_and_passes(capsys):
    """The tree printer's `seen` guard: the root's parent is its own child. The run must end,
    print each folder once, and still pass (the answer is odd, not unsafe)."""
    folders = [
        probe_folder(ROOT_FOLDER, "Root", 9110),
        probe_folder(9110, "Child", ROOT_FOLDER),
        probe_folder(9111, "Grandchild", 9110),
    ]
    code, out, _ = await run_probe(capsys, fake=FakeAssets(folders=folders))
    assert code == 0, out
    tree = [line for line in out.splitlines() if "[" in line and "programs=" in line]
    assert tree == [
        "  Root [9104] programs=0",
        "    Child [9110] programs=0",
        "      Grandchild [9111] programs=0",
    ]


async def test_a_root_missing_from_the_answer_prints_its_children(capsys):
    folders = [probe_folder(9110, "2026-10", ROOT_FOLDER), probe_folder(9111, "2026-11", 9110)]
    code, out, _ = await run_probe(capsys, fake=FakeAssets(folders=folders))
    assert code == 0, out
    assert "  2026-10 [9110] programs=0" in out.splitlines()
    assert "    2026-11 [9111] programs=0" in out.splitlines()


async def test_a_channel_name_with_an_at_sign_fails_before_the_channel_read(capsys):
    env = {**PROBE_ENV, "MARKETO_PROBE_CHANNEL": "events@booth"}
    code, out, fake = await run_probe(capsys, env=env)
    assert code == 1
    assert "FAIL: Marketo unsupported_channel_name" in out
    assert fake.names() == ["token", "describe"]
    assert "events@booth" not in out


async def test_an_event_program_that_get_program_cannot_find_fails_the_probe(capsys):
    """Browse lists it, Get Program says nothing: the sample is not understood, so no PASS."""
    empty = httpx.Response(200, json={"requestId": "r#1", "success": True})
    code, out, fake = await run_probe(capsys, fake=FakeAssets(answers={"program": [empty]}))
    assert code == 1
    assert "PASS" not in out and fake.names()[-1] == "program"


@pytest.mark.parametrize(
    "base_url",
    [
        "http://123-ABC-456.mktorest.com",
        "https://user:pw@123-ABC-456.mktorest.com",
        "https://123-ABC-456.mktorest.com?x=1",
        "not a url",
    ],
)
async def test_a_base_url_the_guardrails_refuse_fails_the_probe_before_any_request(
    capsys, base_url
):
    code, out, fake = await run_probe(capsys, env={**PROBE_ENV, "MARKETO_BASE_URL": base_url})
    assert code == 1
    assert fake.requests == []
    assert "invalid:" in out and "PASS" not in out


# --- the folder page cap at its stated size ------------------------------------------------- #


async def test_a_tree_of_exactly_the_cap_is_read_not_refused(client, ledger, monkeypatch):
    """REGRESSION (fixed in 97a6cc4). marketo.py says "5000 folders and programs under one
    root; a tree past that is refused". A tree of exactly 5000 fills page 25; list_folders
    used to raise `malformed` without asking for the empty page 26 that ends it. Scaled to a
    cap of 2 pages: a tree of exactly 2 full pages, then an empty page, must come back whole."""
    monkeypatch.setattr(client_module, "_MAX_FOLDER_PAGES", 2)
    ledger.expect(TOKEN, token())
    for first in (1, 1 + MAX_ASSET_PAGE):
        page = [folder_entry(i, f"F{i}", 14) for i in range(first, first + MAX_ASSET_PAGE)]
        ledger.expect(FOLDERS, ok(page))
    ledger.expect(FOLDERS, ok(None, warnings=["No assets found for the given search criteria."]))
    try:
        folders = await client.list_folders(14, 10)
    except MarketoError as exc:
        ledger.pending.clear()  # the defect is the raise, not the unsent page
        pytest.fail(f"a tree of exactly the cap ({2 * MAX_ASSET_PAGE}) raised {exc.code}")
    assert len(folders) == 2 * MAX_ASSET_PAGE


# --- 702 on the reads that do not treat it as empty ------------------------------------------ #


async def test_a_702_on_describe_is_raised_not_read_as_no_fields(client, ledger):
    """Describe goes through _call, not _read: an empty field map would read as "every field
    missing", so a 702 there must stay an error."""
    ledger.expect(TOKEN, token())
    ledger.expect(DESCRIBE, failed("702", "No data found"))
    with pytest.raises(MarketoError) as raised:
        await client.describe_lead_fields()
    assert raised.value.code == "702"


async def test_a_702_on_the_first_folder_page_is_an_empty_tree(client, ledger):
    ledger.expect(TOKEN, token())
    ledger.expect(FOLDERS, failed("702", "No data found"))
    assert await client.list_folders(14, 2) == []
    assert client.calls == ["token", "list_folders"]


async def test_a_702_on_get_program_is_program_not_found(client, ledger):
    ledger.expect(TOKEN, token())
    ledger.expect(GET_PROGRAM, failed("702", "No data found"), program_id=1001)
    with pytest.raises(MarketoError) as raised:
        await client.get_program(1001)
    assert raised.value.code == "program_not_found"


# --- unicode and URL-significant characters in a channel name ------------------------------- #


@pytest.mark.parametrize(
    "name", ["Événements", "Events & Webinars", "Events #2026", "活动", "Events?x=1"]
)
async def test_a_channel_name_reaches_marketo_as_exactly_one_name_param(client, ledger, name):
    def respond(request):
        assert params(request) == {"Name": name}
        return ok([channel_entry(name)])

    ledger.expect(TOKEN, token())
    ledger.expect(GET_CHANNEL, respond)
    assert (await client.get_channel(name)).name == name


# --- the stub refuses what the live client refuses ------------------------------------------ #


@pytest.fixture
def stub(monkeypatch):
    monkeypatch.delenv("RENDER", raising=False)
    return StubMarketoClient()


async def test_the_stub_and_live_agree_an_unknown_root_is_an_empty_tree(stub):
    assert await stub.list_folders(2_147_483_647, 2) == []


@pytest.mark.parametrize(("root", "depth"), [(0, 2), (True, 2), (14, -1), (14, "2")])
async def test_the_stub_refuses_bad_folder_arguments_like_the_live_client(stub, root, depth):
    with pytest.raises(ValueError):
        await stub.list_folders(root, depth)
    assert stub.calls == []


@pytest.mark.parametrize("program_id", [0, -1, True, "1001", 1.5])
async def test_the_stub_refuses_a_bad_program_id_like_live(stub, program_id):
    """Adopted in 97a6cc4: live raises ValueError before sending, and so does the stub, so a
    caller built against the stub sees the same exception class in production. 1.5 is in the
    live client's own list of refused ids."""
    with pytest.raises(ValueError):
        await stub.get_program(program_id)
    assert stub.calls == []


@pytest.mark.parametrize("name", ["", "  ", None, "events@booth"])
async def test_the_stub_refuses_a_bad_channel_name_like_live(stub, name):
    """Adopted in 97a6cc4. Live: ValueError for a blank name, `unsupported_channel_name` for
    one the URL guard refuses; the stub now does the same, and sends nothing."""
    with pytest.raises((ValueError, MarketoError)) as raised:
        await stub.get_channel(name)
    if isinstance(raised.value, MarketoError):
        assert raised.value.code == "unsupported_channel_name"
    assert stub.calls == []


# --- re-gate (P9 rework): the probe's own Get Program and the hoisted override check -------- #


async def test_the_probe_sample_fails_on_an_answer_about_another_program(capsys):
    """The probe reads Get Program raw, past the client's new id check, so it carries its own.
    Browse lists 1001 and Get Program answers with 999: the sample is not understood, so the
    probe must not print 999's fields as 1001's, and must not PASS."""
    other = httpx.Response(
        200, json={"requestId": "r#1", "success": True, "result": [probe_program(999)]}
    )
    code, out, fake = await run_probe(capsys, fake=FakeAssets(answers={"program": [other]}))
    assert code == 1, out
    assert "FAIL: Marketo malformed" in out and "PASS" not in out
    assert "program 999" not in out and "program 1001 (Event)" not in out
    assert fake.names()[-1] == "program"  # it stopped at the first bad sample


@pytest.mark.parametrize(
    "request_",
    [
        httpx.Request("POST", f"{BASE}/identity/oauth/token?_method=GET"),
        httpx.Request("POST", f"{BASE}/identity/oauth/token?%5Fmethod=DELETE"),
        httpx.Request("GET", f"{BASE}/rest/asset/v1/folders.json?%5F%6D%45%54%48%4F%44=POST"),
        httpx.Request("GET", f"{BASE}/rest/asset/v1/folders.json?_method%5B%5D=POST"),
        httpx.Request("GET", f"{BASE}/rest/asset/v1/folders.json?_method[]=POST"),
        httpx.Request("GET", f"{BASE}/rest/asset/v1/program/1.json?a=1&_Method=DELETE"),
    ],
    ids=["token-plain", "token-encoded", "all-hex", "encoded-brackets", "brackets", "mixed-case"],
)
async def test_the_probe_hook_refuses_any_spelling_of_a_method_override(request_):
    """97a6cc4 moved the override check above the token branch, so the token POST is covered
    too, and the name is read decoded. Every spelling a server could decode to `_method` is
    refused before the transport sees it."""
    fake = Sink()
    async with probe_client(fake) as http:
        with pytest.raises(script.ReadOnlyRefusal):
            await http.send(request_)
    assert fake.requests == []


async def test_the_token_post_still_passes_the_probe_hook():
    """The hoisted check must not refuse the one POST the probe needs."""
    fake = Sink()
    async with probe_client(fake) as http:
        await http.send(httpx.Request("POST", f"{BASE}/identity/oauth/token", data={"a": "b"}))
    assert len(fake.requests) == 1


def _page(rows):
    return httpx.Response(200, json={"requestId": "r#1", "success": True, "result": rows})


async def test_a_program_listed_twice_by_browse_is_sampled_once(capsys):
    """DEFECT PROOF. Offset paging can list a program twice (one created between two pages
    shifts the next page by one). The sample then asks Get Program for the same id twice and
    prints "sfdcName on 2 of 3" for two distinct programs. A sample of N programs must be N
    distinct programs, whatever the fix (dedupe by id, or fail the run)."""
    newest = probe_program(1, day=28, sfdcName="Campaign")
    fillers = [probe_program(i, "Default", "Content", day=1) for i in range(2, MAX_ASSET_PAGE + 1)]
    older = probe_program(300, day=27)
    fake = FakeAssets(
        programs=[newest, *fillers, older],
        filtered=[],
        answers={"programs": [_page([newest, *fillers]), _page([newest, older])]},
    )
    code, out, _ = await run_probe(capsys, fake=fake)
    assert code == 0, out  # the run passes; only the sample is wrong
    sampled = [r.url.path.rsplit("/", 1)[1] for r in fake.requests if fake.name(r) == "program"]
    assert len(sampled) == len(set(sampled)), f"sampled {sampled}; output:\n{out}"
