"""The live client's asset reads over httpx.MockTransport (T-ASSET, P9).

The ledger of test_marketo_client.py checks every request against its row in
tests/marketo_contract.py; the bodies below follow the shapes of Adobe's examples. No test here
reaches the network. What a pass proves: the client sends the documented reads, stops paging
where it should, refuses answers it does not understand, and reports 603 as a permission error.
It does not prove that a real instance answers this way; `make marketo-live-probe` does that.
"""

import dataclasses
import json
from datetime import UTC, datetime

import httpx
import pytest

from app.core import marketo as client_module
from app.core import marketo_sync
from app.core.marketo import (
    MAX_ASSET_PAGE,
    ChannelInfo,
    ChannelStatus,
    FieldInfo,
    FolderInfo,
    MarketoError,
    ProgramInfo,
)
from tests import marketo_contract as contract
from tests.marketo_contract import (
    BROWSE_PROGRAMS,
    BROWSE_PROGRAMS_IN_FOLDER,
    DESCRIBE,
    FOLDERS,
    GET_CHANNEL,
    GET_PROGRAM,
    TOKEN,
)
from tests.test_marketo_client import SECRET, Ledger, build, failed, ok, token

NO_ASSETS = ["No assets found for the given search criteria."]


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


def program_entry(program_id: int = 1001, **override) -> dict:
    """A program as Adobe's Get Program example shows it, plus the Swagger's sfdc fields. An
    override of None drops the key."""
    entry = {
        "id": program_id,
        "name": f"Program {program_id}",
        "description": "",
        "createdAt": "2015-05-21T22:45:13Z+0000",
        "updatedAt": "2015-05-21T22:45:13Z+0000",
        "url": f"https://app.marketo.example/#PG{program_id}A1",
        "type": "Event",
        "channel": "Events",
        "folder": {"type": "Folder", "value": 1910, "folderName": "2026-10"},
        "status": "",
        "workspace": "Default",
        "sfdcId": "701000000000000AAA",
        "sfdcName": "Example Campaign",
    }
    entry.update(override)
    return {k: v for k, v in entry.items() if v is not None}


def folder_entry(
    node_id: int, name: str | None, parent: int | None, kind: str = "Folder", path: str = ""
):
    return {
        "name": name,
        "description": None,
        "folderId": {"id": node_id, "type": kind},
        "folderType": "Marketing Folder" if kind == "Folder" else "Marketing Program",
        "parent": {"id": parent, "type": "Folder"} if parent is not None else None,
        "path": path or f"/{name}",
        "isArchive": False,
        "isSystem": False,
        "workspace": "Default",
        "id": node_id,
    }


def channel_entry(name: str = "Events", statuses=None) -> dict:
    if statuses is None:
        statuses = [
            {"name": "Not in Program", "step": 0, "hidden": False, "success": False},
            {"name": "Visited Booth", "step": 50, "hidden": False, "success": True},
            {"name": "Visited Booth - Hot Lead", "step": 60, "hidden": False, "success": True},
            {"name": "Legacy", "step": 15, "hidden": True, "success": False},
        ]
    return {
        "id": 3, "name": name, "applicableProgramType": "event", "progressionStatuses": statuses
    }


def describe(rows) -> httpx.Response:
    return ok([{"name": "API Lead", "searchableFields": [], "fields": rows}])


def field_row(name, data_type="string", length=255, updateable=True) -> dict:
    row = {"name": name, "displayName": name, "dataType": data_type, "updateable": updateable,
           "crmManaged": False}
    if length is not None:
        row["length"] = length
    return row


def passing_describe() -> httpx.Response:
    """Describe with every field a push writes, as a Check needs them (P14)."""
    types = {"email": "email", "phone": "phone", "mobilePhone": "phone"}
    return describe(
        [field_row(name, types.get(name, "string")) for name in marketo_sync.written_fields()]
    )


def params(request: httpx.Request) -> dict[str, str]:
    return dict(request.url.params.multi_items())


