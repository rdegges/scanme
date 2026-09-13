"""Per-request correlation IDs.

A caller (or a proxy in front of the API) may supply `X-Request-ID`; anything that is not a
short opaque identifier is replaced with a fresh one. The ID is echoed on the response and
stored on administration activity rows, so an operator can line a log line up with an audit
row without either of them carrying request payloads.
"""

import re
import uuid

from fastapi import Request

HEADER = "X-Request-ID"
_SAFE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def resolve(supplied: str | None) -> str:
    if supplied and _SAFE.fullmatch(supplied):
        return supplied
    return uuid.uuid4().hex


async def request_id_middleware(request: Request, call_next):
    request_id = resolve(request.headers.get(HEADER))
    request.state.request_id = request_id
    response = await call_next(request)
    response.headers[HEADER] = request_id
    return response


def get_request_id(request: Request) -> str:
    """FastAPI dependency. Tolerates a missing middleware so a router works when mounted alone."""
    request_id = getattr(request.state, "request_id", None)
    if request_id is None:
        request_id = request.state.request_id = resolve(request.headers.get(HEADER))
    return request_id
