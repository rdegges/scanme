"""Live read-only Marketo contract check (spec MKT-1; §13, PR 1 part 3). Run: `make marketo-live`.

It reads, through the real `LiveMarketoClient`: a token, Describe Lead, a lookup of one address
that cannot exist, and Check on the operator's program and status plus on an id that does not
exist. A request hook refuses every other request before it is sent, so no write can reach
the instance. `eval/marketo_smoke.py` stays the only write check.

`--probe` (`make marketo-live-probe`) reads the instance's assets instead, to settle the asset
reads' TBV facts: the channel steps of MARKETO_PROBE_CHANNEL, the type, length, and updateable
flag of each field scanme writes, program counts by type and channel, whether sfdcName,
startDate, and endDate are on up to 3 programs of each event type, the folder tree under
MARKETO_PROBE_FOLDER_ID, and what Browse with filterType=folderId lists for that folder. Its
hook allows the token POST and GETs of the asset and Describe routes only (so not even the
lookup's POST), and it makes at most PROBE_MAX_CALLS calls. Exit 0 proves only that this
credential could read these routes on that date and that the client parsed the answers; it
proves nothing about writes.

What exit 0 proves: on the date run, this instance gave a token through a form body, accepted
the read requests the client makes, has the fields scanme writes (present, updateable, and of a
type Check accepts) and reads (present; the two suppression flags boolean), and Check passed for
the given program and status. It does not prove upsert, update-by-id, membership, or anything
about another instance.

Inputs come from the process environment only: the script does not read server/.env. Compose's
`-e NAME` can still fill an unexported NAME from server/.env, so export all seven inputs.
Missing inputs exit 1; so does any failure. The output names each check,
each checked field name, and failure codes; it shows no field value, secret, or token.
"""

import asyncio
import logging
import os
import re
import sys
import urllib.parse
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path

# Make `app` importable however this script is invoked (server/ on the path).
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx  # noqa: E402

from app.config import Settings  # noqa: E402
from app.core.guardrails import live_marketo_problems  # noqa: E402
from app.core.marketo import (  # noqa: E402
    _LOOKUP_FIELDS,
    _PROGRAM_PATH,
    CALL_TIMEOUT,
    MAX_ASSET_PAGE,
    FolderInfo,
    LiveMarketoClient,
    MarketoError,
    ProgramInfo,
    UnsafeRequestError,
    _program,
    install_log_redaction,
)
from app.core.marketo_sync import _REST_FIELDS, _STANDARD_TYPES, _TEXT_TYPES  # noqa: E402

PROBE_EMAIL = "scanme-readonly-probe@example.invalid"  # .invalid: no real person has it
UNKNOWN_PROGRAM_ID = 2_147_483_647  # the largest 32-bit id; no instance has that many programs
# The production daily quota is shared with other API users of the same instance.
MAX_CALLS = 10
DESCRIBE_PATH = "/rest/v1/leads/describe2.json"
_PROGRAM = re.compile(rb"/rest/asset/v1/program/[0-9]+\.json")
_FORM = "application/x-www-form-urlencoded"
_ENV = (
    "MARKETO_BASE_URL",
    "MARKETO_CLIENT_ID",
    "MARKETO_CLIENT_SECRET",
    "MARKETO_FIELD_CONFERENCE_NOTES",
    "MARKETO_FIELD_LIST_UPLOAD_OPT_IN",
    "MARKETO_SMOKE_PROGRAM_ID",
    "MARKETO_SMOKE_STATUS",
)