async def raises(code: str, call) -> MarketoError:
    with pytest.raises(MarketoError) as raised:
        await call
    assert raised.value.code == code
    return raised.value


# --- the contract rows ----------------------------------------------------------------------- #


def test_the_asset_rows_are_cited_on_the_access_date():
    for row in (GET_PROGRAM, BROWSE_PROGRAMS, FOLDERS, GET_CHANNEL, DESCRIBE):
        assert row.checked == contract.CHECKED_ASSETS == "2026-10-27"
        assert row.method == "GET" and row.body is None and row.bearer
        assert any("developer.adobe.com/marketo-apis" in source for source in row.sources)
    assert contract.CODES["702"].checked == contract.CHECKED_ASSETS
    assert MAX_ASSET_PAGE == contract.MAX_ASSET_PAGE


def test_what_the_live_probe_settled_is_dated_and_not_claimed_as_adobes():
    for row in (GET_PROGRAM, BROWSE_PROGRAMS, BROWSE_PROGRAMS_IN_FOLDER, FOLDERS):
        assert row.observed_live and row.observed_on == contract.OBSERVED_LIVE_ASSETS
    assert contract.OBSERVED_LIVE_ASSETS == "2026-10-27"
    assert any("startDate" in item for item in GET_PROGRAM.observed_live)
    assert any("no sfdcId" in item for item in BROWSE_PROGRAMS.observed_live)
    # The folder filter is a live observation: no Adobe guide or reference page is cited for it.
    assert BROWSE_PROGRAMS_IN_FOLDER.sources == (contract.SWAGGER_ASSET,)
    assert any("directly" in item for item in BROWSE_PROGRAMS_IN_FOLDER.observed_live)
    assert "maxDepth" in FOLDERS.query_keys and contract.DEFAULT_FOLDER_DEPTH == 2


@pytest.mark.parametrize("observed", ["", "2026-10"])
def test_a_row_observed_on_another_day_needs_that_date(observed):
    row = dataclasses.replace(FOLDERS, observed_on=observed or "x")
    with pytest.raises(ImportError, match="observed_live"):
        contract.validate([row])


# --- get_program ----------------------------------------------------------------------------- #


async def test_get_program_reads_one_program_by_id(client, ledger):
    ledger.expect(TOKEN, token())
    ledger.expect(GET_PROGRAM, ok([program_entry(1001)]), program_id=1001)
    assert await client.get_program(1001) == ProgramInfo(
        id=1001,
        name="Program 1001",
        type="Event",
        channel="Events",
        status=None,  # "" in Adobe's example: only Email and Engagement programs have one
        workspace="Default",
        folder_id=1910,
        folder_type="Folder",
        url="https://app.marketo.example/#PG1001A1",
        sfdc_id="701000000000000AAA",
        sfdc_name="Example Campaign",
        updated_at=datetime(2015, 5, 21, 22, 45, 13, tzinfo=UTC),
    )
    assert client.calls == ["token", "get_program"]


@pytest.mark.parametrize(
    ("folder", "folder_id", "folder_type"),
    [
        ({"type": "Folder", "id": 77}, 77, "Folder"),  # the Swagger Folder definition
        ({"type": "Program", "value": 5}, 5, "Program"),
        ({"type": "FOLDER", "value": 9}, 9, "Folder"),
    ],
)
async def test_the_parent_folder_reads_either_documented_shape(
    client, ledger, folder, folder_id, folder_type
):
    ledger.expect(TOKEN, token())
    ledger.expect(GET_PROGRAM, ok([program_entry(folder=folder)]), program_id=1001)
    info = await client.get_program(1001)
    assert (info.folder_id, info.folder_type) == (folder_id, folder_type)


@pytest.mark.parametrize(
    "override",
    [
        {"sfdcId": None, "sfdcName": None},
        {"sfdcId": "", "sfdcName": ""},
        {"sfdcId": 7, "sfdcName": ["x"]},
    ],
    ids=["absent", "empty", "wrong-type"],
)
async def test_a_program_with_no_sfdc_link_has_none(client, ledger, override):
    ledger.expect(TOKEN, token())
    ledger.expect(GET_PROGRAM, ok([program_entry(**override)]), program_id=1001)
    info = await client.get_program(1001)
    assert (info.sfdc_id, info.sfdc_name) == (None, None)


