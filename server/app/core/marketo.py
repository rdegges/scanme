"""The Marketo seam (lead pipeline spec MKT-1).

`MarketoClient` is the interface the sync worker and the portal's Check use. There are two:
`StubMarketoClient` (in memory, tests and local development) and `LiveMarketoClient` (Marketo's
REST API over one httpx client). Like the extraction provider, a client is pure transport: it
never touches the database. Callers own eligibility, bindings, leases, backoff, and state. The
call budgets reach a client as its `before_call` hook, which `get_marketo_client` installs.

Privacy: Marketo's responses can echo emails and field values, and its URLs can carry tokens.
`MarketoError` therefore holds a code and a fixed message from `_CODES`, never Marketo's text;
the live client puts no credential and no email in any URL (a request hook refuses one); and
the log filter below redacts secrets and emails on the loggers that see Marketo traffic.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import traceback
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol, runtime_checkable

import httpx

from app.config import Settings, settings
from app.core.guardrails import is_hosted, live_marketo_problems

# One request: at most 300 records, and 900 KB of encoded records (Adobe's limit is 1 MB; the
# rest is headroom for the request envelope).
MAX_BATCH_RECORDS = 300
MAX_BATCH_BYTES = 900 * 1024
# Get Programs and Get Folders return at most 200 records per page.
MAX_ASSET_PAGE = 200

# code -> (kind, retryable, fixed message). The message is all scanme stores or logs.
_CODES: dict[str, tuple[str, bool, str]] = {
    "601": ("token", True, "access token invalid"),
    "602": ("token", True, "access token expired"),
    "603": ("permission", False, "access denied: check the API role's permissions"),
    "606": ("rate_limit", True, "rate limit reached (100 calls per 20 seconds)"),
    "607": ("quota", True, "daily API quota reached"),
    "615": ("concurrency", True, "concurrent request limit reached"),
    # scanme's own budgets (app.core.marketo_budget): refused before the request is sent.
    "call_budget": ("rate_limit", True, "scanme's call budget for 20 seconds is spent"),
    "daily_budget": ("quota", True, "scanme's daily call budget is spent"),
    "1001": ("record", False, "invalid value"),
    "1002": ("record", False, "missing value for a required field"),
    "1003": ("record", False, "invalid data"),
    "1004": ("record", False, "person not found"),
    "1005": ("record", False, "person already exists"),
    "1006": ("record", False, "field not found"),
    "1007": ("record", False, "more than one person matches"),
    "1037": ("record", False, "already at or past this program status"),
    # The member status is not one of the program channel's: the event's settings, not the lead.
    "1025": ("config", False, "program status not found"),
    "702": ("not_found", False, "no data found for the search"),
    "http_5xx": ("transient", True, "Marketo server error"),
    "http_status": ("protocol", False, "unexpected HTTP status from Marketo"),
    "connection": ("transient", True, "could not reach Marketo"),
    "timeout": ("transient", True, "Marketo did not answer in time"),
    "malformed": ("protocol", False, "response not understood"),
    "program_not_found": ("config", False, "program not found"),
    "status_not_found": ("config", False, "status not found in the program's channel"),
    "status_hidden": ("config", False, "the status is hidden in the program's channel"),
    "status_order": (
        "config",
        False,
        "the hot-lead status is at an earlier step than the member status",
    ),
    "channel_not_found": ("config", False, "channel not found"),
    "channel_unreadable": ("config", False, "the program's channel could not be read in full"),
    "unsupported_channel_name": (
        "config",
        False,
        "the program's channel name has characters scanme will not put in a URL",
    ),
    # A lead field scanme writes, as Describe reported it at Check (marketo_sync.check_event).
    "field_not_found": ("config", False, "a lead field scanme writes is not in Marketo"),
    "field_not_writable": (
        "config",
        False,
        "a lead field scanme writes is read-only or does not take text",
    ),
}
_UNKNOWN = ("unknown", False, "unrecognized Marketo error")
_NUMERIC_CODE = re.compile(r"\d{1,6}")


class MarketoError(Exception):
    """A Marketo failure as scanme records it: a code, its kind, and whether a retry can help.

    Unknown numeric codes are kept (non-retryable); anything else in the code slot becomes
    `unknown`, so no free text reaches the message. Only the implicit context is suppressed:
    `raise MarketoError(...) from exc` still prints the cause, so code that raises one inside
    an `except` block must use `from None`. The live client's __cause__/__context__ walk test
    (A1b) enforces that.

    `operation` names the request that failed when the client knows it: "token" for the token
    endpoint, so a caller tells refused credentials from a REST call's `http_status`."""

    def __init__(self, code: str | int, operation: str | None = None):
        code = str(code)
        if code not in _CODES and not _NUMERIC_CODE.fullmatch(code):
            code = "unknown"
        self.kind, self.retryable, message = _CODES.get(code, _UNKNOWN)
        self.code = code
        self.operation = operation
        super().__init__(f"Marketo {code}: {message}")
        self.__suppress_context__ = True

    def __reduce__(self):
        # Rebuild from the code, not the formatted message, so a pickled copy (arq stores a
        # failed job's exception) keeps the same code, kind, and message.
        return (type(self), (self.code, self.operation))


@dataclass(frozen=True)
class MarketoPerson:
    id: int
    email: str
    unsubscribed: bool = False
    marketing_suspended: bool = False


@dataclass(frozen=True)
class UpsertResult:
    """One record's outcome, in request order. Marketo reports a failed record as `skipped`
    with reasons; scanme records it as `failed` with the first reason's code."""

    status: Literal["created", "updated", "failed"]
    lead_id: int | None = None
    code: str | None = None


@dataclass(frozen=True)
class MembershipResult:
    """`already_at_or_past` (code 1037) is not `applied`: the person was already there."""

    lead_id: int
    status: Literal["applied", "already_at_or_past", "failed"]
    code: str | None = None


@dataclass(frozen=True)
class ProgramInfo:
    """A program as Get Program and Browse Programs describe it. `folder_*` is the folder or
    program it sits in. Optional fields that Marketo leaves out or sends empty are None."""

    id: int
    name: str
    type: str
    channel: str
    status: str | None
    workspace: str | None
    folder_id: int
    folder_type: Literal["Folder", "Program"]
    url: str | None
    sfdc_id: str | None = None
    sfdc_name: str | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True)
class FolderInfo:
    """One node of Get Folders: a folder, or a program. Adobe marks `name` as not applicable to
    programs, so it can be None. `folder_type` is Marketo's own label (Zone, Marketing Folder,
    Marketing Program, and others), kept as sent."""

    id: int
    name: str | None
    type: Literal["Folder", "Program"]
    path: str | None
    parent_id: int | None
    folder_type: str | None = None


@dataclass(frozen=True)
class ChannelStatus:
    name: str
    step: int | None
    success: bool | None
    hidden: bool | None


@dataclass(frozen=True)
class ChannelInfo:
    name: str
    statuses: tuple[ChannelStatus, ...]


@dataclass(frozen=True)
class CheckedProgram:
    """What a Check read: the program and its channel. Each is None when its answer does not
    parse in full. A None program never fails a Check; a None channel does
    (`channel_unreadable`, in `marketo_sync.check_event`)."""

    program: ProgramInfo | None
    channel: ChannelInfo | None


@dataclass(frozen=True)
class FieldInfo:
    """A lead field from Describe Lead (describe2). `updateable` is True only when Marketo
    answered the JSON boolean true."""

    data_type: str | None
    length: int | None
    updateable: bool


