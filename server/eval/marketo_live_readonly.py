"""Live read-only Marketo contract check (spec MKT-1; §13, PR 1 part 3). Run: `make marketo-live`.

It reads, through the real `LiveMarketoClient`: a token, Describe Lead, a lookup of one address
that cannot exist, and Check on the operator's program and status plus on an id that does not
exist. A request hook refuses every other request before it is sent, so no write can reach
the instance. `eval/marketo_smoke.py` stays the only write check.

What exit 0 proves: on the date run, this instance gave a token through a form body, accepted
the read requests the client makes, has the fields scanme writes (present and updateable) and
reads (present; the two suppression flags boolean), and Check passed for the given program and
status. It does not prove upsert, update-by-id, membership, or anything about another instance.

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
from collections.abc import Mapping
from pathlib import Path

# Make `app` importable however this script is invoked (server/ on the path).
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx  # noqa: E402

from app.config import Settings  # noqa: E402
from app.core.guardrails import live_marketo_problems  # noqa: E402
from app.core.marketo import (  # noqa: E402
    _LOOKUP_FIELDS,
    CALL_TIMEOUT,
    LiveMarketoClient,
    MarketoError,
    UnsafeRequestError,
    install_log_redaction,
)
from app.core.marketo_sync import _REST_FIELDS  # noqa: E402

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


def http_client(transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    sent = 0

    async def within_budget(request: httpx.Request) -> None:
        nonlocal sent
        if sent >= MAX_CALLS:
            raise CallBudgetExceeded("refusing a Marketo request over the call budget")
        sent += 1

    return httpx.AsyncClient(
        follow_redirects=False,
        event_hooks={"request": [refuse_writes, within_budget]},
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
            ok = row.get("updateable") is True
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
    client = LiveMarketoClient(s, http_client(transport))
    try:
        passed = await _checks(client, custom, program, status)
    except MarketoError as exc:
        print(f"FAIL: Marketo {exc.code}")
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
    calls = len(client.calls)
    print(f"calls: {calls} (at most {MAX_CALLS})")
    if calls > MAX_CALLS:
        print("FAIL: too many calls")
        passed = False
    print("PASS: read-only Marketo contract check" if passed else "FAIL")
    return 0 if passed else 1


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    install_log_redaction()
    raise SystemExit(asyncio.run(run(os.environ)))


if __name__ == "__main__":
    main()