@pytest.mark.parametrize(
    ("override", "attribute"),
    [
        ({"url": None}, "url"),
        ({"url": 5}, "url"),
        ({"workspace": None}, "workspace"),
        ({"status": None}, "status"),
        ({"updatedAt": None}, "updated_at"),
        ({"updatedAt": "yesterday"}, "updated_at"),
        ({"updatedAt": "2015-05-21T22:45:13"}, "updated_at"),  # no offset: not guessed
    ],
)
async def test_a_missing_or_unreadable_optional_field_is_none(client, ledger, override, attribute):
    ledger.expect(TOKEN, token())
    ledger.expect(GET_PROGRAM, ok([program_entry(**override)]), program_id=1001)
    assert getattr(await client.get_program(1001), attribute) is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-10-27T09:30:00Z", datetime(2026, 10, 27, 9, 30, tzinfo=UTC)),
        ("2026-10-27T09:30:00+0000", datetime(2026, 10, 27, 9, 30, tzinfo=UTC)),
        ("2026-10-27T03:30:00-06:00", datetime(2026, 10, 27, 9, 30, tzinfo=UTC)),
    ],
)
async def test_updated_at_reads_iso_forms_with_an_offset(client, ledger, value, expected):
    ledger.expect(TOKEN, token())
    ledger.expect(GET_PROGRAM, ok([program_entry(updatedAt=value)]), program_id=1001)
    assert (await client.get_program(1001)).updated_at == expected


@pytest.mark.parametrize(
    "response",
    [ok(None, warnings=NO_ASSETS), ok([]), failed("702", "No data found")],
    ids=["no-result", "empty-result", "702"],
)
async def test_an_unknown_program_is_program_not_found(client, ledger, response):
    ledger.expect(TOKEN, token())
    ledger.expect(GET_PROGRAM, response, program_id=1001)
    error = await raises("program_not_found", client.get_program(1001))
    assert not error.retryable


@pytest.mark.parametrize(
    "result",
    [
        "x",
        ["x"],
        [program_entry(id=None)],
        [program_entry(id="1001")],
        [program_entry(id=True)],
        [program_entry(name=None)],
        [program_entry(type="")],
        [program_entry(channel=None)],
        [program_entry(folder=None)],
        [program_entry(folder="1910")],
        [program_entry(folder={"type": "Folder"})],
        [program_entry(folder={"type": "Folder", "value": "1910"})],
        [program_entry(folder={"type": "Smart List", "value": 1910})],
    ],
)
async def test_a_program_that_is_not_understood_is_malformed(client, ledger, result):
    ledger.expect(TOKEN, token())
    ledger.expect(GET_PROGRAM, ok(result), program_id=1001)
    await raises("malformed", client.get_program(1001))


@pytest.mark.parametrize(
    "returned",
    [program_entry(999), program_entry(1001) | {"id": 10010}],
    ids=["another-program", "another-id"],
)
async def test_an_answer_about_another_program_is_malformed(client, ledger, returned):
    ledger.expect(TOKEN, token())
    ledger.expect(GET_PROGRAM, ok([returned]), program_id=1001)
    await raises("malformed", client.get_program(1001))


@pytest.mark.parametrize("program_id", [0, -1, True, "1001", 1.5])
async def test_get_program_refuses_a_bad_id_before_sending(client, program_id):
    with pytest.raises(ValueError, match="program_id"):
        await client.get_program(program_id)
    assert client.calls == []


# --- browse_programs ------------------------------------------------------------------------- #


