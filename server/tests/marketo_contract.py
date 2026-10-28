"""Adobe's Marketo REST contract, as the live client's transport tests expect it (spec MKT-1).

This file is the only source of the tests' mock expectations. It imports nothing from `app`, so
a route, parameter, or limit that the client gets wrong fails the tests instead of being copied
into them. Every row cites the Adobe page it comes from and the date that page was checked; a
row without both fails at import.

`uncited` lists what the client relies on that no checked page states. Each such item fails
closed (a wrong guess fails the call, it never sends more than intended) and is listed in the
spec's §13 record, to be confirmed on the real instance. The asset-read rows checked on
CHECKED_ASSETS list theirs here only; `make marketo-live-probe` is what settles them (TBV).

`observed_live`: seen on one Marketo instance on that date, read-only; not an Adobe citation.
A row's `observed_on` names that date when it is not OBSERVED_LIVE.
"""

import re
from dataclasses import dataclass

CHECKED = "2026-10-14"
CHECKED_ASSETS = "2026-10-27"
OBSERVED_LIVE = "2026-10-15"
OBSERVED_LIVE_ASSETS = "2026-10-27"  # the asset reads, by the operator's read-only probe

_EL = "https://experienceleague.adobe.com/en/docs/marketo-developer/marketo/rest"
AUTH_PAGE = f"{_EL}/authentication"
REST_OVERVIEW = f"{_EL}/rest-api"
ERROR_CODES_PAGE = f"{_EL}/error-codes"
LEADS_PAGE = f"{_EL}/lead-database/leads"
PROGRAM_MEMBERS_PAGE = f"{_EL}/lead-database/program-members"
PROGRAMS_PAGE = f"{_EL}/assets/programs"
STANDARD_FIELDS_PAGE = f"{_EL}/assets/list-of-standard-fields"
RELEASE_NOTES_MAY_26 = (
    "https://experienceleague.adobe.com/en/docs/marketo/using/release-notes/previous-releases/"
    "2026/release-notes-may-26"
)
# Not official Adobe pages: the AdobeDocs GitHub copies of the Swagger files (the
# developer.adobe.com copies returned 404 on the check date).
SWAGGER_MAPI = (
    "https://raw.githubusercontent.com/AdobeDocs/marketo-apis/main/static/swagger-mapi.json"
)
SWAGGER_ASSET = (
    "https://raw.githubusercontent.com/AdobeDocs/marketo-apis/main/static/swagger-asset.json"
)
# The API reference pages render the Swagger files above; on CHECKED_ASSETS they were read
# through those files, and the Experience League guide through its GitHub sources.
ASSET_REFERENCE = "https://developer.adobe.com/marketo-apis/api/asset"
MAPI_REFERENCE = "https://developer.adobe.com/marketo-apis/api/mapi"
_GUIDE = "https://github.com/AdobeDocs/marketo-developer.en/blob/main/help/rest-api"
PROGRAMS_GUIDE = f"{_GUIDE}/programs.md"
FOLDERS_GUIDE = f"{_GUIDE}/folders.md"
CHANNELS_GUIDE = f"{_GUIDE}/channels.md"
ASSETS_GUIDE = f"{_GUIDE}/assets.md"
ERROR_CODES_GUIDE = f"{_GUIDE}/error-codes.md"
RFC_6749_CLIENT_CREDENTIALS = "https://datatracker.ietf.org/doc/html/rfc6749#section-4.4"
RFC_6749_CLIENT_PASSWORD = "https://datatracker.ietf.org/doc/html/rfc6749#section-2.3.1"