@runtime_checkable
class MarketoClient(Protocol):
    name: str
    # One entry per Marketo request, in order; len(calls) is the call budget spent.
    calls: list[str]
    # Awaited before every request; it raises a MarketoError to refuse one (the call budgets).
    before_call: Callable[[], Awaitable[None]] | None

    async def lookup(self, emails: Sequence[str]) -> list[MarketoPerson]:
        """Every person whose email matches; more than one per email is an ambiguity."""
        ...

    async def upsert_by_email(self, records: Sequence[Mapping[str, object]]) -> list[UpsertResult]:
        """createOrUpdate by email, for people with no binding yet."""
        ...

    async def update_by_id(self, records: Sequence[Mapping[str, object]]) -> list[UpsertResult]:
        """updateOnly by Marketo id (each record has `id`), for bound people."""
        ...

    async def set_program_status(
        self, program_id: int, status_name: str, lead_ids: Sequence[int]
    ) -> list[MembershipResult]: ...

    async def check(self, program_id: int, status_name: str) -> CheckedProgram:
        """Raise MarketoError unless these credentials can read the program and its status;
        return what was read."""
        ...

    async def get_program(self, program_id: int) -> ProgramInfo:
        """The program, or MarketoError `program_not_found`."""
        ...

    async def browse_programs(
        self, offset: int = 0, max_return: int = MAX_ASSET_PAGE, *, folder_id: int | None = None
    ) -> list[ProgramInfo]:
        """One page of the programs the API user can see, or only those directly in `folder_id`
        (not in its subfolders); a page shorter than max_return is the last. Browse sends no
        sfdcId or sfdcName: those come from get_program."""
        ...

    async def list_folders(self, root_id: int, max_depth: int) -> list[FolderInfo]:
        """The folder `root_id` and everything up to `max_depth` levels below it, programs
        included. Callers pass the depth: Marketo's default is 2."""
        ...

    async def get_channel(self, name: str) -> ChannelInfo:
        """The channel's statuses, or MarketoError `channel_not_found`."""
        ...

    async def describe_lead_fields(self) -> dict[str, FieldInfo]:
        """Every lead field by its REST API name."""
        ...

    async def aclose(self) -> None: ...


def _encoded_size(record: Mapping[str, object]) -> int:
    return len(json.dumps(record, separators=(",", ":"), ensure_ascii=False).encode())


def chunk_records(
    records: Sequence[Mapping[str, object]],
) -> list[list[Mapping[str, object]]]:
    """Split records, in order, into requests within MAX_BATCH_RECORDS and MAX_BATCH_BYTES of
    encoded JSON. A record that cannot fit any request raises ValueError (it names no field
    value): sending it would fail the whole request at Marketo."""
    chunks: list[list[Mapping[str, object]]] = []
    current: list[Mapping[str, object]] = []
    size = 2  # the enclosing []
    for record in records:
        item = _encoded_size(record)
        if item + 2 > MAX_BATCH_BYTES:
            raise ValueError("a record exceeds the Marketo request size limit")
        if current and (len(current) == MAX_BATCH_RECORDS or size + 1 + item > MAX_BATCH_BYTES):
            chunks.append(current)
            current, size = [], 2
        size += item + (1 if current else 0)  # the separating comma
        current.append(record)
    if current:
        chunks.append(current)
    return chunks


def _fingerprint(namespace: str, s: Settings) -> str:
    base = s.marketo_base_url.strip().rstrip("/").lower()
    return hashlib.sha256(f"{namespace}{base}\n{s.marketo_client_id.strip()}".encode()).hexdigest()


def connection_fingerprint(s: Settings) -> str | None:
    """The Marketo instance and API user that remote facts are recorded against (MKT-3), or
    None when Marketo is disabled. The stub hashes under its own `stub:` prefix, so a binding
    made against the stub never matches a real instance configured with the same values."""
    if s.marketo_provider == "disabled":
        return None
    return _fingerprint("stub:" if s.marketo_provider == "stub" else "", s)


_OPERATIONS = frozenset(
    {
        "lookup",
        "upsert_by_email",
        "update_by_id",
        "set_program_status",
        "check",
        "get_program",
        "browse_programs",
        "list_folders",
        "get_channel",
        "describe_lead_fields",
    }
)
# Test triggers live under the reserved .example TLD only, so no real address can fire one.
_SKIP_DOMAIN = re.compile(r"skip-(\d{3,4})\.example")

# --- the stub's assets ------------------------------------------------------------------------ #

# An instance shaped like a real events team's: a year folder, a folder per month of events,
# and programs of every type. The Events channel's statuses, steps, and flags are those a real
# instance showed on 2026-10-27 (several statuses share a step, and the hot-lead status is the
# booth visit's step, marked success). Stub data only: no code default comes from here.
STUB_EVENTS_CHANNEL = "Events"
STUB_EVENTS_FOLDER = 9104  # 2026 - Events (EVT)
STUB_PROGRAM_NO_SFDC = 4242
STUB_HIDDEN_STATUS = "Invited"
# (name, step, success, hidden)
_STUB_EVENT_STATUSES = (
    ("Not in Program", 0, False, False),
    (STUB_HIDDEN_STATUS, 10, False, True),
    ("Waitlisted", 20, False, False),
    ("Registered", 20, True, False),
    ("Registration Error", 20, False, False),
    ("Cold Import", 20, False, False),
    ("MOps - Move", 20, False, False),
    ("No Show", 30, True, False),
    ("Attended", 30, True, False),
    ("Visited Booth", 30, False, False),
    ("Visited Booth - Hot Lead", 30, True, False),
    ("Requested a Demo", 30, True, False),
    ("Watched On-Demand", 50, True, False),
    ("Watched On-Demand - Ungated", 50, True, False),
    ("Booked Demo", 60, True, False),
)
_STUB_CHANNELS = {
    STUB_EVENTS_CHANNEL: _STUB_EVENT_STATUSES,
    "Webinar": (
        ("Not in Program", 0, False, False),
        ("Registered", 20, False, False),
        ("No Show", 30, False, False),
        ("Attended", 40, True, False),
        ("Attended On-demand", 40, True, False),
    ),
    "Content": (("Not in Program", 0, False, False), ("Engaged", 10, True, False)),
    "Email Send": (
        ("Not in Program", 0, False, False),
        ("Member", 10, False, False),
        ("Engaged", 20, True, False),
    ),
    "Nurture": (
        ("Not in Program", 0, False, False),
        ("Member", 10, False, False),
        ("Engaged", 20, True, False),
    ),
}
_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August",
           "September", "October", "November", "December")
