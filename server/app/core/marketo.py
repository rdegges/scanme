"""The Marketo seam (lead pipeline spec MKT-1).

`MarketoClient` is the interface the sync worker and the portal's Check use. This module ships
the stub only: `MARKETO_PROVIDER=live` refuses to boot until the live client exists. Like the
extraction provider, a client is pure transport: it never touches the database. Callers own
eligibility, bindings, leases, and state.

Privacy: Marketo's responses can echo emails and field values, and its URLs can carry tokens.
`MarketoError` therefore holds a code and a fixed message from `_CODES`, never Marketo's text,
and the log filter below redacts secrets and emails on the loggers that see Marketo traffic.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import traceback
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

from app.config import Settings, settings
from app.core.guardrails import is_hosted

# One request: at most 300 records, and 900 KB of encoded records (Adobe's limit is 1 MB; the
# rest is headroom for the request envelope).
MAX_BATCH_RECORDS = 300
MAX_BATCH_BYTES = 900 * 1024

# code -> (kind, retryable, fixed message). The message is all scanme stores or logs.
_CODES: dict[str, tuple[str, bool, str]] = {
    "601": ("token", True, "access token invalid"),
    "602": ("token", True, "access token expired"),
    "606": ("rate_limit", True, "rate limit reached (100 calls per 20 seconds)"),
    "607": ("quota", True, "daily API quota reached"),
    "615": ("concurrency", True, "concurrent request limit reached"),
    "1001": ("record", False, "invalid value"),
    "1002": ("record", False, "missing value for a required field"),
    "1003": ("record", False, "invalid data"),
    "1004": ("record", False, "person not found"),
    "1005": ("record", False, "person already exists"),
    "1006": ("record", False, "field not found"),
    "1007": ("record", False, "more than one person matches"),
    "http_5xx": ("transient", True, "Marketo server error"),
    "connection": ("transient", True, "could not reach Marketo"),
    "timeout": ("transient", True, "Marketo did not answer in time"),
    "malformed": ("protocol", False, "response not understood"),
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

    def _call(self, operation: str, size: int) -> None:
        if self._closed:
            raise RuntimeError("the Marketo client is closed")
        if size > MAX_BATCH_RECORDS:
            raise ValueError(f"at most {MAX_BATCH_RECORDS} records per Marketo request")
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
        self._call("lookup", len(emails))
        wanted = {e.strip().lower() for e in emails}
        return [self._person(i) for i, p in sorted(self.people.items()) if p["email"] in wanted]

    async def upsert_by_email(self, records: Sequence[Mapping[str, object]]) -> list[UpsertResult]:
        self._call("upsert_by_email", len(records))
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
        self._call("update_by_id", len(records))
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
        self._call("set_program_status", len(lead_ids))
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
        self._call("check", 0)

    async def aclose(self) -> None:
        self._closed = True

    async def delete(self, *args: object, **kwargs: object) -> None:
        self.calls.append("delete")
        raise RuntimeError("scanme never deletes people in Marketo (MKT-6)")

    async def unsubscribe(self, *args: object, **kwargs: object) -> None:
        self.calls.append("unsubscribe")
        raise RuntimeError("scanme never unsubscribes people in Marketo (MKT-6)")


def get_marketo_client() -> MarketoClient | None:
    """The configured client, or None when Marketo is disabled. The worker holds one for its
    lifetime (arq on_startup/on_shutdown)."""
    if settings.marketo_provider == "stub":
        return StubMarketoClient()
    if settings.marketo_provider == "live":
        raise RuntimeError("MARKETO_PROVIDER=live: live client not yet available")
    return None


# --- log redaction -------------------------------------------------------------------------- #

_SECRET_PARAM = re.compile(
    r"(?i)\b(client_secret|access_token|filterValues)([\"']?\s*[=:]\s*[\"']?)[^&\s\"',;}]+"
)
_BEARER = re.compile(r"(?i)\bbearer\s+[^\s\"',;]+")
# Any token holding an @ (or its URL encoding): emails, and credentials in URLs.
# The lookbehind starts a match only at a token boundary, so each token is scanned once.
_AT_TOKEN = re.compile(
    r"(?i)(?<![^\s\"'<>()\[\]{},;&=?/])"
    r"[^\s\"'<>()\[\]{},;&=?/]*(?:@|%40)[^\s\"'<>()\[\]{},;&?/]*"
)
# Loggers that see Marketo traffic. arq is here because its job-failure line repeats the
# exception text, and arq's logger does not propagate to the root handler.
_SCOPE = ("httpx", "httpcore", "arq")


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