@dataclass(frozen=True)
class Route:
    name: str
    method: str
    path: str  # `{program_id}` is filled per request
    sources: tuple[str, ...]
    checked: str
    facts: str
    query: tuple[tuple[str, str], ...] = ()  # fixed query parameters, exactly
    query_keys: frozenset[str] = frozenset()  # query parameters with a per-request value
    body: str | None = None  # "form" | "json" | None
    body_keys: frozenset[str] = frozenset()  # keys every body carries
    optional_body_keys: frozenset[str] = frozenset()
    bearer: bool = True  # Authorization: Bearer <token>; never a token in the URL
    uncited: tuple[str, ...] = ()
    observed_live: tuple[str, ...] = ()  # seen on OBSERVED_LIVE; see the module docstring
    observed_on: str | None = None  # the observation date, when it is not OBSERVED_LIVE


@dataclass(frozen=True)
class Code:
    name: str  # the Marketo code
    meaning: str
    layer: str  # "envelope" | "record" | "both"
    sources: tuple[str, ...]
    checked: str


TOKEN = Route(
    name="token",
    method="POST",
    path="/identity/oauth/token",
    sources=(AUTH_PAGE, RFC_6749_CLIENT_CREDENTIALS, RFC_6749_CLIENT_PASSWORD),
    checked=CHECKED,
    facts=(
        "<Identity URL>/oauth/token accepts HTTP GET or POST; the client credentials grant sends "
        "grant_type=client_credentials (RFC 6749 4.4) and may carry client_id and client_secret "
        "in a form-encoded body (RFC 6749 2.3.1). Lifetime 3600 s; the example shows "
        "expires_in 3599."
    ),
    body="form",
    body_keys=frozenset({"grant_type", "client_id", "client_secret"}),
    bearer=False,
    observed_live=(
        "the form body: Adobe's only example is a GET with the credentials as query parameters, "
        "which scanme never sends",
    ),
)

LOOKUP = Route(
    name="lookup",
    method="POST",
    path="/rest/v1/leads.json",
    sources=(LEADS_PAGE, SWAGGER_MAPI, STANDARD_FIELDS_PAGE),
    checked=CHECKED,
    facts=(
        "GET /rest/v1/leads.json takes filterType, filterValues (up to 300), fields, batchSize "
        "(max and default 300), and nextPageToken, returned while results exceed the batch. "
        "Long queries use POST with _method=GET and the query string in the body. More than "
        "1000 matches fails with 1003. `unsubscribed` is a standard field."
    ),
    query=(("_method", "GET"),),
    body="form",
    body_keys=frozenset({"filterType", "filterValues", "fields", "batchSize"}),
    optional_body_keys=frozenset({"nextPageToken"}),
    observed_live=(
        "filterType=email: the page allows any common field, and its example uses id",
        "the form encoding of the _method=GET body: no content type is stated",
        "marketingSuspended in `fields`: not on the standard fields page; present in Describe "
        "Lead (an unknown field fails the lookup, which holds the lead)",
    ),
)

UPSERT_BY_EMAIL = Route(
    name="upsert_by_email",
    method="POST",
    path="/rest/v1/leads.json",
    sources=(LEADS_PAGE, REST_OVERVIEW, ERROR_CODES_PAGE),
    checked=CHECKED,
    facts=(
        "POST /rest/v1/leads.json with action (createOnly, updateOnly, createOrUpdate, "
        "createDuplicate), lookupField (default email), and input (300 records per call; the "
        "body limit is 1 MB). A failed record has status skipped with reasons[]."
    ),
    body="json",
    body_keys=frozenset({"action", "lookupField", "input"}),
)

UPDATE_BY_ID = Route(
    name="update_by_id",
    method="POST",
    path="/rest/v1/leads.json",
    sources=(LEADS_PAGE, REST_OVERVIEW, ERROR_CODES_PAGE),
    checked=CHECKED,
    facts=(
        "Include id in a record only with action updateOnly. No page documents lookupField=id, "
        "so the request carries no lookupField. 1004: updateOnly found no lead."
    ),
    body="json",
    body_keys=frozenset({"action", "input"}),
    uncited=(
        "updateOnly with id and no lookupField matches on id, not on the default lookupField "
        "email (a changed email could otherwise update a different person)",
    ),
)