# (id, name, parent id, Marketo's folderType); 9110-9121 are the months of 2026 under
# STUB_EVENTS_FOLDER.
_STUB_FOLDERS = (
    (9099, "Marketing Activities", None, "Zone"),
    (9100, "Default", 9099, "Zone"),
    (9101, "MAIN", 9100, "Marketing Folder"),
    (9102, "Active Marketing Programs", 9101, "Marketing Folder"),
    (9103, "2026 Active Marketing Programs", 9102, "Marketing Folder"),
    (STUB_EVENTS_FOLDER, "2026 - Events (EVT)", 9103, "Marketing Folder"),
    (9105, "2026 - Webinars (WBNR)", 9103, "Marketing Folder"),
    (9106, "2026 - Content (CONT)", 9103, "Marketing Folder"),
    (9107, "2025 Active Marketing Programs", 9102, "Marketing Folder"),
    (9108, "2025 - Events (EVT)", 9107, "Marketing Folder"),
    (9109, "Operational Programs", 9101, "Marketing Folder"),
    *(
        (9109 + m, f"2026 - EVT - {m:02d} - {_MONTHS[m - 1]}", STUB_EVENTS_FOLDER,
         "Marketing Folder")
        for m in range(1, 13)
    ),
    (9122, "2026 - EVT - Local Meetups", STUB_EVENTS_FOLDER, "Marketing Folder"),
)
# (type, channel, status) by kind of program.
_STUB_KINDS = {
    "event": ("Event", STUB_EVENTS_CHANNEL, None),
    "webinar": ("EventWithWebinar", "Webinar", None),
    "content": ("Default", "Content", None),
    "email": ("Email", "Email Send", "unlocked"),
    "nurture": ("Engagement", "Nurture", "on"),
}
# The program ids the rest of the suite uses, so a Check against them finds a program.
_STUB_NAMED_PROGRAMS = (
    (1001, "evt_261027_example_summit", "event", 9119),
    (STUB_PROGRAM_NO_SFDC, "evt_261030_partner_meetup", "event", 9119),
    (1, "eml_2026_newsletter", "email", 9109),
    (2, "nur_2026_welcome", "nurture", 9109),
    (7, "web_260312_example_webinar", "webinar", 9105),
    (9, "cnt_2026_whitepaper", "content", 9106),
    (12, "evt_260610_example_roadshow", "event", 9115),
    (13, "evt_260714_example_meetup", "event", 9116),
    (14, "evt_260818_example_conference", "event", 9117),
    (77, "evt_251105_example_expo", "event", 9108),
    (1234, "evt_260922_example_workshop", "event", 9118),
)
STUB_LEAD_FIELDS = {
    "id": FieldInfo("integer", None, False),
    "email": FieldInfo("email", 255, True),
    "unsubscribed": FieldInfo("boolean", None, True),
    "marketingSuspended": FieldInfo("boolean", None, True),
    **{
        name: FieldInfo("string", 255, True)
        for name in ("firstName", "lastName", "title", "company", "country", "state")
    },
    "phone": FieldInfo("phone", 255, True),
    "mobilePhone": FieldInfo("phone", 255, True),
    "Conference_Notes__c": FieldInfo("text", None, True),
    "listUploadOptIn": FieldInfo("string", 255, True),
}


def _stub_programs() -> dict[int, ProgramInfo]:
    """274 programs: the named ones above, 12 events in each month of 2026, meetups, webinars,
    content, 2025 events, and operational programs."""
    rows = list(_STUB_NAMED_PROGRAMS)
    for month in range(1, 13):
        rows += [
            (20000 + month * 100 + i, f"evt_26{month:02d}{i + 1:02d}_event_{i + 1}", "event",
             9109 + month)
            for i in range(12)
        ]
    rows += [(29000 + i, f"evt_2026_meetup_{i + 1}", "event", 9122) for i in range(4)]
    rows += [(30000 + i, f"web_2026_webinar_{i + 1}", "webinar", 9105) for i in range(40)]
    rows += [(31000 + i, f"cnt_2026_content_{i + 1}", "content", 9106) for i in range(30)]
    rows += [(32000 + i, f"evt_2025_event_{i + 1}", "event", 9108) for i in range(30)]
    rows += [(33000 + i, f"eml_ops_{i + 1}", "email", 9109) for i in range(10)]
    rows += [(33100 + i, f"nur_ops_{i + 1}", "nurture", 9109) for i in range(5)]
    programs = {}
    for program_id, name, kind, folder_id in rows:
        type_, channel, status = _STUB_KINDS[kind]
        linked = channel == STUB_EVENTS_CHANNEL and program_id != STUB_PROGRAM_NO_SFDC
        programs[program_id] = ProgramInfo(
            id=program_id,
            name=name,
            type=type_,
            channel=channel,
            status=status,
            workspace="Default",
            folder_id=folder_id,
            folder_type="Folder",
            url=f"https://app.marketo.invalid/#PG{program_id}A1",
            sfdc_id=f"701{program_id:015d}" if linked else None,
            sfdc_name=name if linked else None,
            updated_at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(hours=program_id % 7919),
        )
    return programs


def _stub_folders(programs: Mapping[int, ProgramInfo]) -> list[FolderInfo]:
    """Every folder, then every program as a node under its folder, as Get Folders lists
    them."""
    paths: dict[int, str] = {}
    nodes = []
    for folder_id, name, parent_id, folder_type in _STUB_FOLDERS:
        paths[folder_id] = f"{paths.get(parent_id, '')}/{name}"
        nodes.append(
            FolderInfo(folder_id, name, "Folder", paths[folder_id], parent_id, folder_type)
        )
    for p in programs.values():
        path = f"{paths[p.folder_id]}/{p.name}"
        nodes.append(FolderInfo(p.id, p.name, "Program", path, p.folder_id, "Marketing Program"))
    return nodes