async def test_browse_sends_offset_and_max_return_and_no_folder_filter(client, ledger):
    def respond(request):
        assert params(request) == {"offset": "400", "maxReturn": "50"}
        return ok([program_entry(1), program_entry(2, type="Email", status="unlocked")])

    ledger.expect(TOKEN, token())
    ledger.expect(BROWSE_PROGRAMS, respond)
    page = await client.browse_programs(400, 50)
    assert [(p.id, p.type, p.status) for p in page] == [
        (1, "Event", None),
        (2, "Email", "unlocked"),
    ]
    assert client.calls == ["token", "browse_programs"]


async def test_browse_in_a_folder_sends_the_folder_filter(client, ledger):
    def respond(request):
        assert params(request) == {
            "offset": "0", "maxReturn": "200", "filterType": "folderId", "filterValues": "39382"
        }
        entry = program_entry(5, folder={"type": "Folder", "value": 39382}, sfdcId=None,
                              sfdcName=None)
        return ok([entry])

    ledger.expect(TOKEN, token())
    ledger.expect(BROWSE_PROGRAMS_IN_FOLDER, respond)
    (program,) = await client.browse_programs(folder_id=39382)
    assert (program.folder_id, program.sfdc_id, program.sfdc_name) == (39382, None, None)


@pytest.mark.parametrize("folder_id", [0, -4, True, "39382"])
async def test_browse_refuses_a_bad_folder_id_before_sending(client, folder_id):
    with pytest.raises(ValueError, match="folder_id"):
        await client.browse_programs(folder_id=folder_id)
    assert client.calls == []


async def test_browse_defaults_to_the_first_full_page(client, ledger):
    def respond(request):
        assert params(request) == {"offset": "0", "maxReturn": "200"}
        return ok([])

    ledger.expect(TOKEN, token())
    ledger.expect(BROWSE_PROGRAMS, respond)
    assert await client.browse_programs() == []


async def test_a_caller_paging_through_browse_stops_at_the_short_page(client, ledger):
    """Each page is one call; a page shorter than max_return is the last, so the caller (the
    program cache) knows where to stop and where to resume."""
    offsets = []

    def page(first, count):
        def respond(request):
            offsets.append(params(request)["offset"])
            return ok([program_entry(i) for i in range(first, first + count)])

        return respond

    ledger.expect(TOKEN, token())
    for first, count in ((1, 200), (201, 200), (401, 37)):
        ledger.expect(BROWSE_PROGRAMS, page(first, count))
    seen, offset = [], 0
    while True:
        batch = await client.browse_programs(offset, MAX_ASSET_PAGE)
        seen += batch
        if len(batch) < MAX_ASSET_PAGE:
            break
        offset += len(batch)
    assert len(seen) == 437 and len({p.id for p in seen}) == 437
    assert offsets == ["0", "200", "400"]
    assert client.calls == ["token"] + ["browse_programs"] * 3


@pytest.mark.parametrize(
    "response",
    [ok(None, warnings=NO_ASSETS), ok([]), failed("702", "No data found")],
    ids=["no-result", "empty-result", "702"],
)
async def test_an_empty_browse_page_is_the_last(client, ledger, response):
    ledger.expect(TOKEN, token())
    ledger.expect(BROWSE_PROGRAMS, response)
    assert await client.browse_programs(200, MAX_ASSET_PAGE) == []


@pytest.mark.parametrize(
    "result",
    ["x", {"id": 1}, ["x"], [program_entry(1), program_entry(id=None)], [program_entry(1)] * 3],
    ids=["string", "object", "entry-string", "bad-entry", "longer-than-asked"],
)
async def test_a_browse_page_that_is_not_understood_is_malformed(client, ledger, result):
    ledger.expect(TOKEN, token())
    ledger.expect(BROWSE_PROGRAMS, ok(result))
    await raises("malformed", client.browse_programs(0, 2))


@pytest.mark.parametrize(
    ("offset", "max_return"), [(-1, 200), (0, 0), (0, 201), (True, 200), (0, "200"), (0.0, 1)]
)
async def test_browse_refuses_bad_paging_before_sending(client, offset, max_return):
    with pytest.raises(ValueError):
        await client.browse_programs(offset, max_return)
    assert client.calls == []