# The probe's calls: a token, Describe, the channel, up to BROWSE_PAGES pages of programs, up
# to EVENT_SAMPLE event programs, the folder pages, and one filtered Browse. With a token
# refetch (two more calls), eight folder pages (1600 folders and programs) fit in
# PROBE_MAX_CALLS; a larger
# tree fails as call_budget, so pick a narrower MARKETO_PROBE_FOLDER_ID.
PROBE_MAX_CALLS = 25
BROWSE_PAGES = 5
# Dates differ by type (set on EventWithWebinar, null on Event on one instance), so each event
# type is sampled on its own: SAMPLE_PER_TYPE each, EVENT_SAMPLE in all.
SAMPLE_PER_TYPE = 3
EVENT_SAMPLE = 6
REPORTED_TYPES = ("Event", "EventWithWebinar")  # reported even when none were read
FOLDER_DEPTH = 10  # the depth the program cache reads
EVENT_TYPES = frozenset({"event", "eventwithwebinar", "webinar"})  # lowercased, no spaces
PERMISSION_HINT = "API role lacks Read-Only Assets / Read-Only Lead"
_PROBE_ENV = (
    "MARKETO_BASE_URL",
    "MARKETO_CLIENT_ID",
    "MARKETO_CLIENT_SECRET",
    "MARKETO_PROBE_CHANNEL",
    "MARKETO_PROBE_FOLDER_ID",
)
# Optional: a blank one is reported as not configured.
_PROBE_FIELDS = ("MARKETO_FIELD_CONFERENCE_NOTES", "MARKETO_FIELD_LIST_UPLOAD_OPT_IN")
_PROBE_GETS = (
    re.compile(rb"/rest/asset/v1/program/[0-9]+\.json"),
    re.compile(rb"/rest/asset/v1/programs\.json"),
    re.compile(rb"/rest/asset/v1/folders\.json"),
    re.compile(rb"/rest/asset/v1/channel/byName\.json"),
    re.compile(re.escape(DESCRIBE_PATH.encode())),
)


class ReadOnlyRefusal(RuntimeError):
    """A request that is not one of the reads below. Not an httpx error, so the client does
    not turn it into a retryable `connection` code; its message names no part of the URL."""


class CallBudgetExceeded(ReadOnlyRefusal):
    """A read past MAX_CALLS. Token refetches on 601/602 add requests, so the cap is held
    before each send, not only counted at the end."""


def _allowed(request: httpx.Request) -> bool:
    # The raw path, so a percent-encoded path cannot match a read and reach another route.
    path, _, query = request.url.raw_path.partition(b"?")
    method = request.method
    if path == b"/identity/oauth/token":
        return method == "POST"
    if path == DESCRIBE_PATH.encode() or path == b"/rest/asset/v1/channel/byName.json":
        return method == "GET"
    if _PROGRAM.fullmatch(path):
        return method == "GET"
    if path == b"/rest/v1/leads.json":
        return (
            method == "POST"
            and query == b"_method=GET"
            and request.headers.get("content-type") == _FORM
        )
    return False


async def refuse_writes(request: httpx.Request) -> None:
    """Deny by default: only the five reads this check makes are sent."""
    if not _allowed(request):
        raise ReadOnlyRefusal("refusing a Marketo request that is not on the read-only list")


def _probe_allowed(request: httpx.Request) -> bool:
    path, _, query = request.url.raw_path.partition(b"?")
    # A method override is not a plain read, in any encoding or position of its name: the
    # server decodes `%5Fmethod` to `_method`, and a header can carry an override too.
    if b"_method" in urllib.parse.unquote_to_bytes(query).lower():
        return False
    if any(name.lower() == "x-http-method-override" for name in request.headers.keys()):
        return False
    if path == b"/identity/oauth/token":
        return request.method == "POST"
    # A GET with a body is not a plain read either.
    if request.method != "GET" or request.content:
        return False
    return any(route.fullmatch(path) for route in _PROBE_GETS)


async def refuse_probe_writes(request: httpx.Request) -> None:
    """Deny by default: the token POST and GETs of the probe's routes, nothing else."""
    if not _probe_allowed(request):
        raise ReadOnlyRefusal("refusing a Marketo request that is not on the read-only list")


def http_client(
    transport: httpx.AsyncBaseTransport | None = None, *, probe: bool = False
) -> httpx.AsyncClient:
    sent = 0

    async def within_budget(request: httpx.Request) -> None:
        nonlocal sent
        if sent >= (PROBE_MAX_CALLS if probe else MAX_CALLS):
            raise CallBudgetExceeded("refusing a Marketo request over the call budget")
        sent += 1

    return httpx.AsyncClient(
        follow_redirects=False,
        event_hooks={"request": [refuse_probe_writes if probe else refuse_writes, within_budget]},
        timeout=CALL_TIMEOUT,
        transport=transport,
    )


def settings_from(env: Mapping[str, str]) -> Settings:
    """The client's settings from `env` alone (no server/.env), so that only what the operator
    exported reaches the client."""
    return Settings(
        _env_file=None,
        marketo_provider="live",
        marketo_base_url=env.get("MARKETO_BASE_URL", ""),
        marketo_client_id=env.get("MARKETO_CLIENT_ID", ""),
        marketo_client_secret=env.get("MARKETO_CLIENT_SECRET", ""),
    )