class StubMarketoClient:
    """In-memory Marketo for tests and local development; hosted environments refuse it here as
    well as at boot. Every operation succeeds by default with deterministic ids (1, 2, ... per
    instance). Scripted behavior:

    - `fail_next(operation, error)` queues a MarketoError for that operation's next call.
    - `add_person(email)` seeds a person; seeding one email twice makes lookups ambiguous.
    - Email domains: `skip-<code>.example` fails that record with <code>;
      `unsubscribed.example` and `suspended.example` create people with that flag set.

    Calls scanme never makes (delete, unsubscribe; MKT-6) raise and are still recorded.

    Asset reads answer from `programs`, `folders`, `channels`, and `lead_fields`, a fresh copy
    of the fixture above per instance, so a test can add or remove what it needs."""

    name = "stub"

    def __init__(self) -> None:
        if is_hosted(settings):
            raise RuntimeError("the Marketo stub is for tests and local development only")
        self.fingerprint = _fingerprint("stub:", settings)
        self.calls: list[str] = []
        self.before_call: Callable[[], Awaitable[None]] | None = None
        self.people: dict[int, dict[str, object]] = {}
        self.memberships: dict[tuple[int, int], str] = {}
        self._faults: dict[str, deque[MarketoError]] = {op: deque() for op in _OPERATIONS}
        self._next_id = 1
        self._closed = False
        self.programs = _stub_programs()
        self.folders = _stub_folders(self.programs)
        self.channels = {
            name: ChannelInfo(name, tuple(ChannelStatus(*status) for status in statuses))
            for name, statuses in _STUB_CHANNELS.items()
        }
        self.lead_fields = dict(STUB_LEAD_FIELDS)

    def fail_next(self, operation: str, error: MarketoError) -> None:
        if operation not in _OPERATIONS:
            raise ValueError(f"unknown stub operation: {operation!r}")
        self._faults[operation].append(error)

    def add_person(
        self, email: str, *, unsubscribed: bool = False, marketing_suspended: bool = False
    ) -> MarketoPerson:
        lead_id = self._next_id
        self._next_id += 1
        self.people[lead_id] = {
            "email": email.strip().lower(),
            "unsubscribed": unsubscribed,
            "marketingSuspended": marketing_suspended,
        }
        return self._person(lead_id)

    def _person(self, lead_id: int) -> MarketoPerson:
        p = self.people[lead_id]
        return MarketoPerson(
            id=lead_id,
            email=str(p["email"]),
            unsubscribed=bool(p["unsubscribed"]),
            marketing_suspended=bool(p["marketingSuspended"]),
        )

    def _ids_for(self, email: str) -> list[int]:
        email = email.strip().lower()
        return [i for i, p in self.people.items() if p["email"] == email]

    async def _call(self, operation: str, size: int) -> None:
        if self._closed:
            raise RuntimeError("the Marketo client is closed")
        if size > MAX_BATCH_RECORDS:
            raise ValueError(f"at most {MAX_BATCH_RECORDS} records per Marketo request")
        if self.before_call is not None:
            await self.before_call()
        self.calls.append(operation)
        if self._faults[operation]:
            raise self._faults[operation].popleft()

    @staticmethod
    def _skip_code(email: str) -> str | None:
        match = _SKIP_DOMAIN.fullmatch(email.rpartition("@")[2].lower())
        return match.group(1) if match else None

    def _write(self, lead_id: int, record: Mapping[str, object]) -> None:
        fields = {k: v for k, v in record.items() if k != "id"}
        if "email" in fields:
            fields["email"] = str(fields["email"]).strip().lower()
        self.people[lead_id].update(fields)

    async def lookup(self, emails: Sequence[str]) -> list[MarketoPerson]:
        await self._call("lookup", len(emails))
        wanted = {e.strip().lower() for e in emails}
        return [self._person(i) for i, p in sorted(self.people.items()) if p["email"] in wanted]

    async def upsert_by_email(self, records: Sequence[Mapping[str, object]]) -> list[UpsertResult]:
        await self._call("upsert_by_email", len(records))
        results = []
        for record in records:
            email = str(record["email"])
            if code := self._skip_code(email):
                results.append(UpsertResult(status="failed", code=code))
                continue
            ids = self._ids_for(email)
            if len(ids) > 1:
                results.append(UpsertResult(status="failed", code="1007"))
                continue
            if ids:
                status, lead_id = "updated", ids[0]
            else:
                domain = email.rpartition("@")[2].lower()
                lead_id = self.add_person(
                    email,
                    unsubscribed=domain == "unsubscribed.example",
                    marketing_suspended=domain == "suspended.example",
                ).id
                status = "created"
            self._write(lead_id, record)
            results.append(UpsertResult(status=status, lead_id=lead_id))
        return results

    async def update_by_id(self, records: Sequence[Mapping[str, object]]) -> list[UpsertResult]:
        await self._call("update_by_id", len(records))
        results = []
        for record in records:
            lead_id = int(record["id"])
            if code := self._skip_code(str(record.get("email", ""))):
                results.append(UpsertResult(status="failed", code=code))
            elif lead_id not in self.people:
                results.append(UpsertResult(status="failed", code="1004"))
            else:
                self._write(lead_id, record)
                results.append(UpsertResult(status="updated", lead_id=lead_id))
        return results

    async def set_program_status(
        self, program_id: int, status_name: str, lead_ids: Sequence[int]
    ) -> list[MembershipResult]:
        await self._call("set_program_status", len(lead_ids))
        results = []
        for lead_id in lead_ids:
            key = (program_id, lead_id)
            if lead_id not in self.people:
                results.append(MembershipResult(lead_id=lead_id, status="failed", code="1004"))
            elif self.memberships.get(key) == status_name:
                results.append(
                    MembershipResult(lead_id=lead_id, status="already_at_or_past", code="1037")
                )
            else:
                self.memberships[key] = status_name
                results.append(MembershipResult(lead_id=lead_id, status="applied"))
        return results

    async def check(self, program_id: int, status_name: str) -> CheckedProgram:
        await self._call("check", 0)
        program = self.programs.get(program_id)
        if program is None:  # as live: no result for an unknown program id
            raise MarketoError("program_not_found")
        if program.channel not in self.channels:  # as live: no result for the channel
            raise MarketoError("channel_not_found")
        return CheckedProgram(program, self.channels[program.channel])

    async def _read(self, operation: str) -> bool:
        """One asset read. A queued 702 ("no data found") answers as the live client's `_read`
        does, with no data: False."""
        try:
            await self._call(operation, 0)
        except MarketoError as exc:
            if exc.code != "702":
                raise
            return False
        return True

    async def get_program(self, program_id: int) -> ProgramInfo:
        if not _is_id(program_id):
            raise ValueError("program_id must be a positive integer")
        if not await self._read("get_program") or program_id not in self.programs:
            raise MarketoError("program_not_found")
        return self.programs[program_id]

    async def browse_programs(
        self, offset: int = 0, max_return: int = MAX_ASSET_PAGE, *, folder_id: int | None = None
    ) -> list[ProgramInfo]:
        _check_page(offset, max_return, folder_id)
        if not await self._read("browse_programs"):
            return []
        programs = [
            replace(p, sfdc_id=None, sfdc_name=None)  # as live: Browse sends no sfdc fields
            for _, p in sorted(self.programs.items())
            if folder_id is None or (p.folder_type, p.folder_id) == ("Folder", folder_id)
        ]
        return programs[offset : offset + max_return]

    async def list_folders(self, root_id: int, max_depth: int) -> list[FolderInfo]:
        """Paged as live: one call per MAX_ASSET_PAGE nodes until a page is short, and a tree
        past _MAX_FOLDER_PAGES full pages is `malformed`."""
        _check_folder_args(root_id, max_depth)
        found = [n for n in self.folders if n.type == "Folder" and n.id == root_id]
        level = found
        for _ in range(max_depth):
            parents = {n.id for n in level if n.type == "Folder"}
            level = [n for n in self.folders if n.parent_id in parents]
            found += level
        for page in range(_MAX_FOLDER_PAGES + 1):
            if not await self._read("list_folders"):
                return found[: page * MAX_ASSET_PAGE]
            if page == _MAX_FOLDER_PAGES and len(found) > page * MAX_ASSET_PAGE:
                break  # the page that had to be empty is not
            if len(found) < (page + 1) * MAX_ASSET_PAGE:
                return found
        raise _malformed()

    async def get_channel(self, name: str) -> ChannelInfo:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("a channel name is required")
        if _UNSAFE_URL.search(name):
            raise MarketoError("unsupported_channel_name")
        if not await self._read("get_channel") or name not in self.channels:
            raise MarketoError("channel_not_found")
        return self.channels[name]

    async def describe_lead_fields(self) -> dict[str, FieldInfo]:
        await self._call("describe_lead_fields", 0)
        return dict(self.lead_fields)

    async def aclose(self) -> None:
        self._closed = True

    async def delete(self, *args: object, **kwargs: object) -> None:
        self.calls.append("delete")
        raise RuntimeError("scanme never deletes people in Marketo (MKT-6)")

    async def unsubscribe(self, *args: object, **kwargs: object) -> None:
        self.calls.append("unsubscribe")
        raise RuntimeError("scanme never unsubscribes people in Marketo (MKT-6)")


# --- the live client ------------------------------------------------------------------------ #

# Every Marketo request has a deadline; Check as a whole has a shorter one, because an admin
# waits on it (spec MKT-1). They are asyncio deadlines, so they bound DNS and TLS too.
CALL_TIMEOUT = 30.0
CHECK_TIMEOUT = 15.0
# A cached token is dropped this long before the expiry Marketo states.
TOKEN_SKEW_SECONDS = 60.0

