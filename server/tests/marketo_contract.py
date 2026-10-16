"""Adobe's Marketo REST contract, as the live client's transport tests expect it (spec MKT-1).

This file is the only source of the tests' mock expectations. It imports nothing from `app`, so
a route, parameter, or limit that the client gets wrong fails the tests instead of being copied
into them. Every row cites the Adobe page it comes from and the date that page was checked; a
row without both fails at import.

`uncited` lists what the client relies on that no checked page states. Each such item fails
closed (a wrong guess fails the call, it never sends more than intended) and is listed in the
spec's §13 record, to be confirmed on the real instance.

`observed_live`: seen on one Marketo instance on that date, read-only; not an Adobe citation.
"""

import re
from dataclasses import dataclass

CHECKED = "2026-10-14"
OBSERVED_LIVE = "2026-10-15"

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

ROUTES: dict[str, Route] = {
    r.name: r for r in (TOKEN, LOOKUP, UPSERT_BY_EMAIL, UPDATE_BY_ID, MEMBERSHIP, PROGRAM, CHANNEL)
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
        if getattr(row, "observed_live", ()) and not _DATE.fullmatch(OBSERVED_LIVE):
            raise ImportError(f"Marketo contract row {row.name!r} has observed_live and no date")


validate([*ROUTES.values(), *CODES.values(), QUERY_TOKEN_REMOVED])