MEMBERSHIP = Route(
    name="set_program_status",
    method="POST",
    path="/rest/v1/programs/{program_id}/members/status.json",
    sources=(PROGRAM_MEMBERS_PAGE, SWAGGER_MAPI),
    checked=CHECKED,
    facts=(
        "Body {statusName, input: [{leadId}]}, up to 300; results correlate by seq with status "
        "updated, created, or skipped; 1037 means already in or past the status; a lead not in "
        "the program is added. Permission: Read-Write Lead."
    ),
    body="json",
    body_keys=frozenset({"statusName", "input"}),
    uncited=("each result's leadId (checked only when present)",),
)

PROGRAM = Route(
    name="check_program",
    method="GET",
    path="/rest/asset/v1/program/{program_id}.json",
    sources=(PROGRAMS_PAGE, SWAGGER_ASSET),
    checked=CHECKED,
    facts="GET /rest/asset/v1/program/{id}.json. Permission: Read-Only Assets.",
    observed_live=(
        "the program's `channel` field names its channel (a wrong name fails Check)",
        "no result for an unknown program id (recorded as program_not_found)",
    ),
)

CHANNEL = Route(
    name="check_channel",
    method="GET",
    path="/rest/asset/v1/channel/byName.json",
    sources=(SWAGGER_ASSET,),
    checked=CHECKED,
    facts=(
        "GET /rest/asset/v1/channel/byName.json with query parameter `Name` (capital N). Source: "
        "the AdobeDocs GitHub Swagger copy; the Experience League channels page returned 404."
    ),
    query_keys=frozenset({"Name"}),
    observed_live=(
        "the channel's statuses are progressionStatuses[].name (a wrong name fails Check)",
    ),
)

# --- asset reads (checked on CHECKED_ASSETS) ----------------------------------------------- #

GET_PROGRAM = Route(
    name="get_program",
    method="GET",
    path="/rest/asset/v1/program/{program_id}.json",
    sources=(ASSET_REFERENCE, SWAGGER_ASSET, PROGRAMS_GUIDE),
    checked=CHECKED_ASSETS,
    facts=(
        "Get Program by Id (Read-Only Assets). ProgramResponse: id, name, type, channel, status, "
        "workspace, url, folder, sfdcId, sfdcName, updatedAt; channel, folder, status, and type "
        "required. sfdcId and sfdcName are 'if linked to an SFDC campaign'. The Swagger file "
        "lists startDate and endDate for event, email, and webinar programs; the guide's "
        "example has neither. Status is valid only for Email and Engagement programs (the "
        "example sends \"\")."
    ),
    uncited=(
        "the updatedAt form `2015-05-21T22:45:13Z+0000` from the examples; any other form "
        "the client cannot read becomes None",
    ),
    observed_live=(
        "the parent folder is folder {type, value, folderName}, as in the guide's examples (the "
        "Swagger Folder definition says id; the client reads value, then id)",
        "sfdcId and sfdcName are present when the program is linked to an SFDC campaign, and "
        "absent on a program not linked yet",
        "startDate and endDate are set on EventWithWebinar programs and null on Event programs",
    ),
    observed_on=OBSERVED_LIVE_ASSETS,
)

BROWSE_PROGRAMS = Route(
    name="browse_programs",
    method="GET",
    path="/rest/asset/v1/programs.json",
    sources=(ASSET_REFERENCE, SWAGGER_ASSET, PROGRAMS_GUIDE, ASSETS_GUIDE),
    checked=CHECKED_ASSETS,
    facts=(
        "Get Programs (Read-Only Assets): maxReturn (default 20, max 200) and offset (record "
        "offset, default 0). The guide documents a status filter and no folder filter; the "
        "Swagger file lists filterType id|programId|folderId|workspace, which the client does "
        "not send. Result entries have the Get Program fields without tags and costs."
    ),
    query_keys=frozenset({"offset", "maxReturn"}),
    uncited=(
        "an empty page has no result (a warning instead) or code 702; both read as the last page",
    ),
    observed_live=(
        "entries carry channel, createdAt, description, folder {type, value, folderName}, id, "
        "name, status, type, updatedAt, url, and workspace; no sfdcId, sfdcName, or dates",
        "types Default, Email, Event, Engagement, and EventWithWebinar",
    ),
    observed_on=OBSERVED_LIVE_ASSETS,
)

