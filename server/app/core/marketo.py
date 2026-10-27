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
from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

import httpx

from app.config import Settings, settings
from app.core.guardrails import is_hosted, live_marketo_problems

# One request: at most 300 records, and 900 KB of encoded records (Adobe's limit is 1 MB; the
# rest is headroom for the request envelope).
MAX_BATCH_RECORDS = 300
MAX_BATCH_BYTES = 900 * 1024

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
    "http_5xx": ("transient", True, "Marketo server error"),
    "http_status": ("protocol", False, "unexpected HTTP status from Marketo"),
    "connection": ("transient", True, "could not reach Marketo"),
    "timeout": ("transient", True, "Marketo did not answer in time"),
    "malformed": ("protocol", False, "response not understood"),
    "program_not_found": ("config", False, "program not found"),
    "status_not_found": ("config", False, "status not found in the program's channel"),
    "unsupported_channel_name": (
        "config",
        False,
        "the program's channel name has characters scanme will not put in a URL",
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
    (A1b) enforces that."""

    def __init__(self, code: str | int):
        code = str(code)
        if code not in _CODES and not _NUMERIC_CODE.fullmatch(code):
            code = "unknown"
        self.kind, self.retryable, message = _CODES.get(code, _UNKNOWN)
        self.code = code
        super().__init__(f"Marketo {code}: {message}")
        self.__suppress_context__ = True

    def __reduce__(self):
        # Rebuild from the code, not the formatted message, so a pickled copy (arq stores a
        # failed job's exception) keeps the same code, kind, and message.
        return (type(self), (self.code,))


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

    async def check(self, program_id: int, status_name: str) -> None:
        """Raise MarketoError unless these credentials can read the program and its status."""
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
    {"lookup", "upsert_by_email", "update_by_id", "set_program_status", "check"}
)
# Test triggers live under the reserved .example TLD only, so no real address can fire one.
_SKIP_DOMAIN = re.compile(r"skip-(\d{3,4})\.example")


class StubMarketoClient:
    """In-memory Marketo for tests and local development; hosted environments refuse it here as
    well as at boot. Every operation succeeds by default with deterministic ids (1, 2, ... per
    instance). Scripted behavior:

    - `fail_next(operation, error)` queues a MarketoError for that operation's next call.
    - `add_person(email)` seeds a person; seeding one email twice makes lookups ambiguous.
    - Email domains: `skip-<code>.example` fails that record with <code>;
      `unsubscribed.example` and `suspended.example` create people with that flag set.

    Calls scanme never makes (delete, unsubscribe; MKT-6) raise and are still recorded."""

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

    async def check(self, program_id: int, status_name: str) -> None:
        await self._call("check", 0)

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
_CHANNEL_PATH = "/rest/asset/v1/channel/byName.json"
_LOOKUP_FIELDS = "id,email,unsubscribed,marketingSuspended"
# More than 1000 matches is a 1003, so four pages of 300 hold any sound answer; a fifth allows
# for an empty last page. A server that keeps paging after that is not understood.
_MAX_LOOKUP_PAGES = 5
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
            raise MarketoError(failure)
        if response.status_code >= 500:
            raise MarketoError("http_5xx")
        if not 200 <= response.status_code < 300:
            raise MarketoError("http_status")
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

    async def check(self, program_id: int, status_name: str) -> None:
        """Read the program, then its channel by name, and confirm that the status is one of the
        channel's. CHECK_TIMEOUT bounds the whole Check, a token request included."""
        if not _is_id(program_id):
            raise ValueError("program_id must be a positive integer")
        timed_out = False
        try:
            async with asyncio.timeout(self.check_timeout):
                await self._check(program_id, status_name)
        except TimeoutError:
            timed_out = True
        if timed_out:
            raise MarketoError("timeout")

    async def _check(self, program_id: int, status_name: str) -> None:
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
            raise MarketoError("status_not_found")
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