def _inputs(env: Mapping[str, str]) -> tuple[Settings, list[str], int, str] | None:
    """The settings, the custom field names, the program id, and the status, or None after
    printing what is missing (names only, never values)."""
    missing = [name for name in _ENV if not env.get(name, "").strip()]
    if missing:
        print("missing:", ", ".join(missing))
        return None
    s = settings_from(env)
    if problems := live_marketo_problems(s):
        print("invalid:", "; ".join(problems))
        return None
    program = env["MARKETO_SMOKE_PROGRAM_ID"].strip()
    if not re.fullmatch(r"[0-9]+", program) or int(program) < 1:
        print("invalid: MARKETO_SMOKE_PROGRAM_ID must be a positive integer")
        return None
    custom = [
        env["MARKETO_FIELD_CONFERENCE_NOTES"].strip(),
        env["MARKETO_FIELD_LIST_UPLOAD_OPT_IN"].strip(),
    ]
    return s, custom, int(program), env["MARKETO_SMOKE_STATUS"].strip()


def _describe_fields(payload: Mapping[str, object]) -> dict[str, Mapping[str, object]]:
    result = payload.get("result")
    if not (isinstance(result, list) and result and isinstance(result[0], Mapping)):
        raise MarketoError("malformed")
    rows = result[0].get("fields")
    if not isinstance(rows, list) or not all(isinstance(row, Mapping) for row in rows):
        raise MarketoError("malformed")
    return {row["name"]: row for row in rows if isinstance(row.get("name"), str)}


def _check_fields(described: Mapping[str, Mapping[str, object]], custom: list[str]) -> bool:
    written = [*_REST_FIELDS.values(), *custom]
    read = _LOOKUP_FIELDS.split(",")
    passed = True
    for name in dict.fromkeys([*written, *read]):
        row = described.get(name)
        ok = row is not None
        if ok and name in written:
            # The types Check accepts (marketo_sync._check_fields): text, or a standard field's
            # own Marketo type.
            types = _TEXT_TYPES
            if name not in custom:
                types = types | {_STANDARD_TYPES.get(name, "string")}
            ok = row.get("updateable") is True and row.get("dataType") in types
        if ok and name in ("unsubscribed", "marketingSuspended"):
            ok = row.get("dataType") == "boolean"
        print(f"  field {name}: {'pass' if ok else 'fail'}")
        passed &= ok
    return passed


async def _checks(client: LiveMarketoClient, custom: list[str], program: int, status: str) -> bool:
    # describe2 goes through the client's own `_call`, so the real token handling, deadline,
    # URL hook, and envelope parsing apply, without a public method the worker never needs.
    described = _describe_fields(await client._call("describe", "GET", DESCRIBE_PATH))
    print("token: pass")
    passed = _check_fields(described, custom)
    print(f"describe: {'pass' if passed else 'fail'}")

    people = await client.lookup([PROBE_EMAIL])
    print(f"lookup: {'pass' if not people else 'fail (a person matched the probe address)'}")
    passed &= not people

    await client.check(program, status)
    print("check: pass")

    try:
        await client.check(UNKNOWN_PROGRAM_ID, status)
        unknown = "fail (a program was found)"
    except MarketoError as exc:
        unknown = "pass" if exc.code == "program_not_found" else f"fail ({exc.code})"
    print(f"unknown program id: {unknown}")
    return passed and unknown == "pass"


async def run(env: Mapping[str, str], transport: httpx.AsyncBaseTransport | None = None) -> int:
    inputs = _inputs(env)
    if inputs is None:
        return 1
    s, custom, program, status = inputs
    return await _session(
        s, transport, lambda client: _checks(client, custom, program, status), probe=False
    )