_TOKEN_PATH = "/identity/oauth/token"
_LEADS_PATH = "/rest/v1/leads.json"
_MEMBERS_PATH = "/rest/v1/programs/{}/members/status.json"
_PROGRAM_PATH = "/rest/asset/v1/program/{}.json"
_PROGRAMS_PATH = "/rest/asset/v1/programs.json"
_FOLDERS_PATH = "/rest/asset/v1/folders.json"
_CHANNEL_PATH = "/rest/asset/v1/channel/byName.json"
_DESCRIBE_PATH = "/rest/v1/leads/describe2.json"
_LOOKUP_FIELDS = "id,email,unsubscribed,marketingSuspended"
# More than 1000 matches is a 1003, so four pages of 300 hold any sound answer; a fifth allows
# for an empty last page. A server that keeps paging after that is not understood.
_MAX_LOOKUP_PAGES = 5
# 5000 folders and programs under one root. One more page is read, which must be empty: it is
# how a tree of exactly 5000 ends. A tree past that is refused as not understood, like a lookup
# that keeps paging.
_MAX_FOLDER_PAGES = 25
_TOKEN_CODES = frozenset({"601", "602"})
# Parsed defensively, as in core/oidc.py: an unexpected body is `malformed`, never a crash.
_PARSE_ERRORS = (ValueError, KeyError, TypeError, AttributeError, RecursionError)
_UNSAFE_URL = re.compile(r"(?i)access(?:_|%5f)token|client(?:_|%5f)secret|@|%40")


class UnsafeRequestError(RuntimeError):
    """A request that would carry a credential or an email in its URL. The request hook raises
    it before anything is sent. It is a programming error, never retried, and its message names
    no part of the URL."""


async def _refuse_unsafe_url(request: httpx.Request) -> None:
    if _UNSAFE_URL.search(str(request.url)):
        raise UnsafeRequestError("refusing a Marketo request with a credential or email in its URL")


def _require_live_settings(s: Settings) -> None:
    if problems := live_marketo_problems(s):
        raise ValueError("; ".join(problems))


def _malformed() -> MarketoError:
    return MarketoError("malformed")


def _is_id(value: object) -> bool:
    return type(value) is int and value > 0  # not a bool, not a numeric string


def _check_size(count: int) -> None:
    if count > MAX_BATCH_RECORDS:
        raise ValueError(f"at most {MAX_BATCH_RECORDS} records per Marketo request")


def _check_page(offset: int, max_return: int, folder_id: int | None = None) -> None:
    if type(offset) is not int or offset < 0:
        raise ValueError("offset must be a non-negative integer")
    if type(max_return) is not int or not 1 <= max_return <= MAX_ASSET_PAGE:
        raise ValueError(f"max_return must be from 1 to {MAX_ASSET_PAGE}")
    if folder_id is not None and not _is_id(folder_id):
        raise ValueError("folder_id must be a positive integer")


def _check_folder_args(root_id: int, max_depth: int) -> None:
    if not _is_id(root_id):
        raise ValueError("root_id must be a positive integer")
    if type(max_depth) is not int or max_depth < 0:
        raise ValueError("max_depth must be a non-negative integer")


def _first_code(entries: object) -> str:
    """The first entry's code from an `errors` or `reasons` list, through the code table (free
    text in the code slot becomes `unknown`); `malformed` when there is none."""
    if isinstance(entries, list) and entries and isinstance(entries[0], Mapping):
        if "code" in entries[0]:
            return MarketoError(entries[0]["code"]).code
    return "malformed"


def _envelope_code(payload: Mapping[str, object]) -> str | None:
    """None on success, else the error code. Codes 1002 and 1003 can come here as well as in a
    record's reasons (lookup reports "Too many results" as 1003 in the envelope)."""
    success = payload.get("success")
    if success is True:
        return None
    if success is False:
        return _first_code(payload.get("errors"))
    return "malformed"


def _in_order(
    payload: Mapping[str, object], count: int, *, require_seq: bool = False
) -> list[Mapping[str, object]]:
    """The result entries in request order: by `seq` when Marketo sends it, else as listed. One
    entry per input, or the whole answer is malformed: a record whose outcome is unknown may
    have been written."""
    result = payload.get("result")
    if (
        not isinstance(result, list)
        or len(result) != count
        or not all(isinstance(entry, Mapping) for entry in result)
    ):
        raise _malformed()
    seqs = [entry.get("seq") for entry in result]
    if not require_seq and all(seq is None for seq in seqs):
        return result
    if sorted(seq for seq in seqs if type(seq) is int) != list(range(count)):
        raise _malformed()
    return sorted(result, key=lambda entry: entry["seq"])


def _people(payload: Mapping[str, object]) -> list[MarketoPerson]:
    """A suppression flag Marketo did not answer is never read as false: the answer is
    malformed, and the caller holds the lead instead of pushing a person who may be
    suppressed."""
    result = payload.get("result")
    if not isinstance(result, list):
        raise _malformed()
    people = []
    for entry in result:
        if not isinstance(entry, Mapping):
            raise _malformed()
        lead_id, email = entry.get("id"), entry.get("email")
        unsubscribed, suspended = entry.get("unsubscribed"), entry.get("marketingSuspended")
        if not (
            _is_id(lead_id)
            and isinstance(email, str)
            and type(unsubscribed) is bool
            and type(suspended) is bool
        ):
            raise _malformed()
        people.append(MarketoPerson(lead_id, email, unsubscribed, suspended))
    return people


def _upsert_result(entry: Mapping[str, object]) -> UpsertResult:
    status = entry.get("status")
    if status in ("created", "updated"):
        if not _is_id(entry.get("id")):
            raise _malformed()
        return UpsertResult(status=status, lead_id=entry["id"])
    if status == "skipped":  # not written; the reason's code is kept, its text is not
        return UpsertResult(status="failed", code=_first_code(entry.get("reasons")))
    raise _malformed()


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _flag(value: object) -> bool | None:
    return value if type(value) is bool else None


def _node_type(value: object) -> Literal["Folder", "Program"] | None:
    # Adobe's examples write the type as both "Folder" and "FOLDER".
    if isinstance(value, str) and value.lower() in ("folder", "program"):
        return "Folder" if value.lower() == "folder" else "Program"
    return None


# Marketo's folderType labels for a program node (Adobe's FolderResponse enum); any other
# label (Zone, Marketing Folder, Design Studio types) is a folder.
_PROGRAM_FOLDER_TYPES = frozenset(
    {"Marketing Program", "Marketing Event", "Nurture Program", "Email Batch Program"}
)