BROWSE_PROGRAMS_IN_FOLDER = Route(
    name="browse_programs_in_folder",
    method="GET",
    path="/rest/asset/v1/programs.json",
    sources=(SWAGGER_ASSET,),
    checked=CHECKED_ASSETS,
    facts=(
        "Not in Adobe's guide. The Swagger file lists folderId among filterType's values and "
        "says it requires filterValues, which it does not define. Everything else as Browse."
    ),
    query_keys=frozenset({"offset", "maxReturn", "filterType", "filterValues"}),
    observed_live=(
        "filterType=folderId with filterValues=<folder id> returns only the programs directly "
        "in that folder, not those in its subfolders",
    ),
    observed_on=OBSERVED_LIVE_ASSETS,
)

FOLDERS = Route(
    name="list_folders",
    method="GET",
    path="/rest/asset/v1/folders.json",
    sources=(ASSET_REFERENCE, SWAGGER_ASSET, FOLDERS_GUIDE),
    checked=CHECKED_ASSETS,
    facts=(
        "Get Folders (Read-Only Assets): root as embedded JSON {id, type Folder|Program}, "
        "maxDepth (0 is the root only; default 2), maxReturn (default 20, max 200), offset. "
        "Each entry: folderId {id, type}, name, path, parent {id, type} (null at a root), "
        "folderType; the root itself is in the result. name is 'not applicable for Programs'."
    ),
    query_keys=frozenset({"root", "maxDepth", "maxReturn", "offset"}),
    uncited=(
        "a program node's folderId.id is the program id, the id a program's folder.value names",
        "folderId.type is case-insensitive (the guide's examples send Folder and FOLDER); when "
        "it is neither, folderType decides",
    ),
    observed_live=(
        "programs are nodes with folderType Marketing Program; folders are Zone or Marketing "
        "Folder (Design Studio and Lead Database types also occur)",
        "maxReturn 200 is a real cap: one root at maxDepth 3 filled a page, so offset paging is "
        "needed",
    ),
    observed_on=OBSERVED_LIVE_ASSETS,
)

GET_CHANNEL = Route(
    name="get_channel",
    method="GET",
    path="/rest/asset/v1/channel/byName.json",
    sources=(ASSET_REFERENCE, SWAGGER_ASSET, CHANNELS_GUIDE),
    checked=CHECKED_ASSETS,
    facts=(
        "Get Channel by Name (Read-Only Assets), query parameter Name in the Swagger file "
        "(name in the guide's example). ChannelResponse: id, name, applicableProgramType, "
        "progressionStatuses[] of {name, step, success, hidden, description, type}."
    ),
    query_keys=frozenset({"Name"}),
    observed_live=(
        "each status has hidden, step, success, and type; Name and name are both accepted",
        "on 2026-10-27, several statuses of one channel shared a step, and a hidden status "
        "was still listed",
    ),
)

DESCRIBE = Route(
    name="describe_lead_fields",
    method="GET",
    path="/rest/v1/leads/describe2.json",
    sources=(MAPI_REFERENCE, SWAGGER_MAPI),
    checked=CHECKED_ASSETS,
    facts=(
        "Describe Lead2 (Read-Only Lead): no parameters; result[0] is {name 'API Lead', "
        "searchableFields, fields[]}, each field {name (REST API name), displayName, dataType, "
        "length, updateable, crmManaged}; length optional."
    ),
    observed_live=(
        "Conference_Notes__c text, updateable; listUploadOptIn string length 255, updateable",
        "on 2026-10-27, one response held all 661 fields (the call takes no paging parameter; "
        "the client ignores moreResult and nextPageToken); length was often absent",
    ),
)