# --- list_folders ---------------------------------------------------------------------------- #


async def test_list_folders_sends_the_root_and_an_explicit_depth(client, ledger):
    def respond(request):
        sent = params(request)
        assert json.loads(sent.pop("root")) == {"id": 14, "type": "Folder"}
        assert sent == {"maxDepth": "10", "maxReturn": "200", "offset": "0"}
        return ok(
            [
                folder_entry(14, "Marketing Activities", None),
                folder_entry(15, "Main", 14, path="/Marketing Activities/Main"),
                folder_entry(1001, None, 15, kind="Program", path="/Marketing Activities/Main/P"),
            ]
        )

    ledger.expect(TOKEN, token())
    ledger.expect(FOLDERS, respond)
    assert await client.list_folders(14, 10) == [
        FolderInfo(14, "Marketing Activities", "Folder", "/Marketing Activities", None,
                   "Marketing Folder"),
        FolderInfo(15, "Main", "Folder", "/Marketing Activities/Main", 14, "Marketing Folder"),
        FolderInfo(1001, None, "Program", "/Marketing Activities/Main/P", 15, "Marketing Program"),
    ]
    assert client.calls == ["token", "list_folders"]


@pytest.mark.parametrize("depth", [0, 2])
async def test_the_depth_is_sent_even_when_it_is_marketos_default(client, ledger, depth):
    def respond(request):
        assert params(request)["maxDepth"] == str(depth)
        return ok([folder_entry(14, "Root", None)])

    ledger.expect(TOKEN, token())
    ledger.expect(FOLDERS, respond)
    await client.list_folders(14, depth)


@pytest.mark.parametrize(
    ("last", "total"),
    [
        (ok([folder_entry(999, "Last", 14)]), 401),
        (ok(None, warnings=NO_ASSETS), 400),
        (failed("702", "No data found"), 400),
    ],
    ids=["short-page", "no-result", "702"],
)
async def test_folder_paging_stops_after_the_first_page_that_is_not_full(
    client, ledger, last, total
):
    offsets = []

    def full(first):
        def respond(request):
            offsets.append(params(request)["offset"])
            return ok([folder_entry(i, f"F{i}", 14) for i in range(first, first + MAX_ASSET_PAGE)])

        return respond

    def track(request):
        offsets.append(params(request)["offset"])
        return last

    ledger.expect(TOKEN, token())
    ledger.expect(FOLDERS, full(100))
    ledger.expect(FOLDERS, full(300))
    ledger.expect(FOLDERS, track)
    folders = await client.list_folders(14, 10)
    assert offsets == ["0", "200", "400"]
    assert len(folders) == total
    assert client.calls == ["token"] + ["list_folders"] * 3


async def test_folder_paging_that_never_ends_is_malformed_at_the_page_cap(
    client, ledger, monkeypatch
):
    monkeypatch.setattr(client_module, "_MAX_FOLDER_PAGES", 3)
    full = ok([folder_entry(i, f"F{i}", 14) for i in range(1, MAX_ASSET_PAGE + 1)])
    ledger.expect(TOKEN, token())
    for _ in range(4):
        ledger.expect(FOLDERS, full)
    await raises("malformed", client.list_folders(14, 10))
    # The cap's three pages, then the one that had to be empty; no fifth is asked for.
    assert client.calls == ["token"] + ["list_folders"] * 4


def _cap_pages() -> list[httpx.Response]:
    """The real cap's worth of full pages: 25 x 200 = 5000 nodes."""
    pages = []
    for page in range(client_module._MAX_FOLDER_PAGES):
        first = 1 + page * MAX_ASSET_PAGE
        pages.append(
            ok([folder_entry(i, f"F{i}", 14) for i in range(first, first + MAX_ASSET_PAGE)])
        )
    return pages