def _timestamp(value: object) -> datetime | None:
    """Adobe's examples write `2015-05-21T22:45:13Z+0000`. That form and ISO 8601 with an
    offset parse; anything else is None."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.removesuffix("+0000") if "Z+" in value else value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _program(entry: object) -> ProgramInfo:
    """An id, name, type, channel, and parent folder are required; the rest is optional. The
    parent's id is `folder.value` in Adobe's examples and `folder.id` in its Swagger file."""
    if not isinstance(entry, Mapping) or not isinstance(folder := entry.get("folder"), Mapping):
        raise _malformed()
    folder_id = folder.get("value", folder.get("id"))
    folder_type = _node_type(folder.get("type"))
    name, kind, channel = entry.get("name"), entry.get("type"), entry.get("channel")
    if not (
        _is_id(entry.get("id"))
        and _is_id(folder_id)
        and folder_type
        and all(isinstance(v, str) and v for v in (name, kind, channel))
    ):
        raise _malformed()
    return ProgramInfo(
        id=entry["id"],
        name=name,
        type=kind,
        channel=channel,
        status=_text(entry.get("status")),
        workspace=_text(entry.get("workspace")),
        folder_id=folder_id,
        folder_type=folder_type,
        url=_text(entry.get("url")),
        sfdc_id=_text(entry.get("sfdcId")),
        sfdc_name=_text(entry.get("sfdcName")),
        updated_at=_timestamp(entry.get("updatedAt")),
    )


def _folder(entry: object) -> FolderInfo:
    """`folderId` ({id, type}) names the node; `parent` is null at a root. When folderId's type
    is neither Folder nor Program, the node's folderType decides."""
    if not isinstance(entry, Mapping) or not isinstance(ref := entry.get("folderId"), Mapping):
        raise _malformed()
    folder_type, parent = _text(entry.get("folderType")), entry.get("parent")
    kind = _node_type(ref.get("type"))
    if kind is None and folder_type is not None:
        kind = "Program" if folder_type in _PROGRAM_FOLDER_TYPES else "Folder"
    if not (_is_id(ref.get("id")) and kind):
        raise _malformed()
    if parent is not None and not (isinstance(parent, Mapping) and _is_id(parent.get("id"))):
        raise _malformed()
    return FolderInfo(
        id=ref["id"],
        name=_text(entry.get("name")),
        type=kind,
        path=_text(entry.get("path")),
        parent_id=parent["id"] if parent is not None else None,
        folder_type=folder_type,
    )


def _channel(entry: object) -> ChannelInfo:
    if not isinstance(entry, Mapping):
        raise _malformed()
    name, statuses = entry.get("name"), entry.get("progressionStatuses")
    if not (isinstance(name, str) and name and isinstance(statuses, list)):
        raise _malformed()
    parsed = []
    for status in statuses:
        if not (isinstance(status, Mapping) and _text(status.get("name"))):
            raise _malformed()
        step = status.get("step")
        parsed.append(
            ChannelStatus(
                name=status["name"],
                step=step if type(step) is int else None,
                success=_flag(status.get("success")),
                hidden=_flag(status.get("hidden")),
            )
        )
    return ChannelInfo(name=name, statuses=tuple(parsed))


def _parsed[T](parse: Callable[[object], T], entry: object) -> T | None:
    """What a Check read, for the cache only: an answer the strict parser refuses is None."""
    try:
        return parse(entry)
    except MarketoError:
        return None


def _lead_fields(payload: Mapping[str, object]) -> dict[str, FieldInfo]:
    """A field row with no name is skipped: there is nothing to key it by."""
    result = payload.get("result")
    if not (isinstance(result, list) and result and isinstance(result[0], Mapping)):
        raise _malformed()
    rows = result[0].get("fields")
    if not isinstance(rows, list) or not all(isinstance(row, Mapping) for row in rows):
        raise _malformed()
    fields = {}
    for row in rows:
        if name := _text(row.get("name")):
            length = row.get("length")
            fields[name] = FieldInfo(
                data_type=_text(row.get("dataType")),
                length=length if type(length) is int and length > 0 else None,
                updateable=row.get("updateable") is True,
            )
    return fields


def _asset_page(payload: Mapping[str, object], max_return: int) -> list[object]:
    """One browse page. An empty page comes with no `result` at all (and a warning)."""
    result = payload.get("result")
    if result is None:
        return []
    if not isinstance(result, list) or len(result) > max_return:
        raise _malformed()
    return result