def _probe_inputs(env: Mapping[str, str]) -> tuple[Settings, list[str], str, int] | None:
    """The settings, the configured field names, the channel, and the folder root, or None after
    printing what is missing (names only, never values)."""
    missing = [name for name in _PROBE_ENV if not env.get(name, "").strip()]
    if missing:
        print("missing:", ", ".join(missing))
        return None
    s = settings_from(env)
    if problems := live_marketo_problems(s):
        print("invalid:", "; ".join(problems))
        return None
    root = env["MARKETO_PROBE_FOLDER_ID"].strip()
    if not re.fullmatch(r"[0-9]+", root) or int(root) < 1:
        print("invalid: MARKETO_PROBE_FOLDER_ID must be a positive integer")
        return None
    custom = []
    for name in _PROBE_FIELDS:
        if value := env.get(name, "").strip():
            custom.append(value)
        else:
            print(f"  {name}: not configured")
    return s, custom, env["MARKETO_PROBE_CHANNEL"].strip(), int(root)


def _present(entry: Mapping[str, object], key: str) -> str:
    return "present" if entry.get(key) not in (None, "") else "absent"


_SAMPLED_KEYS = ("sfdcName", "startDate", "endDate")


async def _raw_program(client: LiveMarketoClient, program_id: int) -> Mapping[str, object]:
    """Get Program's raw entry, because the client keeps no dates. It is still parsed, so the
    shape is checked too, and it must be the program asked for."""
    payload = await client._call("get_program", "GET", _PROGRAM_PATH.format(program_id))
    result = payload.get("result")
    if not (isinstance(result, list) and result and isinstance(result[0], Mapping)):
        raise MarketoError("malformed")
    if _program(result[0]).id != program_id:
        raise MarketoError("malformed")
    return result[0]


async def _probe(client: LiveMarketoClient, custom: list[str], channel: str, root: int) -> bool:
    described = await client.describe_lead_fields()
    print("token: pass")
    print("fields:")
    for name in dict.fromkeys([*_REST_FIELDS.values(), *custom]):
        if (info := described.get(name)) is None:
            print(f"  {name}: missing")
        else:
            print(
                f"  {name}: type={info.data_type} length={info.length} "
                f"updateable={info.updateable}"
            )

    found = await client.get_channel(channel)
    print(f"channel {found.name}:")
    for status in sorted(found.statuses, key=lambda st: (st.step is None, st.step or 0)):
        success = " (success)" if status.success else ""
        hidden = " (hidden)" if status.hidden else ""
        print(f"  step {status.step}: {status.name}{success}{hidden}")

    programs: list[ProgramInfo] = []
    for page in range(BROWSE_PAGES):
        batch = await client.browse_programs(page * MAX_ASSET_PAGE, MAX_ASSET_PAGE)
        programs += batch
        if len(batch) < MAX_ASSET_PAGE:
            break
    else:
        print(f"programs: only the first {len(programs)} were read")
    # Offset paging can list a program twice (one created between two pages shifts the next
    # page); every count and the sample use each id once, the first time it was listed.
    first: dict[int, ProgramInfo] = {}
    for p in programs:
        first.setdefault(p.id, p)
    if repeated := len(programs) - len(first):
        print(f"programs: {repeated} listed more than once by Browse, counted once")
    programs = list(first.values())
    print(f"programs: {len(programs)}")
    for label, key in (("type", "type"), ("channel", "channel")):
        for value, count in sorted(Counter(getattr(p, key) for p in programs).items()):
            print(f"  {label} {value}: {count}")

    by_type: dict[str, list[ProgramInfo]] = {}
    newest = sorted(
        programs, key=lambda p: p.updated_at or datetime.min.replace(tzinfo=UTC), reverse=True
    )
    for p in newest:
        if p.type.lower().replace(" ", "") in EVENT_TYPES:
            by_type.setdefault(p.type, []).append(p)
    print("event programs, sampled per type through Get Program:")
    budget = EVENT_SAMPLE
    for kind in sorted({*REPORTED_TYPES, *by_type}):
        sample = by_type.get(kind, [])[: min(SAMPLE_PER_TYPE, budget)]
        budget -= len(sample)
        if not sample:
            why = "the sample is spent" if kind in by_type else "none among the programs read"
            print(f"  type {kind}: not sampled ({why})")
            continue
        found: Counter[str] = Counter()
        for p in sample:
            entry = await _raw_program(client, p.id)
            present = [key for key in _SAMPLED_KEYS if _present(entry, key) == "present"]
            found.update(present)
            print(
                f"  program {p.id} ({kind}): "
                + ", ".join(f"{key} {_present(entry, key)}" for key in _SAMPLED_KEYS)
            )
        print(
            f"  type {kind}: "
            + ", ".join(f"{key} on {found[key]} of {len(sample)}" for key in _SAMPLED_KEYS)
        )

    folders = await client.list_folders(root, FOLDER_DEPTH)
    _print_tree(folders, root)

    in_tree = {f.id for f in folders if f.type == "Folder"}
    try:
        filtered = await client.browse_programs(0, MAX_ASSET_PAGE, folder_id=root)
        direct = sum(1 for p in filtered if p.folder_id == root)
        outside = sum(1 for p in filtered if p.folder_id not in in_tree)
        verdict = (
            f"accepted; {len(filtered)} programs, {direct} directly in the folder, "
            f"{outside} outside the folder tree"
        )
        if not filtered:
            verdict += " (a folder that holds only subfolders lists none)"
    except MarketoError as exc:
        # Only Marketo's own error code for the request is a verdict on the filter. A denial,
        # an error a retry could clear, or an answer not understood leaves the question open,
        # so the run fails.
        if exc.code == "603" or exc.retryable or not exc.code.isdigit():
            raise
        verdict = f"failed ({exc.code})"
    print(f"browse filterType=folderId on folder {root} (direct children only): {verdict}")
    return True