@pytest.mark.parametrize(
    "last",
    [ok(None, warnings=NO_ASSETS), ok([]), failed("702", "No data found")],
    ids=["no-result", "empty-result", "702"],
)
async def test_a_tree_of_exactly_5000_nodes_is_read_whole(client, ledger, last):
    ledger.expect(TOKEN, token())
    for page in _cap_pages():
        ledger.expect(FOLDERS, page)
    ledger.expect(FOLDERS, last)
    folders = await client.list_folders(14, 10)
    assert len(folders) == 5000 and len({f.id for f in folders}) == 5000
    assert client.calls == ["token"] + ["list_folders"] * 26


async def test_one_node_past_5000_is_malformed_and_not_returned(client, ledger):
    ledger.expect(TOKEN, token())
    for page in _cap_pages():
        ledger.expect(FOLDERS, page)
    ledger.expect(FOLDERS, ok([folder_entry(5001, "F5001", 14)]))
    await raises("malformed", client.list_folders(14, 10))
    assert client.calls == ["token"] + ["list_folders"] * 26


async def test_a_603_on_a_later_folder_page_is_raised(client, ledger):
    ledger.expect(TOKEN, token())
    first = [folder_entry(i, f"F{i}", 14) for i in range(1, MAX_ASSET_PAGE + 1)]
    ledger.expect(FOLDERS, ok(first))
    ledger.expect(FOLDERS, failed("603", "Access denied"))
    error = await raises("603", client.list_folders(14, 10))
    assert (error.kind, error.retryable) == ("permission", False)


@pytest.mark.parametrize(
    "result",
    [
        "x",
        ["x"],
        [{**folder_entry(14, "Root", None), "folderId": None}],
        [{**folder_entry(14, "Root", None), "folderId": {"id": "14", "type": "Folder"}}],
        [
            {
                **folder_entry(14, "Root", None),
                "folderId": {"id": 14, "type": "Zone"},
                "folderType": None,
            }
        ],
        [{**folder_entry(14, "Root", None), "parent": {"id": "x", "type": "Folder"}}],
        [{**folder_entry(14, "Root", None), "parent": 3}],
        [folder_entry(i, "F", 14) for i in range(1, MAX_ASSET_PAGE + 2)],
    ],
    ids=["string", "entry-string", "no-folder-id", "string-id", "bad-type", "bad-parent",
         "parent-not-object", "longer-than-200"],
)
async def test_a_folder_page_that_is_not_understood_is_malformed(client, ledger, result):
    ledger.expect(TOKEN, token())
    ledger.expect(FOLDERS, ok(result))
    await raises("malformed", client.list_folders(14, 10))


@pytest.mark.parametrize(
    ("ref_type", "folder_type", "kind"),
    [
        ("Zone", "Zone", "Folder"),
        ("MarketingFolder", "Marketing Folder", "Folder"),
        (None, "Marketing Program", "Program"),
        ("", "Marketing Event", "Program"),
        ("Program", "Marketing Folder", "Program"),  # folderId's own type wins when it has one
    ],
)
async def test_an_unexpected_folder_id_type_falls_back_to_the_folder_type(
    client, ledger, ref_type, folder_type, kind
):
    entry = {
        **folder_entry(39382, "2026 - EVT - 11 - November", 38636),
        "folderId": {"id": 39382, "type": ref_type},
        "folderType": folder_type,
    }
    ledger.expect(TOKEN, token())
    ledger.expect(FOLDERS, ok([entry]))
    (node,) = await client.list_folders(38636, 1)
    assert (node.type, node.folder_type) == (kind, folder_type)


async def test_folder_types_are_read_case_insensitively(client, ledger):
    """Adobe's own examples send both Folder and FOLDER."""
    entry = {**folder_entry(454, "Test", 416), "folderId": {"id": 454, "type": "FOLDER"}}
    ledger.expect(TOKEN, token())
    ledger.expect(FOLDERS, ok([entry]))
    (folder,) = await client.list_folders(416, 1)
    assert (folder.type, folder.parent_id) == ("Folder", 416)