class LiveMarketoClient:
    """Marketo's REST API (spec MKT-1) through the httpx client it is given, which it then owns
    and closes. Constructing it sends nothing; the token is fetched on first use.

    Every request goes through `_send`: the `before_call` hook, one entry in `calls`, a
    CALL_TIMEOUT deadline, the URL hook, and the HTTP and JSON layers. `_call` adds the bearer
    token and the envelope layer, and refetches the token once on 601/602. The client retries
    nothing else and never sleeps: backoff belongs to the caller (`next_attempt_at`), so
    606/607/615 are raised at once. Only
    httpx errors, the deadline, and parse errors are caught. Each becomes a MarketoError that is
    raised after its `except` block ends, so the error has no cause or context to print."""

    name = "live"

    def __init__(
        self,
        s: Settings,
        http: httpx.AsyncClient,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        _require_live_settings(s)
        self.fingerprint = _fingerprint("", s)
        self.calls: list[str] = []
        self.before_call: Callable[[], Awaitable[None]] | None = None
        self.call_timeout = CALL_TIMEOUT
        self.check_timeout = CHECK_TIMEOUT
        self._base = s.marketo_base_url.strip().rstrip("/")
        self._credentials = {
            "grant_type": "client_credentials",
            "client_id": s.marketo_client_id.strip(),
            "client_secret": s.marketo_client_secret.strip(),
        }
        self._http = http
        # Last, so the hook also sees what the caller's own hooks changed.
        hooks = http.event_hooks
        http.event_hooks = {**hooks, "request": [*hooks["request"], _refuse_unsafe_url]}
        self._clock = clock
        self._token: str | None = None
        self._token_expires = 0.0
        self._token_lock = asyncio.Lock()
        self._closed = False

    async def _send(
        self,
        operation: str,
        method: str,
        path: str,
        *,
        token: str | None = None,
        params: Mapping[str, str] | None = None,
        data: Mapping[str, str] | None = None,
        payload: Mapping[str, object] | None = None,
    ) -> Mapping[str, object]:
        if self._closed:
            raise RuntimeError("the Marketo client is closed")
        headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
        content = None
        if payload is not None:
            # Encoded here, the way chunk_records measures it, so the size bound is exact.
            content = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
            headers["Content-Type"] = "application/json"
        if self.before_call is not None:
            await self.before_call()
        self.calls.append(operation)
        failure = None
        try:
            async with asyncio.timeout(self.call_timeout):
                response = await self._http.request(
                    method,
                    self._base + path,
                    params=params,
                    data=data,
                    content=content,
                    headers=headers,
                )
        except (TimeoutError, httpx.TimeoutException):
            failure = "timeout"
        except httpx.HTTPError:
            failure = "connection"
        if failure:
            raise MarketoError(failure, operation)
        if response.status_code >= 500:
            raise MarketoError("http_5xx", operation)
        if not 200 <= response.status_code < 300:
            raise MarketoError("http_status", operation)
        try:
            body = response.json()
        except _PARSE_ERRORS:
            body = None
        if not isinstance(body, Mapping):
            raise _malformed()
        return body

    async def _access_token(self) -> str:
        """The cached token, or a new one (one request at a time). The credentials go in a form
        body, never in the URL; the token goes in the Authorization header only, because Adobe
        removed the access_token query parameter on 2026-08-31."""
        async with self._token_lock:
            if self._token is not None and self._clock() < self._token_expires:
                return self._token
            payload = await self._send("token", "POST", _TOKEN_PATH, data=self._credentials)
            token, expires_in = payload.get("access_token"), payload.get("expires_in")
            if not (isinstance(token, str) and token) or type(expires_in) is not int:
                raise _malformed()
            self._token = token
            self._token_expires = self._clock() + expires_in - TOKEN_SKEW_SECONDS
            return token

    def _forget(self, token: str) -> None:
        if self._token == token:  # a concurrent call may already have fetched a new one
            self._token = None

    async def _call(
        self, operation: str, method: str, path: str, **request: object
    ) -> Mapping[str, object]:
        token = await self._access_token()
        payload = await self._send(operation, method, path, token=token, **request)
        code = _envelope_code(payload)
        if code in _TOKEN_CODES:
            self._forget(token)
            token = await self._access_token()
            payload = await self._send(operation, method, path, token=token, **request)
            code = _envelope_code(payload)
        if code is not None:
            raise MarketoError(code)
        return payload

    async def lookup(self, emails: Sequence[str]) -> list[MarketoPerson]:
        """POST with _method=GET: the emails go in the form body, never in the URL. Pages are
        followed until Marketo sends no nextPageToken. Every match is returned, so a caller sees
        an ambiguous email as two people."""
        _check_size(len(emails))
        if any("," in email for email in emails):
            raise ValueError("an email with a comma cannot be looked up (filterValues uses commas)")
        if not emails:
            return []
        form = {
            "filterType": "email",
            "filterValues": ",".join(emails),
            "fields": _LOOKUP_FIELDS,
            "batchSize": str(MAX_BATCH_RECORDS),
        }
        people: list[MarketoPerson] = []
        seen: set[str] = set()
        for _ in range(_MAX_LOOKUP_PAGES):
            payload = await self._call(
                "lookup", "POST", _LEADS_PATH, params={"_method": "GET"}, data=form
            )
            people += _people(payload)
            page = payload.get("nextPageToken")
            if page is None:
                return people
            if not isinstance(page, str) or not page or page in seen:
                raise _malformed()
            seen.add(page)
            form = {**form, "nextPageToken": page}
        raise _malformed()

    async def upsert_by_email(self, records: Sequence[Mapping[str, object]]) -> list[UpsertResult]:
        if any("id" in record for record in records):
            raise ValueError("records with a Marketo id go through update_by_id")
        if not all(isinstance(r.get("email"), str) and r["email"].strip() for r in records):
            raise ValueError("every upsert_by_email record needs an email")
        return await self._push(
            "upsert_by_email", {"action": "createOrUpdate", "lookupField": "email"}, records
        )

    async def update_by_id(self, records: Sequence[Mapping[str, object]]) -> list[UpsertResult]:
        """Adobe documents `id` in each record with updateOnly, and no lookupField=id, so the
        request carries no lookupField. 1004 (no such person) comes back per record."""
        if not all(_is_id(record.get("id")) for record in records):
            raise ValueError("every update_by_id record needs a Marketo id")
        results = await self._push("update_by_id", {"action": "updateOnly"}, records)
        # A result for another person means the request did not match on id as intended.
        for result, record in zip(results, records, strict=True):
            if result.lead_id is not None and result.lead_id != record["id"]:
                raise _malformed()
        return results

    async def _push(
        self,
        operation: str,
        envelope: Mapping[str, str],
        records: Sequence[Mapping[str, object]],
    ) -> list[UpsertResult]:
        if not records:
            return []
        # Splitting here would lose the first requests' outcomes if a later one failed, so the
        # caller splits and records each request's results.
        if len(chunk_records(records)) != 1:
            raise ValueError("over 300 records or 900 KB: split the records with chunk_records")
        payload = await self._call(
            operation,
            "POST",
            _LEADS_PATH,
            payload={**envelope, "input": [dict(record) for record in records]},
        )
        return [_upsert_result(entry) for entry in _in_order(payload, len(records))]

    async def set_program_status(
        self, program_id: int, status_name: str, lead_ids: Sequence[int]
    ) -> list[MembershipResult]:
        """Results correlate by `seq`. 1037 (already at or past the status) is reported as
        `already_at_or_past`, not `applied`; any other skip is a failure with its code."""
        if not _is_id(program_id):
            raise ValueError("program_id must be a positive integer")
        if not isinstance(status_name, str) or not status_name.strip():
            raise ValueError("status_name is required")
        if not all(_is_id(lead_id) for lead_id in lead_ids):
            raise ValueError("lead ids must be positive integers")
        _check_size(len(lead_ids))
        if not lead_ids:
            return []
        payload = await self._call(
            "set_program_status",
            "POST",
            _MEMBERS_PATH.format(program_id),
            payload={"statusName": status_name, "input": [{"leadId": i} for i in lead_ids]},
        )
        results = []
        entries = _in_order(payload, len(lead_ids), require_seq=True)
        for lead_id, entry in zip(lead_ids, entries, strict=True):
            if entry.get("leadId", lead_id) != lead_id:
                raise _malformed()
            status = entry.get("status")
            if status in ("created", "updated"):
                results.append(MembershipResult(lead_id=lead_id, status="applied"))
            elif status == "skipped":
                code = _first_code(entry.get("reasons"))
                outcome = "already_at_or_past" if code == "1037" else "failed"
                results.append(MembershipResult(lead_id=lead_id, status=outcome, code=code))
            else:
                raise _malformed()
        return results

    async def check(self, program_id: int, status_name: str) -> CheckedProgram:
        """Read the program, then its channel by name, and confirm that the status is one of the
        channel's. CHECK_TIMEOUT bounds the whole Check, a token request included."""
        if not _is_id(program_id):
            raise ValueError("program_id must be a positive integer")
        timed_out = False
        try:
            async with asyncio.timeout(self.check_timeout):
                return await self._check(program_id, status_name)
        except TimeoutError:
            timed_out = True
        if timed_out:
            raise MarketoError("timeout")

    async def _check(self, program_id: int, status_name: str) -> CheckedProgram:
        payload = await self._call("check", "GET", _PROGRAM_PATH.format(program_id))
        programs = payload.get("result")
        if not programs:
            raise MarketoError("program_not_found")
        if not isinstance(programs, list) or not isinstance(programs[0], Mapping):
            raise _malformed()
        channel = programs[0].get("channel")
        if not isinstance(channel, str) or not channel:
            raise _malformed()
        if _UNSAFE_URL.search(channel):
            # The URL hook would refuse the request; a Check reports it as a code instead.
            raise MarketoError("unsupported_channel_name")
        payload = await self._call("check", "GET", _CHANNEL_PATH, params={"Name": channel})
        channels = payload.get("result")
        if not channels:
            raise MarketoError("channel_not_found")
        if not isinstance(channels, list) or not isinstance(channels[0], Mapping):
            raise _malformed()
        statuses = channels[0].get("progressionStatuses")
        if not isinstance(statuses, list):
            raise _malformed()
        names = {
            s.get("name")
            for s in statuses
            if isinstance(s, Mapping) and isinstance(s.get("name"), str)
        }
        if status_name not in names:
            raise MarketoError("status_not_found")
        program, channel = _parsed(_program, programs[0]), _parsed(_channel, channels[0])
        if program is not None and program.id != program_id:
            program = None
        return CheckedProgram(program, channel)

    async def _read(
        self, operation: str, path: str, params: Mapping[str, str] | None = None
    ) -> Mapping[str, object]:
        """An asset GET. Its "no data found" answer (702) reads as an empty result."""
        try:
            return await self._call(operation, "GET", path, params=params)
        except MarketoError as exc:
            if exc.code != "702":
                raise
        return {}

    async def get_program(self, program_id: int) -> ProgramInfo:
        if not _is_id(program_id):
            raise ValueError("program_id must be a positive integer")
        programs = (await self._read("get_program", _PROGRAM_PATH.format(program_id))).get(
            "result"
        )
        if not programs:
            raise MarketoError("program_not_found")
        if not isinstance(programs, list):
            raise _malformed()
        program = _program(programs[0])
        if program.id != program_id:  # an answer about another program is not understood
            raise _malformed()
        return program

    async def browse_programs(
        self, offset: int = 0, max_return: int = MAX_ASSET_PAGE, *, folder_id: int | None = None
    ) -> list[ProgramInfo]:
        """`folder_id` sends filterType=folderId, which Adobe's guide does not document (its
        Swagger file lists the value); a live instance returned the folder's direct children."""
        _check_page(offset, max_return, folder_id)
        params = {"offset": str(offset), "maxReturn": str(max_return)}
        if folder_id is not None:
            params |= {"filterType": "folderId", "filterValues": str(folder_id)}
        payload = await self._read("browse_programs", _PROGRAMS_PATH, params=params)
        return [_program(entry) for entry in _asset_page(payload, max_return)]

    async def list_folders(self, root_id: int, max_depth: int) -> list[FolderInfo]:
        """Pages until one is short. Past _MAX_FOLDER_PAGES full pages, only an empty page ends
        the tree; anything more is `malformed`."""
        _check_folder_args(root_id, max_depth)
        root = json.dumps({"id": root_id, "type": "Folder"}, separators=(",", ":"))
        folders: list[FolderInfo] = []
        for page in range(_MAX_FOLDER_PAGES + 1):
            payload = await self._read(
                "list_folders",
                _FOLDERS_PATH,
                params={
                    "root": root,
                    "maxDepth": str(max_depth),
                    "maxReturn": str(MAX_ASSET_PAGE),
                    "offset": str(page * MAX_ASSET_PAGE),
                },
            )
            entries = _asset_page(payload, MAX_ASSET_PAGE)
            if page == _MAX_FOLDER_PAGES and entries:
                break
            folders += [_folder(entry) for entry in entries]
            if len(entries) < MAX_ASSET_PAGE:
                return folders
        raise _malformed()

    async def get_channel(self, name: str) -> ChannelInfo:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("a channel name is required")
        if _UNSAFE_URL.search(name):
            raise MarketoError("unsupported_channel_name")
        channels = (await self._read("get_channel", _CHANNEL_PATH, params={"Name": name})).get(
            "result"
        )
        if not channels:
            raise MarketoError("channel_not_found")
        if not isinstance(channels, list):
            raise _malformed()
        return _channel(channels[0])

    async def describe_lead_fields(self) -> dict[str, FieldInfo]:
        return _lead_fields(await self._call("describe_lead_fields", "GET", _DESCRIBE_PATH))

    async def aclose(self) -> None:
        self._closed = True
        await self._http.aclose()


def get_marketo_client() -> MarketoClient | None:
    """The configured client, or None when Marketo is disabled, with the call budgets as its
    `before_call` hook. Every client of a process shares one 20-second window, so the worker's
    spans its runs and the API's spans its Checks. The worker holds one client for its lifetime
    (arq on_startup/on_shutdown)."""
    client: MarketoClient
    if settings.marketo_provider == "stub":
        client = StubMarketoClient()
    elif settings.marketo_provider == "live":
        _require_live_settings(settings)  # before an HTTP client exists that would need closing
        # httpx's own timeout is a backstop; asyncio.timeout bounds each call (CALL_TIMEOUT).
        client = LiveMarketoClient(settings, httpx.AsyncClient(timeout=CALL_TIMEOUT))
    else:
        return None
    from app.core import marketo_budget  # it imports this module

    client.before_call = marketo_budget.CallBudget(
        settings.marketo_calls_per_20s,
        settings.marketo_daily_call_budget,
        window=marketo_budget.PROCESS_WINDOW,
    )
    return client


# --- log redaction -------------------------------------------------------------------------- #

# A key matches after any non-alphanumeric character, so MARKETO_CLIENT_SECRET= counts too, and
# its underscore can be percent-encoded (%5F). A secret's value runs to its closing quote
# (spaces and backslash escapes included; to the end when unclosed), or, unquoted, through
# every following word that is not the next `key=` (form and URL encodings carry no spaces).
# The separator can be percent-encoded (%3D, %3A). Every repetition starts at a fixed
# character class, so a match is linear in its length.
_SECRET_PARAM = re.compile(
    r"(?i)(?<![A-Za-z0-9])(client(?:_|%5f)secret|access(?:_|%5f)token|filterValues)"
    r"([\"']?\s*(?:[=:]|%3[ad])\s*)"
    r"(\"(?:[^\"\\]|\\.)*\"?|'(?:[^'\\]|\\.)*'?"
    r"|[^&\s\"',;}]+(?:[ \t]+[^&\s\"',;}=:]+(?=[\s&\"',;}]|$))*)"
)
_BEARER = re.compile(r"(?i)\bbearer\s+[^\s\"',;]+")
# Any token holding an @ (or its URL encoding): emails, and credentials in URLs.
# The lookbehind starts a match only at a token boundary, so each token is scanned once.
_AT_TOKEN = re.compile(
    r"(?i)(?<![^\s\"'<>()\[\]{},;&=?/])"
    r"[^\s\"'<>()\[\]{},;&=?/]*(?:@|%40)[^\s\"'<>()\[\]{},;&?/]*"
)
# Loggers that see Marketo traffic. arq is here because its job-failure line repeats the
# exception text, and arq's logger does not propagate to the root handler. uvicorn.error is
# here for the same reason in the API: it logs an unhandled request exception (a Check that
# reaches Marketo, for example) through the `uvicorn` handler, not the root one.
_SCOPE = ("httpx", "httpcore", "arq", "uvicorn.error")


def redact(text: str) -> str:
    text = _SECRET_PARAM.sub(r"\1\2[redacted]", text)
    text = _BEARER.sub("Bearer [redacted]", text)
    return _AT_TOKEN.sub("[redacted]", text)


def _in_scope(name: str) -> bool:
    return name.startswith("app.core.marketo") or any(
        name == s or name.startswith(s + ".") for s in _SCOPE
    )


class RedactingFilter(logging.Filter):
    """Handler-level, so it also sees records propagated from child loggers such as
    httpcore.http11 (a logger-level filter does not). Scoped by logger name: a global email
    redaction would hide the console sign-in line that `make otp` reads. It redacts and never
    drops; if redaction fails, the record's content is withheld."""

    def filter(self, record: logging.LogRecord) -> bool:
        if not _in_scope(record.name):
            return True
        try:
            record.msg, record.args = redact(record.getMessage()), None
            if record.exc_info:
                text = "".join(traceback.format_exception(*record.exc_info)).rstrip("\n")
                record.exc_info, record.exc_text = None, redact(text)
            elif record.exc_text:
                record.exc_text = redact(record.exc_text)
            if record.stack_info:
                record.stack_info = redact(record.stack_info)
        except Exception:  # noqa: BLE001 — fail closed: an unredacted record is never emitted
            record.msg, record.args = "[log record withheld: redaction failed]", None
            record.exc_info = record.exc_text = record.stack_info = None
        return True


def install_log_redaction(*loggers: logging.Logger) -> None:
    """Attach the filter to every handler of the root logger and of `loggers` (idempotent), and
    keep httpx/httpcore at WARNING so request lines are not logged at all. Handlers added
    later are not covered: call this after the process configures logging."""
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    for logger in (logging.getLogger(), *loggers):
        for handler in logger.handlers:
            if not any(isinstance(f, RedactingFilter) for f in handler.filters):
                handler.addFilter(RedactingFilter())