ROUTES: dict[str, Route] = {
    r.name: r
    for r in (
        TOKEN,
        LOOKUP,
        UPSERT_BY_EMAIL,
        UPDATE_BY_ID,
        MEMBERSHIP,
        PROGRAM,
        CHANNEL,
        GET_PROGRAM,
        BROWSE_PROGRAMS,
        BROWSE_PROGRAMS_IN_FOLDER,
        FOLDERS,
        GET_CHANNEL,
        DESCRIBE,
    )
}

# Documented limits and values (sources in the rows above).
MAX_RECORDS = 300
MAX_BODY_BYTES = 1_000_000  # "1 MB", read conservatively as decimal
TOKEN_LIFETIME_SECONDS = 3600
EXAMPLE_EXPIRES_IN = 3599
LOOKUP_MAX_MATCHES = 1000
LOOKUP_FIELDS = ("id", "email", "unsubscribed", "marketingSuspended")
UPSERT_STATUSES = ("created", "updated", "skipped")
MEMBERSHIP_STATUSES = ("updated", "created", "skipped")
MAX_ASSET_PAGE = 200  # Get Programs and Get Folders
DEFAULT_FOLDER_DEPTH = 2  # what Get Folders does without maxDepth
# The access_token query parameter stopped working on this date; only the header remains.
QUERY_TOKEN_REMOVED = Code(
    name="access_token query parameter removed 2026-08-31 (callers may get 603)",
    meaning="send the token in the Authorization header only",
    layer="envelope",
    sources=(AUTH_PAGE, RELEASE_NOTES_MAY_26),
    checked=CHECKED,
)


def _code(name: str, meaning: str, layer: str) -> Code:
    return Code(name, meaning, layer, (ERROR_CODES_PAGE,), CHECKED)


CODES: dict[str, Code] = {
    c.name: c
    for c in (
        _code("601", "access token invalid", "envelope"),
        _code("602", "access token expired", "envelope"),
        _code("603", "access denied", "envelope"),
        _code("606", "more than 100 calls in 20 seconds", "envelope"),
        _code("607", "daily quota reached (resets 12:00 AM CST)", "envelope"),
        _code("615", "more than 10 concurrent calls", "envelope"),
        _code("1001", "invalid value for the field type", "record"),
        # The page lists 1002 and 1003 as record reasons; lookup returns 1003 ("Too many
        # results") in the envelope, so both layers are parsed.
        _code("1002", "required parameter missing", "both"),
        _code("1003", "invalid data for the endpoint or mode", "both"),
        _code("1004", "updateOnly: lead not found", "record"),
        _code("1005", "createOnly: lead already exists", "record"),
        _code("1006", "field not found", "record"),
        _code("1007", "more than one lead matches", "record"),
        _code("1037", "already in or past the requested status", "record"),
        Code(
            "702",
            "no data found for the search (many searches return success with a warning instead)",
            "envelope",
            (ERROR_CODES_GUIDE,),
            CHECKED_ASSETS,
        ),
    )
}

_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def validate(rows) -> None:
    """Raise ImportError for a row that has no source URL or no check date, or that lists
    observed_live items while OBSERVED_LIVE is not a date."""
    for row in rows:
        if (
            not row.sources
            or not all(s.startswith("https://") for s in row.sources)
            or not _DATE.fullmatch(row.checked)
        ):
            raise ImportError(f"Marketo contract row {row.name!r} needs a source URL and a date")
        observed = getattr(row, "observed_on", None) or OBSERVED_LIVE
        if getattr(row, "observed_live", ()) and not _DATE.fullmatch(observed):
            raise ImportError(f"Marketo contract row {row.name!r} has observed_live and no date")


validate([*ROUTES.values(), *CODES.values(), QUERY_TOKEN_REMOVED])