@pytest.mark.parametrize(("root", "depth"), [(0, 2), (True, 2), (14, -1), (14, True), (14, "2")])
async def test_list_folders_refuses_bad_arguments_before_sending(client, root, depth):
    with pytest.raises(ValueError):
        await client.list_folders(root, depth)
    assert client.calls == []


# --- get_channel ----------------------------------------------------------------------------- #


async def test_get_channel_reads_steps_success_and_hidden(client, ledger):
    def respond(request):
        assert params(request) == {"Name": "Events"}
        return ok([channel_entry()])

    ledger.expect(TOKEN, token())
    ledger.expect(GET_CHANNEL, respond)
    assert await client.get_channel("Events") == ChannelInfo(
        name="Events",
        statuses=(
            ChannelStatus("Not in Program", 0, False, False),
            ChannelStatus("Visited Booth", 50, True, False),
            ChannelStatus("Visited Booth - Hot Lead", 60, True, False),
            ChannelStatus("Legacy", 15, False, True),
        ),
    )
    assert client.calls == ["token", "get_channel"]


async def test_a_status_missing_its_optional_fields_has_none(client, ledger):
    statuses = [{"name": "Registered"}, {"name": "Attended", "step": "40", "hidden": "false"}]
    ledger.expect(TOKEN, token())
    ledger.expect(GET_CHANNEL, ok([channel_entry(statuses=statuses)]))
    found = await client.get_channel("Events")
    assert found.statuses == (
        ChannelStatus("Registered", None, None, None),
        ChannelStatus("Attended", None, None, None),
    )


@pytest.mark.parametrize(
    "response",
    [ok(None, warnings=NO_ASSETS), ok([]), failed("702", "No data found")],
    ids=["no-result", "empty-result", "702"],
)
async def test_an_unknown_channel_is_channel_not_found(client, ledger, response):
    ledger.expect(TOKEN, token())
    ledger.expect(GET_CHANNEL, response)
    error = await raises("channel_not_found", client.get_channel("Events"))
    assert (error.kind, error.retryable) == ("config", False)


@pytest.mark.parametrize(
    "result",
    [
        "x",
        ["x"],
        [channel_entry(statuses="x")],
        [{**channel_entry(), "progressionStatuses": None}],
        [{**channel_entry(), "name": None}],
        [channel_entry(statuses=[{"step": 1}])],
        [channel_entry(statuses=[{"name": ""}])],
        [channel_entry(statuses=["Registered"])],
    ],
)
async def test_a_channel_that_is_not_understood_is_malformed(client, ledger, result):
    ledger.expect(TOKEN, token())
    ledger.expect(GET_CHANNEL, ok(result))
    await raises("malformed", client.get_channel("Events"))


async def test_a_channel_name_the_url_guard_refuses_is_a_code_and_sends_nothing(client):
    await raises("unsupported_channel_name", client.get_channel("events@booth"))
    assert client.calls == []


@pytest.mark.parametrize("name", ["", "  ", None, 5])
async def test_get_channel_needs_a_name(client, name):
    with pytest.raises(ValueError, match="channel name"):
        await client.get_channel(name)
    assert client.calls == []


# --- describe_lead_fields -------------------------------------------------------------------- #


async def test_describe_reads_type_length_and_updateable_by_rest_name(client, ledger):
    rows = [
        field_row("email", "email"),
        field_row("Conference_Notes__c", "text", length=None),
        field_row("listUploadOptIn"),
        field_row("id", "integer", length=None, updateable=False),
    ]
    ledger.expect(TOKEN, token())
    ledger.expect(DESCRIBE, describe(rows))
    assert await client.describe_lead_fields() == {
        "email": FieldInfo("email", 255, True),
        "Conference_Notes__c": FieldInfo("text", None, True),
        "listUploadOptIn": FieldInfo("string", 255, True),
        "id": FieldInfo("integer", None, False),
    }
    assert client.calls == ["token", "describe_lead_fields"]