def _print_tree(folders: list[FolderInfo], root: int) -> None:
    """Folders indented under their parents, with the number of programs directly in each.
    Program names are not printed."""
    children: dict[int | None, list[FolderInfo]] = {}
    programs: Counter[int | None] = Counter()
    for f in folders:
        if f.type == "Folder":
            children.setdefault(f.parent_id, []).append(f)
        else:
            programs[f.parent_id] += 1
    print(f"folders under {root}: {sum(len(c) for c in children.values())}")
    seen: set[int] = set()

    def walk(node: FolderInfo, depth: int) -> None:
        if node.id in seen:  # a parent loop in a bad answer must not recurse forever
            return
        seen.add(node.id)
        print(f"  {'  ' * depth}{node.name} [{node.id}] programs={programs[node.id]}")
        for child in sorted(children.get(node.id, []), key=lambda c: c.name or ""):
            walk(child, depth + 1)

    tops = [f for f in folders if f.type == "Folder" and f.id == root]
    for top in tops or children.get(root, []):
        walk(top, 0)


async def probe(env: Mapping[str, str], transport: httpx.AsyncBaseTransport | None = None) -> int:
    inputs = _probe_inputs(env)
    if inputs is None:
        return 1
    s, custom, channel, root = inputs
    return await _session(
        s, transport, lambda client: _probe(client, custom, channel, root), probe=True
    )


async def _session(
    s: Settings,
    transport: httpx.AsyncBaseTransport | None,
    checks: Callable[[LiveMarketoClient], Awaitable[bool]],
    *,
    probe: bool,
) -> int:
    client = LiveMarketoClient(s, http_client(transport, probe=probe))
    try:
        passed = await checks(client)
    except MarketoError as exc:
        print(f"FAIL: Marketo {exc.code}")
        if exc.code == "603":
            print(f"FAIL: {PERMISSION_HINT}")
        passed = False
    except UnsafeRequestError:
        print("FAIL: unsafe_url")
        passed = False
    except CallBudgetExceeded:
        print("FAIL: call_budget")
        passed = False
    except ReadOnlyRefusal:
        print("FAIL: refused_by_read_only_guard")
        passed = False
    except Exception as exc:  # noqa: BLE001 — fail closed; the type only, never its text
        print(f"FAIL: {type(exc).__name__}")
        passed = False
    finally:
        await client.aclose()
    cap = PROBE_MAX_CALLS if probe else MAX_CALLS
    calls = len(client.calls)
    print(f"calls: {calls} (at most {cap})")
    if calls > cap:
        print("FAIL: too many calls")
        passed = False
    name = "read-only Marketo probe" if probe else "read-only Marketo contract check"
    print(f"PASS: {name}" if passed else "FAIL")
    return 0 if passed else 1


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    install_log_redaction()
    args = sys.argv[1:]
    if args not in ([], ["--probe"]):
        print("usage: marketo_live_readonly.py [--probe]")
        raise SystemExit(1)
    raise SystemExit(asyncio.run((probe if args else run)(os.environ)))


if __name__ == "__main__":
    main()