async def test_describe_parses_defensively(client, ledger):
    """`updateable` must be the JSON true; a field with no name is skipped; odd optional
    values become None."""
    rows = [
        {**field_row("a"), "updateable": "true"},
        {**field_row("b"), "length": "255", "dataType": None},
        {**field_row("c"), "length": True},
        {**field_row("d"), "length": 0},
        {"displayName": "No name", "dataType": "string"},
        {**field_row("e"), "updateable": None},
    ]
    ledger.expect(TOKEN, token())
    ledger.expect(DESCRIBE, describe(rows))
    fields = await client.describe_lead_fields()
    assert fields == {
        "a": FieldInfo("string", 255, False),
        "b": FieldInfo(None, None, True),
        "c": FieldInfo("string", None, True),
        "d": FieldInfo("string", None, True),
        "e": FieldInfo("string", 255, False),
    }


@pytest.mark.parametrize(
    "response",
    [
        ok([]),
        ok(None),
        ok("x"),
        ok([{}]),
        ok(["x"]),
        ok([{"name": "API Lead", "fields": "x"}]),
        ok([{"name": "API Lead", "fields": ["x"]}]),
    ],
    ids=["empty", "no-result", "string", "no-fields", "entry-string", "fields-string",
         "field-string"],
)
async def test_a_describe_that_is_not_understood_is_malformed(client, ledger, response):
    ledger.expect(TOKEN, token())
    ledger.expect(DESCRIBE, response)
    await raises("malformed", client.describe_lead_fields())


# --- every read: 603, the token, and the URL ------------------------------------------------- #

READS = [
    (GET_PROGRAM, lambda c: c.get_program(1001)),
    (BROWSE_PROGRAMS, lambda c: c.browse_programs()),
    (BROWSE_PROGRAMS_IN_FOLDER, lambda c: c.browse_programs(folder_id=38636)),
    (FOLDERS, lambda c: c.list_folders(14, 10)),
    (GET_CHANNEL, lambda c: c.get_channel("Events")),
    (DESCRIBE, lambda c: c.describe_lead_fields()),
]


@pytest.mark.parametrize(("route", "call"), READS, ids=[r.name for r, _ in READS])
async def test_603_is_a_permission_error_on_every_read(client, ledger, route, call):
    ledger.expect(TOKEN, token())
    ledger.expect(route, failed("603", "Access denied ada@one.example"), program_id=1001)
    error = await raises("603", call(client))
    assert (error.kind, error.retryable) == ("permission", False)
    assert "ada" not in str(error)
    assert client.calls == ["token", route.name.removesuffix("_in_folder")]


@pytest.mark.parametrize(("route", "call"), READS, ids=[r.name for r, _ in READS])
async def test_every_read_refetches_an_expired_token_once(client, ledger, route, call):
    ledger.expect(TOKEN, token("tok-1"))
    ledger.expect(route, failed("602", "Access token expired"), program_id=1001)
    ledger.expect(TOKEN, token("tok-2"))
    ledger.expect(route, failed("603", "Access denied"), program_id=1001)
    await raises("603", call(client))
    assert ledger.requests[-1].headers["authorization"] == "Bearer tok-2"


@pytest.mark.parametrize(("route", "call"), READS, ids=[r.name for r, _ in READS])
async def test_no_read_carries_a_secret_or_token_in_its_url(client, ledger, route, call):
    ledger.expect(TOKEN, token("tok-secret-1"))
    ledger.expect(route, failed("603"), program_id=1001)
    with pytest.raises(MarketoError):
        await call(client)
    for request in ledger.requests:
        for needle in (SECRET, "tok-secret-1", "access_token", "client_secret"):
            assert needle not in str(request.url)


@pytest.mark.parametrize(("route", "call"), READS, ids=[r.name for r, _ in READS])
async def test_a_server_error_is_retryable_and_not_retried(client, ledger, route, call):
    ledger.expect(TOKEN, token())
    ledger.expect(route, httpx.Response(503), program_id=1001)
    error = await raises("http_5xx", call(client))
    assert error.retryable
    assert client.calls == ["token", route.name.removesuffix("_in_folder")]
